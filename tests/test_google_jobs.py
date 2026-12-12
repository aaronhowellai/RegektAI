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
    with (
        patch("regektai.google_jobs._query_serpapi_google_jobs", return_value=sample_cards),
        patch("regektai.google_jobs.verify_live_job_url", return_value=(True, "https://clearwatt.co.uk/careers/3", "ok")),
    ):
        jobs, err = search_google_jobs(queries=(("AI Engineer", "London, UK"), ("Python", "London, UK")))

    assert err is None
    assert len(jobs) == 1
    assert jobs[0].company == "ClearWatt"
    assert jobs[0].location == "London, UK (Remote)"
    assert jobs[0].url == "https://clearwatt.co.uk/careers/3"
    assert jobs[0].ats_source == "google_jobs"


def test_source_quality_gates_reject_agencies_boards_and_soft_404s(monkeypatch) -> None:
    from regektai.google_jobs import is_recruitment_agency, verify_live_job_url

    # Recruitment agencies rejected
    assert is_recruitment_agency("Noir Careers") is True
    assert is_recruitment_agency("Queen Square Recruitment Ltd") is True
    assert is_recruitment_agency("Board Intelligence") is False

    # Dayforce HCM & major enterprise/UK/EU ATS platforms recognised as official ATS (Tier 2)
    for ats_url in (
        "https://jobs.dayforcehcm.com/en-GB/caciltd/CANDIDATEPORTAL/jobs/3347",
        "https://ats.rippling.com/rippling/jobs/123",
        "https://jobs.gem.com/acme/123",
        "https://cuvva.bamboohr.com/careers/74",
        "https://app.beapplied.com/apply/abc123",
        "https://careers.eploy.net/vacancies/123",
        "https://acme.tribepad.com/members/modules/job/detail.php?record=123",
        "https://jobs.sap.successfactors.eu/career?jobId=123",
        "https://fa-abc.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX/job/123",
    ):
        assert classify_apply_url(ats_url) == 2, f"Expected Tier 2 ATS for {ats_url}"

    # Generic job-board heuristic catches unknown boards while preserving company subdomains
    assert classify_apply_url("https://www.jobilize.com/job/gb-london-python", company="Acme") == 3
    assert classify_apply_url("https://randomcareerportal.co.uk/jobs/123", company="Acme") == 3
    assert classify_apply_url("https://jobs.gsk.com/en/job/452760/ai-engineer", company="GSK") == 1

    # Soft-404 HTML rejected
    with patch(
        "regektai.google_jobs._fetch_board_page",
        return_value=("https://acme.co.uk/careers/999", "<html><body><h1>Job not found</h1></body></html>"),
    ):
        ok, _url, reason = verify_live_job_url("https://acme.co.uk/careers/999", company="Acme")
    assert ok is False
    assert "Soft-404" in reason

    # Redirect to bare /careers/ index rejected
    with patch(
        "regektai.google_jobs._fetch_board_page",
        return_value=("https://acme.co.uk/careers/", "<html><body>All roles</body></html>"),
    ):
        ok2, _url2, reason2 = verify_live_job_url("https://acme.co.uk/careers/expired-role", company="Acme")
    assert ok2 is False
    assert "index" in reason2

    # Redirect to nested aggregator rejected
    with patch(
        "regektai.google_jobs._fetch_board_page",
        return_value=("https://www.jobilize.com/job/123", "<html><body>Apply</body></html>"),
    ):
        ok3, _url3, reason3 = verify_live_job_url("https://acme.co.uk/careers/123", company="Acme")
    assert ok3 is False
    assert "aggregator" in reason3

    # Unresolved Tier 3/4 cards and recruitment agencies dropped by search_google_jobs
    monkeypatch.setenv("SERPAPI_API_KEY", "fake-key")
    junk_cards = [
        {
            "title": "Graduate Developer",
            "company_name": "Noir Careers",
            "location": "London",
            "description": "Python",
            "apply_options": [{"link": "https://www.jobilize.com/job/123"}],
        },
        {
            "title": "Full-Stack Developer",
            "company_name": "Real Startup",
            "location": "London",
            "description": "Python",
            "apply_options": [{"link": "https://uk.jooble.org/rjdp/123"}],
        },
    ]
    with (
        patch("regektai.google_jobs._query_serpapi_google_jobs", return_value=junk_cards),
        patch("regektai.google_jobs._robots_allows", return_value=False),
    ):
        jobs, _err = search_google_jobs(queries=(("Python", "London"),))
    assert jobs == []
