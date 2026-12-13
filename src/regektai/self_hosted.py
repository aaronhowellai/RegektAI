"""Zero-Chrome self-hosted FAANG+ career portal connectors (Google/DeepMind, Amazon, Apple, Netflix).

Uses public JSON APIs and SSR hydration payloads (AF_initDataCallback / __staticRouterHydrationData)
over plain HTTP GET without headless browsers.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from regektai.form_extractor import DEFAULT_USER_AGENT, strip_html
from regektai.http_transport import ExpectedKind, HttpTransport, HttpTransportError, redact_url_secrets
from regektai.models import RawATSJob, is_valid_https_url, parse_utc_datetime


def _http_get(
    url: str,
    *,
    timeout: float = 12.0,
    accept: str = "application/json, text/html;q=0.9",
    transport: HttpTransport | None = None,
    expected_kind: ExpectedKind | None = None,
) -> str:
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": accept,
        "Accept-Language": "en-GB,en;q=0.9",
    }
    if transport is not None:
        return transport.get_text(url, headers=headers, timeout=timeout, expected_kind=expected_kind)
    with HttpTransport() as client:
        return client.get_text(url, headers=headers, timeout=timeout, expected_kind=expected_kind)


# --- 1. Google & Google DeepMind (AF_initDataCallback ds:1 hydration) ---


def parse_google_careers_html(html_body: str, *, vertical: str = "junior_ai") -> list[RawATSJob]:
    """Parse Google Careers / DeepMind jobs from AF_initDataCallback ds:1 hydration JSON.

    Note: Google Careers public ds:1 entries do not include creation timestamps, so jobs
    carry posted_at=None and receive a +0.0 freshness bonus in compute_surface_score.
    """
    jobs: list[RawATSJob] = []
    for block in re.findall(r"AF_initDataCallback\((.*?)\);</script>", html_body, re.S):
        if "key: 'ds:1'" not in block[:50] and 'key: "ds:1"' not in block[:50]:
            continue
        m = re.search(r"data:(.*),\s*sideChannel:", block, re.S)
        if not m:
            continue
        try:
            payload = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        entries = payload[0] if isinstance(payload, list) and payload and isinstance(payload[0], list) else []
        for entry in entries:
            if not isinstance(entry, list) or len(entry) < 11:
                continue
            job_id = str(entry[0] or "").strip()
            title = str(entry[1] or "").strip()
            if not job_id or not title:
                continue
            org = str(entry[7] or "Google").strip() or "Google"
            company = f"Google ({org})" if org.lower() != "google" else "Google"

            locs: list[str] = []
            if isinstance(entry[9], list):
                for loc_item in entry[9]:
                    if isinstance(loc_item, list) and loc_item and loc_item[0]:
                        locs.append(str(loc_item[0]).strip())
            location = ", ".join(dict.fromkeys(locs)) or "London, UK"

            jd_chunks: list[str] = []
            for idx in (10, 3, 4):
                field = entry[idx]
                if isinstance(field, list) and len(field) >= 2 and field[1]:
                    jd_chunks.append(strip_html(str(field[1])))
                elif isinstance(field, str) and field.strip():
                    jd_chunks.append(strip_html(field))
            jd_text = "\n\n".join(c for c in jd_chunks if c)
            url = f"https://www.google.com/about/careers/applications/jobs/results/{job_id}"
            if not is_valid_https_url(url):
                continue

            jobs.append(
                RawATSJob(
                    company=company,
                    title=title,
                    location=location,
                    url=url,
                    vertical=vertical,
                    ats_source="google_careers",
                    jd_text=jd_text[:8000],
                )
            )
    return jobs


def fetch_google_careers_jobs(
    *,
    vertical: str = "junior_ai",
    queries: tuple[str, ...] = ("Software Engineer", "AI Engineer", "Solutions Engineer"),
    timeout: float = 12.0,
    transport: HttpTransport | None = None,
) -> tuple[list[RawATSJob], str | None]:
    """Fetch London/UK Google & DeepMind roles via AF_initDataCallback hydration."""
    jobs: list[RawATSJob] = []
    seen_urls: set[str] = set()
    last_err: str | None = None
    for q in queries:
        params = urlencode({"location": "London, UK", "q": q})
        url = f"https://www.google.com/about/careers/applications/jobs/results/?{params}"
        try:
            if transport is not None:
                body = _http_get(url, timeout=timeout, accept="text/html", transport=transport)
            else:
                body = _http_get(url, timeout=timeout, accept="text/html")
            for job in parse_google_careers_html(body, vertical=vertical):
                if job.url not in seen_urls:
                    seen_urls.add(job.url)
                    jobs.append(job)
        except (HttpTransportError, HTTPError, URLError, TimeoutError, OSError) as exc:
            last_err = f"Google Careers ({q}): {redact_url_secrets(str(exc))}"
    return jobs, last_err if not jobs else None


# --- 2. Amazon / AWS (amazon.jobs/en/search.json) ---


def parse_amazon_jobs_payload(
    payload: dict[str, Any],
    *,
    vertical: str = "junior_ai",
    now_utc: datetime | None = None,
) -> list[RawATSJob]:
    """Parse amazon.jobs/en/search.json response."""
    jobs: list[RawATSJob] = []
    if not isinstance(payload, dict):
        return jobs
    raw_jobs = payload.get("jobs")
    if not isinstance(raw_jobs, list):
        return jobs
    for item in raw_jobs:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        job_path = str(item.get("job_path") or "").strip()
        if not title or not job_path:
            continue
        url = f"https://www.amazon.jobs{job_path}" if job_path.startswith("/") else job_path
        if not is_valid_https_url(url):
            continue
        loc = str(item.get("normalized_location") or item.get("location") or "United Kingdom").strip()
        jd_parts = [
            strip_html(str(item.get("description_short") or "")),
            strip_html(str(item.get("description") or "")),
            strip_html(str(item.get("basic_qualifications") or "")),
            strip_html(str(item.get("preferred_qualifications") or "")),
        ]
        jd_text = "\n\n".join(p for p in jd_parts if p)
        posted_at = (
            parse_utc_datetime(item.get("posted_date"), now_utc=now_utc)
            or parse_utc_datetime(item.get("updated_time"), now_utc=now_utc)
        )
        jobs.append(
            RawATSJob(
                company="Amazon",
                title=title,
                location=loc,
                url=url,
                vertical=vertical,
                ats_source="amazon_jobs",
                jd_text=jd_text[:8000],
                posted_at=posted_at,
            )
        )
    return jobs


def fetch_amazon_jobs(
    *,
    vertical: str = "junior_ai",
    queries: tuple[str, ...] = ("software development engineer", "AI engineer"),
    timeout: float = 12.0,
    transport: HttpTransport | None = None,
) -> tuple[list[RawATSJob], str | None]:
    """Fetch UK Amazon / AWS roles via amazon.jobs public search JSON API."""
    jobs: list[RawATSJob] = []
    seen_urls: set[str] = set()
    last_err: str | None = None
    for q in queries:
        params = urlencode(
            [
                ("base_query", q),
                ("normalized_country_code[]", "GBR"),
                ("result_limit", "50"),
                ("sort", "recent"),
            ]
        )
        url = f"https://www.amazon.jobs/en/search.json?{params}"
        try:
            if transport is not None:
                raw_text = _http_get(
                    url, timeout=timeout, accept="application/json", transport=transport, expected_kind="json"
                )
            else:
                raw_text = _http_get(url, timeout=timeout, accept="application/json", expected_kind="json")
            payload = json.loads(raw_text)
            for job in parse_amazon_jobs_payload(payload, vertical=vertical):
                if job.url not in seen_urls:
                    seen_urls.add(job.url)
                    jobs.append(job)
        except (HttpTransportError, HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            last_err = f"Amazon Jobs ({q}): {redact_url_secrets(str(exc))}"
    return jobs, last_err if not jobs else None


# --- 3. Apple (jobs.apple.com __staticRouterHydrationData SSR hydration) ---


def parse_apple_jobs_html(html_body: str, *, vertical: str = "junior_ai") -> list[RawATSJob]:
    """Parse UK Apple jobs from window.__staticRouterHydrationData SSR payload."""
    marker = re.search(r"window\.__staticRouterHydrationData\s*=\s*JSON\.parse\s*\(", html_body)
    if not marker:
        return []
    idx = marker.end()
    while idx < len(html_body) and html_body[idx].isspace():
        idx += 1
    try:
        raw_str, _ = json.JSONDecoder().raw_decode(html_body, idx)
        data = json.loads(raw_str) if isinstance(raw_str, str) else raw_str
    except (json.JSONDecodeError, ValueError, TypeError):
        return []

    if not isinstance(data, dict):
        return []
    raw_loader = data.get("loaderData")
    loader = raw_loader if isinstance(raw_loader, dict) else {}
    raw_search = loader.get("search")
    search_block = raw_search if isinstance(raw_search, dict) else {}
    results = search_block.get("searchResults")
    if not isinstance(results, list):
        return []
    jobs: list[RawATSJob] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        title = str(item.get("postingTitle") or "").strip()
        pos_id = str(item.get("positionId") or "").strip()
        slug = str(item.get("transformedPostingTitle") or "").strip()
        if not title or not pos_id:
            continue
        url = f"https://jobs.apple.com/en-gb/details/{pos_id}/{slug}" if slug else f"https://jobs.apple.com/en-gb/details/{pos_id}"
        if not is_valid_https_url(url):
            continue
        locs: list[str] = []
        raw_locs = item.get("locations")
        if isinstance(raw_locs, list):
            for loc_obj in raw_locs:
                if isinstance(loc_obj, dict):
                    name = str(loc_obj.get("name") or loc_obj.get("city") or "").strip()
                    country = str(loc_obj.get("countryName") or "").strip()
                    combined = ", ".join(p for p in (name, country) if p)
                    if combined and combined not in locs:
                        locs.append(combined)
        location = "; ".join(locs) or "United Kingdom"
        team_obj = item.get("team")
        team_name = str(team_obj.get("teamName") or "").strip() if isinstance(team_obj, dict) else ""
        summary = strip_html(str(item.get("jobSummary") or ""))
        jd_text = f"Team: {team_name}\n\n{summary}".strip() if team_name else summary
        posted_at = (
            parse_utc_datetime(item.get("postDateInGMT"))
            or parse_utc_datetime(item.get("postingDate"))
        )
        jobs.append(
            RawATSJob(
                company="Apple",
                title=title,
                location=location,
                url=url,
                vertical=vertical,
                ats_source="apple_jobs",
                jd_text=jd_text[:8000],
                posted_at=posted_at,
            )
        )
    return jobs


def fetch_apple_jobs(
    *,
    vertical: str = "junior_ai",
    queries: tuple[str, ...] = ("software engineer", "machine learning"),
    timeout: float = 12.0,
    transport: HttpTransport | None = None,
) -> tuple[list[RawATSJob], str | None]:
    """Fetch UK Apple roles via SSR __staticRouterHydrationData."""
    jobs: list[RawATSJob] = []
    seen_urls: set[str] = set()
    last_err: str | None = None
    for q in queries:
        params = urlencode({"location": "united-kingdom-GBR", "search": q})
        url = f"https://jobs.apple.com/en-gb/search?{params}"
        try:
            if transport is not None:
                body = _http_get(url, timeout=timeout, accept="text/html", transport=transport)
            else:
                body = _http_get(url, timeout=timeout, accept="text/html")
            for job in parse_apple_jobs_html(body, vertical=vertical):
                if job.url not in seen_urls:
                    seen_urls.add(job.url)
                    jobs.append(job)
        except (HttpTransportError, HTTPError, URLError, TimeoutError, OSError) as exc:
            last_err = f"Apple Jobs ({q}): {redact_url_secrets(str(exc))}"
    return jobs, last_err if not jobs else None


# --- 4. Netflix (explore.jobs.netflix.net Eightfold JSON API) ---


def parse_netflix_jobs_payload(payload: dict[str, Any], *, vertical: str = "junior_ai") -> list[RawATSJob]:
    """Parse Netflix Eightfold /api/apply/v2/jobs JSON payload.

    Note: Netflix public Eightfold payloads do not expose immutable creation timestamps,
    so jobs carry posted_at=None and receive a +0.0 freshness bonus in compute_surface_score.
    """
    jobs: list[RawATSJob] = []
    if not isinstance(payload, dict):
        return jobs
    raw_positions = payload.get("positions")
    if not isinstance(raw_positions, list):
        return jobs
    for item in raw_positions:
        if not isinstance(item, dict):
            continue
        title = str(item.get("name") or "").strip()
        pid = str(item.get("id") or "").strip()
        url = str(item.get("canonicalPositionUrl") or (f"https://explore.jobs.netflix.net/careers/job/{pid}" if pid else "")).strip()
        if not title or not is_valid_https_url(url):
            continue
        locs = item.get("locations") or []
        loc = ", ".join(str(x).strip() for x in locs if x) if isinstance(locs, list) and locs else str(item.get("location") or "United Kingdom").strip()
        dept = str(item.get("department") or "").strip()
        desc = strip_html(str(item.get("job_description") or ""))
        jd_text = f"Department: {dept}\n\n{desc}".strip() if dept else desc
        jobs.append(
            RawATSJob(
                company="Netflix",
                title=title,
                location=loc,
                url=url,
                vertical=vertical,
                ats_source="netflix_jobs",
                jd_text=jd_text[:8000],
            )
        )
    return jobs


def fetch_netflix_jobs(
    *,
    vertical: str = "junior_ai",
    timeout: float = 12.0,
    transport: HttpTransport | None = None,
) -> tuple[list[RawATSJob], str | None]:
    """Fetch UK Netflix roles via explore.jobs.netflix.net public JSON API."""
    params = urlencode({"domain": "netflix.com", "location": "United Kingdom", "query": "engineer", "num": "30"})
    url = f"https://explore.jobs.netflix.net/api/apply/v2/jobs?{params}"
    try:
        if transport is not None:
            raw_text = _http_get(
                url, timeout=timeout, accept="application/json", transport=transport, expected_kind="json"
            )
        else:
            raw_text = _http_get(url, timeout=timeout, accept="application/json", expected_kind="json")
        payload = json.loads(raw_text)
        return parse_netflix_jobs_payload(payload, vertical=vertical), None
    except (HttpTransportError, HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        return [], f"Netflix Jobs: {redact_url_secrets(str(exc))}"
