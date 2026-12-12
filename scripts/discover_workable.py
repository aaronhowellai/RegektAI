"""Targeted Workable ATS discovery (Loop 1: UK/EMEA expansion + Loop 2: *AI-ending companies).

Loop 1: Broad UK/London/EMEA Workable sweep via Brave `site:apply.workable.com` queries.
Loop 2: Dedicated `*AI` loop finding Workable boards whose official company name OR slug
        ends in `ai` (any casing, e.g. `*AI`, `*-ai`, `*ai`) via targeted Brave queries.

Uses Workable's public GET widget endpoint (`https://apply.workable.com/api/v1/widget/accounts/{slug}`)
at polite concurrency (6 workers) to avoid 429 rate limits, extracting the exact official
company name and gating on >= 1 active UK/EMEA-Remote role before merging into config/boards.yaml.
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
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from regektai.form_extractor import DEFAULT_USER_AGENT  # noqa: E402

WORKABLE_SLUG_RE = re.compile(r"https?://apply\.workable\.com/([a-zA-Z0-9._-]+)/?", re.IGNORECASE)
BAD_SLUGS = frozenset({"j", "api", "jobs", "careers", "login", "signup", "privacy", "terms", "static", "assets"})

UK_ACTIVE_RE = re.compile(
    r"\b(?:london|united kingdom|uk|england|bristol|cambridge|oxford|manchester|edinburgh|birmingham|leeds|glasgow|gb|gbr|emea|europe\s*remote|remote\s*\(?uk\)?|remote\s*\(?emea\)?)\b",
    re.IGNORECASE,
)

# Loop 1: Broad UK/EMEA Workable engineering queries
LOOP1_BRAVE_QUERIES: tuple[str, ...] = (
    'site:apply.workable.com "London" "Software Engineer"',
    'site:apply.workable.com "London" "Full Stack Engineer"',
    'site:apply.workable.com "London" "Product Engineer"',
    'site:apply.workable.com "London" "Backend Engineer" "Python"',
    'site:apply.workable.com "London" "TypeScript" "React"',
    'site:apply.workable.com "United Kingdom" "Remote" "Software Engineer"',
    'site:apply.workable.com "Bristol" OR "Cambridge" "Software Engineer"',
    'site:apply.workable.com "London" "Junior" "Engineer"',
)

# Loop 2: Dedicated *AI-ending company queries on Workable
LOOP2_AI_BRAVE_QUERIES: tuple[str, ...] = (
    'site:apply.workable.com "AI" "London" "Engineer"',
    'site:apply.workable.com "AI" "United Kingdom" "Engineer"',
    'site:apply.workable.com "AI" "Remote" "Python"',
    'site:apply.workable.com "AI" "Remote" "TypeScript"',
    'site:apply.workable.com "AI" "London" "Product" OR "Machine Learning"',
    'site:apply.workable.com "AI" "EMEA" "Engineer"',
    'site:apply.workable.com "AI" "London" "Developer" OR "Full Stack"',
    'site:apply.workable.com "AI" "UK" "Software"',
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


def _brave_extract_workable_slugs(queries: tuple[str, ...], api_key: str, label: str) -> set[str]:
    slugs: set[str] = set()
    for i, q in enumerate(queries):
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
            for item in (data.get("web") or {}).get("results") or []:
                url = str(item.get("url", ""))
                m = WORKABLE_SLUG_RE.search(url)
                if m:
                    s = m.group(1).strip().lower()
                    if s and s not in BAD_SLUGS and len(s) >= 2:
                        slugs.add(s)
        except Exception as exc:
            print(f"  [WARN {label}] Brave query failed ({q[:42]}...): {exc}")
    print(f"[{label}] Brave extracted {len(slugs)} unique Workable slugs.")
    return slugs


def verify_workable_widget(slug: str) -> tuple[str, str, int, bool] | None:
    """Verify slug via Workable v1 widget GET API; return (official_name, slug, job_count, ends_in_ai)."""
    url = f"https://apply.workable.com/api/v1/widget/accounts/{slug}"
    for attempt in range(2):
        time.sleep(0.15)
        req = Request(url, headers={"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json"})
        try:
            with urlopen(req, timeout=8.0) as r:  # noqa: S310
                raw = r.read().decode("utf-8", errors="ignore")
            data = json.loads(raw)
            jobs = data.get("jobs") or []
            if not jobs:
                return None
            if not UK_ACTIVE_RE.search(raw):
                return None
            name = str(data.get("name") or slug.replace("-", " ").title()).strip()
            # Check if official company name (stripped of Ltd/Inc/etc. punctuation) or slug ends with 'ai' (any casing)
            clean_name = re.sub(r"[^a-zA-Z0-9]+$", "", name)
            ends_in_ai = clean_name.lower().endswith("ai") or slug.lower().endswith("ai")
            return name, slug, len(jobs), ends_in_ai
        except HTTPError as exc:
            if exc.code == 429 and attempt == 0:
                time.sleep(2.5)
                continue
            return None
        except Exception:
            return None
    return None


def main() -> None:
    api_key = _load_dotenv_key("BRAVE_SEARCH_API_KEY")
    if not api_key:
        print("ERROR: BRAVE_SEARCH_API_KEY not found in env or .env")
        sys.exit(1)

    boards_path = Path("config/boards.yaml")
    raw_yaml = yaml.safe_load(boards_path.read_text(encoding="utf-8")) or {}
    existing_boards: list[dict] = raw_yaml.get("boards", [])
    existing_workable = {b["slug"].strip().lower() for b in existing_boards if b.get("ats") == "workable"}

    print("=== Loop 1: Broad UK/EMEA Workable Expansion ===")
    l1_slugs = _brave_extract_workable_slugs(LOOP1_BRAVE_QUERIES, api_key, "Loop 1")

    print("\n=== Loop 2: Dedicated *AI-Ending Workable Loop ===")
    time.sleep(1.1)
    l2_slugs = _brave_extract_workable_slugs(LOOP2_AI_BRAVE_QUERIES, api_key, "Loop 2 *AI")

    all_slugs = (l1_slugs | l2_slugs) - existing_workable
    print(f"\nVerifying {len(all_slugs)} unique new Workable slugs via widget API (6 workers, polite pacing)...")

    verified: list[tuple[str, str, int, bool]] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = {pool.submit(verify_workable_widget, s): s for s in sorted(all_slugs)}
        for fut in as_completed(futs):
            res = fut.result()
            if res is not None:
                verified.append(res)
                tag = "[*AI]" if res[3] else "[UK]"
                print(f"  {tag} {res[0]} (workable:{res[1]}) -> {res[2]} open role(s)")

    verified.sort(key=lambda x: (not x[3], x[0].lower()))
    ai_hits = [v for v in verified if v[3]]
    print(f"\nWorkable discovery complete: +{len(verified)} verified UK/EMEA boards ({len(ai_hits)} ending in 'AI').")
    if ai_hits:
        print("Boards ending in 'AI' (case-insensitive):")
        for name, slug, cnt, _ in ai_hits:
            print(f"  - {name} (workable:{slug}, {cnt} roles)")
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
    text += "\n\n  # --- Workable UK/EMEA + *AI-Ending Expansion ---\n"
    for name, slug, _, _ in verified:
        safe_name = name.replace('"', '\\"')
        text += f'  - company: "{safe_name}"\n    ats: workable\n    slug: "{slug}"\n    vertical: ai_startup\n\n'
    boards_path.write_text(text, encoding="utf-8")
    print(f"Merged {len(verified)} Workable boards into {boards_path} (new total: {new_total}).")


if __name__ == "__main__":
    main()
