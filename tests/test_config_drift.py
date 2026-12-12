"""Config, schedule, and deployment drift guardrails."""

from __future__ import annotations

import re
from pathlib import Path

from regektai.config import load_config
from regektai.crawler import load_board_registry
from regektai.profile import load_candidate_profile


def test_gcp_deploy_cron_matches_example_active_days() -> None:
    """Prevent Cloud Scheduler CRON and RegektConfig active_days from drifting apart."""
    cfg = load_config("config/regektai.example.yaml")
    deploy_sh = Path("deploy/gcp_deploy.sh").read_text(encoding="utf-8")
    m = re.search(r'^CRON="([^"]+)"', deploy_sh, flags=re.MULTILINE)
    assert m is not None, "CRON= not found in deploy/gcp_deploy.sh"
    cron_dow = m.group(1).split()[-1]

    days = set(cfg.schedule.active_days)
    if days == {"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"}:
        assert cron_dow == "*", f"All 7 active_days enabled, expected CRON dow='*', got {cron_dow!r}"
    elif days == {"Mon", "Tue", "Wed", "Thu", "Fri"}:
        assert cron_dow == "1-5", f"Weekday active_days enabled, expected CRON dow='1-5', got {cron_dow!r}"


def test_example_config_and_profile_allowed_locations_stay_aligned() -> None:
    """Ensure example config and example candidate profile agree on target locations."""
    cfg = load_config("config/regektai.example.yaml")
    profile = load_candidate_profile("config/candidate_profile.example.yaml")

    cfg_locs = {loc.strip().lower() for loc in cfg.filtering.allowed_locations}
    prof_locs = {loc.strip().lower() for loc in profile.allowed_locations}
    missing_in_profile = cfg_locs - prof_locs
    assert not missing_in_profile, f"Locations in regektai.example.yaml missing from candidate_profile.example.yaml: {missing_in_profile}"


def test_boards_registry_has_no_duplicate_sources() -> None:
    """Guard against accidental duplicate (ats, slug) entries in config/boards.yaml."""
    boards = load_board_registry("config/boards.yaml")
    seen: set[tuple[str, str]] = set()
    dupes: list[tuple[str, str]] = []
    for b in boards:
        key = (b.ats.lower(), b.slug.strip().lower())
        if key in seen:
            dupes.append(key)
        seen.add(key)
    assert not dupes, f"Duplicate sources in config/boards.yaml: {dupes}"


def test_gcp_deploy_drain_cron_matches_min_email_spacing() -> None:
    """Prevent Cloud Scheduler overflow drain cadence from drifting from min_email_spacing_hours."""
    cfg = load_config("config/regektai.example.yaml")
    deploy_sh = Path("deploy/gcp_deploy.sh").read_text(encoding="utf-8")
    m = re.search(r'^DRAIN_CRON="([^"]+)"', deploy_sh, flags=re.MULTILINE)
    assert m is not None, "DRAIN_CRON= not found in deploy/gcp_deploy.sh"
    step_match = re.search(r"\*/(\d+)", m.group(1))
    assert step_match is not None, f"Expected hourly step cron in DRAIN_CRON, got {m.group(1)!r}"
    assert float(step_match.group(1)) == cfg.filtering.min_email_spacing_hours


def test_state_store_implementations_share_exact_signatures() -> None:
    """Ensure SQLiteStateStore and FirestoreStateStore implement identical StateStore method signatures."""
    import inspect
    from regektai.firestore_store import FirestoreStateStore
    from regektai.store import SQLiteStateStore, StateStore

    methods = (
        "is_company_applied",
        "mark_company_applied",
        "is_job_seen",
        "record_seen_job",
        "count_sent_on_day",
        "enqueue_overflow_job",
        "list_pending_overflow",
        "mark_overflow_sent",
        "get_last_digest_sent_at",
        "record_digest_sent_at",
    )
    for name in methods:
        s_base = str(inspect.signature(getattr(StateStore, name)))
        s_sql = str(inspect.signature(getattr(SQLiteStateStore, name)))
        s_fs = str(inspect.signature(getattr(FirestoreStateStore, name)))
        assert s_base == s_sql == s_fs, f"Signature mismatch on {name}: base={s_base} sql={s_sql} fs={s_fs}"
