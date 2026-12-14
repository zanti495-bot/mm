import os

from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
FLYER_API_KEY = os.getenv("FLYER_API_KEY", "").strip()
MAX_DURATION_SECONDS = 20 * 60
MAX_AUDIO_SIZE_BYTES = 49 * 1024 * 1024
DOWNLOAD_WORKERS = 2
MAX_PENDING_DOWNLOADS = 50

try:
    _inline_cache_channel_id = os.getenv("INLINE_CACHE_CHANNEL_ID", "").strip()
    INLINE_CACHE_CHANNEL_ID = (
        int(_inline_cache_channel_id) if _inline_cache_channel_id else None
    )
except ValueError as error:
    raise RuntimeError(
        "INLINE_CACHE_CHANNEL_ID в .env должен содержать числовой Telegram ID канала."
    ) from error

try:
    ADMIN_IDS = {
        int(value.strip())
        for value in os.getenv("ADMIN_IDS", "").split(",")
        if value.strip()
    }
except ValueError as error:
    raise RuntimeError(
        "ADMIN_IDS в .env должен содержать числовые Telegram ID."
    ) from error
