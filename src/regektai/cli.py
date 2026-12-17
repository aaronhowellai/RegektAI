"""Command-line interface for RegektAI (local testing, config controls, and scheduled runs)."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as wait_futures
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from regektai.agent_verifier import audit_job_with_agent
from regektai.config import RegektConfig, load_config, save_config
from regektai.crawler import crawl_boards, load_board_registry
from regektai.doc_writer import create_consolidated_google_doc, write_prep_preview
from regektai.evaluator import run_golden_eval
from regektai.form_extractor import extract_application_form
from regektai.gmail_client import GmailClient, GmailClientError
from regektai.http_transport import HttpTransport, redact_url_secrets
from regektai.mailer import DigestMatchItem, DigestSkipItem, render_apple_digest, write_preview_html
from regektai.models import JobCandidate, OverflowJobPayload, compute_surface_score
from regektai.prep_generator import PREP_PROMPT_TEMPLATE, JobPrepResult, generate_job_prep, load_prep_context
from regektai.profile import CandidateProfile, load_candidate_profile
from regektai.runlog import RunLogEntry, RunLogger
from regektai.scorer import score_raw_job
from regektai.store import SQLiteStateStore, StateStore, is_company_in_applied_set, make_job_fingerprint
from regektai.telemetry import LLMUsageTracker, StageTimer, get_peak_rss_mb, log_event
from regektai.streaming import (
    TIER_PRIORITY_RANK,
    classify_freshness_tier,
    is_in_quiet_hours,
    should_stream_now,
)
from regektai.triage import EmailCategory, decide_triage_action, heuristic_classify_email
from regektai.whatsapp import format_whatsapp_flash_alert, send_whatsapp_flash_alert
from regektai.verifier import (
    VERIFIER_PROMPT_TEMPLATE,
    FallbackCircuitBreaker,
    enforce_verification_invariants,
    reset_llm_clients,
    resolve_verifier_mode,
    verify_job_with_fallback,
)

OVERFLOW_SPACING_GRACE_MINUTES = 5
CRAWL_STALENESS_HOURS = 26
OVERFLOW_RANK_POOL_LIMIT = 200
SIGTERM_WORKER_GRACE_SECONDS = 2.0
AGGREGATOR_ATS_SOURCES: frozenset[str] = frozenset({"web_search_direct", "google_jobs"})


def _utc_now() -> datetime:
    """Return current UTC datetime (centralized for deterministic testing)."""
    return datetime.now(timezone.utc)


def _is_cloud_run() -> bool:
    """Return True when running inside a GCP Cloud Run Job container."""
    return bool(os.getenv("CLOUD_RUN_JOB"))


def _is_path_writable(path: Path) -> bool:
    """Return True when the nearest existing ancestor directory of path is writable."""
    resolved = path.resolve()
    parent = resolved if resolved.is_dir() else resolved.parent
    while not parent.exists():
        next_parent = parent.parent
        if next_parent == parent:
            return False
        parent = next_parent
    return os.access(parent, os.W_OK)


def _resolve_writable_output_path(path_str: str) -> Path:
    """Redirect relative, /app, or unwritable paths to /tmp/regektai."""
    path = Path(path_str)
    resolved = path.resolve()
    if _is_cloud_run() and (
        not path.is_absolute() or str(resolved) == "/app" or str(resolved).startswith("/app/")
    ):
        return Path("/tmp/regektai") / path.name
    if not _is_path_writable(resolved):
        return Path("/tmp/regektai") / path.name
    return path


def _install_sigterm_handler(
    shutdown_event: threading.Event,
    sigterm_state: dict[str, int | bool] | None = None,
) -> Callable[[], None]:
    """Install an async-signal-safe SIGTERM handler setting shutdown_event within Cloud Run's 10s grace window."""
    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    previous = signal.getsignal(signal.SIGTERM)

    def _on_sigterm(signum: int, _frame: Any) -> None:
        if sigterm_state is not None:
            sigterm_state["signum"] = signum
        shutdown_event.set()

    signal.signal(signal.SIGTERM, _on_sigterm)
    return lambda: signal.signal(signal.SIGTERM, previous)


def _wait_for_detached_workers(grace_seconds: float) -> list[threading.Thread]:
    """Wait briefly (<= grace_seconds) for non-daemon worker threads to exit, returning any still alive."""
    deadline = time.monotonic() + max(0.0, grace_seconds)
    while True:
        alive = [
            t
            for t in threading.enumerate()
            if t is not threading.main_thread() and t.is_alive() and not t.daemon
        ]
        if not alive:
            return []
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return alive
        alive[0].join(timeout=min(0.1, remaining))


def _exit_if_detached_workers_on_sigterm(rc: int) -> None:
    """Bypass CPython's concurrent.futures atexit thread join when SIGTERM leaves detached non-daemon workers."""
    if rc != 143 or "PYTEST_CURRENT_TEST" in os.environ:
        return
    alive_workers = [
        t
        for t in threading.enumerate()
        if t is not threading.main_thread() and t.is_alive() and not t.daemon
    ]
    if alive_workers:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(143)


def _seen_items_from_log_entries(log_entries: list[RunLogEntry], *, day_uk: str, force_unsent: bool = False) -> list[dict[str, Any]]:
    return [
        {
            "fingerprint": entry.fingerprint,
            "url": entry.url,
            "company": entry.company,
            "title": entry.title,
            "adjusted_score": entry.adjusted_score,
            "verdict": entry.verdict,
            "sent_in_email": False if force_unsent else entry.included_in_digest,
            "sent_day_uk": day_uk,
        }
        for entry in log_entries
    ]

SAMPLE_CANDIDATES = [
    JobCandidate(
        company="Example AI Startup",
        title="AI & Automation Engineer",
        location="London / UK Remote",
        url="https://jobs.ashbyhq.com/example/ai-automation-engineer",
        vertical="previous_job_parity",
        jd_text="Build n8n workflows, Python REST APIs, RAG with pgvector, and LLM agents. No minimum years required.",
        raw_score=78.5,
        effective_score=78.5,
        matched_skills="Python, REST APIs, n8n, GenAI/LLMs, PostgreSQL",
    ),
    JobCandidate(
        company="Example Lab",
        title="Product Engineer (AI-Native)",
        location="London",
        url="https://jobs.ashbyhq.com/example-lab/product-engineer",
        vertical="ai_startup",
        jd_text="Computer science fundamentals helpful; React, TypeScript, Python. Nice to have: Go or Rust.",
        raw_score=74.0,
        effective_score=44.0,
        regex_ko_flags="CS/STEM Degree; Mandatory Stack Missing",
        regex_ko_evidence="CS/STEM degree | Mandatory stack missing: Go, Rust",
        matched_skills="Python, React, GenAI/LLMs",
    ),
    JobCandidate(
        company="Example Trading Agency",
        title="Forward Deployed Engineer",
        location="London",
        url="https://example.com/oxbridge-fde",
        vertical="junior_ai",
        jd_text="Must hold a 2.1 in STEM from Oxbridge or Russell Group university. £150k.",
        raw_score=70.7,
        effective_score=70.7,
        matched_skills="Python, React, AWS",
    ),
]


def _resolve_config(config_path: str | None) -> tuple[RegektConfig, Path]:
    if config_path:
        p = Path(config_path)
        return load_config(p), p
    local = Path("config/local.yaml")
    if local.exists():
        return load_config(local), local
    example = Path("config/regektai.example.yaml")
    if example.exists():
        return load_config(example), example
    return RegektConfig(), local


def _open_state_store(cfg: RegektConfig) -> StateStore:
    if cfg.storage.backend == "firestore":
        from regektai.firestore_store import FirestoreStateStore

        project = cfg.llm_verifier.gcp_project or os.getenv("GOOGLE_CLOUD_PROJECT")
        return FirestoreStateStore(
            project=project,
            collection_prefix=cfg.storage.firestore_collection_prefix,
        )
    requested_path = Path(cfg.storage.sqlite_path)
    resolved_path = _resolve_writable_output_path(cfg.storage.sqlite_path)
    if resolved_path != requested_path:
        log_event(
            "sqlite_ephemeral_redirect",
            f"SQLite target path is not writable; redirecting to ephemeral {resolved_path}",
            severity="WARNING",
            requested_path=str(requested_path),
            resolved_path=str(resolved_path),
        )
    return SQLiteStateStore(resolved_path)


@dataclass
class CrawlFilterResult:
    """Output of Stage 1a crawl and Stage 1b deterministic rubric pre-filtering."""

    candidates: list[JobCandidate] = field(default_factory=list)
    crawl_errors: list[str] = field(default_factory=list)
    skipped_applied_count: int = 0
    raw_jobs_count: int = 0
    boards_count: int = 0
    posted_at_present_count: int = 0
    posted_at_total_count: int = 0
    board_outcomes: dict[str, str] = field(default_factory=dict)
    crawl_ms: int = 0
    score_ms: int = 0


@dataclass
class DigestPartitionResult:
    """Output of Stage 2 surface-score ranking and Email #1 vs overflow partitioning."""

    matches: list[DigestMatchItem] = field(default_factory=list)
    overflow_payloads: list[OverflowJobPayload] = field(default_factory=list)
    skips: list[DigestSkipItem] = field(default_factory=list)
    log_entries: list[RunLogEntry] = field(default_factory=list)
    email_cap: int = 10


def _ats_source_priority(ats_source: str) -> int:
    """Prefer direct employer/ATS sources over web_search_direct and google_jobs aggregators."""
    src = (ats_source or "").strip().lower()
    if not src:
        return 1
    if src in AGGREGATOR_ATS_SOURCES:
        return 0
    return 2


def _candidate_winner_sort_key(candidate: JobCandidate) -> tuple[int, int, int, str, str]:
    """Deterministic total-order winner key for cross-source near-duplicate collapse."""
    return (
        -_ats_source_priority(candidate.ats_source),
        0 if candidate.posted_at is not None else 1,
        -len(candidate.jd_text),
        candidate.url.strip().lower(),
        candidate.title.strip().lower(),
    )


def crawl_and_filter(
    args: argparse.Namespace,
    cfg: RegektConfig,
    profile: CandidateProfile,
    applied_companies: set[str],
    *,
    http_transport: HttpTransport,
    shutdown_event: threading.Event,
) -> CrawlFilterResult:
    """Split Phase 1: crawl sources (or sample fixtures), exclude applied companies, and score above raw gate."""
    result = CrawlFilterResult()
    if args.empty:
        return result

    if args.live_crawl:
        crawl_timer = StageTimer()
        boards = load_board_registry(args.boards)
        result.boards_count = len(boards)
        raw_jobs, crawl_errors = crawl_boards(
            boards,
            enabled_verticals=cfg.verticals.enabled_names(),
            profile=profile,
            allowed_locations=cfg.filtering.allowed_locations,
            transport=http_transport,
            shutdown_event=shutdown_event,
            board_outcomes=result.board_outcomes,
        )
        result.crawl_ms = crawl_timer.elapsed_ms()
        result.crawl_errors = crawl_errors
        result.raw_jobs_count = len(raw_jobs)
        result.posted_at_total_count = len(raw_jobs)
        result.posted_at_present_count = sum(1 for rj in raw_jobs if rj.posted_at is not None)

        if shutdown_event.is_set():
            return result

        score_timer = StageTimer()
        for rj in raw_jobs:
            if shutdown_event.is_set():
                break
            if is_company_in_applied_set(rj.company, applied_companies):
                result.skipped_applied_count += 1
                continue
            scored = score_raw_job(rj, profile)
            if scored.raw_score < cfg.llm_verifier.min_raw_score_for_llm:
                continue
            result.candidates.append(scored)
        result.score_ms = score_timer.elapsed_ms()
        return result

    score_timer = StageTimer()
    result.raw_jobs_count = len(SAMPLE_CANDIDATES)
    result.posted_at_total_count = len(SAMPLE_CANDIDATES)
    result.posted_at_present_count = sum(1 for c in SAMPLE_CANDIDATES if c.posted_at is not None)
    for c in SAMPLE_CANDIDATES:
        if not args.dry_run and is_company_in_applied_set(c.company, applied_companies):
            result.skipped_applied_count += 1
            continue
        result.candidates.append(c)
    result.score_ms = score_timer.elapsed_ms()
    return result


def dedupe_candidates(candidates: list[JobCandidate]) -> list[tuple[JobCandidate, str]]:
    """Split Phase 2: collapse cross-source near-duplicates deterministically regardless of arrival order."""
    buckets: dict[str, list[JobCandidate]] = {}
    for cand in candidates:
        fp = make_job_fingerprint(cand.company, cand.title, cand.url)
        buckets.setdefault(fp, []).append(cand)

    winners: list[tuple[JobCandidate, str]] = []
    for fp, group in buckets.items():
        winner = min(group, key=_candidate_winner_sort_key)
        winners.append((winner, fp))

    winners.sort(key=lambda pair: (-pair[0].effective_score, -pair[0].raw_score, pair[1]))
    return winners


def rank_and_partition_digest(
    verified_pairs: list[tuple[JobCandidate, str, Any, list[str], str]],
    *,
    cfg: RegektConfig,
    run_id: str,
    slot: str,
    run_mode: str,
    slot_cap: int,
    now_utc: datetime,
) -> DigestPartitionResult:
    """Split Phase 3: apply quality gate, rank by freshness-weighted surface_score, and partition Email #1 vs overflow."""
    email_cap = cfg.filtering.max_per_email if cfg.filtering.enable_overflow_queue else slot_cap
    partition = DigestPartitionResult(email_cap=email_cap)
    scored_matches: list[tuple[JobCandidate, DigestMatchItem, str, Any, list[str], str]] = []

    for c, fp, ver, tools_used, used_tag in verified_pairs:
        if ver.true_verdict != "SKIP" and ver.adjusted_score >= cfg.filtering.min_score_threshold:
            item = DigestMatchItem(
                company=c.company,
                title=c.title,
                location=c.location,
                url=c.url,
                vertical=c.vertical,
                adjusted_score=ver.adjusted_score,
                yoe_requirement_read=ver.yoe_requirement_read,
                one_line_fit_reason=ver.one_line_fit_reason,
                tech_stack=c.matched_skills,
                false_positive_kos=ver.false_positive_kos,
                posted_at=c.posted_at,
                gateway=c.gateway,
                ats_source=c.ats_source,
            )
            scored_matches.append((c, item, fp, ver, tools_used, used_tag))
        else:
            skip_reason = ver.skip_justification or f"Score {ver.adjusted_score:.1f} < {cfg.filtering.min_score_threshold:.1f}"
            partition.skips.append(
                DigestSkipItem(
                    company=c.company,
                    title=c.title,
                    adjusted_score=ver.adjusted_score,
                    skip_justification=skip_reason,
                )
            )
            partition.log_entries.append(
                RunLogEntry(
                    run_id=run_id,
                    slot=slot,
                    mode=run_mode,
                    fingerprint=fp,
                    company=c.company,
                    title=c.title,
                    location=c.location,
                    vertical=c.vertical,
                    url=c.url,
                    raw_score=c.raw_score,
                    effective_score=c.effective_score,
                    regex_ko_flags=c.regex_ko_flags,
                    matched_skills=c.matched_skills,
                    verifier_mode=used_tag,
                    verdict=ver.true_verdict,
                    adjusted_score=ver.adjusted_score,
                    false_positive_kos=ver.false_positive_kos,
                    hidden_kos=ver.hidden_kos,
                    agent_tools_used=tools_used,
                    skip_justification=skip_reason,
                    included_in_digest=False,
                )
            )

    scored_matches.sort(
        key=lambda tup: (
            -compute_surface_score(tup[1].adjusted_score, tup[1].posted_at, now_utc, gateway=tup[1].gateway),
            -tup[1].adjusted_score,
            tup[1].url.lower(),
        )
    )

    for idx, (c, item, fp, ver, tools_used, used_tag) in enumerate(scored_matches):
        included = idx < email_cap
        if included:
            partition.matches.append(item)
        elif cfg.filtering.enable_overflow_queue:
            partition.overflow_payloads.append(
                OverflowJobPayload(
                    fingerprint=fp,
                    company=item.company,
                    title=item.title,
                    location=item.location,
                    vertical=item.vertical,
                    url=item.url,
                    adjusted_score=item.adjusted_score,
                    yoe_requirement_read=item.yoe_requirement_read,
                    one_line_fit_reason=item.one_line_fit_reason,
                    tech_stack=item.tech_stack,
                    false_positive_kos=item.false_positive_kos,
                    verdict=ver.true_verdict,
                    posted_at=item.posted_at,
                    gateway=item.gateway,
                    ats_source=item.ats_source,
                )
            )
        partition.log_entries.append(
            RunLogEntry(
                run_id=run_id,
                slot=slot,
                mode=run_mode,
                fingerprint=fp,
                company=c.company,
                title=c.title,
                location=c.location,
                vertical=c.vertical,
                url=c.url,
                raw_score=c.raw_score,
                effective_score=c.effective_score,
                regex_ko_flags=c.regex_ko_flags,
                matched_skills=c.matched_skills,
                verifier_mode=used_tag,
                verdict=ver.true_verdict,
                adjusted_score=ver.adjusted_score,
                false_positive_kos=ver.false_positive_kos,
                hidden_kos=ver.hidden_kos,
                agent_tools_used=tools_used,
                skip_justification="" if included else (
                    f"Queued in overflow (max_per_email={email_cap})"
                    if cfg.filtering.enable_overflow_queue
                    else f"Capped at slot_cap={slot_cap}"
                ),
                included_in_digest=included,
            )
        )

    return partition


def _sync_board_health_if_firestore(
    store: StateStore,
    board_outcomes: dict[str, str],
    *,
    run_id: str,
) -> None:
    """Persist permanent board failure streak deltas to Firestore meta doc (fail-safe, outside StateStore ABC)."""
    if not board_outcomes or not hasattr(store, "_meta_col"):
        return
    try:
        from regektai.firestore_store import sync_firestore_board_health

        sync_firestore_board_health(store, board_outcomes, run_id=run_id)  # type: ignore[arg-type]
    except Exception as exc:  # noqa: BLE001
        log_event(
            "board_health_error",
            f"Board health sync skipped fail-safe: {type(exc).__name__}",
            severity="WARNING",
            run_id=run_id,
        )


def _maybe_send_whatsapp_flash(
    matches: list[DigestMatchItem],
    *,
    cfg: RegektConfig,
    now_uk: datetime,
    now_utc: datetime,
    store: StateStore | None = None,
    prep_doc_url: str | None = None,
    run_id: str = "",
) -> dict[str, Any]:
    """Send WhatsApp duplicate alert for <24h Flash roles when enabled, not STOP/SLEEPed, and outside quiet hours."""
    scfg = cfg.streaming
    if not (scfg.enabled and scfg.tier1_flash_enabled and scfg.whatsapp_enabled):
        return {"sent": False, "reason": "disabled_by_config"}
    if store is not None:
        from regektai.whatsapp_commands import is_whatsapp_alert_allowed

        allowed, gate_reason = is_whatsapp_alert_allowed(store.get_whatsapp_prefs(), now_utc)
        if not allowed:
            log_event(
                "whatsapp_flash_skipped",
                f"WhatsApp <24h Flash alert suppressed by user command: {gate_reason}",
                run_id=run_id,
                reason=gate_reason,
            )
            return {"sent": False, "reason": gate_reason}
    if is_in_quiet_hours(now_uk, scfg.tier1_quiet_start_hour, scfg.tier1_quiet_end_hour):
        return {"sent": False, "reason": "quiet_hours"}
    flash_matches = [
        m for m in matches if classify_freshness_tier(m.posted_at, now_utc) == "flash_24h"
    ]
    if not flash_matches:
        return {"sent": False, "reason": "no_flash_24h_matches"}
    target_matches = matches if scfg.whatsapp_compact_inbox_ping else flash_matches
    msg = format_whatsapp_flash_alert(
        target_matches,
        cfg=scfg,
        prep_doc_url=prep_doc_url,
        now_utc=now_utc,
    )
    res = send_whatsapp_flash_alert(msg, provider=scfg.whatsapp_provider)
    log_event(
        "whatsapp_flash_alert",
        f"WhatsApp <24h Flash duplicate alert: {res.get('reason')}",
        run_id=run_id,
        flash_count=len(flash_matches),
        sent=bool(res.get("sent")),
        reason=str(res.get("reason", "")),
    )
    return res


def deliver_digest(
    args: argparse.Namespace,
    *,
    cfg: RegektConfig,
    store: StateStore,
    partition: DigestPartitionResult,
    now_uk: datetime,
    run_now_utc: datetime,
    day_uk: str,
    already_sent: int,
    critical_alerts: list[dict[str, Any]],
    routine_count: int,
    run_mode: str,
    verifier_tag: str,
    skipped_applied_count: int,
    crawl_errors: list[str],
    board_outcomes: dict[str, str],
    run_id: str,
    prep_doc_url: str | None = None,
) -> tuple[int, int]:
    """Split Phase 4: render Apple digest, commit state pre-send with GmailClientError rollback, and send."""
    digest = render_apple_digest(
        recipient_name=cfg.recipient_name,
        slot_label="Morning" if args.slot == "morning" else ("Intraday Flash" if args.slot == "intraday" else "Evening"),
        run_date_uk=now_uk.strftime("%d %b %Y, %H:%M UK"),
        min_score=cfg.filtering.min_score_threshold,
        daily_cap=cfg.filtering.daily_cap,
        sent_today_total=already_sent + len(partition.matches),
        verticals=cfg.verticals.enabled_names(),
        matches=partition.matches,
        skips=partition.skips,
        critical_alerts=critical_alerts,
        routine_triaged_count=routine_count,
        now_utc=run_now_utc,
        include_ats_badge=cfg.streaming.include_ats_badge,
    )

    out_file = write_preview_html(digest, _resolve_writable_output_path(args.preview_out))
    print(f"Subject: {digest.subject}")
    print(
        f"Mode: {run_mode} | Verifier: {verifier_tag} | Matches: {len(partition.matches)} "
        f"(email cap: {partition.email_cap}) | Overflow queued: {len(partition.overflow_payloads)} | "
        f"Skips: {len(partition.skips)} | Skipped Applied Cos: {skipped_applied_count}"
    )
    if crawl_errors:
        print(f"Board warnings ({len(crawl_errors)}): {'; '.join(crawl_errors[:4])}")
    print(f"HTML preview written to: {out_file.resolve()}")

    persist_timer = StageTimer()
    # Pre-send state commit in live mode (prevents post-send crash replay);
    # roll back ONLY on deterministic pre-send GmailClientError.
    if args.send_live and not args.dry_run:
        prev_last_sent = store.get_last_digest_sent_at()
        sent_at_utc = _utc_now()
        store.record_seen_jobs_batch(_seen_items_from_log_entries(partition.log_entries, day_uk=day_uk))
        store.enqueue_overflow_jobs_batch(
            [(p.fingerprint, p.to_storage_dict()) for p in partition.overflow_payloads]
        )
        store.record_digest_sent_at(sent_at_utc)

        try:
            gmail = GmailClient()
            msg_id = gmail.send_digest(sender=cfg.recipient_email, recipient=cfg.recipient_email, digest=digest)
            print(f"Email sent to {cfg.recipient_email} (Gmail message ID: {msg_id})")
        except GmailClientError as exc:
            store.delete_seen_jobs([entry.fingerprint for entry in partition.log_entries])
            store.delete_overflow_jobs([p.fingerprint for p in partition.overflow_payloads])
            store.restore_digest_sent_at(prev_last_sent)
            persist_ms = persist_timer.elapsed_ms()
            safe_exc = redact_url_secrets(str(exc))
            log_event(
                "digest_send_failed",
                f"Digest Gmail send failed before delivery; rolled back batch: {safe_exc}",
                severity="ERROR",
                run_id=run_id,
                rolled_back_seen=len(partition.log_entries),
                rolled_back_overflow=len(partition.overflow_payloads),
                duration_ms=persist_ms,
            )
            print(f"[GMAIL SEND SKIPPED] {safe_exc}")
            return 1, persist_ms

        store.record_crawl_run_at(_utc_now())
        _sync_board_health_if_firestore(store, board_outcomes, run_id=run_id)
        _maybe_send_whatsapp_flash(
            partition.matches,
            cfg=cfg,
            now_uk=now_uk,
            now_utc=run_now_utc,
            store=store,
            prep_doc_url=prep_doc_url,
            run_id=run_id,
        )
        if partition.overflow_payloads:
            print(
                f"[OVERFLOW] Queued {len(partition.overflow_payloads)} additional match(es) "
                f"(next batch of up to {cfg.filtering.max_per_email} eligible after "
                f"{cfg.filtering.min_email_spacing_hours:.1f}h)."
            )
        return 0, persist_timer.elapsed_ms()

    if args.send_test:
        try:
            gmail = GmailClient()
            msg_id = gmail.send_digest(sender=cfg.recipient_email, recipient=cfg.recipient_email, digest=digest)
            print(f"Email sent to {cfg.recipient_email} (Gmail message ID: {msg_id})")
        except GmailClientError as exc:
            persist_ms = persist_timer.elapsed_ms()
            safe_exc = redact_url_secrets(str(exc))
            log_event(
                "digest_send_failed",
                f"Digest Gmail send failed: {safe_exc}",
                severity="ERROR",
                run_id=run_id,
                rolled_back_seen=0,
                rolled_back_overflow=0,
                duration_ms=persist_ms,
            )
            print(f"[GMAIL SEND SKIPPED] {safe_exc}")
            return 1, persist_ms

    return 0, persist_timer.elapsed_ms()


def _resolve_overflow_queue_depth(
    store: StateStore,
    *,
    is_live_persist: bool,
    fallback_count: int,
) -> int:
    if not is_live_persist:
        return fallback_count
    try:
        pending = store.list_pending_overflow(limit=OVERFLOW_RANK_POOL_LIMIT)
        return len(pending) if isinstance(pending, list) else fallback_count
    except Exception:  # noqa: BLE001
        return fallback_count


def _emit_run_complete(
    message: str,
    *,
    severity: str = "INFO",
    run_id: str,
    git_sha: str,
    run_mode: str,
    crawl_res: CrawlFilterResult,
    triage_ms: int,
    score_dedup_ms: int,
    verify_ms: int,
    prep_ms: int,
    persist_ms: int,
    http_transport: HttpTransport,
    breaker: FallbackCircuitBreaker,
    verifier_provider_counts: dict[str, int],
    posted_at_coverage_pct: float,
    usage_tracker: LLMUsageTracker,
    run_timer: StageTimer,
    **extra: Any,
) -> None:
    """Emit a single structured run_complete telemetry event with compact bounded-cardinality fields."""
    http_status_counts, http_retry_count, http_breaker_open_count = http_transport.stats_snapshot()
    log_event(
        "run_complete",
        message,
        severity=severity,
        run_id=run_id,
        git_sha=git_sha,
        mode=run_mode,
        skipped_applied=crawl_res.skipped_applied_count,
        board_warnings=len(crawl_res.crawl_errors),
        triage_ms=triage_ms,
        crawl_ms=crawl_res.crawl_ms,
        score_dedup_ms=score_dedup_ms,
        verify_ms=verify_ms,
        prep_ms=prep_ms,
        persist_ms=persist_ms,
        peak_rss_mb=get_peak_rss_mb(),
        http_status_counts=http_status_counts,
        http_retry_count=http_retry_count,
        http_breaker_open_count=http_breaker_open_count,
        llm_breaker_tripped=breaker.is_tripped,
        verifier_provider_counts=verifier_provider_counts,
        posted_at_coverage_pct=posted_at_coverage_pct,
        llm_usage=usage_tracker.to_dict(),
        duration_ms=run_timer.elapsed_ms(),
        **extra,
    )


def cmd_run(args: argparse.Namespace) -> int:
    run_timer = StageTimer()
    cfg, _ = _resolve_config(args.config)
    now_uk = cfg.now_local()
    allowed, reason = cfg.schedule.is_run_allowed(now_uk)
    if not allowed and not args.force:
        print(f"[SKIPPED RUN] {reason}")
        return 0

    store = _open_state_store(cfg)
    day_uk = now_uk.date().isoformat()
    already_sent = store.count_sent_on_day(day_uk)
    slot_cap = cfg.filtering.compute_slot_cap(args.slot, already_sent)

    # Stage 0: Fail-safe Gmail auto-triage & applied_companies sync (live) or demo (--dry-run)
    triage_timer = StageTimer()
    critical_alerts: list[dict[str, Any]] = []
    routine_count = 0
    if args.dry_run:
        sample_emails = [
            ("msg-1", "Plain Hiring Team <no-reply@ashbyhq.com>", "Thank you for applying to Plain!", "Thanks for applying."),
            ("msg-2", "Founder <founder@exampleai.com>", "Quick 15 min intro chat?", "Love your work - can we schedule a call?"),
        ]
        for mid, sender, subj, body in sample_emails:
            res = heuristic_classify_email(mid, sender, subj, body)
            act = decide_triage_action(res, cfg.gmail_triage)
            if act.star_message:
                critical_alerts.append(act.model_dump())
            elif act.mark_as_read:
                routine_count += 1
    elif cfg.gmail_triage.enabled and args.send_live:
        try:
            gmail_triage_client = GmailClient()
            recent_msgs = gmail_triage_client.search_messages(query="newer_than:2d", max_results=30)
            synced_cos = 0
            syncable_categories = {
                EmailCategory.CONFIRMATION,
                EmailCategory.HOLDING_UPDATE,
                EmailCategory.REJECTION,
                EmailCategory.SCREENING,
                EmailCategory.OA_1,
                EmailCategory.OA_2,
                EmailCategory.OFFER,
            }
            for msg in recent_msgs:
                res = heuristic_classify_email(
                    msg.message_id, msg.sender, msg.subject, msg.body_text or msg.snippet
                )
                act = decide_triage_action(res, cfg.gmail_triage)
                # Strictly read-only: NEVER modify Gmail labels, stars, or read state.
                if (
                    act.sync_to_applied_companies
                    and act.company_name
                    and res.category in syncable_categories
                ):
                    store.mark_company_applied(act.company_name, source="gmail_triage")
                    synced_cos += 1
            print(
                f"Stage 0 Triage (READ-ONLY SYNC): scanned {len(recent_msgs)} msg(s) | "
                f"applied_synced={synced_cos} | gmail_writes=0"
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[STAGE 0 TRIAGE SKIPPED - FAIL-SAFE] {type(exc).__name__}: {redact_url_secrets(str(exc))}")
    triage_ms = triage_timer.elapsed_ms()

    profile = load_candidate_profile(args.profile)
    run_id = f"{day_uk}-{args.slot}-{uuid.uuid4().hex[:6]}"
    git_sha = os.getenv("REGEKTAI_GIT_SHA") or "unknown"
    if args.provider:
        cfg.llm_verifier.provider = args.provider
    if args.model:
        cfg.llm_verifier.model = args.model
    if args.reasoning_effort:
        cfg.llm_verifier.reasoning_effort = args.reasoning_effort
    if args.offline:
        cfg.llm_verifier.provider = "offline"
    if args.no_agent_audit:
        cfg.llm_verifier.enable_agent_audit = False
    verifier_mode, _ = resolve_verifier_mode(cfg.llm_verifier)
    verifier_tag = (
        f"{verifier_mode}:{cfg.llm_verifier.model}:{cfg.llm_verifier.reasoning_effort}"
        if verifier_mode == "openai"
        else f"{verifier_mode}:{cfg.llm_verifier.model}" if verifier_mode != "offline" else "offline"
    )
    run_mode = "dry_run_live_crawl" if (args.dry_run and args.live_crawl) else ("dry_run_sample" if args.dry_run else "live")

    shutdown_event = threading.Event()
    sigterm_state: dict[str, int | bool] = {}
    restore_sigterm = _install_sigterm_handler(shutdown_event, sigterm_state)
    http_transport = HttpTransport(shutdown_event=shutdown_event)
    usage_tracker = LLMUsageTracker()

    def _log_sigterm_if_needed() -> None:
        if shutdown_event.is_set() and not sigterm_state.get("logged"):
            sigterm_state["logged"] = True
            log_event(
                "sigterm_received",
                "Received SIGTERM; cancelling in-flight work and flushing partial summary",
                severity="WARNING",
                signal=int(sigterm_state.get("signum", signal.SIGTERM)),
            )

    try:
        # Prefetch applied_companies once per run (unifies SQLite/Firestore substring matching in memory)
        applied_companies = store.get_applied_companies()

        crawl_res = crawl_and_filter(
            args,
            cfg,
            profile,
            applied_companies,
            http_transport=http_transport,
            shutdown_event=shutdown_event,
        )
        posted_at_coverage_pct = (
            round(100.0 * crawl_res.posted_at_present_count / crawl_res.posted_at_total_count, 1)
            if crawl_res.posted_at_total_count > 0
            else 0.0
        )

        breaker = FallbackCircuitBreaker(threshold=cfg.llm_verifier.backup_circuit_breaker_threshold)

        if shutdown_event.is_set():
            _log_sigterm_if_needed()
            _emit_run_complete(
                "Pipeline run interrupted by SIGTERM; flushed partial summary without sending email",
                severity="WARNING",
                run_id=run_id,
                git_sha=git_sha,
                run_mode=run_mode,
                crawl_res=crawl_res,
                triage_ms=triage_ms,
                score_dedup_ms=crawl_res.score_ms,
                verify_ms=0,
                prep_ms=0,
                persist_ms=0,
                http_transport=http_transport,
                breaker=breaker,
                verifier_provider_counts={},
                posted_at_coverage_pct=posted_at_coverage_pct,
                usage_tracker=usage_tracker,
                run_timer=run_timer,
                interrupted=True,
                verified_partial=0,
            )
            return 143

        dedup_timer = StageTimer()
        scored_with_fp = dedupe_candidates(crawl_res.candidates)

        # Single batched seen_jobs lookup (eliminates N+1 Firestore reads and redundant second store loop)
        if not args.dry_run and scored_with_fp:
            already_seen_fps = store.get_seen_fingerprints([fp for _, fp in scored_with_fp])
            eligible = [(c, fp) for c, fp in scored_with_fp if fp not in already_seen_fps]
        else:
            eligible = scored_with_fp

        max_llm = cfg.llm_verifier.max_llm_candidates_per_run
        if len(eligible) > max_llm:
            eligible = eligible[:max_llm]
        score_dedup_ms = crawl_res.score_ms + dedup_timer.elapsed_ms()

        def _verify_stage2(cand: JobCandidate) -> tuple[Any, list[str], str] | None:
            if shutdown_event.is_set():
                return None
            ver, used_tag = verify_job_with_fallback(
                cand,
                cfg.llm_verifier,
                profile=profile,
                breaker=breaker,
                min_score_threshold=cfg.filtering.min_score_threshold,
                run_id=run_id,
                usage_tracker=usage_tracker,
                shutdown_event=shutdown_event,
            )
            ver = enforce_verification_invariants(
                ver,
                min_score_threshold=cfg.filtering.min_score_threshold,
            )
            tools_used: list[str] = []
            if (
                not shutdown_event.is_set()
                and used_tag.startswith("openai:")
                and cfg.llm_verifier.enable_agent_audit
                and ver.true_verdict != "SKIP"
                and ver.adjusted_score >= cfg.filtering.min_score_threshold
            ):
                try:
                    ver, tools_used = audit_job_with_agent(
                        cand,
                        ver,
                        cfg.llm_verifier,
                        profile=profile,
                        store=store,
                        applied_companies=applied_companies,
                        min_score_threshold=cfg.filtering.min_score_threshold,
                        usage_tracker=usage_tracker,
                    )
                    ver = enforce_verification_invariants(
                        ver,
                        min_score_threshold=cfg.filtering.min_score_threshold,
                    )
                except Exception as exc:  # noqa: BLE001
                    if not shutdown_event.is_set():
                        breaker.record_failure(f"agent_audit:{type(exc).__name__}")
            return ver, tools_used, used_tag

        verify_timer = StageTimer()
        verified_pairs: list[tuple[JobCandidate, str, Any, list[str], str]] = []
        if eligible and not shutdown_event.is_set():
            max_llm_workers = 1 if verifier_mode == "offline" else min(12, max(1, len(eligible)))
            interrupted_verify = False
            verify_pool = ThreadPoolExecutor(max_workers=max_llm_workers)
            try:
                futs = {
                    verify_pool.submit(_verify_stage2, c): (c, fp)
                    for c, fp in eligible
                }
                pending = set(futs.keys())
                while pending:
                    if shutdown_event.is_set():
                        interrupted_verify = True
                        break
                    done, pending = wait_futures(pending, timeout=0.25, return_when=FIRST_COMPLETED)
                    if not done:
                        continue
                    for fut in done:
                        if shutdown_event.is_set():
                            interrupted_verify = True
                            break
                        c, fp = futs[fut]
                        result = fut.result()
                        if result is None:
                            continue
                        ver, tools_used, used_tag = result
                        verified_pairs.append((c, fp, ver, tools_used, used_tag))
                    if interrupted_verify:
                        break
            finally:
                verify_pool.shutdown(wait=not interrupted_verify, cancel_futures=interrupted_verify)
        verify_ms = verify_timer.elapsed_ms()

        verifier_provider_counts: dict[str, int] = {}
        for _, _, _, _, used_tag in verified_pairs:
            verifier_provider_counts[used_tag] = verifier_provider_counts.get(used_tag, 0) + 1

        zero_crawl_anomaly = bool(
            args.live_crawl and not args.empty and crawl_res.boards_count > 0 and crawl_res.raw_jobs_count == 0
        )

        def _complete(
            message: str,
            *,
            severity: str = "INFO",
            prep_ms: int = 0,
            persist_ms: int = 0,
            **extra: Any,
        ) -> None:
            _emit_run_complete(
                message,
                severity=severity,
                run_id=run_id,
                git_sha=git_sha,
                run_mode=run_mode,
                crawl_res=crawl_res,
                triage_ms=triage_ms,
                score_dedup_ms=score_dedup_ms,
                verify_ms=verify_ms,
                prep_ms=prep_ms,
                persist_ms=persist_ms,
                http_transport=http_transport,
                breaker=breaker,
                verifier_provider_counts=verifier_provider_counts,
                posted_at_coverage_pct=posted_at_coverage_pct,
                usage_tracker=usage_tracker,
                run_timer=run_timer,
                **extra,
            )

        if shutdown_event.is_set():
            _log_sigterm_if_needed()
            _complete(
                "Pipeline run interrupted by SIGTERM; flushed partial summary without sending email",
                severity="WARNING",
                interrupted=True,
                verified_partial=len(verified_pairs),
            )
            return 143

        if breaker.is_tripped:
            print(
                f"[CIRCUIT BREAKER] Primary verifier tripped ({breaker.last_error[:120]}); "
                f"routed to backup openrouter:{cfg.llm_verifier.backup_model}:{cfg.llm_verifier.backup_reasoning_effort}"
            )

        run_now_utc = _utc_now()
        partition = rank_and_partition_digest(
            verified_pairs,
            cfg=cfg,
            run_id=run_id,
            slot=args.slot,
            run_mode=run_mode,
            slot_cap=slot_cap,
            now_utc=run_now_utc,
        )

        if (
            args.log_run
            and partition.log_entries
            and not _is_cloud_run()
            and _is_path_writable(Path(args.log_path))
        ):
            RunLogger(args.log_path).append_many(partition.log_entries)

        send_empty_allowed = (
            cfg.streaming.send_empty_on_intraday
            if args.slot == "intraday"
            else cfg.filtering.send_if_empty
        )
        if not partition.matches and not send_empty_allowed:
            persist_timer = StageTimer()
            if args.send_live and not args.dry_run:
                store.record_seen_jobs_batch(
                    _seen_items_from_log_entries(partition.log_entries, day_uk=day_uk, force_unsent=True)
                )
                store.record_crawl_run_at(_utc_now())
                _sync_board_health_if_firestore(store, crawl_res.board_outcomes, run_id=run_id)
            persist_ms = persist_timer.elapsed_ms()
            reason_label = "intraday empty-mute" if args.slot == "intraday" else "send_if_empty=false"
            print(f"[NO EMAIL] 0 matches and {reason_label}.")
            _complete(
                "Zero jobs crawled across configured boards" if zero_crawl_anomaly else "Pipeline run summary (0 matches)",
                severity="ERROR" if zero_crawl_anomaly else "INFO",
                persist_ms=persist_ms,
                verifier=verifier_tag,
                verifier_prompt=VERIFIER_PROMPT_TEMPLATE.tag,
                prep_prompt=PREP_PROMPT_TEMPLATE.tag,
                matches=0,
                email_cap=partition.email_cap,
                overflow_queued=0,
                overflow_queue_depth=_resolve_overflow_queue_depth(
                    store,
                    is_live_persist=bool(args.send_live and not args.dry_run),
                    fallback_count=0,
                ),
                skips=len(partition.skips),
                zero_crawl_anomaly=zero_crawl_anomaly,
            )
            return 0

        # Stage 3 (fail-safe): extract application forms & draft consolidated prep doc
        prep_timer = StageTimer()
        prep_doc_url: str | None = None
        prep_doc_summary = ""
        run_prep = (cfg.application_prep.enabled or args.with_prep) and bool(partition.matches)
        if run_prep and not shutdown_event.is_set():
            try:
                prep_context = load_prep_context(cfg.application_prep.prep_context_path)
                doc_title = f"{cfg.application_prep.doc_title_prefix}-{day_uk}"

                def _prep_one(m: DigestMatchItem) -> JobPrepResult | None:
                    if shutdown_event.is_set():
                        return None
                    extracted = extract_application_form(
                        m.url,
                        timeout=cfg.application_prep.timeout_seconds,
                        transport=http_transport,
                    )
                    return generate_job_prep(
                        company=m.company,
                        title=m.title,
                        location=m.location,
                        extracted=extracted,
                        llm_cfg=cfg.llm_verifier,
                        profile=profile,
                        prep_context=prep_context,
                        breaker=breaker,
                        usage_tracker=usage_tracker,
                        shutdown_event=shutdown_event,
                    )

                prep_results: list[JobPrepResult] = []
                prep_workers = min(6, max(1, len(partition.matches)))
                interrupted_prep = False
                prep_pool = ThreadPoolExecutor(max_workers=prep_workers)
                try:
                    order = {prep_pool.submit(_prep_one, m): idx for idx, m in enumerate(partition.matches)}
                    indexed_results: list[tuple[int, JobPrepResult]] = []
                    pending_prep = set(order.keys())
                    while pending_prep:
                        if shutdown_event.is_set():
                            interrupted_prep = True
                            break
                        done_prep, pending_prep = wait_futures(
                            pending_prep, timeout=0.25, return_when=FIRST_COMPLETED
                        )
                        if not done_prep:
                            continue
                        for fut in done_prep:
                            if shutdown_event.is_set():
                                interrupted_prep = True
                                break
                            res = fut.result()
                            if res is not None:
                                indexed_results.append((order[fut], res))
                        if interrupted_prep:
                            break
                    indexed_results.sort(key=lambda pair: pair[0])
                    prep_results = [r for _, r in indexed_results]
                finally:
                    prep_pool.shutdown(wait=not interrupted_prep, cancel_futures=interrupted_prep)

                if prep_results and not shutdown_event.is_set():
                    actionable_count = sum(1 for r in prep_results if r.action != "SKIP_NO_SCREENING_QS")
                    skipped_prep_count = len(prep_results) - actionable_count
                    prep_doc_summary = f"{actionable_count} drafted, {skipped_prep_count} skipped"
                    preview_md = write_prep_preview(doc_title, prep_results, _resolve_writable_output_path(args.prep_preview_out))
                    print(f"Stage 3 Prep: {prep_doc_summary} | Preview: {preview_md.resolve()}")

                    should_create_doc = (
                        cfg.application_prep.create_google_doc
                        and actionable_count > 0
                        and (not args.dry_run or args.create_prep_doc)
                    )
                    if should_create_doc:
                        _, prep_doc_url = create_consolidated_google_doc(
                            doc_title=doc_title,
                            results=prep_results,
                            token_path=cfg.application_prep.drive_token_path,
                        )
                        print(f"Stage 3 Google Doc created: {prep_doc_url}")
            except Exception as exc:  # noqa: BLE001
                print(f"[STAGE 3 PREP SKIPPED - FAIL-SAFE] {type(exc).__name__}: {redact_url_secrets(str(exc))}")
        prep_ms = prep_timer.elapsed_ms() if run_prep else 0

        if shutdown_event.is_set():
            _log_sigterm_if_needed()
            _complete(
                "Pipeline run interrupted by SIGTERM before email delivery; flushed partial summary",
                severity="WARNING",
                prep_ms=prep_ms,
                interrupted=True,
                matches=len(partition.matches),
                overflow_queued=len(partition.overflow_payloads),
                skips=len(partition.skips),
            )
            return 143

        delivery_rc, persist_ms = deliver_digest(
            args,
            cfg=cfg,
            store=store,
            partition=partition,
            now_uk=now_uk,
            run_now_utc=run_now_utc,
            day_uk=day_uk,
            already_sent=already_sent,
            critical_alerts=critical_alerts,
            routine_count=routine_count,
            run_mode=run_mode,
            verifier_tag=verifier_tag,
            skipped_applied_count=crawl_res.skipped_applied_count,
            crawl_errors=crawl_res.crawl_errors,
            board_outcomes=crawl_res.board_outcomes,
            run_id=run_id,
            prep_doc_url=prep_doc_url,
        )
        if delivery_rc != 0:
            return delivery_rc

        overflow_depth = _resolve_overflow_queue_depth(
            store,
            is_live_persist=bool(args.send_live and not args.dry_run),
            fallback_count=len(partition.overflow_payloads),
        )
        _complete(
            "Zero jobs crawled across configured boards" if zero_crawl_anomaly else "Pipeline run summary",
            severity="ERROR" if zero_crawl_anomaly else "INFO",
            prep_ms=prep_ms,
            persist_ms=persist_ms,
            verifier=verifier_tag,
            verifier_prompt=VERIFIER_PROMPT_TEMPLATE.tag,
            prep_prompt=PREP_PROMPT_TEMPLATE.tag,
            matches=len(partition.matches),
            email_cap=partition.email_cap,
            overflow_queued=len(partition.overflow_payloads),
            overflow_queue_depth=overflow_depth,
            skips=len(partition.skips),
            zero_crawl_anomaly=zero_crawl_anomaly,
        )
        return 0
    finally:
        if shutdown_event.is_set():
            _log_sigterm_if_needed()
            _wait_for_detached_workers(SIGTERM_WORKER_GRACE_SECONDS)
        http_transport.close()
        reset_llm_clients()
        sys.stdout.flush()
        restore_sigterm()


def cmd_eval(args: argparse.Namespace) -> int:
    """Run the SDLC golden-set eval regression harness (offline CI gate or --live LLM A/B)."""
    cfg, _ = _resolve_config(args.config)
    profile = load_candidate_profile(args.profile) if args.profile else None
    timer = StageTimer()
    report = run_golden_eval(
        golden_path=args.golden,
        profile=profile,
        llm_cfg=cfg.llm_verifier,
        min_score_threshold=args.min_score,
        live=args.live,
    )
    log_event(
        "eval_complete",
        "Golden-set evaluation finished",
        mode=report.mode,
        prompt_tag=report.prompt_tag,
        passed=f"{report.passed_cases}/{report.total_cases}",
        accuracy=report.accuracy,
        precision=report.precision,
        recall=report.recall,
        f1=report.f1,
        ko_leak_rate=report.ko_leak_rate,
        duration_ms=timer.elapsed_ms(),
    )
    for o in report.outcomes:
        if not o.passed:
            print(
                f"  [MISS] {o.id} ({o.bucket}): expected={o.expected} predicted={o.predicted} "
                f"raw={o.raw_score} eff={o.effective_score} adj={o.adjusted_score} ko={o.regex_ko_flags}"
            )
    if report.ko_leak_rate > args.max_ko_leak:
        print(f"[EVAL GATE FAILED] ko_leak_rate={report.ko_leak_rate} > max_ko_leak={args.max_ko_leak}")
        return 1
    if report.recall < args.min_recall:
        print(f"[EVAL GATE FAILED] recall={report.recall} < min_recall={args.min_recall}")
        return 1
    return 0


def cmd_drain_overflow(args: argparse.Namespace, *, now_utc: datetime | None = None) -> int:
    """Drain up to max_per_email queued overflow matches when spacing grace window has elapsed."""
    drain_timer = StageTimer()
    cfg, _ = _resolve_config(args.config)
    store = _open_state_store(cfg)
    resolved_utc = now_utc or _utc_now()
    if resolved_utc.tzinfo is None:
        resolved_utc = resolved_utc.replace(tzinfo=timezone.utc)
    else:
        resolved_utc = resolved_utc.astimezone(timezone.utc)
    now_uk = resolved_utc.astimezone(ZoneInfo(cfg.timezone))
    day_uk = now_uk.strftime("%Y-%m-%d")
    drain_id = f"{day_uk}-drain-{uuid.uuid4().hex[:6]}"
    max_batch = cfg.filtering.max_per_email

    # Zero-infra dead-man's-switch check: flag if main crawl has not completed in >26h
    last_crawl = store.get_last_crawl_run_at()
    if last_crawl is not None:
        crawl_age = resolved_utc - last_crawl
        if crawl_age > timedelta(hours=CRAWL_STALENESS_HOURS):
            log_event(
                "overflow_staleness",
                "Main crawl run has exceeded 26h staleness threshold",
                severity="ERROR",
                drain_id=drain_id,
                last_crawl_run_at=last_crawl.isoformat(),
                age_hours=round(crawl_age.total_seconds() / 3600, 2),
            )

    pending = store.list_pending_overflow(limit=max(max_batch * 3, OVERFLOW_RANK_POOL_LIMIT))
    if not pending:
        log_event(
            "overflow_empty",
            "Overflow queue empty",
            drain_id=drain_id,
            duration_ms=drain_timer.elapsed_ms(),
        )
        return 0

    # Validate typed payloads (quarantining corrupt rows as poison) and filter prefetched applied companies
    applied_companies = store.get_applied_companies()
    eligible: list[OverflowJobPayload] = []
    dropped_fps: list[str] = []
    poison_fps: list[str] = []
    for row in pending:
        try:
            payload = OverflowJobPayload.model_validate(row)
        except (ValidationError, OverflowError, ValueError, TypeError) as exc:
            fp = str(row.get("fingerprint") or "").strip() if isinstance(row, dict) else ""
            if fp:
                poison_fps.append(fp)
            first_err = (
                exc.errors()[0]["msg"]
                if isinstance(exc, ValidationError) and exc.errors()
                else str(exc)
            )
            log_event(
                "overflow_poison",
                "Quarantining corrupt overflow row",
                severity="WARNING",
                drain_id=drain_id,
                fingerprint=fp or "unknown",
                error=first_err,
            )
            continue

        if is_company_in_applied_set(payload.company, applied_companies):
            dropped_fps.append(payload.fingerprint)
        else:
            eligible.append(payload)

    if args.send_live and not args.dry_run:
        if poison_fps:
            store.mark_overflow_status(poison_fps, status="poison", day_uk=day_uk)
        if dropped_fps:
            store.mark_overflow_sent(dropped_fps, day_uk=day_uk)

    if not eligible:
        log_event(
            "overflow_empty",
            "Overflow queue empty after filtering applied and poison rows",
            drain_id=drain_id,
            dropped_applied=len(dropped_fps),
            poison_quarantined=len(poison_fps),
            duration_ms=drain_timer.elapsed_ms(),
        )
        return 0

    # Flash (<24h) bypasses min_email_spacing_hours outside quiet hours (02:00-04:00 UK)
    has_live_flash = any(
        classify_freshness_tier(p.posted_at, resolved_utc) == "flash_24h"
        and should_stream_now("flash_24h", now_uk, cfg.streaming)
        for p in eligible
    )
    last_sent = store.get_last_digest_sent_at()
    effective_spacing_hours = max(
        0.0, cfg.filtering.min_email_spacing_hours - (OVERFLOW_SPACING_GRACE_MINUTES / 60.0)
    )
    min_spacing = timedelta(hours=effective_spacing_hours)
    if last_sent is not None and not args.force and not has_live_flash:
        elapsed = resolved_utc - last_sent
        if elapsed < min_spacing:
            remaining_mins = int((min_spacing - elapsed).total_seconds() // 60)
            log_event(
                "overflow_deferred",
                "Overflow drain deferred by minimum email spacing",
                drain_id=drain_id,
                elapsed_hours=round(elapsed.total_seconds() / 3600, 3),
                min_spacing_hours=cfg.filtering.min_email_spacing_hours,
                grace_minutes=OVERFLOW_SPACING_GRACE_MINUTES,
                remaining_minutes=remaining_mins,
                queued_eligible=len(eligible),
                duration_ms=drain_timer.elapsed_ms(),
            )
            return 0

    # Dynamically re-rank pending overflow pool by freshness tier first, then surface_score
    eligible.sort(
        key=lambda p: (
            TIER_PRIORITY_RANK[classify_freshness_tier(p.posted_at, resolved_utc)],
            -compute_surface_score(p.adjusted_score, p.posted_at, resolved_utc, gateway=p.gateway),
            -p.adjusted_score,
            p.url.lower(),
            p.fingerprint,
        )
    )
    # Pop up to max_per_email (10) - zero minimum, so even 1 queued role sends once spaced
    batch = eligible[:max_batch]
    matches = [
        DigestMatchItem(
            company=p.company,
            title=p.title,
            location=p.location,
            vertical=p.vertical,
            url=p.url,
            adjusted_score=p.adjusted_score,
            yoe_requirement_read=p.yoe_requirement_read,
            one_line_fit_reason=p.one_line_fit_reason,
            tech_stack=p.tech_stack,
            false_positive_kos=p.false_positive_kos,
            posted_at=p.posted_at,
            gateway=p.gateway,
            ats_source=p.ats_source,
        )
        for p in batch
    ]
    prep_url: str | None = None

    # Fail-safe Stage 3 prep doc for this overflow batch
    if (cfg.application_prep.enabled or args.with_prep) and matches:
        try:
            profile = load_candidate_profile(args.profile)
            prep_context = load_prep_context(cfg.application_prep.prep_context_path)
            breaker = FallbackCircuitBreaker(threshold=cfg.llm_verifier.backup_circuit_breaker_threshold)
            doc_title = f"{cfg.application_prep.doc_title_prefix}-{day_uk}-overflow-{now_uk.strftime('%H%M')}"

            with HttpTransport() as http_transport:
                def _prep_one(m: DigestMatchItem) -> JobPrepResult:
                    extracted = extract_application_form(
                        m.url,
                        timeout=cfg.application_prep.timeout_seconds,
                        transport=http_transport,
                    )
                    return generate_job_prep(
                        company=m.company,
                        title=m.title,
                        location=m.location,
                        extracted=extracted,
                        llm_cfg=cfg.llm_verifier,
                        profile=profile,
                        prep_context=prep_context,
                        breaker=breaker,
                    )

                with ThreadPoolExecutor(max_workers=min(6, len(matches))) as pool:
                    prep_results = list(pool.map(_prep_one, matches))
            actionable = sum(1 for r in prep_results if r.action != "SKIP_NO_SCREENING_QS")
            write_prep_preview(doc_title, prep_results, _resolve_writable_output_path(args.prep_preview_out))
            if cfg.application_prep.create_google_doc and actionable > 0 and not args.dry_run:
                _, prep_url = create_consolidated_google_doc(
                    doc_title=doc_title,
                    results=prep_results,
                    token_path=cfg.application_prep.drive_token_path,
                )
                log_event(
                    "overflow_prep_doc",
                    "Stage 3 overflow Google Doc created",
                    drain_id=drain_id,
                    prep_url=prep_url,
                )
        except Exception as exc:  # noqa: BLE001
            log_event(
                "overflow_prep_skipped",
                f"Stage 3 overflow prep skipped fail-safe: {type(exc).__name__}: {redact_url_secrets(str(exc))}",
                severity="WARNING",
                drain_id=drain_id,
            )
        finally:
            reset_llm_clients()

    already_sent = store.count_sent_on_day(day_uk)
    digest = render_apple_digest(
        recipient_name=cfg.recipient_name,
        slot_label="Overflow",
        run_date_uk=now_uk.strftime("%d %b %Y, %H:%M UK"),
        min_score=cfg.filtering.min_score_threshold,
        daily_cap=max_batch,
        sent_today_total=already_sent + len(matches),
        verticals=cfg.verticals.enabled_names(),
        matches=matches,
        skips=[],
        critical_alerts=[],
        routine_triaged_count=0,
        now_utc=resolved_utc,
        include_ats_badge=cfg.streaming.include_ats_badge,
    )
    write_preview_html(digest, _resolve_writable_output_path(args.preview_out))
    log_event(
        "overflow_prepared",
        "Prepared overflow digest batch",
        drain_id=drain_id,
        batch_size=len(matches),
        remaining_queued=len(eligible) - len(matches),
        poison_quarantined=len(poison_fps),
        dropped_applied=len(dropped_fps),
    )

    if args.send_live and not args.dry_run:
        sent_fps = [p.fingerprint for p in batch]
        prev_last_sent = store.get_last_digest_sent_at()
        store.mark_overflow_sent(sent_fps, day_uk=day_uk)
        store.record_seen_jobs_batch(
            [
                {
                    "fingerprint": p.fingerprint,
                    "url": p.url,
                    "company": p.company,
                    "title": p.title,
                    "adjusted_score": p.adjusted_score,
                    "verdict": p.verdict,
                    "sent_in_email": True,
                    "sent_day_uk": day_uk,
                }
                for p in batch
            ]
        )
        store.record_digest_sent_at(resolved_utc)

        try:
            gmail = GmailClient()
            msg_id = gmail.send_digest(sender=cfg.recipient_email, recipient=cfg.recipient_email, digest=digest)
            _maybe_send_whatsapp_flash(
                matches,
                cfg=cfg,
                now_uk=now_uk,
                now_utc=resolved_utc,
                store=store,
                prep_doc_url=prep_url,
                run_id=drain_id,
            )
        except GmailClientError as exc:
            # Roll back pre-send commit ONLY on deterministic pre-send GmailClientError
            store.mark_overflow_status(sent_fps, status="pending", day_uk="")
            store.record_seen_jobs_batch(
                [
                    {
                        "fingerprint": p.fingerprint,
                        "url": p.url,
                        "company": p.company,
                        "title": p.title,
                        "adjusted_score": p.adjusted_score,
                        "verdict": p.verdict,
                        "sent_in_email": False,
                        "sent_day_uk": "",
                    }
                    for p in batch
                ]
            )
            store.restore_digest_sent_at(prev_last_sent)
            log_event(
                "overflow_send_failed",
                f"Overflow Gmail send failed before delivery; rolled back batch: {redact_url_secrets(str(exc))}",
                severity="ERROR",
                drain_id=drain_id,
                rolled_back_count=len(sent_fps),
                duration_ms=drain_timer.elapsed_ms(),
            )
            return 1

        log_event(
            "overflow_sent",
            "Overflow digest batch sent",
            drain_id=drain_id,
            git_sha=os.getenv("REGEKTAI_GIT_SHA") or "unknown",
            gmail_message_id=msg_id,
            batch_size=len(matches),
            remaining_queued=len(eligible) - len(matches),
            peak_rss_mb=get_peak_rss_mb(),
            duration_ms=drain_timer.elapsed_ms(),
        )
    return 0


def cmd_triage(args: argparse.Namespace) -> int:
    cfg, _ = _resolve_config(args.config)
    store = _open_state_store(cfg)
    try:
        gmail = GmailClient()
        messages = gmail.search_messages(query=args.query, max_results=args.max_results)
    except GmailClientError as exc:
        print(f"[GMAIL TRIAGE UNAVAILABLE] {exc}")
        return 1

    effective_dry_run = args.dry_run or not cfg.gmail_triage.modify_gmail
    print(f"Stage 0 Triage ({'READ-ONLY' if effective_dry_run else 'LIVE'}): {len(messages)} message(s) for query: {args.query}")
    for msg in messages:
        res = heuristic_classify_email(msg.message_id, msg.sender, msg.subject, msg.body_text or msg.snippet)
        act = decide_triage_action(res, cfg.gmail_triage)
        plan = gmail.apply_triage_action(act, dry_run=effective_dry_run)
        if act.sync_to_applied_companies and args.seed_applied:
            store.mark_company_applied(act.company_name, source="gmail_triage")
        print(
            f"  [{res.category.value.upper():14s}] {act.company_name[:28]:28s} | "
            f"read={str(act.mark_as_read):5s} star={str(act.star_message):5s} | {plan['reason']}"
        )
    return 0


def cmd_prep(args: argparse.Namespace) -> int:
    """Run Stage 3 form extraction + prep drafting on one or more explicit job URLs."""
    cfg, _ = _resolve_config(args.config)
    profile = load_candidate_profile(args.profile)
    if args.offline:
        cfg.llm_verifier.provider = "offline"
    prep_context = load_prep_context(cfg.application_prep.prep_context_path)
    breaker = FallbackCircuitBreaker(threshold=cfg.llm_verifier.backup_circuit_breaker_threshold)

    results: list[JobPrepResult] = []
    try:
        with HttpTransport() as http_transport:
            for idx, url in enumerate(args.url):
                company = args.company[idx] if args.company and idx < len(args.company) else f"Role {idx + 1}"
                title = args.title[idx] if args.title and idx < len(args.title) else "Software Engineer"
                extracted = extract_application_form(
                    url,
                    timeout=cfg.application_prep.timeout_seconds,
                    transport=http_transport,
                )
                res = generate_job_prep(
                    company=company,
                    title=title,
                    location="UK",
                    extracted=extracted,
                    llm_cfg=cfg.llm_verifier,
                    profile=profile,
                    prep_context=prep_context,
                    breaker=breaker,
                )
                results.append(res)
                print(
                    f"  [{res.action:20s}] {company} - {title} | "
                    f"platform={extracted.platform} tier={extracted.tier} "
                    f"screening_qs={len(extracted.screening_fields)} ({res.reason})"
                )
    finally:
        reset_llm_clients()

    day_uk = cfg.now_local().date().isoformat()
    doc_title = args.doc_title or f"{cfg.application_prep.doc_title_prefix}-{day_uk}"
    preview = write_prep_preview(doc_title, results, _resolve_writable_output_path(args.preview_out))
    print(f"Prep Markdown preview written to: {preview.resolve()}")

    if args.create_doc and any(r.action != "SKIP_NO_SCREENING_QS" for r in results):
        doc_id, web_url = create_consolidated_google_doc(
            doc_title=doc_title,
            results=results,
            token_path=cfg.application_prep.drive_token_path,
        )
        print(f"Created Google Doc ({doc_id}): {web_url}")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    cfg, path = _resolve_config(args.config)
    if args.action == "show":
        print(cfg.model_dump_json(indent=2))
        return 0

    if args.name is not None:
        cfg.recipient_name = args.name
    if args.email is not None:
        cfg.recipient_email = args.email
    if args.min_score is not None:
        cfg.filtering.min_score_threshold = args.min_score
    if args.daily_cap is not None:
        cfg.filtering.daily_cap = args.daily_cap
    if args.days is not None:
        cfg.schedule.active_days = [d.strip() for d in args.days.split(",") if d.strip()]  # type: ignore[assignment]
    if args.rest_until is not None:
        cfg.schedule.rest_until = None if args.rest_until.lower() == "none" else date.fromisoformat(args.rest_until)

    target = Path(args.config) if args.config else Path("config/local.yaml")
    save_config(cfg, target)
    print(f"Saved updated config to: {target.resolve()}")
    return 0


def cmd_whatsapp_webhook(args: argparse.Namespace) -> int:
    """Run the scale-to-zero Cloud Run HTTP webhook server for WhatsApp STOP/START/SLEEP commands."""
    from regektai.whatsapp_webhook import serve_whatsapp_webhook

    cfg, _ = _resolve_config(args.config)
    store = _open_state_store(cfg)
    port = int(args.port or os.getenv("PORT", "8080"))
    serve_whatsapp_webhook(store=store, host="0.0.0.0", port=port)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="regekt", description="RegektAI Autonomous Job Hunter CLI")
    parser.add_argument("--config", default=None, help="Path to YAML config (defaults to config/local.yaml)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Run a digest cycle")
    p_run.add_argument("--slot", choices=["morning", "evening", "intraday"], default="morning")
    p_run.add_argument("--dry-run", action="store_true", help="Run without sending email or mutating seen_jobs")
    p_run.add_argument("--offline", action="store_true", help="Force deterministic offline verifier (no LLM calls)")
    p_run.add_argument("--provider", choices=["vertexai", "openai", "google-genai", "offline"], default=None, help="Override LLM verifier provider")
    p_run.add_argument("--model", default=None, help="Override LLM model ID (e.g. gpt-6-luna, gemini-3.8-flash)")
    p_run.add_argument("--reasoning-effort", choices=["none", "low", "medium", "high"], default=None, help="Reasoning effort for OpenAI models (low/medium)")
    p_run.add_argument("--no-agent-audit", action="store_true", help="Disable Stage 2b OpenAI tool-calling agent audit loop")
    p_run.add_argument("--live-crawl", action="store_true", help="Fetch live UK jobs from config/boards.yaml")
    p_run.add_argument("--boards", default="config/boards.yaml", help="Path to ATS boards registry YAML")
    p_run.add_argument("--profile", default=None, help="Path to candidate profile YAML")
    p_run.add_argument("--log-run", action="store_true", default=True, help="Append evaluated jobs to JSONL run log")
    p_run.add_argument("--no-log-run", action="store_false", dest="log_run", help="Disable JSONL run logging")
    p_run.add_argument("--log-path", default="data/private/logs/runs.jsonl", help="Path to append-only JSONL run log")
    p_run.add_argument("--empty", action="store_true", help="Simulate a 0-match run to test empty digest email")
    p_run.add_argument("--force", action="store_true", help="Bypass schedule/resting-period guard")
    p_run.add_argument("--send-test", action="store_true", help="Send rendered digest via Gmail API without mutating seen_jobs")
    p_run.add_argument("--send-live", action="store_true", help="Send rendered digest via Gmail API and persist seen_jobs to StateStore")
    p_run.add_argument("--with-prep", action="store_true", help="Enable Stage 3 application form extraction and prep doc generation")
    p_run.add_argument("--create-prep-doc", action="store_true", help="Create consolidated Google Doc even in --dry-run mode")
    p_run.add_argument("--prep-preview-out", default="output/prep_preview.md")
    p_run.add_argument("--preview-out", default="output/digest_preview.html")
    p_run.set_defaults(func=cmd_run)

    p_drain = sub.add_parser("drain-overflow", help="Send next spaced overflow batch (max 10 roles, >= 2h spacing)")
    p_drain.add_argument("--dry-run", action="store_true", help="Preview overflow batch without sending or mutating queue")
    p_drain.add_argument("--send-live", action="store_true", help="Send overflow batch via Gmail API and update queue state")
    p_drain.add_argument("--with-prep", action="store_true", help="Enable Stage 3 prep doc generation for overflow batch")
    p_drain.add_argument("--force", action="store_true", help="Bypass minimum 2-hour spacing check")
    p_drain.add_argument("--profile", default=None, help="Path to candidate profile YAML")
    p_drain.add_argument("--prep-preview-out", default="output/prep_overflow_preview.md")
    p_drain.add_argument("--preview-out", default="output/digest_overflow_preview.html")
    p_drain.set_defaults(func=cmd_drain_overflow)

    p_eval = sub.add_parser("eval", help="Run SDLC golden-set evaluation regression suite")
    p_eval.add_argument("--golden", default="evals/golden_set.json", help="Path to golden-set JSON file")
    p_eval.add_argument("--profile", default=None, help="Optional candidate profile YAML")
    p_eval.add_argument("--live", action="store_true", help="Invoke live Stage 2b LLM verifier instead of offline deterministic mode")
    p_eval.add_argument("--min-score", type=float, default=65.0, help="Score threshold for APPLY classification")
    p_eval.add_argument("--max-ko-leak", type=float, default=0.0, help="Maximum allowed hard-KO leak rate (default 0.0)")
    p_eval.add_argument("--min-recall", type=float, default=0.85, help="Minimum required APPLY recall (default 0.85)")
    p_eval.set_defaults(func=cmd_eval)

    p_prep = sub.add_parser("prep", help="Run Stage 3 form extraction & prep drafting on explicit job URL(s)")
    p_prep.add_argument("--url", action="append", required=True, help="Job URL to extract (may be repeated)")
    p_prep.add_argument("--company", action="append", default=None, help="Optional company label matching --url order")
    p_prep.add_argument("--title", action="append", default=None, help="Optional role title matching --url order")
    p_prep.add_argument("--profile", default=None, help="Path to candidate profile YAML")
    p_prep.add_argument("--offline", action="store_true", help="Run deterministic offline triage without LLM calls")
    p_prep.add_argument("--create-doc", action="store_true", help="Create consolidated Google Doc in Drive")
    p_prep.add_argument("--doc-title", default=None, help="Custom Google Doc title")
    p_prep.add_argument("--preview-out", default="output/prep_preview.md")
    p_prep.set_defaults(func=cmd_prep)

    p_triage = sub.add_parser("triage", help="Run Stage 0 fail-safe Gmail triage")
    p_triage.add_argument("--dry-run", action="store_true", default=True, help="Report planned triage actions without modifying Gmail")
    p_triage.add_argument("--live", action="store_false", dest="dry_run", help="Apply labels/stars/read state to Gmail")
    p_triage.add_argument("--query", default="newer_than:2d", help="Gmail search query")
    p_triage.add_argument("--max-results", type=int, default=30)
    p_triage.add_argument("--seed-applied", action="store_true", help="Seed local SQLite applied_companies table from matched emails")
    p_triage.set_defaults(func=cmd_triage)

    p_cfg = sub.add_parser("config", help="View or update schedule/filtering controls")
    p_cfg.add_argument("action", choices=["show", "set"])
    p_cfg.add_argument("--name", type=str, default=None, help="Recipient first/display name")
    p_cfg.add_argument("--email", type=str, default=None, help="Recipient email address")
    p_cfg.add_argument("--min-score", type=float, default=None)
    p_cfg.add_argument("--daily-cap", type=int, default=None)
    p_cfg.add_argument("--days", type=str, default=None, help="Comma-separated active days, e.g. Mon,Tue,Wed,Thu,Fri")
    p_cfg.add_argument("--rest-until", type=str, default=None, help="ISO YYYY-MM-DD or 'none' to clear")
    p_cfg.set_defaults(func=cmd_config)

    p_wh = sub.add_parser("whatsapp-webhook", help="Start Meta WhatsApp Cloud API webhook server (STOP/START/SLEEP)")
    p_wh.add_argument("--port", type=int, default=0, help="Port to listen on (defaults to $PORT or 8080)")
    p_wh.set_defaults(func=cmd_whatsapp_webhook)

    args = parser.parse_args()
    rc = args.func(args)
    _exit_if_detached_workers_on_sigterm(rc)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
