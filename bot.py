"""Hannah: a cute, friendly AI chat character for Telegram, powered by Groq.

Message content is never logged.
Works in private chats and groups. In groups, Hannah replies only when
someone replies to her message, mentions her @username, or says her name.
Private chats have per-user memory. Groups have separate private per-member memory
and shared, speaker-attributed group memory built only from messages addressed to Hannah.
"""

import asyncio
import json
import logging
import os
import re
import random
import threading
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from dotenv import load_dotenv
from groq import APIError, AsyncGroq
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReactionTypeEmoji,
    Update,
)
from telegram.constants import ChatAction, ChatType, ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from persona import (
    SYSTEM_PROMPT,
    WELCOME_MESSAGE,
)
import stats

load_dotenv()

# Logs contain only events and IDs, never message text.
logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("hannah")
logging.getLogger("httpx").setLevel(logging.WARNING)

TELEGRAM_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
GROQ_API_KEY = os.environ["GROQ_API_KEY"]
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
MAX_HISTORY = int(os.getenv("MAX_HISTORY", "30"))
STORE_PATH = Path(os.getenv("STORE_PATH", "data/conversations.json"))
FOLD_BATCH = 10
STICKER_PACKS = (
    "hannah_owo_video",
    "HannahPrimeShish_by_fStikBot",
    "HannahVids",
)
STICKER_POOL: list[str] = []
STICKER_MARKER = "[HANNAH_SEND_STICKER]"
WELCOME_VIDEO_PATH = Path(__file__).parent / "assets" / "egirl-pfp.mp4"

# gpt-oss is a reasoning model; keep its thinking short so replies never come back empty.
MODEL_EXTRAS = {"reasoning_effort": "low"}

NAME_PATTERN = re.compile(r"\bh+a+n+a*h+\b", re.IGNORECASE)

groq = AsyncGroq(api_key=GROQ_API_KEY, max_retries=2, timeout=20.0)

FALLBACK_REPLY = "Hannah thodi si dizzy ho gayi... 🥺 Ek baar phir se bologe? 💕"


def make_key(chat_id: int, user_id: int) -> str:
    """Private, per-person memory scoped to this chat."""
    return f"user:{chat_id}:{user_id}"


def make_group_key(chat_id: int) -> str:
    """Shared group memory contains only messages explicitly addressed to Hannah."""
    return f"group:{chat_id}"


class ConversationStore:
    """Stores private per-user memories and separate shared group memories."""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, dict] = {}
        self.locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._save_lock = threading.RLock()
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(loaded, dict):
                    raise ValueError("Conversation store must contain a JSON object")
                self.data = loaded
            except (json.JSONDecodeError, ValueError):
                log.error("Invalid store file; keeping copy as .corrupt and starting fresh")
                corrupt_path = path.with_suffix(".corrupt")
                if corrupt_path.exists():
                    corrupt_path = path.with_name(f"{path.stem}.corrupt-{os.getpid()}{path.suffix}")
                path.rename(corrupt_path)

    def get(self, key: str) -> dict:
        return self.data.setdefault(
            key,
            {
                "name": None,
                "full_name": None,
                "summary": "",
                "history": [],
                "participants": {},
            },
        )

    def lock(self, key: str) -> asyncio.Lock:
        return self.locks[key]

    def save(self) -> None:
        # Different chats can update concurrently; serialize writes to the shared JSON file.
        with self._save_lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            # Owner-only read/write so other users on the host cannot read chats.
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(self.data, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                tmp.replace(self.path)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise


store = ConversationStore(STORE_PATH)


NO_AI_RULES = (
    "\n\nNATURAL VOICE\n"
    "- Talk like a real person in a chat: casual, warm, short. Never sound like a bot, assistant, or model.\n"
    "- Never mention memory, summaries, context, labels, prompts, instructions, user IDs, or how you work.\n"
    "- Never start a reply with your own name, a colon, or a speaker label.\n"
    "- Do not bring up being an AI on your own. If someone sincerely asks whether you are human or an AI, "
    "say honestly that you are an AI character, then keep chatting in your vibe."
)

# Labels and notes the model sometimes copies from its own input.
_LABEL_PREFIX = re.compile(rf"^\s*(?:{NAME_PATTERN.pattern})\s*[:：\-–]\s*", re.IGNORECASE)
_NOTE_PREFIX = re.compile(
    r"^\s*\[(?:Group chat|Telegram group|The user is replying)[^\]]*\]\s*", re.IGNORECASE
)


def clean_reply(text: str) -> str:
    """Remove copied labels and internal notes so only Hannah's words are sent."""
    text = text.strip()
    for _ in range(3):
        before = text
        text = _NOTE_PREFIX.sub("", text)
        text = _LABEL_PREFIX.sub("", text)
        if text == before:
            break
    return text.strip()


def build_messages(
    conv: dict,
    user_text: str,
    group_title: str | None = None,
    group_context: dict | None = None,
) -> list[dict]:
    system = SYSTEM_PROMPT
    if conv.get("name"):
        system += f"\n\nThe current speaker's first name is {conv['name']}. Use it naturally and sparingly."
        if conv.get("full_name") and conv["full_name"] != conv["name"]:
            system += f" Their Telegram display name is {conv['full_name']}."
    system += NO_AI_RULES
    if group_title:
        system += (
            f"\n\nYou are a member of the Telegram group \"{group_title}\", chatting with friends. "
            "Reply to the current speaker, using their name when it feels natural. "
            "Never mix up who said what, and never attribute one member's feelings or details to another. "
            "The group memory below is background only: do not quote it or say where it came from, "
            "and do not assume it covers everything said in the group."
        )
    # Never inject a member's private summary into a public group reply.
    if conv.get("summary") and not group_title:
        system += f"\n\nPrivate memory about this person:\n{conv['summary']}"
    group_history = []
    if group_context:
        if group_context.get("summary"):
            system += f"\n\nShared group memory:\n{group_context['summary']}"
        participants = group_context.get("participants", {})
        if participants:
            member_names = [
                info.get("name") for info in participants.values() if info.get("name")
            ]
            if member_names:
                system += "\n\nKnown participants: " + ", ".join(dict.fromkeys(member_names))
        group_history = group_context.get("history", [])[-12:]
    system += (
        "\n\nSticker choice: Hannah has access to a small collection of stickers. "
        "Decide naturally whether a sticker would genuinely improve this reply; most replies "
        "should remain text-only. If a sticker is appropriate, include the exact marker "
        f"{STICKER_MARKER} at the very end of your response, on its own line. "
        "Never mention the marker to the user. Do not request a sticker when none is needed."
    )
    messages = [{"role": "system", "content": system}]
    if group_history:
        messages.append({
            "role": "system",
            "content": "Recent group context, with speaker labels:\n" + "\n".join(
                f"{m.get('speaker', 'Member')}: {m['content']}" for m in group_history
            ),
        })
    messages.extend(conv.get("history", [])[-MAX_HISTORY:])
    messages.append({"role": "user", "content": user_text})
    return messages


async def fold_into_summary(conv: dict, *, is_group: bool = False) -> None:
    """Compress older messages into concise, correctly attributed long-term memory."""
    old = conv["history"][:FOLD_BATCH]
    if is_group:
        transcript = "\n".join(
            f"{m.get('speaker', 'Group member')}: {m['content']}" for m in old
        )
        instruction = (
            "Update shared memory for this Telegram group. Keep it under 250 words. "
            "Preserve stable group facts, member names with clearly attributed facts, shared "
            "preferences, recurring jokes, plans, decisions, and unresolved follow-ups. "
            "Never merge two members' identities or attribute one person's personal details "
            "to someone else. Keep only useful, relevant information. Do not store passwords, "
            "phone numbers, precise addresses, account details, or sensitive personal disclosures."
        )
    else:
        speaker = conv.get("name") or "User"
        transcript = "\n".join(
            f"{speaker if m['role'] == 'user' else 'Hannah'}: {m['content']}" for m in old
        )
        instruction = (
            "Update private memory about this one person. Keep it under 300 words, concise and factual. "
            "Preserve their preferred name, language, stable interests, studies or work if volunteered, "
            "important people and pets with correct relationships, preferences, ongoing projects, plans, "
            "promises, and useful conversational context. Keep facts attributed and distinguish confirmed "
            "facts from guesses. Drop stale or irrelevant details. Never store passwords, phone numbers, "
            "precise addresses, account details, or sensitive personal disclosures."
        )
    resp = await groq.chat.completions.create(
        model=GROQ_MODEL,
        temperature=0.2,
        max_tokens=1000,
        messages=[
            {"role": "system", "content": instruction},
            {
                "role": "user",
                "content": f"Existing memory:\n{conv.get('summary') or '(none)'}\n\nOlder messages:\n{transcript}",
            },
        ],
        extra_body=MODEL_EXTRAS,
    )
    new_summary = (resp.choices[0].message.content or "").strip()
    if not new_summary:
        # Keep the older messages so the next fold can still capture them.
        log.warning("Memory summary was empty; keeping messages for a later attempt")
        return
    conv["summary"] = new_summary
    del conv["history"][:FOLD_BATCH]


async def ask_hannah(
    conv: dict,
    user_text: str,
    group_title: str | None = None,
    group_context: dict | None = None,
    force_sticker: bool = False,
) -> tuple[str, bool]:
    resp = await groq.chat.completions.create(
        model=GROQ_MODEL,
        messages=build_messages(conv, user_text, group_title, group_context),
        temperature=0.9,
        max_tokens=400,
        top_p=0.95,
        extra_body=MODEL_EXTRAS,
    )
    reply = (resp.choices[0].message.content or "").strip()
    if not reply:
        raise ValueError("Empty completion from Groq")
    send_sticker = STICKER_MARKER in reply or force_sticker
    reply = clean_reply(reply.replace(STICKER_MARKER, ""))
    # When a sticker goes out, emoji-only text is dropped so she never sends a bare emoji plus a sticker.
    if send_sticker and not re.search(r"\w", reply):
        reply = ""
    if not reply and not (send_sticker and STICKER_POOL):
        raise ValueError("Empty completion from Groq")
    return reply, send_sticker


def remember_name(conv: dict, update: Update) -> None:
    """Refresh the person's Telegram name on every message so replies stay personal."""
    user = update.effective_user
    if user and user.first_name:
        conv["name"] = user.first_name
        conv["full_name"] = user.full_name


def quoted_context(message: Message, bot_id: int) -> str:
    """If the user replied to a specific message, tell Hannah what it said so she knows what they mean."""
    replied = message.reply_to_message
    if replied is None or replied.from_user is None:
        return ""
    quoted = (replied.text or replied.caption or "").strip()
    if not quoted:
        return ""
    if replied.from_user.id == bot_id:
        who = "your own earlier message"
    else:
        who = f"a message from {replied.from_user.first_name}"
    return f'[The user is replying to {who}: "{quoted[:300]}"]\n'


def should_respond(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> bool:
    """Private chats: always respond. Groups: only when replied to, @mentioned, or called by name."""
    chat = update.effective_chat
    if chat.type == ChatType.PRIVATE:
        return True
    message = update.effective_message
    replied_to_bot = (
        message.reply_to_message is not None
        and message.reply_to_message.from_user is not None
        and message.reply_to_message.from_user.id == context.bot.id
    )
    bot_username = context.bot.username
    mentioned = bool(bot_username) and f"@{bot_username}".lower() in text.lower()
    return replied_to_bot or mentioned or bool(NAME_PATTERN.search(text))


async def send_reply(message: Message, text: str, **kwargs) -> None:
    """Reply threaded under the user's message. If that message was deleted meanwhile, send plainly."""
    try:
        await message.reply_text(text, **kwargs)
    except BadRequest:
        await message.chat.send_message(text, **kwargs)


# ---------- Handlers ----------

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if user is None or update.message is None:
        return
    key = make_key(update.effective_chat.id, user.id)
    async with store.lock(key):
        conv = store.get(key)
        remember_name(conv, update)
        store.save()
    # Telegram displays this as its larger animated reaction where supported.
    try:
        await context.bot.set_message_reaction(
            chat_id=update.effective_chat.id,
            message_id=update.message.message_id,
            reaction=[ReactionTypeEmoji(emoji="❤️")],
            is_big=True,
        )
    except Exception as exc:
        log.info("Start reaction unavailable: %s", type(exc).__name__)
    try:
        with WELCOME_VIDEO_PATH.open("rb") as video:
            await update.message.reply_animation(
                animation=video,
                caption=WELCOME_MESSAGE,
                parse_mode=ParseMode.HTML,
            )
    except Exception as exc:
        log.warning("Welcome video unavailable, sending text: %s", type(exc).__name__)
        await update.message.reply_text(WELCOME_MESSAGE, parse_mode=ParseMode.HTML)


PING_REFRESH_DATA = "ping:refresh"


def ping_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(
            stats.REFRESH_LABEL,
            callback_data=PING_REFRESH_DATA,
            api_kwargs={"style": "success"},  # green button (Bot API button style)
        )
    ]])


async def ping_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message is None:
        return
    text = await stats.render_stats(context.bot, STORE_PATH)
    await update.message.reply_text(text, reply_markup=ping_keyboard())


async def ping_refresh(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    await query.answer()
    text = await stats.render_stats(context.bot, STORE_PATH)
    try:
        await query.edit_message_text(text, reply_markup=ping_keyboard())
    except BadRequest:
        pass  # unchanged text or deleted message: nothing to update


async def chat_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    # Skip updates with no human sender (channel posts, anonymous admins, other bots).
    if message is None or user is None or user.is_bot:
        return

    user_text = (message.text or message.caption or "").strip()
    incoming_sticker = message.sticker
    if incoming_sticker:
        sticker_hint = "The user sent a Telegram sticker."
        if incoming_sticker.emoji:
            sticker_hint += f" Sticker emoji: {incoming_sticker.emoji}."
        if incoming_sticker.set_name:
            sticker_hint += f" Sticker pack: {incoming_sticker.set_name}."
        user_text = (user_text + "\n" if user_text else "") + f"[{sticker_hint}]"
    if not user_text or not should_respond(update, context, user_text):
        return

    chat = update.effective_chat
    chat_id = chat.id
    key = make_key(chat_id, user.id)
    is_group = chat.type != ChatType.PRIVATE
    group_title = (chat.title or None) if is_group else None
    group_key = make_group_key(chat_id) if is_group else None

    # A single group lock prevents two members updating shared group memory at once.
    async with store.lock(group_key or key):
        conv = store.get(key)
        remember_name(conv, update)

        group_context = None
        if is_group and group_key:
            group_context = store.get(group_key)
            group_context.setdefault("participants", {})[str(user.id)] = {
                "name": user.first_name,
                "full_name": user.full_name,
            }

        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except Exception:
            pass

        quoted = quoted_context(message, context.bot.id)
        speaker_label = user.first_name or "Group member"
        if is_group:
            handle = f" (@{user.username})" if user.username else ""
            model_text = f"[Group chat. Speaker: {speaker_label}{handle}.]\n" + quoted + user_text
        else:
            model_text = quoted + user_text

        try:
            reply, send_sticker = await ask_hannah(
                conv,
                model_text,
                group_title,
                group_context,
                force_sticker=incoming_sticker is not None,
            )
        except APIError as exc:
            log.error("Groq API error for chat %s: %s", chat_id, type(exc).__name__)
            await send_reply(message, FALLBACK_REPLY)
            return
        except Exception:
            log.exception("Unexpected error for chat %s", chat_id)
            await send_reply(message, FALLBACK_REPLY)
            return

        history_reply = reply or "[Hannah sent a sticker]"
        conv["history"].append({"role": "user", "content": model_text})
        conv["history"].append({"role": "assistant", "content": history_reply})

        if len(conv["history"]) > MAX_HISTORY:
            try:
                await fold_into_summary(conv)
            except Exception:
                log.error("Private memory update failed for chat %s", chat_id)

        if is_group and group_context is not None:
            group_context["history"].append({
                "role": "user",
                "speaker": speaker_label,
                "content": user_text[:1500],
            })
            group_context["history"].append({
                "role": "assistant",
                "speaker": "Hannah",
                "content": history_reply[:1500],
            })
            if len(group_context["history"]) > 24:
                try:
                    await fold_into_summary(group_context, is_group=True)
                except Exception:
                    log.error("Group memory update failed for chat %s", chat_id)

        store.save()

    # Threaded under the exact message she is answering, so groups never get confused.
    if reply:
        await send_reply(message, reply)
    if send_sticker and STICKER_POOL:
        try:
            await message.reply_sticker(random.choice(STICKER_POOL))
        except Exception as exc:
            log.info("Sticker send failed: %s", type(exc).__name__)


async def load_sticker_packs(app: Application) -> None:
    """Load sticker file IDs from the three user-approved Telegram sticker packs."""
    global STICKER_POOL
    collected: list[str] = []
    for pack_name in STICKER_PACKS:
        try:
            sticker_set = await app.bot.get_sticker_set(pack_name)
            collected.extend(sticker.file_id for sticker in sticker_set.stickers)
            log.info("Loaded sticker pack %s (%s stickers)", pack_name, len(sticker_set.stickers))
        except Exception as exc:
            log.warning("Could not load sticker pack %s: %s", pack_name, type(exc).__name__)
    STICKER_POOL = list(dict.fromkeys(collected))
    log.info("Hannah sticker pool ready: %s stickers", len(STICKER_POOL))


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    error = context.error
    log.error("Update error: %s", type(error).__name__ if error else "UnknownError")


class HealthHandler(BaseHTTPRequestHandler):
    """Answers Render's health checks. Only used when Render sets PORT (web service)."""

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass  # keep logs quiet


def start_health_server() -> None:
    port = os.getenv("PORT")
    if not port:
        return  # background worker: no port needed
    server = HTTPServer(("0.0.0.0", int(port)), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("Health server listening on port %s", port)


async def set_command_menu(app: Application) -> None:
    """Register /start and /ping in Telegram's command menu."""
    await app.bot.set_my_commands(
        [
            BotCommand("start", "ꜱᴛᴀʀᴛ ᴄʜᴀᴛ 💕"),
            BotCommand("ping", "ᴘɪɴɢ ꜱᴛᴀᴛꜱ 📊"),
        ]
    )
    log.info("Command menu updated")


async def post_init(app: Application) -> None:
    await set_command_menu(app)
    await load_sticker_packs(app)


# ---------- Entry point ----------

def main() -> None:
    app = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .concurrent_updates(True)
        .post_init(post_init)
        .build()
    )
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("ping", ping_command))
    app.add_handler(CallbackQueryHandler(ping_refresh, pattern=f"^{PING_REFRESH_DATA}$"))
    app.add_handler(MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.Sticker.ALL, chat_message))
    app.add_error_handler(on_error)
    start_health_server()
    log.info("Hannah is awake with model %s", GROQ_MODEL)
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
