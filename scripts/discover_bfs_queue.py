#!/usr/bin/env python3
"""Resumable per-platform BFS discovery queue for RegektAI's 12 multi-company ATS connectors.

Seeds per-platform queues from zero-key public structured sources:
  1. crt.sh Certificate Transparency logs (subdomain ATSes: bamboohr, pinpoint,
     teamtailor, recruitee, personio)
  2. Common Crawl CDX Index API (path-hosted ATSes: ashby, greenhouse, lever,
     smartrecruiters, workable, rippling)
  3. YC OSS public company directory (UK/EMEA/Remote active software/AI firms ->
     sitemap_careers + startup ATS cross-seeding)

Every candidate board is verified via RegektAI's real `fetch_board_jobs()` connector
and accepted ONLY if it currently hosts >= 1 live UK or EMEA-Remote software/AI/engineering role.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from regektai.crawler import BoardTarget, fetch_board_jobs  # noqa: E402
from regektai.scorer import is_uk_or_target_location  # noqa: E402

BOARDS_PATH = ROOT / "config" / "boards.yaml"
DB_PATH = ROOT / "data" / "private" / "bfs_discovery_queue.db"

MULTI_COMPANY_ATS: list[str] = [
    "ashby",
    "greenhouse",
    "workable",
    "smartrecruiters",
    "teamtailor",
    "lever",
    "sitemap_careers",
    "pinpoint",
    "recruitee",
    "rippling",
    "personio",
    "bamboohr",
]

SOFTWARE_TITLE_RE = re.compile(
    r"\b("
    r"software|engineer|developer|full[- ]?stack|back[- ]?end|front[- ]?end|"
    r"ai|ml|machine learning|llm|nlp|data|devops|sre|platform|cloud|"
    r"solutions|architect|qa|sdet|test automation|forward deployed|"
    r"product engineer|integration|security engineer|systems engineer|"
    r"mobile|ios|android|python|typescript|rust|golang|java"
    r")\b",
    re.IGNORECASE,
)

EXCLUDED_SLUGS = {
    "www",
    "api",
    "app",
    "mail",
    "smtp",
    "mx",
    "ftp",
    "cdn",
    "static",
    "assets",
    "staging",
    "dev",
    "test",
    "demo",
    "sandbox",
    "status",
    "docs",
    "help",
    "support",
    "blog",
    "login",
    "auth",
    "sso",
    "admin",
    "careers",
    "jobs",
    "apply",
    "embed",
    "widget",
    "v1",
    "v2",
    "robots.txt",
    "sitemap.xml",
    "favicon.ico",
}

CRT_DOMAINS: dict[str, list[str]] = {
    "bamboohr": ["bamboohr.com"],
    "pinpoint": ["pinpointhq.com"],
    "teamtailor": ["teamtailor.com"],
    "recruitee": ["recruitee.com"],
    "personio": ["jobs.personio.com", "jobs.personio.de"],
}

CDX_PREFIXES: dict[str, list[str]] = {
    "ashby": ["jobs.ashbyhq.com/*"],
    "greenhouse": ["boards.greenhouse.io/*", "job-boards.greenhouse.io/*"],
    "lever": ["jobs.lever.co/*"],
    "smartrecruiters": ["jobs.smartrecruiters.com/*"],
    "workable": ["apply.workable.com/*"],
    "rippling": ["ats.rippling.com/*"],
}

YC_UK_EMEA_RE = re.compile(
    r"\b(london|united kingdom|uk|england|scotland|bristol|cambridge|oxford|manchester|"
    r"edinburgh|dublin|ireland|berlin|germany|paris|france|amsterdam|netherlands|"
    r"stockholm|sweden|zurich|switzerland|europe|emea|remote)\b",
    re.IGNORECASE,
)

YC_SOFTWARE_RE = re.compile(
    r"\b(software|ai|artificial intelligence|developer|saas|b2b|fintech|cloud|data|"
    r"security|infrastructure|robotics|machine learning|analytics|engineering|api|devtools)\b",
    re.IGNORECASE,
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bfs_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ats TEXT NOT NULL,
            slug TEXT NOT NULL,
            company_guess TEXT NOT NULL,
            source TEXT NOT NULL,
            depth INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'queued',
            live_jobs INTEGER NOT NULL DEFAULT 0,
            uk_sw_jobs INTEGER NOT NULL DEFAULT 0,
            sample_title TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            UNIQUE(ats, slug)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bfs_ats_status ON bfs_queue(ats, status, depth)")
    conn.commit()
    return conn


def load_existing_boards(path: Path) -> tuple[dict[str, Any], set[tuple[str, str]]]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    existing: set[tuple[str, str]] = set()
    for b in data.get("boards", []):
        existing.add((b["ats"].lower(), b["slug"].lower()))
    return data, existing


def clean_slug(raw: str) -> str:
    s = raw.strip().lower().strip("/").strip(".")
    if not s or "*" in s or " " in s or len(s) < 2 or len(s) > 80:
        return ""
    if s in EXCLUDED_SLUGS:
        return ""
    if not re.match(r"^[a-z0-9][a-z0-9._-]*[a-z0-9]$", s):
        return ""
    return s


def slug_to_company(slug: str) -> str:
    base = slug.split(".")[0]
    parts = [p for p in re.split(r"[-_]+", base) if p]
    if not parts:
        return slug
    return " ".join(p.upper() if len(p) <= 2 else p.capitalize() for p in parts)


def enqueue_batch(
    conn: sqlite3.Connection,
    existing: set[tuple[str, str]],
    rows: list[tuple[str, str, str, str, int]],
) -> int:
    added = 0
    ts = now_iso()
    cur = conn.cursor()
    for ats, slug, company_guess, source, depth in rows:
        key = (ats.lower(), slug.lower())
        if key in existing:
            continue
        cur.execute(
            """
            INSERT OR IGNORE INTO bfs_queue (ats, slug, company_guess, source, depth, status, updated_at)
            VALUES (?, ?, ?, ?, ?, 'queued', ?)
            """,
            (ats, slug, company_guess or slug_to_company(slug), source, depth, ts),
        )
        if cur.rowcount > 0:
            added += 1
    conn.commit()
    return added


def harvest_crt_sh(client: httpx.Client, limit_per_ats: int = 400) -> list[tuple[str, str, str, str, int]]:
    results: list[tuple[str, str, str, str, int]] = []
    for ats, domains in CRT_DOMAINS.items():
        seen_for_ats: set[str] = set()
        for dom in domains:
            url = f"https://crt.sh/?q=%.{dom}&output=json"
            try:
                resp = client.get(url, timeout=30.0)
                if resp.status_code != 200:
                    print(f"  [crt.sh] {ats} ({dom}): HTTP {resp.status_code}")
                    continue
                entries = resp.json()
            except Exception as exc:
                print(f"  [crt.sh] {ats} ({dom}): error {exc}")
                continue
            for item in entries:
                name_val = str(item.get("name_value") or "")
                for host in name_val.splitlines():
                    host = host.strip().lower().lstrip("*.")
                    if not host.endswith("." + dom):
                        continue
                    sub = host[: -(len(dom) + 1)]
                    if "." in sub:
                        continue
                    slug = clean_slug(sub)
                    if not slug or slug in seen_for_ats:
                        continue
                    seen_for_ats.add(slug)
                    results.append((ats, slug, slug_to_company(slug), "crt.sh", 0))
                    if len(seen_for_ats) >= limit_per_ats:
                        break
                if len(seen_for_ats) >= limit_per_ats:
                    break
        print(f"  [crt.sh] {ats}: harvested {len(seen_for_ats)} candidate slugs")
    return results


def get_latest_cdx_api(client: httpx.Client) -> str:
    try:
        resp = client.get("https://index.commoncrawl.org/collinfo.json", timeout=15.0)
        if resp.status_code == 200:
            colls = resp.json()
            if colls and isinstance(colls, list) and colls[0].get("cdx-api"):
                return str(colls[0]["cdx-api"])
    except Exception:
        pass
    return "https://index.commoncrawl.org/CC-MAIN-2025-51-index"


def harvest_common_crawl(client: httpx.Client, limit_per_ats: int = 400) -> list[tuple[str, str, str, str, int]]:
    cdx_api = get_latest_cdx_api(client)
    print(f"  [cdx] using index: {cdx_api}")
    results: list[tuple[str, str, str, str, int]] = []
    for ats, prefixes in CDX_PREFIXES.items():
        seen_for_ats: set[str] = set()
        for pref in prefixes:
            params = {
                "url": pref,
                "output": "json",
                "fl": "url",
                "filter": "status:200",
                "limit": str(limit_per_ats * 5),
            }
            try:
                resp = client.get(cdx_api, params=params, timeout=30.0)
                if resp.status_code != 200:
                    print(f"  [cdx] {ats} ({pref}): HTTP {resp.status_code}")
                    continue
                for line in resp.text.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    u = urlparse(obj.get("url", ""))
                    parts = [p for p in u.path.split("/") if p]
                    if not parts:
                        continue
                    raw_slug = parts[0]
                    # For SmartRecruiters, preserve original casing if valid; others lowercase
                    if ats == "smartrecruiters":
                        s = raw_slug.strip()
                        if not s or len(s) < 2 or len(s) > 80 or s.lower() in EXCLUDED_SLUGS or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9]$", s):
                            continue
                        slug = s
                    else:
                        slug = clean_slug(raw_slug)
                    if not slug or slug.lower() in seen_for_ats:
                        continue
                    seen_for_ats.add(slug.lower())
                    results.append((ats, slug, slug_to_company(slug), "commoncrawl_cdx", 0))
                    if len(seen_for_ats) >= limit_per_ats:
                        break
            except Exception as exc:
                print(f"  [cdx] {ats} ({pref}): error {exc}")
                continue
        print(f"  [cdx] {ats}: harvested {len(seen_for_ats)} candidate slugs")
    return results


def harvest_wayback_cdx(client: httpx.Client, limit_per_ats: int = 350) -> list[tuple[str, str, str, str, int]]:
    """Fast Wayback Machine CDX API frontier for both path-hosted and subdomain-hosted ATSes."""
    targets: list[tuple[str, str, str]] = [
        # (ats, cdx_url_pattern, mode)
        ("ashby", "jobs.ashbyhq.com/*", "path"),
        ("greenhouse", "boards.greenhouse.io/*", "path"),
        ("lever", "jobs.lever.co/*", "path"),
        ("workable", "apply.workable.com/*", "path"),
        ("smartrecruiters", "jobs.smartrecruiters.com/*", "path"),
        ("rippling", "ats.rippling.com/*", "path"),
        ("pinpoint", "*.pinpointhq.com/en/postings/*", "subdomain:pinpointhq.com"),
        ("teamtailor", "*.teamtailor.com/jobs*", "subdomain:teamtailor.com"),
        ("recruitee", "*.recruitee.com/o/*", "subdomain:recruitee.com"),
        ("personio", "*.jobs.personio.com/*", "subdomain:jobs.personio.com"),
        ("personio", "*.jobs.personio.de/*", "subdomain:jobs.personio.de"),
        ("bamboohr", "*.bamboohr.com/careers*", "subdomain:bamboohr.com"),
    ]
    results: list[tuple[str, str, str, str, int]] = []
    seen_global: dict[str, set[str]] = {}
    for ats, pattern, mode in targets:
        seen = seen_global.setdefault(ats, set())
        params = {
            "url": pattern,
            "output": "json",
            "fl": "original",
            "filter": "statuscode:200",
            "collapse": "urlkey",
            "from": "20240101",
            "limit": str(limit_per_ats * 4),
        }
        try:
            resp = client.get("https://web.archive.org/cdx/search/cdx", params=params, timeout=35.0)
            if resp.status_code != 200:
                print(f"  [wayback] {ats} ({pattern}): HTTP {resp.status_code}")
                continue
            rows = resp.json()
        except Exception as exc:
            print(f"  [wayback] {ats} ({pattern}): error {exc}")
            continue

        for row in rows[1:]:
            if not row:
                continue
            u = urlparse(row[0])
            if mode == "path":
                parts = [p for p in u.path.split("/") if p]
                if not parts:
                    continue
                raw = parts[0]
                if ats == "smartrecruiters":
                    s = raw.strip()
                    if not s or len(s) < 2 or len(s) > 80 or s.lower() in EXCLUDED_SLUGS or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9]$", s):
                        continue
                    slug = s
                else:
                    slug = clean_slug(raw)
            else:
                dom = mode.split(":", 1)[1]
                host = u.netloc.lower().split(":")[0]
                if not host.endswith("." + dom):
                    continue
                sub = host[: -(len(dom) + 1)]
                if "." in sub:
                    continue
                slug = clean_slug(sub)
            if not slug or slug.lower() in seen:
                continue
            seen.add(slug.lower())
            results.append((ats, slug, slug_to_company(slug), "wayback_cdx", 0))
            if len(seen) >= limit_per_ats:
                break
        print(f"  [wayback] {ats} ({pattern}): total {len(seen)} candidate slugs")
    return results


def harvest_yc_software(client: httpx.Client, limit: int = 1200) -> list[tuple[str, str, str, str, int]]:
    results: list[tuple[str, str, str, str, int]] = []
    try:
        resp = client.get("https://yc-oss.github.io/api/companies/all.json", timeout=25.0)
        if resp.status_code != 200:
            print(f"  [yc] HTTP {resp.status_code}")
            return results
        companies = resp.json()
    except Exception as exc:
        print(f"  [yc] error: {exc}")
        return results

    matched = 0
    for c in companies:
        if str(c.get("status", "")).lower() != "active":
            continue
        loc_blob = " ".join(
            [
                str(c.get("all_locations") or ""),
                " ".join(c.get("regions") or []),
            ]
        )
        desc_blob = " ".join(
            [
                str(c.get("industry") or ""),
                str(c.get("subindustry") or ""),
                " ".join(c.get("industries") or []),
                " ".join(c.get("tags") or []),
                str(c.get("one_liner") or ""),
            ]
        )
        if not YC_UK_EMEA_RE.search(loc_blob):
            continue
        if not YC_SOFTWARE_RE.search(desc_blob):
            continue
        name = str(c.get("name") or "").strip()
        website = str(c.get("website") or "").strip()
        if not name or not website:
            continue
        host = urlparse(website if "://" in website else f"https://{website}").netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        if not host or "." not in host or any(bad in host for bad in ("linkedin.com", "github.com", "twitter.com", "x.com")):
            continue
        matched += 1
        results.append(("sitemap_careers", host, name, "yc_oss", 0))
        slug = clean_slug(re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-"))
        if slug:
            for ats in ("ashby", "greenhouse", "lever", "workable", "pinpoint", "recruitee", "rippling"):
                results.append((ats, slug, name, "yc_oss", 0))
        if matched >= limit:
            break
    print(f"  [yc] matched {matched} active UK/EMEA/Remote software companies ({len(results)} queue entries)")
    return results


def probe_workable_lightweight(row_id: int, slug: str) -> dict[str, Any]:
    """1-request Workable v3 probe (avoids 40x detail fetches that trigger Cloudflare 429)."""
    url = f"https://apply.workable.com/api/v3/accounts/{slug}/jobs"
    payload = {"query": "", "location": [], "department": [], "worktype": [], "remote": []}
    try:
        resp = httpx.post(url, json=payload, timeout=7.5, headers={"User-Agent": "RegektAI-Discovery/1.0"})
    except Exception as exc:
        return {"id": row_id, "ats": "workable", "slug": slug, "status": "error", "live_jobs": 0, "uk_sw_jobs": 0, "sample_title": "", "error": str(exc)[:180]}
    if resp.status_code == 429:
        return {"id": row_id, "ats": "workable", "slug": slug, "status": "queued", "live_jobs": 0, "uk_sw_jobs": 0, "sample_title": "", "error": "HTTP 429 rate limited"}
    if resp.status_code != 200:
        return {"id": row_id, "ats": "workable", "slug": slug, "status": "rejected_empty", "live_jobs": 0, "uk_sw_jobs": 0, "sample_title": "", "error": f"HTTP {resp.status_code}"}
    items = (resp.json() or {}).get("results") or []
    uk_sw = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        loc_obj = item.get("location") or {}
        loc = " ".join(str(loc_obj.get(k) or "") for k in ("city", "region", "country")) if isinstance(loc_obj, dict) else str(loc_obj)
        if item.get("remote"):
            loc = f"{loc} Remote".strip()
        if SOFTWARE_TITLE_RE.search(title) and is_uk_or_target_location(loc, ""):
            uk_sw.append(title)
    if uk_sw:
        return {"id": row_id, "ats": "workable", "slug": slug, "status": "verified", "live_jobs": len(items), "uk_sw_jobs": len(uk_sw), "sample_title": uk_sw[0][:120], "error": ""}
    sample = str(items[0].get("title") or "")[:120] if items and isinstance(items[0], dict) else ""
    return {"id": row_id, "ats": "workable", "slug": slug, "status": "rejected_no_uk_sw", "live_jobs": len(items), "uk_sw_jobs": 0, "sample_title": sample, "error": ""}


def probe_board(row: tuple[int, str, str, str]) -> dict[str, Any]:
    row_id, ats, slug, company_guess = row
    if ats == "workable":
        return probe_workable_lightweight(row_id, slug)
    board = BoardTarget(
        company=company_guess,
        ats=ats,  # type: ignore[arg-type]
        slug=slug,
        vertical="ai_startup",
    )
    try:
        jobs, err = fetch_board_jobs(board, timeout=7.5)
    except Exception as exc:
        return {
            "id": row_id,
            "ats": ats,
            "slug": slug,
            "status": "error",
            "live_jobs": 0,
            "uk_sw_jobs": 0,
            "sample_title": "",
            "error": str(exc)[:180],
        }

    if err and not jobs:
        return {
            "id": row_id,
            "ats": ats,
            "slug": slug,
            "status": "rejected_empty",
            "live_jobs": 0,
            "uk_sw_jobs": 0,
            "sample_title": "",
            "error": err[:180],
        }

    uk_sw = []
    for j in jobs:
        if SOFTWARE_TITLE_RE.search(j.title or "") and is_uk_or_target_location(j.location or "", j.jd_text or ""):
            uk_sw.append(j)

    if uk_sw:
        return {
            "id": row_id,
            "ats": ats,
            "slug": slug,
            "status": "verified",
            "live_jobs": len(jobs),
            "uk_sw_jobs": len(uk_sw),
            "sample_title": (uk_sw[0].title or "")[:120],
            "error": "",
        }
    return {
        "id": row_id,
        "ats": ats,
        "slug": slug,
        "status": "rejected_no_uk_sw",
        "live_jobs": len(jobs),
        "uk_sw_jobs": 0,
        "sample_title": (jobs[0].title or "")[:120] if jobs else "",
        "error": "",
    }


def merge_verified_into_boards(conn: sqlite3.Connection, boards_path: Path) -> dict[str, int]:
    data, existing = load_existing_boards(boards_path)
    boards = data.get("boards", [])
    rows = conn.execute(
        """
        SELECT ats, slug, company_guess, uk_sw_jobs, sample_title
        FROM bfs_queue
        WHERE status = 'verified'
        ORDER BY ats, uk_sw_jobs DESC, slug
        """
    ).fetchall()
    added_by_ats: dict[str, int] = {}
    for ats, slug, company_guess, _uk_sw, _sample in rows:
        key = (ats.lower(), slug.lower())
        if key in existing:
            continue
        existing.add(key)
        boards.append(
            {
                "company": company_guess,
                "ats": ats,
                "slug": slug,
                "vertical": "ai_startup",
            }
        )
        added_by_ats[ats] = added_by_ats.get(ats, 0) + 1

    if added_by_ats:
        data["boards"] = boards
        boards_path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return added_by_ats


def main() -> None:
    parser = argparse.ArgumentParser(description="Per-platform BFS discovery queue for RegektAI")
    parser.add_argument("--harvest", action="store_true", help="Harvest new candidate slugs from crt.sh, CDX, and YC")
    parser.add_argument("--probe", action="store_true", help="Probe queued candidates per platform")
    parser.add_argument("--merge", action="store_true", help="Merge verified boards into config/boards.yaml")
    parser.add_argument("--per-platform", type=int, default=80, help="Max queued candidates to probe per platform")
    parser.add_argument("--harvest-limit", type=int, default=350, help="Max candidates to harvest per platform/source")
    parser.add_argument("--workers", type=int, default=24, help="Concurrent probe workers")
    parser.add_argument("--platforms", nargs="*", default=MULTI_COMPANY_ATS, help="Subset of ATS platforms to probe")
    args = parser.parse_args()

    if not (args.harvest or args.probe or args.merge):
        args.harvest = args.probe = args.merge = True

    conn = init_db(DB_PATH)
    _, existing = load_existing_boards(BOARDS_PATH)
    print(f"Loaded {len(existing)} existing boards from {BOARDS_PATH}")

    if args.harvest:
        print("\n=== STAGE 1: HARVESTING FRONTIERS ===")
        headers = {"User-Agent": "RegektAI-Discovery/1.0 (+https://github.com/aaronhowellai/RegektAI)"}
        with httpx.Client(headers=headers, follow_redirects=True) as client:
            c1 = harvest_wayback_cdx(client, limit_per_ats=args.harvest_limit)
            c2 = harvest_yc_software(client, limit=max(args.harvest_limit, 1200))
        added = enqueue_batch(conn, existing, c1 + c2)
        print(f"Enqueued {added} brand-new candidate boards across 12 platform queues.")

    if args.probe:
        print("\n=== STAGE 2: PER-PLATFORM BFS PROBING ===")
        work: list[tuple[int, str, str, str]] = []
        for ats in args.platforms:
            batch = conn.execute(
                """
                SELECT id, ats, slug, company_guess
                FROM bfs_queue
                WHERE ats = ? AND status = 'queued'
                ORDER BY depth ASC, id ASC
                LIMIT ?
                """,
                (ats, args.per_platform),
            ).fetchall()
            print(f"  Queued to probe for {ats:16s}: {len(batch)}")
            work.extend(batch)

        t0 = time.monotonic()
        verified_counts: dict[str, int] = {}
        done = 0
        ts = now_iso()
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = [pool.submit(probe_board, item) for item in work]
            for fut in as_completed(futs):
                res = fut.result()
                done += 1
                conn.execute(
                    """
                    UPDATE bfs_queue
                    SET status = ?, live_jobs = ?, uk_sw_jobs = ?, sample_title = ?, error = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        res["status"],
                        res["live_jobs"],
                        res["uk_sw_jobs"],
                        res["sample_title"],
                        res["error"],
                        ts,
                        res["id"],
                    ),
                )
                if res["status"] == "verified":
                    verified_counts[res["ats"]] = verified_counts.get(res["ats"], 0) + 1
                if done % 100 == 0 or done == len(work):
                    conn.commit()
                    elapsed = time.monotonic() - t0
                    print(f"  Progress: {done}/{len(work)} probed in {elapsed:.1f}s | verified so far: {sum(verified_counts.values())}")
        conn.commit()
        print("Verified this run by platform:", verified_counts)

    if args.merge:
        print("\n=== STAGE 3: MERGING VERIFIED BOARDS INTO config/boards.yaml ===")
        added_by_ats = merge_verified_into_boards(conn, BOARDS_PATH)
        _, after_existing = load_existing_boards(BOARDS_PATH)
        print(f"Added {sum(added_by_ats.values())} new verified boards -> total boards.yaml count: {len(after_existing)}")
        for ats, cnt in sorted(added_by_ats.items(), key=lambda kv: -kv[1]):
            print(f"  +{cnt:3d}  {ats}")

    print("\n=== QUEUE SUMMARY (data/private/bfs_discovery_queue.db) ===")
    for ats in MULTI_COMPANY_ATS:
        stats = dict(
            conn.execute(
                "SELECT status, COUNT(*) FROM bfs_queue WHERE ats = ? GROUP BY status",
                (ats,),
            ).fetchall()
        )
        print(
            f"  {ats:16s} | verified={stats.get('verified', 0):4d} | queued={stats.get('queued', 0):4d} | "
            f"no_uk_sw={stats.get('rejected_no_uk_sw', 0):4d} | empty/err={stats.get('rejected_empty', 0) + stats.get('error', 0):4d}"
        )
    conn.close()


if __name__ == "__main__":
    main()
