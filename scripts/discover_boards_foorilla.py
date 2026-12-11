#!/usr/bin/env python3
"""robots.txt-compliant Foorilla board-discovery feeder for RegektAI.

Reads ONLY allowed public listing/detail endpoints (/hiring/jobs/?page=N and
/hiring/jobs/<slug>-<id>/) using HTMX partials (HX-Request: true).
NEVER accesses disallowed paths (/hiring/jobs/*/apply/ or /hiring/companies/).

Extracts UK/London/Bristol/Cambridge/EMEA-Remote company names, deduplicates
strictly against config/boards.yaml (normalized company name + (ats, slug)),
and probes official public ATS endpoints via RegektAI's real crawler to
discover new zero-404 boards.

Usage:
    PYTHONPATH=src .venv/bin/python scripts/discover_boards_foorilla.py --pages 15
    PYTHONPATH=src .venv/bin/python scripts/discover_boards_foorilla.py --pages 15 --apply
"""

from __future__ import annotations

import argparse
import html
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import yaml

from regektai.crawler import BoardTarget, fetch_board_jobs

UK_SLUG_RE = re.compile(
    r"(?:london|bristol|cambridge|oxford|manchester|edinburgh|united-kingdom|-uk-|emea|europe|remote)",
    re.IGNORECASE,
)

UK_EMEA_LOC_RE = re.compile(
    r"\b(?:london|bristol|cambridge|oxford|manchester|edinburgh|uk|united kingdom|england|emea|europe|eu remote|remote\s*\(?(?:uk|emea|europe|global|anywhere)\)?)\b",
    re.IGNORECASE,
)

PINPOINT_DEMO_TITLES = {"Head of DEI - UK", "Customer Service Rep", "Marketing Manager"}
ATS_PROBE_ORDER = ("ashby", "greenhouse", "lever", "workable", "teamtailor", "recruitee", "pinpoint")


def normalize_company_name(name: str) -> str:
    """Normalize company names for strict deduplication across legal suffixes & punctuation."""
    s = name.lower().strip()
    s = re.sub(r"\b(?:ltd|limited|inc|llc|plc|corp|corporation|uk|technologies|technology|labs|ai|io|hq|group)\b", "", s)
    s = re.sub(r"[^a-z0-9]", "", s)
    return s


def _curl_htmx(url: str, timeout: int = 12) -> str:
    """Fetch an allowed Foorilla HTMX partial using curl."""
    cmd = ["curl", "-sS", "-m", str(timeout), "-H", "HX-Request: true", url]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return proc.stdout if proc.returncode == 0 else ""


def fetch_foorilla_uk_job_paths(pages: int) -> list[str]:
    """Collect allowed UK/EMEA job detail paths from /hiring/jobs/?page=1..N."""
    seen: set[str] = set()
    uk_paths: list[str] = []

    def _one_page(page_num: int) -> list[str]:
        url = f"https://foorilla.com/hiring/jobs/?page={page_num}" if page_num > 1 else "https://foorilla.com/hiring/jobs/"
        body = _curl_htmx(url)
        return re.findall(r"/hiring/jobs/[a-z0-9-]+-\d+/", body)

    with ThreadPoolExecutor(max_workers=6) as pool:
        for paths in pool.map(_one_page, range(1, pages + 1)):
            for p in paths:
                if p not in seen:
                    seen.add(p)
                    if UK_SLUG_RE.search(p):
                        uk_paths.append(p)
    return uk_paths


def extract_company_and_neighbors(job_path: str) -> tuple[tuple[str, str] | None, list[str]]:
    """Extract ((company_display_name, company_slug), uk_neighbor_job_paths) from an allowed detail page."""
    body = _curl_htmx(f"https://foorilla.com{job_path}")
    if not body:
        return None, []
    neighbors = [
        p for p in dict.fromkeys(re.findall(r"/hiring/jobs/[a-z0-9-]+-\d+/", body))
        if p != job_path and UK_SLUG_RE.search(p)
    ]
    m = re.search(
        r'hx-get="/hiring/companies/([a-z0-9-]+)-\d+/"[^>]*>(.*?)</a>',
        body,
        flags=re.S | re.I,
    )
    if not m:
        m2 = re.search(r'/hiring/companies/([a-z0-9-]+)-\d+/', body)
        if not m2:
            return None, neighbors
        slug = m2.group(1)
        return (slug.replace("-", " ").title(), slug), neighbors

    slug = m.group(1).strip()
    raw_name = html.unescape(re.sub(r"<[^>]+>", " ", m.group(2)))
    name = re.sub(r"\s+", " ", raw_name).strip().lstrip("@").strip() or slug.replace("-", " ").title()
    return (name, slug), neighbors


def candidate_slugs(display_name: str, foorilla_slug: str) -> list[str]:
    """Generate ordered ATS slug candidates from Foorilla's company slug & display name."""
    out: list[str] = []
    compact = re.sub(r"[^a-z0-9]", "", foorilla_slug.lower())
    hyphen = re.sub(r"-+", "-", foorilla_slug.lower()).strip("-")
    norm = normalize_company_name(display_name)
    for cand in (compact, hyphen, norm):
        if cand and len(cand) >= 2 and cand not in out:
            out.append(cand)
    return out


def probe_company_ats(
    display_name: str,
    foorilla_slug: str,
    existing_keys: set[tuple[str, str]],
) -> dict | None:
    """Probe official public ATS endpoints for a discovered company."""
    slugs = candidate_slugs(display_name, foorilla_slug)
    for ats in ATS_PROBE_ORDER:
        for slug in slugs:
            if (ats, slug.lower()) in existing_keys:
                return None  # Already in boards.yaml under this ATS/slug!
            board = BoardTarget(company=display_name, ats=ats, slug=slug, vertical="ai_startup")
            try:
                jobs, err = fetch_board_jobs(board, timeout=6.0)
                if err or not jobs:
                    continue
                if ats == "pinpoint":
                    titles = {j.title for j in jobs}
                    if len(titles & PINPOINT_DEMO_TITLES) >= 2:
                        continue
                uk_jobs = [j for j in jobs if UK_EMEA_LOC_RE.search(f"{j.location} {j.title}")]
                if uk_jobs:
                    return {
                        "company": display_name,
                        "ats": ats,
                        "slug": slug,
                        "vertical": "ai_startup",
                        "uk_emea_jobs": len(uk_jobs),
                        "total_jobs": len(jobs),
                    }
            except Exception:
                continue
    return None


def append_boards_yaml(boards_path: Path, new_boards: list[dict]) -> int:
    """Append deduplicated, verified boards to config/boards.yaml and update header count."""
    text = boards_path.read_text(encoding="utf-8")
    lines = ["", "  # --- Foorilla Discovery Feeder (Verified Public ATS Endpoints) ---"]
    for b in sorted(new_boards, key=lambda x: (x["ats"], x["company"].lower())):
        lines.append(f'  - company: "{b["company"]}"')
        lines.append(f'    ats: {b["ats"]}')
        lines.append(f'    slug: "{b["slug"]}"')
        lines.append(f'    vertical: {b["vertical"]}')
        lines.append("")

    updated = text.rstrip() + "\n" + "\n".join(lines)
    parsed = yaml.safe_load(updated)
    total = len(parsed["boards"])
    keys = [(b["ats"].lower(), b["slug"].lower()) for b in parsed["boards"]]
    assert len(keys) == len(set(keys)), "Duplicate (ats, slug) detected!"
    updated = re.sub(r"\(\d+\s+VERIFIED PUBLIC ENDPOINTS", f"({total} VERIFIED PUBLIC ENDPOINTS", updated, count=1)
    boards_path.write_text(updated, encoding="utf-8")
    return total


def main() -> int:
    parser = argparse.ArgumentParser(description="Discover & verify UK/EMEA ATS boards from Foorilla public feed.")
    parser.add_argument("--pages", type=int, default=5, help="Number of /hiring/jobs/?page=N pages to scan")
    parser.add_argument(
        "--seed",
        action="append",
        default=["/hiring/jobs/software-engineer-london-4107102/"],
        help="Allowed UK/EMEA seed job detail path(s) for graph BFS discovery",
    )
    parser.add_argument("--max-details", type=int, default=120, help="Max UK/EMEA detail pages to inspect")
    parser.add_argument("--boards", type=Path, default=Path("config/boards.yaml"))
    parser.add_argument("--apply", action="store_true", help="Append newly verified boards to config/boards.yaml")
    args = parser.parse_args()

    existing = yaml.safe_load(args.boards.read_text(encoding="utf-8"))["boards"]
    existing_keys = {(b["ats"].lower(), b["slug"].lower()) for b in existing}
    existing_norm_cos = {normalize_company_name(b["company"]) for b in existing}
    existing_exact_cos = {b["company"].lower().strip() for b in existing}

    print(f"Loaded {len(existing)} existing boards from {args.boards}.")
    queue: list[str] = list(dict.fromkeys([*args.seed, *fetch_foorilla_uk_job_paths(args.pages)]))
    visited: set[str] = set()
    discovered: dict[str, tuple[str, str]] = {}

    while queue and len(visited) < args.max_details:
        batch = []
        while queue and len(batch) < 10 and (len(visited) + len(batch)) < args.max_details:
            p = queue.pop(0)
            if p not in visited:
                visited.add(p)
                batch.append(p)
        if not batch:
            break
        with ThreadPoolExecutor(max_workers=8) as pool:
            for comp, neighbors in pool.map(extract_company_and_neighbors, batch):
                for n in neighbors:
                    if n not in visited:
                        queue.append(n)
                if not comp:
                    continue
                name, slug = comp
                norm = normalize_company_name(name)
                if not norm or name.lower().strip() in existing_exact_cos or norm in existing_norm_cos:
                    continue
                if norm not in discovered:
                    discovered[norm] = (name, slug)

    print(f"Inspected {len(visited)} UK/EMEA Foorilla job pages -> discovered {len(discovered)} new unseen companies after strict deduplication.")

    verified: list[dict] = []
    seen_new_keys: set[tuple[str, str]] = set(existing_keys)
    with ThreadPoolExecutor(max_workers=16) as pool:
        futs = [pool.submit(probe_company_ats, name, slug, existing_keys) for name, slug in discovered.values()]
        for fut in as_completed(futs):
            hit = fut.result()
            if not hit:
                continue
            k = (hit["ats"].lower(), hit["slug"].lower())
            if k in seen_new_keys:
                continue
            seen_new_keys.add(k)
            verified.append(hit)

    verified.sort(key=lambda x: (x["ats"], -x["uk_emea_jobs"], x["company"]))
    print(f"\nVerified {len(verified)} new official ATS board(s):")
    for b in verified:
        print(f"  {b['ats']:12s} | {b['slug']:22s} | uk/emea={b['uk_emea_jobs']:3d}/{b['total_jobs']:3d} | {b['company']}")

    if args.apply and verified:
        total = append_boards_yaml(args.boards, verified)
        print(f"\nAppended {len(verified)} new board(s) -> {args.boards} now has {total} verified boards (0 duplicates).")
    elif args.apply:
        print("\nNo new boards to append.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
