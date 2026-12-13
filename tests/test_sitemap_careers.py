"""Unit tests for the zero-Chrome sitemap_careers connector (100% stubbed, zero network)."""

from __future__ import annotations

from datetime import datetime, timezone

from regektai.crawler import BoardTarget, fetch_board_jobs
from regektai.sitemap_careers import (
    fetch_sitemap_careers_jobs,
    is_career_role_url,
    parse_career_page_html,
    parse_sitemap_urls,
)


def test_is_career_role_url_filters_role_pages_vs_utility_pages() -> None:
    assert is_career_role_url("https://cortile.com/careers/junior-product-engineer") is True
    assert is_career_role_url("https://example.co.uk/jobs/ai-engineer-london/") is True
    assert is_career_role_url("https://example.co.uk/en-gb/open-roles/backend-engineer") is True
    # Index pages & non-role subpages must be skipped
    assert is_career_role_url("https://cortile.com/careers") is False
    assert is_career_role_url("https://cortile.com/careers/") is False
    assert is_career_role_url("https://cortile.com/careers/culture") is False
    assert is_career_role_url("https://cortile.com/careers/locations") is False
    assert is_career_role_url("https://cortile.com/product") is False


def test_parse_sitemap_urls_handles_urlset_and_staleness() -> None:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc>https://cortile.com/</loc><lastmod>{today}</lastmod></url>
      <url><loc>https://cortile.com/careers/junior-product-engineer</loc><lastmod>{today}</lastmod></url>
      <url><loc>https://cortile.com/careers/old-role</loc><lastmod>2022-01-01</lastmod></url>
      <url><loc>https://cortile.com/careers/benefits</loc><lastmod>{today}</lastmod></url>
    </urlset>
    """
    roles, children = parse_sitemap_urls(xml)
    assert children == []
    assert roles == ["https://cortile.com/careers/junior-product-engineer"]


def test_parse_sitemap_urls_handles_sitemapindex() -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <sitemap><loc>https://example.com/sitemap-pages.xml</loc></sitemap>
      <sitemap><loc>https://example.com/sitemap-careers.xml</loc></sitemap>
    </sitemapindex>
    """
    roles, children = parse_sitemap_urls(xml)
    assert roles == []
    assert children == [
        "https://example.com/sitemap-pages.xml",
        "https://example.com/sitemap-careers.xml",
    ]


def test_parse_career_page_html_refines_h1_with_og_title_and_extracts_location() -> None:
    html_doc = """<!doctype html>
    <html>
      <head>
        <meta property="og:title" content="We're hiring: Junior Product Engineer (Full Stack) at Cortile" />
      </head>
      <body>
        <h1>Product Engineer (Full Stack)</h1>
        <p>Location: London, Old Street (4-5 days a week).</p>
        <p>We build TypeScript, React, Python, and LLM software for 400k+ managed homes.
        Own problems end-to-end from customer discovery through to shipping and measuring impact.</p>
      </body>
    </html>
    """
    job = parse_career_page_html(
        company="Cortile",
        url="https://cortile.com/careers/junior-product-engineer",
        html_text=html_doc,
        vertical="ai_startup",
    )
    assert job is not None
    assert job.title == "Junior Product Engineer (Full Stack)"
    assert "London" in job.location
    assert job.ats_source == "sitemap_careers"


def test_parse_career_page_html_drops_soft_404_pages() -> None:
    closed_html = """<html><head><title>Job Not Found</title></head>
    <body><h1>Position Closed</h1><p>This position has been filled and is no longer accepting applications.
    Please check back later for other opportunities across our London and UK engineering teams.</p></body></html>"""
    assert (
        parse_career_page_html(
            company="Cortile",
            url="https://cortile.com/careers/expired",
            html_text=closed_html,
            vertical="ai_startup",
        )
        is None
    )


def test_fetch_sitemap_careers_jobs_stubbed_end_to_end(monkeypatch) -> None:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    pages = {
        "https://cortile.com/sitemap.xml": f"""<?xml version="1.0" encoding="UTF-8"?>
            <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
              <url><loc>https://cortile.com/careers/junior-product-engineer</loc><lastmod>{today}</lastmod></url>
            </urlset>""",
        "https://cortile.com/careers/junior-product-engineer": """<html><head>
            <meta property="og:title" content="We're hiring: Junior Product Engineer (Full Stack) at Cortile" />
            </head><body><h1>Product Engineer (Full Stack)</h1>
            <p>London, Old Street. Build full-stack TypeScript, React, Python, and AI workflows for managed homes
            with strong engineering ownership and automated CI/CD pipelines.</p></body></html>""",
    }
    monkeypatch.setattr("regektai.sitemap_careers._http_get_text", lambda url, timeout=10.0, **_kw: pages[url])

    jobs, err = fetch_sitemap_careers_jobs(company="Cortile", domain="cortile.com", vertical="ai_startup")
    assert err is None
    assert len(jobs) == 1
    assert jobs[0].title == "Junior Product Engineer (Full Stack)"

    board = BoardTarget(company="Cortile", ats="sitemap_careers", slug="cortile.com", vertical="ai_startup")
    via_crawler, crawler_err = fetch_board_jobs(board)
    assert crawler_err is None
    assert len(via_crawler) == 1
    assert via_crawler[0].url == "https://cortile.com/careers/junior-product-engineer"
