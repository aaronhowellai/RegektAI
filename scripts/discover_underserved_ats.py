"""Underserved ATS Blitz: expand all 8 underserved ATS connectors in one pass.

Targets:
- Tier 1: bamboohr (2), rippling (3), recruitee (6), personio (1)
- Tier 2: pinpoint (29), teamtailor (35), smartrecruiters (34), lever EU

Uses targeted UK/London/EMEA Brave `site:` queries (paced at 1.1s), then verifies
every unique slug against the EXACT public API endpoint used by crawler.py, enforces
>= 1 active UK/EMEA-Remote role, filters out recruitment agencies/spam aggregators,
and merges clean verified boards into config/boards.yaml.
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

from regektai.form_extractor import DEFAULT_USER_AGENT  # noqa: E402

UK_ACTIVE_RE = re.compile(
    r"\b(?:london|united kingdom|uk|england|bristol|cambridge|oxford|manchester|edinburgh|birmingham|leeds|glasgow|gb|gbr|emea|europe\s*remote|remote\s*\(?uk\)?|remote\s*\(?emea\)?)\b",
    re.IGNORECASE,
)

AGENCY_NAME_RE = re.compile(
    r"\b(?:recruitment|recruiting|staffing|talent\s+solutions|headhunt|manpower|randstad|adecco|hays|robert\s+walters|michael\s+page)\b",
    re.IGNORECASE,
)

BAD_SLUGS = frozenset(
    {"www", "app", "api", "jobs", "careers", "login", "signup", "apply", "static", "assets", "help", "support", "blog"}
)

ATS_QUERIES: list[tuple[str, re.Pattern[str], tuple[str, ...]]] = [
    (
        "bamboohr",
        re.compile(r"https?://([a-zA-Z0-9-]+)\.bamboohr\.com", re.IGNORECASE),
        (
            'site:bamboohr.com/careers "London" "Software Engineer"',
            'site:bamboohr.com/careers "London" "Python" OR "TypeScript"',
            'site:bamboohr.com/careers "United Kingdom" "Engineer"',
            'site:bamboohr.com/careers "AI" "Remote" "Engineer"',
        ),
    ),
    (
        "rippling",
        re.compile(r"https?://ats\.rippling\.com/([a-zA-Z0-9._-]+)", re.IGNORECASE),
        (
            'site:ats.rippling.com "London" "Engineer"',
            'site:ats.rippling.com "United Kingdom" OR "UK" "Engineer"',
            'site:ats.rippling.com "AI" "Python" OR "TypeScript"',
            'site:ats.rippling.com "Remote" "Software Engineer"',
        ),
    ),
    (
        "recruitee",
        re.compile(r"https?://([a-zA-Z0-9-]+)\.recruitee\.com", re.IGNORECASE),
        (
            'site:recruitee.com "London" "Software Engineer"',
            'site:recruitee.com "London" "Python" OR "TypeScript"',
            'site:recruitee.com "United Kingdom" "Engineer"',
            'site:recruitee.com "AI" "Remote" "Engineer"',
        ),
    ),
    (
        "personio",
        re.compile(r"https?://([a-zA-Z0-9-]+)\.jobs\.personio\.(?:de|com)", re.IGNORECASE),
        (
            'site:jobs.personio.de "London" "Engineer"',
            'site:jobs.personio.de "UK" OR "United Kingdom" "Software Engineer"',
            'site:jobs.personio.de "Remote" "Python" OR "TypeScript"',
            'site:jobs.personio.com "London" "Engineer"',
        ),
    ),
    (
        "pinpoint",
        re.compile(r"https?://([a-zA-Z0-9-]+)\.pinpointhq\.com", re.IGNORECASE),
        (
            'site:pinpointhq.com "London" "Software Engineer"',
            'site:pinpointhq.com "London" "AI" OR "Product Engineer"',
            'site:pinpointhq.com "London" "Python" OR "TypeScript"',
            'site:pinpointhq.com "United Kingdom" "Full Stack" OR "Backend"',
        ),
    ),
    (
        "teamtailor",
        re.compile(r"https?://([a-zA-Z0-9-]+)\.teamtailor\.com", re.IGNORECASE),
        (
            'site:teamtailor.com "London" "AI" OR "Product Engineer"',
            'site:teamtailor.com "London" "Full Stack" OR "TypeScript"',
            'site:teamtailor.com "London" "Python" "Engineer"',
            'site:teamtailor.com "United Kingdom" "Remote" "Software Engineer"',
        ),
    ),
    (
        "smartrecruiters",
        re.compile(r"https?://jobs\.smartrecruiters\.com/([a-zA-Z0-9._-]+)", re.IGNORECASE),
        (
            'site:jobs.smartrecruiters.com "London" "Software Engineer"',
            'site:jobs.smartrecruiters.com "London" "AI Engineer" OR "Python"',
            'site:jobs.smartrecruiters.com "London" "Full Stack" OR "TypeScript"',
            'site:jobs.smartrecruiters.com "Bristol" OR "Cambridge" "Software Engineer"',
        ),
    ),
    (
        "lever_eu",
        re.compile(r"https?://jobs\.eu\.lever\.co/([a-zA-Z0-9._-]+)", re.IGNORECASE),
        (
            'site:jobs.eu.lever.co "London" "Software Engineer"',
            'site:jobs.eu.lever.co "London" "AI" OR "Product Engineer"',
            'site:jobs.eu.lever.co "London" "Python" OR "TypeScript"',
            'site:jobs.eu.lever.co "United Kingdom" "Remote" "Engineer"',
        ),
    ),
]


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
    name = slug.replace("-", " ").replace("_", " ").strip().title()
    return re.sub(r"\bAi$", "AI", name)


def verify_board(ats_kind: str, slug: str) -> tuple[str, str, str, int] | None:
    slug = slug.strip().rstrip("/")
    if not slug or slug.lower() in BAD_SLUGS or len(slug) < 2 or len(slug) > 55:
        return None
    try:
        if ats_kind == "bamboohr":
            raw = _fetch(f"https://{slug}.bamboohr.com/careers/list", timeout=7.0)
            data = json.loads(raw)
            items = (data.get("result") if isinstance(data, dict) else []) or []
            if not items or not UK_ACTIVE_RE.search(raw):
                return None
            name = _clean_name(slug)
            if AGENCY_NAME_RE.search(name):
                return None
            return name, "bamboohr", slug, len(items)

        if ats_kind == "rippling":
            raw = _fetch(f"https://api.rippling.com/platform/api/ats/v1/board/{slug}/jobs", timeout=7.0)
            items = json.loads(raw)
            if not isinstance(items, list) or not items or not UK_ACTIVE_RE.search(raw):
                return None
            name = _clean_name(slug)
            if AGENCY_NAME_RE.search(name):
                return None
            return name, "rippling", slug, len(items)

        if ats_kind == "recruitee":
            raw = _fetch(f"https://{slug}.recruitee.com/api/offers/", timeout=7.0)
            data = json.loads(raw)
            items = data.get("offers") or []
            if not items or not UK_ACTIVE_RE.search(raw):
                return None
            name = str(items[0].get("company_name") or _clean_name(slug)).strip()
            if AGENCY_NAME_RE.search(name):
                return None
            return name, "recruitee", slug, len(items)

        if ats_kind == "personio":
            raw = _fetch(f"https://{slug}.jobs.personio.de/xml", timeout=7.0)
            if "<position>" not in raw or not UK_ACTIVE_RE.search(raw):
                return None
            cnt = raw.count("<position>")
            name = _clean_name(slug)
            if AGENCY_NAME_RE.search(name):
                return None
            return name, "personio", slug, cnt

        if ats_kind == "pinpoint":
            raw = _fetch(f"https://{slug}.pinpointhq.com/postings.json", timeout=7.0)
            data = json.loads(raw)
            items = data.get("data") or []
            if not items or not UK_ACTIVE_RE.search(raw):
                return None
            name = _clean_name(slug)
            if AGENCY_NAME_RE.search(name):
                return None
            return name, "pinpoint", slug, len(items)

        if ats_kind == "teamtailor":
            raw = _fetch(f"https://{slug}.teamtailor.com/jobs.rss", timeout=7.0)
            if "<item>" not in raw or not UK_ACTIVE_RE.search(raw):
                return None
            cnt = raw.count("<item>")
            m = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", raw)
            name = m.group(1).split(" - ")[0].strip() if m else _clean_name(slug)
            name = name or _clean_name(slug)
            if AGENCY_NAME_RE.search(name) or cnt > 500:
                return None
            return name, "teamtailor", slug, cnt

        if ats_kind == "smartrecruiters":
            raw = _fetch(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=50", timeout=7.0)
            data = json.loads(raw)
            items = data.get("content") or []
            if not items or not UK_ACTIVE_RE.search(raw):
                return None
            name = str((items[0].get("company") or {}).get("name") or _clean_name(slug)).strip()
            if AGENCY_NAME_RE.search(name):
                return None
            return name, "smartrecruiters", slug, int(data.get("totalFound") or len(items))

        if ats_kind == "lever_eu":
            raw = _fetch(f"https://api.eu.lever.co/v0/postings/{slug}?mode=json", timeout=7.0)
            items = json.loads(raw)
            if not isinstance(items, list) or not items or not UK_ACTIVE_RE.search(raw):
                return None
            name = _clean_name(slug)
            if AGENCY_NAME_RE.search(name):
                return None
            return name, "lever", f"eu:{slug}", len(items)
    except Exception:
        return None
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

    candidates: set[tuple[str, str]] = set()
    q_idx = 0
    for ats_kind, pat, queries in ATS_QUERIES:
        ats_hits: set[str] = set()
        for q in queries:
            if q_idx > 0:
                time.sleep(1.1)
            q_idx += 1
            params = urlencode({"q": q, "count": 20, "country": "GB"})
            req = Request(
                f"https://api.search.brave.com/res/v1/web/search?{params}",
                headers={"Accept": "application/json", "X-Subscription-Token": api_key},
            )
            try:
                with urlopen(req, timeout=12.0) as r:  # noqa: S310
                    data = json.loads(r.read().decode("utf-8", errors="ignore"))
                for item in (data.get("web") or {}).get("results") or []:
                    u = str(item.get("url", ""))
                    m = pat.search(u)
                    if m:
                        s = m.group(1).strip()
                        if s and s.lower() not in BAD_SLUGS:
                            ats_hits.add(s)
                            candidates.add((ats_kind, s))
            except Exception as exc:
                print(f"  [WARN {ats_kind}] query failed: {exc}")
        print(f"[{ats_kind:15s}] Brave extracted {len(ats_hits)} raw slugs.")

    to_verify: list[tuple[str, str]] = []
    for ats_kind, slug in candidates:
        norm_ats = "lever" if ats_kind == "lever_eu" else ats_kind
        norm_slug = f"eu:{slug}".lower() if ats_kind == "lever_eu" else slug.lower()
        if (norm_ats, norm_slug) not in existing_keys:
            to_verify.append((ats_kind, slug))

    print(f"\nVerifying {len(to_verify)} unique new slugs across 8 underserved ATS platforms (48 workers)...")
    verified: list[tuple[str, str, str, int]] = []
    with ThreadPoolExecutor(max_workers=48) as pool:
        futs = {pool.submit(verify_board, a, s): (a, s) for a, s in to_verify}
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

    verified.sort(key=lambda x: (x[1], x[0].lower()))
    by_ats: dict[str, int] = {}
    for _, a, _, _ in verified:
        by_ats[a] = by_ats.get(a, 0) + 1
    print(f"\nUnderserved ATS Blitz complete: +{len(verified)} verified UK/EMEA boards -> {by_ats}")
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
    text += "\n\n  # --- Underserved ATS Blitz (BambooHR, Rippling, Recruitee, Personio, Pinpoint, Teamtailor, SmartRecruiters, Lever EU) ---\n"
    for name, ats, slug, _ in verified:
        safe_name = name.replace('"', '\\"')
        text += f'  - company: "{safe_name}"\n    ats: {ats}\n    slug: "{slug}"\n    vertical: ai_startup\n\n'
    boards_path.write_text(text, encoding="utf-8")
    print(f"Merged {len(verified)} boards into {boards_path} (new total: {new_total}).")


if __name__ == "__main__":
    main()
