"""Unit tests for P1: parse_utc_datetime, connector posted_at, sitemap <lastmod> sort, surface_score, and age badges."""

from __future__ import annotations

import argparse
import json
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from regektai.cli import cmd_drain_overflow, cmd_run
from regektai.config import RegektConfig, save_config
from regektai.crawler import (
    BoardTarget,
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
from regektai.google_jobs import search_google_jobs
from regektai.mailer import DigestMatchItem, render_apple_digest
from regektai.models import (
    FRESHNESS_HALF_LIFE_DAYS,
    FRESHNESS_MAX_BONUS,
    OverflowJobPayload,
    RawATSJob,
    compute_surface_score,
    format_posted_age,
    parse_utc_datetime,
)
from regektai.scorer import compute_surface_score as scorer_compute_surface_score
from regektai.self_hosted import (
    parse_amazon_jobs_payload,
    parse_google_careers_html,
    parse_netflix_jobs_payload,
)
from regektai.sitemap_careers import (
    MAX_ROLE_PAGES_PER_DOMAIN,
    fetch_sitemap_careers_jobs,
    parse_career_page_html,
    parse_sitemap_entries,
    parse_sitemap_urls,
)
from regektai.store import SQLiteStateStore
from regektai.verifier import JDVerificationResult


def _make_cfg(tmp_path: Path) -> tuple[Path, SQLiteStateStore]:
    db_path = tmp_path / "state.db"
    cfg_path = tmp_path / "cfg.yaml"
    cfg = RegektConfig(recipient_name="Aaron", recipient_email="test@example.com")
    cfg.storage.backend = "sqlite"
    cfg.storage.sqlite_path = str(db_path)
    cfg.filtering.max_per_email = 10
    cfg.filtering.min_email_spacing_hours = 2.0
    cfg.filtering.enable_overflow_queue = True
    cfg.filtering.min_score_threshold = 70.0
    cfg.application_prep.enabled = False
    cfg.gmail_triage.enabled = False
    cfg.llm_verifier.provider = "offline"
    cfg.llm_verifier.enable_agent_audit = False
    save_config(cfg, cfg_path)
    return cfg_path, SQLiteStateStore(db_path)


def _run_args(cfg_path: Path, tmp_path: Path) -> argparse.Namespace:
    return argparse.Namespace(
        config=str(cfg_path),
        slot="morning",
        dry_run=False,
        offline=True,
        provider="offline",
        model=None,
        reasoning_effort=None,
        no_agent_audit=True,
        live_crawl=True,
        boards="config/boards.yaml",
        profile="config/candidate_profile.example.yaml",
        log_run=True,
        log_path=str(tmp_path / "runs.jsonl"),
        empty=False,
        force=True,
        send_test=False,
        send_live=True,
        with_prep=False,
        create_prep_doc=False,
        prep_preview_out=str(tmp_path / "prep.md"),
        preview_out=str(tmp_path / "digest.html"),
    )


def _drain_args(cfg_path: Path, tmp_path: Path) -> argparse.Namespace:
    return argparse.Namespace(
        config=str(cfg_path),
        dry_run=False,
        send_live=True,
        with_prep=False,
        force=False,
        profile=None,
        prep_preview_out=str(tmp_path / "prep_overflow.md"),
        preview_out=str(tmp_path / "digest_overflow.html"),
    )


def test_parse_utc_datetime_edge_cases() -> None:
    now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)

    # Null, empty, booleans, invalid numbers, and malformed values return None cleanly
    for bad in (
        None,
        "",
        "   ",
        True,
        False,
        0,
        -100,
        float("nan"),
        float("inf"),
        float("-inf"),
        {},
        [],
        "not-a-date",
        "2026",
        "2026-02-30",
        "2026-13-45T00:00:00Z",
        "999999999999999999",
    ):
        assert parse_utc_datetime(bad, now_utc=now) is None

    # datetime and date instances normalize to tz-aware UTC
    naive_dt = datetime(2026, 12, 10, 9, 15, 0)
    assert parse_utc_datetime(naive_dt) == datetime(2026, 12, 10, 9, 15, 0, tzinfo=timezone.utc)
    offset_dt = datetime(2026, 12, 10, 11, 15, 0, tzinfo=timezone(timedelta(hours=2)))
    assert parse_utc_datetime(offset_dt) == datetime(2026, 12, 10, 9, 15, 0, tzinfo=timezone.utc)
    assert parse_utc_datetime(date(2026, 12, 10)) == datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc)

    # Naive and tz-aware ISO-8601 + XML date/timestamp strings
    expected_iso = datetime(2026, 12, 10, 14, 30, 0, tzinfo=timezone.utc)
    for raw_iso in (
        "2026-12-10T14:30:00",
        "2026-12-10T14:30:00Z",
        "2026-12-10t14:30:00z",
        "2026-12-10T16:30:00+02:00",
        "2026-12-10T16:30:00+0200",
        "2026-12-10 14:30:00",
        "2026-12-10 14:30:00 UTC",
    ):
        parsed = parse_utc_datetime(raw_iso)
        assert parsed == expected_iso
        assert parsed is not None and parsed.tzinfo == timezone.utc

    assert parse_utc_datetime("2026-12-10") == datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc)
    assert parse_utc_datetime("2026-12-10Z") == datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc)
    assert parse_utc_datetime("2026-12-10+02:00") == datetime(2026, 12, 9, 22, 0, 0, tzinfo=timezone.utc)
    assert parse_utc_datetime("2026-12-10T14:30:00.123456789Z") == datetime(
        2026, 12, 10, 14, 30, 0, 123456, tzinfo=timezone.utc
    )

    # Epoch seconds and milliseconds (int, float, numeric str)
    expected_epoch = datetime(2023, 11, 14, 22, 13, 20, tzinfo=timezone.utc)
    for raw_epoch in (1700000000, 1700000000000, "1700000000", "1700000000000"):
        assert parse_utc_datetime(raw_epoch) == expected_epoch
    assert parse_utc_datetime(1700000000.5) == datetime(2023, 11, 14, 22, 13, 20, 500000, tzinfo=timezone.utc)

    # RFC-2822 RSS dates (Teamtailor <pubDate>)
    expected_rss = datetime(2026, 12, 10, 9, 30, 0, tzinfo=timezone.utc)
    assert parse_utc_datetime("Thu, 10 Dec 2026 09:30:00 +0000") == expected_rss
    assert parse_utc_datetime("Thu, 10 Dec 2026 11:30:00 +0200") == expected_rss
    assert parse_utc_datetime("Thu, 10 Dec 2026 09:30:00 -0000") == expected_rss

    # Human month-name dates (Amazon posted_date)
    expected_day = datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc)
    assert parse_utc_datetime("December 10, 2026") == expected_day
    assert parse_utc_datetime("Dec 10, 2026") == expected_day
    assert parse_utc_datetime("10 Dec 2026") == expected_day

    # Relative time strings (Google Jobs & Amazon updated_time)
    assert parse_utc_datetime("2 days ago", now_utc=now) == now - timedelta(days=2)
    assert parse_utc_datetime("5 hours ago", now_utc=now) == now - timedelta(hours=5)
    assert parse_utc_datetime("30+ days ago", now_utc=now) == now - timedelta(days=30)
    assert parse_utc_datetime("about 3 hours ago", now_utc=now) == now - timedelta(hours=3)
    assert parse_utc_datetime("Posted 2 days ago", now_utc=now) == now - timedelta(days=2)
    assert parse_utc_datetime("an hour ago", now_utc=now) == now - timedelta(hours=1)
    assert parse_utc_datetime("yesterday", now_utc=now) == now - timedelta(days=1)
    assert parse_utc_datetime("just now", now_utc=now) == now


def test_compute_surface_score_invariants_bounds_and_clamping() -> None:
    assert scorer_compute_surface_score is compute_surface_score
    now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
    base = 80.0

    # Missing posted_at receives exact +0.0
    assert compute_surface_score(base, None, now) == base

    # Brand new posting receives full +6.0
    at_zero = compute_surface_score(base, now, now)
    assert at_zero == pytest.approx(base + FRESHNESS_MAX_BONUS, rel=1e-9)

    # Future clock skew is clamped to age_days=0.0 (bonus never exceeds +6.0)
    future = compute_surface_score(base, now + timedelta(hours=8), now)
    assert future == pytest.approx(base + FRESHNESS_MAX_BONUS, rel=1e-9)

    # Half-life at 3.0 days -> +3.0, at 6.0 days -> +1.5
    at_half = compute_surface_score(base, now - timedelta(days=FRESHNESS_HALF_LIFE_DAYS), now)
    assert at_half == pytest.approx(base + 3.0, rel=1e-9)
    at_two_halves = compute_surface_score(base, now - timedelta(days=FRESHNESS_HALF_LIFE_DAYS * 2), now)
    assert at_two_halves == pytest.approx(base + 1.5, rel=1e-9)

    # Strict monotonicity and [base, base + 6.0] bounds across increasing ages
    ages_hours = [0, 2, 12, 24, 72, 144, 336, 720]
    scores = [compute_surface_score(base, now - timedelta(hours=h), now) for h in ages_hours]
    for s in scores:
        assert base <= s <= base + FRESHNESS_MAX_BONUS
    for older, newer in zip(scores[1:], scores[:-1]):
        assert newer > older
    assert scores[-1] == pytest.approx(base + 6.0 * math.exp(-math.log(2.0) * 30.0 / 3.0), rel=1e-9)


def test_all_connectors_extract_immutable_posted_at(monkeypatch) -> None:
    fixed_now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)

    # 1. Ashby: publishedAt
    ashby_jobs = parse_ashby_payload(
        BoardTarget(company="AshbyCo", ats="ashby", slug="ashbyco", vertical="ai_startup"),
        {
            "jobs": [
                {
                    "title": "AI Engineer",
                    "location": "London, UK",
                    "jobUrl": "https://jobs.ashbyhq.com/ashbyco/1",
                    "descriptionPlain": "Python",
                    "publishedAt": "2026-12-10T08:00:00.000Z",
                }
            ]
        },
    )
    assert ashby_jobs[0].posted_at == datetime(2026, 12, 10, 8, 0, 0, tzinfo=timezone.utc)

    # 2. Greenhouse: strictly prefers first_published over mutable updated_at; falls back only if missing
    gh_jobs = parse_greenhouse_payload(
        BoardTarget(company="GreenCo", ats="greenhouse", slug="greenco", vertical="ai_startup"),
        {
            "jobs": [
                {
                    "title": "Engineer With First Published",
                    "location": {"name": "London, UK"},
                    "absolute_url": "https://boards.greenhouse.io/greenco/jobs/1",
                    "content": "<p>Python</p>",
                    "first_published": "2026-11-20T10:00:00-05:00",
                    "updated_at": "2026-12-12T10:00:00-05:00",
                },
                {
                    "title": "Engineer Fallback Updated",
                    "location": {"name": "London, UK"},
                    "absolute_url": "https://boards.greenhouse.io/greenco/jobs/2",
                    "content": "<p>Python</p>",
                    "updated_at": "2026-12-11T15:00:00Z",
                },
            ]
        },
    )
    assert gh_jobs[0].posted_at == datetime(2026, 11, 20, 15, 0, 0, tzinfo=timezone.utc)
    assert gh_jobs[1].posted_at == datetime(2026, 12, 11, 15, 0, 0, tzinfo=timezone.utc)

    # 3. Lever: createdAt (epoch ms)
    lever_ms = int(datetime(2026, 12, 9, 14, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    lever_jobs = parse_lever_payload(
        BoardTarget(company="LeverCo", ats="lever", slug="leverco", vertical="ai_startup"),
        [
            {
                "text": "Software Engineer",
                "categories": {"location": "London"},
                "hostedUrl": "https://jobs.lever.co/leverco/1",
                "description": "<p>Python</p>",
                "createdAt": lever_ms,
            }
        ],
    )
    assert lever_jobs[0].posted_at == datetime(2026, 12, 9, 14, 0, 0, tzinfo=timezone.utc)

    # 4. SmartRecruiters: releasedDate
    sr_jobs = parse_smartrecruiters_payload(
        BoardTarget(company="SRCo", ats="smartrecruiters", slug="SRCo", vertical="junior_ai"),
        [
            {
                "id": "101",
                "name": "Product Engineer",
                "releasedDate": "2026-12-08T11:30:00.000Z",
                "location": {"city": "London", "country": "gb"},
            }
        ],
        details_by_id={"101": {"postingUrl": "https://jobs.smartrecruiters.com/SRCo/101"}},
    )
    assert sr_jobs[0].posted_at == datetime(2026, 12, 8, 11, 30, 0, tzinfo=timezone.utc)

    # 5. Pinpoint: created_at
    pp_jobs = parse_pinpoint_payload(
        BoardTarget(company="PinCo", ats="pinpoint", slug="pinco", vertical="junior_ai"),
        {
            "data": [
                {
                    "title": "Backend Engineer",
                    "url": "https://pinco.pinpointhq.com/en/postings/1",
                    "location": {"city": "London"},
                    "description": "<p>Python</p>",
                    "created_at": "2026-12-07T09:00:00Z",
                }
            ]
        },
    )
    assert pp_jobs[0].posted_at == datetime(2026, 12, 7, 9, 0, 0, tzinfo=timezone.utc)

    # 6. Teamtailor: <pubDate> (RFC-2822)
    tt_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:tt="https://teamtailor.com/locations">
      <channel>
        <item>
          <title>AI Engineer</title>
          <link>https://careers.ttco.com/jobs/1</link>
          <pubDate>Thu, 10 Dec 2026 11:30:00 +0200</pubDate>
          <description>Python</description>
        </item>
      </channel>
    </rss>"""
    tt_jobs = parse_teamtailor_rss(
        BoardTarget(company="TTCo", ats="teamtailor", slug="careers.ttco.com", vertical="junior_ai"),
        tt_xml,
    )
    assert tt_jobs[0].posted_at == datetime(2026, 12, 10, 9, 30, 0, tzinfo=timezone.utc)

    # 7. Recruitee: published_at
    rec_jobs = parse_recruitee_payload(
        BoardTarget(company="RecCo", ats="recruitee", slug="recco", vertical="junior_ai"),
        {
            "offers": [
                {
                    "title": "Python Engineer",
                    "careers_url": "https://recco.recruitee.com/o/1",
                    "location": "London, UK",
                    "description": "<p>Python</p>",
                    "published_at": "2026-12-06 16:45:00 UTC",
                }
            ]
        },
    )
    assert rec_jobs[0].posted_at == datetime(2026, 12, 6, 16, 45, 0, tzinfo=timezone.utc)

    # 8. Personio: <createdAt>
    per_xml = """<workzag-jobs><position>
      <id>42</id><name>AI Engineer</name><office>London</office>
      <createdAt>2026-12-05T13:00:00+01:00</createdAt>
    </position></workzag-jobs>"""
    per_jobs = parse_personio_xml(
        BoardTarget(company="PerCo", ats="personio", slug="perco", vertical="ai_startup"),
        per_xml,
    )
    assert per_jobs[0].posted_at == datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)

    # 9. Workable: published on list item and published_on fallback on detail/item
    wk_jobs = parse_workable_payload(
        BoardTarget(company="WorkCo", ats="workable", slug="workco", vertical="junior_ai"),
        [
            {
                "title": "Role A",
                "shortcode": "AAA",
                "published": "2026-12-11T00:00:00.000Z",
                "locations": [{"city": "London", "country": "United Kingdom"}],
            },
            {
                "title": "Role B",
                "shortcode": "BBB",
                "locations": [{"city": "London", "country": "United Kingdom"}],
            },
        ],
        details_by_shortcode={
            "AAA": {"description": "<p>Python</p>"},
            "BBB": {"description": "<p>Python</p>", "published_on": "2026-12-04"},
        },
    )
    assert wk_jobs[0].posted_at == datetime(2026, 12, 11, 0, 0, 0, tzinfo=timezone.utc)
    assert wk_jobs[1].posted_at == datetime(2026, 12, 4, 0, 0, 0, tzinfo=timezone.utc)

    # 10. Remotive: publication_date
    rm_jobs = parse_remotive_payload(
        BoardTarget(company="Remotive", ats="remotive", slug="software-dev", vertical="previous_job_parity"),
        {
            "jobs": [
                {
                    "title": "AI Engineer",
                    "company_name": "Nova",
                    "url": "https://remotive.com/jobs/1",
                    "candidate_required_location": "UK",
                    "description": "<p>Python</p>",
                    "publication_date": "2026-12-10T18:20:00",
                }
            ]
        },
    )
    assert rm_jobs[0].posted_at == datetime(2026, 12, 10, 18, 20, 0, tzinfo=timezone.utc)

    # 11. HN Hiring: created_at and time fallback
    hn_epoch = int(datetime(2026, 12, 2, 16, 0, 0, tzinfo=timezone.utc).timestamp())
    hn_jobs = parse_hn_hiring_comments(
        BoardTarget(company="HN", ats="hn_hiring", slug="whoishiring", vertical="ai_startup"),
        [
            {
                "objectID": "101",
                "parent_id": 500,
                "created_at": "2026-12-01T16:05:00Z",
                "comment_text": "AlphaAI | AI Engineer | London | Full-time<p>Python</p>",
            },
            {
                "objectID": "102",
                "parent_id": 500,
                "time": hn_epoch,
                "comment_text": "BetaAI | Software Engineer | UK Remote | Full-time<p>Python</p>",
            },
        ],
        story_id=500,
    )
    assert hn_jobs[0].posted_at == datetime(2026, 12, 1, 16, 5, 0, tzinfo=timezone.utc)
    assert hn_jobs[1].posted_at == datetime(2026, 12, 2, 16, 0, 0, tzinfo=timezone.utc)

    # 12. Amazon Jobs: posted_date preferred over updated_time; updated_time fallback supported
    amz_jobs = parse_amazon_jobs_payload(
        {
            "jobs": [
                {
                    "title": "SDE I",
                    "normalized_location": "London, GBR",
                    "job_path": "/en/jobs/1/sde",
                    "posted_date": "December 10, 2026",
                    "updated_time": "2 hours ago",
                },
                {
                    "title": "SDE II",
                    "normalized_location": "London, GBR",
                    "job_path": "/en/jobs/2/sde",
                    "updated_time": "about 3 hours ago",
                },
            ]
        },
        now_utc=fixed_now,
    )
    assert amz_jobs[0].posted_at == datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc)
    assert amz_jobs[1].posted_at == fixed_now - timedelta(hours=3)

    # 13. Google Jobs: detected_extensions.posted_at relative strings
    monkeypatch.setenv("SERPAPI_API_KEY", "fake-key")
    gcards = [
        {
            "title": "AI Engineer",
            "company_name": "FreshCo",
            "location": "London, UK",
            "description": "Python FastAPI",
            "detected_extensions": {"posted_at": "5 hours ago"},
            "apply_options": [{"link": "https://freshco.co.uk/careers/1"}],
        },
        {
            "title": "Backend Engineer",
            "company_name": "TwoDayCo",
            "location": "London, UK",
            "description": "Python FastAPI",
            "detected_extensions": {"posted_at": "2 days ago"},
            "apply_options": [{"link": "https://twodayco.co.uk/careers/2"}],
        },
    ]
    with (
        patch("regektai.google_jobs._query_serpapi_google_jobs", return_value=gcards),
        patch("regektai.google_jobs.verify_live_job_url", side_effect=lambda u, **_kw: (True, u, "ok")),
    ):
        gjobs, gerr = search_google_jobs(queries=(("AI Engineer", "London"),), now_utc=fixed_now)
    assert gerr is None
    by_company = {j.company: j for j in gjobs}
    assert by_company["FreshCo"].posted_at == fixed_now - timedelta(hours=5)
    assert by_company["TwoDayCo"].posted_at == fixed_now - timedelta(days=2)

    # 14. Sitemap Careers: JSON-LD datePosted preferred over sitemap <lastmod>; fallback to <lastmod>
    jsonld_html = """<html><head><script type="application/ld+json">
    {"@type": "JobPosting", "title": "AI Engineer", "datePosted": "2026-12-09T10:00:00Z",
     "jobLocation": {"address": {"addressLocality": "London", "addressCountry": "UK"}}}
    </script></head><body><h1>AI Engineer</h1><p>""" + ("Build Python TypeScript LLM software in London. " * 10) + "</p></body></html>"
    plain_html = "<html><body><h1>Product Engineer</h1><p>" + ("Build Python TypeScript LLM software in London. " * 10) + "</p></body></html>"
    lastmod_fb = datetime(2026, 12, 11, 0, 0, 0, tzinfo=timezone.utc)
    job_with_ld = parse_career_page_html(
        company="Cortile",
        url="https://cortile.com/careers/ai-engineer",
        html_text=jsonld_html,
        vertical="ai_startup",
        fallback_posted_at=lastmod_fb,
    )
    job_fallback = parse_career_page_html(
        company="Cortile",
        url="https://cortile.com/careers/product-engineer",
        html_text=plain_html,
        vertical="ai_startup",
        fallback_posted_at=lastmod_fb,
    )
    assert job_with_ld is not None
    assert job_with_ld.posted_at == datetime(2026, 12, 9, 10, 0, 0, tzinfo=timezone.utc)
    assert job_fallback is not None
    assert job_fallback.posted_at == lastmod_fb

    # 15. Timestamp-less portals (google_careers, netflix_jobs) receive posted_at=None (+0.0 bonus)
    ds1_data = [[["1", "SWE", "u", [None, "Python"], [None, "Python"], "p", None, "Google", "en", [["London, UK"]], [None, "JD"]]]]
    gc_jobs = parse_google_careers_html(
        f"<script>AF_initDataCallback({{key: 'ds:1', data:{json.dumps(ds1_data)}, sideChannel: {{}}}});</script>"
    )
    nf_jobs = parse_netflix_jobs_payload(
        {"positions": [{"id": "1", "name": "SWE", "locations": ["London"], "canonicalPositionUrl": "https://explore.jobs.netflix.net/careers/job/1", "job_description": "Python"}]}
    )
    assert gc_jobs[0].posted_at is None
    assert nf_jobs[0].posted_at is None
    assert compute_surface_score(82.0, gc_jobs[0].posted_at, fixed_now) == 82.0
    assert compute_surface_score(82.0, nf_jobs[0].posted_at, fixed_now) == 82.0

    # 16. Web Search Direct (Path A JSON-LD datePosted)
    from regektai.web_search import SearchHit, verify_and_parse_company_job

    ws_today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    ws_html = f"""<html><head><script type="application/ld+json">
    {{"@type": "JobPosting", "title": "AI Engineer", "datePosted": "{ws_today}T08:15:00Z",
      "hiringOrganization": {{"name": "DirectCo"}},
      "jobLocation": {{"address": {{"addressLocality": "London", "addressCountry": "UK"}}}},
      "description": "<p>Build Python, FastAPI, TypeScript, React, and LLM workflows in London. Apply now for this role.</p>"}}
    </script></head><body><form><input name="email"/></form></body></html>"""
    ws_hit = SearchHit(title="AI Engineer", url="https://directco.co.uk/careers/ai-engineer")
    with patch("regektai.web_search._fetch_html", return_value=(200, ws_html)):
        ws_job = verify_and_parse_company_job(ws_hit, vertical="ai_startup")
    assert ws_job is not None
    assert ws_job.ats_source == "web_search_direct"
    assert ws_job.posted_at == parse_utc_datetime(f"{ws_today}T08:15:00Z")


def test_sitemap_sorts_by_lastmod_desc_and_eng_slug_before_15_page_slice(monkeypatch) -> None:
    """Verify candidate URLs are sorted by <lastmod> DESC (with eng-slug tie-break) BEFORE slicing MAX_ROLE_PAGES_PER_DOMAIN=15."""
    assert MAX_ROLE_PAGES_PER_DOMAIN == 15
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)

    # Build 22 URLs in ASCENDING order (oldest first in XML) so naive slicing would miss all newest roles!
    # Plus add tied <lastmod> entries where non-eng slugs appear before eng slugs.
    url_blocks: list[str] = []
    # 10 oldest non-eng roles (40..31 days ago) listed first in XML
    for i in range(10):
        d = (today - timedelta(days=40 - i)).strftime("%Y-%m-%d")
        url_blocks.append(f"<url><loc>https://acme.ai/careers/account-executive-{i}</loc><lastmod>{d}</lastmod></url>")

    # 8 tied-date roles (10 days ago): 4 non-eng listed first, 4 engineering listed after
    tied_date = (today - timedelta(days=10)).strftime("%Y-%m-%d")
    for slug in ("office-manager", "sales-director", "legal-counsel", "talent-partner"):
        url_blocks.append(f"<url><loc>https://acme.ai/careers/{slug}</loc><lastmod>{tied_date}</lastmod></url>")
    eng_tied = ("ai-engineer", "backend-developer", "member-of-technical-staff", "fullstack-engineer")
    for slug in eng_tied:
        url_blocks.append(f"<url><loc>https://acme.ai/careers/{slug}</loc><lastmod>{tied_date}</lastmod></url>")

    # 10 newest roles (9..0 days ago) listed LAST in XML
    newest_urls: list[str] = []
    for i in range(10):
        d = (today - timedelta(days=9 - i)).strftime("%Y-%m-%d")
        u = f"https://acme.ai/careers/fresh-role-{i}"
        newest_urls.append(u)
        url_blocks.append(f"<url><loc>{u}</loc><lastmod>{d}</lastmod></url>")

    sitemap_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join(url_blocks)
        + "</urlset>"
    )

    # Verify parse_sitemap_urls and parse_sitemap_entries order
    sorted_urls, _ = parse_sitemap_urls(sitemap_xml)
    assert sorted_urls[:10] == list(reversed(newest_urls))
    # Immediately after the 10 newest dates come the 4 engineering slugs from the tied date BEFORE non-eng slugs!
    assert set(sorted_urls[10:14]) == {f"https://acme.ai/careers/{s}" for s in eng_tied}

    entries, _ = parse_sitemap_entries(sitemap_xml)
    assert entries[0][0] == newest_urls[-1]
    assert entries[0][1] == today

    # Verify fetch_sitemap_careers_jobs only fetches the top 15 sorted URLs (not the first 15 XML lines)
    fetched_urls: list[str] = []

    def _fake_get(url: str, timeout: float = 10.0, **_kw) -> str:
        if url.endswith("/sitemap.xml"):
            return sitemap_xml
        fetched_urls.append(url)
        slug = url.rsplit("/", 1)[-1]
        return (
            f"<html><body><h1>{slug}</h1>"
            + "<p>"
            + ("London engineering role working with Python, TypeScript, React, and LLMs. " * 6)
            + "</p></body></html>"
        )

    monkeypatch.setattr("regektai.sitemap_careers._http_get_text", _fake_get)
    jobs, err = fetch_sitemap_careers_jobs(company="Acme", domain="acme.ai", vertical="ai_startup")

    assert err is None
    assert len(fetched_urls) == MAX_ROLE_PAGES_PER_DOMAIN == 15
    assert len(jobs) == 15
    # All 10 newest roles (placed last in XML) + all 4 tied engineering slugs MUST be inside the 15-page slice
    assert fetched_urls[:10] == list(reversed(newest_urls))
    assert set(fetched_urls[10:14]) == {f"https://acme.ai/careers/{s}" for s in eng_tied}
    # None of the 10 oldest roles at the top of the XML were fetched
    assert not any("account-executive" in u for u in fetched_urls)
    # Fallback <lastmod> propagated onto RawATSJob.posted_at
    assert jobs[0].posted_at == today

    # Also verify root sitemapindex + child sitemaps merge & sort globally before slicing max_pages=15
    child_index_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <sitemap><loc>https://acme.ai/sitemap-careers-1.xml</loc></sitemap>
      <sitemap><loc>https://acme.ai/sitemap-careers-2.xml</loc></sitemap>
    </sitemapindex>"""
    child_1_xml = (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join(
            f"<url><loc>https://acme.ai/careers/old-role-{i}</loc>"
            f"<lastmod>{(today - timedelta(days=30 - i)).strftime('%Y-%m-%d')}</lastmod></url>"
            for i in range(15)
        )
        + "</urlset>"
    )
    child_2_xml = (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"<url><loc>https://acme.ai/careers/brand-new-ai-engineer</loc>"
        f"<lastmod>{today.strftime('%Y-%m-%d')}</lastmod></url>"
        "</urlset>"
    )
    child_fetched: list[str] = []

    def _fake_child_get(url: str, timeout: float = 10.0, **_kw) -> str:
        if url.endswith("/sitemap.xml"):
            return child_index_xml
        if url.endswith("/sitemap-careers-1.xml"):
            return child_1_xml
        if url.endswith("/sitemap-careers-2.xml"):
            return child_2_xml
        child_fetched.append(url)
        return (
            "<html><body><h1>Brand New AI Engineer</h1><p>"
            + ("London engineering role with Python, TypeScript, React, and LLMs. " * 6)
            + "</p></body></html>"
        )

    monkeypatch.setattr("regektai.sitemap_careers._http_get_text", _fake_child_get)
    child_jobs, child_err = fetch_sitemap_careers_jobs(company="Acme", domain="acme.ai", vertical="ai_startup")
    assert child_err is None
    assert len(child_fetched) == 15
    assert child_fetched[0] == "https://acme.ai/careers/brand-new-ai-engineer"
    assert child_jobs[0].posted_at == today


def test_cmd_run_uses_surface_score_and_preserves_min_score_gate(tmp_path: Path) -> None:
    """Verify cmd_run partitions Email #1 vs overflow by compute_surface_score while rejecting fresh <70.0 roles."""
    cfg_path, store = _make_cfg(tmp_path)
    t_run = datetime(2026, 12, 12, 7, 30, 0, tzinfo=timezone.utc)

    # 10 medium-stale roles (adjusted=83.0, 20 days old -> surface ~ 83.06)
    # 1 fresh role (adjusted=80.0, 2 hours old -> surface ~ 85.89 -> MUST beat the stale 83.0 roles into Email #1!)
    # 1 fresh weak role (adjusted=69.9, 1 minute old -> MUST be rejected by min_score_threshold=70.0 gate!)
    # 1 stale role (adjusted=81.0, 25 days old -> surface ~ 81.02 -> pushed into overflow behind the 10 higher surface_score roles)
    jd = "Build Python FastAPI services, React TypeScript frontends, n8n workflows, PostgreSQL RAG, AWS, LLM agents."
    raw_jobs: list[RawATSJob] = []
    score_by_company: dict[str, float] = {}

    for i in range(10):
        co = f"StaleCo {i}"
        raw_jobs.append(
            RawATSJob(
                company=co,
                title="AI & Automation Engineer",
                location="London, UK",
                url=f"https://jobs.ashbyhq.com/stale-{i}/role",
                vertical="ai_startup",
                ats_source="ashby",
                jd_text=jd,
                posted_at=t_run - timedelta(days=20),
            )
        )
        score_by_company[co] = 83.0 + (i * 0.1)  # 83.0 .. 83.9

    raw_jobs.append(
        RawATSJob(
            company="FreshWinner AI",
            title="AI & Automation Engineer",
            location="London, UK",
            url="https://jobs.ashbyhq.com/fresh-winner/role",
            vertical="ai_startup",
            ats_source="ashby",
            jd_text=jd,
            posted_at=t_run - timedelta(hours=2),
        )
    )
    score_by_company["FreshWinner AI"] = 80.0  # surface ~ 85.89 > 83.96!

    raw_jobs.append(
        RawATSJob(
            company="FreshBelowGate AI",
            title="AI & Automation Engineer",
            location="London, UK",
            url="https://jobs.ashbyhq.com/fresh-weak/role",
            vertical="ai_startup",
            ats_source="ashby",
            jd_text=jd,
            posted_at=t_run - timedelta(minutes=1),
        )
    )
    score_by_company["FreshBelowGate AI"] = 69.9  # MUST NOT pass >= 70.0 gate!

    def _fake_verify(cand, _cfg, **_kwargs):
        adj = score_by_company[cand.company]
        verdict = "APPLY_PRIORITY" if adj >= 70.0 else "APPLY_SELECTIVE"
        return (
            JDVerificationResult(
                true_verdict=verdict,
                adjusted_score=adj,
                yoe_requirement_read="1-3 years",
                one_line_fit_reason="Strong Python/LLM fit",
                confidence=0.95,
            ),
            "offline",
        )

    mock_gmail = MagicMock()
    mock_gmail.send_digest.return_value = "msg-run-1"

    with (
        patch("regektai.cli.load_board_registry", return_value=[]),
        patch("regektai.cli.crawl_boards", return_value=(raw_jobs, [])),
        patch("regektai.cli.verify_job_with_fallback", side_effect=_fake_verify),
        patch("regektai.cli.GmailClient", return_value=mock_gmail),
        patch("regektai.cli._utc_now", return_value=t_run),
    ):
        rc = cmd_run(_run_args(cfg_path, tmp_path))

    assert rc == 0
    sent_digest = mock_gmail.send_digest.call_args.kwargs["digest"]
    # FreshWinner AI (80.0 + ~5.89 = 85.89) must rank #1 in Email #1 ahead of StaleCo 9 (83.9 + ~0.06)
    assert "FreshWinner AI" in sent_digest.html_body
    assert sent_digest.html_body.index("FreshWinner AI") < sent_digest.html_body.index("StaleCo 9")
    assert "2h ago" in sent_digest.html_body
    # FreshBelowGate AI (69.9) must NEVER appear in Email #1 OR in overflow
    assert "FreshBelowGate AI" not in sent_digest.html_body
    overflow = store.list_pending_overflow(limit=20)
    assert len(overflow) == 1
    assert overflow[0]["company"] == "StaleCo 0"  # lowest surface_score pushed to overflow!


def test_cmd_drain_overflow_dynamically_reranks_pool_up_to_200(tmp_path: Path) -> None:
    """Verify cmd_drain_overflow loads up to limit=200 and re-ranks dynamically by compute_surface_score."""
    cfg_path, store = _make_cfg(tmp_path)
    t_drain = datetime(2026, 12, 12, 13, 45, 0, tzinfo=timezone.utc)

    # Enqueue 65 stale items with adjusted_score=84.0..90.4 (18 days old -> surface ~ adjusted + 0.09)
    # Using >50 items proves the old limit=50 would have missed item #66!
    for i in range(65):
        store.enqueue_overflow_job(
            f"fp-stale-{i}",
            OverflowJobPayload(
                fingerprint=f"fp-stale-{i}",
                company=f"OldOverflowCo {i}",
                title="AI Engineer",
                location="London",
                url=f"https://jobs.ashbyhq.com/old-{i}/1",
                adjusted_score=84.0 + (i * 0.05),  # max 87.20 -> surface ~ 87.29
                one_line_fit_reason="Strong fit",
                tech_stack="Python, AWS",
                posted_at=t_drain - timedelta(days=18),
            ).to_storage_dict(),
        )

    # Enqueue 1 fresh item with lower adjusted_score=83.0 (below all 65 stale items by raw adjusted_score!)
    # Posted 3 hours ago -> bonus ~ +5.83 -> surface_score ~ 88.83, beating ALL 65 stale items!
    store.enqueue_overflow_job(
        "fp-fresh-hero",
        OverflowJobPayload(
            fingerprint="fp-fresh-hero",
            company="FreshOverflowHero AI",
            title="AI Engineer",
            location="London",
            url="https://jobs.ashbyhq.com/fresh-hero/1",
            adjusted_score=83.0,
            one_line_fit_reason="Strong fresh fit",
            tech_stack="Python, TypeScript, GenAI/LLMs",
            posted_at=t_drain - timedelta(hours=3),
        ).to_storage_dict(),
    )

    store.record_digest_sent_at(t_drain - timedelta(hours=2, minutes=10))
    mock_gmail = MagicMock()
    mock_gmail.send_digest.return_value = "msg-overflow-ranked"

    with patch("regektai.cli.GmailClient", return_value=mock_gmail):
        rc = cmd_drain_overflow(_drain_args(cfg_path, tmp_path), now_utc=t_drain)

    assert rc == 0
    assert mock_gmail.send_digest.call_count == 1
    sent_digest = mock_gmail.send_digest.call_args.kwargs["digest"]
    # FreshOverflowHero AI must be ranked FIRST in the drained batch ahead of OldOverflowCo 64
    assert "FreshOverflowHero AI" in sent_digest.html_body
    assert "OldOverflowCo 64" in sent_digest.html_body
    assert sent_digest.html_body.index("FreshOverflowHero AI") < sent_digest.html_body.index("OldOverflowCo 64")
    assert "3h ago" in sent_digest.html_body
    # Remaining queue should have 66 - 10 = 56 items, and fp-fresh-hero must already be marked sent
    remaining_fps = {row["fingerprint"] for row in store.list_pending_overflow(limit=200)}
    assert len(remaining_fps) == 56
    assert "fp-fresh-hero" not in remaining_fps


def test_format_posted_age_and_apple_digest_age_badge_without_numeric_scores() -> None:
    now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)

    assert format_posted_age(None, now) == ""
    assert format_posted_age(now, now) == "just now"
    assert format_posted_age(now + timedelta(hours=2), now) == "just now"
    assert format_posted_age(now - timedelta(minutes=45), now) == "45m ago"
    assert format_posted_age(now - timedelta(hours=3), now) == "3h ago"
    assert format_posted_age(now - timedelta(days=1), now) == "1d ago"
    assert format_posted_age(now - timedelta(days=4, hours=6), now) == "4d ago"

    digest = render_apple_digest(
        slot_label="Morning",
        run_date_uk="12 Dec 2026, 12:00 UK",
        min_score=70.0,
        daily_cap=10,
        sent_today_total=3,
        verticals=["ai_startup"],
        matches=[
            DigestMatchItem(
                company="AlphaAI",
                title="AI Engineer",
                location="London",
                url="https://jobs.ashbyhq.com/alpha/1",
                vertical="ai_startup",
                adjusted_score=87.3,
                tech_stack="Python, TypeScript",
                posted_at=now - timedelta(hours=3),
            ),
            DigestMatchItem(
                company="BetaAI",
                title="Product Engineer",
                location="Bristol",
                url="https://jobs.ashbyhq.com/beta/2",
                vertical="ai_startup",
                adjusted_score=91.4,
                tech_stack="React, Node.js",
                posted_at=now - timedelta(days=4),
            ),
            DigestMatchItem(
                company="UndatedAI",
                title="Software Engineer",
                location="UK Remote",
                url="https://jobs.ashbyhq.com/undated/3",
                vertical="ai_startup",
                adjusted_score=84.6,
                tech_stack="Python, AWS",
                posted_at=None,
            ),
        ],
        skips=[],
        now_utc=now,
    )

    # Compact subtle age badges rendered for dated items only
    assert "3h ago" in digest.html_body
    assert "4d ago" in digest.html_body
    assert digest.html_body.count('class="role-age"') == 2
    assert "(3h ago" in digest.text_body
    assert "(4d ago" in digest.text_body
    assert "UndatedAI, UK Remote (Custom / Proprietary)\n" in digest.text_body

    # Clean Apple card aesthetic: NO numeric scores anywhere on cards
    for score_str in ("87.3", "91.4", "84.6"):
        assert score_str not in digest.html_body
        assert score_str not in digest.text_body
