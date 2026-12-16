#!/usr/bin/env python3
"""5-Phase Roadmap Harvester to scale RegektAI from 3,657 -> ~5,000+ verified live UK/EMEA-Remote boards.

Phases:
  1. New ATS Connectors: Workday (*.myworkdayjobs.com), Breezy HR (*.breezy.hr), Gem (jobs.gem.com), Polymer (jobs.polymer.co)
  2. Drain Local Queue: All 851 pending Brave Reverse-ATS queries + 551 queued Workable boards (lightweight 1-POST probe)
  3. Scale sitemap_careers: Brave discovery of custom-hosted UK tech career domains verified via fetch_sitemap_careers_jobs
  4. Polite Wayback CDX: Advance all paused resumeKey cursors with 3.5s pacing
  5. Untapped UK/EU Directories: Jack & Jill (jackandjill.ai), Sifted, Welcome to the Jungle UK, B Corp UK, UK AI lists
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import httpx
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

import discover_bfs_queue as bfs  # noqa: E402
from discover_established_m12 import load_env  # noqa: E402
from discover_growth_bfs import EXTRA_SKIP_DOMAINS  # noqa: E402
from discover_vc_portfolios import extract_ats_from_text  # noqa: E402
from regektai.crawler import BoardTarget, fetch_board_jobs  # noqa: E402
from run_exhaustive_loop import (  # noqa: E402
    BOARDS_PATH,
    DB_PATH,
    brave_search_paginated,
    init_loop_tables,
    probe_and_merge_round,
    run_engine1_batch,
    run_engine3_cdx_round,
)

WORKDAY_URL_RE = re.compile(
    r"https?://([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_.-]+)",
    re.I,
)
BREEZY_URL_RE = re.compile(r"https?://([a-z0-9-]+)\.breezy\.hr", re.I)
GEM_URL_RE = re.compile(r"https?://jobs\.gem\.com/([a-z0-9_.-]+)", re.I)
POLYMER_URL_RE = re.compile(r"https?://jobs\.polymer\.co/([a-z0-9_.-]+)", re.I)


def append_verified_boards_direct(new_entries: list[dict[str, Any]]) -> dict[str, int]:
    """Safely merge verified board dicts directly into config/boards.yaml with zero duplicates."""
    data = yaml.safe_load(BOARDS_PATH.read_text(encoding="utf-8"))
    boards = data.get("boards", [])
    existing = {(b["ats"].lower(), b["slug"].lower()) for b in boards}
    added_by_ats: dict[str, int] = {}
    for entry in new_entries:
        key = (entry["ats"].lower(), entry["slug"].lower())
        if key in existing:
            continue
        existing.add(key)
        boards.append(entry)
        added_by_ats[entry["ats"]] = added_by_ats.get(entry["ats"], 0) + 1
    if added_by_ats:
        data["boards"] = boards
        BOARDS_PATH.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return added_by_ats


def _probe_workday_fast(slug: str) -> dict[str, Any] | None:
    """Fast 1-POST verification for Workday tenant|wd|site checking UK/EMEA software jobs."""
    try:
        tenant, wd, site = slug.split("|")
        url = f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
        with httpx.Client(timeout=10.0, headers={"User-Agent": "Mozilla/5.0", "Content-Type": "application/json", "Accept": "application/json"}) as c:
            for term in ("United Kingdom", "London", ""):
                r = c.post(url, json={"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": term})
                if r.status_code != 200:
                    return None
                postings = (r.json() or {}).get("jobPostings") or []
                for p in postings:
                    title = str(p.get("title") or "")
                    loc = str(p.get("locationsText") or "")
                    if bfs.SOFTWARE_TITLE_RE.search(title) and (bfs.YC_UK_EMEA_RE.search(loc) or term in ("United Kingdom", "London")):
                        return {
                            "company": bfs.slug_to_company(tenant),
                            "ats": "workday",
                            "slug": slug,
                            "vertical": "previous_job_parity",
                        }
    except Exception:
        return None
    return None


def _probe_new_ats_generic(ats: str, slug: str) -> dict[str, Any] | None:
    """Verify breezy / gem / polymer board using RegektAI's real fetch_board_jobs."""
    board = BoardTarget(company=bfs.slug_to_company(slug), ats=ats, slug=slug, vertical="ai_startup")  # type: ignore[arg-type]
    try:
        jobs, err = fetch_board_jobs(board, timeout=10.0)
        if err or not jobs:
            return None
        for j in jobs:
            if bfs.SOFTWARE_TITLE_RE.search(j.title) and bfs.YC_UK_EMEA_RE.search(j.location):
                return {
                    "company": board.company,
                    "ats": ats,
                    "slug": slug,
                    "vertical": "ai_startup",
                }
    except Exception:
        return None
    return None


def phase1_new_connectors(brave_key: str, workers: int = 32) -> None:
    print("\n================ PHASE 1: NEW ATS CONNECTORS (Workday, Breezy, Gem, Polymer) ================")
    _, existing = bfs.load_existing_boards(BOARDS_PATH)

    wd_queries = [
        f'site:myworkdayjobs.com {role} {geo}'
        for role in [
            '("Software Engineer" OR "Software Developer")',
            '("AI Engineer" OR "Machine Learning" OR "Data Engineer")',
            '("Python" OR "TypeScript" OR "Full Stack" OR "Backend")',
            '("Platform Engineer" OR "Cloud Engineer" OR "DevOps")',
            '("Graduate Software" OR "Junior Software" OR "Product Engineer")',
        ]
        for geo in [
            '"London"',
            '("Cambridge" OR "Oxford")',
            '("Bristol" OR "Reading")',
            '("Manchester" OR "Leeds" OR "Edinburgh")',
            '"United Kingdom"',
        ]
    ]
    breezy_queries = [
        f'site:breezy.hr {role} {geo}'
        for role in [
            '("Software Engineer" OR "Developer" OR "Full Stack")',
            '("AI" OR "Python" OR "Backend" OR "Frontend" OR "Data")',
            '("Product Engineer" OR "DevOps" OR "Platform" OR "QA")',
        ]
        for geo in ['"London"', '"United Kingdom"', '"UK"', '"Remote"']
    ]
    gem_queries = [
        f'site:jobs.gem.com {role} {geo}'
        for role in [
            '("Software Engineer" OR "AI Engineer" OR "Full Stack")',
            '("Backend" OR "Product Engineer" OR "Python" OR "Data")',
        ]
        for geo in ['"London"', '"United Kingdom"', '"UK"', '"Remote"', '"Europe"']
    ]
    polymer_queries = [
        f'site:jobs.polymer.co {role} {geo}'
        for role in ['("Software" OR "Engineer" OR "Developer" OR "AI")']
        for geo in ['"London"', '"United Kingdom"', '"Remote"', '"Europe"']
    ]

    wd_slugs: set[str] = set()
    breezy_slugs: set[str] = set()
    gem_slugs: set[str] = set()
    polymer_slugs: set[str] = set()

    all_q: list[tuple[str, str]] = (
        [("workday", q) for q in wd_queries]
        + [("breezy", q) for q in breezy_queries]
        + [("gem", q) for q in gem_queries]
        + [("polymer", q) for q in polymer_queries]
    )
    print(f"[Phase 1] Running {len(all_q)} Brave discovery queries across Workday, Breezy, Gem, Polymer...")

    def _run(item: tuple[str, str]) -> tuple[str, list[str]]:
        kind, q = item
        return kind, brave_search_paginated(q, brave_key, pages=2)

    with ThreadPoolExecutor(max_workers=6) as pool:
        for kind, urls in pool.map(_run, all_q):
            blob = "\n".join(urls)
            if kind == "workday":
                for m in WORKDAY_URL_RE.finditer(blob):
                    tenant, wd, site = m.group(1).lower(), m.group(2).lower(), m.group(3)
                    if site.lower() in {"job", "jobs", "login", "search"}:
                        continue
                    slug = f"{tenant}|{wd}|{site}"
                    if ("workday", slug.lower()) not in existing:
                        wd_slugs.add(slug)
            elif kind == "breezy":
                for m in BREEZY_URL_RE.finditer(blob):
                    s = bfs.clean_slug(m.group(1))
                    if s and ("breezy", s) not in existing:
                        breezy_slugs.add(s)
            elif kind == "gem":
                for m in GEM_URL_RE.finditer(blob):
                    s = bfs.clean_slug(m.group(1))
                    if s and ("gem", s) not in existing:
                        gem_slugs.add(s)
            elif kind == "polymer":
                for m in POLYMER_URL_RE.finditer(blob):
                    s = bfs.clean_slug(m.group(1))
                    if s and ("polymer", s) not in existing:
                        polymer_slugs.add(s)

    print(
        f"[Phase 1] Candidates found: workday={len(wd_slugs)}, breezy={len(breezy_slugs)}, "
        f"gem={len(gem_slugs)}, polymer={len(polymer_slugs)}"
    )

    verified: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_probe_workday_fast, s) for s in sorted(wd_slugs)]
        futs += [pool.submit(_probe_new_ats_generic, "breezy", s) for s in sorted(breezy_slugs)]
        futs += [pool.submit(_probe_new_ats_generic, "gem", s) for s in sorted(gem_slugs)]
        futs += [pool.submit(_probe_new_ats_generic, "polymer", s) for s in sorted(polymer_slugs)]
        for fut in as_completed(futs):
            res = fut.result()
            if res:
                verified.append(res)

    added = append_verified_boards_direct(verified)
    _, updated = bfs.load_existing_boards(BOARDS_PATH)
    print(f"[Phase 1 COMPLETE] Merged +{sum(added.values())} new boards: {added} -> total boards.yaml={len(updated)}")


def phase2_drain_queues(brave_key: str, workers: int = 40) -> None:
    print("\n================ PHASE 2: DRAIN 851 BRAVE QUERIES + 551 WORKABLE BOARDS ================")
    conn = bfs.init_db(DB_PATH)
    init_loop_tables(conn)

    # 2A. Drain all remaining Brave search_frontier queries in batches of 45
    total_brave_added = 0
    while True:
        _, existing = bfs.load_existing_boards(BOARDS_PATH)
        ins, more = run_engine1_batch(conn, existing, brave_key, "", batch_size=45, workers=6)
        if ins > 0:
            added, by_plat = probe_and_merge_round(conn, workers=workers, per_platform=1500)
            total_brave_added += added
            if added > 0:
                print(f"  [Phase 2A Merge] +{added} -> {by_plat}")
        if not more:
            break

    # 2B. Test Workable cooldown & drain 551 queued workable boards if local IP is unthrottled
    w_rows = conn.execute(
        "SELECT id, slug FROM bfs_queue WHERE ats='workable' AND status='queued' ORDER BY depth ASC, id ASC"
    ).fetchall()
    print(f"[Phase 2B] Testing Workable API on {len(w_rows)} queued boards (lightweight 1-POST probe)...")
    if w_rows:
        test_res = bfs.probe_workable_lightweight(w_rows[0][0], w_rows[0][1])
        if test_res["status"] == "queued" and "429" in test_res.get("error", ""):
            print("  [Phase 2B] Workable still returning HTTP 429 on local Mac IP; skipping Workable drain for now.")
        else:
            ts = bfs.now_iso()
            w_ver = 0
            with ThreadPoolExecutor(max_workers=4) as pool:
                futs = [pool.submit(bfs.probe_workable_lightweight, rid, slug) for rid, slug in w_rows]
                done = 0
                for fut in as_completed(futs):
                    res = fut.result()
                    done += 1
                    conn.execute(
                        "UPDATE bfs_queue SET status=?, live_jobs=?, uk_sw_jobs=?, sample_title=?, error=?, updated_at=? WHERE id=?",
                        (res["status"], res["live_jobs"], res["uk_sw_jobs"], res["sample_title"], res["error"], ts, res["id"]),
                    )
                    if res["status"] == "verified":
                        w_ver += 1
                    if done % 100 == 0 or done == len(w_rows):
                        conn.commit()
                        print(f"    Workable progress: {done}/{len(w_rows)} | verified={w_ver}")
            added_w = bfs.merge_verified_into_boards(conn, BOARDS_PATH)
            print(f"  [Phase 2B Workable Merge] +{sum(added_w.values())} -> {added_w}")

    _, updated = bfs.load_existing_boards(BOARDS_PATH)
    print(f"[Phase 2 COMPLETE] Brave added +{total_brave_added} | total boards.yaml={len(updated)}")
    conn.close()


def phase3_scale_sitemap_careers(brave_key: str, workers: int = 32) -> None:
    print("\n================ PHASE 3: SCALE SITEMAP_CAREERS (CUSTOM UK CAREER PAGES) ================")
    _, existing = bfs.load_existing_boards(BOARDS_PATH)
    queries = [
        f'inurl:careers {role} {geo} -site:linkedin.com -site:indeed.com -site:glassdoor.co.uk -site:reed.co.uk -site:totaljobs.com'
        for role in [
            '"Software Engineer" Python',
            '"AI Engineer" OR "Machine Learning Engineer"',
            '"Full Stack Engineer" TypeScript OR React',
            '"Backend Engineer" OR "Platform Engineer"',
            '"Product Engineer" OR "Solutions Engineer"',
        ]
        for geo in ['"London"', '"Cambridge"', '"Bristol"', '"Manchester"', '"Edinburgh"', '"United Kingdom"']
    ]
    domains: set[str] = set()
    print(f"[Phase 3] Running {len(queries)} Brave queries for custom UK career domains...")
    with ThreadPoolExecutor(max_workers=6) as pool:
        for urls in pool.map(lambda q: brave_search_paginated(q, brave_key, pages=2), queries):
            for u in urls:
                m = re.match(r"https?://([a-z0-9.-]+\.[a-z]{2,})", u, re.I)
                if not m:
                    continue
                host = m.group(1).lower().removeprefix("www.")
                if any(host == s or host.endswith("." + s) for s in EXTRA_SKIP_DOMAINS):
                    continue
                if any(ats_dom in host for ats_dom in ("ashbyhq", "greenhouse", "lever", "workable", "pinpoint", "teamtailor", "smartrecruiters", "recruitee", "personio", "rippling", "bamboohr", "myworkdayjobs", "breezy", "gem.com", "polymer.co", "indeed", "reed.co.uk", "totaljobs", "cwjobs", "otta.com", "wellfound", "welcometothejungle", "monster", "ziprecruiter")):
                    continue
                if ("sitemap_careers", host) not in existing:
                    domains.add(host)

    print(f"[Phase 3] Probing {len(domains)} custom career domains via fetch_sitemap_careers_jobs...")
    verified: list[dict[str, Any]] = []

    def _probe_sm(host: str) -> dict[str, Any] | None:
        comp = bfs.slug_to_company(host.split(".")[0] if not host.startswith(("careers.", "jobs.")) else host.split(".")[1])
        board = BoardTarget(company=comp, ats="sitemap_careers", slug=host, vertical="ai_startup")
        try:
            jobs, err = fetch_board_jobs(board, timeout=10.0)
            if err or not jobs:
                return None
            for j in jobs:
                if bfs.SOFTWARE_TITLE_RE.search(j.title) and bfs.YC_UK_EMEA_RE.search(j.location):
                    return {
                        "company": comp,
                        "ats": "sitemap_careers",
                        "slug": host,
                        "vertical": "ai_startup",
                    }
        except Exception:
            return None
        return None

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for res in pool.map(_probe_sm, sorted(domains)):
            if res:
                verified.append(res)

    added = append_verified_boards_direct(verified)
    _, updated = bfs.load_existing_boards(BOARDS_PATH)
    print(f"[Phase 3 COMPLETE] Merged +{sum(added.values())} sitemap_careers boards -> total boards.yaml={len(updated)}")


def phase4_polite_cdx(rounds: int = 20, workers: int = 40) -> None:
    print(f"\n================ PHASE 4: POLITE WAYBACK CDX (UP TO {rounds} ROUNDS, STOP < 10 AVG) ================")
    conn = bfs.init_db(DB_PATH)
    init_loop_tables(conn)
    total_added = 0
    active_adds: list[int] = []
    for r in range(1, rounds + 1):
        _, existing = bfs.load_existing_boards(BOARDS_PATH)
        ins, active = run_engine3_cdx_round(conn, existing, rows_per_target=2000)
        if ins > 0:
            added, by_plat = probe_and_merge_round(conn, workers=workers, per_platform=1500)
            total_added += added
            active_adds.append(added)
            w = active_adds[-3:]
            avg = sum(w) / len(w)
            _, cur_ex = bfs.load_existing_boards(BOARDS_PATH)
            print(f"  [Phase 4 Round {r}] +{added} verified (rolling_3_avg={avg:.1f}) | boards.yaml={len(cur_ex)} -> {by_plat}")
            if len(active_adds) >= 3 and avg < 10.0:
                print(f"  [Phase 4] Reached single-digit CDX rolling avg ({avg:.1f} < 10.0). Stopping cleanly!")
                break
            if len(cur_ex) >= 5000:
                print(f"  [Phase 4] Reached 5,000+ verified boards target ({len(cur_ex)})! Stopping cleanly!")
                break
        else:
            print(f"  [Phase 4 Round {r}] +0 queued (CDX cooling down); waiting 20s...")
            time.sleep(20)
        if active == 0:
            break
    _, updated = bfs.load_existing_boards(BOARDS_PATH)
    print(f"[Phase 4 COMPLETE] CDX added +{total_added} | total boards.yaml={len(updated)}")
    conn.close()


def phase5_uk_eu_directories(brave_key: str, workers: int = 40) -> None:
    print("\n================ PHASE 5: UNTAPPED UK/EU DIRECTORIES (J&J, Sifted, WTTJ, B Corp) ================")
    conn = bfs.init_db(DB_PATH)
    _, existing = bfs.load_existing_boards(BOARDS_PATH)

    dir_urls = [
        ("jackandjill", "https://jackandjill.ai/companies"),
        ("jackandjill_ldn", "https://jackandjill.ai/companies/london"),
        ("aistartups_uk", "https://aistartupslist.co.uk/"),
        ("sifted_250", "https://sifted.eu/rankings/sifted-250"),
    ]
    roots: set[str] = set()
    direct_ats: set[tuple[str, str]] = set()

    for name, u in dir_urls:
        try:
            r = httpx.get(u, follow_redirects=True, timeout=15.0, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 200:
                for p, s in extract_ats_from_text(r.text):
                    direct_ats.add((p, s))
                for d in re.findall(r"https?://(?:www\.)?([a-zA-Z0-9-]+\.(?:com|co\.uk|uk|ai|io|co|tech|dev))", r.text):
                    dl = d.lower()
                    if not any(dl == s or dl.endswith("." + s) for s in EXTRA_SKIP_DOMAINS | {"jackandjill.ai", "aistartupslist.co.uk", "sifted.eu"}):
                        roots.add(dl.split(".")[0])
                print(f"  [Dir:{name:16s}] status=200 | direct_ats={len(direct_ats)} | roots={len(roots)}")
        except Exception as exc:
            print(f"  [Dir:{name:16s}] err: {exc}")

    # Also use Brave to extract company slugs from Welcome to the Jungle UK, Jack & Jill, Sifted 250, B Corp UK
    dir_queries = [
        'site:welcometothejungle.com/en/companies "London" ("Software" OR "AI" OR "Engineering")',
        'site:welcometothejungle.com/en/companies "United Kingdom" ("Python" OR "TypeScript" OR "Engineer")',
        'site:jackandjill.ai/companies "London"',
        'site:sifted.eu "UK" ("Series A" OR "Series B") "AI" startup 2025 OR 2026',
        'site:bcorporation.net "United Kingdom" ("software" OR "technology" OR "SaaS")',
    ]
    with ThreadPoolExecutor(max_workers=5) as pool:
        for urls in pool.map(lambda q: brave_search_paginated(q, brave_key, pages=2), dir_queries):
            for u in urls:
                m_wttj = re.search(r"welcometothejungle\.com/en/companies/([a-z0-9-]+)", u, re.I)
                if m_wttj:
                    roots.add(m_wttj.group(1).lower())
                m_jj = re.search(r"jackandjill\.ai/companies/([a-z0-9-]+)", u, re.I)
                if m_jj and m_jj.group(1).lower() not in {"london", "new-york", "uk"}:
                    roots.add(m_jj.group(1).lower())
                m_bc = re.search(r"bcorporation\.net/.*/company/([a-z0-9-]+)", u, re.I)
                if m_bc:
                    roots.add(m_bc.group(1).lower())

    rows: list[tuple[str, str, str, str, int]] = []
    for p, s in sorted(direct_ats):
        c = bfs.clean_slug(s)
        if c and (p, c) not in existing:
            rows.append((p, c, bfs.slug_to_company(c), "p5_dir_direct", 0))
    for root in sorted(roots):
        c = bfs.clean_slug(root)
        if not c:
            continue
        for plat in ("ashby", "greenhouse", "lever", "teamtailor", "pinpoint", "recruitee"):
            if (plat, c) not in existing:
                rows.append((plat, c, bfs.slug_to_company(c), "p5_dir_slug", 1))

    ins = bfs.enqueue_batch(conn, existing, rows)
    print(f"[Phase 5] Enqueued +{ins} directory candidates from {len(roots)} company slugs")
    if ins > 0:
        added, by_plat = probe_and_merge_round(conn, workers=workers, per_platform=1500)
        print(f"  [Phase 5 Merge] +{added} verified -> {by_plat}")
    _, updated = bfs.load_existing_boards(BOARDS_PATH)
    print(f"[Phase 5 COMPLETE] total boards.yaml={len(updated)}")
    conn.close()


def main() -> int:
    load_env()
    parser = argparse.ArgumentParser(description="5-Phase Roadmap to ~5,000 Verified Boards")
    parser.add_argument("--phase", type=int, choices=[1, 2, 3, 4, 5], required=True)
    parser.add_argument("--workers", type=int, default=40)
    args = parser.parse_args()

    brave_key = os.getenv("BRAVE_SEARCH_API_KEY", "")
    if args.phase == 1:
        phase1_new_connectors(brave_key, workers=min(args.workers, 32))
    elif args.phase == 2:
        phase2_drain_queues(brave_key, workers=args.workers)
    elif args.phase == 3:
        phase3_scale_sitemap_careers(brave_key, workers=min(args.workers, 32))
    elif args.phase == 4:
        phase4_polite_cdx(rounds=25, workers=args.workers)
    elif args.phase == 5:
        phase5_uk_eu_directories(brave_key, workers=args.workers)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
