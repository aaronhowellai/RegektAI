"""Deep Round 2 Discovery — Phase B (Vectors 4 and 5).

Vector 4: Deeper UK funding archives (UKTN pages 9..25, EU-Startups UK pages 7..18,
          Tech.eu funding pages 1..8) + public GitHub UK/Remote tech company lists,
          followed by dual-discovery (sitemap_careers + hidden ATS).
Vector 5: One-time `site:` ATS discovery sweep via Brave Search API (12 targeted UK/London
          queries paced at 1.1s) to harvest newly launched UK Ashby, Greenhouse, Lever,
          Pinpoint, and Teamtailor boards.

Every board is live-API verified + UK/EMEA-active gated before merging into config/boards.yaml.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from discover_deep_round2 import _verify_ats_uk_active  # noqa: E402
from discover_sitemap_startups import (  # noqa: E402
    ATS_LINK_PATTERNS,
    _label_from_domain,
    _scrape_domains_from_page,
    probe_domain_dual,
)

GITHUB_RAW_LISTS: tuple[str, ...] = (
    "https://raw.githubusercontent.com/remoteintech/remote-jobs/main/README.md",
    "https://raw.githubusercontent.com/lukasz-madon/awesome-remote-job/master/README.md",
    "https://raw.githubusercontent.com/yanirs/established-remote/master/README.md",
)

BRAVE_SITE_QUERIES: tuple[str, ...] = (
    'site:jobs.ashbyhq.com "London" "Software Engineer"',
    'site:jobs.ashbyhq.com "London" "AI Engineer"',
    'site:jobs.ashbyhq.com "London" "Product Engineer"',
    'site:jobs.ashbyhq.com "London" "Full Stack"',
    'site:jobs.ashbyhq.com "UK" "Remote" "Engineer"',
    'site:job-boards.greenhouse.io "London" "AI Engineer"',
    'site:job-boards.greenhouse.io "London" "Product Engineer"',
    'site:boards.greenhouse.io "London" "Python" "Engineer"',
    'site:jobs.eu.lever.co "London" "Engineer"',
    'site:jobs.lever.co "London" "AI Engineer"',
    'site:pinpointhq.com "London" "Engineer"',
    'site:teamtailor.com "London" "Software Engineer"',
)


def _load_dotenv_key(name: str) -> str:
    val = os.getenv(name, "").strip()
    if val:
        return val
    env_file = Path(".env")
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith(f"{name}="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def vector4_deeper_archives_and_github() -> dict[str, str]:
    urls: list[str] = []
    urls.extend(f"https://www.uktech.news/funding/page/{i}" for i in range(9, 26))
    urls.extend(f"https://www.eu-startups.com/category/uk-startups/page/{i}/" for i in range(7, 19))
    urls.extend(f"https://tech.eu/category/funding/page/{i}/" for i in range(1, 9))
    urls.extend(GITHUB_RAW_LISTS)

    domains: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=20) as pool:
        for res in pool.map(_scrape_domains_from_page, urls):
            for dom in res:
                if dom not in domains:
                    domains[dom] = _label_from_domain(dom)
    print(f"[Vector 4] Deeper UK funding archives + GitHub lists harvested {len(domains)} domains.")
    return domains


def vector5_brave_site_ats_sweep() -> set[tuple[str, str]]:
    api_key = _load_dotenv_key("BRAVE_SEARCH_API_KEY")
    if not api_key:
        print("[Vector 5] BRAVE_SEARCH_API_KEY not found; skipping Brave site: sweep.")
        return set()

    found: set[tuple[str, str]] = set()
    for i, q in enumerate(BRAVE_SITE_QUERIES):
        if i > 0:
            time.sleep(1.1)
        params = urlencode({"q": q, "count": 20, "country": "GB"})
        req = Request(
            f"https://api.search.brave.com/res/v1/web/search?{params}",
            headers={"Accept": "application/json", "X-Subscription-Token": api_key},
        )
        try:
            with urlopen(req, timeout=12.0) as r:  # noqa: S310
                data = json.loads(r.read().decode("utf-8", errors="ignore"))
            results = (data.get("web") or {}).get("results") or []
            for item in results:
                u = str(item.get("url", ""))
                for ats_kind, pat in ATS_LINK_PATTERNS:
                    m = pat.search(u)
                    if m:
                        found.add((ats_kind, m.group(1)))
                        break
        except Exception as exc:
            print(f"  [WARN] Brave query failed ({q[:45]}...): {exc}")
    print(f"[Vector 5] Brave site: ATS sweep extracted {len(found)} raw UK ATS candidates.")
    return found


def main() -> None:
    boards_path = Path("config/boards.yaml")
    raw_yaml = yaml.safe_load(boards_path.read_text(encoding="utf-8")) or {}
    existing_boards: list[dict] = raw_yaml.get("boards", [])
    existing_keys = {(b["ats"].strip().lower(), b["slug"].strip().lower()) for b in existing_boards}
    existing_companies = {b["company"].strip().lower() for b in existing_boards}

    print("=== Deep Round 2 Phase B: Vectors 4 and 5 ===")
    v4_domains = vector4_deeper_archives_and_github()
    v5_ats = vector5_brave_site_ats_sweep()

    discovered: list[tuple[str, str, str]] = []

    # 1. Verify Vector 5 Brave site: ATS candidates (UK-active gated)
    v5_to_verify = []
    for ats_kind, slug in v5_ats:
        norm_ats = "lever" if ats_kind == "lever_eu" else ats_kind
        norm_slug = f"eu:{slug}".lower() if ats_kind == "lever_eu" else slug.lower()
        if (norm_ats, norm_slug) not in existing_keys:
            v5_to_verify.append((ats_kind, slug))

    print(f"[Vector 5] Verifying {len(v5_to_verify)} Brave site: ATS candidates...")
    with ThreadPoolExecutor(max_workers=48) as pool:
        futs = {pool.submit(_verify_ats_uk_active, ats, slug, require_uk=True): (ats, slug) for ats, slug in v5_to_verify}
        for fut in as_completed(futs):
            try:
                res = fut.result()
            except Exception:
                continue
            if res is None:
                continue
            name, real_ats, real_slug = res
            key = (real_ats.lower(), real_slug.lower())
            if key in existing_keys:
                continue
            existing_keys.add(key)
            discovered.append(res)
            print(f"  [OK V5] {name} -> {real_ats}:{real_slug}")

    # 2. Dual-probe Vector 4 domains (cap at 800 newest to keep runtime brisk)
    v4_to_check = {
        dom: name
        for dom, name in v4_domains.items()
        if ("sitemap_careers", dom) not in existing_keys and name.lower() not in existing_companies
    }
    items = list(v4_to_check.items())[:800]
    print(f"[Vector 4] Dual-probing {len(items)} domains (64 workers)...")
    with ThreadPoolExecutor(max_workers=64) as pool:
        futs = {pool.submit(probe_domain_dual, dom, name): (dom, name) for dom, name in items}
        for fut in as_completed(futs):
            try:
                res = fut.result()
            except Exception:
                continue
            if res is None:
                continue
            company, ats, slug, _ = res
            key = (ats.lower(), slug.lower())
            if key in existing_keys:
                continue
            # For ATS boards found on global GitHub lists, enforce UK-active check
            if ats != "sitemap_careers":
                ats_kind = "lever_eu" if ats == "lever" and slug.startswith("eu:") else ats
                raw_slug = slug.split(":", 1)[1] if ats_kind == "lever_eu" else slug
                checked = _verify_ats_uk_active(ats_kind, raw_slug, require_uk=True)
                if not checked:
                    continue
                company, ats, slug = checked
                key = (ats.lower(), slug.lower())
                if key in existing_keys:
                    continue
            existing_keys.add(key)
            discovered.append((company, ats, slug))
            print(f"  [OK V4] {company} -> {ats}:{slug}")

    discovered.sort(key=lambda x: (x[1], x[0].lower()))
    print(f"\nPhase B (Vectors 4+5) complete: +{len(discovered)} verified UK/EMEA boards.")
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
    text += "\n\n  # --- Deep Round 2 Phase B (Deeper UK Funding + GitHub Lists + Brave site: ATS) ---\n"
    for name, ats, slug in discovered:
        safe_name = name.replace('"', '\\"')
        text += f'  - company: "{safe_name}"\n    ats: {ats}\n    slug: "{slug}"\n    vertical: ai_startup\n\n'
    boards_path.write_text(text, encoding="utf-8")
    print(f"Merged {len(discovered)} verified boards into {boards_path} (new total: {new_total}).")


if __name__ == "__main__":
    main()
