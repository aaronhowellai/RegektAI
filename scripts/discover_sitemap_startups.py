"""Dual-discovery script for UK/London VC-backed startups (Zero-Chrome).

1. Harvests 500-1,500+ UK/London startup domains from:
   - ~20 UK/European VC portfolio pages (Seedcamp, Balderton, Index, LocalGlobe,
     Episode 1, Concept, Hoxton, Firstminute, Air Street, Playfair, MMC, Octopus,
     Dawn, Notion, AlbionVC, IQ Capital, Fuel Ventures, Atomico, Northzone, Point Nine)
   - Paginated UKTN (/funding/page/1..8) & EU-Startups (/category/uk-startups/page/1..6)
   - YC UK/Europe active startups (yc-oss public JSON)
2. Concurrently runs Dual-Discovery on every unindexed domain:
   - Path A (sitemap_careers): verifies /sitemap.xml -> live parseable /careers/* pages
   - Path B (hidden ATS): inspects /careers & /jobs links to uncover missing Ashby,
     Greenhouse, Lever (US/EU), Workable, Pinpoint, Teamtailor, or Recruitee boards
     and verifies their live public APIs before merging into config/boards.yaml.
"""

from __future__ import annotations

import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from regektai.form_extractor import DEFAULT_USER_AGENT  # noqa: E402
from regektai.sitemap_careers import fetch_sitemap_careers_jobs, parse_sitemap_urls  # noqa: E402

YC_ALL_URL = "https://yc-oss.github.io/api/companies/all.json"

UK_VC_PORTFOLIO_URLS: tuple[str, ...] = (
    "https://seedcamp.com/our-companies/",
    "https://www.balderton.com/companies/",
    "https://www.indexventures.com/companies/",
    "https://www.episode1.com/portfolio/",
    "https://www.conceptventures.vc/portfolio",
    "https://www.hoxtonventures.com/portfolio",
    "https://www.firstminute.capital/companies",
    "https://www.airstreet.com/portfolio",
    "https://playfair.vc/portfolio/",
    "https://mmc.vc/companies/",
    "https://octopusventures.com/portfolio/",
    "https://dawncapital.com/companies/",
    "https://www.notion.vc/portfolio",
    "https://albion.vc/portfolio/",
    "https://iqcapital.vc/portfolio/",
    "https://www.fuel.ventures/portfolio",
    "https://atomico.com/companies/",
    "https://northzone.com/companies/",
    "https://www.pointnine.com/companies",
    "https://www.creandum.com/companies",
    "https://phoenixcourt.vc/portfolio/",
)

SKIP_HOSTS: frozenset[str] = frozenset(
    {
        "uktech.news",
        "eu-startups.com",
        "techcrunch.com",
        "sifted.eu",
        "linkedin.com",
        "twitter.com",
        "x.com",
        "github.com",
        "youtube.com",
        "youtu.be",
        "google.com",
        "googleapis.com",
        "googletagmanager.com",
        "gstatic.com",
        "apple.com",
        "amazon.com",
        "aws.amazon.com",
        "facebook.com",
        "instagram.com",
        "tiktok.com",
        "medium.com",
        "substack.com",
        "ycombinator.com",
        "crunchbase.com",
        "dealroom.co",
        "wp.com",
        "wordpress.org",
        "w3.org",
        "vimeo.com",
        "spotify.com",
        "cloudflare.com",
        "jsdelivr.net",
        "unpkg.com",
        "cdnjs.cloudflare.com",
        "fonts.googleapis.com",
        "fonts.gstatic.com",
        "typekit.net",
        "cookiebot.com",
        "onetrust.com",
        "hubspot.com",
        "hsforms.net",
        "intercom.io",
        "zendesk.com",
        "typeform.com",
        "calendly.com",
        "notion.so",
        "notion.site",
        "airtable.com",
        "webflow.com",
        "webflow.io",
        "website-files.com",
        "squarespace.com",
        "wix.com",
        "shopify.com",
        "stripe.com",
        "bbc.co.uk",
        "ft.com",
        "bloomberg.com",
        "reuters.com",
        "forbes.com",
        "wired.com",
        "theguardian.com",
        "businessinsider.com",
        "gov.uk",
        "europa.eu",
        "wikipedia.org",
        "schema.org",
        "gravatar.com",
        "gmpg.org",
        "ogp.me",
        "seedcamp.com",
        "balderton.com",
        "indexventures.com",
        "episode1.com",
        "conceptventures.vc",
        "hoxtonventures.com",
        "firstminute.capital",
        "airstreet.com",
        "playfair.vc",
        "mmc.vc",
        "octopusventures.com",
        "dawncapital.com",
        "notion.vc",
        "albion.vc",
        "iqcapital.vc",
        "fuel.ventures",
        "atomico.com",
        "northzone.com",
        "pointnine.com",
        "creandum.com",
        "phoenixcourt.vc",
        "localglobe.vc",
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
        "rippling.com",
        "myworkdayjobs.com",
        "wellfound.com",
        "otta.com",
        "welcometothejungle.com",
    }
)

ATS_LINK_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("ashby", re.compile(r"https?://jobs\.ashbyhq\.com/([a-zA-Z0-9._-]+)", re.IGNORECASE)),
    ("greenhouse", re.compile(r"https?://(?:job-boards|boards)\.greenhouse\.io/([a-zA-Z0-9._-]+)", re.IGNORECASE)),
    ("lever_eu", re.compile(r"https?://jobs\.eu\.lever\.co/([a-zA-Z0-9._-]+)", re.IGNORECASE)),
    ("lever", re.compile(r"https?://jobs\.lever\.co/([a-zA-Z0-9._-]+)", re.IGNORECASE)),
    ("workable", re.compile(r"https?://apply\.workable\.com/([a-zA-Z0-9._-]+)", re.IGNORECASE)),
    ("pinpoint", re.compile(r"https?://([a-zA-Z0-9-]+)\.pinpointhq\.com", re.IGNORECASE)),
    ("teamtailor", re.compile(r"https?://([a-zA-Z0-9-]+)\.teamtailor\.com", re.IGNORECASE)),
    ("recruitee", re.compile(r"https?://([a-zA-Z0-9-]+)\.recruitee\.com", re.IGNORECASE)),
]

BAD_ATS_SLUGS = frozenset({"embed", "jobs", "careers", "apply", "api", "v0", "v1", "static", "assets", "favicon"})


def _fetch(url: str, timeout: float = 9.0) -> str:
    req = Request(url, headers={"User-Agent": DEFAULT_USER_AGENT})
    with urlopen(req, timeout=timeout) as r:  # noqa: S310
        return r.read().decode("utf-8", errors="replace")


def _clean_domain(url: str) -> str:
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if not host or "." not in host or len(host) > 60:
        return ""
    # Skip image/asset subdomains or CDN hosts
    if host.startswith(("cdn.", "img.", "images.", "assets.", "static.", "media.", "blog.", "docs.", "help.", "support.", "status.", "app.", "api.")):
        return ""
    if any(host == bad or host.endswith("." + bad) for bad in SKIP_HOSTS):
        return ""
    return host


def _label_from_domain(domain: str) -> str:
    base = domain.split(".")[0].replace("-", " ").replace("_", " ").strip()
    return base.title() if base else domain


def _scrape_domains_from_page(url: str) -> list[str]:
    try:
        html_txt = _fetch(url, timeout=10.0)
    except Exception:
        return []
    found: set[str] = set()
    for href in re.findall(r'https?://[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}(?:/[^\s"\'<>)]*)?', html_txt):
        dom = _clean_domain(href)
        if dom:
            found.add(dom)
    return list(found)


def gather_candidate_domains() -> dict[str, str]:
    candidates: dict[str, str] = {}

    # 1. YC UK / London / Europe active startups
    try:
        yc_raw = json.loads(_fetch(YC_ALL_URL, timeout=15.0))
        uk_tokens = ("london", "united kingdom", "uk", "bristol", "cambridge", "oxford", "manchester", "edinburgh", "europe")
        for c in yc_raw:
            if str(c.get("status", "")).lower() != "active":
                continue
            loc_blob = f"{c.get('all_locations', '')} {' '.join(c.get('regions', []) or [])}".lower()
            if not any(tok in loc_blob for tok in uk_tokens):
                continue
            dom = _clean_domain(str(c.get("website", "")))
            name = str(c.get("name", "")).strip()
            if dom and name and dom not in candidates:
                candidates[dom] = name
    except Exception as exc:
        print(f"[WARN] YC fetch failed: {exc}")

    # 2. UK VC portfolio pages + paginated UKTN & EU-Startups UK pages (in parallel)
    scrape_urls: list[str] = list(UK_VC_PORTFOLIO_URLS)
    scrape_urls.extend(f"https://www.uktech.news/funding/page/{i}" for i in range(1, 9))
    scrape_urls.extend(f"https://www.eu-startups.com/category/uk-startups/page/{i}/" for i in range(1, 7))

    with ThreadPoolExecutor(max_workers=24) as pool:
        futs = {pool.submit(_scrape_domains_from_page, u): u for u in scrape_urls}
        for fut in as_completed(futs):
            for dom in fut.result():
                if dom not in candidates:
                    candidates[dom] = _label_from_domain(dom)

    return candidates


def _verify_ats_board(ats: str, slug: str) -> tuple[str, str] | None:
    slug = slug.strip().rstrip("/")
    if not slug or slug.lower() in BAD_ATS_SLUGS or len(slug) < 2:
        return None
    try:
        if ats == "ashby":
            data = json.loads(_fetch(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", timeout=7.0))
            if isinstance(data, dict) and data.get("jobs"):
                return "ashby", slug
        elif ats == "greenhouse":
            data = json.loads(_fetch(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", timeout=7.0))
            if isinstance(data, dict) and data.get("jobs"):
                return "greenhouse", slug
        elif ats == "lever_eu":
            data = json.loads(_fetch(f"https://api.eu.lever.co/v0/postings/{slug}?mode=json", timeout=7.0))
            if isinstance(data, list) and len(data) > 0:
                return "lever", f"eu:{slug}"
        elif ats == "lever":
            data = json.loads(_fetch(f"https://api.lever.co/v0/postings/{slug}?mode=json", timeout=7.0))
            if isinstance(data, list) and len(data) > 0:
                return "lever", slug
        elif ats == "pinpoint":
            data = json.loads(_fetch(f"https://{slug}.pinpointhq.com/postings.json", timeout=7.0))
            if isinstance(data, dict) and data.get("data"):
                return "pinpoint", slug
        elif ats == "teamtailor":
            txt = _fetch(f"https://{slug}.teamtailor.com/jobs.rss", timeout=7.0)
            if "<item>" in txt:
                return "teamtailor", slug
        elif ats == "recruitee":
            data = json.loads(_fetch(f"https://{slug}.recruitee.com/api/offers/", timeout=7.0))
            if isinstance(data, dict) and data.get("offers"):
                return "recruitee", slug
    except Exception:
        return None
    return None


def probe_domain_dual(domain: str, company: str) -> tuple[str, str, str, str] | None:
    """Return (company, ats, slug, detail) via Path A (sitemap_careers) or Path B (hidden ATS)."""
    # Path A: Check /sitemap.xml for self-hosted /careers/* pages
    try:
        xml_txt = _fetch(f"https://{domain}/sitemap.xml", timeout=6.0)
        role_urls, child_sitemaps = parse_sitemap_urls(xml_txt)
        if role_urls or child_sitemaps:
            jobs, err = fetch_sitemap_careers_jobs(
                company=company, domain=domain, vertical="ai_startup", timeout=6.0, max_pages=3
            )
            if not err and jobs:
                return company, "sitemap_careers", domain, f"{len(jobs)} live role page(s)"
    except (HTTPError, URLError, TimeoutError, OSError):
        pass

    # Path B: Check /careers or /jobs page for embedded/outbound ATS links
    for path in ("/careers", "/jobs"):
        try:
            html_txt = _fetch(f"https://{domain}{path}", timeout=6.0)
        except (HTTPError, URLError, TimeoutError, OSError):
            continue
        for ats_kind, pat in ATS_LINK_PATTERNS:
            m = pat.search(html_txt)
            if m:
                verified = _verify_ats_board(ats_kind, m.group(1))
                if verified:
                    real_ats, real_slug = verified
                    return company, real_ats, real_slug, f"via {domain}{path}"
        break  # Stop after first reachable careers page

    return None


def main() -> None:
    boards_path = Path("config/boards.yaml")
    raw_yaml = yaml.safe_load(boards_path.read_text(encoding="utf-8")) or {}
    existing_boards: list[dict] = raw_yaml.get("boards", [])
    existing_keys = {(b["ats"].strip().lower(), b["slug"].strip().lower()) for b in existing_boards}
    existing_companies = {b["company"].strip().lower() for b in existing_boards}

    print("Harvesting UK/London VC portfolio, UKTN/EU-Startups, and YC UK/EU startup domains...")
    candidates = gather_candidate_domains()
    to_check = {
        dom: name
        for dom, name in candidates.items()
        if ("sitemap_careers", dom) not in existing_keys and name.lower() not in existing_companies
    }
    print(f"Harvested {len(candidates)} total domains; probing {len(to_check)} new candidate domains (64 workers)...")

    discovered: list[tuple[str, str, str, str]] = []
    with ThreadPoolExecutor(max_workers=64) as pool:
        futs = {pool.submit(probe_domain_dual, dom, name): (dom, name) for dom, name in to_check.items()}
        for fut in as_completed(futs):
            try:
                res = fut.result()
            except Exception:
                continue
            if res is None:
                continue
            company, ats, slug, detail = res
            key = (ats.lower(), slug.lower())
            if key in existing_keys:
                continue
            existing_keys.add(key)
            discovered.append(res)
            print(f"  [OK] {company} -> {ats}:{slug} ({detail})")

    discovered.sort(key=lambda x: (x[1], x[0].lower()))
    sm_count = sum(1 for _, ats, _, _ in discovered if ats == "sitemap_careers")
    ats_count = len(discovered) - sm_count
    print(f"\nDual-Discovery complete: +{len(discovered)} verified boards ({sm_count} sitemap_careers, {ats_count} hidden ATS).")
    if not discovered:
        return

    new_total = len(existing_boards) + len(discovered)
    text = boards_path.read_text(encoding="utf-8").rstrip()
    text = re.sub(
        r"\(\d+ VERIFIED PUBLIC ENDPOINTS",
        f"({new_total} VERIFIED PUBLIC ENDPOINTS",
        text,
        count=1,
    )
    text += "\n\n  # --- UK VC Portfolio & Funding Dual-Discovery Pass (Sitemap + Hidden ATS) ---\n"
    for company, ats, slug, _ in discovered:
        safe_name = company.replace('"', '\\"')
        text += f'  - company: "{safe_name}"\n    ats: {ats}\n    slug: "{slug}"\n    vertical: ai_startup\n\n'
    boards_path.write_text(text, encoding="utf-8")
    print(f"Merged {len(discovered)} verified boards into {boards_path} (new total: {new_total}).")


if __name__ == "__main__":
    main()
