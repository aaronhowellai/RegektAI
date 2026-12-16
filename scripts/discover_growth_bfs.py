#!/usr/bin/env python3
"""Multi-layer BFS harvester targeting Board Intelligence's exact cohort:
  - 10-200 employee (Tier 1) & 10-500 employee (Tier 2) UK/EU B2B SaaS & AI growth companies
  - PE/VC-backed at <= £250M valuation (K1 peers, UK mid-market software PE, London/EU B2B SaaS VCs)

Layers:
  Layer 1 (Consider API): Balderton, Notion Capital, Hoxton, Bessemer, Lightspeed, Kleiner Perkins
  Layer 2 (Getro API):    Dawn Capital, MMC Ventures, Firstminute, Point Nine, Atomico, Creandum,
                          Speedinvest, Accel, HV Capital, Insight Partners, General Catalyst, Khosla, Greylock
  Layer 3 (PE & Growth):  K1, E2E Tech 100 (lists Board Intelligence), Tenzing, Frog Capital, Livingbridge,
                          Inflexion, SEP, Kennet Partners, LDC, Bowmark, Main Capital, AlbionVC,
                          Episode 1, Air Street Capital, Index Ventures, Balderton directory

Seeds all net-new candidates into data/private/bfs_discovery_queue.db with layer depth & source.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

import discover_bfs_queue as bfs  # noqa: E402
from discover_vc_portfolios import SKIP_DOMAINS, extract_ats_from_text  # noqa: E402

CONSIDER_BOARDS: list[tuple[str, str]] = [
    ("balderton", "https://careers.balderton.com"),
    ("notion_vc", "https://jobs.notion.vc"),
    ("hoxton", "https://jobs.hoxtonventures.com"),
    ("bvp", "https://jobs.bvp.com"),
    ("lightspeed", "https://jobs.lsvp.com"),
    ("kleiner_perkins", "https://jobs.kleinerperkins.com"),
]

GETRO_BOARDS: list[tuple[str, str]] = [
    ("dawn_capital", "https://jobs.dawncapital.com"),
    ("mmc_ventures", "https://jobs.mmc.vc"),
    ("firstminute", "https://jobs.firstminute.capital"),
    ("point_nine", "https://jobs.pointnine.com"),
    ("atomico", "https://careers.atomico.com"),
    ("creandum", "https://careers.creandum.com"),
    ("speedinvest", "https://careers.speedinvest.com"),
    ("accel", "https://jobs.accel.com"),
    ("hv_capital", "https://jobs.hvcapital.com"),
    ("insight_partners", "https://jobs.insightpartners.com"),
    ("general_catalyst", "https://jobs.generalcatalyst.com"),
    ("khosla", "https://jobs.khoslaventures.com"),
]

PE_AND_GROWTH_DIRECTORIES: list[tuple[str, str]] = [
    ("k1_pe", "https://k1.com/"),
    ("e2e_tech_100", "https://www.e2exchange.com/e2e-tech-100/"),
    ("tenzing_pe", "https://www.tenzing.pe/portfolio/"),
    ("frog_capital_pe", "https://www.frogcapital.com/portfolio/"),
    ("livingbridge_pe", "https://www.livingbridge.com/portfolio/"),
    ("inflexion_pe", "https://www.inflexion.com/portfolio/"),
    ("sep_pe", "https://www.sep.co.uk/portfolio/"),
    ("kennet_pe", "https://www.kennet.com/portfolio/"),
    ("ldc_pe", "https://www.ldc.co.uk/portfolio/"),
    ("bowmark_pe", "https://www.bowmark.com/investments/"),
    ("main_capital_pe", "https://main.nl/portfolio/"),
    ("albion_vc", "https://albion.vc/portfolio/"),
    ("episode1_vc", "https://www.episode1.com/portfolio/"),
    ("airstreet_vc", "https://www.airstreet.com/portfolio"),
    ("index_vc", "https://www.indexventures.com/companies/"),
    ("balderton_dir", "https://www.balderton.com/companies/"),
]

EXTRA_SKIP_DOMAINS = SKIP_DOMAINS | {
    "k1.com",
    "tenzing.pe",
    "frogcapital.com",
    "livingbridge.com",
    "inflexion.com",
    "sep.co.uk",
    "kennet.com",
    "ldc.co.uk",
    "bowmark.com",
    "main.nl",
    "albion.vc",
    "episode1.com",
    "airstreet.com",
    "indexventures.com",
    "balderton.com",
    "e2exchange.com",
    "cloudfront.net",
    "amazonaws.com",
    "wpengine.com",
    "hubspot.com",
    "hs-scripts.com",
    "cookiebot.com",
    "onetrust.com",
    "typekit.net",
    "fontawesome.com",
    "jsdelivr.net",
    "unpkg.com",
    "vimeo.com",
    "wistia.com",
    "sentry.io",
    "segment.com",
    "intercom.io",
    "googletagmanager.com",
    "google-analytics.com",
    "doubleclick.net",
    "facebook.net",
    "linkedin.cn",
    "youtu.be",
    "independent.co.uk",
    "telegraph.co.uk",
    "thetimes.co.uk",
    "ft.com",
    "bloomberg.com",
    "techcrunch.com",
    "sifted.eu",
    "forbes.com",
    "bbc.co.uk",
    "theguardian.com",
    "webflow.com",
    "website-files.com",
    "framer.com",
    "framerusercontent.com",
    "sanity.io",
    "contentful.com",
    "ctfassets.net",
    "prismic.io",
    "storyblok.com",
    "unsplash.com",
    "pexels.com",
    "shopify.com",
    "squarespace.com",
    "wix.com",
    "wordpress.com",
    "yoast.com",
    "elementor.com",
    "b-cdn.net",
    "cloudinary.com",
    "imgix.net",
    "fastly.net",
    "akamaihd.net",
    "vimeo.com",
    "spotify.com",
    "soundcloud.com",
    "crunchbase.com",
    "pitchbook.com",
    "dealroom.co",
    "glassdoor.com",
    "glassdoor.co.uk",
    "trustpilot.com",
    "g2.com",
    "gov.uk",
    "fca.org.uk",
    "ico.org.uk",
    "bcorporation.net",
}

UK_EMEA_HINT_RE = re.compile(
    r"\b(uk|united kingdom|london|cambridge|bristol|oxford|manchester|edinburgh|england|"
    r"scotland|europe|emea|remote|ireland|dublin|germany|berlin|france|paris|netherlands|amsterdam|sweden|stockholm)\b",
    re.I,
)


def harvest_consider_board(name: str, base_url: str) -> list[tuple[str, str, str, int]]:
    """Harvest direct ATS boards from a Consider VC job board (UK + Europe)."""
    out: dict[tuple[str, str], str] = {}
    try:
        with httpx.Client(
            follow_redirects=True,
            timeout=18.0,
            headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
        ) as client:
            r0 = client.get(f"{base_url}/jobs")
            if r0.status_code != 200:
                return []
            m_csrf = re.search(r'"csrfToken":"([^"]+)"', r0.text)
            m_bid = re.search(r'"fixedBoard":"([^"]+)"', r0.text) or re.search(r'"board":\{"id":"([^"]+)"', r0.text)
            if not m_csrf or not m_bid:
                return []
            csrf, board_id = m_csrf.group(1), m_bid.group(1)
            headers = {
                "csrf-token": csrf,
                "Origin": base_url,
                "Referer": f"{base_url}/jobs",
                "Content-Type": "application/json",
            }
            for loc in ("United Kingdom", "Europe"):
                offset = 0
                while offset < 1500:
                    r = client.post(
                        f"{base_url}/api-boards/search-jobs",
                        headers=headers,
                        json={
                            "meta": {"size": 100, "from": offset},
                            "board": {"id": board_id, "isParent": True},
                            "query": {"locations": [loc]},
                        },
                    )
                    if r.status_code != 200:
                        break
                    jobs = (r.json() or {}).get("jobs") or []
                    if not jobs:
                        break
                    for job in jobs:
                        blob = " ".join(str(job.get(k) or "") for k in ("applyUrl", "url", "jobUrl"))
                        for plat, slug in extract_ats_from_text(blob):
                            out.setdefault((plat, slug), f"consider:{name}")
                    if len(jobs) < 100:
                        break
                    offset += 100
    except Exception as exc:
        print(f"  [Consider:{name}] err: {type(exc).__name__}: {exc}")
    print(f"  [Layer 1 Consider:{name:16s}] -> {len(out):3d} direct ATS boards")
    return [(p, s, src, 0) for (p, s), src in out.items()]


def harvest_getro_board(name: str, base_url: str) -> list[tuple[str, str, str, int]]:
    """Harvest direct ATS boards from a Getro VC/PE job board via api.getro.com."""
    out: dict[tuple[str, str], str] = {}
    try:
        with httpx.Client(
            follow_redirects=True,
            timeout=18.0,
            headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
        ) as client:
            r0 = client.get(f"{base_url}/jobs")
            if r0.status_code != 200:
                return []
            # Also extract any ATS links directly in initial HTML
            for plat, slug in extract_ats_from_text(r0.text):
                out.setdefault((plat, slug), f"getro:{name}")

            m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r0.text, re.S)
            if not m:
                return [(p, s, src, 0) for (p, s), src in out.items()]
            nd = json.loads(m.group(1))
            net_id = nd.get("props", {}).get("pageProps", {}).get("network", {}).get("id")
            if not net_id:
                return [(p, s, src, 0) for (p, s), src in out.items()]

            headers = {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Origin": base_url,
                "Referer": f"{base_url}/",
                "User-Agent": "Mozilla/5.0",
            }
            # Getro caps each page at 20 hits; paginate up to 100 pages = 2,000 jobs per board
            for page in range(100):
                r = client.post(
                    f"https://api.getro.com/api/v2/collections/{net_id}/search/jobs",
                    headers=headers,
                    json={"hitsPerPage": 20, "page": page},
                )
                if r.status_code != 200:
                    break
                jobs = ((r.json() or {}).get("results") or {}).get("jobs") or []
                if not jobs:
                    break
                for job in jobs:
                    locs = " ".join(str(x) for x in (job.get("searchable_locations") or []))
                    work_mode = str(job.get("work_mode") or "")
                    if not (UK_EMEA_HINT_RE.search(locs) or "remote" in work_mode.lower()):
                        continue
                    url = str(job.get("url") or "")
                    for plat, slug in extract_ats_from_text(url):
                        out.setdefault((plat, slug), f"getro:{name}")
                if len(jobs) < 20:
                    break
    except Exception as exc:
        print(f"  [Getro:{name}] err: {type(exc).__name__}: {exc}")
    print(f"  [Layer 2 Getro:{name:19s}] -> {len(out):3d} UK/EMEA direct ATS boards")
    return [(p, s, src, 0) for (p, s), src in out.items()]


def harvest_pe_directory(name: str, url: str) -> list[tuple[str, str, str, int]]:
    """Harvest company domains + direct ATS links from UK/EU mid-market PE & growth lists."""
    out: dict[tuple[str, str], tuple[str, int]] = {}
    try:
        r = httpx.get(
            url,
            follow_redirects=True,
            timeout=20.0,
            headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
        )
        if r.status_code != 200:
            return []
        text = r.text
        # Direct ATS links first (depth 0)
        for plat, slug in extract_ats_from_text(text):
            out.setdefault((plat, slug), (f"dir:{name}", 0))

        # External portfolio domains -> probe top UK mid-market ATS platforms (depth 1)
        domains = set(
            re.findall(
                r"https?://(?:www\.)?([a-zA-Z0-9-]+\.(?:com|co\.uk|uk|ai|io|co|tech|dev|app|software|cloud|eu|de|fr|nl|se))",
                text,
            )
        )
        dom_count = 0
        for dom in sorted(domains):
            d_low = dom.lower()
            if any(d_low == s or d_low.endswith("." + s) for s in EXTRA_SKIP_DOMAINS):
                continue
            root = d_low.split(".")[0]
            if len(root) < 3 or root in bfs.EXCLUDED_SLUGS or root.isdigit():
                continue
            dom_count += 1
            # UK 10-500 employee B2B SaaS PE/VC companies primarily use Ashby, Greenhouse, Lever, Teamtailor, Pinpoint, Recruitee
            for plat in ("ashby", "greenhouse", "lever", "teamtailor", "pinpoint", "recruitee"):
                out.setdefault((plat, root), (f"dir:{name}", 1))
        print(f"  [Layer 3 Dir:{name:21s}] -> {dom_count:3d} domains ({len(out):4d} ATS slug probes)")
    except Exception as exc:
        print(f"  [Dir:{name}] err: {type(exc).__name__}: {exc}")
    return [(p, s, src, depth) for (p, s), (src, depth) in out.items()]


PE_PORTFOLIO_SITEMAPS: list[tuple[str, str, str]] = [
    ("tenzing_sitemap", "https://tenzing.pe/tenzing_portfolio-sitemap.xml", r"/portfolio/([a-z0-9-]+)/?$"),
    ("frog_sitemap", "https://frogcapital.com/company-post-sitemap.xml", r"/companies/([a-z0-9-]+)/?$"),
    ("main_sitemap", "https://main.nl/company-sitemap.xml", r"/portfolio/([a-z0-9-]+)/?$"),
    ("bowmark_sitemap", "https://www.bowmark.com/sitemaps-1-section-investments-1-sitemap.xml", r"/investments/([a-z0-9-]+)/?$"),
    ("bgf_sitemap", "https://www.bgf.co.uk/portfolio-sitemap.xml", r"/portfolio/([a-z0-9-]+)/?$"),
    ("sep_sitemap", "https://www.sep.co.uk/sitemap.xml", r"/portfolio/([a-z0-9-]+)/?$"),
    ("hg_sitemap", "https://hgcapital.com/sitemap.xml", r"/companies/([a-z0-9-]+)/?$"),
]


def harvest_pe_sitemap(name: str, sitemap_url: str, slug_pattern: str) -> list[tuple[str, str, str, int]]:
    """Extract exact portfolio company slugs from a PE firm's XML sitemap."""
    out: list[tuple[str, str, str, int]] = []
    try:
        r = httpx.get(sitemap_url, follow_redirects=True, timeout=15.0, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code != 200:
            return []
        locs = re.findall(r"<loc>(.*?)</loc>", r.text)
        pat = re.compile(slug_pattern, re.I)
        slugs: set[str] = set()
        for loc in locs:
            m = pat.search(loc.strip())
            if m:
                raw_slug = m.group(1).lower().strip("-")
                # Also try stripped-hyphen variant (e.g. board-intelligence -> boardintelligence)
                for variant in {raw_slug, raw_slug.replace("-", "")}:
                    if len(variant) >= 3 and variant not in bfs.EXCLUDED_SLUGS:
                        slugs.add(variant)
        for s in sorted(slugs):
            for plat in ("ashby", "greenhouse", "lever", "teamtailor", "pinpoint", "recruitee"):
                out.append((plat, s, f"pe_sm:{name}", 1))
        print(f"  [Layer 4 Sitemap:{name:17s}] -> {len(slugs):4d} company slug variants ({len(out):5d} ATS probes)")
    except Exception as exc:
        print(f"  [Sitemap:{name}] err: {type(exc).__name__}: {exc}")
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="Multi-layer BFS harvester for UK/EU growth SaaS & PE portfolios")
    parser.add_argument("--workers", type=int, default=24)
    args = parser.parse_args()

    boards_path = REPO_ROOT / "config" / "boards.yaml"
    db_path = REPO_ROOT / "data" / "private" / "bfs_discovery_queue.db"
    _, existing = bfs.load_existing_boards(boards_path)
    print(f"[Init] Existing verified boards in boards.yaml: {len(existing)}")

    collected: list[tuple[str, str, str, int]] = []

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = []
        for name, url in CONSIDER_BOARDS:
            futs.append(pool.submit(harvest_consider_board, name, url))
        for name, url in GETRO_BOARDS:
            futs.append(pool.submit(harvest_getro_board, name, url))
        for name, url in PE_AND_GROWTH_DIRECTORIES:
            futs.append(pool.submit(harvest_pe_directory, name, url))
        for name, sm_url, pat in PE_PORTFOLIO_SITEMAPS:
            futs.append(pool.submit(harvest_pe_sitemap, name, sm_url, pat))
        # Also include Greylock direct HTML
        futs.append(pool.submit(harvest_pe_directory, "greylock", "https://jobs.greylock.com/jobs"))

        for fut in as_completed(futs):
            collected.extend(fut.result())

    # Deduplicate (prefer depth 0 direct ATS links over depth 1 domain guesses)
    collected.sort(key=lambda x: x[3])
    rows: list[tuple[str, str, str, str, int]] = []
    seen_local: set[tuple[str, str]] = set()
    for plat, slug, src, depth in collected:
        cleaned = bfs.clean_slug(slug)
        if not cleaned:
            continue
        key = (plat, cleaned)
        if key in existing or key in seen_local:
            continue
        seen_local.add(key)
        rows.append((plat, cleaned, bfs.slug_to_company(cleaned), src, depth))

    conn = bfs.init_db(db_path)
    inserted = bfs.enqueue_batch(conn, existing, rows)
    print(f"\n[Seed] Total net-new candidates discovered: {len(rows)} | Newly inserted into BFS queue: {inserted}")

    cur = conn.execute(
        "SELECT ats, COUNT(*) FROM bfs_queue WHERE status='queued' AND ats != 'workable' GROUP BY ats ORDER BY COUNT(*) DESC"
    )
    print("[Queue] Ready to probe (non-Workable):")
    total_ready = 0
    for ats, cnt in cur.fetchall():
        print(f"  {ats:16s}: {cnt}")
        total_ready += cnt
    print(f"  TOTAL READY     : {total_ready}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
