"""Unit tests for Brave primary + Serper graceful backup direct-company search connector."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import patch
from urllib.error import URLError

from regektai.web_search import (
    SearchHit,
    is_direct_company_url,
    search_direct_company_jobs,
    verify_and_parse_company_job,
)


def test_is_direct_company_url_filters_job_boards_and_index_pages() -> None:
    # Direct company career role pages PASS
    assert is_direct_company_url("https://clearwatt.co.uk/careers/3") is True
    assert is_direct_company_url("https://acme-robotics.co.uk/jobs/ai-engineer-london") is True
    assert is_direct_company_url("https://tinytech.io/join-us/backend-python") is True

    # Job boards, agencies, hosted ATS, and bare /careers/ index pages FAIL
    assert is_direct_company_url("https://www.linkedin.com/jobs/view/12345") is False
    assert is_direct_company_url("https://uk.indeed.com/jobs/software-engineer") is False
    assert is_direct_company_url("https://www.reed.co.uk/jobs/python-dev/999") is False
    assert is_direct_company_url("https://www.efinancialcareers.co.uk/jobs/123") is False
    assert is_direct_company_url("https://foorilla.com/hiring/jobs/software-engineer-london-4107102/") is False
    assert is_direct_company_url("https://jobs.ashbyhq.com/codat/12345") is False
    assert is_direct_company_url("https://clearwatt.co.uk/careers/") is False
    assert is_direct_company_url("https://clearwatt.co.uk/blog/careers-update") is False


def test_verify_and_parse_jobposting_jsonld_fresh_vs_stale() -> None:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    fresh_html = f"""
    <html><head>
      <script type="application/ld+json">
      {{
        "@type": "JobPosting",
        "title": "AI Software Engineer",
        "datePosted": "{today}",
        "hiringOrganization": {{"name": "ClearWatt"}},
        "jobLocation": {{"address": {{"addressLocality": "London", "addressCountry": "UK"}}}},
        "description": "<p>Build Python, FastAPI, TypeScript, React, and LLM workflows in London. Apply now.</p>"
      }}
      </script>
    </head><body><form><input name="email"/></form></body></html>
    """
    hit = SearchHit(title="AI Software Engineer - ClearWatt", url="https://clearwatt.co.uk/careers/3")
    with patch("regektai.web_search._fetch_html", return_value=(200, fresh_html)):
        job = verify_and_parse_company_job(hit, vertical="ai_startup")
    assert job is not None
    assert job.company == "ClearWatt"
    assert job.title == "AI Software Engineer"
    assert "London" in job.location
    assert job.ats_source == "web_search_direct"

    # Stale posting (>14 days old) is rejected even if search engine re-indexed it
    stale_html = fresh_html.replace(today, "2024-01-15")
    with patch("regektai.web_search._fetch_html", return_value=(200, stale_html)):
        stale_job = verify_and_parse_company_job(hit, vertical="ai_startup")
    assert stale_job is None


def test_search_graceful_failover_brave_to_serper(monkeypatch) -> None:
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "fake-brave")
    monkeypatch.setenv("SERPER_API_KEY", "fake-serper")

    serper_hits = [
        SearchHit(title="Job Board Spam", url="https://www.reed.co.uk/jobs/123", provider="serper"),
        SearchHit(title="Product Engineer", url="https://clearwatt.co.uk/careers/3", provider="serper"),
    ]
    ssr_html = """
    <html><head><title>Product Engineer | ClearWatt</title></head>
    <body>
      <h1>Product Engineer - London</h1>
      <p>About the role: Build Python, React, TypeScript, and AI systems. Requirements: strong engineering fundamentals, shipping fast, REST APIs, PostgreSQL, Docker, and testing. Responsibilities include owning end-to-end delivery.</p>
      <form><label for="why">Why ClearWatt?</label><textarea id="why"></textarea></form>
    </body></html>
    """
    with (
        patch("regektai.web_search._query_brave", side_effect=URLError("429 Too Many Requests")),
        patch("regektai.web_search._query_serper", return_value=serper_hits) as mock_serper,
        patch("regektai.web_search._fetch_html", return_value=(200, ssr_html)),
    ):
        jobs, err = search_direct_company_jobs(queries=("q1", "q2"))

    assert err is None
    assert mock_serper.call_count == 2  # Brave tripped on q1, so q2 routed straight to Serper
    assert len(jobs) == 1
    assert jobs[0].url == "https://clearwatt.co.uk/careers/3"
    assert jobs[0].title == "Product Engineer"


def test_search_skips_cleanly_when_no_keys_set(monkeypatch) -> None:
    monkeypatch.delenv("BRAVE_SEARCH_API_KEY", raising=False)
    monkeypatch.delenv("SERPER_API_KEY", raising=False)
    jobs, err = search_direct_company_jobs(queries=("q1",))
    assert jobs == []
    assert err is None


def test_default_queries_respect_brave_limits_and_block_noisy_aggregators() -> None:
    from regektai.web_search import DEFAULT_DIRECT_QUERIES

    for q in DEFAULT_DIRECT_QUERIES:
        assert len(q) <= 600
        assert len(q.split()) <= 75

    assert is_direct_company_url("https://www.resumebuilder.careers/job/foo-bar") is False
    assert is_direct_company_url("https://devitjobs.uk/jobs/foo-bar") is False
    assert is_direct_company_url("https://bebee.com/gb/jobs/foo-bar") is False
    assert is_direct_company_url("https://placed-app.com/jobs/job/foo-bar") is False


def test_search_brave_pagination_advances_on_full_page(monkeypatch) -> None:
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "fake-brave")
    monkeypatch.delenv("SERPER_API_KEY", raising=False)

    page0 = [SearchHit(title=f"Role {i}", url=f"https://example{i}.co.uk/careers/eng-{i}", provider="brave") for i in range(2)]
    page1 = [SearchHit(title="Role 2", url="https://example2.co.uk/careers/eng-2", provider="brave")]

    seen_offsets: list[int] = []

    def fake_brave(q: str, *, api_key: str, count: int = 20, offset: int = 0, freshness: str = "pm", timeout: float = 10.0):
        seen_offsets.append(offset)
        return page0 if offset == 0 else page1

    with (
        patch("regektai.web_search._query_brave", side_effect=fake_brave),
        patch("regektai.web_search.verify_and_parse_company_job", return_value=None),
    ):
        search_direct_company_jobs(queries=("q1",), count_per_page=2, pages_per_query=2, request_delay_s=0)

    assert seen_offsets == [0, 1]
