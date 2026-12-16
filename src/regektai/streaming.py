"""Freshness-gated streaming rules (<24h Flash, 24-48h Priority, 48-72h Closing, >72h Normal) & ATS badges."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from regektai.config import StreamingConfig
from regektai.models import parse_utc_datetime

FreshnessTier = Literal["flash_24h", "priority_48h", "closing_72h", "normal"]

TIER_PRIORITY_RANK: dict[FreshnessTier, int] = {
    "flash_24h": 0,
    "priority_48h": 1,
    "closing_72h": 2,
    "normal": 3,
}

ATS_DISPLAY_LABELS: dict[str, str] = {
    "ashby": "Ashby",
    "greenhouse": "Greenhouse",
    "lever": "Lever",
    "workable": "Workable",
    "pinpoint": "Pinpoint",
    "smartrecruiters": "SmartRecruiters",
    "teamtailor": "Teamtailor",
    "recruitee": "Recruitee",
    "personio": "Personio",
    "rippling": "Rippling",
    "bamboohr": "BambooHR",
    "workday": "Workday",
    "breezy": "Breezy HR",
    "gem": "Gem",
    "polymer": "Polymer",
    "hn_hiring": "HN Hiring",
    "remotive": "Remotive",
    "google_careers": "Google Careers (Custom)",
    "amazon_jobs": "Amazon Jobs (Custom)",
    "apple_jobs": "Apple Jobs (Custom)",
    "netflix_jobs": "Netflix Jobs (Custom)",
    "sitemap_careers": "Custom / Proprietary",
    "web_search_direct": "Custom / Proprietary",
    "google_jobs": "Custom / Proprietary",
}


def format_ats_label(ats_source: str | None) -> str:
    """Return a clean human-readable ATS platform label (or 'Custom / Proprietary' when unknown)."""
    raw = (ats_source or "").strip().lower()
    if not raw:
        return "Custom / Proprietary"
    return ATS_DISPLAY_LABELS.get(raw, raw.replace("_", " ").title())


def classify_freshness_tier(
    posted_at: datetime | str | None,
    now_utc: datetime | None = None,
) -> FreshnessTier:
    """Classify a job posting into one of the 4 golden streaming tiers by age."""
    parsed = parse_utc_datetime(posted_at)
    if parsed is None:
        return "normal"
    ref = parse_utc_datetime(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    if ref is None:
        ref = datetime.now(timezone.utc)
    age_hours = max(0.0, (ref - parsed).total_seconds() / 3600.0)
    if age_hours < 24.0:
        return "flash_24h"
    if age_hours < 48.0:
        return "priority_48h"
    if age_hours < 72.0:
        return "closing_72h"
    return "normal"


def is_in_quiet_hours(now_local: datetime, start_hour: int, end_hour: int) -> bool:
    """Return True if now_local.hour falls inside [start_hour, end_hour) (handles wrap-around windows too)."""
    h = now_local.hour
    if start_hour == end_hour:
        return False
    if start_hour < end_hour:
        return start_hour <= h < end_hour
    # Wrap-around across midnight (e.g. 22 -> 7)
    return h >= start_hour or h < end_hour


def should_stream_now(
    tier: FreshnessTier,
    now_local: datetime,
    cfg: StreamingConfig,
    *,
    is_scheduled_morning: bool = False,
) -> bool:
    """Decide whether a listing in `tier` is eligible for immediate out-of-schedule dispatch right now."""
    if not cfg.enabled:
        return is_scheduled_morning

    if tier == "flash_24h":
        if not cfg.tier1_flash_enabled:
            return is_scheduled_morning
        # Around the clock EXCEPT quiet cutoff (default 02:00 - 04:00 UK)
        return not is_in_quiet_hours(now_local, cfg.tier1_quiet_start_hour, cfg.tier1_quiet_end_hour)

    if tier == "priority_48h":
        if not cfg.tier2_priority_enabled:
            return is_scheduled_morning
        # Fast-track intraday window: 08:00 - 20:00 UK
        return is_scheduled_morning or (8 <= now_local.hour < 20)

    if tier == "closing_72h":
        if not cfg.tier3_closing_enabled:
            return is_scheduled_morning
        # Twice-daily windows: morning (07:00-09:00) or afternoon (16:00-18:00) UK
        return is_scheduled_morning or (7 <= now_local.hour < 9) or (16 <= now_local.hour < 18)

    # tier == "normal" (>72h or undated)
    if not cfg.tier4_normal_enabled:
        return False
    return is_scheduled_morning
