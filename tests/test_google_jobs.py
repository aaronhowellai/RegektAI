"""Unit tests for SerpApi Google Jobs 2-hop direct company/ATS URL resolver."""

from __future__ import annotations

from unittest.mock import patch

from regektai.google_jobs import (
    classify_apply_url,
    clean_apply_url,
    resolve_apply_url,
    search_google_jobs,
)


def test_clean_apply_url_unwraps_google_redirect_and_strips_utm() -> None:
    raw = "https://www.google.com/url?q=https://jobs.ashbyhq.com/wayve/12345?utm_source=google_jobs_apply%26utm_medium=organic&sa=U"
    assert clean_apply_url(raw) == "https://jobs.ashbyhq.com/wayve/12345"

    direct = "https://acme.co.uk/careers/ai-engineer?job_id=42&utm_campaign=spring&gh_src=abc"
    assert clean_apply_url(direct) == "https://acme.co.uk/careers/ai-engineer?job_id=42"


def test_classify_apply_url_tiers() -> None:
    assert classify_apply_url("https://clearwatt.co.uk/careers/3") == 1
    assert classify_apply_url("https://jobs.ashbyhq.com/codat/abc") == 2
    assert classify_apply_url("https://job-boards.greenhouse.io/dataiku/jobs/123") == 2
    assert classify_apply_url("https://devsunite.com/jobs/rowden-software-engineer") == 3
    assert classify_apply_url("https://www.linkedin.com/jobs/view/12345") == 4
    assert classify_apply_url("https://uk.indeed.com/viewjob?jk=abc") == 4


def test_resolve_apply_url_hop1_prefers_direct_and_ats_without_http() -> None:
    options = [
        {"title": "Apply on LinkedIn", "link": "https://www.linkedin.com/jobs/view/999?utm_source=google"},
        {"title": "Apply on Ashby", "link": "https://jobs.ashbyhq.com/acme/123?utm_source=google"},
        {"title": "Apply on Acme", "link": "https://acme.co.uk/careers/ai-engineer?utm_source=google"},
    ]
    with patch("regektai.google_jobs._fetch_board_page") as mock_fetch:
        url, tier = resolve_apply_url(options, "Acme Ltd", enable_second_hop=True)

    assert url == "https://acme.co.uk/careers/ai-engineer"
    assert tier == 1
    assert mock_fetch.call_count == 0


def test_resolve_apply_url_hop2_unwraps_non_walled_board_to_ats() -> None:
    options = [
        {"title": "Apply on LinkedIn", "link": "https://www.linkedin.com/jobs/view/999"},
        {"title": "Apply on DevsUnite", "link": "https://devsunite.com/jobs/acme-engineer"},
    ]
    board_html = """
    <html><body>
      <h1>AI Engineer at Acme</h1>
      <a href="https://jobs.ashbyhq.com/acme/role-42?utm_source=devsunite">Apply on Company Site</a>
    </body></html>
    """
    with (
        patch("regektai.google_jobs._robots_allows", return_value=True),
        patch("regektai.google_jobs._fetch_board_page", return_value=("https://devsunite.com/jobs/acme-engineer", board_html)),
    ):
        url, tier = resolve_apply_url(options, "Acme", enable_second_hop=True)

    assert url == "https://jobs.ashbyhq.com/acme/role-42"
    assert tier == 2


def test_resolve_apply_url_hop2_skips_walled_boards_and_robots_disallow() -> None:
    walled_only = [{"title": "Apply on LinkedIn", "link": "https://www.linkedin.com/jobs/view/999"}]
    with patch("regektai.google_jobs._fetch_board_page") as mock_fetch:
        url, tier = resolve_apply_url(walled_only, "Acme", enable_second_hop=True)
    assert url == "https://www.linkedin.com/jobs/view/999"
    assert tier == 4
    assert mock_fetch.call_count == 0

    non_walled = [{"title": "Apply on DevsUnite", "link": "https://devsunite.com/jobs/acme-engineer"}]
    with (
        patch("regektai.google_jobs._robots_allows", return_value=False),
        patch("regektai.google_jobs._fetch_board_page") as mock_fetch2,
    ):
        url2, tier2 = resolve_apply_url(non_walled, "Acme", enable_second_hop=True)
    assert url2 == "https://devsunite.com/jobs/acme-engineer"
    assert tier2 == 3
    assert mock_fetch2.call_count == 0


def test_search_google_jobs_skips_cleanly_without_key(monkeypatch) -> None:
    monkeypatch.delenv("SERPAPI_API_KEY", raising=False)
    jobs, err = search_google_jobs()
    assert jobs == []
    assert err is None


def test_search_google_jobs_dedups_and_marks_remote(monkeypatch) -> None:
    monkeypatch.setenv("SERPAPI_API_KEY", "fake-serpapi-key")
    sample_cards = [
        {
            "title": "Junior AI Engineer",
            "company_name": "ClearWatt",
            "location": "London, UK",
            "description": "Build Python FastAPI and LLM systems.",
            "detected_extensions": {"work_from_home": True},
            "apply_options": [
                {"title": "Apply on ClearWatt", "link": "https://clearwatt.co.uk/careers/3?utm_source=google"},
            ],
        },
        {
            "title": "Junior AI Engineer",
            "company_name": "ClearWatt",
            "location": "London, UK",
            "description": "Duplicate across queries.",
            "apply_options": [
                {"title": "Apply on ClearWatt", "link": "https://clearwatt.co.uk/careers/3"},
            ],
        },
    ]
    with patch("regektai.google_jobs._query_serpapi_google_jobs", return_value=sample_cards):
        jobs, err = search_google_jobs(queries=(("AI Engineer", "London, UK"), ("Python", "London, UK")))

    assert err is None
    assert len(jobs) == 1
    assert jobs[0].company == "ClearWatt"
    assert jobs[0].location == "London, UK (Remote)"
    assert jobs[0].url == "https://clearwatt.co.uk/careers/3"
    assert jobs[0].ats_source == "google_jobs"
