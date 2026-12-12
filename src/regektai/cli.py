"""Command-line interface for RegektAI (local testing, config controls, and scheduled runs)."""

from __future__ import annotations

import argparse
import os
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from regektai.agent_verifier import audit_job_with_agent
from regektai.config import RegektConfig, load_config, save_config
from regektai.crawler import crawl_boards, load_board_registry
from regektai.doc_writer import create_consolidated_google_doc, write_prep_preview
from regektai.evaluator import run_golden_eval
from regektai.form_extractor import extract_application_form
from regektai.gmail_client import GmailClient, GmailClientError
from regektai.mailer import DigestMatchItem, DigestSkipItem, render_apple_digest, write_preview_html
from regektai.prep_generator import PREP_PROMPT_TEMPLATE, JobPrepResult, generate_job_prep, load_prep_context
from regektai.profile import load_candidate_profile
from regektai.runlog import RunLogEntry, RunLogger
from regektai.scorer import score_raw_job
from regektai.store import SQLiteStateStore, StateStore, make_job_fingerprint
from regektai.telemetry import StageTimer, log_event
from regektai.triage import decide_triage_action, heuristic_classify_email
from regektai.verifier import (
    VERIFIER_PROMPT_TEMPLATE,
    FallbackCircuitBreaker,
    JobCandidate,
    resolve_verifier_mode,
    verify_job_with_fallback,
)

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
    return SQLiteStateStore(cfg.storage.sqlite_path)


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
    critical_alerts = []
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
            for msg in recent_msgs:
                res = heuristic_classify_email(
                    msg.message_id, msg.sender, msg.subject, msg.body_text or msg.snippet
                )
                act = decide_triage_action(res, cfg.gmail_triage)
                gmail_triage_client.apply_triage_action(act, dry_run=False)
                if act.sync_to_applied_companies and act.company_name:
                    store.mark_company_applied(act.company_name, source="gmail_triage")
                    synced_cos += 1
                if act.star_message:
                    critical_alerts.append(act.model_dump())
                elif act.mark_as_read:
                    routine_count += 1
            print(
                f"Stage 0 Triage (LIVE): scanned {len(recent_msgs)} msg(s) | "
                f"routine={routine_count} | critical={len(critical_alerts)} | applied_synced={synced_cos}"
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[STAGE 0 TRIAGE SKIPPED - FAIL-SAFE] {exc}")

    matches: list[DigestMatchItem] = []
    skips: list[DigestSkipItem] = []
    log_entries: list[RunLogEntry] = []

    profile = load_candidate_profile(args.profile)
    run_id = f"{day_uk}-{args.slot}-{uuid.uuid4().hex[:6]}"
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

    skipped_applied_count = 0
    crawl_errors: list[str] = []
    if args.empty:
        candidates: list[JobCandidate] = []
    elif args.live_crawl:
        boards = load_board_registry(args.boards)
        raw_jobs, crawl_errors = crawl_boards(
            boards,
            enabled_verticals=cfg.verticals.enabled_names(),
            profile=profile,
            allowed_locations=cfg.filtering.allowed_locations,
        )
        candidates = []
        seen_fps: set[str] = set()
        for rj in raw_jobs:
            if store.is_company_applied(rj.company):
                skipped_applied_count += 1
                continue
            fp = make_job_fingerprint(rj.company, rj.title, rj.url)
            if fp in seen_fps:
                continue
            seen_fps.add(fp)
            if not args.dry_run and store.is_job_seen(fp, rj.url):
                continue
            scored = score_raw_job(rj, profile)
            if scored.raw_score >= cfg.llm_verifier.min_raw_score_for_llm:
                candidates.append(scored)
        candidates.sort(key=lambda c: (c.effective_score, c.raw_score), reverse=True)
    else:
        candidates = SAMPLE_CANDIDATES

    eligible: list[tuple[JobCandidate, str]] = []
    for c in candidates:
        fp = make_job_fingerprint(c.company, c.title, c.url)
        if not args.dry_run and (store.is_company_applied(c.company) or store.is_job_seen(fp, c.url)):
            continue
        eligible.append((c, fp))

    max_llm = cfg.llm_verifier.max_llm_candidates_per_run
    if len(eligible) > max_llm:
        eligible = eligible[:max_llm]

    breaker = FallbackCircuitBreaker(threshold=cfg.llm_verifier.backup_circuit_breaker_threshold)

    def _verify_stage2(cand: JobCandidate) -> tuple[object, list[str], str]:
        ver, used_tag = verify_job_with_fallback(cand, cfg.llm_verifier, profile=profile, breaker=breaker)
        tools_used: list[str] = []
        if (
            used_tag.startswith("openai:")
            and cfg.llm_verifier.enable_agent_audit
            and ver.true_verdict != "SKIP"
            and ver.adjusted_score >= cfg.filtering.min_score_threshold
        ):
            try:
                ver, tools_used = audit_job_with_agent(
                    cand, ver, cfg.llm_verifier, profile=profile, store=store
                )
            except Exception as exc:  # noqa: BLE001
                breaker.record_failure(f"agent_audit:{type(exc).__name__}")
        return ver, tools_used, used_tag

    verified_pairs: list[tuple[JobCandidate, str, object, list[str], str]] = []
    max_llm_workers = 1 if verifier_mode == "offline" else min(12, max(1, len(eligible)))
    with ThreadPoolExecutor(max_workers=max_llm_workers) as pool:
        futs = {
            pool.submit(_verify_stage2, c): (c, fp)
            for c, fp in eligible
        }
        for fut in as_completed(futs):
            c, fp = futs[fut]
            ver, tools_used, used_tag = fut.result()
            verified_pairs.append((c, fp, ver, tools_used, used_tag))

    if breaker.is_tripped:
        print(
            f"[CIRCUIT BREAKER] Primary verifier tripped ({breaker.last_error[:120]}); "
            f"routed to backup openrouter:{cfg.llm_verifier.backup_model}:{cfg.llm_verifier.backup_reasoning_effort}"
        )

    scored_matches: list[tuple[JobCandidate, DigestMatchItem, str, object, list[str], str]] = []
    for c, fp, ver, tools_used, used_tag in verified_pairs:
        if ver.true_verdict != "SKIP" and ver.adjusted_score >= cfg.filtering.min_score_threshold:  # type: ignore[attr-defined]
            item = DigestMatchItem(
                company=c.company,
                title=c.title,
                location=c.location,
                url=c.url,
                vertical=c.vertical,
                adjusted_score=ver.adjusted_score,  # type: ignore[attr-defined]
                yoe_requirement_read=ver.yoe_requirement_read,  # type: ignore[attr-defined]
                one_line_fit_reason=ver.one_line_fit_reason,  # type: ignore[attr-defined]
                tech_stack=c.matched_skills,
                false_positive_kos=ver.false_positive_kos,  # type: ignore[attr-defined]
            )
            scored_matches.append((c, item, fp, ver, tools_used, used_tag))
        else:
            skip_reason = ver.skip_justification or f"Score {ver.adjusted_score:.1f} < {cfg.filtering.min_score_threshold:.1f}"  # type: ignore[attr-defined]
            skips.append(
                DigestSkipItem(
                    company=c.company,
                    title=c.title,
                    adjusted_score=ver.adjusted_score,  # type: ignore[attr-defined]
                    skip_justification=skip_reason,
                )
            )
            log_entries.append(
                RunLogEntry(
                    run_id=run_id,
                    slot=args.slot,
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
                    verdict=ver.true_verdict,  # type: ignore[attr-defined]
                    adjusted_score=ver.adjusted_score,  # type: ignore[attr-defined]
                    false_positive_kos=ver.false_positive_kos,  # type: ignore[attr-defined]
                    hidden_kos=ver.hidden_kos,  # type: ignore[attr-defined]
                    agent_tools_used=tools_used,
                    skip_justification=skip_reason,
                    included_in_digest=False,
                )
            )

    scored_matches.sort(key=lambda tup: tup[1].adjusted_score, reverse=True)
    email_cap = cfg.filtering.max_per_email if cfg.filtering.enable_overflow_queue else slot_cap
    overflow_items: list[tuple[str, DigestMatchItem, str]] = []
    for idx, (c, item, fp, ver, tools_used, used_tag) in enumerate(scored_matches):
        included = idx < email_cap
        if included:
            matches.append(item)
        elif cfg.filtering.enable_overflow_queue:
            overflow_items.append((fp, item, ver.true_verdict))  # type: ignore[attr-defined]
        log_entries.append(
            RunLogEntry(
                run_id=run_id,
                slot=args.slot,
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
                verdict=ver.true_verdict,  # type: ignore[attr-defined]
                adjusted_score=ver.adjusted_score,  # type: ignore[attr-defined]
                false_positive_kos=ver.false_positive_kos,  # type: ignore[attr-defined]
                hidden_kos=ver.hidden_kos,  # type: ignore[attr-defined]
                agent_tools_used=tools_used,
                skip_justification="" if included else (
                    f"Queued in overflow (max_per_email={email_cap})"
                    if cfg.filtering.enable_overflow_queue
                    else f"Capped at slot_cap={slot_cap}"
                ),
                included_in_digest=included,
            )
        )

    if args.log_run and log_entries:
        RunLogger(args.log_path).append_many(log_entries)

    if not matches and not cfg.filtering.send_if_empty:
        if args.send_live and not args.dry_run:
            for entry in log_entries:
                store.record_seen_job(
                    fingerprint=entry.fingerprint,
                    url=entry.url,
                    company=entry.company,
                    title=entry.title,
                    adjusted_score=entry.adjusted_score,
                    verdict=entry.verdict,
                    sent_in_email=False,
                    sent_day_uk=day_uk,
                )
        print("[NO EMAIL] 0 matches and send_if_empty=false.")
        return 0

    # Stage 3 (fail-safe): extract application forms & draft consolidated prep doc
    prep_doc_url: str | None = None
    prep_doc_summary = ""
    run_prep = (cfg.application_prep.enabled or args.with_prep) and bool(matches)
    if run_prep:
        try:
            prep_context = load_prep_context(cfg.application_prep.prep_context_path)
            doc_title = f"{cfg.application_prep.doc_title_prefix}-{day_uk}"

            def _prep_one(m: DigestMatchItem) -> JobPrepResult:
                extracted = extract_application_form(m.url, timeout=cfg.application_prep.timeout_seconds)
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

            prep_results: list[JobPrepResult] = []
            prep_workers = min(6, max(1, len(matches)))
            with ThreadPoolExecutor(max_workers=prep_workers) as pool:
                order = {pool.submit(_prep_one, m): idx for idx, m in enumerate(matches)}
                indexed_results: list[tuple[int, JobPrepResult]] = []
                for fut in as_completed(order):
                    indexed_results.append((order[fut], fut.result()))
                indexed_results.sort(key=lambda pair: pair[0])
                prep_results = [r for _, r in indexed_results]

            actionable_count = sum(1 for r in prep_results if r.action != "SKIP_NO_SCREENING_QS")
            skipped_prep_count = len(prep_results) - actionable_count
            prep_doc_summary = f"{actionable_count} drafted, {skipped_prep_count} skipped"
            preview_md = write_prep_preview(doc_title, prep_results, args.prep_preview_out)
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
            print(f"[STAGE 3 PREP SKIPPED - FAIL-SAFE] {exc}")

    digest = render_apple_digest(
        recipient_name=cfg.recipient_name,
        slot_label="Morning" if args.slot == "morning" else "Evening",
        run_date_uk=now_uk.strftime("%d %b %Y, %H:%M UK"),
        min_score=cfg.filtering.min_score_threshold,
        daily_cap=cfg.filtering.daily_cap,
        sent_today_total=already_sent + len(matches),
        verticals=cfg.verticals.enabled_names(),
        matches=matches,
        skips=skips,
        critical_alerts=critical_alerts,
        routine_triaged_count=routine_count,
    )

    out_file = write_preview_html(digest, args.preview_out)
    print(f"Subject: {digest.subject}")
    print(
        f"Mode: {run_mode} | Verifier: {verifier_tag} | Matches: {len(matches)} (email cap: {email_cap}) | "
        f"Overflow queued: {len(overflow_items)} | Skips: {len(skips)} | Skipped Applied Cos: {skipped_applied_count}"
    )
    if crawl_errors:
        print(f"Board warnings ({len(crawl_errors)}): {'; '.join(crawl_errors[:4])}")
    print(f"HTML preview written to: {out_file.resolve()}")

    if args.send_live or args.send_test:
        try:
            gmail = GmailClient()
            msg_id = gmail.send_digest(sender=cfg.recipient_email, recipient=cfg.recipient_email, digest=digest)
            print(f"Email sent to {cfg.recipient_email} (Gmail message ID: {msg_id})")
        except GmailClientError as exc:
            print(f"[GMAIL SEND SKIPPED] {exc}")
            return 1

    # In live mode (--send-live without --dry-run), persist seen/sent jobs, spacing timestamp & overflow queue
    if args.send_live and not args.dry_run:
        store.record_digest_sent_at(datetime.now(timezone.utc))
        for entry in log_entries:
            store.record_seen_job(
                fingerprint=entry.fingerprint,
                url=entry.url,
                company=entry.company,
                title=entry.title,
                adjusted_score=entry.adjusted_score,
                verdict=entry.verdict,
                sent_in_email=entry.included_in_digest,
                sent_day_uk=day_uk,
            )
        for fp, item, verdict_str in overflow_items:
            store.enqueue_overflow_job(
                fp,
                {
                    "company": item.company,
                    "title": item.title,
                    "location": item.location,
                    "vertical": item.vertical,
                    "url": item.url,
                    "adjusted_score": item.adjusted_score,
                    "why_match": item.why_match,
                    "matched_skills": item.matched_skills,
                    "verdict": verdict_str,
                },
            )
        if overflow_items:
            print(
                f"[OVERFLOW] Queued {len(overflow_items)} additional match(es) "
                f"(next batch of up to {cfg.filtering.max_per_email} eligible after "
                f"{cfg.filtering.min_email_spacing_hours:.1f}h)."
            )
    log_event(
        "run_complete",
        "Pipeline run summary",
        run_id=run_id,
        mode=run_mode,
        verifier=verifier_tag,
        verifier_prompt=VERIFIER_PROMPT_TEMPLATE.tag,
        prep_prompt=PREP_PROMPT_TEMPLATE.tag,
        matches=len(matches),
        email_cap=email_cap,
        overflow_queued=len(overflow_items),
        skips=len(skips),
        skipped_applied=skipped_applied_count,
        board_warnings=len(crawl_errors),
        duration_ms=run_timer.elapsed_ms(),
    )
    return 0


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


def cmd_drain_overflow(args: argparse.Namespace) -> int:
    """Drain up to max_per_email queued overflow matches when min_email_spacing_hours has elapsed."""
    cfg, _ = _resolve_config(args.config)
    store = _open_state_store(cfg)
    now_uk = cfg.now_local()
    now_utc = datetime.now(timezone.utc)
    day_uk = now_uk.strftime("%Y-%m-%d")
    max_batch = cfg.filtering.max_per_email

    pending = store.list_pending_overflow(limit=max_batch * 3)
    if not pending:
        print("[OVERFLOW] Queue empty.")
        return 0

    # Drop any queued roles whose company was applied to since enqueueing
    eligible: list[dict] = []
    dropped_fps: list[str] = []
    for row in pending:
        company = str(row.get("company") or "")
        if company and store.is_company_applied(company):
            dropped_fps.append(str(row["fingerprint"]))
        else:
            eligible.append(row)

    if dropped_fps and args.send_live and not args.dry_run:
        store.mark_overflow_sent(dropped_fps, day_uk=day_uk)

    if not eligible:
        print(f"[OVERFLOW] Queue empty after filtering {len(dropped_fps)} applied-company role(s).")
        return 0

    # Enforce minimum spacing (default 2.0h) between emails
    last_sent = store.get_last_digest_sent_at()
    min_spacing = timedelta(hours=cfg.filtering.min_email_spacing_hours)
    if last_sent is not None and not args.force:
        elapsed = now_utc - last_sent
        if elapsed < min_spacing:
            remaining_mins = int((min_spacing - elapsed).total_seconds() // 60)
            print(
                f"[OVERFLOW DEFERRED] Last digest sent {elapsed.total_seconds() / 3600:.2f}h ago "
                f"(min spacing: {cfg.filtering.min_email_spacing_hours:.1f}h, ~{remaining_mins}m remaining). "
                f"{len(eligible)} role(s) waiting."
            )
            return 0

    # Pop up to max_per_email (10) — zero minimum, so even 1 queued role sends immediately once spaced
    batch = eligible[:max_batch]
    matches = [
        DigestMatchItem(
            company=str(r.get("company") or ""),
            title=str(r.get("title") or ""),
            location=str(r.get("location") or "United Kingdom"),
            vertical=str(r.get("vertical") or "ai_startup"),
            url=str(r.get("url") or ""),
            adjusted_score=float(r.get("adjusted_score") or 0.0),
            why_match=str(r.get("why_match") or ""),
            matched_skills=str(r.get("matched_skills") or ""),
        )
        for r in batch
    ]

    # Fail-safe Stage 3 prep doc for this overflow batch
    if (cfg.application_prep.enabled or args.with_prep) and matches:
        try:
            profile = load_candidate_profile(args.profile)
            prep_context = load_prep_context(cfg.application_prep.prep_context_path)
            breaker = FallbackCircuitBreaker(threshold=cfg.llm_verifier.backup_circuit_breaker_threshold)
            doc_title = f"{cfg.application_prep.doc_title_prefix}-{day_uk}-overflow-{now_uk.strftime('%H%M')}"

            def _prep_one(m: DigestMatchItem) -> JobPrepResult:
                extracted = extract_application_form(m.url, timeout=cfg.application_prep.timeout_seconds)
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
            write_prep_preview(doc_title, prep_results, args.prep_preview_out)
            if cfg.application_prep.create_google_doc and actionable > 0 and not args.dry_run:
                _, prep_url = create_consolidated_google_doc(
                    doc_title=doc_title,
                    results=prep_results,
                    token_path=cfg.application_prep.drive_token_path,
                )
                print(f"Stage 3 Overflow Google Doc created: {prep_url}")
        except Exception as exc:  # noqa: BLE001
            print(f"[STAGE 3 OVERFLOW PREP SKIPPED - FAIL-SAFE] {exc}")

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
    )
    write_preview_html(digest, args.preview_out)
    print(
        f"[OVERFLOW] Prepared batch of {len(matches)} role(s) "
        f"({len(eligible) - len(matches)} still queued after this batch)."
    )

    if args.send_live and not args.dry_run:
        try:
            gmail = GmailClient()
            msg_id = gmail.send_digest(sender=cfg.recipient_email, recipient=cfg.recipient_email, digest=digest)
            print(f"Overflow email sent to {cfg.recipient_email} (Gmail message ID: {msg_id})")
        except GmailClientError as exc:
            print(f"[GMAIL OVERFLOW SEND SKIPPED] {exc}")
            return 1

        sent_fps = [str(r["fingerprint"]) for r in batch]
        store.mark_overflow_sent(sent_fps, day_uk=day_uk)
        for r in batch:
            store.record_seen_job(
                str(r["fingerprint"]),
                str(r.get("url") or ""),
                str(r.get("company") or ""),
                str(r.get("title") or ""),
                float(r.get("adjusted_score") or 0.0),
                str(r.get("verdict") or "APPLY_PRIORITY"),
                True,
                day_uk,
            )
        store.record_digest_sent_at(now_utc)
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

    print(f"Stage 0 Triage ({'DRY-RUN' if args.dry_run else 'LIVE'}): {len(messages)} message(s) for query: {args.query}")
    for msg in messages:
        res = heuristic_classify_email(msg.message_id, msg.sender, msg.subject, msg.body_text or msg.snippet)
        act = decide_triage_action(res, cfg.gmail_triage)
        plan = gmail.apply_triage_action(act, dry_run=args.dry_run)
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
    for idx, url in enumerate(args.url):
        company = args.company[idx] if args.company and idx < len(args.company) else f"Role {idx + 1}"
        title = args.title[idx] if args.title and idx < len(args.title) else "Software Engineer"
        extracted = extract_application_form(url, timeout=cfg.application_prep.timeout_seconds)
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

    day_uk = cfg.now_local().date().isoformat()
    doc_title = args.doc_title or f"{cfg.application_prep.doc_title_prefix}-{day_uk}"
    preview = write_prep_preview(doc_title, results, args.preview_out)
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


def main() -> int:
    parser = argparse.ArgumentParser(prog="regekt", description="RegektAI Autonomous Job Hunter CLI")
    parser.add_argument("--config", default=None, help="Path to YAML config (defaults to config/local.yaml)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Run a digest cycle")
    p_run.add_argument("--slot", choices=["morning", "evening"], default="morning")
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

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
