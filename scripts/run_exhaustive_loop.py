#!/usr/bin/env python3
"""Exhaustive 3-Engine Enterprise + Mid-Market Discovery Loop (No Headcount Cap).

Runs 3 high-yield engines in rounds until every engine reaches exhaustion:
  - Engine 1 (Reverse-ATS Matrix): Geo-sharded x Role-sharded Brave + SerpAPI queries across 11 ATS hosts.
      Stops when frontier=0 OR 3 consecutive batches yield <3 verified boards OR quota exhausted.
  - Engine 2 (Enterprise & Global Mega-Funds): Live FTSE 100/250 + S&P 500 + EuroStoxx 50 constituent lists
      plus 35+ global mega-PE/VC Consider & Getro job boards. Runs until fully drained.
  - Engine 3 (Paginated Wayback CDX): Resumable resumeKey pagination across all 10 non-Workable ATS prefixes
      (uncapped). Per-platform stops at CDX EOF OR 2 consecutive rounds yielding <3 verified boards.

Every round deduplicates against config/boards.yaml + bfs_discovery_queue.db, probes at 40 workers,
and merges verified live UK/EMEA-Remote software boards directly into config/boards.yaml.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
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
from discover_established_m12 import (  # noqa: E402
    ATS_SITES,
    brave_search_urls,
    load_env,
    serpapi_search_urls,
)
from discover_growth_bfs import harvest_consider_board, harvest_getro_board  # noqa: E402
from discover_vc_portfolios import extract_ats_from_text  # noqa: E402

BOARDS_PATH = REPO_ROOT / "config" / "boards.yaml"
DB_PATH = REPO_ROOT / "data" / "private" / "bfs_discovery_queue.db"

PROBE_PLATFORMS = [
    "ashby",
    "greenhouse",
    "lever",
    "smartrecruiters",
    "teamtailor",
    "pinpoint",
    "recruitee",
    "personio",
    "rippling",
    "bamboohr",
]

# Engine 1: Expanded Role x Geo Matrix (No Headcount Cap)
ROLE_BUCKETS = [
    '("AI Engineer" OR "Applied AI" OR "Agentic AI" OR "GenAI" OR "LLM")',
    '("Software Engineer" OR "Software Developer") Python',
    '("Full Stack" OR "Full-Stack") (TypeScript OR React OR Python)',
    '("Backend Engineer" OR "API Engineer" OR "Systems Engineer") (Python OR Go OR Java)',
    '("Platform Engineer" OR "Cloud Engineer" OR "DevOps" OR "SRE")',
    '("Data Engineer" OR "ML Engineer" OR "Machine Learning Engineer")',
    '("Product Engineer" OR "Forward Deployed" OR "Solutions Engineer")',
    '("Automation Engineer" OR "Integration Engineer" OR "AI Transformation")',
    '("Graduate Software" OR "Junior Software" OR "Associate Software" OR "Early Career" Engineer)',
    # V2 Expansion (Broader stacks & enterprise engineering titles to discover live UK ATS boards)
    '("React" OR "Next.js" OR "Node.js") ("Software Engineer" OR "Developer")',
    '("FastAPI" OR "Django" OR "Flask" OR "PostgreSQL") Engineer',
    '("C#" OR ".NET" OR "Java" OR "Golang" OR "Rust") ("Software Engineer" OR "Developer")',
    '("QA Automation" OR "SDET" OR "Test Automation" OR "Playwright") Engineer',
    '("Security Engineer" OR "DevSecOps" OR "Infrastructure Engineer")',
    '("Technical Solutions" OR "Sales Engineer" OR "Implementation Engineer")',
    '("Data Scientist" OR "Analytics Engineer" OR "AI Researcher")',
    '("RAG" OR "LangChain" OR "OpenAI" OR "Anthropic" OR "MCP") Engineer',
]

UK_GEO_SHARDS = [
    '"London"',
    '("Cambridge" OR "Oxford")',
    '("Bristol" OR "Bath" OR "Reading")',
    '("Manchester" OR "Leeds" OR "Birmingham")',
    '("Edinburgh" OR "Glasgow" OR "Belfast")',
    '("Remote" "United Kingdom")',
    # V2 Geo Expansion
    '("Brighton" OR "Guildford" OR "Southampton" OR "Exeter")',
    '("Nottingham" OR "Sheffield" OR "York" OR "Newcastle")',
    '("Cardiff" OR "Liverpool" OR "Coventry" OR "Milton Keynes")',
    '("EMEA" "Remote")',
    '("UK" "Hybrid")',
]

# Engine 2: Global Mega-PE / Growth Funds (Consider & Getro auto-discovery)
MEGA_FUND_DOMAINS = [
    ("kkr", "kkr.com"),
    ("blackstone", "blackstone.com"),
    ("baincapital", "baincapital.com"),
    ("baincapitalventures", "baincapitalventures.com"),
    ("tpg", "tpg.com"),
    ("warburgpincus", "warburgpincus.com"),
    ("silverlake", "silverlake.com"),
    ("ta_associates", "ta.com"),
    ("advent", "adventinternational.com"),
    ("carlyle", "carlyle.com"),
    ("permira", "permira.com"),
    ("apax", "apax.com"),
    ("cinven", "cinven.com"),
    ("cvc", "cvc.com"),
    ("eqt", "eqtgroup.com"),
    ("coatue", "coatue.com"),
    ("benchmark", "benchmark.com"),
    ("foundersfund", "foundersfund.com"),
    ("thrive", "thrivecap.com"),
    ("firstround", "firstround.com"),
    ("menlovc", "menlovc.com"),
    ("redpoint", "redpoint.com"),
    ("ivp", "ivp.com"),
    ("ribbit", "ribbitcap.com"),
    ("qed", "qedinvestors.com"),
    ("point72", "p72.vc"),
    ("gv", "gv.com"),
    ("capitalg", "capitalg.com"),
    ("m12", "m12.vc"),
    ("craftventures", "craftventures.com"),
    ("dragoneer", "dragoneer.com"),
    ("tiger", "tigerglobal.com"),
    ("softbank", "visionfund.com"),
    ("battery", "battery.com"),
    ("scalevp", "scalevp.com"),
    ("sapphire", "sapphireventures.com"),
    ("iconiq", "iconiqcapital.com"),
    ("felicis", "felicis.com"),
    ("luxcapital", "luxcapital.com"),
    ("amplify", "amplifypartners.com"),
    ("unusual", "unusual.vc"),
    ("greylock", "greylock.com"),
    ("indexventures", "indexventures.com"),
    ("northzone", "northzone.com"),
    ("seedcamp", "seedcamp.com"),
    ("localglobe", "localglobe.vc"),
    ("blossom", "blossomcap.com"),
    ("felix", "felixcap.com"),
    ("cherry", "cherry.vc"),
    ("octopus", "octopusventures.com"),
    ("molten", "moltenventures.com"),
    ("partech", "partech.com"),
    ("eightroads", "eightroads.com"),
    ("highlandeurope", "highlandeurope.com"),
]

# Engine 3: Full Paginated Wayback CDX Prefixes
CDX_TARGETS: list[tuple[str, str, str]] = [
    ("smartrecruiters", "jobs.smartrecruiters.com/*", "path"),
    ("greenhouse", "boards.greenhouse.io/*", "path"),
    ("greenhouse", "job-boards.greenhouse.io/*", "path"),
    ("ashby", "jobs.ashbyhq.com/*", "path"),
    ("lever", "jobs.lever.co/*", "path"),
    ("teamtailor", "*.teamtailor.com/*", "subdomain"),
    ("pinpoint", "*.pinpointhq.com/*", "subdomain"),
    ("recruitee", "*.recruitee.com/*", "subdomain"),
    ("personio", "*.jobs.personio.com/*", "subdomain"),
    ("rippling", "ats.rippling.com/*", "path"),
]


def init_loop_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS search_frontier (
            qhash TEXT PRIMARY KEY,
            site TEXT NOT NULL,
            query TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            hits INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS cdx_state (
            target_key TEXT PRIMARY KEY,
            ats TEXT NOT NULL,
            pattern TEXT NOT NULL,
            resume_key TEXT NOT NULL DEFAULT '',
            exhausted INTEGER NOT NULL DEFAULT 0,
            low_yield_streak INTEGER NOT NULL DEFAULT 0,
            total_seeded INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


def seed_search_frontier(conn: sqlite3.Connection) -> int:
    ts = bfs.now_iso()
    added = 0
    for site in ATS_SITES:
        for role in ROLE_BUCKETS:
            for geo in UK_GEO_SHARDS:
                q = f"site:{site} {role} {geo}"
                qh = hashlib.sha1(q.encode("utf-8")).hexdigest()[:16]
                cur = conn.execute(
                    "INSERT OR IGNORE INTO search_frontier (qhash, site, query, status, hits, updated_at) VALUES (?, ?, ?, 'pending', 0, ?)",
                    (qh, site, q, ts),
                )
                if cur.rowcount > 0:
                    added += 1
    conn.commit()
    return added


def brave_search_paginated(query: str, api_key: str, pages: int = 2) -> list[str]:
    """Query Brave Search API across multiple result offsets (20 results/page), zero SerpAPI calls."""
    urls: list[str] = []
    for offset in range(pages):
        try:
            r = httpx.get(
                "https://api.search.brave.com/res/v1/web/search",
                params={"q": query, "count": 20, "offset": offset, "country": "gb"},
                headers={"X-Subscription-Token": api_key, "Accept": "application/json"},
                timeout=15.0,
            )
            if r.status_code == 200:
                results = (r.json().get("web") or {}).get("results") or []
                for item in results:
                    if u := item.get("url"):
                        urls.append(str(u))
                if len(results) < 15:
                    break
            elif r.status_code in (402, 429):
                time.sleep(1.5)
                break
            else:
                break
        except Exception:
            break
    return urls


def run_engine1_batch(
    conn: sqlite3.Connection,
    existing: set[tuple[str, str]],
    brave_key: str,
    serp_key: str,
    batch_size: int = 36,
    workers: int = 6,
) -> tuple[int, bool]:
    """Run next batch of unexecuted Reverse-ATS queries via Brave Search API only (SerpAPI disabled)."""
    rows = conn.execute(
        "SELECT qhash, site, query FROM search_frontier WHERE status='pending' ORDER BY rowid LIMIT ?",
        (batch_size,),
    ).fetchall()
    if not rows:
        return 0, False

    found: dict[tuple[str, str], str] = {}
    updates: list[tuple[int, str, str]] = []
    ts = bfs.now_iso()

    def _exec(item: tuple[str, str, str]) -> tuple[str, list[tuple[str, str]]]:
        qh, _site, q = item
        urls = brave_search_paginated(q, brave_key, pages=2) if brave_key else []
        return qh, extract_ats_from_text("\n".join(urls))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for qh, pairs in pool.map(_exec, rows):
            updates.append((len(pairs), ts, qh))
            for p, s in pairs:
                found.setdefault((p, s), "e1_rev_ats")

    conn.executemany("UPDATE search_frontier SET status='done', hits=?, updated_at=? WHERE qhash=?", updates)
    conn.commit()

    batch_rows: list[tuple[str, str, str, str, int]] = []
    for (plat, slug), src in found.items():
        cleaned = bfs.clean_slug(slug)
        if cleaned and (plat, cleaned) not in existing:
            batch_rows.append((plat, cleaned, bfs.slug_to_company(cleaned), src, 0))
    inserted = bfs.enqueue_batch(conn, existing, batch_rows)
    rem = conn.execute("SELECT COUNT(*) FROM search_frontier WHERE status='pending'").fetchone()[0]
    print(f"  [Engine 1 Reverse-ATS] ran {len(rows)} queries -> {len(found)} ATS hits -> +{inserted} queued ({rem} queries left)")
    return inserted, rem > 0


def run_engine2_enterprise(
    conn: sqlite3.Connection,
    existing: set[tuple[str, str]],
    workers: int = 32,
) -> int:
    """Discover mega-PE/VC Consider & Getro boards + live FTSE 100/250 & S&P 500 constituents."""
    print("  [Engine 2 Enterprise] Probing 54 mega-PE/VC Consider & Getro job boards + FTSE 100/250 & S&P 500 indices...")
    collected: list[tuple[str, str, str, int]] = []

    # 2A. Auto-discover jobs.<domain> & careers.<domain> for mega-funds
    def _probe_fund(item: tuple[str, str]) -> list[tuple[str, str, str, int]]:
        name, dom = item
        for prefix in ("jobs", "careers"):
            base = f"https://{prefix}.{dom}"
            try:
                r = httpx.get(f"{base}/jobs", follow_redirects=True, timeout=8.0, headers={"User-Agent": "Mozilla/5.0"})
                if r.status_code != 200:
                    continue
                t = r.text
                if "csrfToken" in t and "consider" in t.lower():
                    return harvest_consider_board(f"mega_{name}", base)
                if "getro" in t.lower() or "__NEXT_DATA__" in t:
                    res = harvest_getro_board(f"mega_{name}", base)
                    if res:
                        return res
                direct = extract_ats_from_text(t)
                if direct:
                    return [(p, s, f"e2_mega:{name}", 0) for p, s in direct]
            except Exception:
                pass
        return []

    with ThreadPoolExecutor(max_workers=16) as pool:
        for res in pool.map(_probe_fund, MEGA_FUND_DOMAINS):
            collected.extend(res)

    # 2B. Fetch live FTSE 100, FTSE 250, S&P 500, EuroStoxx 50 company names from Wikipedia
    wiki_pages = [
        ("ftse100", "https://en.wikipedia.org/wiki/FTSE_100_Index"),
        ("ftse250", "https://en.wikipedia.org/wiki/FTSE_250_Index"),
        ("sp500", "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"),
        ("eurostoxx50", "https://en.wikipedia.org/wiki/EURO_STOXX_50"),
    ]
    brand_slugs: set[str] = set()
    for tag, wurl in wiki_pages:
        try:
            r = httpx.get(wurl, headers={"User-Agent": "RegektAI/1.0 (https://github.com/aaronhowellai/RegektAI)"}, timeout=15.0, follow_redirects=True)
            if r.status_code == 200:
                # Extract first-column table cell links (company names)
                cells = re.findall(r"<td[^>]*>\s*<a[^>]+title=\"([^\"]+)\"[^>]*>([^<]+)</a>", r.text)
                cnt = 0
                for _title, label in cells:
                    low = label.strip().lower()
                    if any(skip in low for skip in ("index", "ftse", "s&p", "stoxx", "london", "new york", "sector", "industry", "finance", "technology", "consumer")):
                        continue
                    s = re.sub(r"\b(plc|ltd|limited|inc|corp|corporation|group|holdings|holding|company|co|sa|se|ag|nv)\b", " ", low)
                    s = re.sub(r"[^a-z0-9\s-]", "", s)
                    s = re.sub(r"\s+", " ", s).strip()
                    if 3 <= len(s) <= 28:
                        brand_slugs.add(s.replace(" ", ""))
                        if " " in s:
                            brand_slugs.add(s.replace(" ", "-"))
                        cnt += 1
                print(f"    [Engine 2 Index:{tag:12s}] extracted {cnt} constituent labels")
        except Exception as exc:
            print(f"    [Engine 2 Index:{tag}] err: {exc}")

    for slug in sorted(brand_slugs):
        for plat in ("smartrecruiters", "greenhouse", "lever", "ashby", "teamtailor", "pinpoint"):
            collected.append((plat, slug, "e2_index", 1))

    collected.sort(key=lambda x: x[3])
    batch_rows: list[tuple[str, str, str, str, int]] = []
    seen_local: set[tuple[str, str]] = set()
    for plat, slug, src, depth in collected:
        cleaned = bfs.clean_slug(slug)
        if not cleaned:
            continue
        key = (plat, cleaned)
        if key in existing or key in seen_local:
            continue
        seen_local.add(key)
        batch_rows.append((plat, cleaned, bfs.slug_to_company(cleaned), src, depth))

    inserted = bfs.enqueue_batch(conn, existing, batch_rows)
    print(f"  [Engine 2 Enterprise] Total net-new queued: +{inserted} (mega-funds + FTSE100/250 + S&P500 + EuroStoxx50)")
    return inserted


def run_engine3_cdx_round(
    conn: sqlite3.Connection,
    existing: set[tuple[str, str]],
    rows_per_target: int = 2000,
) -> tuple[int, int]:
    """Advance each non-exhausted Wayback CDX target by 1 resumable page. Returns (newly_queued, active_targets)."""
    ts = bfs.now_iso()
    for ats, pattern, _mode in CDX_TARGETS:
        tkey = f"{ats}:{pattern}"
        conn.execute(
            "INSERT OR IGNORE INTO cdx_state (target_key, ats, pattern, resume_key, exhausted, low_yield_streak, total_seeded, updated_at) VALUES (?, ?, ?, '', 0, 0, 0, ?)",
            (tkey, ats, pattern, ts),
        )
    conn.commit()

    active = conn.execute(
        "SELECT target_key, ats, pattern, resume_key FROM cdx_state WHERE exhausted=0"
    ).fetchall()
    if not active:
        return 0, 0

    mode_map = {f"{ats}:{pat}": mode for ats, pat, mode in CDX_TARGETS}
    total_inserted = 0

    with httpx.Client(timeout=20.0, headers={"User-Agent": "RegektAI-Discovery/1.0"}) as client:
        consecutive_errs = 0
        for tkey, ats, pattern, resume_key in active:
            if consecutive_errs >= 2:
                print("    [Engine 3 CDX] Backing off CDX for this round (rate-limited/timeout)")
                break
            time.sleep(1.8)
            params: dict[str, Any] = {
                "url": pattern,
                "output": "json",
                "fl": "original",
                "collapse": "urlkey",
                "limit": rows_per_target,
                "showResumeKey": "true",
                "filter": "statuscode:200",
            }
            if resume_key:
                params["resumeKey"] = resume_key
            try:
                r = client.get("https://web.archive.org/cdx/search/cdx", params=params)
                if r.status_code == 429:
                    print(f"    [Engine 3 CDX:{tkey}] HTTP 429 - pausing CDX for this round")
                    break
                if r.status_code != 200:
                    print(f"    [Engine 3 CDX:{tkey}] HTTP {r.status_code}")
                    consecutive_errs += 1
                    continue
                consecutive_errs = 0
                data = r.json()
                if not data or len(data) <= 1:
                    conn.execute("UPDATE cdx_state SET exhausted=1, updated_at=? WHERE target_key=?", (ts, tkey))
                    conn.commit()
                    continue

                next_resume = ""
                url_rows = data[1:]
                # Wayback returns ["", resumeKey] as last two rows when more pages exist
                if len(url_rows) >= 2 and url_rows[-2] == []:
                    next_resume = str(url_rows[-1][0]) if url_rows[-1] else ""
                    url_rows = url_rows[:-2]

                mode = mode_map[tkey]
                slugs: set[str] = set()
                for row in url_rows:
                    if not row:
                        continue
                    u = str(row[0])
                    if mode == "path":
                        for p, s in extract_ats_from_text(u):
                            if p == ats:
                                slugs.add(s)
                    else:
                        m = re.match(r"https?://([a-z0-9-]+)\.", u, re.I)
                        if m:
                            slugs.add(m.group(1).lower())

                batch_rows = []
                for s in sorted(slugs):
                    cleaned = bfs.clean_slug(s)
                    if cleaned and (ats, cleaned) not in existing:
                        batch_rows.append((ats, cleaned, bfs.slug_to_company(cleaned), f"e3_cdx:{ats}", 1))
                ins = bfs.enqueue_batch(conn, existing, batch_rows)
                total_inserted += ins

                exhausted = 0 if next_resume else 1
                conn.execute(
                    "UPDATE cdx_state SET resume_key=?, exhausted=?, total_seeded=total_seeded+?, updated_at=? WHERE target_key=?",
                    (next_resume, exhausted, ins, ts, tkey),
                )
                conn.commit()
                print(f"    [Engine 3 CDX:{tkey:38s}] +{ins:4d} queued | more={not exhausted}")
            except Exception as exc:
                consecutive_errs += 1
                print(f"    [Engine 3 CDX:{tkey}] err: {type(exc).__name__}: {exc}")

    rem_active = conn.execute("SELECT COUNT(*) FROM cdx_state WHERE exhausted=0").fetchone()[0]
    return total_inserted, rem_active


def probe_and_merge_round(conn: sqlite3.Connection, workers: int = 40, per_platform: int = 1500) -> tuple[int, dict[str, int]]:
    """Probe queued non-Workable candidates at high concurrency and merge verified boards immediately."""
    to_probe: list[tuple[int, str, str, str]] = []
    for plat in PROBE_PLATFORMS:
        rows = conn.execute(
            "SELECT id, ats, slug, company_guess FROM bfs_queue WHERE ats=? AND status='queued' ORDER BY depth ASC, id ASC LIMIT ?",
            (plat, per_platform),
        ).fetchall()
        to_probe.extend(rows)

    if not to_probe:
        return 0, {}

    print(f"  [Probe] Probing {len(to_probe)} queued candidates at {workers} workers...")
    t0 = time.monotonic()
    verified_by_plat: dict[str, int] = {}
    done = 0
    ts = bfs.now_iso()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(bfs.probe_board, row) for row in to_probe]
        for fut in as_completed(futs):
            res = fut.result()
            done += 1
            conn.execute(
                """
                UPDATE bfs_queue
                SET status=?, live_jobs=?, uk_sw_jobs=?, sample_title=?, error=?, updated_at=?
                WHERE id=?
                """,
                (res["status"], res["live_jobs"], res["uk_sw_jobs"], res["sample_title"], res["error"], ts, res["id"]),
            )
            if res["status"] == "verified":
                verified_by_plat[res["ats"]] = verified_by_plat.get(res["ats"], 0) + 1
            if done % 250 == 0 or done == len(to_probe):
                conn.commit()
                print(f"    Progress: {done}/{len(to_probe)} in {time.monotonic() - t0:.1f}s | verified={sum(verified_by_plat.values())}")

    conn.commit()
    added_by_plat = bfs.merge_verified_into_boards(conn, BOARDS_PATH)
    total_added = sum(added_by_plat.values())
    return total_added, added_by_plat


def main() -> int:
    load_env()
    parser = argparse.ArgumentParser(description="Exhaustive 3-Engine Enterprise + Mid-Market Discovery Loop")
    parser.add_argument("--workers", type=int, default=40)
    parser.add_argument("--max-rounds", type=int, default=40)
    parser.add_argument("--skip-engine2", action="store_true", help="Skip Engine 2 if already completed on an earlier run")
    parser.add_argument("--single-digit-threshold", type=float, default=10.0, help="Stop when 3-round rolling avg new boards drops below this threshold")
    args = parser.parse_args()

    brave_key = os.getenv("BRAVE_SEARCH_API_KEY", "")
    serp_key = ""  # Disabled: SerpAPI quota exhausted; using Brave Search API exclusively

    conn = bfs.init_db(DB_PATH)
    init_loop_tables(conn)
    seeded_q = seed_search_frontier(conn)
    rem_q = conn.execute("SELECT COUNT(*) FROM search_frontier WHERE status='pending'").fetchone()[0]
    print(f"[Loop Init] Search frontier +{seeded_q} new queries ({rem_q} total pending) | Provider: Brave Search API only | Stop rule: 3-round rolling avg < {args.single_digit_threshold}")

    e1_active = bool(brave_key) and rem_q > 0
    e2_done = bool(args.skip_engine2)
    e3_active = True
    grand_total_added = 0
    active_round_adds: list[int] = []

    for rnd in range(1, args.max_rounds + 1):
        _, existing = bfs.load_existing_boards(BOARDS_PATH)
        print(f"\n==================== ROUND {rnd}/{args.max_rounds} (boards.yaml={len(existing)}) ====================")

        e1_q = e2_q = e3_q = 0

        if e1_active:
            e1_q, more_e1 = run_engine1_batch(conn, existing, brave_key, serp_key, batch_size=36, workers=6)
            if not more_e1:
                e1_active = False
                print("  [Engine 1] EXHAUSTED (frontier=0)")

        if not e2_done:
            e2_q = run_engine2_enterprise(conn, existing, workers=args.workers)
            e2_done = True
            print("  [Engine 2] EXHAUSTED (single exhaustive enterprise + mega-fund pass complete)")

        if e3_active:
            e3_q, rem_cdx = run_engine3_cdx_round(conn, existing, rows_per_target=2000)
            if rem_cdx == 0:
                e3_active = False
                print("  [Engine 3] EXHAUSTED (all CDX resumeKeys finished)")

        # Probe & merge everything queued this round
        round_added = 0
        while True:
            queued_left = conn.execute(
                "SELECT COUNT(*) FROM bfs_queue WHERE status='queued' AND ats != 'workable'"
            ).fetchone()[0]
            if queued_left == 0:
                break
            added, by_plat = probe_and_merge_round(conn, workers=args.workers, per_platform=1500)
            round_added += added
            if added > 0:
                print(f"  [Merge] +{added} verified boards -> {by_plat}")

        grand_total_added += round_added
        _, updated_existing = bfs.load_existing_boards(BOARDS_PATH)
        active_round_adds.append(round_added)
        window = active_round_adds[-3:]
        rolling_avg = sum(window) / len(window)
        print(
            f"=== ROUND {rnd} SUMMARY: +{round_added} verified | "
            f"rolling_3_avg={rolling_avg:.2f} (stop < {args.single_digit_threshold}) | "
            f"cumulative_added=+{grand_total_added} | boards.yaml={len(updated_existing)} ==="
        )

        # Logarithmic diminishing-returns stopping rule: 3-round rolling average in single digits (< 10.0)
        if len(active_round_adds) >= 3 and rolling_avg < args.single_digit_threshold:
            print(
                f"\n[THRESHOLD REACHED] 3-round rolling avg ({rolling_avg:.2f} boards/round; window={window}) "
                f"dropped into single digits (< {args.single_digit_threshold}). Stopping cleanly!"
            )
            break

        if not e1_active and e2_done and not e3_active:
            print("\n[LOOP COMPLETE] All 3 engines reached true frontier exhaustion!")
            break

    _, final_existing = bfs.load_existing_boards(BOARDS_PATH)
    print(f"\n[FINAL] Total added this loop: +{grand_total_added} | Final boards.yaml count: {len(final_existing)}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
