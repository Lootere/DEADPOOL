"""Feature 46 - Smart Auto Upload Notification & Weekly Digest engine.

Additive, display/delivery-only layer. It never changes indexing, search,
file delivery, premium checks, Feature 43 locks or Feature 45 unlocks.

The engine is split into pure helpers (unit-testable without Telegram/Mongo)
and async persistence/delivery helpers used by the bot.
"""
import asyncio
import hashlib
import html
import io
import logging
import os
import re
import urllib.parse
from copy import deepcopy
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from Lootere.utils.smart_search_engine import parse_smart_media_item

logger = logging.getLogger(__name__)

SETTINGS_KEY = "FEATURE46_NOTIFICATION_SETTINGS"
SETTINGS_CACHE_TTL = 15
MAX_CAPTION_LENGTH = 3900
MAX_MESSAGE_LENGTH = 3800
DEFAULT_BATCH_WINDOW = 300
MAX_BATCH_WINDOW = 3600
# Feature 46 upgrade: responsive grouping. A new upload restarts the quiet
# window (default 60s); the batch is forced out after max wait (default 120s)
# no matter how many uploads keep arriving.
DEFAULT_QUIET_WINDOW = 60
DEFAULT_MAX_WAIT = 120
MIN_QUIET_WINDOW = 10
MIN_MAX_WAIT = 20
MAX_DELIVERY_ATTEMPTS = 5
WORKER_INTERVAL = 5
# Hard caps so a slow/stalled Telegram photo upload can never wedge the single
# delivery worker. Text delivery is attempted as soon as the poster attempt
# ends, whether it succeeded, failed or timed out.
POSTER_ATTEMPT_TIMEOUT = 20
DELIVERY_ATTEMPT_TIMEOUT = 60
WORKER_CYCLE_TIMEOUT = 300

EVENTS_COLLECTION = "notification_events"
DELIVERIES_COLLECTION = "notification_deliveries"
BATCHES_COLLECTION = "notification_batches"
METADATA_COLLECTION = "notification_metadata_cache"
DIGESTS_COLLECTION = "weekly_digest_history"
AUDIT_COLLECTION = "notification_audit_log"
MOVIE_QUALITY_BATCHES_COLLECTION = "movie_quality_batches"

# Premium OTT-style movie notification layout (matches reference design).
DEFAULT_MOVIE_TEMPLATE = (
    "<b>New File Added</b>\n\n"
    "🍿 <b>TITLE:</b> {title_line}\n"
    "{rating_line}"
    "{genre_block}"
    "{runtime_block}"
    "{language_block}"
    "{director_block}"
    "{cast_block}"
    "{quality_block}"
    "{story_block}"
)

# Premium OTT-style series notification layout with season-wise Episode Tracker.
DEFAULT_SERIES_TEMPLATE = (
    "<b>New Series Episodes Added</b>\n\n"
    "📺 <b>TITLE:</b> {title_line}\n"
    "{rating_line}"
    "{genre_block}"
    "{language_block}"
    "{quality_block}"
    "{tracker_block}"
    "{story_block}"
)

LEGACY_MOVIE_TEMPLATES = {
    (
        "<b>🔥 NEW MOVIE DROP</b>\n"
        "<b>━━━━━━━━━━━━━━━━━━</b>\n\n"
        "<b>🎬 {title_line}</b>\n\n"
        "{rating_line}{imdb_line}"
        "{genre_block}{language_block}{quality_block}"
        "{runtime_block}{certification_block}"
        "{story_block}{spoiler_block}"
        "<b>━━━━━━━━━━━━━━━━━━</b>\n"
        "<i>POWERED BY RKMOVIESZIP</i>"
    ),
    (
        "<b>🎬 NEW MOVIE ADDED</b>\n\n"
        "<b>{title_line}</b>\n"
        "{rating_line}{genre_line}{language_line}{quality_line}{description_line}"
    ),
}

LEGACY_SERIES_TEMPLATES = {
    (
        "<b>🚀 NEW SERIES DROP</b>\n"
        "<b>━━━━━━━━━━━━━━━━━━</b>\n\n"
        "<b>🎬 {title_line}</b>\n\n"
        "{rating_line}{imdb_line}"
        "{genre_block}{language_block}{quality_block}{runtime_block}"
        "{tracker_block}"
        "{story_block}"
        "<b>━━━━━━━━━━━━━━━━━━</b>\n"
        "<i>POWERED BY RKMOVIESZIP</i>"
    ),
    (
        "<b>📺 NEW SERIES EPISODES ADDED</b>\n\n"
        "<b>{title_line}</b>\n"
        "{rating_line}{genre_line}{language_line}{quality_line}{description_line}"
        "{new_episodes_block}\n<b>Total New Episodes: {episode_count}</b>"
    ),
}

DEFAULT_DIGEST_TEMPLATE = (
    "<b>🔥 RKMOVIESZIP WEEKLY UPLOAD REPORT</b>\n"
    "📅 {period}\n\n"
    "🎬 Movies: {movie_count}\n"
    "📺 Series: {series_count}\n"
    "📁 Episodes: {episode_count}\n"
    "📦 Total New Files: {file_count}\n"
    "{sections}"
)

_CHANNEL_DEFAULT = str(
    (os.environ.get("POST_CHANNELS", "-1002023191399").split(",") or [""])[0].strip()
)
_GROUP_DEFAULT = str(os.environ.get("AUTO_NOTIFY_GROUP_ID", "") or "")
_GROUP_URL_DEFAULT = str(os.environ.get("AUTO_NOTIFY_GROUP_URL", "") or "")
# Second CTA on every upload notification: always points at the public update
# channel. Kept configurable so an admin can point it elsewhere if needed.
_CHANNEL_URL_DEFAULT = str(
    os.environ.get("CHNL_LNK", "https://t.me/rkmovieszip") or "https://t.me/rkmovieszip"
)
BOT_TIMEZONE = os.environ.get("TIMEZONE", "Asia/Kolkata") or "Asia/Kolkata"

DEFAULT_SETTINGS: Dict[str, Any] = {
    "enabled": True,
    "channel_id": _CHANNEL_DEFAULT,
    "channel_enabled": bool(_CHANNEL_DEFAULT),
    "group_id": _GROUP_DEFAULT,
    "group_enabled": bool(_GROUP_DEFAULT),
    "button_text": "GET NOW",
    "button_url": _GROUP_URL_DEFAULT,
    # Two-button upload notification: GET FILE (resolved file/group link) and
    # UPDATE CHANNEL (public channel). The legacy single-button keys above are
    # kept for backwards compatibility and direct deliveries.
    "primary_button_text": "GET FILE",
    "channel_button_text": "UPDATE CHANNEL",
    "channel_button_url": _CHANNEL_URL_DEFAULT,
    "movie_button_url": "",
    "series_button_url": "",
    "movie_caption_template": DEFAULT_MOVIE_TEMPLATE,
    "series_caption_template": DEFAULT_SERIES_TEMPLATE,
    "digest_caption_template": DEFAULT_DIGEST_TEMPLATE,
    "digest_button_text": "VIEW ALL UPLOADS",
    "batch_window_seconds": DEFAULT_BATCH_WINDOW,
    "digest_enabled": True,
    "digest_time": "21:00",
    "timezone": BOT_TIMEZONE or "Asia/Kolkata",
    "poster_enabled": True,
    "fallback_poster": "",
    "imdb_timeout": 12,
    "metadata_cache_days": 7,
    "metadata_failure_cache_minutes": 60,
    "max_delivery_attempts": MAX_DELIVERY_ATTEMPTS,
    "digest_last_published_at": "",
    # Movie quality grouping settings
    "movie_quality_grouping": True,
    "series_episode_grouping": True,
    "movie_batch_window_seconds": DEFAULT_BATCH_WINDOW,
    "series_batch_window_seconds": DEFAULT_BATCH_WINDOW,
    # Responsive quiet-window / hard max wait (seconds). The quiet window is
    # restarted by every new matching upload; max_wait is measured from the
    # first event in the batch and can never be extended.
    "movie_quiet_window_seconds": DEFAULT_QUIET_WINDOW,
    "movie_max_wait_seconds": DEFAULT_MAX_WAIT,
    "series_quiet_window_seconds": DEFAULT_QUIET_WINDOW,
    "series_max_wait_seconds": DEFAULT_MAX_WAIT,
    "late_quality_update_policy": "edit",
    "late_episode_update_policy": "edit",
    "description_length": "compact",
    "poster_layout": "landscape",
}

_db_handle = None
_worker_task = None
_settings_cache: Dict[str, Any] = {"value": None, "expires": 0.0}
_TECHNICAL_CLEAN_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:web[\s._-]*dl|webrip|blu[\s._-]*ray|bdrip|hdrip|"
    r"hdtv|x264|x265|hevc|avc|hdr(?:10)?|aac\d*|eac3|ac3|dts|atmos)(?![A-Za-z0-9])"
)
_INVITE_RE = re.compile(r"(https?://)?t\.me/(\+|joinchat/)[A-Za-z0-9_-]+")


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------
def _now() -> datetime:
    return datetime.now(dt_timezone.utc)


def safe_error_text(value: Any, limit: int = 300) -> str:
    """Return a log-safe error string (no private invite links)."""
    text = str(value or "").strip()
    text = _INVITE_RE.sub("t.me/<hidden-invite>", text)
    text = re.sub(r"bot[0-9]+:[A-Za-z0-9_-]+", "bot<redacted>", text)
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def get_timezone(name: str):
    name = str(name or BOT_TIMEZONE or "Asia/Kolkata")
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:
        try:
            import pytz

            return pytz.timezone(name)
        except Exception:
            from zoneinfo import ZoneInfo

            return ZoneInfo("UTC")


def parse_hhmm(value: str) -> Tuple[int, int]:
    match = re.match(r"^\s*([01]?\d|2[0-3]):([0-5]\d)\s*$", str(value or ""))
    if not match:
        return 21, 0
    return int(match.group(1)), int(match.group(2))


def validate_button_url(url: Any) -> bool:
    """Validate CTA URLs. Only http(s) links are accepted."""
    text = str(url or "").strip()
    if not text or any(ch.isspace() for ch in text):
        return False
    lower = text.lower()
    if lower.startswith(("javascript:", "data:", "file:", "tg:")):
        return False
    if not lower.startswith(("http://", "https://")):
        return False
    try:
        from urllib.parse import urlsplit

        parts = urlsplit(text)
    except Exception:
        return False
    if not parts.scheme or not parts.netloc:
        return False
    host = parts.netloc.lower()
    if "t.me" in host or "telegram.me" in host or "telegram.dog" in host:
        return bool(parts.path.strip("/") or parts.query)
    return True


def normalize_button_text(value: Any, default: str = "GET NOW") -> str:
    text = " ".join(str(value or "").split()).strip()
    if not text:
        return default
    return text[:64]


def _build_getfile_slug(title: Any) -> str:
    cleaned = clean_metadata_value(title)
    if not cleaned:
        return ""
    slug = re.sub(r"[^A-Za-z0-9]+", "-", cleaned).strip("-").lower()
    return slug[:48].strip("-")


def _resolve_button_url(
    settings: Dict[str, Any],
    kind: str,
    bot=None,
    title: str = "",
) -> str:
    candidates = []
    if kind == "movie":
        candidates.append(settings.get("movie_button_url"))
    elif kind == "series":
        candidates.append(settings.get("series_button_url"))
    candidates.append(settings.get("button_url"))
    candidates.append(_GROUP_URL_DEFAULT)
    for candidate in candidates:
        if validate_button_url(candidate):
            return str(candidate).strip()
    username = getattr(bot, "username", None) if bot is not None else None
    if not username:
        try:
            from utils import temp

            username = temp.U_NAME
        except Exception:
            username = ""
    if username:
        clean_user = str(username).lstrip("@")
        slug = _build_getfile_slug(title)
        if slug and kind in {"movie", "series"}:
            return f"https://t.me/{clean_user}?start=getfile-{slug}"
        return f"https://t.me/{clean_user}"
    return ""


def classify_telegram_error(error: Any) -> str:
    """Return 'permanent', 'flood' or 'transient' for a Telegram error."""
    name = type(error).__name__
    text_upper = str(error or "").upper()
    if name == "FloodWait" or "FLOOD_WAIT" in text_upper or "FLOODWAIT" in text_upper:
        return "flood"
    permanent = {
        "ChatAdminRequired",
        "ChatWriteForbidden",
        "ChannelInvalid",
        "ChannelPrivate",
        "ChatNotFound",
        "PeerIdInvalid",
        "UserBannedInChannel",
        "UserNotParticipant",
        "UsernameInvalid",
        "UsernameNotModified",
        "MessageTooLong",
        "MediaCaptionTooLong",
        "BotMethodInvalid",
        "MessageIdInvalid",
        "MessageEditTimeExpired",
        "MessageAuthorRequired",
        "MessageNotFound",
    }
    if name in permanent:
        return "permanent"
    permanent_tokens = (
        "MESSAGE_ID_INVALID",
        "MESSAGE_EDIT_TIME_EXPIRED",
        "MESSAGE_TO_EDIT_NOT_FOUND",
        "MESSAGE TO EDIT NOT FOUND",
        "MESSAGE CAN'T BE EDITED",
        "MESSAGE CANNOT BE EDITED",
        "CHAT_ADMIN_REQUIRED",
        "CHAT_WRITE_FORBIDDEN",
        "CHANNEL_INVALID",
        "CHANNEL_PRIVATE",
        "PEER_ID_INVALID",
    )
    if any(token in text_upper for token in permanent_tokens):
        return "permanent"
    return "transient"


def retry_delay_seconds(attempts: int) -> int:
    attempts = max(0, int(attempts))
    return min(3600, 30 * (2 ** attempts))


def clean_metadata_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple, set)):
        value = ", ".join(str(item) for item in value if item is not None)
    text = html.unescape(str(value)).strip()
    text = re.sub(r"<[^>]+>", " ", text)
    text = " ".join(text.split())
    # Collapse repeated commas or trailing/leading punctuation artifacts
    text = re.sub(r"(?:\s*,\s*)+", ", ", text)
    text = text.strip(" ,;|•")
    if text.lower() in {"none", "null", "n/a", "na", "nan", "-", ""}:
        return ""
    return text


def _truncate_text(value: str, limit: int = 400) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(" ,.;:-")
    return (cut or text[:limit].rstrip()) + "…"


def escape_text(value: Any) -> str:
    return html.escape(clean_metadata_value(value), quote=False)


def _is_legacy_movie_template(template: Any) -> bool:
    if not template or not isinstance(template, str):
        return True
    if template in LEGACY_MOVIE_TEMPLATES:
        return True
    if (
        "NEW MOVIE UPLOAD" in template
        or "NEW SERIES UPLOAD" in template
        or "NEW MOVIE ADDED" in template
        or "New Movie Added" in template
    ):
        return True
    if "New File Added" not in template and "{title}" not in template:
        return True
    return False


def _is_legacy_series_template(template: Any) -> bool:
    if not template or not isinstance(template, str):
        return True
    if template in LEGACY_SERIES_TEMPLATES:
        return True
    if (
        "NEW SERIES UPLOAD" in template
        or "NEW SERIES EPISODES ADDED" in template
        or "Total New Episodes" in template
    ):
        return True
    if "{new_episodes_block}" in template and "{tracker_block}" not in template:
        return True
    if "New Series Episodes Added" not in template and "{series_title}" not in template:
        return True
    return False


_TRAILING_TITLE_NOISE_RE = re.compile(
    r"(?i)\s+(?:dual\s+audio|multi\s+audio|complete(?:\s+season)?|full\s+season|"
    r"all\s+episodes|season\s+pack|web\s*dl|webrip|bluray|hdrip|bdrip|dvdrip|"
    r"x264|x265|hevc|10bit|esubs?|subtitles?|uncut|extended|remastered|org)$"
)


def _normalized_title_core(title: Any) -> str:
    text = clean_metadata_value(title)
    if not text:
        return ""
    # Strip trailing parenthesized/bracketed release years like "Ashram (2020)" or "Ashram [2020]"
    text = re.sub(r"[\(\[\{]\s*(?:19\d{2}|20\d{2})\s*[\)\]\}]\s*$", "", text).strip()
    text = re.sub(r"\s+(?:19\d{2}|20\d{2})\s*$", "", text).strip()
    core = " ".join(re.sub(r"[^a-z0-9]+", " ", text.casefold()).split())
    while True:
        stripped = _TRAILING_TITLE_NOISE_RE.sub("", core).strip()
        if stripped and stripped != core:
            core = stripped
        else:
            break
    return core


def series_key(title: Any) -> str:
    return _normalized_title_core(title) or " ".join(
        re.sub(r"[^a-z0-9]+", " ", str(title or "").casefold()).split()
    )


def logical_movie_id(
    event: Dict[str, Any], metadata: Optional[Dict[str, Any]] = None
) -> str:
    """Stable identity for one movie, independent of quality, language, codec, or tags.

    Same normalized title and year (+ external metadata_id when available) always map
    to ONE logical movie notification so multiple qualities (480p/720p/1080p/4K) and
    audio tracks (Hindi/Tamil/Dual Audio) merge into and update that single notification.
    """
    title = clean_metadata_value(event.get("title")) or _file_stem(event.get("file_name", ""))
    year = clean_metadata_value(event.get("year")) or clean_metadata_value(
        (metadata or {}).get("year")
    )
    if not year:
        m = re.search(
            r"\b(19\d{2}|20\d{2})\b",
            str(event.get("title") or event.get("file_name") or ""),
        )
        if m:
            year = m.group(1)
    metadata_id = clean_metadata_value(
        event.get("metadata_id")
        or event.get("imdb_id")
        or (metadata or {}).get("metadata_id")
        or (metadata or {}).get("imdb_id")
    )
    parts = ["movie", _normalized_title_core(title) or series_key(title), year, metadata_id]
    return "|".join(part for part in parts if part)


def logical_series_id(event: Dict[str, Any]) -> str:
    """Stable identity for one series season (grouped by normalized series title + season)."""
    title = clean_metadata_value(event.get("title")) or _file_stem(event.get("file_name", ""))
    season = event.get("season")
    season_num = int(season) if season is not None else 1
    season_token = f"s{season_num:02d}"
    return "|".join(["series", _normalized_title_core(title) or series_key(title), season_token])


def logical_episode_id(event: Dict[str, Any]) -> str:
    """Stable identity for one episode within a series season (series_id + season + episode)."""
    base_series = logical_series_id(event)
    episode = event.get("episode")
    if episode is None:
        m = re.search(r"E\s*(\d{1,4})", str(event.get("episode_code") or ""), re.IGNORECASE)
        if m:
            episode = int(m.group(1))
    if episode is not None:
        return f"{base_series}|e{int(episode):02d}"
    return f"{base_series}|pack"


def _file_stem(file_name: str) -> str:
    from Lootere.utils.smart_search_engine import clean_promotional_filename

    cleaned = clean_promotional_filename(str(file_name or ""))
    cleaned = _TECHNICAL_CLEAN_RE.sub(" ", cleaned)
    return " ".join(cleaned.split()).strip(" -_.:|[](){}") or str(file_name or "Media File")


def build_event_id(source_db: str, media: Any) -> str:
    unique = (
        getattr(media, "file_unique_id", None)
        or getattr(media, "file_id", None)
        or getattr(media, "file_name", "")
    )
    ident = f"{source_db}|{unique}"
    return "evt_" + hashlib.sha256(ident.encode("utf-8", "ignore")).hexdigest()[:24]


def build_event(media: Any, source_db: str = "primary") -> Dict[str, Any]:
    file_name = str(getattr(media, "file_name", "") or "")
    caption_raw = str(getattr(media, "caption", "") or "")
    try:
        size = int(getattr(media, "file_size", 0) or 0)
    except (TypeError, ValueError):
        size = 0
    parsed = parse_smart_media_item(file_name, file_size=size, caption=caption_raw)
    title = clean_metadata_value(parsed.title) or _file_stem(file_name)
    year = parsed.year
    quality = parsed.quality
    language = parsed.language
    season = parsed.season
    episode = parsed.episode
    episode_code = parsed.episode_code
    category = parsed.category

    # Fallback to media caption if filename omitted year or quality
    if caption_raw and (not year or not quality):
        cap_parsed = parse_smart_media_item(caption_raw, file_size=size)
        if not year and cap_parsed.year:
            year = cap_parsed.year
        if not quality and cap_parsed.quality:
            quality = cap_parsed.quality
        if not language and cap_parsed.language:
            language = cap_parsed.language

    if category == "series":
        if season is None:
            season = 1
        if episode is not None and not episode_code:
            episode_code = f"E{int(episode):02d} S{int(season):02d}"
        elif episode is not None and re.fullmatch(r"E\d+", str(episode_code or ""), re.I):
            episode_code = f"E{int(episode):02d} S{int(season):02d}"
        elif not episode_code:
            episode_code = f"S{int(season):02d}"

    now = _now()
    event_doc: Dict[str, Any] = {
        "event_id": build_event_id(source_db, media),
        "file_id": str(getattr(media, "file_id", "") or ""),
        "source_db": source_db,
        "category": category,
        "title": title,
        "year": year,
        "season": season,
        "episode": episode,
        "episode_code": episode_code,
        "quality": quality,
        "language": language,
        "file_name": file_name,
        "file_size": size,
        "series_key": series_key(title),
        "state": "PENDING",
        "indexed_at": now,
        "created_at": now,
        "updated_at": now,
    }
    if category == "series":
        event_doc["episode_id"] = logical_episode_id(event_doc)
    return event_doc


def episode_sort_key(code: Any) -> Tuple[int, int, str]:
    match = re.search(r"E(\d+)\s*S(\d+)", str(code or ""), re.IGNORECASE)
    if match:
        return int(match.group(2)), int(match.group(1)), str(code)
    match = re.search(r"S(\d+)\s*E(\d+)", str(code or ""), re.IGNORECASE)
    if match:
        return int(match.group(1)), int(match.group(2)), str(code)
    match_ep = re.search(r"E(\d+)", str(code or ""), re.IGNORECASE)
    if match_ep:
        return 1, int(match_ep.group(1)), str(code)
    return 999, 999, str(code)


def chunk_episodes(episodes: Sequence[str], per_page: int = 35) -> List[List[str]]:
    ordered = sorted({str(ep) for ep in episodes if str(ep or "").strip()}, key=episode_sort_key)
    if not ordered:
        return [[]]
    return [ordered[i: i + per_page] for i in range(0, len(ordered), per_page)]


def _quality_sort_key(value: str) -> Tuple[int, str]:
    match = re.search(r"(\d{3,4})\s*p", str(value or ""), re.IGNORECASE)
    if match:
        return int(match.group(1)), str(value)
    if re.search(r"\b4\s*k\b", str(value or ""), re.IGNORECASE):
        return 2160, str(value)
    return 9999, str(value)


def _safe_format(template: str, values: Dict[str, Any]) -> str:
    class SafeDict(dict):
        def __missing__(self, key):
            return ""

    try:
        return str(template or "").format_map(SafeDict(values))
    except Exception:
        return str(template or "")


def tidy_caption(text: str) -> str:
    lines = [line.rstrip() for line in str(text or "").splitlines()]
    cleaned: List[str] = []
    for line in lines:
        if not line.strip():
            if cleaned and cleaned[-1] == "":
                continue
            cleaned.append("")
        else:
            cleaned.append(line)
    while cleaned and cleaned[0] == "":
        cleaned.pop(0)
    while cleaned and cleaned[-1] == "":
        cleaned.pop()
    return "\n".join(cleaned)


def paginate_text(text: str, limit: int = MAX_MESSAGE_LENGTH) -> List[str]:
    """Split text into <=limit chunks without dropping any line."""
    limit = max(200, int(limit))
    lines = str(text or "").splitlines()
    pages: List[str] = []
    current: List[str] = []
    length = 0
    for line in lines:
        while len(line) > limit:
            head, line = line[:limit], line[limit:]
            if current:
                pages.append("\n".join(current))
                current, length = [], 0
            pages.append(head)
        add = len(line) + (1 if current else 0)
        if current and length + add > limit:
            pages.append("\n".join(current))
            current, length = [], 0
        current.append(line)
        length += len(line) + (1 if len(current) > 1 else 0)
    if current:
        pages.append("\n".join(current))
    return [page for page in pages if page.strip()] or [""]


def _with_page_numbers(pages: List[str]) -> List[str]:
    if len(pages) <= 1:
        return pages
    total = len(pages)
    return [f"<i>(Page {index}/{total})</i>\n{page}" for index, page in enumerate(pages, 1)]


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------
def _metadata_matches(event: Dict[str, Any], metadata: Dict[str, Any]) -> bool:
    if not metadata:
        return False
    event_title = _normalized_title_core(event.get("title"))
    meta_title = _normalized_title_core(metadata.get("title"))
    if event_title and meta_title:
        if event_title not in meta_title and meta_title not in event_title:
            event_tokens = set(event_title.split())
            meta_tokens = set(meta_title.split())
            union = event_tokens | meta_tokens
            overlap = len(event_tokens & meta_tokens) / len(union) if union else 0
            if overlap < 0.6:
                return False
    event_year = str(event.get("year") or "")
    meta_year = clean_metadata_value(metadata.get("year"))
    if event_year and meta_year and event_year.isdigit() and meta_year.isdigit():
        ev_y = int(event_year)
        mt_y = int(meta_year)
        if event.get("category") == "series":
            # A series premiere year on IMDb can precede a new season/episode upload year
            if mt_y > ev_y + 1 or (ev_y - mt_y) > 15:
                return False
        else:
            if abs(ev_y - mt_y) > 1:
                return False
    kind = clean_metadata_value(metadata.get("kind")).lower()
    if kind:
        if event.get("category") == "series":
            if "series" not in kind:
                return False
        elif "series" in kind:
            return False
    return True


def normalize_metadata(metadata: Any) -> Dict[str, Any]:
    if not isinstance(metadata, dict):
        return {}
    normalized: Dict[str, Any] = {}
    for key in (
        "title",
        "year",
        "rating",
        "genres",
        "plot",
        "poster",
        "backdrop",
        "imdb_id",
        "languages",
        "runtime",
        "director",
        "cast",
        "certificates",
        "kind",
    ):
        value = clean_metadata_value(metadata.get(key))
        if value:
            normalized[key] = value
    for url_key in ("poster", "backdrop"):
        url_val = normalized.get(url_key, "")
        if url_val and not url_val.lower().startswith(("http://", "https://")):
            normalized.pop(url_key, None)
    if normalized.get("backdrop"):
        normalized["poster"] = normalized["backdrop"]
    return normalized


def metadata_cache_key(event: Dict[str, Any]) -> str:
    parts = [
        str(event.get("category") or ""),
        _normalized_title_core(event.get("title")),
        str(event.get("year") or ""),
    ]
    imdb_id = clean_metadata_value(event.get("imdb_id"))
    if imdb_id:
        parts.append(imdb_id)
    return "|".join(parts)


async def _lookup_cinemagoer(
    event: Dict[str, Any], settings: Dict[str, Any]
) -> Tuple[Dict[str, Any], str]:
    """Original provider path, kept as a fallback for backwards compatibility."""
    title = clean_metadata_value(event.get("title"))
    if not title:
        return {}, "empty title"
    query = f"{title} {event.get('year')}" if event.get("year") else title
    timeout = max(3, int(settings.get("imdb_timeout") or 12))
    try:
        from utils import get_poster

        raw = await asyncio.wait_for(get_poster(query), timeout=timeout)
    except asyncio.TimeoutError:
        return {}, "cinemagoer timeout"
    except Exception as exc:
        return {}, f"cinemagoer error: {safe_error_text(exc)}"

    metadata = normalize_metadata(raw)
    if not metadata:
        return {}, "cinemagoer returned no metadata"
    if not _metadata_matches(event, metadata):
        return {}, "cinemagoer match rejected"
    return metadata, ""


async def _lookup_public_imdb(
    event: Dict[str, Any], settings: Dict[str, Any]
) -> Tuple[Dict[str, Any], str]:
    """Same-provider fallback: IMDb suggestion search + GraphQL details."""
    title = clean_metadata_value(event.get("title"))
    if not title:
        return {}, "empty title"
    try:
        from Lootere.utils import imdb_metadata

        timeout = max(3, int(settings.get("imdb_timeout") or 12))
        metadata, reason = await imdb_metadata.lookup(
            title=title,
            year=event.get("year"),
            category=event.get("category") or "movie",
            imdb_id=event.get("imdb_id") or "",
            timeout=timeout,
        )
    except Exception as exc:
        return {}, f"imdb provider error: {safe_error_text(exc)}"

    metadata = normalize_metadata(metadata)
    if not metadata:
        return {}, reason or "imdb returned no metadata"
    if not _metadata_matches(event, metadata):
        return {}, "imdb match rejected"
    return metadata, ""


async def _poster_from_search_provider(
    event: Dict[str, Any], settings: Dict[str, Any]
) -> str:
    """Reuse the provider that already powers search-result posters, ONLY when verified.

    Never returns a poster unless the returned metadata strictly matches the
    uploaded event's title, year, and category.
    """
    title = clean_metadata_value(event.get("title"))
    if not title:
        return ""
    query = f"{title} {event.get('year')}".strip() if event.get("year") else title
    timeout = max(3, int(settings.get("imdb_timeout") or 12))
    try:
        from utils import get_poster

        raw = await asyncio.wait_for(get_poster(query), timeout=timeout)
    except asyncio.TimeoutError:
        logger.info("Poster search fallback timed out for %r", title)
        return ""
    except Exception as exc:
        logger.info("Poster search fallback failed for %r: %s", title, safe_error_text(exc))
        return ""
    if not isinstance(raw, dict):
        return ""
    normalized_raw = normalize_metadata(raw)
    if not _metadata_matches(event, normalized_raw):
        logger.info(
            "Poster search fallback rejected for %r: title/year mismatch (%r)",
            title,
            normalized_raw.get("title"),
        )
        return ""
    poster = clean_metadata_value(normalized_raw.get("poster"))
    if poster and poster.lower().startswith(("http://", "https://")):
        return poster
    return ""


async def resolve_metadata(event: Dict[str, Any], settings: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve IMDb metadata, recording the exact failure reason on the event.

    Metadata always resolves *before* the payload is built.  When a lookup
    fails the notification is still delivered without the missing fields, and a
    later lookup never edits or re-sends an already delivered post, so retries
    can never publish a duplicate notification.
    """
    handle = _database()
    cache_key = metadata_cache_key(event)
    now = _now()
    event["metadata_error"] = ""
    event["metadata_source"] = ""

    if handle is not None and cache_key:
        try:
            cached = await handle[METADATA_COLLECTION].find_one(
                {"cache_key": cache_key, "expires_at": {"$gt": now}}
            )
            if cached is not None:
                cached_metadata = normalize_metadata(cached.get("metadata"))
                if cached_metadata and (
                    cached.get("overridden") or _metadata_matches(event, cached_metadata)
                ):
                    event["metadata_source"] = cached.get("source") or "cache"
                    return cached_metadata
                if cached.get("last_error"):
                    event["metadata_error"] = cached["last_error"]
                    return {}
        except Exception:
            logger.debug("Metadata cache read failed", exc_info=True)

    metadata: Dict[str, Any] = {}
    source = ""
    reasons: List[str] = []

    # The public IMDb path is tried first: it has strict title/type/year
    # matching and returns real details in the current IMDb environment.
    imdb_metadata, imdb_reason = await _lookup_public_imdb(event, settings)
    if imdb_metadata:
        metadata, source = imdb_metadata, "imdb"
    elif imdb_reason:
        reasons.append(imdb_reason)

    # Legacy Cinemagoer path remains as a fallback, never as the only source.
    if not metadata:
        cinemagoer_metadata, cinemagoer_reason = await _lookup_cinemagoer(event, settings)
        if cinemagoer_metadata:
            metadata, source = cinemagoer_metadata, "cinemagoer"
        elif cinemagoer_reason:
            reasons.append(cinemagoer_reason)

    if not metadata:
        event["metadata_error"] = "; ".join(reason for reason in reasons if reason)[:300]
        logger.info(
            "Notification metadata unavailable for %r (%s)",
            clean_metadata_value(event.get("title")),
            event["metadata_error"] or "unknown reason",
        )
    else:
        event["metadata_source"] = source
        if not clean_metadata_value(metadata.get("poster")):
            fallback_poster = await _poster_from_search_provider(event, settings)
            if fallback_poster:
                metadata["poster"] = fallback_poster
                logger.info(
                    "Poster resolved via search provider for %r",
                    clean_metadata_value(event.get("title")),
                )
        logger.info(
            "Metadata resolved via %s for %r (poster=%s)",
            source,
            clean_metadata_value(event.get("title")),
            _poster_label(metadata.get("poster")) or "none",
        )

    if handle is not None and cache_key:
        try:
            days = max(1, int(settings.get("metadata_cache_days") or 7))
            minutes = max(5, int(settings.get("metadata_failure_cache_minutes") or 60))
            expires = (
                now + timedelta(days=days) if metadata else now + timedelta(minutes=minutes)
            )
            await handle[METADATA_COLLECTION].update_one(
                {"cache_key": cache_key},
                {
                    "$set": {
                        "cache_key": cache_key,
                        "metadata": metadata or None,
                        "expires_at": expires,
                        "updated_at": now,
                        "source": source,
                        "last_error": "" if metadata else event["metadata_error"],
                    }
                },
                upsert=True,
            )
        except Exception:
            logger.debug("Metadata cache write failed", exc_info=True)
    return metadata


# ---------------------------------------------------------------------------
# Caption building
# ---------------------------------------------------------------------------
def _pick_language(event: Dict[str, Any], metadata: Dict[str, Any]) -> str:
    value = clean_metadata_value(event.get("language"))
    if value:
        return value
    languages = clean_metadata_value(metadata.get("languages"))
    if not languages:
        return ""
    first = re.split(r"[,/|+]", languages)[0].strip()
    return first[:40]


def _display_title(event: Dict[str, Any], metadata: Dict[str, Any]) -> str:
    return (
        clean_metadata_value(metadata.get("title"))
        or clean_metadata_value(event.get("title"))
        or _file_stem(event.get("file_name", ""))
    )


def description_limit(settings: Dict[str, Any]) -> int:
    """Compact by default; never longer than the caption limit."""
    mode = str(settings.get("description_length") or "compact").lower()
    if mode == "short":
        return 160
    if mode == "long":
        return 600
    return 260


def _merge_qualities(event: Dict[str, Any], events: Sequence[Dict[str, Any]]) -> str:
    """Distinct quality labels for one logical item, widest first."""
    values = {clean_metadata_value(event.get("quality"))}
    for other in events:
        if other is event:
            continue
        # Same logical movie/season -> collect quality variants.
        if (
            not event.get("logical_id")
            or not other.get("logical_id")
            or other.get("logical_id") == event.get("logical_id")
        ):
            values.add(clean_metadata_value(other.get("quality")))
    ordered = sorted({value for value in values if value}, key=_quality_sort_key, reverse=True)
    return " • ".join(ordered)


def _split_terms(value: Any) -> List[str]:
    """Split a comma/pipe/slash/bullet separated metadata value into clean terms."""
    text = clean_metadata_value(value)
    if not text:
        return []
    terms: List[str] = []
    seen_lower = set()
    for raw in re.split(r"[,/|•+]+", text):
        term = clean_metadata_value(raw).strip(" -–—•")
        if term and term.lower() not in seen_lower:
            terms.append(term)
            seen_lower.add(term.lower())
    return terms


def _join_bullets(value: Any) -> str:
    """Render terms as ``A • B • C`` with duplicates and empties removed."""
    return " • ".join(_split_terms(value))


def _join_commas(value: Any) -> str:
    """Render terms as ``A, B, C`` with duplicates and empties removed."""
    return ", ".join(_split_terms(value))


def _language_display(
    event: Dict[str, Any],
    metadata: Dict[str, Any],
    all_events: Optional[Sequence[Dict[str, Any]]] = None,
) -> str:
    """All known languages as ``A, B``, merging multi-language uploads in the same batch."""
    event_lang_terms: List[str] = []
    seen_lower = set()
    for item in (all_events or [event]):
        for term in _split_terms(item.get("language")):
            if term.lower() not in seen_lower:
                event_lang_terms.append(term)
                seen_lower.add(term.lower())

    meta_lang_terms = _split_terms(metadata.get("languages"))
    # If multiple distinct language files were uploaded in the batch, merge them all.
    if len(event_lang_terms) > 1:
        for term in meta_lang_terms:
            if term.lower() not in seen_lower:
                event_lang_terms.append(term)
                seen_lower.add(term.lower())
        return ", ".join(event_lang_terms)

    if meta_lang_terms:
        return ", ".join(meta_lang_terms)
    return ", ".join(event_lang_terms)


def _label_block(label: str, value: str, quote: bool = False) -> str:
    """Underlined section label followed by its value (and a blank line).

    Returns an empty string when there is no value, so an unavailable field is
    omitted cleanly instead of leaving an orphan heading.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    body = f"<blockquote><i>{text}</i></blockquote>" if quote else text
    return f"<u>{label}</u>\n{body}\n\n"


def _field_line(emoji: str, label: str, value: str) -> str:
    """Single-line OTT metadata field (e.g. ``🎭 <b>GENRES:</b> Action, Thriller\\n``)."""
    text = str(value or "").strip()
    if not text:
        return ""
    return f"{emoji} <b>{label}:</b> {text}\n"


def episode_display_label(code: Any) -> str:
    """Compact episode label for the tracker strip (``E01 S01`` -> ``E01``)."""
    text = clean_metadata_value(code)
    if not text:
        return ""
    match = re.search(r"E\s*(\d{1,4})", text, re.IGNORECASE)
    if match:
        return f"E{int(match.group(1)):02d}"
    return text


def episode_tracker_label(code: Any) -> str:
    """Readable episode label for the Episode Tracker (``E01 S01`` -> ``Episode 01``)."""
    text = clean_metadata_value(code)
    if not text:
        return ""
    match = re.search(r"E\s*(\d{1,4})", text, re.IGNORECASE)
    if match:
        num = int(match.group(1))
        return f"Episode {num:02d} (E{num:02d})"
    return text


def episode_strip(codes: Sequence[str]) -> str:
    """One-line episode list, e.g. ``E01 • E02 • E03``."""
    labels: List[str] = []
    for code in codes:
        label = episode_display_label(code)
        if label and label not in labels:
            labels.append(label)
    return " • ".join(labels)


def build_movie_caption(
    event: Dict[str, Any],
    metadata: Optional[Dict[str, Any]],
    settings: Dict[str, Any],
    all_events: Optional[Sequence[Dict[str, Any]]] = None,
) -> str:
    metadata = metadata or {}
    all_events = all_events or [event]
    title = _display_title(event, metadata)
    year = clean_metadata_value(event.get("year")) or clean_metadata_value(metadata.get("year"))
    rating = clean_metadata_value(metadata.get("rating"))
    imdb_id = clean_metadata_value(metadata.get("imdb_id"))
    genre = clean_metadata_value(metadata.get("genres"))
    quality = _merge_qualities(event, all_events) or clean_metadata_value(event.get("quality"))
    runtime = clean_metadata_value(metadata.get("runtime"))
    director = clean_metadata_value(metadata.get("director"))
    cast = clean_metadata_value(metadata.get("cast"))
    certification = clean_metadata_value(metadata.get("certificates"))
    description = _truncate_text(
        clean_metadata_value(metadata.get("plot")), description_limit(settings)
    )
    version_count = sum(
        1
        for item in all_events
        if item.get("quality")
        and (
            not item.get("logical_id")
            or item.get("logical_id") == event.get("logical_id")
        )
    )

    title_line = escape_text(title) + (f" [{escape_text(year)}]" if year else "")
    genre_text = _join_commas(genre)
    language_text = _language_display(event, metadata, all_events)
    quality_text = _join_commas(quality)
    director_text = _join_commas(director)
    cast_text = _join_commas(cast)
    spoiler = _truncate_text(clean_metadata_value(metadata.get("spoiler")), 400)
    values = {
        "title": escape_text(title),
        "title_line": title_line,
        "year": escape_text(year),
        "rating": escape_text(rating),
        "imdb_id": escape_text(imdb_id),
        "genre": escape_text(genre_text),
        "language": escape_text(language_text),
        "quality": escape_text(quality_text),
        "runtime": escape_text(runtime),
        "director": escape_text(director_text),
        "cast": escape_text(cast_text),
        "certification": escape_text(certification),
        "description": escape_text(description),
        "size": clean_metadata_value(event.get("file_size")),
        "version_count": str(version_count),
        "rating_line": f"⭐ <b>RATING:</b> {escape_text(rating)} / 10\n" if rating else "",
        "imdb_line": f"🆔 <b>IMDb:</b> {escape_text(imdb_id)}\n" if imdb_id else "",
        # Premium OTT-style metadata lines (omitted cleanly when unavailable).
        "genre_block": _field_line("🎭", "GENRES", escape_text(genre_text)),
        "runtime_block": _field_line("💿", "RUNTIME", escape_text(runtime)),
        "language_block": _field_line("🗣", "LANGUAGE", escape_text(language_text)),
        "director_block": _field_line("🎬", "DIRECTOR", escape_text(director_text)),
        "cast_block": _field_line("👥", "CAST", escape_text(cast_text)),
        "quality_block": _field_line("✨", "QUALITY", escape_text(quality_text)),
        "certification_block": _field_line(
            "🔞", "CERTIFICATION", escape_text(certification)
        ),
        "story_block": (
            f"\n<b>DESCRIPTION</b>\n<blockquote>{escape_text(description)}</blockquote>\n"
            if description
            else ""
        ),
        "spoiler_block": (
            "\n<b>SPOILER CONTENT</b>\n"
            f"<blockquote><spoiler>{escape_text(spoiler)}</spoiler></blockquote>\n"
            if spoiler
            else ""
        ),
        # Legacy tokens kept for admin-authored custom templates.
        "genre_line": f"🎭 <b>GENRES:</b> {escape_text(genre_text)}\n" if genre_text else "",
        "language_line": (
            f"🗣 <b>LANGUAGE:</b> {escape_text(language_text)}\n" if language_text else ""
        ),
        "quality_line": (
            f"✨ <b>QUALITY:</b> {escape_text(quality_text)}\n"
            if quality_text
            else ""
        ),
        "runtime_line": f"💿 <b>RUNTIME:</b> {escape_text(runtime)}\n" if runtime else "",
        "director_line": f"🎬 <b>DIRECTOR:</b> {escape_text(director_text)}\n" if director_text else "",
        "cast_line": f"👥 <b>CAST:</b> {escape_text(cast_text)}\n" if cast_text else "",
        "certification_line": (
            f"🔞 <b>CERTIFICATION:</b> {escape_text(certification)}\n" if certification else ""
        ),
        "description_line": (
            f"\n<b>DESCRIPTION</b>\n<blockquote>{escape_text(description)}</blockquote>\n"
            if description
            else ""
        ),
    }
    template = settings.get("movie_caption_template") or DEFAULT_MOVIE_TEMPLATE
    if _is_legacy_movie_template(template):
        template = DEFAULT_MOVIE_TEMPLATE
    return tidy_caption(_safe_format(template, values))


def episode_variant_map(events: Sequence[Dict[str, Any]]) -> Dict[str, List[str]]:
    """Map each episode to its distinct available qualities.

    Quality is an attribute of the episode file, never a separate episode.
    """
    batch_season = next(
        (int(e.get("season")) for e in events if e.get("season") is not None),
        None,
    )
    has_explicit_episodes = any(
        e.get("episode") is not None
        or re.search(r"E\s*\d{1,4}", str(e.get("episode_code") or ""), re.IGNORECASE)
        for e in events
    )
    mapping: Dict[str, List[str]] = {}
    for event in events:
        code = str(event.get("episode_code") or "").strip()
        ep_num_val = event.get("episode")
        if not code and ep_num_val is not None:
            s_val = int(event.get("season")) if event.get("season") is not None else (batch_season or 1)
            code = f"E{int(ep_num_val):02d} S{s_val:02d}"
        if not code:
            continue
        ep_match = re.search(r"E\s*(\d{1,4})", code, re.IGNORECASE)
        if not ep_match and ep_num_val is None and has_explicit_episodes:
            # Skip bare season-only codes ('S01') when explicit episodes ('E01 S01') exist
            continue
        if ep_match or ep_num_val is not None:
            ep_num = int(ep_match.group(1)) if ep_match else int(ep_num_val)
            s_match = re.search(r"S\s*(\d{1,2})", code, re.IGNORECASE)
            if s_match:
                code = f"E{ep_num:02d} S{int(s_match.group(1)):02d}"
            elif event.get("season") is not None:
                code = f"E{ep_num:02d} S{int(event.get('season')):02d}"
            elif batch_season is not None:
                code = f"E{ep_num:02d} S{batch_season:02d}"
            else:
                code = f"E{ep_num:02d}"
        bucket = mapping.setdefault(code, [])
        quality = clean_metadata_value(event.get("quality"))
        if quality and quality not in bucket:
            bucket.append(quality)
    for code_key, qualities_list in list(mapping.items()):
        mapping[code_key] = sorted(qualities_list, key=_quality_sort_key)
    return mapping


def build_series_captions(
    events: Sequence[Dict[str, Any]],
    metadata: Optional[Dict[str, Any]],
    settings: Dict[str, Any],
) -> List[str]:
    metadata = metadata or {}
    if not events:
        return []
    first = events[0]
    title = _display_title(first, metadata)
    year = (
        next((clean_metadata_value(e.get("year")) for e in events if clean_metadata_value(e.get("year"))), "")
        or clean_metadata_value(metadata.get("year"))
    )
    rating = clean_metadata_value(metadata.get("rating"))
    imdb_id = clean_metadata_value(metadata.get("imdb_id"))
    genre = clean_metadata_value(metadata.get("genres"))
    runtime = clean_metadata_value(metadata.get("runtime"))
    description = _truncate_text(
        clean_metadata_value(metadata.get("plot")), description_limit(settings)
    )
    season = next((e.get("season") for e in events if e.get("season") is not None), 1)
    qualities = sorted(
        {clean_metadata_value(event.get("quality")) for event in events if event.get("quality")},
        key=_quality_sort_key,
        reverse=True,
    )
    quality_raw = ", ".join(qualities)
    variants = episode_variant_map(events)
    ordered_codes = sorted(variants, key=episode_sort_key)
    total_episodes = len(ordered_codes) or len({e.get("episode_code") for e in events})
    total_versions = sum(len(set(items)) for items in variants.values()) or len(events)

    title_line = escape_text(title)
    if year:
        title_line += f" [{escape_text(year)}]"

    def _episode_line(code: str) -> str:
        match = re.search(r"E\s*(\d{1,4})", str(code or ""), re.IGNORECASE)
        if match:
            ep_num = int(match.group(1))
            base = f"- Episode {ep_num:02d}"
        elif re.fullmatch(r"S\s*\d{1,2}", str(code or "").strip(), re.IGNORECASE):
            base = "- Complete Season Pack"
        else:
            base = f"- {escape_text(code)}"
        items = variants.get(code) or []
        if items:
            base += f" – {escape_text(', '.join(items))}"
        return base

    season_heading = (
        f"Season {int(season):02d}" if season is not None else "Season 01"
    )
    genre_text = _join_commas(genre)
    language_text = _language_display(first, metadata, events)
    quality_text = _join_commas(quality_raw)
    chunks = chunk_episodes(ordered_codes)
    captions: List[str] = []
    for chunk in chunks:
        episode_lines = [_episode_line(code) for code in chunk]
        block_lines = [f"<b>{season_heading}</b>"] + episode_lines
        strip = episode_strip(chunk)
        tracker_block = (
            f"\n<b>EPISODE TRACKER</b>\n"
            f"{season_heading}:\n"
            + "\n".join(episode_lines)
            + "\n"
            if episode_lines
            else ""
        )
        values = {
            "title": escape_text(title),
            "title_line": title_line,
            "year": escape_text(year),
            "rating": escape_text(rating),
            "imdb_id": escape_text(imdb_id),
            "genre": escape_text(genre_text),
            "language": escape_text(language_text),
            "quality": escape_text(quality_text),
            "qualities": escape_text(quality_text),
            "season": "" if season is None else str(int(season)),
            "episode_list": "\n".join(episode_lines),
            "episode_strip": escape_text(strip),
            "episodes_available": str(total_episodes),
            "new_episodes_block": "\n".join(block_lines),
            "tracker_block": tracker_block,
            "episode_count": str(total_episodes),
            "version_count": str(total_versions),
            "runtime": escape_text(runtime),
            "description": escape_text(description),
            "rating_line": f"⭐ <b>RATING:</b> {escape_text(rating)} / 10\n" if rating else "",
            "imdb_line": f"🆔 <b>IMDb:</b> {escape_text(imdb_id)}\n" if imdb_id else "",
            "genre_block": _field_line("🎭", "GENRES", escape_text(genre_text)),
            "language_block": _field_line("🗣", "LANGUAGE", escape_text(language_text)),
            "quality_block": _field_line("✨", "QUALITY", escape_text(quality_text)),
            "runtime_block": _field_line("💿", "RUNTIME", escape_text(runtime)),
            "story_block": (
                f"\n<b>DESCRIPTION</b>\n<blockquote>{escape_text(description)}</blockquote>\n"
                if description
                else ""
            ),
            # Legacy tokens kept for admin-authored custom templates.
            "genre_line": f"🎭 <b>GENRES:</b> {escape_text(genre_text)}\n" if genre_text else "",
            "language_line": (
                f"🗣 <b>LANGUAGE:</b> {escape_text(language_text)}\n" if language_text else ""
            ),
            "quality_line": (
                f"✨ <b>QUALITY:</b> {escape_text(quality_text)}\n"
                if quality_text
                else ""
            ),
            "runtime_line": f"💿 <b>RUNTIME:</b> {escape_text(runtime)}\n" if runtime else "",
            "description_line": (
                f"\n<b>DESCRIPTION</b>\n<blockquote>{escape_text(description)}</blockquote>\n"
                if description
                else ""
            ),
        }
        template = settings.get("series_caption_template") or DEFAULT_SERIES_TEMPLATE
        if _is_legacy_series_template(template):
            template = DEFAULT_SERIES_TEMPLATE
        captions.append(tidy_caption(_safe_format(template, values)))

    if len(captions) > 1:
        total = len(captions)
        captions = [
            tidy_caption(f"{caption}\n\n<i>(Part {index}/{total})</i>")
            for index, caption in enumerate(captions, 1)
        ]
    return [caption for caption in captions if caption]


def _poster_label(poster: Any) -> str:
    """Log-safe poster identifier: host+path only, never query strings."""
    value = str(poster or "")
    if not value:
        return ""
    try:
        parsed = urllib.parse.urlsplit(value)
    except Exception:
        return "invalid"
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return "invalid"
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"[:180]


def build_payload(
    owner_id: str,
    kind: str,
    events: Sequence[Dict[str, Any]],
    metadata: Optional[Dict[str, Any]],
    settings: Dict[str, Any],
    bot=None,
) -> Dict[str, Any]:
    if kind == "series":
        captions = build_series_captions(events, metadata, settings)
    else:
        captions = (
            [build_movie_caption(events[0], metadata, settings, events)] if events else []
        )
    poster = ""
    if settings.get("poster_enabled", True):
        metadata_dict = metadata or {}
        poster = (
            clean_metadata_value(metadata_dict.get("backdrop"))
            or clean_metadata_value(metadata_dict.get("poster"))
            # A poster stored on the event (manual override / older record) is
            # still usable when IMDb metadata is disabled or unavailable.
            or (clean_metadata_value(events[0].get("poster")) if events else "")
            or (
                clean_metadata_value(settings.get("fallback_poster"))
                if not metadata_dict
                else ""
            )
        )
    if poster and not poster.lower().startswith(("http://", "https://")):
        poster = ""
    logger.info(
        "Notification payload %s: poster=%s (metadata_poster=%s fallback=%s)",
        owner_id,
        _poster_label(poster) or "none",
        bool(
            clean_metadata_value((metadata or {}).get("backdrop"))
            or clean_metadata_value((metadata or {}).get("poster"))
        ),
        bool(clean_metadata_value(settings.get("fallback_poster"))),
    )
    display_title = _display_title(events[0], metadata or {}) if events else ""
    primary_url = _resolve_button_url(settings, kind, bot, title=display_title)
    primary_label = normalize_button_text(settings.get("primary_button_text"), "GET FILE")
    channel_url = str(settings.get("channel_button_url") or _CHANNEL_URL_DEFAULT).strip()
    channel_label = normalize_button_text(
        settings.get("channel_button_text"), "UPDATE CHANNEL"
    )
    buttons: List[Dict[str, str]] = []
    if validate_button_url(primary_url):
        buttons.append({"text": primary_label, "url": str(primary_url).strip()})
    if validate_button_url(channel_url):
        buttons.append({"text": channel_label, "url": channel_url})
    return {
        "owner_id": owner_id,
        "kind": kind,
        "captions": [caption for caption in captions if caption],
        "poster": poster,
        "buttons": buttons,
        "button_text": normalize_button_text(settings.get("button_text"), "GET NOW"),
        "button_url": primary_url,
        "created_at": _now(),
    }


# ---------------------------------------------------------------------------
# Digest helpers
# ---------------------------------------------------------------------------
def most_recent_sunday(now_local: datetime, scheduled_time: Tuple[int, int]) -> datetime:
    hour, minute = scheduled_time
    candidate = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    days_since_sunday = (now_local.weekday() - 6) % 7
    candidate -= timedelta(days=days_since_sunday)
    if candidate > now_local:
        candidate -= timedelta(days=7)
    return candidate


def summarize_events(events: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    movies: Dict[Tuple[str, str], Dict[str, Any]] = {}
    series: Dict[str, Dict[str, Any]] = {}
    episodes = 0
    quality_counts: Dict[str, int] = {}
    language_counts: Dict[str, int] = {}

    for event in events:
        title = clean_metadata_value(event.get("title")) or _file_stem(event.get("file_name", ""))
        year = clean_metadata_value(event.get("year"))
        quality = clean_metadata_value(event.get("quality"))
        language = clean_metadata_value(event.get("language"))
        if quality:
            quality_counts[quality] = quality_counts.get(quality, 0) + 1
        if language:
            language_counts[language] = language_counts.get(language, 0) + 1

        if event.get("category") == "series":
            episodes += 1
            key = event.get("series_key") or series_key(title)
            entry = series.setdefault(key, {"title": title, "year": year, "episodes": 0})
            entry["episodes"] += 1
            if year and not entry.get("year"):
                entry["year"] = year
        else:
            key = (series_key(title), year)
            entry = movies.setdefault(key, {"title": title, "year": year, "quality": quality})
            if quality and not entry.get("quality"):
                entry["quality"] = quality

    return {
        "movie_count": len(movies),
        "series_count": len(series),
        "episode_count": episodes,
        "file_count": len(events),
        "movies": sorted(movies.values(), key=lambda item: (item["title"].lower(), item["year"])),
        "series": sorted(series.values(), key=lambda item: item["title"].lower()),
        "top_languages": sorted(language_counts.items(), key=lambda item: (-item[1], item[0]))[:5],
        "top_qualities": sorted(quality_counts.items(), key=lambda item: (-item[1], item[0]))[:5],
    }


def build_digest_caption(
    events: Sequence[Dict[str, Any]],
    period_start: datetime,
    period_end: datetime,
    settings: Dict[str, Any],
) -> str:
    summary = summarize_events(events)
    period = f"{period_start:%d %B} – {period_end:%d %B}"
    sections: List[str] = []

    sections.append("\n<b>NEW MOVIES</b>")
    if summary["movies"]:
        for index, movie in enumerate(summary["movies"], 1):
            line = f"{index}. {escape_text(movie['title'])}"
            if movie.get("year"):
                line += f" ({escape_text(movie['year'])})"
            if movie.get("quality"):
                line += f" — {escape_text(movie['quality'])}"
            sections.append(line)
    else:
        sections.append("• No new movies this week.")

    sections.append("\n<b>NEW SERIES</b>")
    if summary["series"]:
        for index, show in enumerate(summary["series"], 1):
            line = f"{index}. {escape_text(show['title'])}"
            if show.get("year"):
                line += f" ({escape_text(show['year'])})"
            line += f" — {int(show['episodes'])} Episode"
            line += "" if int(show["episodes"]) == 1 else "s"
            sections.append(line)
    else:
        sections.append("• No new series this week.")

    sections.append("\n<b>TOP LANGUAGES</b>")
    if summary["top_languages"]:
        sections.extend(f"• {escape_text(name)}" for name, _ in summary["top_languages"])
    else:
        sections.append("• Not available.")

    sections.append("\n<b>TOP QUALITIES</b>")
    if summary["top_qualities"]:
        sections.extend(f"• {escape_text(name)}" for name, _ in summary["top_qualities"])
    else:
        sections.append("• Not available.")

    template = settings.get("digest_caption_template") or DEFAULT_DIGEST_TEMPLATE
    text = _safe_format(
        template,
        {
            "period": escape_text(period),
            "movie_count": summary["movie_count"],
            "series_count": summary["series_count"],
            "episode_count": summary["episode_count"],
            "file_count": summary["file_count"],
            "sections": "\n".join(sections),
        },
    )
    return tidy_caption(text)


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------
def set_database(db_handle):
    global _db_handle
    _db_handle = db_handle


def _database():
    if _db_handle is not None:
        return _db_handle
    try:
        from database.users_chats_db import db as bot_db

        return getattr(bot_db, "db", None)
    except Exception:
        return None


def _chat_ref(value):
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return int(text)
    except (TypeError, ValueError):
        return text.lstrip("@")


def _invalidate_settings_cache():
    _settings_cache["value"] = None
    _settings_cache["expires"] = 0.0


_LOGICAL_LOCKS: Dict[Tuple[int, str], asyncio.Lock] = {}


def _get_logical_lock(key: str) -> asyncio.Lock:
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        loop_id = 0
    composite = (loop_id, str(key or ""))
    lock = _LOGICAL_LOCKS.get(composite)
    if lock is None:
        lock = asyncio.Lock()
        _LOGICAL_LOCKS[composite] = lock
    return lock


async def get_settings(force: bool = False) -> Dict[str, Any]:
    now = _now().timestamp()
    if (
        not force
        and _settings_cache["value"] is not None
        and now < _settings_cache["expires"]
    ):
        return deepcopy(_settings_cache["value"])

    merged = deepcopy(DEFAULT_SETTINGS)
    handle = _database()
    if handle is not None:
        try:
            stored = await handle["settings"].find_one({"name": SETTINGS_KEY})
            value = stored.get("value") if stored else None
            if isinstance(value, dict):
                merged.update(value)
                # Ensure grouping is enabled when migrating older stored settings
                if not value.get("grouping_v2_migrated"):
                    merged["movie_quality_grouping"] = True
                    merged["series_episode_grouping"] = True
                    merged["late_quality_update_policy"] = "edit"
                    merged["late_episode_update_policy"] = "edit"
                    merged["grouping_v2_migrated"] = True
                    try:
                        await handle["settings"].update_one(
                            {"name": SETTINGS_KEY},
                            {"$set": {"value": merged}},
                            upsert=True,
                        )
                    except Exception:
                        pass
        except Exception:
            logger.debug("Notification settings read failed", exc_info=True)
    if _is_legacy_movie_template(merged.get("movie_caption_template")):
        merged["movie_caption_template"] = DEFAULT_MOVIE_TEMPLATE
    if _is_legacy_series_template(merged.get("series_caption_template")):
        merged["series_caption_template"] = DEFAULT_SERIES_TEMPLATE
    _settings_cache["value"] = merged
    _settings_cache["expires"] = now + SETTINGS_CACHE_TTL
    return deepcopy(merged)


async def save_settings(admin_id: Optional[int] = None, **changes) -> Dict[str, Any]:
    handle = _database()
    current = await get_settings(force=True)
    updated = dict(current)
    updated.update({key: value for key, value in changes.items() if key in DEFAULT_SETTINGS})
    if handle is not None:
        try:
            await handle["settings"].update_one(
                {"name": SETTINGS_KEY}, {"$set": {"value": updated}}, upsert=True
            )
            await handle[AUDIT_COLLECTION].insert_one(
                {
                    "admin_id": int(admin_id) if admin_id is not None else None,
                    "changes": {key: updated[key] for key in changes if key in DEFAULT_SETTINGS},
                    "created_at": _now(),
                }
            )
        except Exception:
            logger.exception("Failed to persist Feature 46 settings")
    _invalidate_settings_cache()
    _settings_cache["value"] = updated
    _settings_cache["expires"] = _now().timestamp() + SETTINGS_CACHE_TTL
    return deepcopy(updated)


async def ensure_notification_indexes() -> None:
    handle = _database()
    if handle is None:
        return
    try:
        await handle[EVENTS_COLLECTION].create_index("event_id", unique=True)
        await handle[EVENTS_COLLECTION].create_index([("state", 1), ("indexed_at", 1)])
        await handle[EVENTS_COLLECTION].create_index("indexed_at")
        await handle[DELIVERIES_COLLECTION].create_index("delivery_id", unique=True)
        await handle[DELIVERIES_COLLECTION].create_index([("status", 1), ("next_retry_at", 1)])
        await handle[DELIVERIES_COLLECTION].create_index("owner_id")
        await handle[BATCHES_COLLECTION].create_index("batch_id", unique=True)
        await handle[BATCHES_COLLECTION].create_index([("state", 1), ("window_end", 1)])
        await handle[BATCHES_COLLECTION].create_index("logical_id")
        await handle[BATCHES_COLLECTION].create_index(
            [("logical_id", 1), ("state", 1)]
        )
        await handle[DIGESTS_COLLECTION].create_index("digest_id", unique=True)
        await handle[DIGESTS_COLLECTION].create_index("period_key", unique=True)
        await handle[METADATA_COLLECTION].create_index("cache_key", unique=True)
        await handle[EVENTS_COLLECTION].create_index("logical_id")
    except Exception:
        logger.exception("Failed to ensure Feature 46 indexes")


def _resolve_window(settings: Dict[str, Any], kind: str) -> Tuple[int, int]:
    """Return (quiet_window, max_wait) in seconds for a movie or series batch.

    The legacy ``batch_window_seconds`` value is still honoured as the quiet
    window when no per-kind override has been explicitly configured, so
    existing installs keep their current behaviour until an admin opts into the
    new controls.
    """
    quiet_key = f"{kind}_quiet_window_seconds"
    max_key = f"{kind}_max_wait_seconds"
    quiet_default = DEFAULT_SETTINGS.get(quiet_key)
    legacy_key = "batch_window_seconds"
    legacy_default = DEFAULT_SETTINGS.get(legacy_key)
    quiet_raw = settings.get(quiet_key)
    legacy_raw = settings.get(legacy_key)
    # A value counts as "explicitly configured" only when it differs from its
    # own default. The previous check compared the value to the default and
    # always matched (both 60), so the legacy 300s window silently won and the
    # new responsive window never applied.
    if quiet_raw is not None and quiet_raw != quiet_default:
        quiet_source = quiet_raw
    elif legacy_raw is not None and legacy_raw != legacy_default:
        quiet_source = legacy_raw
    elif quiet_raw is not None:
        quiet_source = quiet_raw
    elif legacy_raw is not None:
        quiet_source = legacy_raw
    else:
        quiet_source = DEFAULT_QUIET_WINDOW
    try:
        quiet = int(quiet_source)
    except (TypeError, ValueError):
        quiet = DEFAULT_QUIET_WINDOW
    try:
        max_wait = int(settings.get(max_key) or DEFAULT_MAX_WAIT)
    except (TypeError, ValueError):
        max_wait = DEFAULT_MAX_WAIT
    quiet = max(0, min(MAX_BATCH_WINDOW, quiet))
    if quiet == 0:
        # Immediate publication (explicitly configured, or legacy 0).
        return 0, 0
    quiet = max(MIN_QUIET_WINDOW, quiet)
    # A max wait shorter than the quiet window would publish immediately.
    max_wait = max(quiet + 5, min(MAX_BATCH_WINDOW, max_wait))
    return quiet, max_wait


async def _reconcile_logical_batch(handle: Any, event: Dict[str, Any]) -> None:
    """Ensure movie/series variants always bind to an existing active logical batch.

    Reconciles pre-lookup and post-lookup movie identities (e.g. when metadata_id
    was resolved on the active batch or when one variant omitted the year).
    """
    active_states = ["OPEN", "PROCESSING", "READY", "PUBLISHED"]
    logical_id = event.get("logical_id") or ""
    if not logical_id:
        return
    direct = await handle[BATCHES_COLLECTION].find_one(
        {"logical_id": logical_id, "state": {"$in": active_states}}
    )
    if direct is not None:
        if not event.get("year") and direct.get("year"):
            event["year"] = direct.get("year")
        return

    if event.get("category") == "movie":
        ev_meta = clean_metadata_value(event.get("metadata_id") or event.get("imdb_id"))
        ev_year = clean_metadata_value(event.get("year"))
        ev_key = event.get("series_key") or ""
        cursor = handle[BATCHES_COLLECTION].find(
            {"kind": "movie", "state": {"$in": active_states}}
        )
        async for candidate in cursor:
            cand_lid = candidate.get("logical_id") or ""
            cand_meta = clean_metadata_value(candidate.get("metadata_id"))
            cand_year = clean_metadata_value(candidate.get("year"))
            cand_key = candidate.get("series_key") or ""
            if candidate.get("logical_id_with_meta") == logical_id:
                event["logical_id"] = cand_lid
                return
            if ev_meta and cand_meta and ev_meta == cand_meta:
                event["logical_id"] = cand_lid
                return
            if ev_key and cand_key == ev_key:
                if ev_year == cand_year or not ev_year or not cand_year:
                    event["logical_id"] = cand_lid
                    if not ev_year and cand_year:
                        event["year"] = cand_year
                    return


async def record_upload_event(media: Any, source_db: str = "primary") -> bool:
    """Register a successfully indexed file. Never raises into indexing code."""
    try:
        settings = await get_settings()
        if not settings.get("enabled"):
            return False
        handle = _database()
        if handle is None:
            return False
        event = build_event(media, source_db)
        category = event.get("category")
        if category == "series":
            if not event.get("episode_code"):
                s_num = int(event.get("season") or 1)
                event["season"] = s_num
                event["episode_code"] = f"S{s_num:02d}"
            event["logical_id"] = logical_series_id(event)
            event["episode_id"] = logical_episode_id(event)
            event["quality_variants"] = (
                [clean_metadata_value(event.get("quality"))]
                if event.get("quality")
                else []
            )
            event["state"] = "BATCH_PENDING"
        elif category == "movie":
            event["logical_id"] = logical_movie_id(event)
            event["quality_variants"] = (
                [clean_metadata_value(event.get("quality"))]
                if event.get("quality")
                else []
            )
            event["state"] = (
                "BATCH_PENDING"
                if settings.get("movie_quality_grouping", True)
                else "PENDING"
            )
        else:
            event["logical_id"] = ""
            event["quality_variants"] = []

        lock_key = f"{category}:{event.get('series_key') or event.get('logical_id')}"
        async with _get_logical_lock(lock_key):
            if event["state"] == "BATCH_PENDING":
                await _reconcile_logical_batch(handle, event)

            result = await handle[EVENTS_COLLECTION].update_one(
                {"event_id": event["event_id"]}, {"$setOnInsert": event}, upsert=True
            )
            if not getattr(result, "upserted_id", None):
                # Duplicate physical file: already indexed, never a second event.
                logger.info(
                    "Feature 46 duplicate event ignored: %r (%s)",
                    event.get("file_name"),
                    event.get("event_id"),
                )
                return False
            logger.info(
                "Feature 46 event created: %s | category=%s title=%r season=%s episode=%s quality=%s logical_id=%s",
                event["event_id"],
                category,
                event.get("title"),
                event.get("season"),
                event.get("episode_code"),
                event.get("quality"),
                event.get("logical_id"),
            )
            if event["state"] == "BATCH_PENDING":
                # A logical item may already be in an OPEN batch, or currently
                # PROCESSING / READY / PUBLISHED. In the latter cases, this upload
                # is a late arrival and must update the existing logical batch and
                # message instead of spawning a new OPEN batch.
                open_batch = await handle[BATCHES_COLLECTION].find_one(
                    {"logical_id": event["logical_id"], "state": "OPEN"}
                )
                if open_batch is not None:
                    # Existing open batch: add to it (restarts quiet window).
                    await _enqueue_batch_event(
                        event, settings, "series" if category == "series" else "movie"
                    )
                else:
                    active_batch = await handle[BATCHES_COLLECTION].find_one(
                        {
                            "logical_id": event["logical_id"],
                            "state": {"$in": ["PROCESSING", "READY", "PUBLISHED"]},
                        }
                    )
                    if active_batch is not None:
                        await handle[EVENTS_COLLECTION].update_one(
                            {"event_id": event["event_id"]},
                            {"$set": {"state": "LATE_PENDING"}},
                        )
                        await _flag_late_arrival(event)
                    else:
                        await _enqueue_batch_event(
                            event, settings, "series" if category == "series" else "movie"
                        )
        return True
    except Exception:
        logger.exception("Failed to register Feature 46 upload event")
        return False


async def _enqueue_batch_event(
    event: Dict[str, Any], settings: Dict[str, Any], kind: str
) -> None:
    """Add an event to its logical batch.

    The quiet window is restarted by every new upload (``window_end`` moves
    forward), but ``max_window_end`` is fixed at batch creation so continuous
    uploads can never postpone publication indefinitely.
    """
    handle = _database()
    if handle is None:
        return
    quiet, max_wait = _resolve_window(settings, kind)
    logical_id = event.get("logical_id")
    season = event.get("season")
    now = _now()
    series_key_value = event.get("series_key")
    query = {
        "logical_id": logical_id,
        "state": "OPEN",
    }
    existing = await handle[BATCHES_COLLECTION].find_one(query)
    if existing:
        cap = existing.get("max_window_end") or (now + timedelta(seconds=max_wait))
        # Restart the quiet window on new activity, but never past the cap.
        window_end = min(now + timedelta(seconds=quiet), cap)
        existing_ids = list(existing.get("event_ids") or [])
        if event["event_id"] not in existing_ids:
            existing_ids.append(event["event_id"])
        existing_qualities = list(existing.get("quality_variants") or [])
        ev_q = clean_metadata_value(event.get("quality"))
        if ev_q and ev_q not in existing_qualities:
            existing_qualities.append(ev_q)
        update_fields: Dict[str, Any] = {
            "window_end": window_end,
            "updated_at": now,
            "last_event_at": now,
            "event_count": len(existing_ids),
            "quality_variants": existing_qualities,
        }
        if not existing.get("year") and event.get("year"):
            update_fields["year"] = event.get("year")
        await handle[BATCHES_COLLECTION].update_one(
            {"_id": existing["_id"]},
            {
                "$addToSet": {"event_ids": event["event_id"]},
                "$set": update_fields,
            },
        )
        logger.info(
            "Feature 46 batch %s updated: %s (quiet window -> +%ss, cap %s)",
            existing.get("batch_id"),
            logical_id,
            quiet,
            cap.isoformat() if hasattr(cap, "isoformat") else cap,
        )
        return
    # Double-check if a batch transitioned to PROCESSING / READY / PUBLISHED
    # before creating a new OPEN batch.
    in_flight = await handle[BATCHES_COLLECTION].find_one(
        {
            "logical_id": logical_id,
            "state": {"$in": ["PROCESSING", "READY", "PUBLISHED"]},
        }
    )
    if in_flight is not None:
        await handle[EVENTS_COLLECTION].update_one(
            {"event_id": event["event_id"]},
            {"$set": {"state": "LATE_PENDING"}},
        )
        await _flag_late_arrival(event)
        return
    batch_id = "bat_" + hashlib.sha256(
        f"{logical_id}|{now.timestamp()}".encode()
    ).hexdigest()[:20]
    ev_q = clean_metadata_value(event.get("quality"))
    doc_on_insert = {
        "batch_id": batch_id,
        "logical_id": logical_id,
        "kind": kind,
        "series_key": series_key_value,
        "series_title": event.get("title"),
        "year": clean_metadata_value(event.get("year")),
        "metadata_id": clean_metadata_value(event.get("metadata_id") or event.get("imdb_id")),
        "season": season,
        "quality_variants": [ev_q] if ev_q else [],
        "state": "OPEN",
        "window_end": now + timedelta(seconds=quiet),
        "max_window_end": now + timedelta(seconds=max_wait),
        "last_event_at": now,
        "event_count": 1,
        "revision": 0,
        "message_ids": {},
        "created_at": now,
        "updated_at": now,
    }
    try:
        await handle[BATCHES_COLLECTION].update_one(
            query,
            {
                "$setOnInsert": doc_on_insert,
                "$addToSet": {"event_ids": event["event_id"]},
            },
            upsert=True,
        )
        logger.info(
            "Feature 46 batch created: %s for %s (%s quiet=%ss max_wait=%ss)",
            batch_id,
            logical_id,
            kind,
            quiet,
            max_wait,
        )
    except Exception:
        # Lost a race with a concurrent indexing worker: attach to the winner.
        await handle[BATCHES_COLLECTION].update_one(
            query,
            {
                "$addToSet": {"event_ids": event["event_id"]},
                "$set": {"updated_at": now, "last_event_at": now},
            },
        )


async def _create_deliveries(
    owner_id: str, payload: Dict[str, Any], settings: Dict[str, Any]
) -> int:
    handle = _database()
    if handle is None:
        return 0
    created = 0
    now = _now()
    logger.info(
        "Storing deliveries for %s with poster=%s",
        owner_id,
        _poster_label(payload.get("poster")) or "none",
    )
    for destination in ("channel", "group"):
        if not settings.get(f"{destination}_enabled"):
            continue
        chat_ref = _chat_ref(settings.get(f"{destination}_id"))
        if not chat_ref:
            continue
        for index, caption in enumerate(payload.get("captions") or []):
            delivery_id = f"dlv_{owner_id}_{destination}_{index}"
            doc = {
                "delivery_id": delivery_id,
                "owner_id": owner_id,
                "kind": payload.get("kind"),
                "destination_type": destination,
                "chat_id": str(chat_ref),
                "caption": caption,
                "poster": payload.get("poster") or "",
                "buttons": payload.get("buttons") or [],
                "button_text": payload.get("button_text") or "GET NOW",
                "button_url": payload.get("button_url") or "",
                "status": "PENDING",
                "attempts": 0,
                "last_error": "",
                "next_retry_at": now,
                "created_at": now,
                "updated_at": now,
            }
            result = await handle[DELIVERIES_COLLECTION].update_one(
                {"delivery_id": delivery_id}, {"$setOnInsert": doc}, upsert=True
            )
            if getattr(result, "upserted_id", None):
                created += 1
    return created


async def _mark_event_state(event_id: str, state: str, **extra) -> None:
    handle = _database()
    if handle is None:
        return
    update = {"state": state, "updated_at": _now()}
    update.update(extra)
    await handle[EVENTS_COLLECTION].update_one({"event_id": event_id}, {"$set": update})


async def process_pending_events(bot=None, limit: int = 20) -> int:
    handle = _database()
    if handle is None:
        return 0
    settings = await get_settings()
    processed = 0
    cursor = handle[EVENTS_COLLECTION].find(
        {"state": "PENDING", "category": "movie"}
    ).limit(limit)
    async for event in cursor:
        claimed = await handle[EVENTS_COLLECTION].find_one_and_update(
            {"_id": event["_id"], "state": "PENDING"},
            {"$set": {"state": "PROCESSING", "processing_started_at": _now()}},
            return_document=True,
        )
        if not claimed:
            continue
        try:
            metadata = await resolve_metadata(claimed, settings)
            payload = build_payload(
                claimed["event_id"], "movie", [claimed], metadata, settings, bot
            )
            await _mark_event_state(
                claimed["event_id"],
                "READY",
                payload=payload,
                metadata_failed=not bool(metadata),
                metadata_title=(metadata or {}).get("title", ""),
                metadata_source=claimed.get("metadata_source") or "",
                metadata_error=claimed.get("metadata_error") or "",
            )
            await _create_deliveries(claimed["event_id"], payload, settings)
            processed += 1
        except Exception:
            logger.exception("Failed to prepare movie notification %s", claimed.get("event_id"))
            await _mark_event_state(claimed["event_id"], "FAILED", last_error="payload build failed")
    return processed


async def process_due_batches(bot=None, limit: int = 10) -> int:
    """Finalize batches whose quiet window expired or whose max wait was hit.

    A batch already published once is never re-published here; late arrivals are
    handled by ``process_late_updates`` so an episode can never be silently
    dropped and no duplicate notification is ever created.
    """
    handle = _database()
    if handle is None:
        return 0
    settings = await get_settings()
    processed = 0
    now = _now()
    for _ in range(limit):
        now = _now()
        # Try window_end first (normal case), then max_window_end (forced).
        batch = await handle[BATCHES_COLLECTION].find_one_and_update(
            {"state": "OPEN", "window_end": {"$lte": now}},
            {"$set": {"state": "PROCESSING", "processing_started_at": now}},
            sort=[("window_end", 1)],
            return_document=True,
        )
        if batch is None:
            # Also check max_window_end for batches that exceeded max wait.
            batch = await handle[BATCHES_COLLECTION].find_one_and_update(
                {"state": "OPEN", "max_window_end": {"$lte": now}},
                {"$set": {"state": "PROCESSING", "processing_started_at": now}},
                sort=[("max_window_end", 1)],
                return_document=True,
            )
        if not batch:
            break
        kind = batch.get("kind") or ("series" if batch.get("season") is not None else "movie")
        try:
            event_ids = list(batch.get("event_ids") or [])
            events = []
            if event_ids:
                cursor = handle[EVENTS_COLLECTION].find({"event_id": {"$in": event_ids}})
                events = [event async for event in cursor]
            if not events:
                await handle[BATCHES_COLLECTION].update_one(
                    {"_id": batch["_id"]},
                    {"$set": {"state": "FINALIZED", "updated_at": _now(), "episode_count": 0}},
                )
                continue
            metadata = await resolve_metadata(events[0], settings)
            # Re-read the batch document in case concurrent uploads attached
            # additional event_ids while metadata lookup was awaiting.
            latest_batch = await handle[BATCHES_COLLECTION].find_one({"_id": batch["_id"]})
            if latest_batch and latest_batch.get("event_ids"):
                latest_ids = list(latest_batch.get("event_ids") or [])
                if set(latest_ids) != set(event_ids):
                    event_ids = latest_ids
                    cursor = handle[EVENTS_COLLECTION].find({"event_id": {"$in": event_ids}})
                    events = [event async for event in cursor]
            payload = build_payload(
                batch["batch_id"], kind, events, metadata, settings, bot
            )
            revision = int(batch.get("revision") or 0) + 1
            episode_count = (
                len(episode_variant_map(events)) if kind == "series" else len(events)
            )
            resolved_year = (
                clean_metadata_value(events[0].get("year"))
                or clean_metadata_value((metadata or {}).get("year"))
                or clean_metadata_value(batch.get("year"))
            )
            resolved_meta_id = clean_metadata_value((metadata or {}).get("imdb_id"))
            logical_with_meta = (
                logical_movie_id(events[0], metadata) if kind == "movie" else batch.get("logical_id")
            )
            all_qualities = sorted(
                {clean_metadata_value(e.get("quality")) for e in events if e.get("quality")},
                key=_quality_sort_key,
            )
            # Check if any events arrived after our re-read
            post_check = await handle[BATCHES_COLLECTION].find_one({"_id": batch["_id"]})
            post_ids = set((post_check or {}).get("event_ids") or [])
            included_ids = {e["event_id"] for e in events}
            still_has_late = bool(post_ids - included_ids)
            await handle[BATCHES_COLLECTION].update_one(
                {"_id": batch["_id"]},
                {
                    "$set": {
                        "state": "READY",
                        "payload": payload,
                        "year": resolved_year,
                        "metadata_id": resolved_meta_id,
                        "logical_id_with_meta": logical_with_meta,
                        "quality_variants": all_qualities,
                        "metadata_failed": not bool(metadata),
                        "metadata_source": events[0].get("metadata_source") or "",
                        "metadata_error": events[0].get("metadata_error") or "",
                        "episode_count": episode_count,
                        "revision": revision,
                        "has_late_arrivals": still_has_late,
                        "updated_at": _now(),
                    }
                },
            )
            for event in events:
                await _mark_event_state(event["event_id"], "BATCHED", batch_id=batch["batch_id"])
            await _create_deliveries(batch["batch_id"], payload, settings)
            logger.info(
                "Feature 46 batch finalized: %s | events=%s episodes=%s revision=%s",
                batch.get("batch_id"),
                len(events),
                episode_count,
                revision,
            )
            # Deliver in the same cycle: a finalized batch must not wait for an
            # extra worker tick before the notification goes out.
            await process_deliveries(bot)
            processed += 1
        except Exception:
            logger.exception("Failed to prepare batch %s", batch.get("batch_id"))
            await handle[BATCHES_COLLECTION].update_one(
                {"_id": batch["_id"]},
                {"$set": {"state": "FAILED", "last_error": "batch build failed"}},
            )
    return processed


async def process_late_updates(bot=None, limit: int = 10) -> int:
    """Attach arrivals that landed after their batch was published.

    The existing Telegram message is edited in place (one message per logical
    batch per destination). Editing is preferred; if it is impossible the
    delivery is re-queued as a new revision instead of spawning a fresh
    notification per quality/episode.
    """
    handle = _database()
    if handle is None:
        return 0
    settings = await get_settings()
    if bot is None:
        return 0
    processed = 0
    deferred_batch_ids = set()
    for _ in range(limit):
        batch = await handle[BATCHES_COLLECTION].find_one_and_update(
            {
                "state": {"$in": ["PUBLISHED", "READY"]},
                "has_late_arrivals": True,
                "late_state": {"$ne": "PROCESSING"},
            },
            {"$set": {"late_state": "PROCESSING"}},
            sort=[("updated_at", 1)],
            return_document=True,
        )
        if not batch:
            break
        if batch.get("batch_id") in deferred_batch_ids:
            await handle[BATCHES_COLLECTION].update_one(
                {"_id": batch["_id"]},
                {"$set": {"late_state": "IDLE"}},
            )
            break
        try:
            event_ids = list(batch.get("event_ids") or [])
            cursor = handle[EVENTS_COLLECTION].find({"event_id": {"$in": event_ids}})
            events = [event async for event in cursor]
            if not events:
                await handle[BATCHES_COLLECTION].update_one(
                    {"_id": batch["_id"]},
                    {"$set": {"late_state": "IDLE", "has_late_arrivals": False}},
                )
                continue
            kind = batch.get("kind") or ("series" if batch.get("season") is not None else "movie")
            metadata = await resolve_metadata(events[0], settings)
            payload = build_payload(batch["batch_id"], kind, events, metadata, settings, bot)
            revision = int(batch.get("revision") or 0) + 1
            batch["_defer_late_retry"] = False
            edited = await _edit_existing_deliveries(
                batch, payload, settings, bot, revision
            )
            defer_retry = bool(batch.pop("_defer_late_retry", False))
            if defer_retry and batch.get("batch_id"):
                deferred_batch_ids.add(batch["batch_id"])
            if not edited and not defer_retry:
                # No message to edit (never sent, or Telegram refused): fall
                # back to one controlled update delivery, never per-file spam.
                await _create_deliveries(
                    f"{batch['batch_id']}_r{revision}", payload, settings
                )
                await process_deliveries(bot)
            episode_count = (
                len(episode_variant_map(events)) if kind == "series" else len(events)
            )
            all_qualities = sorted(
                {clean_metadata_value(e.get("quality")) for e in events if e.get("quality")},
                key=_quality_sort_key,
            )
            await handle[BATCHES_COLLECTION].update_one(
                {"_id": batch["_id"]},
                {
                    "$set": {
                        "revision": revision,
                        "payload": payload,
                        "episode_count": episode_count,
                        "quality_variants": all_qualities,
                        "late_state": "IDLE",
                        "has_late_arrivals": defer_retry,
                        "updated_at": _now(),
                    }
                },
            )
            if not defer_retry:
                for event in events:
                    if event.get("state") == "LATE_PENDING":
                        await _mark_event_state(
                            event["event_id"], "BATCHED", batch_id=batch["batch_id"]
                        )
            logger.info(
                "Feature 46 late update applied: %s revision=%s edited_destinations=%s defer_retry=%s",
                batch.get("batch_id"),
                revision,
                edited,
                defer_retry,
            )
            processed += 1
        except Exception:
            logger.exception("Failed to apply late update for %s", batch.get("batch_id"))
            await handle[BATCHES_COLLECTION].update_one(
                {"_id": batch["_id"]},
                {"$set": {"late_state": "IDLE", "last_error": "late update failed"}},
            )
    return processed


def _pyrogram_html_parse_mode():
    try:
        from pyrogram import enums

        return enums.ParseMode.HTML
    except Exception:
        return "html"


def _pyrogram_message_not_modified():
    try:
        from pyrogram.errors import MessageNotModified

        return MessageNotModified
    except Exception:
        class _FallbackMessageNotModified(Exception):
            pass

        return _FallbackMessageNotModified


def _pyrogram_keyboard_classes():
    try:
        from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        return InlineKeyboardButton, InlineKeyboardMarkup
    except Exception:
        class _FallbackButton:
            def __init__(self, text: str, url: str = ""):
                self.text = text
                self.url = url

        class _FallbackMarkup:
            def __init__(self, inline_keyboard):
                self.inline_keyboard = inline_keyboard

        return _FallbackButton, _FallbackMarkup


async def _edit_existing_deliveries(
    batch: Dict[str, Any],
    payload: Dict[str, Any],
    settings: Dict[str, Any],
    bot,
    revision: int,
) -> List[str]:
    """Edit each destination's already-sent message. Returns updated destinations."""
    handle = _database()
    if handle is None:
        return []
    html_parse_mode = _pyrogram_html_parse_mode()
    MessageNotModified = _pyrogram_message_not_modified()

    message_ids = dict(batch.get("message_ids") or {})
    edit_attempts = dict(batch.get("edit_attempts") or {})
    updated: List[str] = []
    needs_recovery: List[str] = []
    captions = payload.get("captions") or []
    owner_pattern = f"^{re.escape(str(batch.get('batch_id') or ''))}(_r\\d+)?$"

    for destination in ("channel", "group"):
        if not captions:
            continue
        if not settings.get(f"{destination}_enabled"):
            continue
        chat_ref = _chat_ref(settings.get(f"{destination}_id"))
        if not chat_ref:
            continue
        message_id = message_ids.get(destination)
        if not message_id:
            # Recover message_id from an already-SENT delivery if batch.message_ids
            # was not yet populated or came from an earlier revision.
            sent_delivery = await handle[DELIVERIES_COLLECTION].find_one(
                {
                    "owner_id": {"$regex": owner_pattern},
                    "destination_type": destination,
                    "status": "SENT",
                },
                sort=[("sent_at", -1)],
            )
            if sent_delivery and sent_delivery.get("message_id") is not None:
                message_id = sent_delivery.get("message_id")
                message_ids[destination] = int(message_id)
                await handle[BATCHES_COLLECTION].update_one(
                    {"_id": batch["_id"]},
                    {"$set": {f"message_ids.{destination}": int(message_id)}},
                )
        if not message_id:
            # If a delivery is still PENDING / RETRY_PENDING in the queue,
            # update its payload in place instead of spawning a second row.
            pending_delivery = await handle[DELIVERIES_COLLECTION].find_one(
                {
                    "owner_id": {"$regex": owner_pattern},
                    "destination_type": destination,
                    "status": {"$in": ["PENDING", "RETRY_PENDING"]},
                }
            )
            if pending_delivery:
                await handle[DELIVERIES_COLLECTION].update_one(
                    {"_id": pending_delivery["_id"]},
                    {
                        "$set": {
                            "caption": captions[0],
                            "poster": payload.get("poster") or "",
                            "buttons": payload.get("buttons") or [],
                            "revision": revision,
                            "updated_at": _now(),
                        }
                    },
                )
                updated.append(destination)
                continue
            in_flight_delivery = await handle[DELIVERIES_COLLECTION].find_one(
                {
                    "owner_id": {"$regex": owner_pattern},
                    "destination_type": destination,
                    "status": "PROCESSING",
                }
            )
            if in_flight_delivery:
                batch["_defer_late_retry"] = True
                updated.append(destination)
                continue
            needs_recovery.append(destination)
            continue

        caption = captions[0]
        markup = _build_markup(
            {
                "buttons": payload.get("buttons") or [],
                "button_url": payload.get("button_url"),
                "button_text": payload.get("button_text"),
            }
        )
        edited = False
        failure_category = ""
        try:
            await bot.edit_message_caption(
                chat_id=chat_ref,
                message_id=int(message_id),
                caption=caption,
                parse_mode=html_parse_mode,
                reply_markup=markup,
            )
            edited = True
        except MessageNotModified:
            edited = True
        except Exception as exc:
            if "MESSAGE_NOT_MODIFIED" in str(exc).upper():
                edited = True
            elif classify_telegram_error(exc) == "flood":
                logger.warning(
                    "Feature 46 live edit flood-limited (%s/%s): %s",
                    batch.get("batch_id"),
                    destination,
                    safe_error_text(exc),
                )
                batch["_defer_late_retry"] = True
                updated.append(destination)
                continue
            elif isinstance(exc, (ConnectionError, TimeoutError, OSError)):
                failure_category = "transient"
                logger.warning(
                    "Feature 46 live edit transient network error (%s/%s): %s",
                    batch.get("batch_id"),
                    destination,
                    safe_error_text(exc),
                )
            elif classify_telegram_error(exc) == "permanent":
                failure_category = "permanent"
                logger.warning(
                    "Feature 46 live edit permanent error (%s/%s): %s",
                    batch.get("batch_id"),
                    destination,
                    safe_error_text(exc),
                )
            else:
                # The original notification may have been delivered as text (the
                # poster failed, which must never block delivery), so a caption
                # edit is impossible. Fall back to editing the text in place.
                if hasattr(bot, "edit_message_text"):
                    try:
                        await bot.edit_message_text(
                            chat_id=chat_ref,
                            message_id=int(message_id),
                            text=caption,
                            parse_mode=html_parse_mode,
                            reply_markup=markup,
                            disable_web_page_preview=True,
                        )
                        edited = True
                    except MessageNotModified:
                        edited = True
                    except Exception as text_exc:
                        if "MESSAGE_NOT_MODIFIED" in str(text_exc).upper():
                            edited = True
                        elif classify_telegram_error(text_exc) == "flood":
                            batch["_defer_late_retry"] = True
                            updated.append(destination)
                            continue
                        else:
                            failure_category = classify_telegram_error(text_exc)
                            logger.warning(
                                "Feature 46 live edit failed (%s/%s, %s): %s",
                                batch.get("batch_id"),
                                destination,
                                failure_category,
                                safe_error_text(text_exc),
                            )
                else:
                    failure_category = classify_telegram_error(exc)

        if not edited:
            if failure_category == "permanent":
                message_ids.pop(destination, None)
                edit_attempts[destination] = 0
                await handle[BATCHES_COLLECTION].update_one(
                    {"_id": batch["_id"]},
                    {
                        "$set": {
                            "message_ids": message_ids,
                            "edit_attempts": edit_attempts,
                        }
                    },
                )
                needs_recovery.append(destination)
            else:
                attempts_now = int(edit_attempts.get(destination) or 0) + 1
                edit_attempts[destination] = attempts_now
                if attempts_now >= 3:
                    # Exhausted transient edit retries: recover safely once
                    message_ids.pop(destination, None)
                    edit_attempts[destination] = 0
                    await handle[BATCHES_COLLECTION].update_one(
                        {"_id": batch["_id"]},
                        {
                            "$set": {
                                "message_ids": message_ids,
                                "edit_attempts": edit_attempts,
                            }
                        },
                    )
                    needs_recovery.append(destination)
                else:
                    await handle[BATCHES_COLLECTION].update_one(
                        {"_id": batch["_id"]},
                        {"$set": {"edit_attempts": edit_attempts}},
                    )
                    batch["_defer_late_retry"] = True
                    updated.append(destination)
            continue

        edit_attempts[destination] = 0
        await handle[BATCHES_COLLECTION].update_one(
            {"_id": batch["_id"]},
            {"$set": {"edit_attempts": edit_attempts}},
        )
        await handle[DELIVERIES_COLLECTION].update_one(
            {
                "owner_id": {"$regex": owner_pattern},
                "destination_type": destination,
            },
            {
                "$set": {
                    "caption": caption,
                    "buttons": payload.get("buttons") or [],
                    "revision": revision,
                    "status": "SENT",
                    "updated_at": _now(),
                }
            },
        )
        updated.append(destination)

    if needs_recovery:
        for dest in needs_recovery:
            existing_pending = await handle[DELIVERIES_COLLECTION].find_one(
                {
                    "owner_id": {"$regex": owner_pattern},
                    "destination_type": dest,
                    "status": {"$in": ["PENDING", "RETRY_PENDING"]},
                }
            )
            if existing_pending:
                await handle[DELIVERIES_COLLECTION].update_one(
                    {"_id": existing_pending["_id"]},
                    {
                        "$set": {
                            "caption": captions[0],
                            "poster": payload.get("poster") or "",
                            "buttons": payload.get("buttons") or [],
                            "revision": revision,
                            "updated_at": _now(),
                        }
                    },
                )
            else:
                dest_settings = dict(settings)
                for other_dest in ("channel", "group"):
                    dest_settings[f"{other_dest}_enabled"] = (other_dest == dest)
                await _create_deliveries(
                    f"{batch['batch_id']}_r{revision}", payload, dest_settings
                )
            updated.append(dest)
        await process_deliveries(bot)

    return updated


def _build_markup(delivery: Dict[str, Any]):
    try:
        InlineKeyboardButton, InlineKeyboardMarkup = _pyrogram_keyboard_classes()

        # Two-button notifications carry an explicit ``buttons`` list. Each
        # button is placed on its own row (vertical layout) and validated
        # independently so a bad second URL never removes the primary CTA.
        rows: List[List[Any]] = []
        for item in delivery.get("buttons") or []:
            if not isinstance(item, dict):
                continue
            url = item.get("url") or ""
            if not validate_button_url(url):
                continue
            label = normalize_button_text(item.get("text"), "")
            if not label:
                continue
            rows.append([InlineKeyboardButton(label, url=str(url).strip())])
        if rows:
            return InlineKeyboardMarkup(rows)
        # Legacy single-button delivery (digest, direct deliveries, old rows).
        url = delivery.get("button_url") or ""
        if not validate_button_url(url):
            return None
        label = normalize_button_text(delivery.get("button_text"), "GET NOW")
        return InlineKeyboardMarkup([[InlineKeyboardButton(label, url=url)]])
    except Exception:
        return None


async def _poster_usable(poster: str) -> bool:
    """Validate a poster before sending, without ever blocking delivery."""
    if not str(poster or "").lower().startswith(("http://", "https://")):
        return False
    try:
        from Lootere.utils.imdb_metadata import poster_is_usable

        usable, reason = await poster_is_usable(poster)
        if not usable:
            logger.info("Skipping unusable poster: %s", safe_error_text(reason))
        return bool(usable)
    except Exception:
        # Validation is best-effort; let Telegram attempt the photo.
        return True


async def _poster_image(poster: str) -> Tuple[bytes, str, str]:
    """Download and validate a poster for re-upload. Never raises."""
    try:
        from Lootere.utils.imdb_metadata import fetch_poster_bytes

        data, filename, reason = await fetch_poster_bytes(poster)
        if not data:
            logger.info("Poster download failed (%s): %s", _poster_label(poster), reason)
        return data, filename, reason
    except Exception as exc:
        logger.info("Poster download failed (%s): %s", _poster_label(poster), safe_error_text(exc))
        return b"", "", safe_error_text(exc)


async def _attempt_poster(
    bot,
    chat_ref: Any,
    poster: str,
    caption: str,
    photo_kwargs: Dict[str, Any],
    delivery: Dict[str, Any],
) -> Any:
    """Try to send the poster photo. Returns the message or ``None``.

    The poster is an optional enhancement: every failure path returns ``None``
    so the caller can still deliver the text notification. FloodWait is the
    only exception that propagates (the retry queue keeps its cooldown).
    """
    if not await _poster_usable(poster):
        delivery["poster_status"] = "not_usable"
        delivery["poster_error"] = "poster URL failed validation"
        return None
    try:
        message = await bot.send_photo(
            chat_id=chat_ref, photo=poster, caption=caption, **photo_kwargs
        )
        delivery["poster_status"] = "sent"
        delivery["poster_error"] = ""
        return message
    except Exception as exc:
        if classify_telegram_error(exc) == "flood":
            raise
        delivery["poster_status"] = "failed"
        delivery["poster_error"] = safe_error_text(exc)
        logger.warning(
            "Poster URL send failed at Telegram stage (%s): %s",
            delivery.get("destination_type") or "notification",
            safe_error_text(exc),
        )
    data, filename, reason = await _poster_image(poster)
    if not data:
        delivery["poster_status"] = "download_failed"
        delivery["poster_error"] = safe_error_text(reason) or "poster download failed"
        logger.info(
            "Poster unavailable at download stage (%s): %s",
            _poster_label(poster),
            reason or "unknown reason",
        )
        return None
    try:
        buffer = io.BytesIO(data)
        buffer.name = filename or "poster.jpg"
        message = await bot.send_photo(
            chat_id=chat_ref, photo=buffer, caption=caption, **photo_kwargs
        )
        delivery["poster_status"] = "sent"
        delivery["poster_error"] = ""
        return message
    except Exception as exc:
        if classify_telegram_error(exc) == "flood":
            raise
        delivery["poster_status"] = "failed"
        delivery["poster_error"] = safe_error_text(exc)
        logger.warning(
            "Poster upload failed at Telegram stage (%s): %s",
            delivery.get("destination_type") or "notification",
            safe_error_text(exc),
        )
        return None


async def _deliver(bot, delivery: Dict[str, Any]) -> Any:
    html_parse_mode = _pyrogram_html_parse_mode()

    chat_ref = _chat_ref(delivery.get("chat_id"))
    markup = _build_markup(delivery)
    caption = str(delivery.get("caption") or "")
    # NOTE: send_photo() does not accept disable_web_page_preview; passing it
    # raised TypeError and silently forced every notification back to text.
    photo_kwargs = {
        "parse_mode": html_parse_mode,
        "reply_markup": markup,
    }
    text_kwargs = {
        "parse_mode": html_parse_mode,
        "reply_markup": markup,
        "disable_web_page_preview": True,
    }
    delivery["poster_status"] = ""
    delivery["poster_error"] = ""
    poster = delivery.get("poster") or ""
    # Telegram photo captions are limited to 1024 characters. Longer captions
    # are still delivered, as text, instead of failing the whole notification.
    if poster and len(caption) > 1024:
        logger.info("Caption too long for a photo caption; sending text instead")
        poster = ""
        delivery["poster_status"] = "caption_too_long"
    if poster:
        logger.info(
            "Sending %s notification photo to %s (poster=%s)",
            delivery.get("destination_type") or "notification",
            chat_ref,
            _poster_label(poster),
        )
        try:
            message = await asyncio.wait_for(
                _attempt_poster(bot, chat_ref, poster, caption, photo_kwargs, delivery),
                timeout=POSTER_ATTEMPT_TIMEOUT,
            )
        except asyncio.TimeoutError:
            message = None
            delivery["poster_status"] = "timeout"
            delivery["poster_error"] = (
                f"poster attempt timed out after {POSTER_ATTEMPT_TIMEOUT}s"
            )
            logger.warning(
                "Poster attempt timed out after %ss (%s); falling back to text",
                POSTER_ATTEMPT_TIMEOUT,
                delivery.get("destination_type") or "notification",
            )
        if message is not None:
            return message
    else:
        delivery["poster_status"] = delivery.get("poster_status") or "no_poster"
    # Text delivery is independent of the poster outcome and always carries the
    # GET NOW button.
    return await bot.send_message(chat_id=chat_ref, text=caption, **text_kwargs)


async def process_deliveries(bot, limit: int = 20) -> int:
    handle = _database()
    if handle is None or bot is None:
        return 0
    settings = await get_settings()
    max_attempts = max(1, int(settings.get("max_delivery_attempts") or MAX_DELIVERY_ATTEMPTS))
    sent_or_failed = 0
    for _ in range(limit):
        now = _now()
        delivery = await handle[DELIVERIES_COLLECTION].find_one_and_update(
            {
                "status": {"$in": ["PENDING", "RETRY_PENDING"]},
                "next_retry_at": {"$lte": now},
            },
            {"$set": {"status": "PROCESSING", "updated_at": now}},
            sort=[("next_retry_at", 1)],
            return_document=True,
        )
        if not delivery:
            break
        attempts = int(delivery.get("attempts") or 0)
        try:
            # The hard timeout is a watchdog: if Telegram (or a photo upload)
            # stalls, this delivery is released and the worker moves on to the
            # next one instead of wedging the whole notification queue.
            message = await asyncio.wait_for(
                _deliver(bot, delivery), timeout=DELIVERY_ATTEMPT_TIMEOUT
            )
        except Exception as exc:
            timed_out = isinstance(exc, asyncio.TimeoutError)
            attempts += 1
            category = "transient" if timed_out else classify_telegram_error(exc)
            if timed_out:
                error_text = (
                    f"delivery attempt timed out after {DELIVERY_ATTEMPT_TIMEOUT}s"
                )
            else:
                error_text = safe_error_text(exc)
            if category == "flood":
                wait = 30 if timed_out else int(getattr(exc, "x", 30) or 30)
                status = "RETRY_PENDING"
                next_retry = _now() + timedelta(seconds=max(5, wait))
            elif category == "permanent" or attempts >= max_attempts:
                status = "FAILED"
                next_retry = _now()
            else:
                status = "RETRY_PENDING"
                next_retry = _now() + timedelta(seconds=retry_delay_seconds(attempts))
            await handle[DELIVERIES_COLLECTION].update_one(
                {"_id": delivery["_id"]},
                {
                    "$set": {
                        "status": status,
                        "attempts": attempts,
                        "last_error": error_text,
                        "poster_status": delivery.get("poster_status") or "",
                        "poster_error": delivery.get("poster_error") or "",
                        "next_retry_at": next_retry,
                        "updated_at": _now(),
                    }
                },
            )
            if status == "FAILED":
                logger.error(
                    "Notification delivery permanently failed (%s/%s): %s",
                    delivery.get("destination_type"),
                    delivery.get("delivery_id"),
                    error_text,
                )
            sent_or_failed += 1
            continue
        await handle[DELIVERIES_COLLECTION].update_one(
            {"_id": delivery["_id"]},
            {
                "$set": {
                    "status": "SENT",
                    "message_id": getattr(message, "id", None),
                    "sent_at": _now(),
                    "updated_at": _now(),
                    "last_error": "",
                    "poster_status": delivery.get("poster_status") or "",
                    "poster_error": delivery.get("poster_error") or "",
                }
            },
        )
        # Remember the real Telegram message id per destination so late
        # arrivals can edit this exact message instead of posting a new one.
        await _record_message_id(
            delivery.get("owner_id"),
            delivery.get("destination_type"),
            getattr(message, "id", None),
        )
        sent_or_failed += 1
    return sent_or_failed


async def _record_message_id(owner_id: Any, destination: Any, message_id: Any) -> None:
    handle = _database()
    if handle is None or not owner_id or not destination or message_id is None:
        return
    if not destination:
        return
    base_owner_id = re.sub(r"_r\d+$", "", str(owner_id))
    try:
        await handle[BATCHES_COLLECTION].update_one(
            {"batch_id": base_owner_id},
            {
                "$set": {
                    f"message_ids.{destination}": int(message_id),
                    "state": "PUBLISHED",
                    "published_at": _now(),
                    "updated_at": _now(),
                }
            },
        )
    except Exception:
        logger.debug("Could not record message id for %s", owner_id, exc_info=True)


async def _flag_late_arrival(event: Dict[str, Any]) -> None:
    """Mark an active/published batch as needing a live update for a late arrival."""
    handle = _database()
    if handle is None:
        return
    logical_id = event.get("logical_id")
    if not logical_id:
        return
    try:
        add_to_set: Dict[str, Any] = {"event_ids": event["event_id"]}
        if event.get("quality"):
            add_to_set["quality_variants"] = event.get("quality")
        await handle[BATCHES_COLLECTION].update_many(
            {"logical_id": logical_id, "state": {"$in": ["PROCESSING", "READY", "PUBLISHED"]}},
            {
                "$addToSet": add_to_set,
                "$set": {
                    "has_late_arrivals": True,
                    "late_state": "IDLE",
                    "late_retry_count": 0,
                    "updated_at": _now(),
                },
            },
        )
        logger.info("Feature 46 late arrival flagged for %s", logical_id)
    except Exception:
        logger.debug("Could not flag late arrival for %s", logical_id, exc_info=True)


async def recover_pending_work(stale_minutes: int = 10) -> None:
    handle = _database()
    if handle is None:
        return
    stale = _now() - timedelta(minutes=max(0, int(stale_minutes)))
    try:
        await handle[DELIVERIES_COLLECTION].update_many(
            {"status": "PROCESSING", "updated_at": {"$lt": stale}},
            {"$set": {"status": "RETRY_PENDING", "next_retry_at": _now()}},
        )
        await handle[EVENTS_COLLECTION].update_many(
            {"state": "PROCESSING", "processing_started_at": {"$lt": stale}},
            {"$set": {"state": "PENDING"}},
        )
        # An interrupted batch must go back to OPEN with its window already
        # elapsed so the next worker cycle publishes it immediately. Its
        # max_window_end is preserved, so recovery can never extend a batch.
        await handle[BATCHES_COLLECTION].update_many(
            {"state": "PROCESSING", "processing_started_at": {"$lt": stale}},
            {"$set": {"state": "OPEN", "window_end": _now()}},
        )
        await handle[BATCHES_COLLECTION].update_many(
            {"late_state": "PROCESSING"},
            {"$set": {"late_state": "IDLE"}},
        )
        # Consolidate any duplicate active batches sharing the same logical_id
        active_batches = await handle[BATCHES_COLLECTION].find(
            {"state": {"$in": ["OPEN", "PROCESSING", "READY", "PUBLISHED"]}}
        ).to_list(length=500)
        by_logical: Dict[str, List[Dict[str, Any]]] = {}
        for b in active_batches:
            lid = b.get("logical_id")
            if lid:
                by_logical.setdefault(str(lid), []).append(b)
        for lid, group in by_logical.items():
            if len(group) <= 1:
                continue
            group.sort(
                key=lambda doc: (
                    0 if doc.get("message_ids") else 1,
                    0 if doc.get("state") in ("PUBLISHED", "READY") else 1,
                    str(doc.get("created_at") or ""),
                )
            )
            primary = group[0]
            merged_events = list(primary.get("event_ids") or [])
            merged_qualities = list(primary.get("quality_variants") or [])
            added_new = False
            for dup in group[1:]:
                for eid in dup.get("event_ids") or []:
                    if eid not in merged_events:
                        merged_events.append(eid)
                        added_new = True
                for q in dup.get("quality_variants") or []:
                    if q and q not in merged_qualities:
                        merged_qualities.append(q)
                await handle[BATCHES_COLLECTION].delete_one({"_id": dup["_id"]})
            update_fields: Dict[str, Any] = {
                "event_ids": merged_events,
                "quality_variants": merged_qualities,
                "updated_at": _now(),
            }
            if added_new and primary.get("state") in ("PUBLISHED", "READY"):
                update_fields["has_late_arrivals"] = True
                update_fields["late_state"] = "IDLE"
            await handle[BATCHES_COLLECTION].update_one(
                {"_id": primary["_id"]},
                {"$set": update_fields},
            )
    except Exception:
        logger.exception("Feature 46 recovery failed")


async def process_once(bot) -> Dict[str, int]:
    batches = await process_due_batches(bot)
    late = await process_late_updates(bot)
    events = await process_pending_events(bot)
    deliveries = await process_deliveries(bot)
    return {"batches": batches, "late": late, "events": events, "deliveries": deliveries}


# ---------------------------------------------------------------------------
# Weekly digest
# ---------------------------------------------------------------------------
async def maybe_publish_weekly_digest(bot) -> Optional[str]:
    handle = _database()
    if handle is None or bot is None:
        return None
    settings = await get_settings(force=True)
    if not settings.get("digest_enabled"):
        return None
    tz = get_timezone(settings.get("timezone"))
    now_local = _now().astimezone(tz)
    scheduled = most_recent_sunday(now_local, parse_hhmm(settings.get("digest_time")))
    last_raw = settings.get("digest_last_published_at") or ""
    last = None
    if last_raw:
        try:
            last = datetime.fromisoformat(str(last_raw))
            if last.tzinfo is None:
                last = last.replace(tzinfo=dt_timezone.utc)
        except ValueError:
            last = None
    if last is None:
        if now_local - scheduled <= timedelta(hours=24):
            last = scheduled.astimezone(dt_timezone.utc) - timedelta(days=7)
        else:
            baseline = scheduled.astimezone(dt_timezone.utc)
            await save_settings(digest_last_published_at=baseline.isoformat())
            return None
    if scheduled <= last:
        return None

    period_start = last
    period_end = _now()
    period_key = scheduled.date().isoformat()
    digest_id = "dig_" + hashlib.sha256(period_key.encode()).hexdigest()[:20]
    existing = await handle[DIGESTS_COLLECTION].find_one({"digest_id": digest_id})
    if existing:
        await save_settings(digest_last_published_at=scheduled.isoformat())
        return digest_id

    cursor = handle[EVENTS_COLLECTION].find(
        {
            "indexed_at": {"$gte": period_start, "$lt": period_end},
            "state": {"$ne": "CANCELLED"},
        }
    ).sort("indexed_at", 1)
    events = [event async for event in cursor]
    caption = build_digest_caption(events, period_start, period_end, settings)
    pages = _with_page_numbers(paginate_text(caption, MAX_MESSAGE_LENGTH))
    payload = {
        "owner_id": digest_id,
        "kind": "digest",
        "captions": pages,
        "poster": "",
        "button_text": normalize_button_text(
            settings.get("digest_button_text"), "VIEW ALL UPLOADS"
        ),
        "button_url": _resolve_button_url(settings, "digest", bot),
    }
    summary = summarize_events(events)
    try:
        await handle[DIGESTS_COLLECTION].insert_one(
            {
                "digest_id": digest_id,
                "period_key": period_key,
                "period_start": period_start,
                "period_end": period_end,
                "page_count": len(pages),
                "summary": summary,
                "created_at": _now(),
                "published_at": None,
            }
        )
    except Exception:
        return digest_id
    await _create_deliveries(digest_id, payload, settings)
    await save_settings(digest_last_published_at=scheduled.isoformat())
    logger.info("Weekly digest queued for period %s (%s events)", period_key, len(events))
    return digest_id


async def force_publish_weekly_digest(bot, admin_id: Optional[int] = None) -> Optional[str]:
    """Admin-requested digest (an explicit resend is allowed)."""
    handle = _database()
    if handle is None or bot is None:
        return None
    settings = await get_settings(force=True)
    tz = get_timezone(settings.get("timezone"))
    now_local = _now().astimezone(tz)
    scheduled = most_recent_sunday(now_local, parse_hhmm(settings.get("digest_time")))
    period_end = _now()
    period_start = scheduled.astimezone(dt_timezone.utc)
    period_key = f"{scheduled.date().isoformat()}-resend-{int(period_end.timestamp())}"
    digest_id = "dig_" + hashlib.sha256(period_key.encode()).hexdigest()[:20]
    cursor = handle[EVENTS_COLLECTION].find(
        {
            "indexed_at": {"$gte": period_start, "$lt": period_end},
            "state": {"$ne": "CANCELLED"},
        }
    ).sort("indexed_at", 1)
    events = [event async for event in cursor]
    caption = build_digest_caption(events, period_start, period_end, settings)
    pages = _with_page_numbers(paginate_text(caption, MAX_MESSAGE_LENGTH))
    payload = {
        "owner_id": digest_id,
        "kind": "digest",
        "captions": pages,
        "poster": "",
        "button_text": normalize_button_text(
            settings.get("digest_button_text"), "VIEW ALL UPLOADS"
        ),
        "button_url": _resolve_button_url(settings, "digest", bot),
    }
    try:
        await handle[DIGESTS_COLLECTION].insert_one(
            {
                "digest_id": digest_id,
                "period_key": period_key,
                "period_start": period_start,
                "period_end": period_end,
                "page_count": len(pages),
                "summary": summarize_events(events),
                "created_at": _now(),
                "published_at": None,
                "requested_by": int(admin_id) if admin_id is not None else None,
            }
        )
    except Exception:
        return None
    await _create_deliveries(digest_id, payload, settings)
    return digest_id


async def notification_worker_loop(bot) -> None:
    await recover_pending_work()
    while True:
        try:
            await asyncio.wait_for(process_once(bot), timeout=WORKER_CYCLE_TIMEOUT)
            await asyncio.wait_for(
                maybe_publish_weekly_digest(bot), timeout=WORKER_CYCLE_TIMEOUT
            )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            logger.error(
                "Feature 46 worker cycle exceeded %ss; releasing stalled work",
                WORKER_CYCLE_TIMEOUT,
            )
            await recover_pending_work(stale_minutes=0)
        except Exception:
            logger.exception("Feature 46 worker iteration failed")
        await asyncio.sleep(WORKER_INTERVAL)


async def start_notification_services(bot) -> None:
    global _worker_task
    await ensure_notification_indexes()
    settings = await get_settings(force=True)
    # Booleans only: confirms the running process actually read the configured
    # switches without leaking destination IDs or secrets into the logs.
    logger.info(
        "Feature 46 config: enabled=%s channel=%s group=%s poster=%s",
        bool(settings.get("enabled")),
        bool(settings.get("channel_enabled") and settings.get("channel_id")),
        bool(settings.get("group_enabled") and settings.get("group_id")),
        bool(settings.get("poster_enabled")),
    )
    if _worker_task is not None and not _worker_task.done():
        return
    _worker_task = asyncio.create_task(notification_worker_loop(bot))
    logger.info("Feature 46 notification worker started")


# ---------------------------------------------------------------------------
# Admin-facing helpers
# ---------------------------------------------------------------------------
async def check_destination(bot, chat_id: Any) -> Tuple[bool, str]:
    if bot is None:
        return False, "Bot client unavailable."
    ref = _chat_ref(chat_id)
    if ref is None:
        return False, "Destination is not configured."
    try:
        from pyrogram import enums

        chat = await bot.get_chat(ref)
        me = await bot.get_me()
        member = await bot.get_chat_member(ref, me.id)
        status = getattr(member, "status", None)
        if status not in (
            enums.ChatMemberStatus.ADMINISTRATOR,
            enums.ChatMemberStatus.OWNER,
            "administrator",
            "creator",
        ):
            return False, "Bot must be an administrator in this chat."
        privileges = getattr(member, "privileges", None)
        chat_type = getattr(chat, "type", None)
        if chat_type in (enums.ChatType.CHANNEL, "channel") and privileges is not None:
            if not getattr(privileges, "can_post_messages", True):
                return False, "Bot lacks permission to post messages in this channel."
        return True, f"OK: {getattr(chat, 'title', ref)}"
    except Exception as exc:
        return False, safe_error_text(exc)


async def send_test_notification(bot, fallback_chat_id: int) -> List[Tuple[str, bool, str]]:
    settings = await get_settings(force=True)
    html_parse_mode = _pyrogram_html_parse_mode()
    InlineKeyboardButton, InlineKeyboardMarkup = _pyrogram_keyboard_classes()

    primary_label = normalize_button_text(settings.get("primary_button_text"), "GET FILE")
    primary_url = _resolve_button_url(settings, "movie", bot)
    channel_label = normalize_button_text(
        settings.get("channel_button_text"), "UPDATE CHANNEL"
    )
    channel_url = str(settings.get("channel_button_url") or _CHANNEL_URL_DEFAULT).strip()
    rows = []
    if validate_button_url(primary_url):
        rows.append([InlineKeyboardButton(primary_label, url=str(primary_url).strip())])
    if validate_button_url(channel_url):
        rows.append([InlineKeyboardButton(channel_label, url=channel_url)])
    markup = InlineKeyboardMarkup(rows) if rows else None
    text = "<b>🔔 TEST NOTIFICATION</b>\n\nFeature 46 auto upload notifications are configured."
    results: List[Tuple[str, bool, str]] = []
    targets = []
    for destination in ("channel", "group"):
        if settings.get(f"{destination}_enabled") and settings.get(f"{destination}_id"):
            targets.append((destination, _chat_ref(settings.get(f"{destination}_id"))))
    if not targets:
        targets.append(("admin", fallback_chat_id))
    for name, chat_ref in targets:
        try:
            await bot.send_message(
                chat_ref,
                text,
                parse_mode=html_parse_mode,
                reply_markup=markup,
                disable_web_page_preview=True,
            )
            results.append((name, True, "sent"))
        except Exception as exc:
            results.append((name, False, safe_error_text(exc)))
    return results


async def preview_notification(kind: str) -> str:
    settings = await get_settings(force=True)
    if kind == "series":
        events = [
            {
                "event_id": "preview",
                "category": "series",
                "title": "Example Series",
                "year": "2026",
                "season": 1,
                "episode": index,
                "episode_code": f"E{index:02d} S01",
                "quality": "1080p" if index % 2 else "720p",
                "language": "Hindi",
                "file_name": "Example.Series.S01E01.1080p.Hindi.mkv",
                "series_key": "example series",
            }
            for index in range(1, 6)
        ]
        return "\n\n---\n\n".join(build_series_captions(events, {}, settings))
    event = {
        "event_id": "preview",
        "category": "movie",
        "title": "Example Movie",
        "year": "2025",
        "quality": "1080p",
        "language": "Hindi",
        "file_name": "Example.Movie.2025.1080p.Hindi.mkv",
        "series_key": "example movie",
    }
    return build_movie_caption(event, {}, settings)


async def get_statistics() -> Dict[str, Any]:
    handle = _database()
    stats: Dict[str, Any] = {
        "events": 0,
        "movies": 0,
        "series_batches": 0,
        "episodes": 0,
        "channel_sent": 0,
        "group_sent": 0,
        "failed": 0,
        "pending": 0,
        "retries": 0,
        "digests": 0,
        "last_success": None,
    }
    if handle is None:
        return stats
    try:
        stats["events"] = await handle[EVENTS_COLLECTION].count_documents({})
        stats["movies"] = await handle[EVENTS_COLLECTION].count_documents({"category": "movie"})
        stats["series_batches"] = await handle[BATCHES_COLLECTION].count_documents(
            {"state": {"$in": ["READY", "PUBLISHED", "FINALIZED"]}}
        )
        stats["episodes"] = await handle[EVENTS_COLLECTION].count_documents({"category": "series"})
        stats["channel_sent"] = await handle[DELIVERIES_COLLECTION].count_documents(
            {"destination_type": "channel", "status": "SENT"}
        )
        stats["group_sent"] = await handle[DELIVERIES_COLLECTION].count_documents(
            {"destination_type": "group", "status": "SENT"}
        )
        stats["failed"] = await handle[DELIVERIES_COLLECTION].count_documents({"status": "FAILED"})
        stats["pending"] = await handle[DELIVERIES_COLLECTION].count_documents(
            {"status": {"$in": ["PENDING", "RETRY_PENDING", "PROCESSING"]}}
        )
        stats["digests"] = await handle[DIGESTS_COLLECTION].count_documents({})
        async for delivery in handle[DELIVERIES_COLLECTION].find(
            {"status": "SENT", "attempts": {"$gt": 0}}, {"attempts": 1}
        ):
            stats["retries"] += int(delivery.get("attempts") or 0)
        last = await handle[DELIVERIES_COLLECTION].find_one(
            {"status": "SENT"}, sort=[("sent_at", -1)]
        )
        if last:
            stats["last_success"] = last.get("sent_at")
    except Exception:
        logger.exception("Failed to compute Feature 46 statistics")
    return stats


async def list_failed_notifications(limit: int = 10) -> List[Dict[str, Any]]:
    handle = _database()
    if handle is None:
        return []
    try:
        cursor = handle[DELIVERIES_COLLECTION].find({"status": "FAILED"}).sort(
            [("updated_at", -1)]
        ).limit(limit)
        return [item async for item in cursor]
    except Exception:
        return []


async def list_pending_notifications(limit: int = 10) -> List[Dict[str, Any]]:
    handle = _database()
    if handle is None:
        return []
    try:
        cursor = handle[DELIVERIES_COLLECTION].find(
            {"status": {"$in": ["PENDING", "RETRY_PENDING", "PROCESSING"]}}
        ).sort([("created_at", 1)]).limit(limit)
        return [item async for item in cursor]
    except Exception:
        return []


async def override_metadata(
    title: str,
    year: Any = "",
    rating: Any = "",
    genres: Any = "",
    poster: Any = "",
    plot: Any = "",
    imdb_id: Any = "",
    category: str = "movie",
) -> bool:
    """Admin manual correction, stored in the metadata cache for a long period."""
    handle = _database()
    if handle is None or not clean_metadata_value(title):
        return False
    category = "series" if str(category).lower() == "series" else "movie"
    cache_key = "|".join([category, series_key(title), str(year or "")])
    metadata = normalize_metadata(
        {
            "title": title,
            "year": year,
            "rating": rating,
            "genres": genres,
            "poster": poster,
            "plot": plot,
            "imdb_id": imdb_id,
        }
    )
    try:
        await handle[METADATA_COLLECTION].update_one(
            {"cache_key": cache_key},
            {
                "$set": {
                    "cache_key": cache_key,
                    "metadata": metadata,
                    "expires_at": _now() + timedelta(days=3650),
                    "updated_at": _now(),
                    "overridden": True,
                }
            },
            upsert=True,
        )
        return True
    except Exception:
        logger.exception("Failed to store metadata override")
        return False


async def retry_failed_notifications() -> int:
    handle = _database()
    if handle is None:
        return 0
    try:
        result = await handle[DELIVERIES_COLLECTION].update_many(
            {"status": "FAILED"},
            {
                "$set": {
                    "status": "PENDING",
                    "attempts": 0,
                    "last_error": "",
                    "next_retry_at": _now(),
                    "updated_at": _now(),
                }
            },
        )
        return int(getattr(result, "modified_count", 0) or 0)
    except Exception:
        return 0


async def get_recent_events(limit: int = 10) -> List[Dict[str, Any]]:
    handle = _database()
    if handle is None:
        return []
    try:
        cursor = handle[EVENTS_COLLECTION].find({}).sort([("indexed_at", -1)]).limit(limit)
        return [item async for item in cursor]
    except Exception:
        return []


async def get_digest_history(limit: int = 5) -> List[Dict[str, Any]]:
    handle = _database()
    if handle is None:
        return []
    try:
        cursor = handle[DIGESTS_COLLECTION].find({}).sort([("created_at", -1)]).limit(limit)
        return [item async for item in cursor]
    except Exception:
        return []


async def reset_templates(admin_id: Optional[int] = None) -> None:
    await save_settings(
        admin_id,
        movie_caption_template=DEFAULT_MOVIE_TEMPLATE,
        series_caption_template=DEFAULT_SERIES_TEMPLATE,
        digest_caption_template=DEFAULT_DIGEST_TEMPLATE,
        button_text="GET NOW",
        primary_button_text="GET FILE",
        channel_button_text="UPDATE CHANNEL",
        channel_button_url=_CHANNEL_URL_DEFAULT,
        digest_button_text="VIEW ALL UPLOADS",
    )
