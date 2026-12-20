"""System stats shown by the /ping command.

Everything shown by /ping can be adapted without editing code:
  PING_TAG         bot name in the header (blank = "@<bot username>♪" from Telegram)
  PING_STATS       which stats to show, in order (comma list; blank = all)
  PING_LABEL_<KEY> label text for one stat, e.g. PING_LABEL_UPTIME
  STORAGE_LIMIT_MB, DISK_PATH, CPU_SAMPLE_SECONDS, REFRESH_LABEL
Any stat that cannot be read is shown as N/A.
"""

import asyncio
import importlib.util
import os
import time
from pathlib import Path

try:
    import psutil
except ImportError:  # psutil is optional; affected stats show N/A
    psutil = None

NA = "N/A"
START_TIME = time.time()

# ---- Editable display settings ----
STAT_KEYS = ("uptime", "ram", "cpu", "disk", "pytgcalls", "ping", "storage")
DEFAULT_LABELS = {
    "header": "𝖲𝗒𝗌𝗍𝖾𝗆 𝖲𝗍𝖺𝗍𝗌 :",
    "uptime": "↬ 𝖴𝗉𝖳𝗂𝗆𝖾 :",
    "ram": "↬ 𝖱𝖠𝖬 :",
    "cpu": "↬ 𝖢𝖯𝖴 :",
    "disk": "↬ 𝖣𝗂𝗌𝗄 :",
    "pytgcalls": "↬ 𝖯𝗒-𝖳𝗀𝖼𝖺𝗅𝗅𝗌 :",
    "ping": "↬ 𝖳𝖾𝗅𝖾𝗀𝗋𝖺𝗆 𝖠𝖯𝖨 𝖯𝗂𝗇𝗀 :",
    "storage": "↬ 𝖲𝗍𝗈𝗋𝖺𝗀𝖾 :",
}
LABELS = {k: os.getenv(f"PING_LABEL_{k.upper()}") or v for k, v in DEFAULT_LABELS.items()}


def _stat_list(raw: str | None) -> list[str]:
    if not raw or not raw.strip():
        return list(STAT_KEYS)
    chosen = [item.strip().lower() for item in raw.split(",") if item.strip()]
    return [key for key in dict.fromkeys(chosen) if key in STAT_KEYS]


PING_TAG = os.getenv("PING_TAG", "").strip()
PING_STATS = _stat_list(os.getenv("PING_STATS"))
STORAGE_LIMIT_MB = float(os.getenv("STORAGE_LIMIT_MB", "512"))
DISK_PATH = os.getenv("DISK_PATH", "/")
CPU_SAMPLE_SECONDS = float(os.getenv("CPU_SAMPLE_SECONDS", "0.3"))
REFRESH_LABEL = os.getenv("REFRESH_LABEL", "Refresh")


def format_uptime(seconds: float) -> str:
    total = int(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}ʜ:{minutes}ᴍ:{secs}s"


async def _telegram_ping(bot) -> tuple[str, str | None]:
    """Return (round-trip text, bot username). Either part is N/A or None if the call fails."""
    try:
        started = time.perf_counter()
        me = await bot.get_me()
        elapsed_ms = (time.perf_counter() - started) * 1000
        return f"{elapsed_ms:.3f}ᴍs", me.username
    except Exception:
        return NA, None


async def _cpu() -> str:
    if psutil is None:
        return NA
    try:
        return f"{await asyncio.to_thread(psutil.cpu_percent, CPU_SAMPLE_SECONDS):.1f}%"
    except Exception:
        return NA


def _ram() -> str:
    if psutil is None:
        return NA
    try:
        return f"{psutil.virtual_memory().percent:.1f}%"
    except Exception:
        return NA


def _disk() -> str:
    if psutil is None:
        return NA
    try:
        return f"{psutil.disk_usage(DISK_PATH).percent:.1f}%"
    except Exception:
        return NA


def _pytgcalls() -> str:
    # Voice-call library is not used by Hannah; report it only if it is installed.
    return "avl." if importlib.util.find_spec("pytgcalls") else NA


def _storage(store_path: Path) -> str:
    try:
        used_mb = store_path.stat().st_size / (1024 * 1024)
    except OSError:
        return NA
    percent = used_mb / STORAGE_LIMIT_MB * 100 if STORAGE_LIMIT_MB else 0
    return f"{used_mb:.1f} / {STORAGE_LIMIT_MB:g} MB ({percent:.1f}%)"


async def render_stats(bot, store_path: Path) -> str:
    """Build the /ping text from the configured stats and bot name."""
    ping_text, username = (NA, None)
    if "ping" in PING_STATS or not PING_TAG:
        ping_text, username = await _telegram_ping(bot)

    tag = PING_TAG or (f"@{username}♪" if username else NA)
    lines = [f"{tag} {LABELS['header']}"]
    if PING_STATS:
        lines.append("")

    for key in PING_STATS:
        if key == "uptime":
            value = format_uptime(time.time() - START_TIME)
        elif key == "ram":
            value = _ram()
        elif key == "cpu":
            value = await _cpu()
        elif key == "disk":
            value = _disk()
        elif key == "pytgcalls":
            value = _pytgcalls()
        elif key == "ping":
            value = ping_text
        else:  # storage
            value = _storage(store_path)
        lines.append(f"{LABELS[key]} {value}")
    return "\n".join(lines)
