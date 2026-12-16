#!/usr/bin/env python3
"""Harvest UK/EMEA-Remote software ATS boards from Sequoia Capital and a16z portfolios.

Sources:
  1. Sequoia Capital (jobs.sequoiacap.com Consider API - UK, Europe, Remote)
  2. a16z Jobs (jobs.a16z.com/sitemap.xml -> direct ATS URL extraction)
  3. a16z Portfolio (a16z.com/portfolio/ -> 762+ company domains -> Ashby/Greenhouse/Lever slugs)

Feeds all net-new candidates into RegektAI's resumable SQLite BFS queue
(data/private/bfs_discovery_queue.db), probes them against live ATS APIs for
UK/EMEA-Remote software roles, and merges verified boards into config/boards.yaml.
"""

from __future__ import annotations

import argparse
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

ATS_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("ashby", re.compile(r"https?://jobs\.ashbyhq\.com/([A-Za-z0-9_.-]+)", re.I)),
    ("greenhouse", re.compile(r"https?://(?:job-)?boards(?:\.eu)?\.greenhouse\.io/([A-Za-z0-9_.-]+)", re.I)),
    ("lever", re.compile(r"https?://jobs(?:\.eu)?\.lever\.co/([A-Za-z0-9_.-]+)", re.I)),
    ("workable", re.compile(r"https?://apply\.workable\.com/([A-Za-z0-9_.-]+)", re.I)),
    ("smartrecruiters", re.compile(r"https?://jobs\.smartrecruiters\.com/([A-Za-z0-9_.-]+)", re.I)),
    ("rippling", re.compile(r"https?://ats\.rippling\.com/([A-Za-z0-9_.-]+)", re.I)),
    ("teamtailor", re.compile(r"https?://([A-Za-z0-9-]+)\.teamtailor\.com", re.I)),
    ("pinpoint", re.compile(r"https?://([A-Za-z0-9-]+)\.pinpointhq\.com", re.I)),
    ("recruitee", re.compile(r"https?://([A-Za-z0-9-]+)\.recruitee\.com", re.I)),
    ("personio", re.compile(r"https?://([A-Za-z0-9-]+)\.jobs\.personio\.(?:com|de)", re.I)),
    ("bamboohr", re.compile(r"https?://([A-Za-z0-9-]+)\.bamboohr\.com", re.I)),
]

SKIP_DOMAINS = {
    "a16z.com",
    "google.com",
    "twitter.com",
    "x.com",
    "linkedin.com",
    "facebook.com",
    "youtube.com",
    "instagram.com",
    "w3.org",
    "schema.org",
    "wordpress.org",
    "googleapis.com",
    "gstatic.com",
    "cloudflare.com",
    "wp.com",
    "gravatar.com",
    "apple.com",
    "amazon.com",
    "github.com",
    "medium.com",
    "substack.com",
    "tiktok.com",
    "vimeo.com",
    "typeform.com",
    "airtable.com",
    "notion.so",
    "figma.com",
    "stripe.com",
    "a16zcrypto.com",
    "a16zfrontier.com",
}


def extract_ats_from_text(text: str) -> list[tuple[str, str]]:
    """Extract unique (platform, slug) tuples from any HTML/JSON/URL blob."""
    found: set[tuple[str, str]] = set()
    for platform, pat in ATS_PATTERNS:
        for m in pat.finditer(text):
            slug = m.group(1).strip().strip("/").lower()
            if not slug or len(slug) < 2 or slug in bfs.EXCLUDED_SLUGS:
                continue
            if slug in {"embed", "jobs", "api", "v1", "v2", "widget", "search"}:
                continue
            found.add((platform, slug))
    return sorted(found)


def harvest_sequoia() -> list[tuple[str, str, str]]:
    """Harvest Sequoia portfolio ATS links via Consider API (UK, Europe, Remote)."""
    candidates: dict[tuple[str, str], str] = {}
    with httpx.Client(
        follow_redirects=True,
        timeout=20.0,
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
    ) as client:
        r0 = client.get("https://jobs.sequoiacap.com/jobs")
        r0.raise_for_status()
        m_csrf = re.search(r'"csrfToken":"([^"]+)"', r0.text)
        if not m_csrf:
            print("[Sequoia] Could not locate csrfToken in /jobs HTML")
            return []
        csrf = m_csrf.group(1)
        headers = {
            "csrf-token": csrf,
            "Origin": "https://jobs.sequoiacap.com",
            "Referer": "https://jobs.sequoiacap.com/jobs",
            "Content-Type": "application/json",
        }

        for location in ["United Kingdom", "Europe", "Remote"]:
            from_idx = 0
            page_size = 100
            total_seen = 0
            while from_idx < 2500:
                payload: dict[str, Any] = {
                    "meta": {"size": page_size, "from": from_idx},
                    "board": {"id": "sequoia-capital", "isParent": True},
                    "query": {"locations": [location]},
                }
                r = client.post(
                    "https://jobs.sequoiacap.com/api-boards/search-jobs",
                    headers=headers,
                    json=payload,
                )
                if r.status_code != 200:
                    print(f"[Sequoia] {location} offset={from_idx} HTTP {r.status_code}")
                    break
                data = r.json()
                jobs = data.get("jobs") or []
                if not jobs:
                    break
                total_seen += len(jobs)
                for job in jobs:
                    blob = " ".join(
                        str(job.get(k) or "")
                        for k in ("applyUrl", "url", "jobUrl", "companySlug")
                    )
                    for plat, slug in extract_ats_from_text(blob):
                        candidates.setdefault((plat, slug), "sequoia_consider")
                if len(jobs) < page_size:
                    break
                from_idx += page_size
            print(f"[Sequoia] location={location}: scanned {total_seen} jobs -> {len(candidates)} unique ATS boards so far")

    return [(plat, slug, src) for (plat, slug), src in sorted(candidates.items())]


def _fetch_a16z_company_page(url: str) -> list[tuple[str, str]]:
    try:
        r = httpx.get(url, follow_redirects=True, timeout=12.0, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code == 200:
            return extract_ats_from_text(r.text)
    except Exception:
        pass
    return []


def harvest_a16z(workers: int = 12) -> list[tuple[str, str, str]]:
    """Harvest a16z active job board ATS links + a16z.com/portfolio/ company domains."""
    candidates: dict[tuple[str, str], str] = {}

    # 1. jobs.a16z.com/sitemap.xml -> fetch /jobs/<slug> pages for direct ATS URLs
    r_sm = httpx.get("https://jobs.a16z.com/sitemap.xml", follow_redirects=True, timeout=20.0)
    r_sm.raise_for_status()
    locs = re.findall(r"<loc>(.*?)</loc>", r_sm.text)
    job_pages = [u for u in locs if "/jobs/" in u]
    print(f"[a16z Jobs] Found {len(job_pages)} company job pages in sitemap; extracting direct ATS links...")

    found_slugs_set: set[str] = set()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(_fetch_a16z_company_page, url): url for url in job_pages}
        for fut in as_completed(futs):
            for plat, slug in fut.result():
                candidates.setdefault((plat, slug), "a16z_jobs")
                found_slugs_set.add(slug.replace("-", "").replace("_", ""))

    print(f"[a16z Jobs] Extracted {len(candidates)} direct ATS boards from jobs.a16z.com")

    # 2. a16z.com/portfolio/ -> 762+ unique external domains -> Ashby/Greenhouse/Lever slug probes
    r_pf = httpx.get(
        "https://a16z.com/portfolio/",
        follow_redirects=True,
        timeout=25.0,
        headers={"User-Agent": "Mozilla/5.0"},
    )
    r_pf.raise_for_status()
    domains = set(
        re.findall(r"https?://(?:www\.)?([a-zA-Z0-9-]+\.(?:com|ai|io|co|dev|app|tech|uk|org))", r_pf.text)
    )
    added_portfolio = 0
    for dom in sorted(domains):
        d_low = dom.lower()
        if any(d_low == s or d_low.endswith("." + s) for s in SKIP_DOMAINS):
            continue
        root = d_low.split(".")[0]
        if len(root) < 2 or root in bfs.EXCLUDED_SLUGS:
            continue
        if root.replace("-", "") in found_slugs_set:
            continue
        for plat in ("ashby", "greenhouse", "lever"):
            if (plat, root) not in candidates:
                candidates[(plat, root)] = "a16z_portfolio"
                added_portfolio += 1

    print(f"[a16z Portfolio] Added {added_portfolio} domain-derived slug candidates across ashby/greenhouse/lever")
    return [(plat, slug, src) for (plat, slug), src in sorted(candidates.items())]


def main() -> int:
    parser = argparse.ArgumentParser(description="Harvest & seed Sequoia + a16z portfolio ATS boards into BFS queue")
    parser.add_argument("--workers", type=int, default=12)
    args = parser.parse_args()

    boards_path = REPO_ROOT / "config" / "boards.yaml"
    db_path = REPO_ROOT / "data" / "private" / "bfs_discovery_queue.db"
    _, existing = bfs.load_existing_boards(boards_path)
    print(f"[Init] Loaded {len(existing)} existing verified boards from {boards_path}")

    seq_cands = harvest_sequoia()
    a16z_cands = harvest_a16z(workers=args.workers)

    rows: list[tuple[str, str, str, str, int]] = []
    seen_local: set[tuple[str, str]] = set()
    for plat, slug, src in seq_cands + a16z_cands:
        cleaned = bfs.clean_slug(slug)
        if not cleaned:
            continue
        key = (plat, cleaned)
        if key in existing or key in seen_local:
            continue
        seen_local.add(key)
        rows.append((plat, cleaned, bfs.slug_to_company(cleaned), src, 0))

    print(f"[Seed] Net-new VC candidates (not in boards.yaml): {len(rows)}")
    conn = bfs.init_db(db_path)
    inserted = bfs.enqueue_batch(conn, existing, rows)
    print(f"[Seed] Inserted {inserted} brand-new candidates into {db_path}")

    # Summary by platform
    cur = conn.execute(
        "SELECT ats, COUNT(*) FROM bfs_queue WHERE status='queued' AND source IN ('sequoia_consider', 'a16z_jobs', 'a16z_portfolio') GROUP BY ats ORDER BY COUNT(*) DESC"
    )
    print("[Queue] Newly queued VC candidates by ATS:")
    for ats, cnt in cur.fetchall():
        print(f"  {ats:16s}: {cnt}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
