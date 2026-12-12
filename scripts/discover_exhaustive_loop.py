"""Exhaustive multi-wave ATS harvester: loops across fresh query waves until each ATS hits 0 new boards.

Targets all 10 high-yield multi-board ATS platforms:
  ashby, greenhouse, lever (US+EU), workable, smartrecruiters,
  teamtailor, pinpoint, personio, rippling, recruitee

Each wave uses distinct orthogonal query angles (UK regional hubs, stack/role slices,
industry verticals, GBP/salary/funding signals) + deeper pagination offsets.
Any ATS that yields 0 new verified UK/EMEA boards in a wave is retired (saturated),
and the loop terminates automatically once all platforms reach 0 (or Brave quota is hit).
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from regektai.form_extractor import DEFAULT_USER_AGENT  # noqa: E402

UK_ACTIVE_RE = re.compile(
    r"\b(?:london|united kingdom|uk|england|bristol|cambridge|oxford|manchester|edinburgh|birmingham|leeds|glasgow|gb|gbr|emea|europe\s*remote|remote\s*\(?uk\)?|remote\s*\(?emea\)?)\b",
    re.IGNORECASE,
)

NOISE_NAME_RE = re.compile(
    r"\b(?:recruitment|recruiting|staffing|talent\s+solutions|headhunt|manpower|randstad|adecco|hays|robert\s+walters|michael\s+page|placements|cleaning|jobboard|hospitality|hotel|restaurant|pizza|tutors|freelance|outsourcing|offshore|upwork|humanity|college|university\s+of|council|nhs\s+trust)\b",
    re.IGNORECASE,
)

BAD_SLUGS = frozenset(
    {
        "www", "app", "api", "jobs", "careers", "login", "signup", "apply",
        "static", "assets", "help", "support", "blog", "resources", "j", "v0", "v1",
        "embed", "privacy", "terms", "toloka-ai", "pavago", "huzzle", "weekday-1",
        "two95-international-inc-3", "bask-health-1", "digital-368", "lafosse",
        "jobsforhumanity", "bullhornconsultantspvtltd", "liftedanupworkcompany",
        "thelalitlondon", "thelanghamlondon1", "staffworxlimited", "pizzapilgrims",
        "tm-gs", "worksterjobs", "recruitgo", "allshoretalent", "bathcollege",
        "bluestorm", "winid", "markitplacements", "jobboard",
    }
)

ATS_META: dict[str, tuple[str, re.Pattern[str]]] = {
    "ashby": ("site:jobs.ashbyhq.com", re.compile(r"https?://jobs\.ashbyhq\.com/([a-zA-Z0-9._-]+)", re.IGNORECASE)),
    "greenhouse": ("site:job-boards.greenhouse.io", re.compile(r"https?://(?:job-boards|boards)\.greenhouse\.io/([a-zA-Z0-9._-]+)", re.IGNORECASE)),
    "lever": ("site:jobs.eu.lever.co", re.compile(r"https?://jobs\.(eu\.)?lever\.co/([a-zA-Z0-9._-]+)", re.IGNORECASE)),
    "workable": ("site:apply.workable.com", re.compile(r"https?://apply\.workable\.com/([a-zA-Z0-9._-]+)", re.IGNORECASE)),
    "smartrecruiters": ("site:jobs.smartrecruiters.com", re.compile(r"https?://jobs\.smartrecruiters\.com/([a-zA-Z0-9._-]+)", re.IGNORECASE)),
    "teamtailor": ("site:teamtailor.com", re.compile(r"https?://([a-zA-Z0-9-]+)\.teamtailor\.com", re.IGNORECASE)),
    "pinpoint": ("site:pinpointhq.com", re.compile(r"https?://([a-zA-Z0-9-]+)\.pinpointhq\.com", re.IGNORECASE)),
    "personio": ("site:jobs.personio.de", re.compile(r"https?://([a-zA-Z0-9-]+)\.jobs\.personio\.(?:de|com)", re.IGNORECASE)),
    "rippling": ("site:ats.rippling.com", re.compile(r"https?://ats\.rippling\.com/([a-zA-Z0-9._-]+)", re.IGNORECASE)),
    "recruitee": ("site:recruitee.com", re.compile(r"https?://([a-zA-Z0-9-]+)\.recruitee\.com", re.IGNORECASE)),
}

# Orthogonal query waves so every pass mines fresh results rather than repeating Wave 1
WAVES: list[tuple[str, list[tuple[str, int]]]] = [
    (
        "Wave 1: UK Regional Hubs & Stack Angles",
        [
            ('"London" ("LLM" OR "GenAI" OR "Agent" OR "FastAPI")', 0),
            ('"London" ("Next.js" OR "Node.js" OR "React") "Engineer"', 0),
            ('"Manchester" OR "Edinburgh" OR "Oxford" OR "Cambridge" "Software Engineer"', 0),
            ('"London" ("Platform Engineer" OR "DevOps" OR "Cloud Engineer" OR "SRE")', 0),
            ('"London" ("Founding Engineer" OR "Forward Deployed" OR "Integration Engineer")', 0),
        ],
    ),
    (
        "Wave 2: UK Industry Verticals & GBP Compensation",
        [
            ('"London" ("Fintech" OR "Payments" OR "Banking") "Engineer"', 0),
            ('"London" ("Healthtech" OR "Biotech" OR "Climate" OR "Robotics") "Engineer"', 0),
            ('"London" ("Cybersecurity" OR "DevTools" OR "LegalTech" OR "PropTech") "Engineer"', 0),
            ('"£" ("Software Engineer" OR "AI Engineer" OR "Full Stack") "London"', 0),
            ('"UK" "Remote" ("Python" OR "TypeScript" OR "Golang") "Engineer"', 1),
        ],
    ),
    (
        "Wave 3: Deep Pagination & Startup Signals",
        [
            ('"London" "Software Engineer"', 2),
            ('"London" "AI" "Engineer"', 2),
            ('"London" ("Series A" OR "Series B" OR "Seed" OR "Equity") "Engineer"', 0),
            ('"EMEA" "Remote" ("Software Engineer" OR "Product Engineer")', 1),
            ('"Hybrid" "London" ("Python" OR "TypeScript") "Engineer"', 0),
        ],
    ),
    (
        "Wave 4: Long-Tail Deep Pagination",
        [
            ('"London" "Software Engineer"', 3),
            ('"United Kingdom" "Software Engineer"', 2),
            ('"London" "Backend Engineer" OR "Frontend Engineer"', 2),
            ('"London" "Data Engineer" OR "ML Engineer"', 1),
        ],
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


def _fetch(url: str, timeout: float = 7.0) -> str:
    req = Request(url, headers={"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json, application/xml, text/xml, */*"})
    with urlopen(req, timeout=timeout) as r:  # noqa: S310
        return r.read().decode("utf-8", errors="replace")


def _clean_name(slug: str) -> str:
    s = slug.split(":", 1)[1] if slug.startswith("eu:") else slug
    name = s.replace("-", " ").replace("_", " ").strip().title()
    return re.sub(r"\bAi$", "AI", name)


def verify_board(ats: str, slug: str) -> tuple[str, str, str, int] | None:
    slug = slug.strip().rstrip("/")
    raw_slug = slug.split(":", 1)[1] if slug.startswith("eu:") else slug
    if not raw_slug or raw_slug.lower() in BAD_SLUGS or len(raw_slug) < 2 or len(raw_slug) > 55:
        return None
    try:
        if ats == "ashby":
            raw = _fetch(f"https://api.ashbyhq.com/posting-api/job-board/{raw_slug}")
            data = json.loads(raw)
            jobs = data.get("jobs") or []
            if not jobs or not UK_ACTIVE_RE.search(raw):
                return None
            name = str(data.get("organizationName") or _clean_name(raw_slug)).strip()
            if NOISE_NAME_RE.search(name) or len(jobs) > 400:
                return None
            return name, "ashby", raw_slug, len(jobs)

        if ats == "greenhouse":
            raw = _fetch(f"https://boards-api.greenhouse.io/v1/boards/{raw_slug}/jobs")
            data = json.loads(raw)
            jobs = data.get("jobs") or []
            if not jobs or not UK_ACTIVE_RE.search(raw):
                return None
            name = _clean_name(raw_slug)
            if NOISE_NAME_RE.search(name) or len(jobs) > 500:
                return None
            return name, "greenhouse", raw_slug, len(jobs)

        if ats == "lever":
            url = (
                f"https://api.eu.lever.co/v0/postings/{raw_slug}?mode=json"
                if slug.startswith("eu:")
                else f"https://api.lever.co/v0/postings/{raw_slug}?mode=json"
            )
            raw = _fetch(url)
            jobs = json.loads(raw)
            if not isinstance(jobs, list) or not jobs or not UK_ACTIVE_RE.search(raw):
                return None
            name = _clean_name(raw_slug)
            if NOISE_NAME_RE.search(name) or len(jobs) > 450:
                return None
            return name, "lever", slug, len(jobs)

        if ats == "workable":
            time.sleep(0.15)
            raw = _fetch(f"https://apply.workable.com/api/v1/widget/accounts/{raw_slug}")
            data = json.loads(raw)
            jobs = data.get("jobs") or []
            if not jobs or not UK_ACTIVE_RE.search(raw) or len(jobs) > 250:
                return None
            name = str(data.get("name") or _clean_name(raw_slug)).strip()
            if NOISE_NAME_RE.search(name):
                return None
            return name, "workable", raw_slug, len(jobs)

        if ats == "smartrecruiters":
            raw = _fetch(f"https://api.smartrecruiters.com/v1/companies/{raw_slug}/postings?limit=50")
            data = json.loads(raw)
            items = data.get("content") or []
            total = int(data.get("totalFound") or len(items))
            if not items or not UK_ACTIVE_RE.search(raw) or total > 500:
                return None
            name = str((items[0].get("company") or {}).get("name") or _clean_name(raw_slug)).strip()
            if NOISE_NAME_RE.search(name):
                return None
            return name, "smartrecruiters", raw_slug, total

        if ats == "teamtailor":
            raw = _fetch(f"https://{raw_slug}.teamtailor.com/jobs.rss")
            if "<item>" not in raw or not UK_ACTIVE_RE.search(raw):
                return None
            cnt = raw.count("<item>")
            m = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", raw)
            name = (m.group(1).split(" - ")[0].strip() if m else "") or _clean_name(raw_slug)
            if NOISE_NAME_RE.search(name) or cnt > 300:
                return None
            return name, "teamtailor", raw_slug, cnt

        if ats == "pinpoint":
            raw = _fetch(f"https://{raw_slug}.pinpointhq.com/postings.json")
            data = json.loads(raw)
            items = data.get("data") or []
            if not items or not UK_ACTIVE_RE.search(raw) or len(items) > 350:
                return None
            name = _clean_name(raw_slug)
            if NOISE_NAME_RE.search(name):
                return None
            return name, "pinpoint", raw_slug, len(items)

        if ats == "personio":
            raw = _fetch(f"https://{raw_slug}.jobs.personio.de/xml")
            if "<position>" not in raw or not UK_ACTIVE_RE.search(raw):
                return None
            cnt = raw.count("<position>")
            name = _clean_name(raw_slug)
            if NOISE_NAME_RE.search(name) or cnt > 350:
                return None
            return name, "personio", raw_slug, cnt

        if ats == "rippling":
            raw = _fetch(f"https://api.rippling.com/platform/api/ats/v1/board/{raw_slug}/jobs")
            items = json.loads(raw)
            if not isinstance(items, list) or not items or not UK_ACTIVE_RE.search(raw) or len(items) > 350:
                return None
            name = _clean_name(raw_slug)
            if NOISE_NAME_RE.search(name):
                return None
            return name, "rippling", raw_slug, len(items)

        if ats == "recruitee":
            raw = _fetch(f"https://{raw_slug}.recruitee.com/api/offers/")
            data = json.loads(raw)
            items = data.get("offers") or []
            if not items or not UK_ACTIVE_RE.search(raw) or len(items) > 350:
                return None
            name = str(items[0].get("company_name") or _clean_name(raw_slug)).strip()
            if NOISE_NAME_RE.search(name):
                return None
            return name, "recruitee", raw_slug, len(items)
    except Exception:
        return None
    return None


def _append_boards(boards_path: Path, verified: list[tuple[str, str, str, int]], wave_label: str) -> int:
    text = boards_path.read_text(encoding="utf-8").rstrip()
    text += f"\n\n  # --- Exhaustive Loop ({wave_label}: +{len(verified)}) ---\n"
    for name, ats, slug, _ in verified:
        safe_name = name.replace('"', '\\"')
        text += f'  - company: "{safe_name}"\n    ats: {ats}\n    slug: "{slug}"\n    vertical: ai_startup\n\n'
    data = yaml.safe_load(text) or {}
    new_total = len(data.get("boards", []))
    text = re.sub(r"\(\d+ VERIFIED PUBLIC ENDPOINTS", f"({new_total} VERIFIED PUBLIC ENDPOINTS", text, count=1)
    boards_path.write_text(text, encoding="utf-8")
    return new_total


def main() -> None:
    api_key = _load_dotenv_key("BRAVE_SEARCH_API_KEY")
    if not api_key:
        print("ERROR: BRAVE_SEARCH_API_KEY not found")
        sys.exit(1)

    boards_path = Path("config/boards.yaml")
    raw_yaml = yaml.safe_load(boards_path.read_text(encoding="utf-8")) or {}
    existing_boards: list[dict] = raw_yaml.get("boards", [])
    existing_keys = {(b["ats"].strip().lower(), b["slug"].strip().lower()) for b in existing_boards}
    start_total = len(existing_boards)

    active_ats: list[str] = list(ATS_META.keys())
    grand_added = 0
    quota_exhausted = False

    print(f"Starting Exhaustive Multi-Wave Blitz from {start_total} boards across {len(active_ats)} ATS platforms...")

    for wave_idx, (wave_name, wave_queries) in enumerate(WAVES, start=1):
        if not active_ats or quota_exhausted:
            break
        print(f"\n================ {wave_name} (active ATS: {len(active_ats)}) ================")
        wave_candidates: dict[str, set[str]] = {a: set() for a in active_ats}

        for ats in active_ats:
            site_op, pat = ATS_META[ats]
            for q_suffix, off in wave_queries:
                time.sleep(1.05)
                q = f"{site_op} {q_suffix}"
                params = urlencode({"q": q, "count": 20, "offset": off, "country": "GB"})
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
                        if not m:
                            continue
                        if ats == "lever":
                            is_eu = bool(m.group(1))
                            s = m.group(2).strip()
                            slug = f"eu:{s}" if is_eu else s
                        else:
                            slug = m.group(1).strip()
                        if slug and slug.lower() not in BAD_SLUGS and (ats, slug.lower()) not in existing_keys:
                            wave_candidates[ats].add(slug)
                except HTTPError as exc:
                    if exc.code in (402, 429):
                        print(f"  [STOP] Brave API returned HTTP {exc.code}; pausing gracefully after verifying collected slugs.")
                        quota_exhausted = True
                        break
                except Exception:
                    continue
            if quota_exhausted:
                break

        # Verify all collected candidates for this wave (Workable politely at 6 workers, others at 48)
        wave_verified: list[tuple[str, str, str, int]] = []
        per_ats_added: Counter[str] = Counter()

        for ats in active_ats:
            cands = sorted(wave_candidates[ats])
            if not cands:
                continue
            workers = 6 if ats == "workable" else 48
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = {pool.submit(verify_board, ats, s): s for s in cands}
                for fut in as_completed(futs):
                    res = fut.result()
                    if res is None:
                        continue
                    name, real_ats, real_slug, cnt = res
                    key = (real_ats.lower(), real_slug.lower())
                    if key in existing_keys:
                        continue
                    existing_keys.add(key)
                    wave_verified.append(res)
                    per_ats_added[real_ats] += 1

        wave_verified.sort(key=lambda x: (x[1], x[0].lower()))
        if wave_verified:
            new_total = _append_boards(boards_path, wave_verified, f"Wave {wave_idx}")
            grand_added += len(wave_verified)
            print(f"[{wave_name}] +{len(wave_verified)} verified UK/EMEA boards -> {dict(per_ats_added)} (grand total: {new_total})")
        else:
            print(f"[{wave_name}] +0 new boards across all active ATS platforms. Saturation reached!")
            break

        # Retire any ATS that yielded 0 in this wave (true saturation stop per ATS)
        next_active = [a for a in active_ats if per_ats_added[a] > 0]
        retired = [a for a in active_ats if per_ats_added[a] == 0]
        if retired:
            print(f"  Retired (0 new): {retired}")
        active_ats = next_active

    final_data = yaml.safe_load(boards_path.read_text(encoding="utf-8")) or {}
    final_boards = final_data.get("boards", [])
    print(f"\n=== Exhaustive Multi-Wave Blitz Complete ===")
    print(f"Added: +{grand_added} verified UK/EMEA boards ({start_total} -> {len(final_boards)})")
    print("Breakdown:", dict(Counter(b["ats"] for b in final_boards).most_common()))


if __name__ == "__main__":
    main()
