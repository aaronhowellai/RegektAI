"""Google Jobs connector via SerpApi (engine=google_jobs) with 2-hop direct company/ATS URL resolution.

Hop 1: Ranks SerpApi's structured `apply_options[]` to prefer direct company career pages and
       official public ATS platforms (Ashby, Greenhouse, Lever, Workable, Pinpoint, Teamtailor, etc.).
Hop 2: When `apply_options[]` only lists a non-walled job board, performs a single robots.txt-compliant
       HTTP GET to unwrap any outbound "Apply on company site" or official ATS link.
       Auth-walled/WAF-gated boards (LinkedIn, Indeed, Glassdoor, Reed, etc.) are never scraped.
"""

from __future__ import annotations

import html
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse
from urllib.robotparser import RobotFileParser

from regektai.form_extractor import DEFAULT_USER_AGENT, WAF_OR_CLOSED_MARKERS
from regektai.http_transport import (
    HttpStatusError,
    HttpTransport,
    HttpTransportError,
    SSRFBlockedError,
    redact_url_secrets,
)
from regektai.models import RawATSJob, is_valid_https_url, parse_utc_datetime

# 5 UK queries/run = ~150 SerpApi calls/month on daily 7-day schedule (inside 250/month free tier)
DEFAULT_GOOGLE_JOBS_QUERIES: tuple[tuple[str, str], ...] = (
    ("AI Engineer OR GenAI Engineer OR LLM Engineer OR Agentic Engineer OR Forward Deployed Engineer", "London, England, United Kingdom"),
    ("Junior Software Engineer OR Graduate Software Engineer OR Software Developer Python TypeScript", "London, England, United Kingdom"),
    ("Full Stack Engineer OR Backend Engineer OR Python Engineer OR TypeScript Engineer", "London, England, United Kingdom"),
    ("Product Engineer OR Design Engineer OR Member of Technical Staff OR AI Solutions Engineer", "London, England, United Kingdom"),
    ("Software Engineer OR Software Developer OR Python Engineer OR AI Engineer", "Bristol, England, United Kingdom"),
)

OFFICIAL_ATS_DOMAINS: tuple[str, ...] = (
    # Core public-API startup / scaleup ATS platforms
    "ashbyhq.com",
    "greenhouse.io",
    "lever.co",
    "workable.com",
    "pinpointhq.com",
    "teamtailor.com",
    "recruitee.com",
    "smartrecruiters.com",
    "personio.de",
    "bamboohr.com",
    "breezy.hr",
    "applytojob.com",
    "ats.rippling.com",
    "jobs.gem.com",
    "dover.com",
    # Global enterprise HCM / ATS suites
    "myworkdayjobs.com",
    "dayforcehcm.com",
    "successfactors.com",
    "successfactors.eu",
    "oraclecloud.com",
    "taleo.net",
    "icims.com",
    "avature.net",
    "phenompeople.com",
    "eightfold.ai",
    "jobvite.com",
    "ultipro.com",
    "ukg.com",
    # UK & European enterprise / scaleup ATS platforms
    "eploy.net",
    "tribepad.com",
    "oleeo.com",
    "jobtrain.co.uk",
    "app.beapplied.com",
    "talosats.com",
    "hireserve.com",
    "zohorecruit.eu",
    "zohorecruit.com",
    "cezanneondemand.com",
    "homerun.co",
    "jobylon.com",
    "softgarden.io",
)

WALLED_BOARD_DOMAINS: tuple[str, ...] = (
    "linkedin.com",
    "indeed.com",
    "indeed.co.uk",
    "glassdoor.com",
    "glassdoor.co.uk",
    "reed.co.uk",
    "totaljobs.com",
    "cwjobs.co.uk",
    "cv-library.co.uk",
    "monster.co.uk",
    "monster.com",
    "ziprecruiter.com",
    "ziprecruiter.co.uk",
    "simplyhired.co.uk",
    "simplyhired.com",
    "efinancialcareers.co.uk",
    "efinancialcareers.com",
    "builtin.com",
    "builtinlondon.uk",
    "wellfound.com",
    "otta.com",
    "welcometothejungle.com",
)

KNOWN_AGGREGATOR_DOMAINS: tuple[str, ...] = (
    "adzuna.co.uk",
    "adzuna.com",
    "jooble.org",
    "talent.com",
    "bebee.com",
    "devitjobs.uk",
    "placed-app.com",
    "resumebuilder.careers",
    "targetjobs.co.uk",
    "grb.uk.com",
    "foorilla.com",
    "remotive.com",
    "remoteok.com",
    "remoteitjobs.app",
    "weworkremotely.com",
    "metaintro.com",
    "visajobsworldwide.com",
    "haystackapp.io",
    "civiljobs.co.uk",
    "devsunite.com",
    "jobs.ac.uk",
    "dataengineeringjobs.co.uk",
    "dataanalystjobs.co.uk",
    "roboticsjobs.co.uk",
    "medicaltechnologyjobs.co.uk",
    "jobleads.com",
    "jobilize.com",
    "studysmarter.co.uk",
    "gravityer.com",
    "jobs24.co.uk",
    "jobserve.com",
    "technojobs.co.uk",
    "itjobswatch.co.uk",
    "jobtensor.com",
    "whatjobs.com",
    "jobrapido.com",
    "neuvoo.co.uk",
    "careerjet.co.uk",
    "hays.co.uk",
    "michaelpage.co.uk",
    "robertwalters.co.uk",
    "harnham.com",
    "oliverbernard.com",
    "randstad.co.uk",
    "adecco.co.uk",
)

SOCIAL_OR_IGNORE_DOMAINS: tuple[str, ...] = (
    "google.com",
    "google.co.uk",
    "facebook.com",
    "twitter.com",
    "x.com",
    "instagram.com",
    "youtube.com",
    "tiktok.com",
    "apple.com",
    "play.google.com",
    "trustpilot.com",
)

TRACKING_PARAMS: frozenset[str] = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "gh_src",
        "ref",
        "source",
        "fbclid",
        "gclid",
        "trk",
        "rx_campaign",
        "rx_group",
        "rx_job",
        "rx_medium",
        "rx_r",
        "rx_source",
        "rx_ts",
    }
)

APPLY_ANCHOR_RE = re.compile(
    r"\b(?:apply(?:\s+now|\s+on\s+company|\s+directly|\s+here)?|company\s+(?:site|website|careers)|original\s+job|view\s+on\s+company)\b",
    re.IGNORECASE,
)

HREF_RE = re.compile(r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)

# Heuristic for unknown third-party job boards whose domain name contains job/career board keywords
GENERIC_JOB_BOARD_HOST_RE = re.compile(
    r"(?:^|\.)(?:[a-z0-9-]*(?:job|jobs|career|careers|hiring|vacancy|vacancies|recruit|talent|work|apply)[a-z0-9-]*)\.[a-z]{2,}(?:\.[a-z]{2})?$",
    re.IGNORECASE,
)

# Recruitment / staffing agency company names (not direct employers)
RECRUITMENT_AGENCY_RE = re.compile(
    r"\b(?:recruitment|recruiting|staffing|resourcing|headhunting|talent\s+solutions|noir\s+careers|search\s*&\s*selection|executive\s+search)\b",
    re.IGNORECASE,
)

# Soft-404 / expired job posting signals on live destination pages
SOFT_404_MARKERS: tuple[str, ...] = (
    "job not found",
    "position not found",
    "page not found",
    "404 not found",
    "this job has expired",
    "job has expired",
    "job is no longer available",
    "no longer available",
    "no longer accepting applications",
    "position has been filled",
    "role has been filled",
    "posting has closed",
    "sorry, this job",
)


def _normalize_host(host: str) -> str:
    """Normalize a hostname without mangling domains starting with 'w' or honoring userinfo/ports."""
    cleaned = (host or "").strip().lower()
    if not cleaned:
        return ""
    if "://" in cleaned:
        try:
            cleaned = (urlparse(cleaned).hostname or "").strip().lower()
        except ValueError:
            return ""
    else:
        if "@" in cleaned:
            cleaned = cleaned.rsplit("@", 1)[-1]
        if ":" in cleaned and not cleaned.startswith("["):
            cleaned = cleaned.split(":", 1)[0]
    return cleaned.rstrip(".").removeprefix("www.")


def _normalize_url_host(url: str) -> str:
    """Extract and normalize the hostname of a URL using urlparse().hostname."""
    try:
        host = (urlparse(url).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return ""
    return host.removeprefix("www.")


def is_recruitment_agency(company: str) -> bool:
    """Return True if the listed company name looks like a third-party recruitment agency."""
    return bool(RECRUITMENT_AGENCY_RE.search(company or ""))


def _is_generic_board_host(host: str, company: str = "") -> bool:
    """Detect unknown job-board domains (e.g. jobilize.com) while allowing company subdomains like jobs.gsk.com."""
    h = _normalize_host(host)
    parts = h.split(".")
    # Allow official company subdomains like jobs.gsk.com or careers.monzo.com when root matches company
    root = parts[-3] if len(parts) >= 3 and parts[-2] in ("co", "org", "ac", "gov") else (parts[-2] if len(parts) >= 2 else h)
    comp_tokens = _company_tokens(company) if company else []
    if comp_tokens and any(tok in root for tok in comp_tokens):
        return False
    # If the root domain itself contains generic job-board keywords (jobilize, jobleads, etc.), treat as Tier 3 board
    return bool(re.search(r"(?:job|career|hiring|vacanc|recruit|talent)", root, re.IGNORECASE))


def _looks_like_bare_index_path(url: str) -> bool:
    """Return True if a URL redirected to a bare homepage or generic /jobs/ /careers/ index."""
    path = (urlparse(url).path or "").strip("/")
    if not path:
        return True
    parts = [p.lower() for p in path.split("/") if p]
    if len(parts) == 1 and parts[0] in ("jobs", "job", "careers", "career", "vacancies", "search", "en", "uk", "gb"):
        return True
    return False


def _host_matches(host: str, domains: tuple[str, ...]) -> bool:
    h = _normalize_host(host)
    return any(h == d or h.endswith(f".{d}") for d in domains)


def clean_apply_url(url: str) -> str:
    """Unwrap google.com/url redirects and strip noisy tracking parameters for clean dedup."""
    raw = html.unescape(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        hostname = (parsed.hostname or "").lower()
    except ValueError:
        return ""
    if (hostname == "google.com" or hostname.endswith(".google.com")) and parsed.path == "/url":
        qs = parse_qs(parsed.query)
        target = (qs.get("q") or qs.get("url") or [""])[0]
        if target.startswith(("http://", "https://")):
            try:
                parsed = urlparse(target)
                hostname = (parsed.hostname or "").lower()
            except ValueError:
                return ""
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not hostname:
        return ""
    # Strip tracking query params while preserving meaningful IDs (e.g. gh_jid, job_id)
    qs_pairs = parse_qs(parsed.query, keep_blank_values=False)
    kept = {k: v for k, v in qs_pairs.items() if k.lower() not in TRACKING_PARAMS}
    clean_query = urlencode(kept, doseq=True) if kept else ""
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", clean_query, ""))


def classify_apply_url(url: str, company: str = "") -> int:
    """Rank an apply URL: 1=direct company site, 2=official ATS, 3=non-walled board, 4=walled/ignored."""
    host = _normalize_url_host(url)
    if not host or _host_matches(host, SOCIAL_OR_IGNORE_DOMAINS):
        return 4
    if _host_matches(host, OFFICIAL_ATS_DOMAINS):
        return 2
    if _host_matches(host, WALLED_BOARD_DOMAINS):
        return 4
    if _host_matches(host, KNOWN_AGGREGATOR_DOMAINS):
        return 3
    if _is_generic_board_host(host, company=company):
        return 3
    return 1


def verify_live_job_url(
    url: str,
    company: str = "",
    *,
    timeout: float = 8.0,
    transport: HttpTransport | None = None,
) -> tuple[bool, str, str]:
    """Verify a resolved apply URL is live (HTTP 200), not a soft-404/expired role, and not an aggregator redirect.

    Returns (is_valid, final_clean_url, reason).
    """
    try:
        if transport is not None:
            final_url, body = _fetch_board_page(url, timeout=timeout, transport=transport)
        else:
            final_url, body = _fetch_board_page(url, timeout=timeout)
    except HttpStatusError as exc:
        if exc.status_code in (404, 410):
            return False, url, f"HTTP {exc.status_code} (dead posting)"
        if exc.status_code >= 500:
            return False, url, f"HTTP {exc.status_code} (server error)"
        if classify_apply_url(url, company=company) == 2:
            return True, url, f"ATS HTTP {exc.status_code} (assumed live)"
        return False, url, f"HTTP {exc.status_code} (blocked/unverifiable)"
    except HTTPError as exc:
        if exc.code in (404, 410):
            return False, url, f"HTTP {exc.code} (dead posting)"
        if exc.code >= 500:
            return False, url, f"HTTP {exc.code} (server error)"
        # 403/429 WAF on a known official ATS or verified company site: fail-open only for official ATS
        if classify_apply_url(url, company=company) == 2:
            return True, url, f"ATS HTTP {exc.code} (assumed live)"
        return False, url, f"HTTP {exc.code} (blocked/unverifiable)"
    except (HttpTransportError, URLError, TimeoutError, OSError) as exc:
        return False, url, f"Network error ({redact_url_secrets(str(exc))})"

    final_clean = clean_apply_url(final_url) or url
    final_tier = classify_apply_url(final_clean, company=company)
    if final_tier >= 3:
        return False, final_clean, f"Redirected to aggregator/board (tier {final_tier})"
    if _looks_like_bare_index_path(final_clean):
        return False, final_clean, "Redirected to bare homepage or careers index (soft-404)"

    low = (body or "").lower()
    for marker in SOFT_404_MARKERS:
        if marker in low:
            return False, final_clean, f"Soft-404 / expired marker: {marker!r}"
    return True, final_clean, "ok"


def _company_tokens(company: str) -> list[str]:
    clean = re.sub(r"\b(?:ltd|limited|inc|llc|plc|corp|group|uk|technologies|technology|labs|ai)\b", "", company.lower())
    return [tok for tok in re.findall(r"[a-z0-9]{3,}", clean)]


def _robots_allows(
    url: str,
    *,
    timeout: float = 5.0,
    transport: HttpTransport | None = None,
) -> bool:
    try:
        parsed = urlparse(url)
        hostname = (parsed.hostname or "").strip().lower().rstrip(".")
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme.lower() != "https" or not hostname:
        return False
    host_for_url = f"[{hostname}]" if ":" in hostname else hostname
    robots_netloc = f"{host_for_url}:{port}" if port is not None and port != 443 else host_for_url
    robots_url = f"https://{robots_netloc}/robots.txt"
    rp = RobotFileParser()
    headers = {"User-Agent": DEFAULT_USER_AGENT}
    try:
        if transport is not None:
            text = transport.get_text(robots_url, headers=headers, timeout=timeout)
        else:
            with HttpTransport() as client:
                text = client.get_text(robots_url, headers=headers, timeout=timeout)
        rp.parse(text.splitlines())
        return rp.can_fetch(DEFAULT_USER_AGENT, url)
    except SSRFBlockedError:
        # Fail closed when target host is SSRF-blocked
        return False
    except (HttpTransportError, HTTPError, URLError, TimeoutError, OSError):
        # If robots.txt is missing/unreachable, default to polite allow for a single GET
        return True


def _fetch_board_page(
    url: str,
    *,
    timeout: float = 8.0,
    transport: HttpTransport | None = None,
) -> tuple[str, str]:
    """Fetch a non-walled board page, returning (final_url, html_body)."""
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-GB,en;q=0.9",
    }
    if transport is not None:
        resp = transport.get(url, headers=headers, timeout=timeout, raise_for_status=True)
    else:
        with HttpTransport() as client:
            resp = client.get(url, headers=headers, timeout=timeout, raise_for_status=True)
    return resp.url, resp.text[:250_000]


def _extract_second_hop_url(board_url: str, html_body: str, company: str) -> str | None:
    """Scan a non-walled board page for an outbound official ATS or direct company apply link."""
    if not html_body:
        return None
    low = html_body.lower()
    if any(marker in low for marker in WAF_OR_CLOSED_MARKERS):
        return None

    board_host = _normalize_url_host(board_url)
    comp_tokens = _company_tokens(company)
    best: tuple[int, str] | None = None  # (priority, url) - lower priority number is better

    for raw_href, raw_label in HREF_RE.findall(html_body):
        href = html.unescape(raw_href).strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        abs_url = clean_apply_url(urljoin(board_url, href))
        if not abs_url or not is_valid_https_url(abs_url):
            continue
        host = _normalize_url_host(abs_url)
        if host == board_host or host.endswith(f".{board_host}"):
            continue
        tier = classify_apply_url(abs_url, company=company)
        if tier >= 3:
            continue
        label = re.sub(r"<[^>]+>", " ", raw_label).strip()
        # Priority 1: Official ATS link (always high-confidence job posting)
        if tier == 2:
            cand = (1, abs_url)
        # Priority 2: Direct company link where host matches company name
        elif comp_tokens and any(tok in host for tok in comp_tokens):
            cand = (2, abs_url)
        # Priority 3: Direct external link whose anchor text explicitly says "Apply..."
        elif APPLY_ANCHOR_RE.search(label):
            cand = (3, abs_url)
        else:
            continue

        if best is None or cand[0] < best[0]:
            best = cand
            if best[0] == 1:
                break

    return best[1] if best else None


def resolve_apply_url(
    apply_options: list[dict[str, Any]],
    company: str,
    *,
    enable_second_hop: bool = True,
    timeout: float = 8.0,
    transport: HttpTransport | None = None,
) -> tuple[str, int]:
    """Resolve the cleanest direct company or official ATS apply URL from SerpApi apply_options."""
    ranked: list[tuple[int, str]] = []
    for opt in apply_options or []:
        if not isinstance(opt, dict):
            continue
        cleaned = clean_apply_url(str(opt.get("link") or ""))
        if not cleaned or not is_valid_https_url(cleaned):
            continue
        ranked.append((classify_apply_url(cleaned, company=company), cleaned))

    if not ranked:
        return "", 4

    ranked.sort(key=lambda pair: pair[0])
    best_tier, best_url = ranked[0]

    # Hop 1 already found a direct company site (1) or official ATS (2)
    if best_tier <= 2 or not enable_second_hop:
        return best_url, best_tier

    # Hop 2: Try unwrapping a single non-walled Tier 3 board link (never scrape Tier 4 walled boards)
    if best_tier == 3:
        try:
            robots_ok = (
                _robots_allows(best_url, timeout=min(5.0, timeout), transport=transport)
                if transport is not None
                else _robots_allows(best_url, timeout=min(5.0, timeout))
            )
            if robots_ok:
                if transport is not None:
                    final_url, body = _fetch_board_page(best_url, timeout=timeout, transport=transport)
                else:
                    final_url, body = _fetch_board_page(best_url, timeout=timeout)
                final_clean = clean_apply_url(final_url)
                if final_clean and classify_apply_url(final_clean, company=company) <= 2:
                    return final_clean, classify_apply_url(final_clean, company=company)
                unwrapped = _extract_second_hop_url(final_clean or best_url, body, company)
                if unwrapped:
                    return unwrapped, classify_apply_url(unwrapped, company=company)
        except (HttpTransportError, HTTPError, URLError, TimeoutError, OSError):
            pass

    return best_url, best_tier


def _query_serpapi_google_jobs(
    query: str,
    location: str,
    *,
    api_key: str,
    chips: str = "date_posted:month",
    timeout: float = 12.0,
    transport: HttpTransport | None = None,
) -> list[dict[str, Any]]:
    params = urlencode(
        {
            "engine": "google_jobs",
            "q": query,
            "location": location,
            "gl": "uk",
            "hl": "en",
            "chips": chips,
            "api_key": api_key,
        }
    )
    url = f"https://serpapi.com/search.json?{params}"
    headers = {"Accept": "application/json", "User-Agent": DEFAULT_USER_AGENT}
    if transport is not None:
        data = transport.get_json(url, headers=headers, timeout=timeout)
    else:
        with HttpTransport() as client:
            data = client.get_json(url, headers=headers, timeout=timeout)
    if isinstance(data, dict) and data.get("error"):
        err_text = redact_url_secrets(str(data["error"])).replace(api_key, "REDACTED")
        raise HttpTransportError(err_text)
    results = (data.get("jobs_results") if isinstance(data, dict) else []) or []
    return [r for r in results if isinstance(r, dict)]


def search_google_jobs(
    *,
    vertical: str = "ai_startup",
    queries: tuple[tuple[str, str], ...] = DEFAULT_GOOGLE_JOBS_QUERIES,
    chips: str = "date_posted:month",
    enable_second_hop: bool = True,
    require_direct_or_ats: bool = True,
    verify_live_links: bool = True,
    max_second_hop_fetches: int = 20,
    timeout: float = 12.0,
    now_utc: datetime | None = None,
    transport: HttpTransport | None = None,
) -> tuple[list[RawATSJob], str | None]:
    """Query SerpApi Google Jobs and resolve each card to its cleanest company/ATS apply URL."""
    api_key = os.getenv("SERPAPI_API_KEY", "").strip()
    if not api_key:
        return [], None  # Graceful opt-in skip when SERPAPI_API_KEY is unset

    raw_cards: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    last_err: str | None = None

    for query, location in queries:
        try:
            if transport is not None:
                cards = _query_serpapi_google_jobs(
                    query,
                    location,
                    api_key=api_key,
                    chips=chips,
                    timeout=timeout,
                    transport=transport,
                )
            else:
                cards = _query_serpapi_google_jobs(
                    query,
                    location,
                    api_key=api_key,
                    chips=chips,
                    timeout=timeout,
                )
        except (HttpTransportError, HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            sanitized = redact_url_secrets(str(exc)).replace(api_key, "REDACTED")
            last_err = f"SerpApi Google Jobs failed ({sanitized})"
            continue

        for card in cards:
            title = str(card.get("title") or "").strip()
            company = str(card.get("company_name") or "").strip()
            if not title or not company:
                continue
            key = (re.sub(r"\W+", "", company.lower()), re.sub(r"\W+", "", title.lower()))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            raw_cards.append(card)

    if not raw_cards:
        return [], last_err

    # Bound Hop 2 HTTP fetches so Cloud Run stays fast
    second_hop_budget = max_second_hop_fetches
    work_items: list[tuple[dict[str, Any], bool]] = []
    for card in raw_cards:
        company = str(card.get("company_name") or "").strip()
        opts = card.get("apply_options") or []
        tiers = [
            classify_apply_url(clean_apply_url(str(o.get("link") or "")), company=company)
            for o in opts
            if isinstance(o, dict)
        ]
        needs_hop2 = bool(tiers) and min(tiers) == 3
        allow_hop2 = enable_second_hop and needs_hop2 and second_hop_budget > 0
        if allow_hop2:
            second_hop_budget -= 1
        work_items.append((card, allow_hop2))

    ref_now = parse_utc_datetime(now_utc) if now_utc is not None else datetime.now(timezone.utc)

    def _build_job(item: tuple[dict[str, Any], bool]) -> RawATSJob | None:
        card, allow_hop2 = item
        title = str(card.get("title") or "").strip()
        company = str(card.get("company_name") or "").strip()
        location = str(card.get("location") or "United Kingdom").strip()
        raw_ext = card.get("detected_extensions")
        ext = raw_ext if isinstance(raw_ext, dict) else {}
        if ext.get("work_from_home") and "remote" not in location.lower():
            location = f"{location} (Remote)"
        if transport is not None:
            url, tier = resolve_apply_url(
                card.get("apply_options") or [],
                company,
                enable_second_hop=allow_hop2,
                timeout=min(8.0, timeout),
                transport=transport,
            )
        else:
            url, tier = resolve_apply_url(
                card.get("apply_options") or [],
                company,
                enable_second_hop=allow_hop2,
                timeout=min(8.0, timeout),
            )
        if not url or not is_valid_https_url(url):
            return None
        if require_direct_or_ats and tier > 2:
            return None
        # Only drop recruitment-agency-named companies if they didn't resolve to a direct company/ATS URL
        # (internal engineering roles at recruitment firms pass through to Stage 2b LLM judge).
        if is_recruitment_agency(company) and tier >= 3:
            return None
        if verify_live_links:
            if transport is not None:
                is_live, final_url, _reason = verify_live_job_url(
                    url, company=company, timeout=min(8.0, timeout), transport=transport
                )
            else:
                is_live, final_url, _reason = verify_live_job_url(
                    url, company=company, timeout=min(8.0, timeout)
                )
            if not is_live or not is_valid_https_url(final_url):
                return None
            url = final_url
        jd = str(card.get("description") or "").strip()
        posted_at = parse_utc_datetime(ext.get("posted_at"), now_utc=ref_now)
        return RawATSJob(
            company=company,
            title=title,
            location=location,
            url=url,
            vertical=vertical,
            jd_text=jd[:8000],
            ats_source="google_jobs",
            posted_at=posted_at,
        )

    jobs: list[RawATSJob] = []
    seen_urls: set[str] = set()
    with ThreadPoolExecutor(max_workers=min(8, len(work_items))) as pool:
        for job in pool.map(_build_job, work_items):
            if job is not None and job.url not in seen_urls:
                seen_urls.add(job.url)
                jobs.append(job)

    return jobs, last_err if not jobs else None
