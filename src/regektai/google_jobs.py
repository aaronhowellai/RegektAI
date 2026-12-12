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
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse
from urllib.request import Request, urlopen
from urllib.robotparser import RobotFileParser

from regektai.form_extractor import DEFAULT_USER_AGENT, WAF_OR_CLOSED_MARKERS
from regektai.scorer import RawATSJob

# 4 UK queries/run = ~88 SerpApi calls/month on Mon-Fri schedule (well inside 250/month free tier)
DEFAULT_GOOGLE_JOBS_QUERIES: tuple[tuple[str, str], ...] = (
    ("AI Engineer OR GenAI Engineer OR LLM Engineer", "London, England, United Kingdom"),
    ("Junior Software Engineer OR Graduate Software Engineer Python TypeScript", "London, England, United Kingdom"),
    ("Full Stack Engineer OR Product Engineer Python React TypeScript", "London, England, United Kingdom"),
    ("Software Engineer OR AI Engineer Python TypeScript", "Bristol, England, United Kingdom"),
)

OFFICIAL_ATS_DOMAINS: tuple[str, ...] = (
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
    "myworkdayjobs.com",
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


def _host_matches(host: str, domains: tuple[str, ...]) -> bool:
    h = host.lower().lstrip("www.")
    return any(h == d or h.endswith(f".{d}") for d in domains)


def clean_apply_url(url: str) -> str:
    """Unwrap google.com/url redirects and strip noisy tracking parameters for clean dedup."""
    raw = html.unescape(url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.netloc.lower().endswith("google.com") and parsed.path == "/url":
        qs = parse_qs(parsed.query)
        target = (qs.get("q") or qs.get("url") or [""])[0]
        if target.startswith(("http://", "https://")):
            parsed = urlparse(target)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    # Strip tracking query params while preserving meaningful IDs (e.g. gh_jid, job_id)
    qs_pairs = parse_qs(parsed.query, keep_blank_values=False)
    kept = {k: v for k, v in qs_pairs.items() if k.lower() not in TRACKING_PARAMS}
    clean_query = urlencode(kept, doseq=True) if kept else ""
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", clean_query, ""))


def classify_apply_url(url: str) -> int:
    """Rank an apply URL: 1=direct company site, 2=official ATS, 3=non-walled board, 4=walled/ignored."""
    parsed = urlparse(url)
    host = parsed.netloc.lower().lstrip("www.")
    if not host or _host_matches(host, SOCIAL_OR_IGNORE_DOMAINS):
        return 4
    if _host_matches(host, OFFICIAL_ATS_DOMAINS):
        return 2
    if _host_matches(host, WALLED_BOARD_DOMAINS):
        return 4
    if _host_matches(host, KNOWN_AGGREGATOR_DOMAINS):
        return 3
    return 1


def _company_tokens(company: str) -> list[str]:
    clean = re.sub(r"\b(?:ltd|limited|inc|llc|plc|corp|group|uk|technologies|technology|labs|ai)\b", "", company.lower())
    return [tok for tok in re.findall(r"[a-z0-9]{3,}", clean)]


def _robots_allows(url: str, *, timeout: float = 5.0) -> bool:
    parsed = urlparse(url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    rp = RobotFileParser()
    try:
        req = Request(robots_url, headers={"User-Agent": DEFAULT_USER_AGENT})
        with urlopen(req, timeout=timeout) as resp:  # noqa: S310
            text = resp.read().decode("utf-8", errors="ignore")
        rp.parse(text.splitlines())
        return rp.can_fetch(DEFAULT_USER_AGENT, url)
    except (HTTPError, URLError, TimeoutError, OSError):
        # If robots.txt is missing/unreachable, default to polite allow for a single GET
        return True


def _fetch_board_page(url: str, *, timeout: float = 8.0) -> tuple[str, str]:
    """Fetch a non-walled board page, returning (final_url, html_body)."""
    req = Request(
        url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-GB,en;q=0.9",
        },
    )
    with urlopen(req, timeout=timeout) as resp:  # noqa: S310
        final_url = resp.geturl()
        body = resp.read(250_000).decode("utf-8", errors="ignore")
    return final_url, body


def _extract_second_hop_url(board_url: str, html_body: str, company: str) -> str | None:
    """Scan a non-walled board page for an outbound official ATS or direct company apply link."""
    if not html_body:
        return None
    low = html_body.lower()
    if any(marker in low for marker in WAF_OR_CLOSED_MARKERS):
        return None

    board_host = urlparse(board_url).netloc.lower().lstrip("www.")
    comp_tokens = _company_tokens(company)
    best: tuple[int, str] | None = None  # (priority, url) - lower priority number is better

    for raw_href, raw_label in HREF_RE.findall(html_body):
        href = html.unescape(raw_href).strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        abs_url = clean_apply_url(urljoin(board_url, href))
        if not abs_url:
            continue
        host = urlparse(abs_url).netloc.lower().lstrip("www.")
        if host == board_host or host.endswith(f".{board_host}"):
            continue
        tier = classify_apply_url(abs_url)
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
) -> tuple[str, int]:
    """Resolve the cleanest direct company or official ATS apply URL from SerpApi apply_options."""
    ranked: list[tuple[int, str]] = []
    for opt in apply_options or []:
        if not isinstance(opt, dict):
            continue
        cleaned = clean_apply_url(str(opt.get("link") or ""))
        if not cleaned:
            continue
        ranked.append((classify_apply_url(cleaned), cleaned))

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
            if _robots_allows(best_url, timeout=min(5.0, timeout)):
                final_url, body = _fetch_board_page(best_url, timeout=timeout)
                final_clean = clean_apply_url(final_url)
                if final_clean and classify_apply_url(final_clean) <= 2:
                    return final_clean, classify_apply_url(final_clean)
                unwrapped = _extract_second_hop_url(final_clean or best_url, body, company)
                if unwrapped:
                    return unwrapped, classify_apply_url(unwrapped)
        except (HTTPError, URLError, TimeoutError, OSError):
            pass

    return best_url, best_tier


def _query_serpapi_google_jobs(
    query: str,
    location: str,
    *,
    api_key: str,
    chips: str = "date_posted:month",
    timeout: float = 12.0,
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
    req = Request(url, headers={"Accept": "application/json", "User-Agent": DEFAULT_USER_AGENT})
    with urlopen(req, timeout=timeout) as resp:  # noqa: S310
        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
    if data.get("error"):
        raise URLError(str(data["error"]))
    results = data.get("jobs_results") or []
    return [r for r in results if isinstance(r, dict)]


def search_google_jobs(
    *,
    vertical: str = "ai_startup",
    queries: tuple[tuple[str, str], ...] = DEFAULT_GOOGLE_JOBS_QUERIES,
    chips: str = "date_posted:month",
    enable_second_hop: bool = True,
    max_second_hop_fetches: int = 20,
    timeout: float = 12.0,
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
            cards = _query_serpapi_google_jobs(
                query,
                location,
                api_key=api_key,
                chips=chips,
                timeout=timeout,
            )
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            last_err = f"SerpApi Google Jobs failed ({exc})"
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
        opts = card.get("apply_options") or []
        tiers = [classify_apply_url(clean_apply_url(str(o.get("link") or ""))) for o in opts if isinstance(o, dict)]
        needs_hop2 = bool(tiers) and min(tiers) == 3
        allow_hop2 = enable_second_hop and needs_hop2 and second_hop_budget > 0
        if allow_hop2:
            second_hop_budget -= 1
        work_items.append((card, allow_hop2))

    def _build_job(item: tuple[dict[str, Any], bool]) -> RawATSJob | None:
        card, allow_hop2 = item
        title = str(card.get("title") or "").strip()
        company = str(card.get("company_name") or "").strip()
        location = str(card.get("location") or "United Kingdom").strip()
        ext = card.get("detected_extensions") or {}
        if ext.get("work_from_home") and "remote" not in location.lower():
            location = f"{location} (Remote)"
        url, _tier = resolve_apply_url(
            card.get("apply_options") or [],
            company,
            enable_second_hop=allow_hop2,
            timeout=min(8.0, timeout),
        )
        if not url:
            url = clean_apply_url(str(card.get("share_link") or ""))
        if not url:
            return None
        jd = str(card.get("description") or "").strip()
        return RawATSJob(
            company=company,
            title=title,
            location=location,
            url=url,
            vertical=vertical,
            jd_text=jd[:8000],
            ats_source="google_jobs",
        )

    jobs: list[RawATSJob] = []
    seen_urls: set[str] = set()
    with ThreadPoolExecutor(max_workers=min(8, len(work_items))) as pool:
        for job in pool.map(_build_job, work_items):
            if job is not None and job.url not in seen_urls:
                seen_urls.add(job.url)
                jobs.append(job)

    return jobs, last_err if not jobs else None
