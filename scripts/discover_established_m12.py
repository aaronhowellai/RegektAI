#!/usr/bin/env python3
"""Method 1 (Reverse-ATS Search via Brave/SerpAPI) + Method 2 (UK Mid-Market PE & Trade Directories).

Executes 3 distinct deep waves targeting 10-30 year old established UK firms modernising/scaling AI & engineering
across Software Development, Financial Services, Staffing & Recruiting, Professional Services, Event Services,
and Consulting Services.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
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
from discover_growth_bfs import EXTRA_SKIP_DOMAINS  # noqa: E402
from discover_vc_portfolios import extract_ats_from_text  # noqa: E402


def load_env() -> None:
    env_file = REPO_ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


ATS_SITES = [
    "pinpointhq.com",
    "teamtailor.com",
    "jobs.smartrecruiters.com",
    "jobs.lever.co",
    "boards.greenhouse.io",
    "job-boards.greenhouse.io",
    "jobs.ashbyhq.com",
    "recruitee.com",
    "bamboohr.com",
    "jobs.personio.com",
    "ats.rippling.com",
]

WAVE1_TRIGGERS = [
    '("AI Engineer" OR "GenAI" OR "LLM") (London OR UK OR "United Kingdom" OR Bristol OR Cambridge)',
    '("AI Transformation" OR "Internal AI" OR "Applied AI") (London OR UK OR "United Kingdom")',
    '("Product Engineer" OR "Automation Engineer") (London OR UK OR "United Kingdom" OR Cambridge)',
]

WAVE2_INDUSTRY_TRIGGERS = [
    '("Financial Services" OR "Wealth Management" OR "Asset Management" OR "Insurance") ("Software Engineer" OR "AI" OR "Python") (London OR UK)',
    '("Recruitment" OR "Staffing" OR "Executive Search" OR "Talent") ("Software Engineer" OR "AI" OR "Data" OR "Automation") (London OR UK)',
    '("Consulting" OR "Consultancy" OR "Advisory" OR "Professional Services") ("Software Engineer" OR "AI" OR "Python") (London OR UK)',
    '("Events" OR "Conferences" OR "Exhibitions" OR "B2B Media" OR "Intelligence") ("Software Engineer" OR "Developer" OR "AI") (London OR UK)',
]

WAVE3_ROLE_TRIGGERS = [
    '("Forward Deployed" OR "Solutions Engineer" OR "Deployment Engineer") (London OR UK OR "United Kingdom")',
    '("Full Stack" OR "Full-Stack") Python (London OR Bristol OR Cambridge OR Manchester OR Edinburgh)',
    '("Backend Engineer" OR "Software Developer" OR "Platform Engineer") Python (London OR Cambridge OR Bristol OR UK)',
]

UK_MIDMARKET_PE_URLS = [
    ("exponent_pe", "https://www.exponentpe.com/companies/"),
    ("bridgepoint_pe", "https://www.bridgepoint.eu/investment-strategies/private-equity/our-investments"),
    ("sovereign_pe", "https://www.sovereigncapital.co.uk/investments/"),
    ("august_equity_pe", "https://www.augustequity.com/investments/"),
    ("palatine_pe", "https://palatinepe.com/investments/"),
    ("synova_pe", "https://www.synova.pe/investments/"),
    ("eci_pe", "https://www.ecipartners.com/investments/"),
    ("fpe_pe", "https://www.fpecapital.com/investments/"),
    ("graphite_pe", "https://www.graphitecapital.com/investments/"),
    ("montagu_pe", "https://www.montagu.com/companies/"),
    ("equistone_pe", "https://www.equistonepe.com/investments"),
    ("cbpe_pe", "https://www.cbpe.com/investments/"),
    ("phoenix_pe", "https://www.phoenix-equity.com/investments/"),
    ("waterland_pe", "https://waterlandpe.com/investments/"),
    ("mml_pe", "https://www.mmlcapital.com/investments/"),
    ("horizon_pe", "https://www.horizoncapital.co.uk/investments/"),
    ("yfm_pe", "https://yfmep.com/portfolio/"),
    ("maven_pe", "https://www.mavencp.com/portfolio"),
    ("beringea_pe", "https://www.beringea.com/portfolio"),
    ("psg_pe", "https://www.psgequity.com/portfolio"),
    ("verdane_pe", "https://verdane.com/companies/"),
    ("nordic_cap_pe", "https://www.nordiccapital.com/portfolio/"),
    ("vista_pe", "https://www.vistaequitypartners.com/companies/portfolio/"),
    ("thoma_bravo_pe", "https://www.thomabravo.com/companies"),
    ("francisco_pe", "https://www.franciscopartners.com/investments"),
    ("battery_pe", "https://www.battery.com/list-of-all-companies/"),
]

TRADE_DIRECTORIES = [
    ("mca_consulting", "https://www.mca.org.uk/member-directory/"),
    ("aeo_events", "https://www.aeo.org.uk/members"),
    ("apsco_staffing", "https://www.apsco.org/member-directory"),
    ("megabuyte", "https://www.megabuyte.com/"),
]

# Established 10-30 yr old UK firms across Consulting, Events/B2B Media, Staffing, Financial & Professional Services
ESTABLISHED_UK_FIRMS = [
    # Events / B2B Media / Market Intelligence (GDS Group & PE Insights peers)
    "informa", "hyve", "closerstill", "closerstillmedia", "terrapinn", "clarionevents", "clarion",
    "iqpc", "dmgevents", "ascential", "relx", "euromoney", "delinian", "montgomerygroup",
    "nineteengroup", "easyfairs", "williamreed", "haymarket", "futureplc", "globaldata",
    "argusmedia", "fastmarkets", "woodmackenzie", "mintel", "kantar", "yougov", "gartner",
    "forrester", "incisivemedia", "infopro-digital", "infoprodigital", "wilmington",
    "withintelligence", "peimedia", "pei", "mergermarket", "iongroup", "preqin", "pitchbook",
    "dealogic", "wealthbriefing", "clearviewpublishing", "stepstone", "arena-international",
    "arena-events", "reedexhibitions", "rxglobal", "imn", "ftlive", "economist", "money2020",
    # Consulting & Tech/Engineering Consultancies (TTP & Board Intelligence peers)
    "baringa", "paconsulting", "newtoneurope", "newton", "moorhouseconsulting", "northhighland",
    "slalom", "credera", "bjss", "kainos", "scottlogic", "madetech", "softwire", "equalexperts",
    "infinityworks", "publicissapient", "capco", "siapartners", "elixirr", "simonkucher",
    "oliverwyman", "lek", "occstrategy", "alixpartners", "fticonsulting", "alvarezandmarsal",
    "cambridgeconsultants", "sagentia", "sagenciagroup", "frazernash", "atkinsrealis", "arup",
    "mottmacdonald", "ricardo", "horibamira", "endava", "globant", "epam", "thoughtworks",
    "anddigital", "version1", "methods", "redbadger", "zuhlke", "kinandcarta", "valtech",
    "answerdigital", "opencast", "hippodigital", "dxw", "tpXimpact", "tpximpact", "solirius",
    "enginegroup", "kpmg", "bdo", "grantthornton", "rsmuk", "mazars", "evelynpartners",
    "azets", "moorekingston", "crowe", "mishcon", "pinsentmasons", "cliffordchance", "linklaters",
    "freshfields", "allenovery", "herbertsmithfreehills", "dacbeachcroft", "addleshawgoddard",
    # Staffing & Recruiting (Live Digital Recruitment peers scaling internal AI)
    "sthree", "hays", "pagegroup", "michaelpage", "robertwalters", "morganmckinley", "harveynash",
    "nashsquared", "nigelfrank", "frankrecruitment", "tenthrevolution", "investigo", "oliverjames",
    "lafosse", "lorien", "impellam", "reed", "randstad", "adecco", "roberthalf", "xcede",
    "ohogroup", "understandingrecruitment", "burnssheehan", "austinfraser", "opustalent",
    "sr2rec", "trinnovo", "venturi", "signifytechnology", "spectrumit", "harnham", "evolutionjobs",
    "kdrtalent", "methodresourcing", "sandersonplc", "futureheads", "phair", "gattaca",
    "venngroup", "huntress", "morganhunt", "marksattin", "kennedy-pearce", "charltonmorris",
    "goodmanmasson", "emersonchase", "harvey-nash", "realstaffing", "computerfutures",
    # Established UK Financial Services / Wealth / Asset Mgmt / InsurTech (10-30 yrs old)
    "hargreaveslansdown", "ajbell", "stjamesplace", "quilter", "rathbones", "brewindolphin",
    "schroders", "abrdn", "jupiteram", "man", "mangroup", "bailliegifford", "ninetyone",
    "ashmore", "liontrust", "polarcapital", "impaxam", "m&g", "mandg", "aviva", "legalandgeneral",
    "phoenixgroup", "hiscox", "beazley", "lancashire", "directline", "admiral", "hastingsdirect",
    "esure", "howdengroup", "howden", "marsh", "aon", "willistowerswatson", "wtw", "gallagher",
    "lockton", "miller-insurance", "bupa", "vitality", "iggroup", "cmcmarkets", "plus500",
    "tp-icap", "tpicap", "marex", "barchart", "lseg", "closebrothers", "paragonbank", "shawbrook",
    "osbgroup", "aldermore", "metrobank", "starlingbank", "monzo", "oaknorth", "atom-bank",
    "atombank", "tandem", "zopa", "fundingcircle", "iwoca", "esme", "marketfinance",
    "worldpay", "checkout", "gocardless", "wise", "transferwise", "revolut", "clearbank",
    "modulr", "form3", "thoughtmachine", "10xbanking", "mambu", "temenos", "finastra",
    "fisglobal", "ssctech", "broadridge", "factset", "morningstar", "bloomberg", "moodys",
    "spglobal", "fitch", "experian", "equifax", "transunion", "callcredit",
]


def brave_search_urls(query: str, api_key: str, count: int = 20) -> list[str]:
    urls: list[str] = []
    try:
        r = httpx.get(
            "https://api.search.brave.com/res/v1/web/search",
            params={"q": query, "count": count, "country": "gb"},
            headers={"X-Subscription-Token": api_key, "Accept": "application/json"},
            timeout=15.0,
        )
        if r.status_code == 200:
            for item in (r.json().get("web") or {}).get("results") or []:
                if u := item.get("url"):
                    urls.append(str(u))
        elif r.status_code == 429:
            time.sleep(1.2)
    except Exception:
        pass
    return urls


def serpapi_search_urls(query: str, api_key: str, num: int = 30) -> list[str]:
    urls: list[str] = []
    try:
        r = httpx.get(
            "https://serpapi.com/search.json",
            params={"engine": "google", "q": query, "gl": "uk", "hl": "en", "num": num, "api_key": api_key},
            timeout=20.0,
        )
        if r.status_code == 200:
            for item in r.json().get("organic_results") or []:
                if u := item.get("link"):
                    urls.append(str(u))
    except Exception:
        pass
    return urls


def run_reverse_ats_search(
    triggers: list[str],
    tag: str,
    brave_key: str,
    serp_key: str,
    workers: int = 8,
) -> list[tuple[str, str, str, int]]:
    queries: list[tuple[str, str]] = []
    for site in ATS_SITES:
        for trig in triggers:
            queries.append((site, f"site:{site} {trig}"))

    print(f"[{tag}] Running {len(queries)} reverse-ATS search queries (Brave + SerpAPI)...")
    found: dict[tuple[str, str], str] = {}

    def _run_q(item: tuple[str, str]) -> list[tuple[str, str]]:
        site, q = item
        urls: list[str] = []
        if brave_key:
            urls.extend(brave_search_urls(q, brave_key, count=20))
        if serp_key and site in {"pinpointhq.com", "teamtailor.com", "jobs.smartrecruiters.com", "jobs.lever.co", "boards.greenhouse.io", "jobs.ashbyhq.com"}:
            urls.extend(serpapi_search_urls(q, serp_key, num=30))
        return extract_ats_from_text("\n".join(urls))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_run_q, item) for item in queries]
        for fut in as_completed(futs):
            for plat, slug in fut.result():
                found.setdefault((plat, slug), tag)

    print(f"[{tag}] Extracted {len(found)} unique ATS boards from reverse-ATS search")
    return [(p, s, src, 0) for (p, s), src in found.items()]


def scrape_pe_and_sitemaps(urls: list[tuple[str, str]], tag: str, workers: int = 24) -> list[tuple[str, str, str, int]]:
    """Fetch portfolio pages + try sitemap_index.xml / sitemap.xml for each PE/directory."""
    out: dict[tuple[str, str], tuple[str, int]] = {}
    subpages_to_crawl: list[tuple[str, str]] = []

    def _fetch_one(item: tuple[str, str]) -> tuple[str, list[tuple[str, str]], list[str], list[str]]:
        name, url = item
        direct: list[tuple[str, str]] = []
        domains: list[str] = []
        sublinks: list[str] = []
        base = re.match(r"(https?://[^/]+)", url).group(1)
        try:
            with httpx.Client(follow_redirects=True, timeout=12.0, headers={"User-Agent": "Mozilla/5.0"}) as c:
                r = c.get(url)
                if r.status_code == 200:
                    direct.extend(extract_ats_from_text(r.text))
                    for d in re.findall(r"https?://(?:www\.)?([a-zA-Z0-9-]+\.(?:com|co\.uk|uk|ai|io|co|tech|dev|software|cloud|eu))", r.text):
                        dl = d.lower()
                        if not any(dl == s or dl.endswith("." + s) for s in EXTRA_SKIP_DOMAINS):
                            domains.append(dl.split(".")[0])
                    # Collect internal portfolio/investment/company subpages for depth-2 BFS
                    for m in re.findall(r'href="(https?://[^"]+/(?:portfolio|investments|companies|case-studies|members)/[a-z0-9-]+/?)"', r.text, re.I):
                        if m.startswith(base) and m.rstrip("/") != url.rstrip("/"):
                            sublinks.append(m)
                # Also check sitemap_index.xml / sitemap.xml for portfolio slugs
                for sm in (f"{base}/sitemap_index.xml", f"{base}/sitemap.xml"):
                    rs = c.get(sm)
                    if rs.status_code == 200 and "<loc>" in rs.text:
                        locs = re.findall(r"<loc>(.*?)</loc>", rs.text)
                        for loc in locs:
                            m_sub = re.search(r"/(?:portfolio|investments|companies|company)/([a-z0-9-]+)/?$", loc, re.I)
                            if m_sub:
                                domains.append(m_sub.group(1).lower())
                                domains.append(m_sub.group(1).lower().replace("-", ""))
                        # Follow portfolio child sitemaps
                        for child in [l for l in locs if l.endswith(".xml") and any(k in l.lower() for k in ("portfol", "invest", "compan", "member"))][:2]:
                            rc = c.get(child)
                            if rc.status_code == 200:
                                for loc2 in re.findall(r"<loc>(.*?)</loc>", rc.text):
                                    m2 = re.search(r"/([a-z0-9-]+)/?$", loc2.rstrip("/"), re.I)
                                    if m2:
                                        s2 = m2.group(1).lower()
                                        domains.append(s2)
                                        domains.append(s2.replace("-", ""))
                        break
        except Exception:
            pass
        return (name, direct, list(set(domains)), list(set(sublinks))[:40])

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for name, direct, domains, sublinks in pool.map(_fetch_one, urls):
            for p, s in direct:
                out.setdefault((p, s), (f"{tag}:{name}", 0))
            for root in domains:
                if len(root) >= 3 and root not in bfs.EXCLUDED_SLUGS and not root.isdigit():
                    for plat in ("ashby", "greenhouse", "lever", "teamtailor", "pinpoint", "recruitee", "smartrecruiters"):
                        out.setdefault((plat, root), (f"{tag}:{name}", 1))
            for sl in sublinks:
                subpages_to_crawl.append((name, sl))
            if direct or domains:
                print(f"  [{tag}:{name:18s}] direct={len(direct):2d} | slugs={len(domains):3d} | subpages={len(sublinks):2d}")

    return [(p, s, src, d) for (p, s), (src, d) in out.items()]


def crawl_depth2_subpages(urls: list[tuple[str, str]], tag: str, workers: int = 32) -> list[tuple[str, str, str, int]]:
    """Depth-2 BFS: follow portfolio/member subpages on PE & trade sites to extract company domains & ATS links."""
    subpages: list[tuple[str, str]] = []

    def _collect_subpages(item: tuple[str, str]) -> list[tuple[str, str]]:
        name, url = item
        base = re.match(r"(https?://[^/]+)", url).group(1)
        found_subs: set[str] = set()
        try:
            r = httpx.get(url, follow_redirects=True, timeout=12.0, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 200:
                for m in re.findall(r'href="([^"]+)"', r.text):
                    full = m if m.startswith("http") else (base + m if m.startswith("/") else "")
                    if full.startswith(base) and re.search(r"/(?:portfolio|investments|companies|members|member-directory)/[a-z0-9-]+/?$", full, re.I):
                        if full.rstrip("/") != url.rstrip("/"):
                            found_subs.add(full)
        except Exception:
            pass
        return [(name, u) for u in sorted(found_subs)[:60]]

    with ThreadPoolExecutor(max_workers=20) as pool:
        for res in pool.map(_collect_subpages, urls):
            subpages.extend(res)

    print(f"[{tag}] Depth-2 BFS crawling {len(subpages)} portfolio/member subpages with {workers} workers...")
    out: dict[tuple[str, str], tuple[str, int]] = {}

    def _crawl_sub(item: tuple[str, str]) -> tuple[str, list[tuple[str, str]], list[str]]:
        name, u = item
        direct: list[tuple[str, str]] = []
        roots: list[str] = []
        try:
            r = httpx.get(u, follow_redirects=True, timeout=10.0, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 200:
                direct.extend(extract_ats_from_text(r.text))
                for d in re.findall(r"https?://(?:www\.)?([a-zA-Z0-9-]+\.(?:com|co\.uk|uk|ai|io|co|tech|dev|software|cloud|eu))", r.text):
                    dl = d.lower()
                    if not any(dl == s or dl.endswith("." + s) for s in EXTRA_SKIP_DOMAINS):
                        roots.append(dl.split(".")[0])
        except Exception:
            pass
        return (name, direct, list(set(roots)))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for name, direct, roots in pool.map(_crawl_sub, subpages):
            for p, s in direct:
                out.setdefault((p, s), (f"{tag}:{name}", 0))
            for root in roots:
                if len(root) >= 3 and root not in bfs.EXCLUDED_SLUGS and not root.isdigit():
                    for plat in ("ashby", "greenhouse", "lever", "teamtailor", "pinpoint", "recruitee", "smartrecruiters"):
                        out.setdefault((plat, root), (f"{tag}:{name}", 2))

    print(f"[{tag}] Depth-2 BFS extracted {len(out)} ATS candidate probes")
    return [(p, s, src, d) for (p, s), (src, d) in out.items()]


def main() -> int:
    load_env()
    parser = argparse.ArgumentParser(description="Method 1 + Method 2 3-Wave BFS Discovery")
    parser.add_argument("--wave", type=int, choices=[1, 2, 3], required=True)
    parser.add_argument("--workers", type=int, default=32)
    args = parser.parse_args()

    brave_key = os.getenv("BRAVE_SEARCH_API_KEY", "")
    serp_key = os.getenv("SERPAPI_API_KEY", "")

    boards_path = REPO_ROOT / "config" / "boards.yaml"
    db_path = REPO_ROOT / "data" / "private" / "bfs_discovery_queue.db"
    _, existing = bfs.load_existing_boards(boards_path)
    print(f"[Wave {args.wave}] Starting with {len(existing)} existing verified boards")

    collected: list[tuple[str, str, str, int]] = []

    if args.wave == 1:
        collected.extend(run_reverse_ats_search(WAVE1_TRIGGERS, "m1_w1_ai", brave_key, serp_key, workers=6))
        collected.extend(scrape_pe_and_sitemaps(UK_MIDMARKET_PE_URLS, "m2_w1_pe", workers=args.workers))
    elif args.wave == 2:
        collected.extend(run_reverse_ats_search(WAVE2_INDUSTRY_TRIGGERS, "m1_w2_ind", brave_key, serp_key, workers=6))
        collected.extend(scrape_pe_and_sitemaps(TRADE_DIRECTORIES, "m2_w2_dir", workers=args.workers))
        # Seed established 10-30 yr old UK firms across all 8 major mid-market ATS platforms
        for firm in ESTABLISHED_UK_FIRMS:
            clean = bfs.clean_slug(firm)
            if not clean:
                continue
            for plat in ("ashby", "greenhouse", "lever", "teamtailor", "pinpoint", "recruitee", "smartrecruiters", "bamboohr", "personio", "rippling"):
                collected.append((plat, clean, "m2_w2_uk_est", 1))
    elif args.wave == 3:
        collected.extend(run_reverse_ats_search(WAVE3_ROLE_TRIGGERS, "m1_w3_roles", brave_key, serp_key, workers=6))
        collected.extend(crawl_depth2_subpages(UK_MIDMARKET_PE_URLS + TRADE_DIRECTORIES, "m2_w3_d2", workers=args.workers))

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
    print(f"[Wave {args.wave}] Net-new discovered: {len(rows)} | Newly queued: {inserted}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
