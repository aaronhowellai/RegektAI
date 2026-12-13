"""Zero-Chrome self-hosted startup careers connector via /sitemap.xml.

Targets non-ATS UK/London startups (such as Cortile) that publish open roles on
their own domain under /careers/<role> or /jobs/<role> and expose them in
/sitemap.xml. Runs with zero browser overhead and enforces soft-404 checks and
strict location extraction before roles enter Stage 2a/2b.
"""

from __future__ import annotations

import html
import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse

from regektai.form_extractor import DEFAULT_USER_AGENT, WAF_OR_CLOSED_MARKERS
from regektai.http_transport import (
    ExpectedKind,
    HttpTransport,
    HttpTransportError,
    RedirectValidatorFn,
    redact_url_secrets,
)
from regektai.models import RawATSJob, is_valid_https_url, parse_utc_datetime

# Matches specific role pages under /careers/<slug>, /jobs/<slug>, /open-roles/<slug>, etc.
CAREER_ROLE_PATH_RE = re.compile(
    r"^/(?:en(?:-[a-z]{2})?/)?(?:careers?|jobs?|open-roles|positions|vacancies|join-us)/([^/?#]+(?:/[^/?#]+)?)/?$",
    re.IGNORECASE,
)

# Non-role utility/culture subpages under /careers/ to skip
NON_ROLE_SLUGS: frozenset[str] = frozenset(
    {
        "about",
        "benefits",
        "blog",
        "culture",
        "diversity",
        "faq",
        "faqs",
        "internships",
        "life",
        "location",
        "locations",
        "people",
        "perks",
        "privacy",
        "search",
        "students",
        "team",
        "teams",
        "values",
        "why-us",
    }
)

# Role-title prefixes/suffixes commonly wrapped around og:title / <title>
TITLE_PREFIX_RE = re.compile(r"^(?:we(?:'|’)?re\s+hiring[:\s-]+|hiring[:\s-]+|careers?[:\s-]+)", re.IGNORECASE)
TITLE_SUFFIX_RE = re.compile(r"\s*(?:\||–|—|-|at\s+[A-Z]).*$")

# Location extraction hints from job page text (UK/EMEA prioritized, non-UK detected for filtering)
UK_LOCATION_RE = re.compile(
    r"\b(London|Bristol|Cambridge|Oxford|Manchester|Edinburgh|Birmingham|United Kingdom|UK\s+Remote|Remote\s*\(?UK\)?|EMEA\s+Remote|Remote\s*\(?EMEA\)?|Old\s+Street|Shoreditch|Soho|King'?s\s+Cross)\b",
    re.IGNORECASE,
)
NON_UK_ONLY_RE = re.compile(
    r"\b(San\s+Francisco|New\s+York|NYC|Austin|Seattle|Boston|Los\s+Angeles|United\s+States|USA|US\s+only|Toronto|Sydney)\b",
    re.IGNORECASE,
)

SITEMAP_MAX_AGE_DAYS = 180
MAX_ROLE_PAGES_PER_DOMAIN = 15
MAX_CHILD_SITEMAPS = 4

# Tie-breaker preferring engineering/AI role slugs when sitemap <lastmod> values match or are absent
ENGINEERING_SLUG_RE = re.compile(
    r"\b(?:engineer|engineering|developer|swe|software|backend|frontend|fullstack|"
    r"full\s+stack|ai|ml|llm|genai|machine\s+learning|devops|sre|python|typescript|"
    r"react|automation|platform|infrastructure|mlops|technical\s+staff|data\s+scientist)\b",
    re.IGNORECASE,
)


def _normalize_host(host: str) -> str:
    """Normalize a hostname for exact-host / subdomain comparison (strips leading www.)."""
    cleaned = host.strip().lower().rstrip(".")
    if cleaned.startswith("www."):
        cleaned = cleaned[4:]
    return cleaned


def is_same_or_subdomain_url(url: str, base_domain: str) -> bool:
    """Return True only if url is a valid https:// URL on base_domain or a strict subdomain of it.

    Normalizes leading www. on both sides and refuses cross-domain PSL siblings (e.g. evil.co.uk vs acme.co.uk).
    """
    if not is_valid_https_url(url):
        return False
    target_host = _normalize_host(urlparse(url).hostname or "")
    base_host = _normalize_host(base_domain)
    if not target_host or not base_host:
        return False
    return target_host == base_host or target_host.endswith("." + base_host)


def _http_get_text(
    url: str,
    *,
    timeout: float = 10.0,
    transport: HttpTransport | None = None,
    expected_kind: ExpectedKind | None = None,
    redirect_validator: RedirectValidatorFn | None = None,
) -> str:
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "application/xml, text/xml, text/html;q=0.9, */*;q=0.8",
    }
    if transport is not None:
        return transport.get_text(
            url,
            headers=headers,
            timeout=timeout,
            expected_kind=expected_kind,
            redirect_validator=redirect_validator,
        )
    with HttpTransport() as client:
        return client.get_text(
            url,
            headers=headers,
            timeout=timeout,
            expected_kind=expected_kind,
            redirect_validator=redirect_validator,
        )


def is_career_role_url(url: str) -> bool:
    """Return True if URL path looks like an individual role page under /careers/ or /jobs/."""
    parsed = urlparse(url)
    path = parsed.path or ""
    match = CAREER_ROLE_PATH_RE.match(path)
    if not match:
        return False
    tail = match.group(1).strip("/").lower()
    if not tail or tail in NON_ROLE_SLUGS:
        return False
    first_seg = tail.split("/", 1)[0]
    if first_seg in NON_ROLE_SLUGS:
        return False
    # Skip pagination / tag / category pages
    if first_seg in {"page", "category", "tag", "department", "departments"}:
        return False
    return True


def _is_fresh_lastmod(
    lastmod: str | None,
    *,
    max_age_days: int = SITEMAP_MAX_AGE_DAYS,
    now_utc: datetime | None = None,
) -> bool:
    if not lastmod:
        return True
    dt = parse_utc_datetime(lastmod)
    if dt is None:
        return True
    ref = parse_utc_datetime(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    cutoff = (ref or datetime.now(timezone.utc)) - timedelta(days=max_age_days)
    return dt >= cutoff


def _sitemap_entry_sort_key(entry: tuple[str, datetime | None]) -> tuple[int, float, int, str]:
    """Order candidate role URLs by <lastmod> descending, tie-breaking on engineering slugs."""
    url, lastmod = entry
    has_lastmod_rank = 0 if lastmod is not None else 1
    neg_ts = -lastmod.timestamp() if lastmod is not None else 0.0
    slug_text = re.sub(r"[-_/]+", " ", urlparse(url).path or "")
    eng_rank = 0 if ENGINEERING_SLUG_RE.search(slug_text) else 1
    return (has_lastmod_rank, neg_ts, eng_rank, url)


def parse_sitemap_entries(
    xml_text: str,
    *,
    now_utc: datetime | None = None,
) -> tuple[list[tuple[str, datetime | None]], list[str]]:
    """Parse sitemap XML into sorted ((role_url, lastmod_utc), ...) and child_sitemap_urls."""
    role_entries: list[tuple[str, datetime | None]] = []
    child_sitemaps: list[str] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return role_entries, child_sitemaps

    tag_name = root.tag.split("}")[-1].lower()
    if tag_name == "sitemapindex":
        for sm in root:
            if sm.tag.split("}")[-1].lower() != "sitemap":
                continue
            loc = ""
            for child in sm:
                if child.tag.split("}")[-1].lower() == "loc" and child.text:
                    loc = child.text.strip()
                    break
            if loc:
                child_sitemaps.append(loc)
        return role_entries, child_sitemaps

    for url_el in root:
        if url_el.tag.split("}")[-1].lower() != "url":
            continue
        loc = ""
        lastmod: str | None = None
        for child in url_el:
            cname = child.tag.split("}")[-1].lower()
            if cname == "loc" and child.text:
                loc = child.text.strip()
            elif cname == "lastmod" and child.text:
                lastmod = child.text.strip()
        if loc and is_career_role_url(loc) and _is_fresh_lastmod(lastmod, now_utc=now_utc):
            role_entries.append((loc, parse_utc_datetime(lastmod)))

    role_entries.sort(key=_sitemap_entry_sort_key)
    return role_entries, child_sitemaps


def parse_sitemap_urls(xml_text: str) -> tuple[list[str], list[str]]:
    """Parse sitemap XML into (role_urls sorted by <lastmod> desc, child_sitemap_urls)."""
    entries, child_sitemaps = parse_sitemap_entries(xml_text)
    return [url for url, _ in entries], child_sitemaps


def _extract_jsonld_job(html_text: str) -> dict[str, Any] | None:
    for match in re.finditer(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html_text,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        raw = match.group(1).strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        candidates = data if isinstance(data, list) else [data]
        for item in candidates:
            if not isinstance(item, dict):
                continue
            if str(item.get("@type", "")).lower() == "jobposting":
                return item
            graph = item.get("@graph")
            if isinstance(graph, list):
                for node in graph:
                    if isinstance(node, dict) and str(node.get("@type", "")).lower() == "jobposting":
                        return node
    return None


def _clean_html_body(html_text: str) -> str:
    cleaned = re.sub(
        r"<(script|style|noscript|svg|nav|footer|header)\b[^>]*>.*?</\1>",
        " ",
        html_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    cleaned = re.sub(r"<(?:br|p|div|li|h[1-6])\b[^>]*>", "\n", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _clean_title(raw: str, company: str) -> str:
    t = html.unescape(raw).strip()
    t = TITLE_PREFIX_RE.sub("", t).strip()
    # Strip trailing "| Company" or "at Company"
    if company:
        t = re.sub(rf"\s+(?:at|@)\s+{re.escape(company)}\b.*$", "", t, flags=re.IGNORECASE).strip()
    t = re.sub(r"\s*[\|–—]\s*.*$", "", t).strip()
    t = re.sub(r"\s+-\s+[A-Z][A-Za-z0-9 .&]+$", "", t).strip()
    return t


def _extract_location(job_ld: dict[str, Any] | None, plain_text: str) -> str:
    if job_ld:
        jl = job_ld.get("jobLocation")
        if isinstance(jl, list) and jl:
            jl = jl[0]
        if isinstance(jl, dict):
            addr = jl.get("address") or {}
            if isinstance(addr, dict):
                parts = [
                    str(addr.get("addressLocality", "")).strip(),
                    str(addr.get("addressCountry", "")).strip(),
                ]
                loc = ", ".join(p for p in parts if p)
                if loc:
                    return loc
        if str(job_ld.get("jobLocationType", "")).upper() == "TELECOMMUTE":
            return "Remote"

    head = plain_text[:3000]
    uk_matches = UK_LOCATION_RE.findall(head)
    if uk_matches:
        unique = list(dict.fromkeys(m.strip() for m in uk_matches))
        return ", ".join(unique[:2])
    non_uk = NON_UK_ONLY_RE.findall(head)
    if non_uk:
        return non_uk[0].strip()
    return "Unknown"


def parse_career_page_html(
    *,
    company: str,
    url: str,
    html_text: str,
    vertical: str,
    fallback_posted_at: datetime | None = None,
) -> RawATSJob | None:
    """Parse a single self-hosted career page HTML into a RawATSJob, or None if closed/invalid."""
    if not is_valid_https_url(url):
        return None
    if not html_text or len(html_text) < 200:
        return None
    lower_sample = html_text[:6000].lower()
    if any(marker in lower_sample for marker in WAF_OR_CLOSED_MARKERS):
        return None

    job_ld = _extract_jsonld_job(html_text)
    title = ""
    if job_ld and job_ld.get("title"):
        title = str(job_ld["title"]).strip()
    if not title:
        og_title = ""
        og_match = re.search(
            r'<meta[^>]+property=["\']og:title["\'][^>]+content=(?:"([^"]+)"|\'([^\']+)\')',
            html_text,
            flags=re.IGNORECASE,
        )
        if og_match:
            og_title = _clean_title(og_match.group(1) or og_match.group(2) or "", company)
        h1_title = ""
        h1_match = re.search(r"<h1\b[^>]*>(.*?)</h1>", html_text, flags=re.IGNORECASE | re.DOTALL)
        if h1_match:
            h1_clean = re.sub(r"<[^>]+>", " ", h1_match.group(1))
            h1_clean = _clean_title(re.sub(r"\s+", " ", html.unescape(h1_clean)).strip(), company)
            if 4 <= len(h1_clean) <= 120:
                h1_title = h1_clean
        # Prefer og:title when it strictly refines h1 (e.g. "Junior Product Engineer" vs "Product Engineer")
        if h1_title and og_title and h1_title.lower() in og_title.lower() and len(og_title) <= 120:
            title = og_title
        else:
            title = h1_title or og_title
    if not title:
        title_match = re.search(r"<title[^>]*>(.*?)</title>", html_text, flags=re.IGNORECASE | re.DOTALL)
        if title_match:
            title = _clean_title(title_match.group(1), company)

    title = _clean_title(title, company)
    if not title or len(title) < 4:
        return None

    plain_text = _clean_html_body(html_text)
    if len(plain_text) < 150:
        return None

    location = _extract_location(job_ld, plain_text)
    jsonld_posted_at = parse_utc_datetime(job_ld.get("datePosted")) if job_ld else None
    posted_at = jsonld_posted_at or parse_utc_datetime(fallback_posted_at)
    return RawATSJob(
        company=company,
        title=title,
        location=location,
        url=url,
        vertical=vertical,
        ats_source="sitemap_careers",
        jd_text=plain_text[:12000],
        posted_at=posted_at,
    )


def fetch_sitemap_careers_jobs(
    *,
    company: str,
    domain: str,
    vertical: str,
    timeout: float = 10.0,
    max_pages: int = MAX_ROLE_PAGES_PER_DOMAIN,
    transport: HttpTransport | None = None,
) -> tuple[list[RawATSJob], str | None]:
    """Discover and fetch self-hosted /careers/* roles from a company's /sitemap.xml."""
    raw_domain = domain.strip()
    if "://" in raw_domain:
        try:
            parsed_dom = urlparse(raw_domain)
            hostname = parsed_dom.hostname
        except ValueError:
            return [], f"{company} (sitemap_careers:{raw_domain}): invalid sitemap domain"
        if parsed_dom.scheme.lower() != "https" or not hostname:
            return [], f"{company} (sitemap_careers:{raw_domain}): invalid sitemap domain"
        host = hostname.lower().rstrip(".")
    else:
        host = raw_domain.lower().split("/", 1)[0].rstrip(".")

    sitemap_url = f"https://{host}/sitemap.xml"
    if not is_valid_https_url(sitemap_url):
        return [], f"{company} (sitemap_careers:{host}): invalid sitemap URL"

    def _same_host_redirect(target_url: str) -> bool:
        return is_same_or_subdomain_url(target_url, host)

    def _get(url: str, *, expected_kind: ExpectedKind | None = None) -> str:
        if transport is not None:
            return _http_get_text(
                url,
                timeout=timeout,
                transport=transport,
                expected_kind=expected_kind,
                redirect_validator=_same_host_redirect,
            )
        return _http_get_text(
            url,
            timeout=timeout,
            expected_kind=expected_kind,
            redirect_validator=_same_host_redirect,
        )

    try:
        root_xml = _get(sitemap_url, expected_kind="xml")
    except (HttpTransportError, HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
        return [], f"{company} (sitemap_careers:{host}): {redact_url_secrets(str(exc))}"

    role_entries, child_sitemaps = parse_sitemap_entries(root_xml)
    # Lock child sitemaps strictly to valid https:// URLs on the exact base host or its subdomain
    valid_child_sitemaps = [u for u in child_sitemaps if is_same_or_subdomain_url(u, host)]
    if valid_child_sitemaps:
        # Prefer child sitemaps mentioning career/job/page
        prioritized = sorted(
            valid_child_sitemaps,
            key=lambda u: 0 if any(k in u.lower() for k in ("career", "job", "role", "page")) else 1,
        )
        for child_url in prioritized[:MAX_CHILD_SITEMAPS]:
            try:
                child_xml = _get(child_url, expected_kind="xml")
                child_roles, _ = parse_sitemap_entries(child_xml)
                role_entries.extend(child_roles)
            except (HttpTransportError, HTTPError, URLError, TimeoutError, OSError, ValueError):
                continue

    # Lock role URLs strictly to valid https:// URLs on the exact base host or its subdomain,
    # deduplicate preserving freshest non-null <lastmod>, then sort descending before slicing max_pages
    entries_by_url: dict[str, datetime | None] = {}
    for role_url, lastmod in role_entries:
        if not is_same_or_subdomain_url(role_url, host):
            continue
        prev = entries_by_url.get(role_url)
        if role_url not in entries_by_url or (lastmod is not None and (prev is None or lastmod > prev)):
            entries_by_url[role_url] = lastmod

    sorted_entries = sorted(entries_by_url.items(), key=_sitemap_entry_sort_key)[:max_pages]
    jobs: list[RawATSJob] = []
    for role_url, lastmod in sorted_entries:
        try:
            page_html = _get(role_url)
        except (HttpTransportError, HTTPError, URLError, TimeoutError, OSError, ValueError):
            continue
        parsed = parse_career_page_html(
            company=company,
            url=role_url,
            html_text=page_html,
            vertical=vertical,
            fallback_posted_at=lastmod,
        )
        if parsed is not None:
            jobs.append(parsed)

    return jobs, None
