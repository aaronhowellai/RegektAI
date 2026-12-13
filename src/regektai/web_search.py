"""Direct-company web search connector (Brave Search API primary + Serper.dev graceful backup).

Targets smaller UK/London/Bristol/Cambridge/EMEA-Remote companies that host roles on
their own /careers or /jobs pages instead of major hosted ATS platforms.
Applies a 3-layer deterministic filter (domain blocklist -> career path check -> HTML
JobPosting / form / freshness verification) so only genuine direct company job pages enter Stage 1.
"""

from __future__ import annotations

import html
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse

from pydantic import BaseModel

from regektai.form_extractor import DEFAULT_USER_AGENT, WAF_OR_CLOSED_MARKERS, strip_html
from regektai.http_transport import HttpTransport, HttpTransportError, redact_url_secrets
from regektai.models import RawATSJob, is_valid_https_url, parse_utc_datetime

# Concise inline -site: exclusions appended to search queries so aggregators don't crowd out direct company pages
# (Brave Web Search limit: 600 chars / 75 words per query)
SEARCH_SITE_EXCLUSIONS = (
    "-site:devitjobs.uk -site:bebee.com -site:resumebuilder.careers -site:placed-app.com "
    "-site:linkedin.com -site:indeed.co.uk -site:reed.co.uk -site:totaljobs.com "
    "-site:glassdoor.co.uk -site:targetjobs.co.uk"
)

# Default UK/EMEA query vectors targeting direct company career pages (past 2 months)
DEFAULT_DIRECT_QUERIES: tuple[str, ...] = (
    f'("AI Engineer" OR "GenAI Engineer" OR "LLM Engineer" OR "Agentic Engineer" OR "Forward Deployed Engineer" OR "Member of Technical Staff") ("London" OR "Bristol" OR "UK Remote") (inurl:careers OR inurl:jobs) {SEARCH_SITE_EXCLUSIONS}',
    f'("Full Stack Engineer" OR "Backend Engineer" OR "Python Engineer" OR "TypeScript Engineer" OR "Software Developer") ("Python" OR "TypeScript") ("London" OR "Bristol") (inurl:careers OR inurl:jobs) {SEARCH_SITE_EXCLUSIONS}',
    f'("Product Engineer" OR "Design Engineer" OR "Automation Engineer" OR "Solutions Engineer") ("Python" OR "FastAPI" OR "TypeScript" OR "React") ("London" OR "Bristol" OR "Cambridge") (inurl:careers OR inurl:jobs) {SEARCH_SITE_EXCLUSIONS}',
    f'("Junior Software Engineer" OR "Junior Product Engineer" OR "Graduate Software Engineer" OR "Associate Software Engineer" OR "Software Developer") ("Python" OR "TypeScript") ("London" OR "Bristol" OR "UK") -Senior -Staff -Principal -Lead -Manager (inurl:careers OR inurl:jobs) {SEARCH_SITE_EXCLUSIONS}',
)

# Domains to exclude: job boards, aggregators, recruitment agencies, social sites, and hosted ATS
BLOCKED_DOMAINS: tuple[str, ...] = (
    "linkedin.com",
    "indeed.com",
    "indeed.co.uk",
    "reed.co.uk",
    "totaljobs.com",
    "cwjobs.co.uk",
    "glassdoor.com",
    "glassdoor.co.uk",
    "adzuna.co.uk",
    "adzuna.com",
    "cv-library.co.uk",
    "jobsite.co.uk",
    "monster.co.uk",
    "monster.com",
    "ziprecruiter.com",
    "ziprecruiter.co.uk",
    "simplyhired.co.uk",
    "simplyhired.com",
    "jooble.org",
    "talent.com",
    "otta.com",
    "welcometothejungle.com",
    "wellfound.com",
    "builtin.com",
    "builtinlondon.uk",
    "foorilla.com",
    "efinancialcareers.co.uk",
    "efinancialcareers.com",
    "remotive.com",
    "remoteok.com",
    "remoteitjobs.app",
    "targetjobs.co.uk",
    "resumebuilder.careers",
    "devitjobs.uk",
    "bebee.com",
    "placed-app.com",
    "dataengineeringjobs.co.uk",
    "roboticsjobs.co.uk",
    "medicaltechnologyjobs.co.uk",
    "grb.uk.com",
    "metaintro.com",
    "visajobsworldwide.com",
    "haystackapp.io",
    "civiljobs.co.uk",
    "devsunite.com",
    "jobs.ac.uk",
    "weworkremotely.com",
    "workatastartup.com",
    "ycombinator.com",
    "hays.co.uk",
    "michaelpage.co.uk",
    "robertwalters.co.uk",
    "harnham.com",
    "oliverbernard.com",
    "hunterbond.com",
    "randstad.co.uk",
    "adecco.co.uk",
    "glassdoor.",
    "ashbyhq.com",
    "greenhouse.io",
    "lever.co",
    "workable.com",
    "pinpointhq.com",
    "smartrecruiters.com",
    "teamtailor.com",
    "recruitee.com",
    "personio.de",
    "myworkdayjobs.com",
    "dayforcehcm.com",
    "successfactors.com",
    "successfactors.eu",
    "oraclecloud.com",
    "icims.com",
    "taleo.net",
    "bamboohr.com",
    "ats.rippling.com",
    "jobs.gem.com",
    "eploy.net",
    "tribepad.com",
    "oleeo.com",
    "jobtrain.co.uk",
    "app.beapplied.com",
    "talosats.com",
    "hireserve.com",
    "homerun.co",
    "jobylon.com",
    "softgarden.io",
    "github.com",
    "reddit.com",
    "medium.com",
    "substack.com",
    "youtube.com",
    "x.com",
    "twitter.com",
    "facebook.com",
)

CAREER_PATH_RE = re.compile(
    r"/(?:careers?|jobs?|vacancies|roles?|positions?|join-us|work-with-us|hiring|opportunities)/.+",
    re.IGNORECASE,
)

EXCLUDED_PATH_RE = re.compile(
    r"/(?:blog|news|press|articles?|tag|category|categories|author|search|login|signin|signup|privacy|terms|all-jobs|open-positions|locations?)(?:/|$)",
    re.IGNORECASE,
)

JD_SIGNAL_RE = re.compile(
    r"\b(?:responsibilities|requirements|what you(?:'ll| will) do|about the role|qualifications|apply now|submit application|experience with)\b",
    re.IGNORECASE,
)


class SearchHit(BaseModel):
    title: str
    url: str
    snippet: str = ""
    provider: str = ""


def _normalize_url_host(url: str) -> str:
    """Extract and normalize the hostname of a URL using urlparse().hostname."""
    try:
        host = (urlparse(url).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return ""
    return host.removeprefix("www.")


def is_direct_company_url(url: str) -> bool:
    """Return True only if the URL looks like a specific direct company career/job page (not a job board)."""
    if not is_valid_https_url(url):
        return False
    parsed = urlparse(url)
    host = _normalize_url_host(url)
    if not host:
        return False
    if any(host == b or host.endswith(f".{b}") or (b.endswith(".") and b in host) for b in BLOCKED_DOMAINS):
        return False
    path = parsed.path or ""
    if EXCLUDED_PATH_RE.search(path):
        return False
    if not CAREER_PATH_RE.search(path):
        return False
    # Reject bare /careers/ or /jobs/ index pages with no role slug
    trimmed = path.strip("/")
    parts = [p for p in trimmed.split("/") if p]
    if len(parts) < 2:
        return False
    return True


def _rolling_brave_freshness(days: int = 60) -> str:
    """Return a Brave Search custom date-range freshness value (YYYY-MM-DDtoYYYY-MM-DD) for the past N days."""
    today = datetime.now(timezone.utc).date()
    start = today - timedelta(days=days)
    return f"{start.isoformat()}to{today.isoformat()}"


def _query_brave(
    query: str,
    *,
    api_key: str,
    count: int = 20,
    offset: int = 0,
    freshness: str | None = None,
    timeout: float = 10.0,
    transport: HttpTransport | None = None,
) -> list[SearchHit]:
    effective_freshness = freshness or _rolling_brave_freshness(60)
    params_dict: dict[str, Any] = {"q": query, "freshness": effective_freshness, "country": "GB", "count": count}
    if offset > 0:
        params_dict["offset"] = offset
    params = urlencode(params_dict)
    url = f"https://api.search.brave.com/res/v1/web/search?{params}"
    headers = {
        "Accept": "application/json",
        "X-Subscription-Token": api_key,
        "User-Agent": DEFAULT_USER_AGENT,
    }
    if transport is not None:
        data = transport.get_json(url, headers=headers, timeout=timeout)
    else:
        with HttpTransport() as client:
            data = client.get_json(url, headers=headers, timeout=timeout)
    web_obj = data.get("web") if isinstance(data, dict) else {}
    raw_results = web_obj.get("results") if isinstance(web_obj, dict) else []
    results = raw_results if isinstance(raw_results, list) else []
    return [
        SearchHit(
            title=str(r.get("title") or "").strip(),
            url=str(r.get("url") or "").strip(),
            snippet=str(r.get("description") or "").strip(),
            provider="brave",
        )
        for r in results
        if isinstance(r, dict) and r.get("url")
    ]


def _query_serper(
    query: str,
    *,
    api_key: str,
    count: int = 20,
    tbs: str = "qdr:m2",
    timeout: float = 10.0,
    transport: HttpTransport | None = None,
) -> list[SearchHit]:
    payload = {"q": query, "gl": "gb", "tbs": tbs, "num": count}
    headers = {
        "Content-Type": "application/json",
        "X-API-KEY": api_key,
        "User-Agent": DEFAULT_USER_AGENT,
    }
    if transport is not None:
        data = transport.post_json("https://google.serper.dev/search", payload, headers=headers, timeout=timeout)
    else:
        with HttpTransport() as client:
            data = client.post_json("https://google.serper.dev/search", payload, headers=headers, timeout=timeout)
    raw_results = data.get("organic") if isinstance(data, dict) else []
    results = raw_results if isinstance(raw_results, list) else []
    return [
        SearchHit(
            title=str(r.get("title") or "").strip(),
            url=str(r.get("link") or "").strip(),
            snippet=str(r.get("snippet") or "").strip(),
            provider="serper",
        )
        for r in results
        if isinstance(r, dict) and r.get("link")
    ]


def _extract_jobposting_jsonld(html_body: str) -> dict[str, Any] | None:
    """Extract Schema.org JobPosting JSON-LD object if present."""
    for m in re.finditer(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html_body, re.S | re.I):
        raw = m.group(1).strip()
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        items = parsed if isinstance(parsed, list) else [parsed]
        for obj in items:
            if not isinstance(obj, dict):
                continue
            if obj.get("@type") == "JobPosting":
                return obj
            if isinstance(obj.get("@graph"), list):
                for node in obj["@graph"]:
                    if isinstance(node, dict) and node.get("@type") == "JobPosting":
                        return node
    return None


def _is_fresh_date(date_str: str | None, max_age_days: int = 62) -> bool:
    if not date_str:
        return True
    m = re.search(r"(\d{4}-\d{2}-\d{2})", str(date_str))
    if not m:
        return True
    try:
        posted = datetime.strptime(m.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - posted) <= timedelta(days=max_age_days)
    except ValueError:
        return True


def _infer_company_from_host(url: str) -> str:
    host = _normalize_url_host(url)
    base = host.split(".")[0] if host else ""
    return base.replace("-", " ").title()


def _fetch_html(
    url: str,
    timeout: float = 10.0,
    *,
    transport: HttpTransport | None = None,
) -> tuple[int, str]:
    headers = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "text/html,*/*"}
    if transport is not None:
        resp = transport.get(url, headers=headers, timeout=timeout, raise_for_status=False)
    else:
        with HttpTransport() as client:
            resp = client.get(url, headers=headers, timeout=timeout, raise_for_status=False)
    return int(resp.status_code), resp.text if resp.status_code < 400 else ""


def verify_and_parse_company_job(
    hit: SearchHit,
    *,
    vertical: str,
    timeout: float = 10.0,
    max_age_days: int = 14,
    transport: HttpTransport | None = None,
) -> RawATSJob | None:
    """Fetch a candidate direct-company URL and return a RawATSJob only if verified as a live job page."""
    if not is_valid_https_url(hit.url):
        return None
    try:
        if transport is not None:
            status, body = _fetch_html(hit.url, timeout=timeout, transport=transport)
        else:
            status, body = _fetch_html(hit.url, timeout=timeout)
    except (HttpTransportError, URLError, TimeoutError, OSError):
        return None
    if status != 200 or not body:
        return None
    lower = body.lower()
    if any(marker in lower for marker in WAF_OR_CLOSED_MARKERS):
        return None

    # Path A: Structured Schema.org JobPosting JSON-LD (highest precision + exact datePosted)
    jp = _extract_jobposting_jsonld(body)
    if jp:
        if not _is_fresh_date(jp.get("datePosted"), max_age_days=max_age_days):
            return None
        title = str(jp.get("title") or hit.title).strip()
        org = jp.get("hiringOrganization")
        company = (
            str(org.get("name") or "").strip()
            if isinstance(org, dict)
            else _infer_company_from_host(hit.url)
        ) or _infer_company_from_host(hit.url)

        loc_parts: list[str] = []
        jloc = jp.get("jobLocation")
        loc_items = jloc if isinstance(jloc, list) else ([jloc] if isinstance(jloc, dict) else [])
        for loc in loc_items:
            addr = loc.get("address") if isinstance(loc, dict) else None
            if isinstance(addr, dict):
                for k in ("addressLocality", "addressRegion", "addressCountry"):
                    if addr.get(k):
                        loc_parts.append(str(addr[k]))
        if str(jp.get("jobLocationType") or "").upper() == "TELECOMMUTE":
            loc_parts.append("Remote")
        location = ", ".join(dict.fromkeys(loc_parts)) or "United Kingdom"
        jd_text = strip_html(str(jp.get("description") or ""))
        if len(jd_text) < 120:
            jd_text = strip_html(body)[:6000]
        posted_at = parse_utc_datetime(jp.get("datePosted"))
        return RawATSJob(
            company=company,
            title=title,
            location=location,
            url=hit.url,
            vertical=vertical,
            jd_text=jd_text[:8000],
            ats_source="web_search_direct",
            posted_at=posted_at,
        )

    # Path B: Plain SSR HTML verification (must have apply mechanism + real JD signals)
    has_apply = bool(re.search(r"<form\b|mailto:|<iframe[^>]+(?:greenhouse|ashby|lever|workable)", body, re.I))
    plain = strip_html(body)
    if not has_apply or not JD_SIGNAL_RE.search(plain) or len(plain) < 300:
        return None

    # Extract clean <title> fallback
    m_title = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
    raw_title = html.unescape(m_title.group(1)).strip() if m_title else hit.title
    title = re.split(r"\s*[|\-\u2013]\s*", raw_title)[0].strip() or hit.title
    company = _infer_company_from_host(hit.url)

    loc_match = re.search(r"\b(London|Bristol|Cambridge|United Kingdom|UK Remote|EMEA Remote|Remote)\b", plain, re.I)
    location = loc_match.group(1) if loc_match else "United Kingdom"

    return RawATSJob(
        company=company,
        title=title,
        location=location,
        url=hit.url,
        vertical=vertical,
        jd_text=plain[:8000],
        ats_source="web_search_direct",
    )


def search_direct_company_jobs(
    *,
    vertical: str = "ai_startup",
    queries: tuple[str, ...] = DEFAULT_DIRECT_QUERIES,
    timeout: float = 10.0,
    count_per_page: int = 20,
    pages_per_query: int = 2,
    max_pages_to_verify: int = 40,
    request_delay_s: float = 1.1,
    transport: HttpTransport | None = None,
) -> tuple[list[RawATSJob], str | None]:
    """Run past-month UK search via Brave (primary, paginated) with graceful failover to Serper (backup)."""
    import time

    brave_key = os.getenv("BRAVE_SEARCH_API_KEY", "").strip()
    serper_key = os.getenv("SERPER_API_KEY", "").strip()
    if not brave_key and not serper_key:
        return [], None  # Graceful opt-in skip when no search API keys are configured

    hits: list[SearchHit] = []
    seen_urls: set[str] = set()
    brave_tripped = not bool(brave_key)
    brave_calls = 0
    last_err: str | None = None

    for q in queries:
        batch: list[SearchHit] = []
        if not brave_tripped:
            for offset in range(max(1, pages_per_query)):
                if brave_calls > 0 and request_delay_s > 0:
                    time.sleep(request_delay_s)
                brave_calls += 1
                try:
                    if transport is not None:
                        page_hits = _query_brave(
                            q,
                            api_key=brave_key,
                            count=count_per_page,
                            offset=offset,
                            timeout=timeout,
                            transport=transport,
                        )
                    else:
                        page_hits = _query_brave(
                            q,
                            api_key=brave_key,
                            count=count_per_page,
                            offset=offset,
                            timeout=timeout,
                        )
                except (HttpTransportError, HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
                    brave_tripped = True
                    msg = redact_url_secrets(str(exc)).replace(brave_key, "REDACTED")
                    last_err = f"Brave primary failed ({msg}); failing over to Serper backup"
                    break
                batch.extend(page_hits)
                if len(page_hits) < count_per_page:
                    break
        if not batch and serper_key:
            try:
                if transport is not None:
                    batch = _query_serper(
                        q, api_key=serper_key, count=count_per_page, timeout=timeout, transport=transport
                    )
                else:
                    batch = _query_serper(q, api_key=serper_key, count=count_per_page, timeout=timeout)
                last_err = None
            except (HttpTransportError, HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
                msg = redact_url_secrets(str(exc)).replace(serper_key, "REDACTED")
                last_err = f"Serper backup failed ({msg})"

        for h in batch:
            norm_url = h.url.split("#")[0].rstrip("/")
            if norm_url not in seen_urls and is_direct_company_url(h.url):
                seen_urls.add(norm_url)
                hits.append(h)

    candidates = hits[:max_pages_to_verify]
    verified_jobs: list[RawATSJob] = []
    if candidates:
        def _verify_one(h: SearchHit) -> RawATSJob | None:
            if transport is not None:
                return verify_and_parse_company_job(h, vertical=vertical, timeout=timeout, transport=transport)
            return verify_and_parse_company_job(h, vertical=vertical, timeout=timeout)

        with ThreadPoolExecutor(max_workers=min(8, len(candidates))) as pool:
            for job in pool.map(_verify_one, candidates):
                if job is not None:
                    verified_jobs.append(job)

    return verified_jobs, last_err if not verified_jobs else None
