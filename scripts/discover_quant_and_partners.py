#!/usr/bin/env python3
"""Discover & verify live UK/London software ATS boards for:
  1. All London/UK/Various quant firms from Google Sheet 'Quant_firms.xlsx' (data/private/quant_firms_london.json)
  2. Smaller-scale London Quant-Tech / Trading-Infra / Capital-Markets Partner Firms (like GREP Technology Partners)

Crawls each firm's careers page for embedded ATS links (all 15 multi-company ATS connectors including Workday,
Breezy, Gem, Polymer) and probes brand slugs across UK-heavy ATS connectors, then merges verified live
UK/EMEA-Remote software boards into config/boards.yaml with zero duplicates.
"""

from __future__ import annotations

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
from discover_roadmap_5k import (  # noqa: E402
    BREEZY_URL_RE,
    GEM_URL_RE,
    POLYMER_URL_RE,
    WORKDAY_URL_RE,
    _probe_new_ats_generic,
    _probe_workday_fast,
    append_verified_boards_direct,
)
from discover_vc_portfolios import extract_ats_from_text  # noqa: E402
from regektai.crawler import BoardTarget, fetch_board_jobs  # noqa: E402

QUANT_JSON = REPO_ROOT / "data" / "private" / "quant_firms_london.json"
BOARDS_PATH = REPO_ROOT / "config" / "boards.yaml"

# Smaller-scale London quant-tech, low-latency, market-data, risk & trading-infra partner firms (GREP peers)
QUANT_PARTNER_FIRMS: list[tuple[str, str]] = [
    ("Adaptive Financial Consulting", "weareadaptive"),
    ("Chronicle Software", "chroniclesoftware"),
    ("BMLL Technologies", "bmlltech"),
    ("OpenGamma", "opengamma"),
    ("Exactpro", "exactpro"),
    ("Genesis Global", "genesisglobal"),
    ("interop.io (Glue42)", "interopio"),
    ("Finbourne Technology", "finbourne"),
    ("Beacon Platform", "beacon"),
    ("Mosaic Smart Data", "mosaicsmartdata"),
    ("Velox Financial", "veloxfintech"),
    ("Cappitech", "cappitech"),
    ("Baton Systems", "batonsystems"),
    ("Quantexa", "quantexa"),
    ("SigTech", "sigtech"),
    ("FinoComp", "finocomp"),
    ("Exegy", "exegy"),
    ("Pico Quantitative Trading", "pico"),
    ("Beeks Group", "beeksgroup"),
    ("Avelacom", "avelacom"),
    ("Options IT", "optionsit"),
    ("Devexperts", "devexperts"),
    ("OneZero Financial", "onezero"),
    ("Integral Development", "integral"),
    ("LMAX Group", "lmax"),
    ("Aquis Exchange", "aquis"),
    ("KX Systems", "kx"),
    ("Broadway Technology", "broadwaytechnology"),
    ("FlexTrade", "flextrade"),
    ("Trading Technologies", "tradingtechnologies"),
    ("Eventus", "eventus"),
    ("SteelEye", "steeleye"),
    ("Behavox", "behavox"),
    ("Solidus Labs", "soliduslabs"),
    ("Kaiko", "kaiko"),
    ("Amberdata", "amberdata"),
    ("Copper.co", "copper"),
    ("Zodia Custody", "zodiacustody"),
    ("Komainu", "komainu"),
    ("Elwood Technologies", "elwood"),
    ("Talos Trading", "talos"),
    ("Keyrock", "keyrock"),
    ("Wintermute", "wintermute"),
    ("B2C2", "b2c2"),
    ("Hidden Road", "hiddenroad"),
    ("Clear Street", "clearstreet"),
    ("KRM22", "krm22"),
    ("CloudMargin", "cloudmargin"),
    ("Acadia", "acadia"),
    ("Quantile Technologies", "quantile"),
    ("CubeLogic", "cubelogic"),
    ("Fnality International", "fnality"),
    ("HQLAx", "hqla-x"),
    ("Archax", "archax"),
    ("Enfusion", "enfusion"),
    ("Hazeltree", "hazeltree"),
    ("Arcesium", "arcesium"),
    ("FundApps", "fundapps"),
    ("Napier AI", "napierai"),
    ("Featurespace", "featurespace"),
    ("GFT Technologies", "gft"),
    ("Scott Logic", "scottlogic"),
    ("Softwire", "softwire"),
    ("Equal Experts", "equalexperts"),
    ("Mako Trading", "makotrading"),
    ("Maven Securities", "mavensecurities"),
    ("Liquid Capital", "liquidcapital"),
    ("Da Vinci Derivatives", "davinciderivatives"),
    ("G-Research", "gresearch"),
    ("Qube Research & Technologies", "qube-rt"),
    ("XTX Markets", "xtxmarkets"),
    ("Florin Court Capital", "florincourt"),
    ("Squarepoint Capital", "squarepoint"),
    ("Aspect Capital", "aspectcapital"),
    ("Winton Group", "winton"),
    ("GSA Capital", "gsacapital"),
    ("Systematica Investments", "systematica"),
    ("Marshall Wace", "mwam"),
    ("Capula Investment Management", "capula"),
    ("Rokos Capital", "rokoscapital"),
    ("Eisler Capital", "eislercapital"),
    ("Schonfeld", "schonfeld"),
    ("Balyasny", "bamfunds"),
    ("Brevan Howard", "brevanhoward"),
    ("Man Group", "mangroup"),
    ("Cantab Capital", "cantab"),
    ("RavenPack", "ravenpack"),
    ("Quantbot Technologies", "quantbot"),
    ("Fasanara Capital", "fasanara"),
    ("Teza Capital", "teza"),
]


def _name_to_slugs(name: str) -> list[str]:
    low = re.sub(r"\([^)]*\)", " ", name.lower())
    low = re.sub(r"\b(capital|management|group|ltd|limited|llc|llp|inc|partners|investments|investment|asset|fund|funds|trading|markets|securities|technologies|technology|advisors|corp|corporation|financial|global)\b", " ", low)
    low = re.sub(r"[^a-z0-9\s-]", "", low)
    low = re.sub(r"\s+", " ", low).strip()
    out: set[str] = set()
    if 2 <= len(low) <= 28:
        out.add(low.replace(" ", ""))
        if " " in low:
            out.add(low.replace(" ", "-"))
    # Also full name without legal suffix
    full = re.sub(r"\b(ltd|limited|llc|llp|inc|corp|corporation)\b", " ", name.lower())
    full = re.sub(r"[^a-z0-9\s-]", "", full)
    full = re.sub(r"\s+", " ", full).strip()
    if 3 <= len(full) <= 30:
        out.add(full.replace(" ", ""))
        if " " in full:
            out.add(full.replace(" ", "-"))
    return sorted(out)


def _extract_all_ats_from_html(html_text: str) -> list[tuple[str, str]]:
    found: set[tuple[str, str]] = set(extract_ats_from_text(html_text))
    for m in WORKDAY_URL_RE.finditer(html_text):
        tenant, wd, site = m.group(1).lower(), m.group(2).lower(), m.group(3)
        if site.lower() not in {"job", "jobs", "login", "search"}:
            found.add(("workday", f"{tenant}|{wd}|{site}"))
    for m in BREEZY_URL_RE.finditer(html_text):
        s = bfs.clean_slug(m.group(1))
        if s:
            found.add(("breezy", s))
    for m in GEM_URL_RE.finditer(html_text):
        s = bfs.clean_slug(m.group(1))
        if s:
            found.add(("gem", s))
    for m in POLYMER_URL_RE.finditer(html_text):
        s = bfs.clean_slug(m.group(1))
        if s:
            found.add(("polymer", s))
    return sorted(found)


def main() -> int:
    _, existing = bfs.load_existing_boards(BOARDS_PATH)
    print(f"[Quant+Partners] Starting with {len(existing)} existing verified boards")

    firms: list[dict[str, Any]] = json.loads(QUANT_JSON.read_text(encoding="utf-8")) if QUANT_JSON.exists() else []
    print(f"[Quant+Partners] Loaded {len(firms)} London/UK/Various quant firms + {len(QUANT_PARTNER_FIRMS)} quant-tech partner firms")

    candidates: dict[tuple[str, str], str] = {}

    # 1. Crawl each quant firm's careers URL to extract direct embedded ATS links
    def _crawl_career_url(firm: dict[str, Any]) -> tuple[str, list[tuple[str, str]]]:
        url = firm["url"]
        if "linkedin.com" in url.lower():
            return firm["name"], []
        try:
            r = httpx.get(url, follow_redirects=True, timeout=10.0, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 200:
                return firm["name"], _extract_all_ats_from_html(str(r.url) + "\n" + r.text)
        except Exception:
            pass
        return firm["name"], []

    with ThreadPoolExecutor(max_workers=24) as pool:
        for name, pairs in pool.map(_crawl_career_url, firms):
            for plat, slug in pairs:
                if (plat, slug.lower()) not in existing:
                    candidates.setdefault((plat, slug), name)

    print(f"[Quant+Partners] Extracted {len(candidates)} direct ATS boards from quant careers pages")

    # 2. Add slug probes for all quant firms + quant-tech partners across major UK ATS platforms
    ats_probe_list = ("greenhouse", "ashby", "lever", "pinpoint", "smartrecruiters", "teamtailor", "recruitee", "breezy", "gem")
    for firm in firms:
        for slug in _name_to_slugs(firm["name"]):
            cleaned = bfs.clean_slug(slug)
            if not cleaned:
                continue
            for plat in ats_probe_list:
                if (plat, cleaned) not in existing:
                    candidates.setdefault((plat, cleaned), firm["name"])

    for comp_name, base_slug in QUANT_PARTNER_FIRMS:
        for slug in {base_slug, base_slug.replace("-", "")}:
            cleaned = bfs.clean_slug(slug)
            if not cleaned:
                continue
            for plat in ats_probe_list:
                if (plat, cleaned) not in existing:
                    candidates.setdefault((plat, cleaned), comp_name)

    print(f"[Quant+Partners] Probing {len(candidates)} total net-new ATS candidates at 36 workers...")

    verified: list[dict[str, Any]] = []

    def _probe_one(item: tuple[tuple[str, str], str]) -> dict[str, Any] | None:
        (plat, slug), comp = item
        if plat == "workday":
            res = _probe_workday_fast(slug)
            if res:
                res["company"] = comp
            return res
        if plat in ("breezy", "gem", "polymer"):
            res = _probe_new_ats_generic(plat, slug)
            if res:
                res["company"] = comp
            return res
        if plat == "workable":
            w = bfs.probe_workable_lightweight(0, slug)
            if w["status"] == "verified":
                return {"company": comp, "ats": "workable", "slug": slug, "vertical": "previous_job_parity"}
            return None
        board = BoardTarget(company=comp, ats=plat, slug=slug, vertical="previous_job_parity")  # type: ignore[arg-type]
        try:
            jobs, err = fetch_board_jobs(board, timeout=10.0)
            if err or not jobs:
                return None
            for j in jobs:
                if bfs.SOFTWARE_TITLE_RE.search(j.title) and bfs.YC_UK_EMEA_RE.search(j.location):
                    return {"company": comp, "ats": plat, "slug": slug, "vertical": "previous_job_parity"}
        except Exception:
            return None
        return None

    with ThreadPoolExecutor(max_workers=36) as pool:
        futs = [pool.submit(_probe_one, item) for item in candidates.items()]
        done = 0
        for fut in as_completed(futs):
            done += 1
            res = fut.result()
            if res:
                verified.append(res)
            if done % 400 == 0 or done == len(candidates):
                print(f"  Progress: {done}/{len(candidates)} | verified={len(verified)}")

    added = append_verified_boards_direct(verified)
    _, updated = bfs.load_existing_boards(BOARDS_PATH)
    print(f"\n[Quant+Partners COMPLETE] Merged +{sum(added.values())} verified boards: {added} -> total boards.yaml={len(updated)}")
    for v in verified:
        print(f"  + {v['ats']:15s} | {v['slug']:28s} | {v['company']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
