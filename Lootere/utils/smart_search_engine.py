# Smart Search Result Engine for RKMOVIESZIP (Feature 2)
#
# Display-only, backward-compatible formatting layer.
# - Never mutates persisted database records or in-memory Media objects.
# - Conservatively removes promotional/channel branding, @usernames, uploader/leech
#   tags, and bracketed promo noise while preserving meaningful title words.
# - Extracts title, season/episode, year, quality, and language only when present;
#   never invents missing metadata.
# - Formats file sizes consistently in GB to two decimal places (e.g. 1.45GB, 0.62GB).
# - Supports 10 independent admin text styles for Movies (default=7 Metadata) and
#   Series (default=10 Double-Line) with Preview Before Apply (default=ON).

from copy import deepcopy
from dataclasses import dataclass
from datetime import date as _dt_date, datetime as _dt_datetime
from html import escape as html_escape
import logging
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

SMART_STYLE_SETTING_KEY = "SMART_SEARCH_STYLE_CONFIG"

DEFAULT_MOVIE_STYLE = 7       # 7 = Metadata
DEFAULT_SERIES_STYLE = 10     # 10 = Double-Line
DEFAULT_PREVIEW_ENABLED = True

STYLE_NAMES: Dict[int, str] = {
    1: "Quotation",
    2: "Bold",
    3: "Blockquote",
    4: "Code",
    5: "Numbered",
    6: "Emoji Separator",
    7: "Metadata",
    8: "Minimal",
    9: "Bracket",
    10: "Double-Line",
}

STYLE_NAME_TO_ID: Dict[str, int] = {
    name.lower().replace("-", "_").replace(" ", "_"): style_id
    for style_id, name in STYLE_NAMES.items()
}
STYLE_NAME_TO_ID.update({str(style_id): style_id for style_id in STYLE_NAMES})

# In-memory fallback store and pending preview state (keyed by scope/admin)
_MEMORY_STYLE_CONFIG: Dict[str, Dict[str, Any]] = {}
_PENDING_STYLE_PREVIEWS: Dict[Tuple[int, str], Dict[str, Any]] = {}

_FILE_EXTENSION_RE = re.compile(
    r"\.(?:mkv|mp4|avi|mov|webm|m4v|flv|ts|wmv|mpg|mpeg|m2ts|srt|ass|sub)$",
    flags=re.IGNORECASE,
)

# Bracketed promo tags that do NOT contain meaningful media metadata
_PROMO_BRACKET_KEYWORDS_RE = re.compile(
    r"(?i)(?:@\w+|t\.me/|telegram\.me/|https?://|www\.|\b(?:join|channel|official|"
    r"uploaded|uploader|leech|team|group|links?|movies?|series|request|backup|"
    r"index|bot|files?|cinema|rockers|tamilmv|blasters|bolly4u|vegamovies|"
    r"filmyzilla|filmywap|mp4moviez|pagalworld|kuttymovies|isaimini|moviesda)\b|"
    r"\.[a-z]{2,5}\b)"
)

_METADATA_KEEP_IN_BRACKETS_RE = re.compile(
    r"(?i)\b(?:s\d{1,2}\s*e\d{1,3}|e\d{1,3}\s*s\d{1,2}|season\s*\d+|episode\s*\d+|\d{1,2}\s*x\s*\d{1,3}|"
    r"360\s*p|480\s*p|540\s*p|720\s*p|1080\s*p|1440\s*p|2160\s*p|4\s*k|8\s*k|"
    r"hindi|english|tamil|telugu|malayalam|kannada|punjabi|marathi|gujarati|"
    r"bengali|dual\s*audio|multi\s*audio|(?:19\d{2}|20[0-2]\d|2030))\b"
)

_LEADING_SITE_OR_HANDLE_RE = re.compile(
    r"^\s*(?:@[A-Za-z0-9.]+(?:_[A-Za-z0-9.]+)*\s+[-_.:|]*\s*|"
    r"@[A-Za-z0-9.]*?(?:bot|movies?|zip|uploads?|official|channel|links?|hub|club|team|lootere|venom|rkmovies)[A-Za-z0-9.]*[-_.:|\s]+|"
    r"@[A-Za-z0-9.]+[-_.:|]+\s*|"
    r"(?:https?://)?(?:www\.)?[A-Za-z0-9-]+\.(?:com|org|net|in|me|to|cc|tf|wf|lol|xyz|live|club|site|info|pro|top|pw|pk|co|phd|art|fun|lat| monster|one|pics|run|skin|surf|vip|win)\s*[-_.:|]+\s*)+",
    flags=re.IGNORECASE,
)

_LEADING_PROMO_PREFIX_RE = re.compile(
    r"(?i)^\s*(?:[a-z0-9_.]*(?:movies?zip|rkmovies\w*|lootere\w*|deadpool\w*)|"
    r"venom(?:[-_.\s]*(?:movies?|bot|official|hub|club|links?|team|channel|uploads?))?|"
    r"(?:team|channel|uploads?|releases?|official|bot))\s*[-_.:|]+\s*"
)

_INLINE_HANDLE_OR_URL_RE = re.compile(
    r"(?i)(?:(?<!\w)@[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*\b|https?://\S+|t\.me/\S+|telegram\.me/\S+|"
    r"\bwww\.[A-Za-z0-9-]+\.[a-z]{2,6}\b)"
)

# Series Season/Episode patterns
_SERIES_PATTERNS = (
    # S21E01, S01.E02, S01_E02, S01 E02, S01EP02, S01 - Ep 02, S01E01-E08
    re.compile(
        r"(?:^|[\s._+\-\[\(])S(?:eason)?[\s._+\-]*0*(?P<season>\d{1,2})[\s._+\-:;|]*(?:Episode|Ep\.?|E)[\s._+\-]*0*(?P<episode>\d{1,3})(?=$|[\s._+\-\]\)]|(?:to|and|&)[\s._+\-]*[eE]?\d)",
        flags=re.IGNORECASE,
    ),
    # E01 S21, E01.S21, Ep01 S02
    re.compile(
        r"(?:^|[\s._+\-\[\(])(?:Episode|Ep\.?|E)\s*0*(?P<episode>\d{1,3})[\s._+\-:;|]*S(?:eason)?\s*0*(?P<season>\d{1,2})(?=$|[\s._+\-\]\)])",
        flags=re.IGNORECASE,
    ),
    # Season 21 Episode 01
    re.compile(
        r"(?:^|[\s._+\-\[\(])Season[\s._+\-]*0*(?P<season>\d{1,2})[\s._+\-:;|]*(?:Episode|Ep\.?|E)[\s._+\-]*0*(?P<episode>\d{1,3})(?=$|[\s._+\-\]\)])",
        flags=re.IGNORECASE,
    ),
    # 1x02, 01x02 (avoid matching video resolutions like 1920x1080 or spaced codec tags like "10 x264")
    re.compile(
        r"(?:^|[\s._+\-\[\(])(?<!\d)0*(?P<season>\d{1,2})[xX]0*(?P<episode>\d{1,3})(?=$|[\s._+\-\]\)])",
        flags=re.IGNORECASE,
    ),
)

_STANDALONE_SEASON_RE = re.compile(
    r"(?:^|[\s._+\-\[\(])(?:Season[\s._+\-]*0*(?P<s_word>\d{1,2})|S0*(?P<s_code>\d{1,2}))(?=$|[\s._+\-\]\)])",
    flags=re.IGNORECASE,
)

_STANDALONE_EPISODE_RE = re.compile(
    r"(?:^|[\s._+\-\[\(])(?:Episode[\s._+\-]*0*(?P<e_word>\d{1,3})|Ep\.?[\s._+\-]*0*(?P<e_short>\d{1,3})|E(?P<e_code>\d{1,3}))(?=$|[\s._+\-\]\)]|(?:to|and|&)[\s._+\-]*[eE]?\d)",
    flags=re.IGNORECASE,
)

# Quality patterns (ordered from most specific to general)
_QUALITY_PATTERNS: Sequence[Tuple[re.Pattern, str]] = (
    (re.compile(r"(?:^|[\s._+\-\[\(])1080\s*p[\s._+\-]*hq(?=$|[\s._+\-\]\)])", re.I), "1080p HQ"),
    (re.compile(r"(?:^|[\s._+\-\[\(])2160\s*p(?=$|[\s._+\-\]\)])", re.I), "2160p"),
    (re.compile(r"(?:^|[\s._+\-\[\(])(?:4\s*k|uhd)(?=$|[\s._+\-\]\)])", re.I), "4K"),
    (re.compile(r"(?:^|[\s._+\-\[\(])1440\s*p(?=$|[\s._+\-\]\)])", re.I), "1440p"),
    (re.compile(r"(?:^|[\s._+\-\[\(])1080\s*p(?=$|[\s._+\-\]\)])", re.I), "1080p"),
    (re.compile(r"(?:^|[\s._+\-\[\(])720\s*p(?=$|[\s._+\-\]\)])", re.I), "720p"),
    (re.compile(r"(?:^|[\s._+\-\[\(])540\s*p(?=$|[\s._+\-\]\)])", re.I), "540p"),
    (re.compile(r"(?:^|[\s._+\-\[\(])480\s*p(?=$|[\s._+\-\]\)])", re.I), "480p"),
    (re.compile(r"(?:^|[\s._+\-\[\(])360\s*p(?=$|[\s._+\-\]\)])", re.I), "360p"),
)

# Language patterns (only matched in metadata zone or explicit bracket/trailing tokens)
_LANGUAGE_PATTERNS: Sequence[Tuple[re.Pattern, str]] = (
    (re.compile(r"(?:^|[\s._+\-\[\(])dual[\s._+\-]*audio(?=$|[\s._+\-\]\)])", re.I), "Dual Audio"),
    (re.compile(r"(?:^|[\s._+\-\[\(])multi[\s._+\-]*audio(?=$|[\s._+\-\]\)])", re.I), "Multi Audio"),
    (re.compile(r"(?:^|[\s._+\-\[\(])(?:hindi|hin)(?=$|[\s._+\-\]\)])", re.I), "Hindi"),
    (re.compile(r"(?:^|[\s._+\-\[\(])(?:english|eng)(?=$|[\s._+\-\]\)])", re.I), "English"),
    (re.compile(r"(?:^|[\s._+\-\[\(])(?:tamil|tam)(?=$|[\s._+\-\]\)])", re.I), "Tamil"),
    (re.compile(r"(?:^|[\s._+\-\[\(])(?:telugu|tel)(?=$|[\s._+\-\]\)])", re.I), "Telugu"),
    (re.compile(r"(?:^|[\s._+\-\[\(])(?:malayalam|mal)(?=$|[\s._+\-\]\)])", re.I), "Malayalam"),
    (re.compile(r"(?:^|[\s._+\-\[\(])(?:kannada|kan)(?=$|[\s._+\-\]\)])", re.I), "Kannada"),
    (re.compile(r"(?:^|[\s._+\-\[\(])(?:punjabi|pun)(?=$|[\s._+\-\]\)])", re.I), "Punjabi"),
    (re.compile(r"(?:^|[\s._+\-\[\(])(?:marathi|mar)(?=$|[\s._+\-\]\)])", re.I), "Marathi"),
    (re.compile(r"(?:^|[\s._+\-\[\(])(?:gujarati|guj)(?=$|[\s._+\-\]\)])", re.I), "Gujarati"),
    (re.compile(r"(?:^|[\s._+\-\[\(])(?:bengali|ben)(?=$|[\s._+\-\]\)])", re.I), "Bengali"),
    (re.compile(r"(?:^|[\s._+\-\[\(])(?:korean|kor)(?=$|[\s._+\-\]\)])", re.I), "Korean"),
    (re.compile(r"(?:^|[\s._+\-\[\(])(?:japanese|jap|jpn)(?=$|[\s._+\-\]\)])", re.I), "Japanese"),
)

MIN_VALID_RELEASE_YEAR = 1900
MAX_VALID_RELEASE_YEAR = 2030

_YEAR_TOKEN_RE = re.compile(
    r"(?:^|[\s._+\-\[\(])(?P<year>19\d{2}|20[0-2]\d|2030)(?=$|[\s._+\-\]\)])"
)

_YEAR_FALSE_PREFIX_RE = re.compile(
    r"(?i)(?:^|[\s._+\-\[\(])(?:episode|ep\.?|e|season|s|part|pt\.?|vol\.?|chapter|ch\.?|size)[\s._+\-:;|]*0*$"
)

_YEAR_FALSE_SUFFIX_RE = re.compile(
    r"(?i)^[\s._+\-]*(?:[xX×][\s._+\-]*\d{3,4}\b|(?:mb|gb|kb|tb|kbps|mbps|p|i|fps|hz|bit|ch)\b)"
)

_MONTH_NAME_TO_NUM: Dict[str, int] = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

_RELEASE_DATE_PATTERNS: Sequence[Tuple[re.Pattern, str]] = (
    # ISO / YYYY-MM-DD or YYYY.MM.DD or YYYY/MM/DD
    (
        re.compile(
            r"(?:^|[\s._+\-\[\(])(?P<y>19\d{2}|20[0-2]\d|2030)[-\/.](?P<m>0[1-9]|1[0-2])[-\/.](?P<d>0[1-9]|[12]\d|3[01])(?=$|[\s._+\-\]\)])"
        ),
        "ymd",
    ),
    # DD Mon YYYY (e.g. "14 Aug 2025", "10 January 2025")
    (
        re.compile(
            r"(?:^|[\s._+\-\[\(])(?P<d>0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?[\s._+\-]+(?P<mon>Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)[\s._+\-,]+(?P<y>19\d{2}|20[0-2]\d|2030)(?=$|[\s._+\-\]\)])",
            flags=re.IGNORECASE,
        ),
        "dmy_text",
    ),
    # Mon DD, YYYY (e.g. "Aug 14, 2025", "January 10 2025")
    (
        re.compile(
            r"(?:^|[\s._+\-\[\(])(?P<mon>Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)[\s._+\-]+(?P<d>0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?[\s._+\-,]+(?P<y>19\d{2}|20[0-2]\d|2030)(?=$|[\s._+\-\]\)])",
            flags=re.IGNORECASE,
        ),
        "mdy_text",
    ),
)

# Technical codec/rip tokens removed when cleaning title/tail
_TECHNICAL_JUNK_RE = re.compile(
    r"(?i)(?:^|[\s._+\-\[\(])(?:"
    r"web[\s._+\-]*dl|webrip|web[\s._+\-]*rip|bluray|blu[\s._+\-]*ray|brrip|bdrip|"
    r"hdrip|hd[\s._+\-]*rip|dvdrip|hdtv|hdcam|camrip|predvd|pre[\s._+\-]*dvd|hdtc|hdts|"
    r"x264|x265|h\.?264|h\.?265|hevc|avc|10bit|10[\s._+\-]*bit|8bit|hdr|hdr10|dv|dolby[\s._+\-]*vision|"
    r"aac\d*(?:\.\d+)?|ddp?\s*\d*(?:\.\d+)?|ac3|eac3|dts|atmos|truehd|flac|mp3|"
    r"esubs?|esub|m?subs?|subtitles?|org|original|uncut|extended|remastered|proper|repack|"
    r"nf|amzn|dsnp|atvp|hmax|zee5|sonyliv|hotstar|jio|voot|ullu|mx|aha"
    r")(?=$|[\s._+\-\]\)])"
)


@dataclass(frozen=True)
class SmartMediaMetadata:
    raw_file_name: str
    cleaned_file_name: str
    category: str  # "movie" or "series"
    title: str
    year: Optional[str]
    season: Optional[int]
    episode: Optional[int]
    episode_code: Optional[str]
    quality: Optional[str]
    language: Optional[str]
    size_bytes: int
    size_gb: str
    file_id: Optional[str] = None


def _validate_release_year_int(value: Any) -> Optional[int]:
    """Validate that a year value is an integer within [MIN_VALID_RELEASE_YEAR, MAX_VALID_RELEASE_YEAR]."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if MIN_VALID_RELEASE_YEAR <= value <= MAX_VALID_RELEASE_YEAR else None
    text = str(value).strip()
    if re.fullmatch(r"\d{4}", text):
        yr = int(text)
        return yr if MIN_VALID_RELEASE_YEAR <= yr <= MAX_VALID_RELEASE_YEAR else None
    return None


def _is_valid_year_match(text: str, ym: re.Match, require_title_prefix: bool = True) -> bool:
    """Ensure a 4-digit year match is not a leading numeric title, resolution, file size, or episode number."""
    prefix = text[:ym.start()]
    if require_title_prefix and not re.search(r"[A-Za-z0-9]", prefix.strip(" -_.:|[](){}")):
        return False
    if _YEAR_FALSE_PREFIX_RE.search(prefix):
        return False
    suffix = text[ym.end():]
    if _YEAR_FALSE_SUFFIX_RE.search(suffix):
        return False
    yr = _validate_release_year_int(ym.group("year"))
    return yr is not None


def _extract_date_from_text(
    text: str,
    require_title_prefix: bool = False,
    boundary: Optional[int] = None,
) -> Optional[Tuple[int, int, int]]:
    """Extract a validated full release date from text as (year, YYYYMMDD_ordinal, match_start)."""
    if not text:
        return None
    effective_boundary = boundary if boundary is not None else len(text)
    candidates: List[Tuple[int, int, int]] = []
    for pattern, _kind in _RELEASE_DATE_PATTERNS:
        for dm in pattern.finditer(text):
            prefix = text[:dm.start()]
            if require_title_prefix and not re.search(r"[A-Za-z0-9]", prefix.strip(" -_.:|[](){}")):
                continue
            try:
                y = int(dm.group("y"))
                if not (MIN_VALID_RELEASE_YEAR <= y <= MAX_VALID_RELEASE_YEAR):
                    continue
                if "m" in dm.groupdict() and dm.group("m") is not None:
                    m = int(dm.group("m"))
                else:
                    mon_str = str(dm.group("mon") or "").strip().lower()
                    m = _MONTH_NAME_TO_NUM.get(mon_str, 0)
                d = int(dm.group("d"))
                valid_dt = _dt_date(y, m, d)
                ordinal = valid_dt.year * 10000 + valid_dt.month * 100 + valid_dt.day
                token_start = dm.start()
                if text[token_start] in " ._+-([":
                    token_start += 1
                candidates.append((valid_dt.year, ordinal, token_start))
            except (TypeError, ValueError):
                continue
    if not candidates:
        return None
    before_boundary = [c for c in candidates if c[2] < effective_boundary]
    return before_boundary[-1] if before_boundary else candidates[0]


def _parse_stored_release_date(value: Any) -> Optional[Tuple[int, int]]:
    """Parse a stored release_date field (date, datetime, ISO string, or '14 Aug 2025') into (year, YYYYMMDD)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, _dt_datetime):
        if MIN_VALID_RELEASE_YEAR <= value.year <= MAX_VALID_RELEASE_YEAR:
            return value.year, value.year * 10000 + value.month * 100 + value.day
        return None
    if isinstance(value, _dt_date):
        if MIN_VALID_RELEASE_YEAR <= value.year <= MAX_VALID_RELEASE_YEAR:
            return value.year, value.year * 10000 + value.month * 100 + value.day
        return None
    text = str(value).strip()
    if not text:
        return None
    parsed_date = _extract_date_from_text(text, require_title_prefix=False)
    if parsed_date is not None:
        return parsed_date[0], parsed_date[1]
    return None


def format_size_gb(size_bytes: Any) -> str:
    """Format file size in GB consistently to two decimal places (e.g. '1.45GB', '0.62GB')."""
    try:
        numeric_bytes = max(0.0, float(size_bytes or 0))
    except (TypeError, ValueError):
        numeric_bytes = 0.0
    gb_value = numeric_bytes / float(1024 ** 3)
    return f"{gb_value:.2f}GB"


def clean_promotional_filename(file_name: str) -> str:
    """Conservatively remove promotional/channel branding, @usernames, and promo brackets
    from a display copy without removing meaningful title words or metadata."""
    if not file_name:
        return ""

    text = str(file_name)
    text = _FILE_EXTENSION_RE.sub("", text)

    # 1. Remove leading bracketed blocks if they don't hold media metadata
    while True:
        leading_bracket = re.match(r"^\s*[\[\(\{]([^\]\)\}]{1,80})[\]\)\}]\s*[-_.:|]*\s*", text)
        if not leading_bracket:
            break
        inner = leading_bracket.group(1)
        if _METADATA_KEEP_IN_BRACKETS_RE.search(inner) and not _PROMO_BRACKET_KEYWORDS_RE.search(inner):
            break
        text = text[leading_bracket.end():]

    # 2. Remove any bracketed block anywhere that clearly contains promo handles/domains
    def _strip_promo_bracket(match: re.Match) -> str:
        inner = match.group(1)
        if _PROMO_BRACKET_KEYWORDS_RE.search(inner) and not _METADATA_KEEP_IN_BRACKETS_RE.search(inner):
            return " "
        return match.group(0)

    text = re.sub(r"[\[\(\{]([^\]\)\}]{1,80})[\]\)\}]", _strip_promo_bracket, text)

    # 3. Strip leading @handles, domains, and uploader/channel prefixes
    text = _LEADING_SITE_OR_HANDLE_RE.sub("", text)
    text = _LEADING_PROMO_PREFIX_RE.sub("", text)

    # 4. Strip inline @handles and URLs
    text = _INLINE_HANDLE_OR_URL_RE.sub(" ", text)

    # 5. Normalize separators into single spaces
    text = re.sub(r"[_\.+]+", " ", text)
    text = re.sub(r"\s{2,}", " ", text).strip(" -_.:|[](){}")
    return text or str(file_name).strip()


def _normalize_title_text(raw_title: str) -> str:
    cleaned = re.sub(r"[\[\(\{\]\)\}]", " ", raw_title)
    cleaned = re.sub(r"[\s._+\-]+", " ", cleaned).strip(" -_.:|•")
    if not cleaned:
        return ""
    # If the title is all lowercase or all uppercase (and >3 chars), apply smart title casing
    alpha_chars = [c for c in cleaned if c.isalpha()]
    if len(alpha_chars) >= 4 and (cleaned.islower() or cleaned.isupper()):
        cleaned = " ".join(
            word.upper() if re.fullmatch(r"(?:ii|iii|iv|vi|vii|viii|ix|xi|xii|uk|usa|tv)", word, re.I)
            else word.capitalize()
            for word in cleaned.split()
        )
    return cleaned


def parse_smart_media_item(
    file_or_name: Any,
    file_size: Optional[int] = None,
    caption: Optional[str] = None,
) -> SmartMediaMetadata:
    """Parse a media object or filename into conservative display metadata without mutating input."""
    if isinstance(file_or_name, str):
        raw_name = file_or_name
        resolved_size = int(file_size or 0)
        resolved_file_id = None
    elif isinstance(file_or_name, Mapping):
        raw_name = str(
            file_or_name.get("_raw_file_name")
            or file_or_name.get("file_name")
            or ""
        )
        resolved_size = int(
            file_size if file_size is not None else (file_or_name.get("file_size") or 0)
        )
        resolved_file_id = file_or_name.get("file_id") or file_or_name.get("_id")
    else:
        raw_name = str(
            getattr(file_or_name, "_raw_file_name", None)
            or getattr(file_or_name, "file_name", "")
            or ""
        )
        resolved_size = int(
            file_size
            if file_size is not None
            else (getattr(file_or_name, "file_size", 0) or 0)
        )
        resolved_file_id = getattr(file_or_name, "file_id", None)

    cleaned = clean_promotional_filename(raw_name)

    # 1. Detect series Season / Episode
    season: Optional[int] = None
    episode: Optional[int] = None
    series_anchor_start: Optional[int] = None

    for pattern in _SERIES_PATTERNS:
        m = pattern.search(cleaned)
        if m:
            season = int(m.group("season"))
            episode = int(m.group("episode"))
            series_anchor_start = m.start()
            break

    if season is None and episode is None:
        s_match = _STANDALONE_SEASON_RE.search(cleaned)
        e_match = _STANDALONE_EPISODE_RE.search(cleaned)
        if s_match:
            s_val = s_match.group("s_word") or s_match.group("s_code")
            season = int(s_val)
            series_anchor_start = s_match.start()
        if e_match:
            e_val = e_match.group("e_word") or e_match.group("e_short") or e_match.group("e_code")
            episode = int(e_val)
            if series_anchor_start is None or e_match.start() < series_anchor_start:
                series_anchor_start = e_match.start()

    is_series = season is not None or episode is not None
    category = "series" if is_series else "movie"

    if season is not None and episode is not None:
        episode_code: Optional[str] = f"E{episode:02d} S{season:02d}"
    elif episode is not None:
        episode_code = f"E{episode:02d}"
    elif season is not None:
        episode_code = f"S{season:02d}"
    else:
        episode_code = None

    # 2. Detect Quality (only if present)
    quality: Optional[str] = None
    quality_anchor_start: Optional[int] = None
    for q_pattern, q_label in _QUALITY_PATTERNS:
        qm = q_pattern.search(cleaned)
        if qm:
            quality = q_label
            if quality_anchor_start is None or qm.start() < quality_anchor_start:
                quality_anchor_start = qm.start()
            break

    # 3. Detect Release Date / Release Year (conservatively, never stripping a numeric-only title
    #    like "1917" or "2012", and keeping title years like "Wonder Woman 1984" when a release
    #    year "2020" follows)
    year: Optional[str] = None
    year_anchor_start: Optional[int] = None
    non_year_anchors = [
        pos for pos in (series_anchor_start, quality_anchor_start) if pos is not None and pos > 0
    ]
    boundary = min(non_year_anchors) if non_year_anchors else len(cleaned)

    date_extracted = _extract_date_from_text(
        cleaned, require_title_prefix=True, boundary=boundary
    )
    if date_extracted is not None:
        year = str(date_extracted[0])
        year_anchor_start = date_extracted[2]
    else:
        year_matches = [
            ym
            for ym in _YEAR_TOKEN_RE.finditer(cleaned)
            if _is_valid_year_match(cleaned, ym, require_title_prefix=True)
        ]
        if year_matches:
            before_boundary = [ym for ym in year_matches if ym.start() < boundary]
            chosen_ym = before_boundary[-1] if before_boundary else year_matches[0]
            year = chosen_ym.group("year")
            year_anchor_start = chosen_ym.start()

    # 4. Determine where the Title zone ends and Metadata zone begins
    anchors = [
        pos
        for pos in (series_anchor_start, quality_anchor_start, year_anchor_start)
        if pos is not None and pos > 0
    ]
    tech_match = _TECHNICAL_JUNK_RE.search(cleaned)
    if tech_match and tech_match.start() > 0:
        anchors.append(tech_match.start())

    first_anchor = min(anchors) if anchors else None

    # 5. Extract Language ONLY from the metadata zone (or trailing/bracketed tokens), never from inside the title phrase
    language_search_zone = cleaned[first_anchor:] if first_anchor is not None else ""
    if first_anchor is not None:
        pre_brackets = re.findall(r"[\[\(\{]([^\]\)\}]{1,40})[\]\)\}]", cleaned[:first_anchor])
        if pre_brackets:
            language_search_zone = f"{language_search_zone} {' '.join(pre_brackets)}".strip()
    if not language_search_zone:
        # Check if original raw name had bracketed language or trailing language after at least one title word
        tokens = cleaned.split()
        if len(tokens) >= 2:
            language_search_zone = " ".join(tokens[1:])

    detected_languages: List[str] = []
    for lang_pattern, lang_label in _LANGUAGE_PATTERNS:
        if lang_pattern.search(language_search_zone):
            if lang_label not in detected_languages:
                detected_languages.append(lang_label)

    if "Dual Audio" in detected_languages:
        language: Optional[str] = "Dual Audio"
    elif "Multi Audio" in detected_languages:
        language = "Multi Audio"
    elif detected_languages:
        language = " + ".join(detected_languages[:2])
    else:
        language = None

    # 6. Extract Clean Title
    if first_anchor is not None:
        raw_title_candidate = cleaned[:first_anchor]
        def _strip_pre_anchor_lang_bracket(match: re.Match) -> str:
            inner = match.group(1)
            for lang_pattern, _ in _LANGUAGE_PATTERNS:
                if lang_pattern.search(inner):
                    return " "
            return match.group(0)
        raw_title_candidate = re.sub(
            r"[\[\(\{]([^\]\)\}]{1,40})[\]\)\}]",
            _strip_pre_anchor_lang_bracket,
            raw_title_candidate,
        )
        raw_title_candidate = _TECHNICAL_JUNK_RE.sub(" ", raw_title_candidate)
    else:
        raw_title_candidate = cleaned
        # Strip any detected trailing language or technical tokens from raw_title_candidate
        for lang_pattern, _ in _LANGUAGE_PATTERNS:
            raw_title_candidate = lang_pattern.sub(" ", raw_title_candidate)
        raw_title_candidate = _TECHNICAL_JUNK_RE.sub(" ", raw_title_candidate)

    title = _normalize_title_text(raw_title_candidate)
    if not title:
        # Fallback to cleaned name stripped of obvious technical tags
        fallback = _TECHNICAL_JUNK_RE.sub(" ", cleaned)
        title = _normalize_title_text(fallback) or cleaned or "Media File"

    return SmartMediaMetadata(
        raw_file_name=raw_name,
        cleaned_file_name=cleaned,
        category=category,
        title=title,
        year=year,
        season=season,
        episode=episode,
        episode_code=episode_code,
        quality=quality,
        language=language,
        size_bytes=resolved_size,
        size_gb=format_size_gb(resolved_size),
        file_id=str(resolved_file_id) if resolved_file_id is not None else None,
    )


_QUALITY_SORT_RANK: Dict[str, int] = {
    "360p": 1,
    "480p": 2,
    "540p": 3,
    "720p": 4,
    "1080p": 5,
    "1080p HQ": 6,
    "1440p": 7,
    "2160p": 8,
    "4K": 8,
}


def _extract_sort_fields(file_or_name: Any) -> Tuple[str, int, str]:
    """Extract (file_name, file_size, file_id) without mutating the source object."""
    if isinstance(file_or_name, str):
        return file_or_name, 0, ""
    if isinstance(file_or_name, Mapping):
        name = str(
            file_or_name.get("_raw_file_name")
            or file_or_name.get("file_name")
            or ""
        )
        try:
            size = int(file_or_name.get("file_size") or 0)
        except (TypeError, ValueError):
            size = 0
        fid = str(file_or_name.get("file_id") or file_or_name.get("_id") or "")
        return name, size, fid
    name = str(
        getattr(file_or_name, "_raw_file_name", None)
        or getattr(file_or_name, "file_name", "")
        or ""
    )
    try:
        size = int(getattr(file_or_name, "file_size", 0) or 0)
    except (TypeError, ValueError):
        size = 0
    fid = str(getattr(file_or_name, "file_id", "") or getattr(file_or_name, "_id", "") or "")
    return name, size, fid


def _get_optional_field(obj: Any, field_name: str) -> Any:
    if isinstance(obj, str) or obj is None:
        return None
    if isinstance(obj, Mapping):
        return obj.get(field_name)
    return getattr(obj, field_name, None)


def extract_release_metadata(
    file_or_name: Any,
    parsed: Optional[SmartMediaMetadata] = None,
) -> Tuple[Optional[int], int]:
    """Extract reliable (release_year, release_date_ordinal) for search sorting.

    Priority (FR-02):
    1. Existing stored release year / release date fields on the document (`release_year`, `year`,
       `imdb_year`, `release_date`, `aired_date`, `premiere_date`).
    2. Release date / release year conservatively parsed from the filename.
    3. Release date / release year conservatively parsed from the document caption (if present).

    Never mistakes resolutions (1080p, 2160p), file sizes, season/episode numbers, or numeric-only
    leading titles (e.g. '1917' without a release year) for a release year.
    Never invents a release year or release date when missing.
    """
    stored_year: Optional[int] = None
    stored_date_ordinal: int = 0

    for date_key in ("release_date", "aired_date", "premiere_date", "imdb_release_date"):
        raw_dt = _get_optional_field(file_or_name, date_key)
        parsed_dt = _parse_stored_release_date(raw_dt)
        if parsed_dt is not None:
            stored_year, stored_date_ordinal = parsed_dt
            break

    for year_key in ("release_year", "year", "imdb_year"):
        raw_yr = _get_optional_field(file_or_name, year_key)
        valid_yr = _validate_release_year_int(raw_yr)
        if valid_yr is not None:
            if stored_year is None:
                stored_year = valid_yr
            elif stored_date_ordinal > 0 and (stored_date_ordinal // 10000) != valid_yr:
                # Prefer explicit stored year if stored date year mismatched
                stored_year = valid_yr
                stored_date_ordinal = 0
            break

    raw_name, size_bytes, _ = _extract_sort_fields(file_or_name)
    if parsed is None:
        parsed = parse_smart_media_item(file_or_name, file_size=size_bytes)

    filename_year = _validate_release_year_int(parsed.year)
    filename_date_ordinal = 0
    cleaned_name = parsed.cleaned_file_name or clean_promotional_filename(raw_name)
    fn_date = _extract_date_from_text(cleaned_name, require_title_prefix=True)
    if fn_date is not None:
        if filename_year is None or fn_date[0] == filename_year:
            filename_year = fn_date[0]
            filename_date_ordinal = fn_date[1]

    resolved_year = stored_year if stored_year is not None else filename_year
    resolved_date_ordinal = (
        stored_date_ordinal
        if (stored_date_ordinal > 0 and (resolved_year is None or (stored_date_ordinal // 10000) == resolved_year))
        else (
            filename_date_ordinal
            if (filename_date_ordinal > 0 and (resolved_year is None or (filename_date_ordinal // 10000) == resolved_year))
            else 0
        )
    )

    # Caption fallback if year or full date is still missing
    raw_caption = _get_optional_field(file_or_name, "caption")
    if raw_caption and str(raw_caption).strip() and str(raw_caption).strip() != raw_name:
        caption_text = re.sub(r"<[^>]+>", " ", str(raw_caption))
        cleaned_caption = clean_promotional_filename(caption_text)
        if resolved_date_ordinal == 0:
            cap_date = _extract_date_from_text(cleaned_caption, require_title_prefix=False)
            if cap_date is not None and (resolved_year is None or cap_date[0] == resolved_year):
                if resolved_year is None:
                    resolved_year = cap_date[0]
                resolved_date_ordinal = cap_date[1]
        if resolved_year is None:
            cap_parsed = parse_smart_media_item(cleaned_caption)
            cap_year = _validate_release_year_int(cap_parsed.year)
            if cap_year is not None:
                resolved_year = cap_year

    return resolved_year, resolved_date_ordinal


class _ReverseStr(str):
    """Helper for Z-A title sorting while keeping inner quality/episode sort keys ascending."""

    def __lt__(self, other: object) -> bool:
        if isinstance(other, str):
            return str.__gt__(self, other)
        return NotImplemented

    def __gt__(self, other: object) -> bool:
        if isinstance(other, str):
            return str.__lt__(self, other)
        return NotImplemented


def series_sort_key(file_or_name: Any) -> Tuple[int, int, int, int, str, int, int, int, int, str, str]:
    """Shared release-year + numeric episode sort key for search results.

    Ordering rules:
    1. Series episodes with both season & episode (bucket 0) and partial series (bucket 1)
       maintain strict numeric Season ASC -> Episode ASC -> Quality Rank ASC ordering (FR-08).
    2. Movies / non-episode releases (bucket 2) sort by:
       - Valid release year present first, missing/invalid release year last (FR-04).
       - Release Year DESC (newest release year first, FR-01).
       - Release Date DESC when available within the same release year (FR-03).
       - Normalized Title ASC (groups all qualities 480p/720p/1080p of the same release together, FR-07,
         and provides a deterministic tie-breaker for same-year titles, FR-03).
       - Quality rank ASC (360p -> 480p -> 540p -> 720p -> 1080p -> 1080p HQ -> 1440p -> 2160p/4K).
       - File size ASC, cleaned filename ASC, and file_id ASC as stable tie-breakers.
    """
    raw_name, size_bytes, file_id = _extract_sort_fields(file_or_name)
    parsed = parse_smart_media_item(file_or_name, file_size=size_bytes)

    has_season = parsed.season is not None
    has_episode = parsed.episode is not None

    if has_season and has_episode:
        bucket = 0
        season_num = int(parsed.season)
        episode_num = int(parsed.episode)
    elif has_season or has_episode:
        bucket = 1
        season_num = int(parsed.season) if has_season else 999999
        episode_num = int(parsed.episode) if has_episode else 999999
    else:
        bucket = 2
        season_num = 999999
        episode_num = 999999

    if bucket in (0, 1):
        has_valid_year = 0
        year_sort = 0
        date_sort = 0
        title_group = ""
    else:
        release_year, release_date_ordinal = extract_release_metadata(file_or_name, parsed=parsed)
        has_valid_year = 0 if release_year is not None else 1
        year_sort = -int(release_year) if release_year is not None else 0
        date_sort = (
            -int(release_date_ordinal)
            if (release_year is not None and release_date_ordinal > 0)
            else 0
        )
        title_group = (parsed.title or "").casefold()

    quality_rank = _QUALITY_SORT_RANK.get(parsed.quality or "", 99)
    stable_name = (parsed.cleaned_file_name or raw_name).casefold()
    return (
        bucket,
        has_valid_year,
        year_sort,
        date_sort,
        title_group,
        season_num,
        episode_num,
        quality_rank,
        size_bytes,
        stable_name,
        file_id,
    )


def sort_search_results(files: Sequence[Any], sort_by: str = "season") -> List[Any]:
    """Sort an entire search result collection globally before pagination.

    Supported sort_by modes:
    - "season" / "latest" / "year_desc" (Default): Latest Release First
      (Release Year DESC -> Release Date DESC, missing years last, qualities grouped,
       and series numeric Season ASC -> Episode ASC preserved).
    - "oldest" / "year_asc": Oldest Release First
      (Release Year ASC -> Release Date ASC, missing years last).
    - "title" / "a_z" / "title_asc": Alphabetical A–Z.
    - "z_a" / "title_desc": Alphabetical Z–A.
    """
    items = list(files)
    if len(items) <= 1:
        return items

    mode = str(sort_by or "season").strip().lower()

    analyzed: List[Dict[str, Any]] = []
    movie_group_dates: Dict[Tuple[str, int], int] = {}
    series_title_years: Dict[str, int] = {}
    series_title_dates: Dict[str, int] = {}
    distinct_series_titles: set = set()

    for idx, item in enumerate(items):
        raw_name, size_bytes, file_id = _extract_sort_fields(item)
        parsed = parse_smart_media_item(item, file_size=size_bytes)
        release_year, release_date_ordinal = extract_release_metadata(item, parsed=parsed)
        normalized_title = (parsed.title or "").casefold()

        has_season = parsed.season is not None
        has_episode = parsed.episode is not None
        if has_season and has_episode:
            bucket = 0
            season_num = int(parsed.season)
            episode_num = int(parsed.episode)
        elif has_season or has_episode:
            bucket = 1
            season_num = int(parsed.season) if has_season else 999999
            episode_num = int(parsed.episode) if has_episode else 999999
        else:
            bucket = 2
            season_num = 999999
            episode_num = 999999

        if bucket in (0, 1):
            distinct_series_titles.add(normalized_title)
            if release_year is not None:
                prev_yr = series_title_years.get(normalized_title)
                if prev_yr is None or release_year > prev_yr:
                    series_title_years[normalized_title] = release_year
            if release_date_ordinal > 0:
                prev_dt = series_title_dates.get(normalized_title, 0)
                if release_date_ordinal > prev_dt:
                    series_title_dates[normalized_title] = release_date_ordinal
        else:
            if release_year is not None and release_date_ordinal > 0:
                gkey = (normalized_title, release_year)
                prev_dt = movie_group_dates.get(gkey, 0)
                if release_date_ordinal > prev_dt:
                    movie_group_dates[gkey] = release_date_ordinal

        quality_rank = _QUALITY_SORT_RANK.get(parsed.quality or "", 99)
        stable_name = (parsed.cleaned_file_name or raw_name).casefold()

        analyzed.append(
            {
                "idx": idx,
                "item": item,
                "bucket": bucket,
                "season_num": season_num,
                "episode_num": episode_num,
                "release_year": release_year,
                "release_date_ordinal": release_date_ordinal,
                "normalized_title": normalized_title,
                "quality_rank": quality_rank,
                "size_bytes": size_bytes,
                "stable_name": stable_name,
                "file_id": file_id,
            }
        )

    multi_series = len(distinct_series_titles) > 1

    def _build_key(entry: Dict[str, Any]) -> Tuple[Any, ...]:
        bucket = entry["bucket"]
        norm_title = entry["normalized_title"]
        season_num = entry["season_num"]
        episode_num = entry["episode_num"]
        quality_rank = entry["quality_rank"]
        size_bytes = entry["size_bytes"]
        stable_name = entry["stable_name"]
        file_id = entry["file_id"]

        if bucket in (0, 1):
            eff_year = series_title_years.get(norm_title) if multi_series else None
            eff_date = series_title_dates.get(norm_title, 0) if multi_series else 0
            series_title_key = norm_title if multi_series else ""
        else:
            eff_year = entry["release_year"]
            eff_date = (
                movie_group_dates.get((norm_title, eff_year), entry["release_date_ordinal"])
                if eff_year is not None
                else 0
            )
            series_title_key = norm_title

        if mode in ("oldest", "year_asc", "release_asc"):
            if bucket in (0, 1) and not multi_series:
                has_year = 0
                yr_key = 0
                dt_key = 0
            else:
                has_year = 0 if eff_year is not None else 1
                yr_key = int(eff_year) if eff_year is not None else 999999
                dt_key = int(eff_date) if (eff_year is not None and eff_date > 0) else 99999999
            return (
                bucket,
                has_year,
                yr_key,
                dt_key,
                series_title_key,
                season_num,
                episode_num,
                quality_rank,
                size_bytes,
                stable_name,
                file_id,
            )

        if mode in ("title", "a_z", "title_asc", "az"):
            eff_yr_any = entry["release_year"] if bucket == 2 else series_title_years.get(norm_title)
            eff_dt_any = (
                movie_group_dates.get((norm_title, eff_yr_any), entry["release_date_ordinal"])
                if (bucket == 2 and eff_yr_any is not None)
                else series_title_dates.get(norm_title, 0)
            )
            has_year = 0 if eff_yr_any is not None else 1
            yr_key = -int(eff_yr_any) if eff_yr_any is not None else 0
            dt_key = -int(eff_dt_any) if (eff_yr_any is not None and eff_dt_any > 0) else 0
            return (
                norm_title,
                has_year,
                yr_key,
                dt_key,
                bucket,
                season_num,
                episode_num,
                quality_rank,
                size_bytes,
                stable_name,
                file_id,
            )

        if mode in ("z_a", "title_desc", "za"):
            eff_yr_any = entry["release_year"] if bucket == 2 else series_title_years.get(norm_title)
            eff_dt_any = (
                movie_group_dates.get((norm_title, eff_yr_any), entry["release_date_ordinal"])
                if (bucket == 2 and eff_yr_any is not None)
                else series_title_dates.get(norm_title, 0)
            )
            has_year = 0 if eff_yr_any is not None else 1
            yr_key = -int(eff_yr_any) if eff_yr_any is not None else 0
            dt_key = -int(eff_dt_any) if (eff_yr_any is not None and eff_dt_any > 0) else 0
            return (
                _ReverseStr(norm_title),
                has_year,
                yr_key,
                dt_key,
                bucket,
                season_num,
                episode_num,
                quality_rank,
                size_bytes,
                stable_name,
                file_id,
            )

        # Default: Latest Release First ("season", "latest", "year_desc", "release_desc")
        if bucket in (0, 1) and not multi_series:
            has_year = 0
            yr_key = 0
            dt_key = 0
        else:
            has_year = 0 if eff_year is not None else 1
            yr_key = -int(eff_year) if eff_year is not None else 0
            dt_key = -int(eff_date) if (eff_year is not None and eff_date > 0) else 0

        return (
            bucket,
            has_year,
            yr_key,
            dt_key,
            series_title_key,
            season_num,
            episode_num,
            quality_rank,
            size_bytes,
            stable_name,
            file_id,
        )

    analyzed.sort(key=_build_key)
    return [entry["item"] for entry in analyzed]



def format_smart_summary_line(item: SmartMediaMetadata) -> str:
    """Format the canonical metadata summary line matching the PRD target examples:
    - Movie:  `1.45GB | 1080p • Movie Name • 2025` (plus ` • Language` only if known)
    - Series: `0.62GB | 1080p • E01 S21 • Roadies Rebirth 2026` (plus quality/language only if known)
    """
    bullet_parts: List[str] = []

    if item.quality:
        bullet_parts.append(item.quality)

    if item.category == "series":
        if item.episode_code:
            bullet_parts.append(item.episode_code)
        series_title = (
            f"{item.title} {item.year}".strip()
            if item.year and item.year not in item.title
            else item.title
        )
        if series_title:
            bullet_parts.append(series_title)
        if item.language:
            bullet_parts.append(item.language)
    else:
        if item.title:
            bullet_parts.append(item.title)
        if item.year and item.year not in item.title:
            bullet_parts.append(item.year)
        if item.language:
            bullet_parts.append(item.language)

    if not bullet_parts:
        return item.size_gb
    return f"{item.size_gb} | " + " • ".join(bullet_parts)


def _build_clickable_heading_text(item: SmartMediaMetadata, style_id: int) -> str:
    """Build the clickable heading label for Link Style.
    Every series episode gets its own distinct clickable title."""
    if item.category == "series":
        base_series = (
            f"{item.title} {item.year}".strip()
            if item.year and item.year not in item.title
            else item.title
        )
        if item.episode_code:
            if style_id == 7:
                return f"{base_series} ({item.episode_code})"
            return f"{base_series} • {item.episode_code}"
        return base_series

    # Movie heading
    if style_id == 10 and item.year and item.year not in item.title:
        return f"{item.title} ({item.year})"
    return item.title


def render_smart_result_entry(
    item: SmartMediaMetadata,
    file_url: str,
    style_id: Optional[int] = None,
    index: int = 1,
) -> str:
    """Render a single Movie or Series result in Link Style using one of the 10 text styles.
    Guarantees:
    - Clickable title heading (<a href="...">...</a>)
    - Plain metadata below
    - NO duplicate clickable download link
    - Each series episode has its own clickable title
    - Language shown only when known; uncertain/missing metadata omitted.
    """
    default_style = DEFAULT_SERIES_STYLE if item.category == "series" else DEFAULT_MOVIE_STYLE
    resolved_style = style_id if style_id in STYLE_NAMES else default_style

    heading_plain = _build_clickable_heading_text(item, resolved_style)
    heading_escaped = html_escape(heading_plain)
    safe_url = html_escape(str(file_url), quote=True)
    summary_plain = format_smart_summary_line(item)
    summary_escaped = html_escape(summary_plain)

    if resolved_style == 1:
        # 1. Quotation
        return (
            f"“<b><a href='{safe_url}'>{heading_escaped}</a></b>”\n"
            f"❝ {summary_escaped} ❞"
        )

    if resolved_style == 2:
        # 2. Bold
        return (
            f"<b><a href='{safe_url}'>{heading_escaped}</a></b>\n"
            f"<b>{summary_escaped}</b>"
        )

    if resolved_style == 3:
        # 3. Blockquote
        return (
            f"<blockquote><b><a href='{safe_url}'>{heading_escaped}</a></b>\n"
            f"{summary_escaped}</blockquote>"
        )

    if resolved_style == 4:
        # 4. Code
        return (
            f"<b><a href='{safe_url}'>{heading_escaped}</a></b>\n"
            f"<code>{summary_escaped}</code>"
        )

    if resolved_style == 5:
        # 5. Numbered
        return (
            f"<b>{index}. <a href='{safe_url}'>{heading_escaped}</a></b>\n"
            f"{summary_escaped}"
        )

    if resolved_style == 6:
        # 6. Emoji Separator
        lead_icon = "📺" if item.category == "series" else "🎬"
        parts: List[str] = [f"📦 {html_escape(item.size_gb)}"]
        if item.quality:
            parts.append(html_escape(item.quality))
        if item.category == "series" and item.episode_code:
            parts.append(html_escape(item.episode_code))
        title_token = (
            f"{item.title} {item.year}".strip()
            if item.category == "series" and item.year and item.year not in item.title
            else item.title
        )
        if title_token:
            parts.append(html_escape(title_token))
        if item.category == "movie" and item.year and item.year not in item.title:
            parts.append(html_escape(item.year))
        if item.language:
            parts.append(html_escape(item.language))
        meta_line = " 🔹 ".join(parts)
        return (
            f"{lead_icon} <b><a href='{safe_url}'>{heading_escaped}</a></b>\n"
            f"{meta_line}"
        )

    if resolved_style == 7:
        # 7. Metadata (Default for Movies)
        return (
            f"<b><a href='{safe_url}'>{heading_escaped}</a></b>\n"
            f"{summary_escaped}"
        )

    if resolved_style == 8:
        # 8. Minimal
        min_parts: List[str] = [item.size_gb]
        if item.quality:
            min_parts.append(item.quality)
        if item.category == "series" and item.episode_code:
            min_parts.append(item.episode_code)
        if item.category == "movie" and item.year and item.year not in item.title:
            min_parts.append(item.year)
        if item.language:
            min_parts.append(item.language)
        min_line = html_escape(" • ".join(min_parts))
        return (
            f"<a href='{safe_url}'>{heading_escaped}</a>\n"
            f"{min_line}"
        )

    if resolved_style == 9:
        # 9. Bracket
        bracket_parts: List[str] = [f"[{html_escape(item.size_gb)}]"]
        if item.quality:
            bracket_parts.append(f"[{html_escape(item.quality)}]")
        if item.category == "series" and item.episode_code:
            bracket_parts.append(f"[{html_escape(item.episode_code)}]")
        title_token = (
            f"{item.title} {item.year}".strip()
            if item.category == "series" and item.year and item.year not in item.title
            else item.title
        )
        if title_token:
            bracket_parts.append(f"[{html_escape(title_token)}]")
        if item.category == "movie" and item.year and item.year not in item.title:
            bracket_parts.append(f"[{html_escape(item.year)}]")
        if item.language:
            bracket_parts.append(f"[{html_escape(item.language)}]")
        return (
            f"<b><a href='{safe_url}'>[{heading_escaped}]</a></b>\n"
            f"{' '.join(bracket_parts)}"
        )

    # 10. Double-Line (Default for Series)
    return (
        f"<b><a href='{safe_url}'>{heading_escaped}</a></b>\n"
        f"{summary_escaped}"
    )


def normalize_style_id(value: Any, default: int) -> int:
    if isinstance(value, int) and value in STYLE_NAMES:
        return value
    if isinstance(value, str):
        key = value.strip().lower().replace("-", "_").replace(" ", "_")
        if key in STYLE_NAME_TO_ID:
            return STYLE_NAME_TO_ID[key]
    return default


def _normalize_style_config_dict(raw: Any) -> Dict[str, Any]:
    data = dict(raw) if isinstance(raw, Mapping) else {}
    return {
        "movie_style": normalize_style_id(data.get("movie_style"), DEFAULT_MOVIE_STYLE),
        "series_style": normalize_style_id(data.get("series_style"), DEFAULT_SERIES_STYLE),
        "preview_enabled": bool(
            data.get("preview_enabled", DEFAULT_PREVIEW_ENABLED)
            if "preview_enabled" in data
            else DEFAULT_PREVIEW_ENABLED
        ),
    }


async def get_smart_style_config(db_instance: Any = None, scope: str = "global") -> Dict[str, Any]:
    """Retrieve the active Smart Search style configuration (Movie style, Series style, Preview toggle)."""
    target_db = db_instance
    if target_db is None:
        try:
            from database.users_chats_db import db as default_db
            target_db = default_db
        except Exception:
            target_db = None

    setting_key = (
        SMART_STYLE_SETTING_KEY
        if scope == "global"
        else f"{SMART_STYLE_SETTING_KEY}:{scope}"
    )

    if target_db is not None and hasattr(target_db, "get_setting"):
        try:
            stored = await target_db.get_setting(setting_key, default=None)
            if isinstance(stored, Mapping):
                normalized = _normalize_style_config_dict(stored)
                _MEMORY_STYLE_CONFIG[setting_key] = deepcopy(normalized)
                return normalized
        except Exception:
            logger.debug("Falling back to in-memory smart style config", exc_info=True)

    if setting_key in _MEMORY_STYLE_CONFIG:
        return deepcopy(_MEMORY_STYLE_CONFIG[setting_key])

    return _normalize_style_config_dict({})


async def save_smart_style_config(
    config: Mapping[str, Any],
    db_instance: Any = None,
    scope: str = "global",
) -> Dict[str, Any]:
    """Persist the Smart Search style configuration."""
    normalized = _normalize_style_config_dict(config)
    setting_key = (
        SMART_STYLE_SETTING_KEY
        if scope == "global"
        else f"{SMART_STYLE_SETTING_KEY}:{scope}"
    )
    _MEMORY_STYLE_CONFIG[setting_key] = deepcopy(normalized)

    target_db = db_instance
    if target_db is None:
        try:
            from database.users_chats_db import db as default_db
            target_db = default_db
        except Exception:
            target_db = None

    if target_db is not None and hasattr(target_db, "set_setting"):
        try:
            await target_db.set_setting(setting_key, normalized)
        except Exception:
            logger.debug("Could not persist smart style config to DB; kept in memory", exc_info=True)

    return deepcopy(normalized)


async def select_smart_text_style(
    admin_id: int,
    category: str,
    style_value: Any,
    db_instance: Any = None,
    scope: str = "global",
) -> Dict[str, Any]:
    """Select a Movie or Series text style (1-10).
    - When `preview_enabled` is True (default), stores a pending preview without mutating
      the active setting and returns `status='preview_pending'` + rendered sample preview.
    - When `preview_enabled` is False, applies immediately and returns `status='applied'`.
    """
    cat = str(category or "").strip().lower()
    if cat not in ("movie", "series"):
        raise ValueError("Category must be 'movie' or 'series'")

    default_style = DEFAULT_MOVIE_STYLE if cat == "movie" else DEFAULT_SERIES_STYLE
    style_id = normalize_style_id(style_value, default=0)
    if style_id not in STYLE_NAMES:
        raise ValueError(f"Style must be between 1 and 10 (got {style_value!r})")

    current_config = await get_smart_style_config(db_instance=db_instance, scope=scope)
    preview_text = render_style_preview_sample(cat, style_id)

    if current_config["preview_enabled"]:
        _PENDING_STYLE_PREVIEWS[(int(admin_id), str(scope))] = {
            "category": cat,
            "style_id": style_id,
            "style_name": STYLE_NAMES[style_id],
        }
        return {
            "status": "preview_pending",
            "category": cat,
            "candidate_style_id": style_id,
            "candidate_style_name": STYLE_NAMES[style_id],
            "active_style_id": current_config[f"{cat}_style"],
            "active_style_name": STYLE_NAMES[current_config[f"{cat}_style"]],
            "preview_enabled": True,
            "preview_html": preview_text,
        }

    current_config[f"{cat}_style"] = style_id
    saved = await save_smart_style_config(current_config, db_instance=db_instance, scope=scope)
    _PENDING_STYLE_PREVIEWS.pop((int(admin_id), str(scope)), None)
    return {
        "status": "applied",
        "category": cat,
        "active_style_id": saved[f"{cat}_style"],
        "active_style_name": STYLE_NAMES[saved[f"{cat}_style"]],
        "preview_enabled": saved["preview_enabled"],
        "preview_html": preview_text,
    }


async def confirm_pending_style_preview(
    admin_id: int,
    db_instance: Any = None,
    scope: str = "global",
    category: Optional[str] = None,
    style_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Apply a previewed Movie or Series text style."""
    key = (int(admin_id), str(scope))
    pending = _PENDING_STYLE_PREVIEWS.pop(key, None)

    resolved_cat = (category or (pending["category"] if pending else "")).strip().lower()
    resolved_style = (
        normalize_style_id(style_id, default=0)
        if style_id is not None
        else (pending["style_id"] if pending else 0)
    )

    if resolved_cat not in ("movie", "series") or resolved_style not in STYLE_NAMES:
        current = await get_smart_style_config(db_instance=db_instance, scope=scope)
        return {
            "status": "no_pending_preview",
            "config": current,
        }

    current = await get_smart_style_config(db_instance=db_instance, scope=scope)
    current[f"{resolved_cat}_style"] = resolved_style
    saved = await save_smart_style_config(current, db_instance=db_instance, scope=scope)
    return {
        "status": "applied",
        "category": resolved_cat,
        "active_style_id": resolved_style,
        "active_style_name": STYLE_NAMES[resolved_style],
        "config": saved,
    }


async def cancel_pending_style_preview(
    admin_id: int,
    db_instance: Any = None,
    scope: str = "global",
) -> Dict[str, Any]:
    """Cancel a pending style preview and leave the previous setting completely unchanged."""
    key = (int(admin_id), str(scope))
    cancelled = _PENDING_STYLE_PREVIEWS.pop(key, None)
    current = await get_smart_style_config(db_instance=db_instance, scope=scope)
    return {
        "status": "cancelled",
        "cancelled_preview": cancelled,
        "config": current,
    }


async def set_style_preview_enabled(
    enabled: bool,
    db_instance: Any = None,
    scope: str = "global",
) -> Dict[str, Any]:
    """Toggle Preview Before Apply ON or OFF."""
    current = await get_smart_style_config(db_instance=db_instance, scope=scope)
    current["preview_enabled"] = bool(enabled)
    return await save_smart_style_config(current, db_instance=db_instance, scope=scope)


def render_style_preview_sample(category: str, style_id: int) -> str:
    """Render a realistic sample preview for a Movie or Series in the requested style (1-10)."""
    cat = str(category or "movie").strip().lower()
    if cat == "series":
        sample_item = SmartMediaMetadata(
            raw_file_name="Roadies.Rebirth.2026.S21E01.mkv",
            cleaned_file_name="Roadies Rebirth 2026 S21E01",
            category="series",
            title="Roadies Rebirth",
            year="2026",
            season=21,
            episode=1,
            episode_code="E01 S21",
            quality=None,
            language=None,
            size_bytes=int(round(0.62 * (1024 ** 3))),
            size_gb="0.62GB",
            file_id="sample_series_ep1",
        )
        return render_smart_result_entry(
            sample_item,
            file_url="https://telegram.me/RKMoviesBot?start=files_0_sample_series_ep1",
            style_id=style_id,
            index=1,
        )

    sample_item = SmartMediaMetadata(
        raw_file_name="Movie.Name.2025.1080p.WEB-DL.mkv",
        cleaned_file_name="Movie Name 2025 1080p",
        category="movie",
        title="Movie Name",
        year="2025",
        season=None,
        episode=None,
        episode_code=None,
        quality="1080p",
        language=None,
        size_bytes=int(round(1.45 * (1024 ** 3))),
        size_gb="1.45GB",
        file_id="sample_movie_1",
    )
    return render_smart_result_entry(
        sample_item,
        file_url="https://telegram.me/RKMoviesBot?start=files_0_sample_movie_1",
        style_id=style_id,
        index=1,
    )


async def format_smart_search_file_blocks(
    files: Sequence[Any],
    chat_id: Any,
    bot_username: Optional[str],
    settings: Optional[Mapping[str, Any]] = None,
    db_instance: Any = None,
) -> str:
    """Format a sequence of search result files into Link Style HTML blocks using the active
    Movie and Series text styles without mutating any file objects."""
    if not files:
        return ""

    config = await get_smart_style_config(db_instance=db_instance)
    movie_style = normalize_style_id(
        (settings or {}).get("smart_movie_style", config.get("movie_style")),
        DEFAULT_MOVIE_STYLE,
    )
    series_style = normalize_style_id(
        (settings or {}).get("smart_series_style", config.get("series_style")),
        DEFAULT_SERIES_STYLE,
    )

    uname = str(bot_username or "bot").lstrip("@")
    blocks: List[str] = []

    for idx, file_obj in enumerate(files, start=1):
        parsed = parse_smart_media_item(file_obj)
        file_id = parsed.file_id or getattr(file_obj, "file_id", "")
        file_url = f"https://telegram.me/{uname}?start=files_{chat_id}_{file_id}"
        chosen_style = series_style if parsed.category == "series" else movie_style
        blocks.append(
            render_smart_result_entry(
                parsed,
                file_url=file_url,
                style_id=chosen_style,
                index=idx,
            )
        )

    return "\n\n".join(blocks)
