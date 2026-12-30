"""Phase 1 test suite for RegektAI config, dedup store, fail-safe triage, verifier, and Apple HTML mailer."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from regektai.agent_verifier import execute_agent_tool
from regektai.config import FilteringConfig, GmailTriageConfig, LLMVerifierConfig, RegektConfig, ScheduleConfig, load_config
from regektai.crawler import (
    BoardTarget,
    load_board_registry,
    parse_ashby_payload,
    parse_greenhouse_payload,
    parse_hn_hiring_comments,
    parse_lever_payload,
    parse_personio_xml,
    parse_pinpoint_payload,
    parse_recruitee_payload,
    parse_remotive_payload,
    parse_smartrecruiters_payload,
    parse_teamtailor_rss,
    parse_workable_payload,
)
from regektai.firestore_store import FirestoreStateStore
from regektai.gmail_client import GmailClient
from regektai.mailer import DigestMatchItem, DigestSkipItem, build_mime_message, render_apple_digest
from regektai.profile import CandidateProfile
from regektai.runlog import RunLogEntry, RunLogger
from regektai.scorer import RawATSJob, is_uk_or_target_location, normalise_uk_location, score_raw_job
from regektai.store import SQLiteStateStore, make_job_fingerprint
from regektai.theme import EmailDesignTokens
from regektai.triage import EmailCategory, EmailTriageResult, decide_triage_action, heuristic_classify_email
from regektai.verifier import (
    FallbackCircuitBreaker,
    JDVerificationResult,
    JobCandidate,
    resolve_verifier_mode,
    verify_job_offline,
    verify_job_with_fallback,
)


def test_daily_cap_bounds_and_split() -> None:
    with pytest.raises(ValidationError):
        FilteringConfig(daily_cap=1)
    with pytest.raises(ValidationError):
        FilteringConfig(daily_cap=40)

    cfg = FilteringConfig(daily_cap=20, morning_split_ratio=0.5)
    assert cfg.compute_slot_cap("morning", already_sent_today=0) == 10
    # If morning only sent 6, evening absorbs carry-over up to 20 total
    assert cfg.compute_slot_cap("evening", already_sent_today=6) == 14
    assert cfg.compute_slot_cap("evening", already_sent_today=20) == 0


def test_schedule_active_days_and_resting_period() -> None:
    tz = ZoneInfo("Europe/London")
    sched = ScheduleConfig(active_days=["Mon", "Tue", "Wed", "Thu", "Fri"], rest_until=date(2026, 12, 28))

    # During resting period (Monday 21 Dec 2026) -> blocked
    allowed, reason = sched.is_run_allowed(datetime(2026, 12, 21, 5, 0, tzinfo=tz))
    assert not allowed
    assert "Resting period" in reason

    # After resting period on Tuesday 29 Dec 2026 -> allowed
    allowed, _ = sched.is_run_allowed(datetime(2026, 12, 29, 5, 0, tzinfo=tz))
    assert allowed

    # Saturday 2 Jan 2027 -> blocked by active_days
    allowed, reason = sched.is_run_allowed(datetime(2027, 1, 2, 5, 0, tzinfo=tz))
    assert not allowed
    assert "Sat" in reason


def test_sqlite_store_dedup_and_applied_exclusions(tmp_path) -> None:
    store = SQLiteStateStore(tmp_path / "test.db")
    store.mark_company_applied("Private Equity Insights Ltd", source="gmail")
    assert store.is_company_applied("Private Equity Insights")
    assert not store.is_company_applied("Completely New Startup")

    fp1 = make_job_fingerprint("Acme AI Ltd", "Product Engineer", "https://ashby.com/1")
    fp2 = make_job_fingerprint("Acme AI", "Product Engineer", "https://greenhouse.io/2")
    assert fp1 == fp2  # Cross-board duplicate detection!

    assert not store.is_job_seen(fp1, "https://ashby.com/1")
    store.record_seen_job(fp1, "https://ashby.com/1", "Acme AI", "Product Engineer", 78.0, "APPLY_PRIORITY", True, "2026-12-04")
    assert store.is_job_seen(fp2, "https://greenhouse.io/2")
    assert store.count_sent_on_day("2026-12-04") == 1


def test_failsafe_gmail_triage_never_marks_critical_or_low_conf_read() -> None:
    cfg = GmailTriageConfig(min_confidence_to_mark_read=0.85)
    assert cfg.modify_gmail is False

    # Routine confirmation -> label + mark read
    conf = heuristic_classify_email("m1", "Plain <no-reply@ashbyhq.com>", "Thanks for applying to Plain!", "We received your application.")
    act_conf = decide_triage_action(conf, cfg)
    assert act_conf.label_to_add == "Confirmation"
    assert act_conf.mark_as_read is True
    assert act_conf.star_message is False

    # Critical screening invite -> NEVER mark read + Star!
    scr = heuristic_classify_email("m2", "Sarah <sarah@startup.ai>", "Intro chat", "We'd love to schedule a call via Calendly.")
    act_scr = decide_triage_action(scr, cfg)
    assert act_scr.label_to_add == "Screening"
    assert act_scr.mark_as_read is False
    assert act_scr.star_message is True

    # Low-confidence confirmation -> fail-safe NEVER mark read!
    low_conf = EmailTriageResult(
        message_id="m3", company_name="UncertainCo", subject="Update",
        category=EmailCategory.CONFIRMATION, is_action_required=False, confidence=0.70,
    )
    act_low = decide_triage_action(low_conf, cfg)
    assert act_low.mark_as_read is False


    # Non-job email (e.g. Google Cloud DNS notice) -> completely untouched
    non_job = heuristic_classify_email(
        "m4", "Google Cloud <CloudPlatform-noreply@google.com>",
        "[Reminder] Cloud DNS is disabling full responses", "Update your DNS configuration.",
    )
    act_non_job = decide_triage_action(non_job, cfg)
    assert non_job.category == EmailCategory.NON_JOB
    assert act_non_job.label_to_add is None
    assert act_non_job.mark_as_read is False
    assert act_non_job.star_message is False

    # Teamtailor sender cleaning
    tt = heuristic_classify_email(
        "m5", "Ricky Patel - Blue Light Card <ricky.patel@bluelightcard.teamtailor-mail.com>",
        "We've received your application!", "",
    )
    assert tt.company_name == "Blue Light Card"
    assert tt.category == EmailCategory.CONFIRMATION


def test_offline_verifier_catches_false_and_hidden_kos() -> None:
    # False-positive KO override
    c_fp = JobCandidate(
        company="GoodAI", title="AI Product Engineer", location="London", url="https://a",
        vertical="ai_startup",
        jd_text="Strong computer science fundamentals and Python. Nice to have: Go or Rust.",
        raw_score=76.0, effective_score=35.0,
        regex_ko_flags="CS/STEM Degree; Mandatory Stack Missing",
        matched_skills="Python, GenAI/LLMs",
    )
    res_fp = verify_job_offline(c_fp)
    assert res_fp.true_verdict == "APPLY_PRIORITY"
    assert res_fp.adjusted_score >= 63.0
    assert len(res_fp.false_positive_kos) == 2

    # Hidden Oxbridge KO catch
    c_hid = JobCandidate(
        company="Agency", title="FDE", location="London", url="https://b",
        vertical="junior_ai",
        jd_text="Must have a 2.1 in STEM from an Oxbridge or Russell Group university.",
        raw_score=72.0, effective_score=72.0,
    )
    res_hid = verify_job_offline(c_hid)
    assert res_hid.true_verdict == "SKIP"
    assert res_hid.hidden_kos


def test_apple_html_digest_and_empty_state() -> None:
    d_full = render_apple_digest(
        slot_label="Morning",
        run_date_uk="04 Dec 2026, 05:00 UK",
        min_score=63.0,
        daily_cap=20,
        sent_today_total=1,
        verticals=["previous_job_parity", "junior_ai", "ai_startup"],
        matches=[
            DigestMatchItem(
                company="Blue Light Card", title="AI and Automation Engineer",
                location="London", url="https://example.com/blc", vertical="previous_job_parity",
                adjusted_score=85.0, yoe_requirement_read="No hard YoE gate",
                one_line_fit_reason="Exact n8n + RAG + pgvector match.",
                tech_stack="Python, n8n, RAG, PostgreSQL",
            )
        ],
        skips=[DigestSkipItem(company="Agency", title="FDE", adjusted_score=30.0, skip_justification="Oxbridge gate")],
        critical_alerts=[{"company_name": "Granola", "subject": "Founder intro call", "label_to_add": "Screening"}],
        routine_triaged_count=4,
    )
    assert d_full.subject == "I’ve matched new roles to your profile."
    assert "https://example.com/blc" in d_full.html_body
    assert "AI and Automation Engineer &ndash; Blue Light Card, London" in d_full.html_body
    assert "Python, n8n, RAG, PostgreSQL" in d_full.html_body
    assert "rgb(0, 112, 201)" in d_full.html_body
    assert "#2997ff" in d_full.html_body
    assert "prefers-color-scheme: dark" in d_full.html_body
    assert 'name="color-scheme" content="light dark"' in d_full.html_body
    assert "mso-hide:all" in d_full.html_body
    assert 'role="presentation"' in d_full.html_body
    assert 'rel="noopener noreferrer"' in d_full.html_body
    assert "word-break:break-word" in d_full.html_body
    assert "Skipped this run" not in d_full.html_body
    assert "Needs your attention" not in d_full.html_body
    mime = build_mime_message("me@example.com", "you@example.com", d_full)
    assert mime.get_content_type() == "multipart/related"
    parts = mime.get_payload()
    assert isinstance(parts, list) and len(parts) == 2
    assert parts[0].get_content_type() == "multipart/alternative"
    assert parts[1].get_content_type() == "image/jpeg"
    assert parts[1]["Content-ID"] == "<regektai-logo>"

    # Custom design tokens propagate cleanly into HTML
    custom_tokens = EmailDesignTokens(
        brand_name="CustomBrand",
        role_scope="Apple",
        container_width_px=640,
        link_colour="#0055cc",
        dark_link_colour="#5ac8fa",
    )
    d_custom = render_apple_digest(
        slot_label="Morning", run_date_uk="04 Dec 2026, 05:00 UK", min_score=63.0,
        daily_cap=20, sent_today_total=1, verticals=["previous_job_parity"],
        matches=[
            DigestMatchItem(
                company="Acme", title="AI Engineer", location="London",
                url="https://example.com/acme", vertical="previous_job_parity", adjusted_score=80.0,
            )
        ],
        skips=[],
        tokens=custom_tokens,
    )
    assert d_custom.subject == "I’ve matched Apple roles to your profile."
    assert "CustomBrand" in d_custom.html_body
    assert "width:640px" in d_custom.html_body
    assert "#0055cc" in d_custom.html_body
    assert "#5ac8fa" in d_custom.html_body

    # Empty state
    d_empty = render_apple_digest(
        slot_label="Evening", run_date_uk="04 Dec 2026, 19:00 UK", min_score=63.0,
        daily_cap=20, sent_today_total=0, verticals=["previous_job_parity"], matches=[], skips=[],
    )
    assert "No new roles matched" in d_empty.subject
    assert "No new roles matched your criteria" in d_empty.html_body


def test_example_config_loads_cleanly() -> None:
    cfg = load_config("config/regektai.example.yaml")
    assert cfg.filtering.min_score_threshold == 70.0
    assert cfg.llm_verifier.max_llm_candidates_per_run == 500
    assert 1 < cfg.filtering.daily_cap < 40


def test_gmail_client_triage_dry_run_payload() -> None:
    cfg = GmailTriageConfig(min_confidence_to_mark_read=0.85)
    client = GmailClient()

    scr = heuristic_classify_email("m99", "Recruiter <r@ai.co>", "Intro call", "Let's schedule a call via Calendly")
    act = decide_triage_action(scr, cfg)
    plan = client.apply_triage_action(act, dry_run=True)
    assert plan["dry_run"] is True
    assert "STARRED" in plan["addLabelIds"]
    assert "UNREAD" not in plan["removeLabelIds"]


def test_ats_parsers_and_uk_location_filter() -> None:
    b_ashby = BoardTarget(company="Acme", ats="ashby", slug="acme", vertical="ai_startup")
    ashby_jobs = parse_ashby_payload(
        b_ashby,
        {"jobs": [{"title": "AI Engineer", "location": "London, UK", "jobUrl": "https://a/1", "descriptionHtml": "<p>Python &amp; RAG</p>"}]},
    )
    assert len(ashby_jobs) == 1
    assert ashby_jobs[0].jd_text == "Python & RAG"

    b_gh = BoardTarget(company="Beta", ats="greenhouse", slug="beta", vertical="junior_ai")
    gh_jobs = parse_greenhouse_payload(
        b_gh,
        {"jobs": [{"title": "Software Engineer", "location": {"name": "Bristol, UK"}, "absolute_url": "https://g/1", "content": "<p>TypeScript</p>"}]},
    )
    assert len(gh_jobs) == 1
    assert gh_jobs[0].location == "Bristol, UK"

    b_lev = BoardTarget(company="Gamma", ats="lever", slug="gamma", vertical="previous_job_parity")
    lev_jobs = parse_lever_payload(
        b_lev,
        [{"text": "Automation Engineer", "categories": {"location": "London"}, "hostedUrl": "https://l/1", "description": "<p>n8n</p>"}],
    )
    assert len(lev_jobs) == 1
    assert "n8n" in lev_jobs[0].jd_text

    b_wk = BoardTarget(company="Kroo", ats="workable", slug="kroo", vertical="junior_ai")
    wk_jobs = parse_workable_payload(
        b_wk,
        [
            {
                "title": "AI Platform Engineer",
                "shortcode": "ABC123",
                "remote": True,
                "locations": [{"city": "London", "region": "England", "country": "United Kingdom"}],
            }
        ],
        details_by_shortcode={
            "ABC123": {"description": "<p>Build LLM agents</p>", "requirements": "<p>Python</p>"}
        },
    )
    assert len(wk_jobs) == 1
    assert wk_jobs[0].url == "https://apply.workable.com/kroo/j/ABC123/"
    assert "London" in wk_jobs[0].location and "Remote" in wk_jobs[0].location
    assert "Build LLM agents" in wk_jobs[0].jd_text and "Python" in wk_jobs[0].jd_text

    b_pp = BoardTarget(company="Lendable", ats="pinpoint", slug="lendable", vertical="junior_ai")
    pp_jobs = parse_pinpoint_payload(
        b_pp,
        {
            "data": [
                {
                    "title": "Software Engineer",
                    "url": "https://lendable.pinpointhq.com/en/postings/1",
                    "location": {"name": "London", "city": "London"},
                    "workplace_type": "remote",
                    "description": "<p>FastAPI &amp; Python</p>",
                    "skills_knowledge_expertise": "<li>AWS</li>",
                }
            ]
        },
    )
    assert len(pp_jobs) == 1
    assert pp_jobs[0].ats_source == "pinpoint"
    assert "London" in pp_jobs[0].location and "Remote" in pp_jobs[0].location
    assert "FastAPI & Python" in pp_jobs[0].jd_text

    b_sr = BoardTarget(company="Wise", ats="smartrecruiters", slug="Wise", vertical="junior_ai")
    sr_jobs = parse_smartrecruiters_payload(
        b_sr,
        [
            {
                "id": "999",
                "name": "Product Engineer",
                "location": {"city": "London", "country": "gb", "hybrid": True, "fullLocation": "London, , United Kingdom"},
            }
        ],
        details_by_id={
            "999": {
                "postingUrl": "https://jobs.smartrecruiters.com/Wise/999-product-engineer",
                "jobAd": {"sections": {"jobDescription": {"text": "<p>Payments API</p>"}, "qualifications": {"text": "<p>TypeScript</p>"}}},
            }
        },
    )
    assert len(sr_jobs) == 1
    assert sr_jobs[0].location == "London, United Kingdom (Hybrid)"
    assert "Payments API" in sr_jobs[0].jd_text and "TypeScript" in sr_jobs[0].jd_text

    b_tt = BoardTarget(company="Voi", ats="teamtailor", slug="careers.voi.com", vertical="junior_ai")
    tt_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:tt="https://teamtailor.com/locations">
      <channel>
        <item>
          <title>AI Engineer</title>
          <link>https://careers.voi.com/jobs/123-ai-engineer</link>
          <description><![CDATA[<p>Build ML pipelines</p>]]></description>
          <remoteStatus>fully</remoteStatus>
          <tt:locations>
            <tt:location><tt:city>London</tt:city><tt:country>United Kingdom</tt:country></tt:location>
          </tt:locations>
        </item>
      </channel>
    </rss>"""
    tt_jobs = parse_teamtailor_rss(b_tt, tt_xml)
    assert len(tt_jobs) == 1
    assert tt_jobs[0].ats_source == "teamtailor"
    assert "London, United Kingdom" in tt_jobs[0].location and "Remote" in tt_jobs[0].location
    assert "Build ML pipelines" in tt_jobs[0].jd_text

    registry = load_board_registry("config/boards.yaml")
    assert len(registry) >= 185
    ats_types = {b.ats for b in registry}
    assert ats_types == {
        "ashby",
        "greenhouse",
        "lever",
        "workable",
        "pinpoint",
        "smartrecruiters",
        "teamtailor",
        "recruitee",
        "personio",
        "rippling",
        "bamboohr",
        "workday",
        "breezy",
        "gem",
        "polymer",
        "hn_hiring",
        "remotive",
        "web_search_direct",
        "google_jobs",
        "google_careers",
        "amazon_jobs",
        "apple_jobs",
        "netflix_jobs",
        "sitemap_careers",
    }

    b_rec = BoardTarget(company="Bunq", ats="recruitee", slug="bunq", vertical="junior_ai")
    rec_jobs = parse_recruitee_payload(
        b_rec,
        {"offers": [{"title": "Backend Engineer", "careers_url": "https://r/1", "location": "Europe", "remote": True, "description": "<p>Python</p>"}]},
    )
    assert len(rec_jobs) == 1
    assert rec_jobs[0].location == "Europe (Remote)"

    b_per = BoardTarget(company="Merantix", ats="personio", slug="merantix", vertical="ai_startup")
    per_xml = """<workzag-jobs><position><id>42</id><name>AI Engineer</name><office>Remote - EMEA</office>
    <jobDescriptions><jobDescription><name>Role</name><value>&lt;p&gt;LLMs&lt;/p&gt;</value></jobDescription></jobDescriptions>
    </position></workzag-jobs>"""
    per_jobs = parse_personio_xml(b_per, per_xml)
    assert len(per_jobs) == 1
    assert per_jobs[0].url == "https://merantix.jobs.personio.de/job/42"
    assert "LLMs" in per_jobs[0].jd_text

    b_hn = BoardTarget(company="HN Who is Hiring", ats="hn_hiring", slug="whoishiring", vertical="ai_startup")
    hn_jobs = parse_hn_hiring_comments(
        b_hn,
        [
            {"objectID": "101", "parent_id": 500, "comment_text": "Acme AI | Founding Engineer | London / EMEA Remote | Full-time<p>Python &amp; TypeScript</p>"},
            {"objectID": "102", "parent_id": 101, "comment_text": "Nice company, applied!"},
        ],
        story_id=500,
    )
    assert len(hn_jobs) == 1
    assert hn_jobs[0].company == "Acme AI"
    assert "EMEA Remote" in hn_jobs[0].location

    b_rm = BoardTarget(company="Remotive", ats="remotive", slug="software-dev", vertical="previous_job_parity")
    rm_jobs = parse_remotive_payload(
        b_rm,
        {"jobs": [{"title": "Full-Stack AI Engineer", "company_name": "Nova", "url": "https://rm/1", "candidate_required_location": "Europe", "description": "<p>React</p>"}]},
    )
    assert len(rm_jobs) == 1
    assert rm_jobs[0].location == "Europe (Remote)"

    # Regional Remote matching (both word orders) without letting in non-UK on-site Europe/EMEA
    strict_locs = ["London", "Bristol", "Cambridge", "UK Remote", "EMEA Remote", "Europe Remote", "United Kingdom Remote"]
    assert is_uk_or_target_location("EMEA Remote", strict_locs)
    assert is_uk_or_target_location("Remote - EMEA", strict_locs)
    assert is_uk_or_target_location("Remote (Europe)", strict_locs)
    assert is_uk_or_target_location("United Kingdom Remote", strict_locs)
    assert not is_uk_or_target_location("Europe", strict_locs)
    assert not is_uk_or_target_location("EMEA", strict_locs)
    assert normalise_uk_location("Remote - EMEA, GMT+0 to GMT+2, flexible hours across region") == "EMEA Remote"
    assert normalise_uk_location("Remote - Europe, GMT+0 to GMT+2, flexible hours across region") == "Europe Remote"

    assert is_uk_or_target_location("London, UK", ["london", "remote"])
    assert not is_uk_or_target_location("San Francisco, CA (Remote - US)", ["london", "remote"])
    assert not is_uk_or_target_location("San Francisco, CA / Remote", ["london", "remote"])
    assert not is_uk_or_target_location("SF / NYC", ["london", "remote"])
    assert not is_uk_or_target_location("Republic of Ireland (Remote)", ["london", "remote"])
    assert not is_uk_or_target_location("Germany (Remote)", ["london", "remote"])
    assert (
        normalise_uk_location(
            "United Kingdom, Dublin, Spain, United States, New York, Sofia, Germany, Poland, Boston"
        )
        == "United Kingdom"
    )
    assert (
        normalise_uk_location("United Kingdom, Ireland, London, Madrid, Amsterdam, Remote")
        == "London / Remote"
    )


def test_rubric_scorer_and_run_logger(tmp_path) -> None:
    profile = CandidateProfile()
    raw = RawATSJob(
        company="GoodStartup",
        title="AI & Automation Engineer",
        location="London / Remote",
        url="https://example.com/1",
        vertical="previous_job_parity",
        ats_source="ashby",
        jd_text="Build Python, TypeScript, React, n8n workflows, RAG with PostgreSQL and FastAPI REST APIs.",
    )
    cand = score_raw_job(raw, profile)
    assert cand.raw_score >= 75.0
    assert cand.effective_score == cand.raw_score
    assert "Python" in cand.matched_skills
    assert "n8n" in cand.matched_skills

    log_file = tmp_path / "runs.jsonl"
    logger = RunLogger(log_file)
    logger.append(
        RunLogEntry(
            run_id="r1", slot="morning", mode="dry_run_live_crawl", fingerprint="fp1",
            company=cand.company, title=cand.title, location=cand.location, vertical=cand.vertical,
            url=cand.url, raw_score=cand.raw_score, effective_score=cand.effective_score,
            regex_ko_flags=cand.regex_ko_flags, matched_skills=cand.matched_skills,
            verifier_mode="offline", verdict="APPLY_PRIORITY", adjusted_score=cand.effective_score,
            included_in_digest=True,
        )
    )
    lines = log_file.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    assert "GoodStartup" in lines[0]


def test_openai_luna_verifier_mode_resolution(monkeypatch) -> None:
    cfg_low = LLMVerifierConfig(provider="openai", model="gpt-6-luna", reasoning_effort="low")
    cfg_med = LLMVerifierConfig(provider="openai", model="gpt-6-luna", reasoning_effort="medium")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert resolve_verifier_mode(cfg_low) == ("offline", None)

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-placeholder")
    assert resolve_verifier_mode(cfg_low) == ("openrouter", None)

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-placeholder")
    assert resolve_verifier_mode(cfg_low) == ("openai", None)
    assert resolve_verifier_mode(cfg_med) == ("openai", None)
    assert cfg_low.reasoning_effort == "low"
    assert cfg_med.reasoning_effort == "medium"


def test_stage2b_agent_tools(tmp_path) -> None:
    cv_file = tmp_path / "cv.txt"
    cv_file.write_text("1.5 years commercial Python & n8n experience.", encoding="utf-8")
    profile = CandidateProfile(cv_path=str(cv_file))
    store = SQLiteStateStore(tmp_path / "state.db")
    store.mark_company_applied("AlreadyAppliedCo", source="test")
    cand = JobCandidate(
        company="AlreadyAppliedCo",
        title="AI Engineer",
        location="London",
        url="https://example.com/1",
        vertical="ai_startup",
        jd_text="Line 1: Fun team.\nLine 2: Requires 5+ years of experience in Go.\nLine 3: London hybrid.",
        raw_score=75.0,
        effective_score=75.0,
    )

    jd_hit = execute_agent_tool("search_full_jd", '{"keywords": "years, london"}', candidate=cand, profile=profile, store=store)
    assert "5+ years" in jd_hit
    cv_hit = execute_agent_tool("read_candidate_cv", "{}", candidate=cand, profile=profile, store=store)
    assert "1.5 years" in cv_hit
    hist_hit = execute_agent_tool("check_company_history", '{"company": "AlreadyAppliedCo"}', candidate=cand, profile=profile, store=store)
    assert "already_applied=True" in hist_hit


def test_firestore_state_store_adapter_and_cv_env(monkeypatch) -> None:
    class _FakeSnap:
        def __init__(self, data: dict | None):
            self._data = data
            self.exists = data is not None

    class _FakeQuery:
        def __init__(self, docs: dict[str, dict], filters: list[tuple[str, object]]):
            self._docs = docs
            self._filters = filters

        def where(self, field: str, _op: str, value: object) -> "_FakeQuery":
            return _FakeQuery(self._docs, [*self._filters, (field, value)])

        def limit(self, _n: int) -> "_FakeQuery":
            return self

        def stream(self):
            for data in self._docs.values():
                if all(data.get(f) == v for f, v in self._filters):
                    yield _FakeSnap(data)

    class _FakeDocRef:
        def __init__(self, docs: dict[str, dict], doc_id: str):
            self._docs = docs
            self._doc_id = doc_id

        def get(self) -> _FakeSnap:
            return _FakeSnap(self._docs.get(self._doc_id))

        def set(self, data: dict, merge: bool = False) -> None:
            if merge and self._doc_id in self._docs:
                self._docs[self._doc_id].update(data)
            else:
                self._docs[self._doc_id] = dict(data)

    class _FakeCollection:
        def __init__(self):
            self._docs: dict[str, dict] = {}

        def document(self, doc_id: str) -> _FakeDocRef:
            return _FakeDocRef(self._docs, doc_id)

        def where(self, field: str, op: str, value: object) -> _FakeQuery:
            return _FakeQuery(self._docs, [(field, value)])

    class _FakeFirestore:
        def __init__(self):
            self._cols: dict[str, _FakeCollection] = {}

        def collection(self, name: str) -> _FakeCollection:
            return self._cols.setdefault(name, _FakeCollection())

    fs_store = FirestoreStateStore(client=_FakeFirestore(), collection_prefix="regektai")
    fs_store.mark_company_applied("Sierra Ltd", source="gmail")
    assert fs_store.is_company_applied("Sierra")
    assert not fs_store.is_company_applied("Decagon")

    fp = make_job_fingerprint("Decagon", "SWE", "https://jobs.ashbyhq.com/decagon/1")
    assert not fs_store.is_job_seen(fp, "https://jobs.ashbyhq.com/decagon/1")
    fs_store.record_seen_job(fp, "https://jobs.ashbyhq.com/decagon/1", "Decagon", "SWE", 82.0, "APPLY_PRIORITY", True, "2026-12-04")
    assert fs_store.is_job_seen(fp, "https://jobs.ashbyhq.com/decagon/1")
    assert fs_store.count_sent_on_day("2026-12-04") == 1

    # Verify REGEKTAI_CV_TEXT secret env var takes precedence in Cloud Run
    monkeypatch.setenv("REGEKTAI_CV_TEXT", "Secret Manager CV: 1.5 yrs GenAI & n8n.")
    profile = CandidateProfile(cv_path="nonexistent.txt")
    cand = JobCandidate(
        company="Decagon", title="SWE", location="London", url="https://a",
        vertical="ai_startup", jd_text="Python", raw_score=75.0, effective_score=75.0,
    )
    cv_out = execute_agent_tool("read_candidate_cv", "{}", candidate=cand, profile=profile, store=fs_store)
    assert "Secret Manager CV" in cv_out


def test_circuit_breaker_failover_to_openrouter_backup(monkeypatch) -> None:
    """Verify primary failure trips circuit breaker to OpenRouter muse-ember:low, bypassing primary on subsequent JDs."""
    from regektai import verifier as ver_mod

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-openai")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-openrouter")

    cfg = RegektConfig().llm_verifier
    assert cfg.model == "gpt-6-luna"
    assert cfg.reasoning_effort == "low"
    assert cfg.backup_provider == "openrouter"
    assert cfg.backup_model == "meta/muse-ember"
    assert cfg.backup_reasoning_effort == "low"

    cand = JobCandidate(
        company="Northstar AI",
        title="AI Engineer",
        location="London, UK",
        url="https://example.com/1",
        vertical="ai_startup",
        jd_text="Python, TypeScript, LLMs, 1-3 years experience.",
        raw_score=88.0,
        effective_score=88.0,
    )
    fake_backup_res = JDVerificationResult(
        true_verdict="APPLY_PRIORITY",
        adjusted_score=86.0,
        yoe_requirement_read="1-3 years",
        one_line_fit_reason="Strong AI/Python match.",
        confidence=0.95,
    )

    primary_calls = 0
    backup_calls = 0

    def _boom(*args, **kwargs):
        nonlocal primary_calls
        primary_calls += 1
        raise RuntimeError("429 Rate limit reached")

    def _backup(*args, **kwargs):
        nonlocal backup_calls
        backup_calls += 1
        return fake_backup_res

    monkeypatch.setattr(ver_mod, "verify_job_with_gemini", _boom)
    monkeypatch.setattr(ver_mod, "_verify_job_with_openrouter", _backup)

    breaker = FallbackCircuitBreaker(threshold=2)
    r1, tag1 = verify_job_with_fallback(cand, cfg, breaker=breaker)
    assert tag1 == "openrouter:meta/muse-ember:low"
    assert r1.adjusted_score == 86.0
    assert not breaker.is_tripped

    r2, tag2 = verify_job_with_fallback(cand, cfg, breaker=breaker)
    assert tag2 == "openrouter:meta/muse-ember:low"
    assert breaker.is_tripped

    # 3rd call must bypass primary completely because circuit breaker is tripped
    r3, tag3 = verify_job_with_fallback(cand, cfg, breaker=breaker)
    assert tag3 == "openrouter:meta/muse-ember:low"
    assert primary_calls == 2
    assert backup_calls == 3


def test_dashboard_api_metrics_endpoint(monkeypatch) -> None:
    """Verify read-only FastAPI /api/metrics returns dynamic config, rubric, vertical, and FX telemetry."""
    from fastapi.testclient import TestClient
    from regektai.dashboard_api import app

    monkeypatch.setenv("REGEKTAI_FX_USD_GBP", "0.78")
    client = TestClient(app)

    h = client.get("/api/health")
    assert h.status_code == 200
    assert h.json()["status"] == "ok"

    resp = client.get("/api/metrics", headers={"Accept-Encoding": "gzip"})
    assert resp.status_code == 200
    assert resp.headers.get("content-encoding") == "gzip"
    assert "stale-while-revalidate" in resp.headers.get("cache-control", "")
    data = resp.json()
    assert data["fx_usd_to_gbp"] == 0.78
    assert data["total_boards"] >= 185
    assert data["total_connectors"] == 24
    assert len(data["verticals"]) == 3
    assert sum(r["weight"] for r in data["rubric_weights"]) == 100.0
    assert len(data["ko_penalties"]) >= 4


def test_dashboard_api_swr_and_boards_cache(monkeypatch, tmp_path) -> None:
    """Verify stale-while-revalidate serves stale metrics immediately and boards cache reuses parsed YAML."""
    import time
    from regektai import dashboard_api

    # 1. Verify mtime-keyed boards cache avoids reparsing unchanged file
    boards_file = tmp_path / "boards.yaml"
    boards_file.write_text(
        "boards:\n  - company: TestCo\n    ats: ashby\n    slug: testco\n    vertical: ai_startup\n",
        encoding="utf-8",
    )
    parse_calls = 0
    real_loader = dashboard_api.load_board_registry

    def _counting_loader(path):
        nonlocal parse_calls
        parse_calls += 1
        return real_loader(path)

    monkeypatch.setattr(dashboard_api, "load_board_registry", _counting_loader)
    dashboard_api._BOARDS_CACHE.clear()
    b1 = dashboard_api._load_boards_cached(boards_file)
    b2 = dashboard_api._load_boards_cached(boards_file)
    assert len(b1) == 1 and b1 is b2
    assert parse_calls == 1

    # 1b. Verify pre-compiled boards.json fast path bypasses PyYAML completely
    import json
    boards_json = tmp_path / "boards.json"
    boards_json.write_text(
        json.dumps({"boards": [{"company": "FastCo", "ats": "greenhouse", "slug": "fastco", "vertical": "ai_startup"}]}),
        encoding="utf-8",
    )
    dashboard_api._BOARDS_CACHE.clear()
    b3 = dashboard_api._load_boards_cached(boards_file)
    assert len(b3) == 1 and b3[0].company == "FastCo"
    assert parse_calls == 1

    # 2. Verify SWR returns stale cached response immediately without blocking on refresh
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("REGEKTAI_DASHBOARD_OFFLINE", "1")
    monkeypatch.setenv("REGEKTAI_FX_USD_GBP", "0.78")
    stale_resp = dashboard_api.build_dashboard_metrics()
    monkeypatch.setitem(dashboard_api._METRICS_CACHE, "response", stale_resp)
    monkeypatch.setitem(dashboard_api._METRICS_CACHE, "fetched_at", time.monotonic() - 999.0)

    refresh_triggered = {"called": False}

    def _fake_bg_refresh():
        import threading
        refresh_triggered["called"] = True
        ev = threading.Event()
        ev.set()
        return ev

    monkeypatch.setattr(dashboard_api, "_trigger_background_refresh", _fake_bg_refresh)
    got = dashboard_api._get_cached_metrics()
    assert got is stale_resp
    assert refresh_triggered["called"] is True


def test_rippling_bamboohr_and_lever_eu_parsers() -> None:
    from unittest.mock import patch
    from regektai.crawler import fetch_board_jobs, parse_bamboohr_payload, parse_rippling_payload

    b_rip = BoardTarget(company="Rippling", ats="rippling", slug="rippling", vertical="ai_startup")
    rip_jobs = parse_rippling_payload(
        b_rip,
        [
            {
                "uuid": "u-1",
                "name": "AI Software Engineer",
                "url": "https://ats.rippling.com/rippling/jobs/u-1",
                "workLocation": {"label": "London, United Kingdom"},
            }
        ],
        details={"u-1": {"description": {"role": "<p>Build Python and TypeScript AI systems.</p>"}}},
    )
    assert len(rip_jobs) == 1
    assert rip_jobs[0].ats_source == "rippling"
    assert "Python" in rip_jobs[0].jd_text

    b_bam = BoardTarget(company="Cuvva", ats="bamboohr", slug="cuvva", vertical="junior_ai")
    bam_jobs = parse_bamboohr_payload(
        b_bam,
        [
            {
                "id": "74",
                "jobOpeningName": "Software Engineer",
                "location": {"city": "Farringdon", "state": "Greater London"},
                "isRemote": True,
            }
        ],
        details={
            "74": {
                "result": {
                    "jobOpening": {
                        "jobOpeningShareUrl": "https://cuvva.bamboohr.com/careers/74",
                        "description": "<p>Python FastAPI backend</p>",
                    }
                }
            }
        },
    )
    assert len(bam_jobs) == 1
    assert bam_jobs[0].ats_source == "bamboohr"
    assert "Greater London" in bam_jobs[0].location
    assert "(Remote)" in bam_jobs[0].location

    b_leu = BoardTarget(company="Opencast", ats="lever", slug="eu:opencast", vertical="previous_job_parity")
    seen_urls: list[str] = []

    def fake_fetch(url: str, timeout: float = 12.0):
        seen_urls.append(url)
        return []

    with patch("regektai.crawler._fetch_json", side_effect=fake_fetch):
        fetch_board_jobs(b_leu)
    assert seen_urls == ["https://api.eu.lever.co/v0/postings/opencast?mode=json"]
