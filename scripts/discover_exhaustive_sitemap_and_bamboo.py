"""Exhaustive multi-wave saturation sweep for the remaining 2 multi-board connectors:
  - sitemap_careers (self-hosted UK startup /sitemap.xml -> /careers/*)
  - bamboohr (UK/EMEA *.bamboohr.com/careers/list)

(The other 10 multi-board ATS connectors are covered by discover_exhaustive_loop.py;
the remaining 8 connectors are single-endpoint global/search feeds.)
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from discover_exhaustive_loop import NOISE_NAME_RE, UK_ACTIVE_RE, _append_boards, _clean_name, _fetch, _load_dotenv_key  # noqa: E402
from discover_sitemap_startups import SKIP_HOSTS, _clean_domain, _label_from_domain  # noqa: E402
from regektai.sitemap_careers import fetch_sitemap_careers_jobs, parse_sitemap_urls  # noqa: E402
from regektai.web_search import BLOCKED_DOMAINS, SEARCH_SITE_EXCLUSIONS  # noqa: E402

SITEMAP_WAVES: list[tuple[str, list[tuple[str, int]]]] = [
    (
        "Sitemap Wave 1: Direct UK AI & Product Startup Careers",
        [
            (f'(inurl:careers OR inurl:jobs) "London" ("Product Engineer" OR "AI Engineer") {SEARCH_SITE_EXCLUSIONS}', 0),
            (f'(inurl:careers OR inurl:jobs) "London" ("Full Stack" OR "TypeScript" OR "Python") "Startup" {SEARCH_SITE_EXCLUSIONS}', 0),
            (f'(inurl:careers OR inurl:jobs) "London" ("LLM" OR "GenAI" OR "Agentic") {SEARCH_SITE_EXCLUSIONS}', 0),
            (f'(inurl:careers OR inurl:jobs) ("Bristol" OR "Cambridge" OR "Oxford") "Software Engineer" {SEARCH_SITE_EXCLUSIONS}', 0),
        ],
    ),
    (
        "Sitemap Wave 2: UK Verticals & Deeper Pagination",
        [
            (f'(inurl:careers OR inurl:jobs) "London" ("Fintech" OR "Healthtech" OR "Climate") "Engineer" {SEARCH_SITE_EXCLUSIONS}', 0),
            (f'(inurl:careers OR inurl:jobs) "London" "Software Engineer" "equity" {SEARCH_SITE_EXCLUSIONS}', 0),
            (f'(inurl:careers OR inurl:jobs) "London" "Product Engineer" {SEARCH_SITE_EXCLUSIONS}', 1),
            (f'(inurl:careers OR inurl:jobs) "UK Remote" "Software Engineer" "Python" {SEARCH_SITE_EXCLUSIONS}', 0),
        ],
    ),
]

BAMBOO_QUERIES: list[tuple[str, int]] = [
    ('site:bamboohr.com "London" "Engineer"', 0),
    ('site:bamboohr.com "UK" "Developer"', 0),
    ('site:bamboohr.com "United Kingdom" "Tech" OR "Software"', 0),
    ('site:bamboohr.com "Bristol" OR "Manchester" OR "Edinburgh"', 0),
]

BAMBOO_PAT = re.compile(r"https?://([a-zA-Z0-9-]+)\.bamboohr\.com", re.IGNORECASE)
ALL_BLOCKED = set(SKIP_HOSTS) | {d.strip(".") for d in BLOCKED_DOMAINS}


def _is_clean_direct_domain(url: str) -> str:
    dom = _clean_domain(url)
    if not dom:
        return ""
    if any(dom == b or dom.endswith("." + b) for b in ALL_BLOCKED):
        return ""
    # Skip job-board-like domains
    if any(tok in dom for tok in ("jobs", "career", "hiring", "recruit", "talent", "vacancy", "workfrom", "nomad")):
        return ""
    return dom


def _verify_sitemap(domain: str) -> tuple[str, str, str, int] | None:
    try:
        xml_txt = _fetch(f"https://{domain}/sitemap.xml", timeout=6.0)
        role_urls, child_sitemaps = parse_sitemap_urls(xml_txt)
        if not role_urls and not child_sitemaps:
            return None
        name = _label_from_domain(domain)
        if NOISE_NAME_RE.search(name):
            return None
        jobs, err = fetch_sitemap_careers_jobs(
            company=name, domain=domain, vertical="ai_startup", timeout=6.0, max_pages=3
        )
        if err or not jobs:
            return None
        # Require at least 1 UK/EMEA location mention across fetched jobs
        loc_blob = " ".join(f"{j.location} {j.jd_text[:600]}" for j in jobs)
        if not UK_ACTIVE_RE.search(loc_blob):
            return None
        return name, "sitemap_careers", domain, len(jobs)
    except Exception:
        return None


def _verify_bamboo(slug: str) -> tuple[str, str, str, int] | None:
    try:
        raw = _fetch(f"https://{slug}.bamboohr.com/careers/list", timeout=7.0)
        data = json.loads(raw)
        items = (data.get("result") if isinstance(data, dict) else []) or []
        if not items or not UK_ACTIVE_RE.search(raw) or len(items) > 350:
            return None
        name = _clean_name(slug)
        if NOISE_NAME_RE.search(name):
            return None
        return name, "bamboohr", slug, len(items)
    except Exception:
        return None


def main() -> None:
    api_key = _load_dotenv_key("BRAVE_SEARCH_API_KEY")
    if not api_key:
        print("ERROR: BRAVE_SEARCH_API_KEY not found")
        sys.exit(1)

    boards_path = Path("config/boards.yaml")
    raw_yaml = yaml.safe_load(boards_path.read_text(encoding="utf-8")) or {}
    existing_boards: list[dict] = raw_yaml.get("boards", [])
    existing_keys = {(b["ats"].strip().lower(), b["slug"].strip().lower()) for b in existing_boards}

    # 1. Exhaustive sitemap_careers waves
    quota_hit = False
    for w_idx, (w_name, queries) in enumerate(SITEMAP_WAVES, start=1):
        if quota_hit:
            break
        print(f"\n=== {w_name} ===")
        cand_domains: set[str] = set()
        for q, off in queries:
            time.sleep(1.05)
            params = urlencode({"q": q, "count": 20, "offset": off, "country": "GB"})
            req = Request(
                f"https://api.search.brave.com/res/v1/web/search?{params}",
                headers={"Accept": "application/json", "X-Subscription-Token": api_key},
            )
            try:
                with urlopen(req, timeout=12.0) as r:  # noqa: S310
                    data = json.loads(r.read().decode("utf-8", errors="ignore"))
                for item in (data.get("web") or {}).get("results") or []:
                    dom = _is_clean_direct_domain(str(item.get("url", "")))
                    if dom and ("sitemap_careers", dom) not in existing_keys:
                        cand_domains.add(dom)
            except HTTPError as exc:
                if exc.code in (402, 429):
                    print(f"[STOP] Brave HTTP {exc.code}")
                    quota_hit = True
                    break
            except Exception:
                continue

        verified: list[tuple[str, str, str, int]] = []
        with ThreadPoolExecutor(max_workers=32) as pool:
            futs = {pool.submit(_verify_sitemap, d): d for d in sorted(cand_domains)}
            for fut in as_completed(futs):
                res = fut.result()
                if res and (res[1], res[2].lower()) not in existing_keys:
                    existing_keys.add((res[1], res[2].lower()))
                    verified.append(res)
                    print(f"  [OK] {res[0]} -> sitemap_careers:{res[2]} ({res[3]} roles)")
        if verified:
            verified.sort(key=lambda x: x[0].lower())
            new_total = _append_boards(boards_path, verified, f"Sitemap Wave {w_idx}")
            print(f"[{w_name}] +{len(verified)} verified sitemap_careers boards (total: {new_total})")
        else:
            print(f"[{w_name}] +0 new sitemap_careers boards. Saturation reached!")
            break

    # 2. Final BambooHR pass
    if not quota_hit:
        print("\n=== BambooHR Final Sweep ===")
        b_slugs: set[str] = set()
        for q, off in BAMBOO_QUERIES:
            time.sleep(1.05)
            params = urlencode({"q": q, "count": 20, "offset": off, "country": "GB"})
            req = Request(
                f"https://api.search.brave.com/res/v1/web/search?{params}",
                headers={"Accept": "application/json", "X-Subscription-Token": api_key},
            )
            try:
                with urlopen(req, timeout=12.0) as r:  # noqa: S310
                    data = json.loads(r.read().decode("utf-8", errors="ignore"))
                for item in (data.get("web") or {}).get("results") or []:
                    m = BAMBOO_PAT.search(str(item.get("url", "")))
                    if m:
                        s = m.group(1).lower()
                        if s not in {"www", "app", "help", "support", "blog", "resources"} and ("bamboohr", s) not in existing_keys:
                            b_slugs.add(s)
            except Exception:
                continue
        b_verified: list[tuple[str, str, str, int]] = []
        with ThreadPoolExecutor(max_workers=24) as pool:
            for fut in as_completed([pool.submit(_verify_bamboo, s) for s in sorted(b_slugs)]):
                res = fut.result()
                if res and (res[1], res[2].lower()) not in existing_keys:
                    existing_keys.add((res[1], res[2].lower()))
                    b_verified.append(res)
                    print(f"  [OK] {res[0]} -> bamboohr:{res[2]} ({res[3]} roles)")
        if b_verified:
            new_total = _append_boards(boards_path, b_verified, "BambooHR Final")
            print(f"[BambooHR] +{len(b_verified)} boards (total: {new_total})")
        else:
            print("[BambooHR] +0 new boards.")


if __name__ == "__main__":
    main()
