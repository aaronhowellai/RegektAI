"""Leaf Pydantic domain models shared across crawl, scoring, verification, and overflow delivery.

This module intentionally has zero internal `regektai.*` imports so downstream stages
depend inward on pure data contracts without circular or inverted import chains.
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator, model_validator

FRESHNESS_MAX_BONUS: float = 6.0
FRESHNESS_HALF_LIFE_DAYS: float = 3.0

_EPOCH_STR_RE = re.compile(r"\d{9,13}(?:\.\d+)?")
_ISO_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_XML_DATE_TZ_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})([Zz]|[+-]\d{2}:?\d{2})$")
_TZ_SUFFIX_WORD_RE = re.compile(r"\s+(?:UTC|GMT)$", re.IGNORECASE)
_COMPACT_TZ_RE = re.compile(r"([+-]\d{2})(\d{2})$")
_LONG_FRAC_RE = re.compile(r"(\.\d{6})\d+")
_RELATIVE_TIME_RE = re.compile(
    r"^(?:about\s+|over\s+|more\s+than\s+)?"
    r"(an?|(\d+)\+?)\s+"
    r"(second|minute|min|hour|hr|day|week|month|year)s?"
    r"\s+ago$",
    re.IGNORECASE,
)
_MONTH_DATE_FORMATS: tuple[str, ...] = (
    "%B %d, %Y",
    "%b %d, %Y",
    "%d %B %Y",
    "%d %b %Y",
)
_UNTRUSTED_CONTROL_AND_ZW_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f"
    r"\u00ad\u034f\u061c\u180e"
    r"\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff"
    r"\U000e0000-\U000e007f]"
)
_UNTRUSTED_JD_TAG_RE = re.compile(r"<\s*/?\s*untrusted_jd\b[^>]*>", re.IGNORECASE)


def sanitize_untrusted_text(value: str) -> str:
    """Strip zero-width, bidi-override, and non-whitespace control chars from untrusted external text."""
    if not value:
        return ""
    return _UNTRUSTED_CONTROL_AND_ZW_RE.sub("", value)


def wrap_untrusted_jd(value: str) -> str:
    """Sanitize untrusted crawled text and wrap it inside <untrusted_jd>...</untrusted_jd> delimiters."""
    cleaned = sanitize_untrusted_text(value)
    # Neutralize embedded delimiter tags so untrusted text cannot break out of the block
    cleaned = _UNTRUSTED_JD_TAG_RE.sub("[untrusted_jd_tag_stripped]", cleaned)
    return f"<untrusted_jd>\n{cleaned}\n</untrusted_jd>"


def validate_https_url(value: str) -> str:
    """Validate that a job or target URL uses https:// with a valid host and no whitespace/control chars."""
    if not isinstance(value, str):
        raise ValueError("URL must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("URL must not be empty")
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError("URL must not contain whitespace or control characters")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError(f"URL must use https:// scheme, got {parsed.scheme!r}")
    if not parsed.netloc or not parsed.hostname:
        raise ValueError("URL must include a valid host")
    port = parsed.port
    if port is not None and not (1 <= port <= 65535):
        raise ValueError(f"URL port out of range: {port}")
    return cleaned


def is_valid_https_url(value: str) -> bool:
    """Return True if value is a valid https:// URL with a host and no whitespace/control chars."""
    try:
        validate_https_url(value)
    except ValueError:
        return False
    return True


def _ensure_utc(dt: datetime) -> datetime | None:
    try:
        resolved = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None
    if not (1970 <= resolved.year <= 2100):
        return None
    return resolved


def _epoch_to_utc(value: float) -> datetime | None:
    if not math.isfinite(value) or value <= 0.0:
        return None
    seconds = value / 1000.0 if value >= 1e11 else value
    try:
        dt = datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    if not (1970 <= dt.year <= 2100):
        return None
    return dt


def _parse_relative_utc_datetime(text: str, *, now_utc: datetime | None = None) -> datetime | None:
    low = re.sub(r"\s+", " ", text.strip().lower()).removeprefix("posted ").strip()
    if not low:
        return None
    ref = _ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    if ref is None:
        return None
    if low in {"just now", "today"}:
        return ref
    if low == "yesterday":
        try:
            return _ensure_utc(ref - timedelta(days=1))
        except OverflowError:
            return None

    match = _RELATIVE_TIME_RE.fullmatch(low)
    if not match:
        return None
    digits = match.group(2)
    count = int(digits) if digits is not None else 1
    if count <= 0 or count > 10_000:
        return None
    unit = match.group(3).lower()
    if unit == "year" and count > 100:
        return None
    try:
        if unit == "second":
            result = ref - timedelta(seconds=count)
        elif unit in {"minute", "min"}:
            result = ref - timedelta(minutes=count)
        elif unit in {"hour", "hr"}:
            result = ref - timedelta(hours=count)
        elif unit == "day":
            result = ref - timedelta(days=count)
        elif unit == "week":
            result = ref - timedelta(weeks=count)
        elif unit == "month":
            result = ref - timedelta(days=count * 30)
        elif unit == "year":
            result = ref - timedelta(days=count * 365)
        else:
            return None
    except OverflowError:
        return None
    return _ensure_utc(result)


def parse_utc_datetime(raw: Any, *, now_utc: datetime | None = None) -> datetime | None:
    """Parse timestamps from ATS JSON, XML, RSS, epoch s/ms, or relative strings into tz-aware UTC.

    Returns None cleanly for null, empty, out-of-range, or malformed values.
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, datetime):
        return _ensure_utc(raw)
    if isinstance(raw, date):
        if not (1970 <= raw.year <= 2100):
            return None
        return datetime(raw.year, raw.month, raw.day, tzinfo=timezone.utc)
    if isinstance(raw, (int, float)):
        return _epoch_to_utc(float(raw))
    if not isinstance(raw, str):
        return None

    text = raw.strip()
    if not text:
        return None

    if _EPOCH_STR_RE.fullmatch(text):
        return _epoch_to_utc(float(text))

    if _ISO_PREFIX_RE.match(text):
        iso = _TZ_SUFFIX_WORD_RE.sub("+00:00", text)
        date_tz = _XML_DATE_TZ_RE.fullmatch(iso)
        if date_tz:
            iso = f"{date_tz.group(1)}T00:00:00{date_tz.group(2)}"
        if iso.endswith(("Z", "z")):
            iso = iso[:-1] + "+00:00"
        iso = _COMPACT_TZ_RE.sub(r"\1:\2", iso)
        iso = _LONG_FRAC_RE.sub(r"\1", iso)
        try:
            return _ensure_utc(datetime.fromisoformat(iso))
        except (ValueError, OverflowError):
            pass

    try:
        parsed_rfc = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        parsed_rfc = None
    if isinstance(parsed_rfc, datetime):
        return _ensure_utc(parsed_rfc)

    for fmt in _MONTH_DATE_FORMATS:
        try:
            return _ensure_utc(datetime.strptime(text, fmt).replace(tzinfo=timezone.utc))
        except (ValueError, OverflowError):
            continue

    return _parse_relative_utc_datetime(text, now_utc=now_utc)


GATEWAY_SURFACE_BONUS: float = 4.0


def compute_surface_score(
    adjusted_score: float,
    posted_at: datetime | None,
    now_utc: datetime,
    *,
    gateway: bool = False,
) -> float:
    """Rank eligible matches using adjusted_score plus freshness (+0..+6, 3d half-life) and optional gateway boost (+4.0).

    Missing timestamps receive +0.0 and future clock skew is clamped to age_days=0.0.
    """
    base = float(adjusted_score) + (GATEWAY_SURFACE_BONUS if gateway else 0.0)
    if posted_at is None:
        return base
    posted_utc = parse_utc_datetime(posted_at)
    now_resolved = parse_utc_datetime(now_utc)
    if posted_utc is None or now_resolved is None:
        return base
    age_days = max(0.0, (now_resolved - posted_utc).total_seconds() / 86400.0)
    bonus = FRESHNESS_MAX_BONUS * math.exp(-math.log(2.0) * age_days / FRESHNESS_HALF_LIFE_DAYS)
    return base + bonus


def format_posted_age(posted_at: datetime | None, now_utc: datetime | None = None) -> str:
    """Format an optional UTC posting timestamp into a compact age badge (e.g. '3h ago', '1d ago', '4d ago')."""
    if posted_at is None:
        return ""
    posted_utc = parse_utc_datetime(posted_at)
    if posted_utc is None:
        return ""
    ref = _ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    if ref is None:
        return ""
    delta_seconds = max(0.0, (ref - posted_utc).total_seconds())
    if delta_seconds < 60.0:
        return "just now"
    if delta_seconds < 3600.0:
        return f"{int(delta_seconds // 60)}m ago"
    if delta_seconds < 86400.0:
        return f"{int(delta_seconds // 3600)}h ago"
    return f"{int(delta_seconds // 86400)}d ago"


class RawATSJob(BaseModel):
    """Normalised job posting returned by any ATS board connector."""

    company: str
    title: str
    location: str
    url: str
    vertical: str
    ats_source: str
    jd_text: str
    posted_at: datetime | None = None
    gateway: bool = False

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        return validate_https_url(value)

    @field_validator("posted_at", mode="before")
    @classmethod
    def _check_posted_at(cls, value: Any) -> datetime | None:
        return parse_utc_datetime(value)


class JobCandidate(BaseModel):
    """Scored job candidate passed from Stage 1b deterministic rubric into Stage 2 verification."""

    company: str
    title: str
    location: str
    url: str
    vertical: str
    jd_text: str
    raw_score: float
    effective_score: float
    regex_ko_flags: str = "None"
    regex_ko_evidence: str = ""
    matched_skills: str = ""
    ats_source: str = ""
    posted_at: datetime | None = None
    gateway: bool = False

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        return validate_https_url(value)

    @field_validator("posted_at", mode="before")
    @classmethod
    def _check_posted_at(cls, value: Any) -> datetime | None:
        return parse_utc_datetime(value)


class OverflowJobPayload(BaseModel):
    """Typed serialization contract for overflow queue rows (SQLite and Firestore parity)."""

    fingerprint: str = ""
    company: str
    title: str
    location: str = "United Kingdom"
    vertical: str = "ai_startup"
    url: str
    adjusted_score: float = Field(ge=0.0, le=100.0)
    yoe_requirement_read: str = ""
    one_line_fit_reason: str = ""
    tech_stack: str = ""
    false_positive_kos: list[str] = Field(default_factory=list)
    verdict: str = "APPLY_PRIORITY"
    posted_at: datetime | None = None
    gateway: bool = False
    ats_source: str = ""

    @model_validator(mode="before")
    @classmethod
    def _upgrade_legacy_fields(cls, data: Any) -> Any:
        """Accept legacy overflow rows that stored why_match or matched_skills."""
        if not isinstance(data, dict):
            return data
        upgraded = dict(data)
        if not upgraded.get("one_line_fit_reason") and upgraded.get("why_match"):
            upgraded["one_line_fit_reason"] = str(upgraded["why_match"])
        if not upgraded.get("tech_stack") and upgraded.get("matched_skills"):
            upgraded["tech_stack"] = str(upgraded["matched_skills"])
        for optional_field in ("fingerprint", "yoe_requirement_read", "one_line_fit_reason", "tech_stack"):
            if upgraded.get(optional_field) is None:
                upgraded[optional_field] = ""
        if upgraded.get("location") in (None, ""):
            upgraded["location"] = "United Kingdom"
        if upgraded.get("vertical") in (None, ""):
            upgraded["vertical"] = "ai_startup"
        if upgraded.get("verdict") in (None, ""):
            upgraded["verdict"] = "APPLY_PRIORITY"
        if upgraded.get("false_positive_kos") is None:
            upgraded["false_positive_kos"] = []
        return upgraded

    @field_validator("company", "title")
    @classmethod
    def _check_non_empty_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be empty")
        return cleaned

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        return validate_https_url(value)

    @field_validator("posted_at", mode="before")
    @classmethod
    def _check_posted_at(cls, value: Any) -> datetime | None:
        return parse_utc_datetime(value)

    def to_storage_dict(self) -> dict[str, Any]:
        """Serialize to JSON/Firestore-safe dict with ISO-8601 timestamps."""
        return self.model_dump(mode="json")
