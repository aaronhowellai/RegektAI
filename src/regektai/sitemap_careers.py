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
from urllib.request import Request, urlopen

from regektai.form_extractor import DEFAULT_USER_AGENT, WAF_OR_CLOSED_MARKERS
from regektai.scorer import RawATSJob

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


def _http_get_text(url: str, *, timeout: float = 10.0) -> str:
    req = Request(
        url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/xml, text/xml, text/html;q=0.9, */*;q=0.8",
        },
    )
    with urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return resp.read().decode("utf-8", errors="replace")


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


def _is_fresh_lastmod(lastmod: str | None, *, max_age_days: int = SITEMAP_MAX_AGE_DAYS) -> bool:
    if not lastmod:
        return True
    cleaned = lastmod.strip()
    try:
        # Handle YYYY-MM-DD or full ISO-8601
        if len(cleaned) == 10:
            dt = datetime.strptime(cleaned, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        else:
            dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
        return dt >= cutoff
    except ValueError:
        return True


def parse_sitemap_urls(xml_text: str) -> tuple[list[str], list[str]]:
    """Parse sitemap XML into (role_urls, child_sitemap_urls)."""
    role_urls: list[str] = []
    child_sitemaps: list[str] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return role_urls, child_sitemaps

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
        return role_urls, child_sitemaps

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
        if loc and is_career_role_url(loc) and _is_fresh_lastmod(lastmod):
            role_urls.append(loc)

    return role_urls, child_sitemaps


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
) -> RawATSJob | None:
    """Parse a single self-hosted career page HTML into a RawATSJob, or None if closed/invalid."""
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
    return RawATSJob(
        company=company,
        title=title,
        location=location,
        url=url,
        vertical=vertical,
        ats_source="sitemap_careers",
        jd_text=plain_text[:12000],
    )


def fetch_sitemap_careers_jobs(
    *,
    company: str,
    domain: str,
    vertical: str,
    timeout: float = 10.0,
    max_pages: int = MAX_ROLE_PAGES_PER_DOMAIN,
) -> tuple[list[RawATSJob], str | None]:
    """Discover and fetch self-hosted /careers/* roles from a company's /sitemap.xml."""
    host = domain.strip().lower().removeprefix("https://").removeprefix("http://").rstrip("/")
    sitemap_url = f"https://{host}/sitemap.xml"
    try:
        root_xml = _http_get_text(sitemap_url, timeout=timeout)
    except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
        return [], f"{company} (sitemap_careers:{host}): {exc}"

    role_urls, child_sitemaps = parse_sitemap_urls(root_xml)
    if child_sitemaps:
        # Prefer child sitemaps mentioning career/job/page
        prioritized = sorted(
            child_sitemaps,
            key=lambda u: 0 if any(k in u.lower() for k in ("career", "job", "role", "page")) else 1,
        )
        for child_url in prioritized[:MAX_CHILD_SITEMAPS]:
            if not child_url.startswith(("http://", "https://")):
                child_url = f"https://{child_url.lstrip('/')}"
            try:
                child_xml = _http_get_text(child_url, timeout=timeout)
                child_roles, _ = parse_sitemap_urls(child_xml)
                role_urls.extend(child_roles)
            except (HTTPError, URLError, TimeoutError, OSError, ValueError):
                continue

    deduped_urls = list(dict.fromkeys(role_urls))[:max_pages]
    jobs: list[RawATSJob] = []
    for role_url in deduped_urls:
        if not role_url.startswith(("http://", "https://")):
            role_url = f"https://{role_url.lstrip('/')}"
        try:
            page_html = _http_get_text(role_url, timeout=timeout)
        except (HTTPError, URLError, TimeoutError, OSError, ValueError):
            continue
        parsed = parse_career_page_html(
            company=company,
            url=role_url,
            html_text=page_html,
            vertical=vertical,
        )
        if parsed is not None:
            jobs.append(parsed)

    return jobs, None
