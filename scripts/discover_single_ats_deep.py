"""Deep single-ATS harvester (multi-offset Brave + optional crt.sh CT logs + live UK/EMEA verification).

Usage:
    .venv/bin/python scripts/discover_single_ats_deep.py --ats personio
    .venv/bin/python scripts/discover_single_ats_deep.py --ats bamboohr
    ...
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from regektai.form_extractor import DEFAULT_USER_AGENT  # noqa: E402

UK_ACTIVE_RE = re.compile(
    r"\b(?:london|united kingdom|uk|england|bristol|cambridge|oxford|manchester|edinburgh|birmingham|leeds|glasgow|gb|gbr|emea|europe\s*remote|remote\s*\(?uk\)?|remote\s*\(?emea\)?)\b",
    re.IGNORECASE,
)

AGENCY_NAME_RE = re.compile(
    r"\b(?:recruitment|recruiting|staffing|talent\s+solutions|headhunt|manpower|randstad|adecco|hays|robert\s+walters|michael\s+page|placements|cleaning|jobboard)\b",
    re.IGNORECASE,
)

BAD_SLUGS = frozenset(
    {
        "www", "app", "api", "jobs", "careers", "login", "signup", "apply",
        "static", "assets", "help", "support", "blog", "resources", "j", "v0", "v1",
    }
)

ATS_SPECS: dict[str, dict] = {
    "personio": {
        "site_domains": ["jobs.personio.de", "jobs.personio.com"],
        "pattern": re.compile(r"https?://([a-zA-Z0-9-]+)\.jobs\.personio\.(?:de|com)", re.IGNORECASE),
        "crtsh": "jobs.personio.de",
        "queries": [
            'site:jobs.personio.de "London" "Engineer"',
            'site:jobs.personio.de "London" "Developer"',
            'site:jobs.personio.de "London" "Python" OR "TypeScript"',
            'site:jobs.personio.de "United Kingdom" "Software"',
            'site:jobs.personio.de "UK" "Remote" "Engineer"',
            'site:jobs.personio.de "EMEA" "Remote" "Engineer"',
            'site:jobs.personio.de "AI" "Remote" "Engineer"',
            'site:jobs.personio.de "Full Stack" OR "Product Engineer" "Remote"',
            'site:jobs.personio.de "Backend" "Python" "Remote"',
            'site:jobs.personio.com "London" "Engineer"',
            'site:jobs.personio.com "UK" OR "Remote" "Software Engineer"',
            'site:jobs.personio.com "AI" OR "Python" "Remote"',
        ],
    },
    "bamboohr": {
        "site_domains": ["bamboohr.com"],
        "pattern": re.compile(r"https?://([a-zA-Z0-9-]+)\.bamboohr\.com", re.IGNORECASE),
        "crtsh": "bamboohr.com",
        "queries": [
            'site:bamboohr.com "London" "Software Engineer"',
            'site:bamboohr.com "London" "Developer"',
            'site:bamboohr.com "London" "Full Stack" OR "Backend"',
            'site:bamboohr.com "London" "Python" OR "TypeScript"',
            'site:bamboohr.com "United Kingdom" "Engineer"',
            'site:bamboohr.com "UK" "Remote" "Software"',
            'site:bamboohr.com "Bristol" OR "Cambridge" OR "Manchester" "Engineer"',
            'site:bamboohr.com "AI" "Engineer" "London" OR "UK"',
            'site:bamboohr.com "Product Engineer" OR "Data Engineer" "UK"',
            'site:bamboohr.com "careers" "London" "Tech"',
        ],
    },
    "rippling": {
        "site_domains": ["ats.rippling.com"],
        "pattern": re.compile(r"https?://ats\.rippling\.com/([a-zA-Z0-9._-]+)", re.IGNORECASE),
        "crtsh": None,
        "queries": [
            'site:ats.rippling.com "London" "Engineer"',
            'site:ats.rippling.com "London" "Developer"',
            'site:ats.rippling.com "London" "AI" OR "Machine Learning"',
            'site:ats.rippling.com "London" "Product" OR "Full Stack"',
            'site:ats.rippling.com "United Kingdom" "Engineer"',
            'site:ats.rippling.com "UK" "Remote" "Engineer"',
            'site:ats.rippling.com "EMEA" "Engineer"',
            'site:ats.rippling.com "Python" "Remote" "Engineer"',
            'site:ats.rippling.com "TypeScript" "Remote" "Engineer"',
            'site:ats.rippling.com "Bristol" OR "Cambridge" OR "Manchester"',
            'site:ats.rippling.com "Junior" OR "Graduate" "Engineer"',
            'site:ats.rippling.com "Forward Deployed" OR "Solutions Engineer"',
        ],
    },
    "recruitee": {
        "site_domains": ["recruitee.com"],
        "pattern": re.compile(r"https?://([a-zA-Z0-9-]+)\.recruitee\.com", re.IGNORECASE),
        "crtsh": "recruitee.com",
        "queries": [
            'site:recruitee.com "London" "Software Engineer"',
            'site:recruitee.com "London" "Full Stack"',
            'site:recruitee.com "London" "Backend" OR "Frontend"',
            'site:recruitee.com "London" "AI" OR "Machine Learning"',
            'site:recruitee.com "London" "Python" OR "TypeScript"',
            'site:recruitee.com "London" "Product Engineer" OR "Data"',
            'site:recruitee.com "United Kingdom" "Engineer"',
            'site:recruitee.com "UK" "Remote" "Engineer"',
            'site:recruitee.com "EMEA" "Remote" "Engineer"',
            'site:recruitee.com "Bristol" OR "Cambridge" OR "Manchester" "Engineer"',
            'site:recruitee.com "Junior" OR "Mid" "Software" "UK"',
            'site:recruitee.com "React" "Python" "Remote"',
        ],
    },
    "pinpoint": {
        "site_domains": ["pinpointhq.com"],
        "pattern": re.compile(r"https?://([a-zA-Z0-9-]+)\.pinpointhq\.com", re.IGNORECASE),
        "crtsh": "pinpointhq.com",
        "queries": [
            'site:pinpointhq.com "London" "Software Engineer"',
            'site:pinpointhq.com "London" "Full Stack"',
            'site:pinpointhq.com "London" "Backend Engineer"',
            'site:pinpointhq.com "London" "AI" OR "Machine Learning"',
            'site:pinpointhq.com "London" "Python" OR "TypeScript"',
            'site:pinpointhq.com "London" "Product Engineer" OR "Platform"',
            'site:pinpointhq.com "United Kingdom" "Developer"',
            'site:pinpointhq.com "UK" "Remote" "Engineer"',
            'site:pinpointhq.com "Bristol" OR "Cambridge" OR "Oxford" "Engineer"',
            'site:pinpointhq.com "Manchester" OR "Edinburgh" "Software Engineer"',
            'site:pinpointhq.com "Junior" OR "Graduate" "Engineer" "UK"',
            'site:pinpointhq.com "Data Engineer" OR "DevOps" "London"',
        ],
    },
    "smartrecruiters": {
        "site_domains": ["jobs.smartrecruiters.com"],
        "pattern": re.compile(r"https?://jobs\.smartrecruiters\.com/([a-zA-Z0-9._-]+)", re.IGNORECASE),
        "crtsh": None,
        "queries": [
            'site:jobs.smartrecruiters.com "London" "Software Engineer"',
            'site:jobs.smartrecruiters.com "London" "Full Stack"',
            'site:jobs.smartrecruiters.com "London" "Backend Engineer"',
            'site:jobs.smartrecruiters.com "London" "AI Engineer" OR "Machine Learning"',
            'site:jobs.smartrecruiters.com "London" "Python" "Engineer"',
            'site:jobs.smartrecruiters.com "London" "TypeScript" OR "React"',
            'site:jobs.smartrecruiters.com "London" "Product Engineer" OR "Solutions"',
            'site:jobs.smartrecruiters.com "Bristol" OR "Cambridge" "Engineer"',
            'site:jobs.smartrecruiters.com "Manchester" OR "Edinburgh" "Software Engineer"',
            'site:jobs.smartrecruiters.com "United Kingdom" "Remote" "Software"',
            'site:jobs.smartrecruiters.com "London" "Junior" OR "Graduate" "Software"',
            'site:jobs.smartrecruiters.com "UK" "Data Engineer" OR "Cloud Engineer"',
        ],
    },
    "teamtailor": {
        "site_domains": ["teamtailor.com"],
        "pattern": re.compile(r"https?://([a-zA-Z0-9-]+)\.teamtailor\.com", re.IGNORECASE),
        "crtsh": None,
        "queries": [
            'site:teamtailor.com "London" "Software Engineer"',
            'site:teamtailor.com "London" "Full Stack"',
            'site:teamtailor.com "London" "Backend Engineer"',
            'site:teamtailor.com "London" "AI" OR "Machine Learning"',
            'site:teamtailor.com "London" "Python" "Engineer"',
            'site:teamtailor.com "London" "TypeScript" OR "React"',
            'site:teamtailor.com "London" "Product Engineer" OR "Frontend"',
            'site:teamtailor.com "United Kingdom" "Developer"',
            'site:teamtailor.com "UK" "Remote" "Engineer"',
            'site:teamtailor.com "EMEA" "Remote" "Software Engineer"',
            'site:teamtailor.com "Bristol" OR "Cambridge" OR "Manchester" "Engineer"',
            'site:teamtailor.com "Junior" OR "Graduate" "Developer" "London"',
        ],
    },
    "lever": {
        "site_domains": ["jobs.eu.lever.co", "jobs.lever.co"],
        "pattern": re.compile(r"https?://jobs\.(eu\.)?lever\.co/([a-zA-Z0-9._-]+)", re.IGNORECASE),
        "crtsh": None,
        "queries": [
            'site:jobs.eu.lever.co "London" "Software Engineer"',
            'site:jobs.eu.lever.co "London" "Full Stack" OR "Backend"',
            'site:jobs.eu.lever.co "London" "AI" OR "Machine Learning"',
            'site:jobs.eu.lever.co "London" "Python" OR "TypeScript"',
            'site:jobs.eu.lever.co "London" "Product Engineer" OR "Data"',
            'site:jobs.eu.lever.co "United Kingdom" "Engineer"',
            'site:jobs.eu.lever.co "UK" "Remote" "Engineer"',
            'site:jobs.eu.lever.co "EMEA" "Remote" "Engineer"',
            'site:jobs.lever.co "London" "Product Engineer" OR "AI Engineer"',
            'site:jobs.lever.co "London" "Junior" OR "Associate" "Software Engineer"',
            'site:jobs.lever.co "London" "Full Stack" "TypeScript"',
            'site:jobs.lever.co "Bristol" OR "Cambridge" "Software Engineer"',
        ],
    },
}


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


def _fetch(url: str, timeout: float = 8.0) -> str:
    req = Request(url, headers={"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json, application/xml, text/xml, */*"})
    with urlopen(req, timeout=timeout) as r:  # noqa: S310
        return r.read().decode("utf-8", errors="replace")


def _clean_name(slug: str) -> str:
    s = slug.split(":", 1)[1] if slug.startswith("eu:") else slug
    name = s.replace("-", " ").replace("_", " ").strip().title()
    return re.sub(r"\bAi$", "AI", name)


def _query_crtsh(base_domain: str, limit: int = 450) -> set[str]:
    slugs: set[str] = set()
    try:
        raw = _fetch(f"https://crt.sh/?q=%25.{base_domain}&output=json", timeout=30.0)
        rows = json.loads(raw)
        for row in rows:
            nv = str(row.get("name_value", ""))
            for line in nv.splitlines():
                h = line.strip().lower().lstrip("*.")
                if h.endswith("." + base_domain):
                    sub = h[: -(len(base_domain) + 1)]
                    if "." not in sub and sub and sub not in BAD_SLUGS and not sub.startswith("www"):
                        slugs.add(sub)
                        if len(slugs) >= limit:
                            return slugs
    except Exception as exc:
        print(f"  [crt.sh] {base_domain} skipped: {exc}")
    return slugs


def verify_one(ats: str, slug: str) -> tuple[str, str, str, int] | None:
    slug = slug.strip().rstrip("/")
    raw_slug = slug.split(":", 1)[1] if slug.startswith("eu:") else slug
    if not raw_slug or raw_slug.lower() in BAD_SLUGS or len(raw_slug) < 2 or len(raw_slug) > 55:
        return None
    try:
        if ats == "personio":
            raw = _fetch(f"https://{raw_slug}.jobs.personio.de/xml", timeout=7.0)
            if "<position>" not in raw or not UK_ACTIVE_RE.search(raw):
                return None
            cnt = raw.count("<position>")
            name = _clean_name(raw_slug)
            if AGENCY_NAME_RE.search(name) or cnt > 500:
                return None
            return name, "personio", raw_slug, cnt

        if ats == "bamboohr":
            raw = _fetch(f"https://{raw_slug}.bamboohr.com/careers/list", timeout=7.0)
            data = json.loads(raw)
            items = (data.get("result") if isinstance(data, dict) else []) or []
            if not items or not UK_ACTIVE_RE.search(raw):
                return None
            name = _clean_name(raw_slug)
            if AGENCY_NAME_RE.search(name) or len(items) > 400:
                return None
            return name, "bamboohr", raw_slug, len(items)

        if ats == "rippling":
            raw = _fetch(f"https://api.rippling.com/platform/api/ats/v1/board/{raw_slug}/jobs", timeout=7.0)
            items = json.loads(raw)
            if not isinstance(items, list) or not items or not UK_ACTIVE_RE.search(raw):
                return None
            name = _clean_name(raw_slug)
            if AGENCY_NAME_RE.search(name) or len(items) > 400:
                return None
            return name, "rippling", raw_slug, len(items)

        if ats == "recruitee":
            raw = _fetch(f"https://{raw_slug}.recruitee.com/api/offers/", timeout=7.0)
            data = json.loads(raw)
            items = data.get("offers") or []
            if not items or not UK_ACTIVE_RE.search(raw):
                return None
            name = str(items[0].get("company_name") or _clean_name(raw_slug)).strip()
            if AGENCY_NAME_RE.search(name) or len(items) > 400:
                return None
            return name, "recruitee", raw_slug, len(items)

        if ats == "pinpoint":
            raw = _fetch(f"https://{raw_slug}.pinpointhq.com/postings.json", timeout=7.0)
            data = json.loads(raw)
            items = data.get("data") or []
            if not items or not UK_ACTIVE_RE.search(raw):
                return None
            name = _clean_name(raw_slug)
            if AGENCY_NAME_RE.search(name) or len(items) > 400:
                return None
            return name, "pinpoint", raw_slug, len(items)

        if ats == "smartrecruiters":
            raw = _fetch(f"https://api.smartrecruiters.com/v1/companies/{raw_slug}/postings?limit=50", timeout=7.0)
            data = json.loads(raw)
            items = data.get("content") or []
            if not items or not UK_ACTIVE_RE.search(raw):
                return None
            name = str((items[0].get("company") or {}).get("name") or _clean_name(raw_slug)).strip()
            total = int(data.get("totalFound") or len(items))
            if AGENCY_NAME_RE.search(name):
                return None
            return name, "smartrecruiters", raw_slug, total

        if ats == "teamtailor":
            raw = _fetch(f"https://{raw_slug}.teamtailor.com/jobs.rss", timeout=7.0)
            if "<item>" not in raw or not UK_ACTIVE_RE.search(raw):
                return None
            cnt = raw.count("<item>")
            m = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", raw)
            name = m.group(1).split(" - ")[0].strip() if m else _clean_name(raw_slug)
            name = name or _clean_name(raw_slug)
            if AGENCY_NAME_RE.search(name) or cnt > 400:
                return None
            return name, "teamtailor", raw_slug, cnt

        if ats == "lever":
            if slug.startswith("eu:"):
                raw = _fetch(f"https://api.eu.lever.co/v0/postings/{raw_slug}?mode=json", timeout=7.0)
            else:
                raw = _fetch(f"https://api.lever.co/v0/postings/{raw_slug}?mode=json", timeout=7.0)
            items = json.loads(raw)
            if not isinstance(items, list) or not items or not UK_ACTIVE_RE.search(raw):
                return None
            name = _clean_name(raw_slug)
            if AGENCY_NAME_RE.search(name) or len(items) > 500:
                return None
            return name, "lever", slug, len(items)
    except Exception:
        return None
    return None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ats", required=True, choices=list(ATS_SPECS.keys()))
    parser.add_argument("--offsets", type=int, default=2, help="Number of Brave pages per query (default 2 = 40 results/query)")
    args = parser.parse_args()

    ats = args.ats
    spec = ATS_SPECS[ats]
    api_key = _load_dotenv_key("BRAVE_SEARCH_API_KEY")
    if not api_key:
        print("ERROR: BRAVE_SEARCH_API_KEY not found")
        sys.exit(1)

    boards_path = Path("config/boards.yaml")
    raw_yaml = yaml.safe_load(boards_path.read_text(encoding="utf-8")) or {}
    existing_boards: list[dict] = raw_yaml.get("boards", [])
    existing_keys = {(b["ats"].strip().lower(), b["slug"].strip().lower()) for b in existing_boards}
    before_count = sum(1 for b in existing_boards if b["ats"] == ats)

    print(f"=== Deep Harvest: {ats} (currently {before_count} boards) ===")
    candidates: set[str] = set()

    # 1. Multi-offset Brave Search
    pat: re.Pattern[str] = spec["pattern"]
    call_idx = 0
    for q in spec["queries"]:
        for off in range(args.offsets):
            if call_idx > 0:
                time.sleep(1.1)
            call_idx += 1
            params = urlencode({"q": q, "count": 20, "offset": off, "country": "GB"})
            req = Request(
                f"https://api.search.brave.com/res/v1/web/search?{params}",
                headers={"Accept": "application/json", "X-Subscription-Token": api_key},
            )
            try:
                with urlopen(req, timeout=12.0) as r:  # noqa: S310
                    data = json.loads(r.read().decode("utf-8", errors="ignore"))
                results = (data.get("web") or {}).get("results") or []
                if not results:
                    break
                for item in results:
                    u = str(item.get("url", ""))
                    m = pat.search(u)
                    if not m:
                        continue
                    if ats == "lever":
                        is_eu = bool(m.group(1))
                        s = m.group(2).strip()
                        slug = f"eu:{s}" if is_eu else s
                    else:
                        slug = m.group(1).strip()
                    if slug and slug.lower() not in BAD_SLUGS:
                        candidates.add(slug)
            except Exception as exc:
                print(f"  [WARN] Brave failed ({q[:38]}... off={off}): {exc}")
                break

    print(f"[Brave] {call_idx} calls -> {len(candidates)} unique raw slugs.")

    # 2. crt.sh CT logs if configured
    if spec["crtsh"]:
        ct_slugs = _query_crtsh(spec["crtsh"], limit=450)
        print(f"[crt.sh] {len(ct_slugs)} slugs from {spec['crtsh']}.")
        candidates |= ct_slugs

    to_verify = [s for s in sorted(candidates) if (ats, s.lower()) not in existing_keys]
    print(f"Verifying {len(to_verify)} new {ats} slugs (UK/EMEA-active gated, 48 workers)...")

    verified: list[tuple[str, str, str, int]] = []
    with ThreadPoolExecutor(max_workers=48) as pool:
        futs = {pool.submit(verify_one, ats, s): s for s in to_verify}
        for fut in as_completed(futs):
            res = fut.result()
            if res is None:
                continue
            name, real_ats, real_slug, cnt = res
            key = (real_ats.lower(), real_slug.lower())
            if key in existing_keys:
                continue
            existing_keys.add(key)
            verified.append(res)
            print(f"  [OK] {name} -> {real_ats}:{real_slug} ({cnt} roles)")

    verified.sort(key=lambda x: x[0].lower())
    print(f"\n[{ats}] Deep harvest complete: {before_count} -> {before_count + len(verified)} (+{len(verified)} verified UK/EMEA boards).")
    if not verified:
        return

    new_total = len(existing_boards) + len(verified)
    text = boards_path.read_text(encoding="utf-8").rstrip()
    text = re.sub(
        r"\(\d+ VERIFIED PUBLIC ENDPOINTS",
        f"({new_total} VERIFIED PUBLIC ENDPOINTS",
        text,
        count=1,
    )
    text += f"\n\n  # --- Deep Single-ATS Harvest: {ats} (+{len(verified)}) ---\n"
    for name, real_ats, real_slug, _ in verified:
        safe_name = name.replace('"', '\\"')
        text += f'  - company: "{safe_name}"\n    ats: {real_ats}\n    slug: "{real_slug}"\n    vertical: ai_startup\n\n'
    boards_path.write_text(text, encoding="utf-8")
    print(f"Merged into {boards_path} (new grand total: {new_total}).")


if __name__ == "__main__":
    main()
