import os


def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def _required_int_env(name: str) -> int:
    raw = _required_env(name)
    try:
        return int(raw)
    except ValueError as exc:
        raise RuntimeError(f"Environment variable {name} must be an integer, got: {raw!r}") from exc


def _parse_user_ids(raw: str) -> set[int]:
    ids: set[int] = set()
    for uid in raw.split(","):
        cleaned = uid.strip().strip('"').strip("'")
        if not cleaned:
            continue
        ids.add(int(cleaned))
    return ids


# --- Telegram ---
BOT_TOKEN = _required_env("BOT_TOKEN")

# Only these Telegram user IDs may use the bot at all.
# Comma-separated in the env var, e.g. "111111,222222"
ALLOWED_USER_IDS = _parse_user_ids(os.environ.get("ALLOWED_USER_IDS", ""))

# Private channel the bot forwards files into for permanent storage.
# The bot account must be an admin of this channel.
# e.g. -1001234567890
VAULT_CHANNEL_ID = _required_int_env("VAULT_CHANNEL_ID")

# --- Database ---
DATABASE_URL = _required_env("DATABASE_URL")

# --- Behavior defaults ---
DEFAULT_CAPTIONS_ENABLED = True
DEFAULT_ALBUM_GROUPING = True
SHARE_CODE_LENGTH = 8
SHARE_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I to avoid confusion

# Every generated code looks like FILEQQ_XXXXXXXX. The fixed prefix lets you
# (or the bot) recognize a pasted code at a glance without needing /open.
FILE_CODE_PREFIX = "FILEQQ_"
