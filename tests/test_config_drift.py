"""Config, schedule, and deployment drift guardrails."""

from __future__ import annotations

import inspect
import json
import re
from pathlib import Path
from typing import get_args

import yaml

from regektai.config import load_config
from regektai.crawler import CONNECTORS, BoardTarget, load_board_registry
from regektai.firestore_store import FirestoreStateStore
from regektai.profile import load_candidate_profile
from regektai.store import SQLiteStateStore, StateStore


def test_gcp_deploy_cron_matches_example_active_days() -> None:
    """Prevent Cloud Scheduler CRON, SCHED_NAME, and RegektConfig active_days from drifting apart."""
    cfg = load_config("config/regektai.example.yaml")
    deploy_sh = Path("deploy/gcp_deploy.sh").read_text(encoding="utf-8")
    m = re.search(r'^CRON="([^"]+)"', deploy_sh, flags=re.MULTILINE)
    assert m is not None, "CRON= not found in deploy/gcp_deploy.sh"
    cron_dow = m.group(1).split()[-1]

    sched_match = re.search(r'^SCHED_NAME="([^"]+)"', deploy_sh, flags=re.MULTILINE)
    assert sched_match is not None, "SCHED_NAME= not found in deploy/gcp_deploy.sh"

    days = set(cfg.schedule.active_days)
    if days == {"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"}:
        assert cron_dow == "*", f"All 7 active_days enabled, expected CRON dow='*', got {cron_dow!r}"
        assert sched_match.group(1) == "regektai-daily-uk"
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


def test_board_target_ats_matches_boards_yaml() -> None:
    """Ensure BoardTarget.ats, CONNECTORS registry keys, and config/boards.yaml stay in 1:1 parity."""
    boards = load_board_registry("config/boards.yaml")
    yaml_ats = {b.ats for b in boards}
    model_ats = set(get_args(BoardTarget.model_fields["ats"].annotation))
    connector_ats = set(CONNECTORS.keys())
    assert model_ats == connector_ats == yaml_ats, (
        f"ATS parity mismatch: model={model_ats}, connectors={connector_ats}, yaml={yaml_ats}"
    )


def test_gcp_deploy_drain_cron_matches_min_email_spacing() -> None:
    """Verify DRAIN_CRON runs hourly at :45 with clean 00:00-08:59 morning blackout."""
    cfg = load_config("config/regektai.example.yaml")
    deploy_sh = Path("deploy/gcp_deploy.sh").read_text(encoding="utf-8")
    m = re.search(r'^DRAIN_CRON="([^"]+)"', deploy_sh, flags=re.MULTILINE)
    assert m is not None, "DRAIN_CRON= not found in deploy/gcp_deploy.sh"
    fields = m.group(1).split()
    assert len(fields) == 5, f"Expected 5-field cron in DRAIN_CRON, got {m.group(1)!r}"
    minute_str, hour_str, dom, month, dow = fields
    assert minute_str == "45", f"Expected minute=45 in DRAIN_CRON, got {minute_str!r}"
    range_match = re.fullmatch(r"(\d+)-(\d+)", hour_str)
    assert range_match is not None, f"Expected hour range in DRAIN_CRON, got {hour_str!r}"
    start_hr, end_hr = int(range_match.group(1)), int(range_match.group(2))
    # Must maintain clean blackout over 00:00-08:59 (avoiding 07:30 main run) and wait >= min_email_spacing_hours
    assert start_hr >= 9 and end_hr <= 23
    first_drain_hours_after_main = (start_hr + int(minute_str) / 60.0) - 7.5
    assert first_drain_hours_after_main >= cfg.filtering.min_email_spacing_hours
    assert (dom, month, dow) == ("*", "*", "*")


def test_gcp_deploy_max_retries_zero_and_secret_hygiene() -> None:
    """Ensure both Cloud Run Jobs enforce --max-retries=0, immutable GIT_SHA tags, and scoped DRAIN_SECRETS."""
    deploy_sh = Path("deploy/gcp_deploy.sh").read_text(encoding="utf-8")
    assert "--max-retries=1" not in deploy_sh
    assert deploy_sh.count("--max-retries=0") == 2
    assert "--memory=2Gi" in deploy_sh
    assert "--cpu=2" in deploy_sh
    assert "--task-timeout=20m" in deploy_sh
    assert '--image="${IMAGE_SHA}"' in deploy_sh
    assert "REGEKTAI_GIT_SHA=${GIT_SHA}" in deploy_sh
    assert 'DRAIN_SECRETS="GMAIL_TOKEN_JSON=regektai-gmail-token:latest"' in deploy_sh
    assert '--set-secrets="${DRAIN_SECRETS}"' in deploy_sh

    # Verify Artifact Registry cleanup policy JSON includes olderThan on Delete rule and keepCount=5 on Keep rule
    policy_match = re.search(
        r'cat > "\$\{CLEANUP_POLICY_FILE\}" <<\'EOF\'\n(.*?)\nEOF',
        deploy_sh,
        flags=re.DOTALL,
    )
    assert policy_match is not None, "Artifact Registry cleanup policy JSON not found in deploy/gcp_deploy.sh"
    policies = json.loads(policy_match.group(1))
    delete_rules = [p for p in policies if p.get("action", {}).get("type") == "Delete"]
    keep_rules = [p for p in policies if p.get("action", {}).get("type") == "Keep"]
    assert len(delete_rules) == 1
    assert delete_rules[0]["condition"]["tagState"] == "ANY"
    assert delete_rules[0]["condition"].get("olderThan") == "86400s"
    assert len(keep_rules) == 1
    assert keep_rules[0]["mostRecentVersions"]["keepCount"] == 5


def test_state_store_implementations_share_exact_signatures() -> None:
    """Ensure SQLiteStateStore and FirestoreStateStore implement identical StateStore method signatures."""
    public_methods = sorted(
        name
        for name, member in inspect.getmembers(StateStore, predicate=inspect.isfunction)
        if not name.startswith("_")
    )
    required = {
        "get_applied_companies",
        "is_company_applied",
        "mark_company_applied",
        "is_job_seen",
        "get_seen_fingerprints",
        "record_seen_job",
        "record_seen_jobs_batch",
        "count_sent_on_day",
        "enqueue_overflow_job",
        "enqueue_overflow_jobs_batch",
        "list_pending_overflow",
        "mark_overflow_sent",
        "mark_overflow_status",
        "delete_seen_jobs",
        "delete_overflow_jobs",
        "get_last_digest_sent_at",
        "record_digest_sent_at",
        "restore_digest_sent_at",
        "get_last_crawl_run_at",
        "record_crawl_run_at",
    }
    assert required.issubset(set(public_methods))
    for name in public_methods:
        s_base = str(inspect.signature(getattr(StateStore, name)))
        s_sql = str(inspect.signature(getattr(SQLiteStateStore, name)))
        s_fs = str(inspect.signature(getattr(FirestoreStateStore, name)))
        assert s_base == s_sql == s_fs, f"Signature mismatch on {name}: base={s_base} sql={s_sql} fs={s_fs}"


def test_ci_workflow_security_and_pinning_guardrails() -> None:
    """Verify CI workflow has least-privilege permissions, concurrency, timeouts, pip cache, and SHA-pinned actions."""
    ci_path = Path(".github/workflows/ci.yml")
    data = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    assert data["permissions"] == {"contents": "read"}
    assert data["concurrency"]["cancel-in-progress"] is True

    sha_pin_re = re.compile(r"^[^@]+@[0-9a-f]{40}$")
    saw_pip_cache = False
    for job_name, job in data["jobs"].items():
        assert job.get("timeout-minutes") == 10, f"Job {job_name} must set timeout-minutes: 10"
        for step in job.get("steps", []):
            uses = step.get("uses")
            if uses:
                assert sha_pin_re.match(uses), f"Action not pinned to 40-char SHA in {job_name}: {uses!r}"
                if uses.startswith("actions/setup-python@"):
                    assert step.get("with", {}).get("cache") == "pip"
                    saw_pip_cache = True
    assert saw_pip_cache, "Expected actions/setup-python with cache: pip"


def test_dockerfile_keeps_app_root_owned_readonly() -> None:
    """Verify production container runs as non-root appuser without chowning /app writable."""
    dockerfile = Path("Dockerfile").read_text(encoding="utf-8")
    assert "USER appuser" in dockerfile
    assert "chown -R appuser:appuser /app" not in dockerfile


def test_gcp_deploy_log_based_error_alert_policy_structure() -> None:
    """Verify deploy/gcp_deploy.sh wires one free-tier Cloud Logging severity>=ERROR alert policy."""
    deploy_sh = Path("deploy/gcp_deploy.sh").read_text(encoding="utf-8")
    assert "\u2014" not in deploy_sh
    assert "monitoring.googleapis.com" in deploy_sh
    assert "ALERT_NOTIFICATION_CHANNEL" in deploy_sh
    assert "gcloud beta monitoring channels list" in deploy_sh
    assert "gcloud beta monitoring channels create" in deploy_sh
    assert "gcloud monitoring policies list" in deploy_sh
    assert "gcloud monitoring policies update" in deploy_sh
    assert "gcloud monitoring policies create" in deploy_sh

    policy_match = re.search(
        r'cat > "\$\{ALERT_POLICY_FILE\}" <<EOF\n(.*?)\nEOF',
        deploy_sh,
        flags=re.DOTALL,
    )
    assert policy_match is not None, "Cloud Logging alert policy JSON not found in deploy/gcp_deploy.sh"
    policy = json.loads(policy_match.group(1))
    assert policy["combiner"] == "OR"
    assert policy["enabled"] is True
    assert policy["notificationChannels"] == ["${ALERT_CHANNEL}"]

    conditions = policy.get("conditions")
    assert isinstance(conditions, list) and len(conditions) == 1
    matched_log = conditions[0].get("conditionMatchedLog")
    assert isinstance(matched_log, dict)
    assert matched_log.get("filter") == (
        'resource.type="cloud_run_job" '
        'AND (resource.labels.job_name="${JOB_NAME}" OR resource.labels.job_name="${DRAIN_JOB_NAME}") '
        "AND severity>=ERROR"
    )

    strategy = policy.get("alertStrategy")
    assert isinstance(strategy, dict)
    rate_limit = strategy.get("notificationRateLimit")
    assert isinstance(rate_limit, dict) and str(rate_limit.get("period", "")).endswith("s")
    assert str(strategy.get("autoClose", "")).endswith("s")


def test_dashboard_connector_labels_cover_all_crawler_connectors() -> None:
    """Prevent dashboard/src/App.tsx CONNECTOR_LABELS from drifting behind crawler.CONNECTORS."""
    app_tsx = Path("dashboard/src/App.tsx").read_text(encoding="utf-8")
    match = re.search(
        r"CONNECTOR_LABELS\s*:\s*Record<string,\s*string>\s*=\s*\{(.*?)\};",
        app_tsx,
        flags=re.DOTALL,
    )
    assert match is not None, "CONNECTOR_LABELS object not found in dashboard/src/App.tsx"
    mapped_keys = set(re.findall(r"^\s*([a-z0-9_]+)\s*:", match.group(1), flags=re.MULTILINE))
    expected_keys = set(CONNECTORS.keys())
    missing = expected_keys - mapped_keys
    assert not missing, f"Connectors missing from dashboard CONNECTOR_LABELS: {sorted(missing)}"
    assert "replaceAll" in app_tsx


def test_gcp_deploy_prep_normalization_delimiter_logging_trap_and_ci_container_smoke() -> None:
    """Verify gcp_deploy.sh hardening (prep normalization, custom delimiter, logging API, EXIT trap) and CI container smoke."""
    deploy_sh = Path("deploy/gcp_deploy.sh").read_text(encoding="utf-8")
    assert "logging.googleapis.com" in deploy_sh
    assert "trap 'rm -f" in deploy_sh
    assert "1|true|yes)" in deploy_sh
    assert 'ENV_VARS="^|^' in deploy_sh

    ci_yml = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "docker run --rm regektai:ci-check run --dry-run --offline" in ci_yml
