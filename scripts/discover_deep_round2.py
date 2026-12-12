"""Deep Round 2 Discovery — Phase A (Vectors 1, 2, and 3).

Vector 1: Hosted VC Job Boards (Getro / Consider / Next.js JSON) across ~25 UK/EU/US VCs.
Vector 2: Certificate Transparency (crt.sh) subdomain enumeration for Pinpoint, Teamtailor,
          and Recruitee, strictly gated to boards with >= 1 active UK/EMEA-Remote role.
Vector 3: Smarter probing (careers.<domain>, jobs.<domain>, homepage footer) on our
          1,200+ UK/EU VC portfolio domains to recover missed ATS links.

Every discovered board is live-API verified AND checked for active UK/EMEA-Remote roles
before being merged into config/boards.yaml (zero 404s, zero duplicates).
"""

from __future__ import annotations

import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from discover_sitemap_startups import (  # noqa: E402
    ATS_LINK_PATTERNS,
    BAD_ATS_SLUGS,
    _clean_domain,
    _fetch,
    _label_from_domain,
    gather_candidate_domains,
)
from regektai.form_extractor import DEFAULT_USER_AGENT  # noqa: E402

VC_JOB_BOARDS: tuple[str, ...] = (
    "https://jobs.seedcamp.com/jobs",
    "https://jobs.balderton.com/jobs",
    "https://jobs.indexventures.com/jobs",
    "https://jobs.atomico.com/jobs",
    "https://jobs.northzone.com/jobs",
    "https://jobs.creandum.com/jobs",
    "https://jobs.pointnine.com/jobs",
    "https://jobs.localglobe.vc/jobs",
    "https://jobs.dawn.vc/jobs",
    "https://jobs.airstreet.com/jobs",
    "https://jobs.accel.com/jobs",
    "https://jobs.sequoiacap.com/jobs",
    "https://jobs.techstars.com/jobs",
    "https://jobs.octopusventures.com/jobs",
    "https://jobs.conceptventures.vc/jobs",
    "https://jobs.hoxtonventures.com/jobs",
    "https://jobs.firstminute.capital/jobs",
    "https://jobs.episode1.com/jobs",
    "https://jobs.mmc.vc/jobs",
    "https://jobs.notion.vc/jobs",
    "https://jobs.albion.vc/jobs",
    "https://jobs.playfair.vc/jobs",
    "https://jobs.speedinvest.com/jobs",
    "https://jobs.cherry.vc/jobs",
    "https://jobs.generalcatalyst.com/jobs",
)

UK_ACTIVE_RE = re.compile(
    r"\b(?:london|united kingdom|uk|england|bristol|cambridge|oxford|manchester|edinburgh|birmingham|leeds|glasgow|gb|gbr|emea|europe\s*remote|remote\s*\(?uk\)?|remote\s*\(?emea\)?)\b",
    re.IGNORECASE,
)


def _has_uk_role(blob: str) -> bool:
    return bool(UK_ACTIVE_RE.search(blob))


def _verify_ats_uk_active(ats: str, slug: str, *, require_uk: bool = True) -> tuple[str, str, str] | None:
    """Verify live ATS API and (optionally) confirm >= 1 UK/EMEA-Remote role."""
    slug = slug.strip().rstrip("/")
    if not slug or slug.lower() in BAD_ATS_SLUGS or len(slug) < 2 or len(slug) > 55:
        return None
    try:
        if ats == "ashby":
            raw = _fetch(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", timeout=6.0)
            data = json.loads(raw)
            jobs = data.get("jobs") or []
            if not jobs:
                return None
            if require_uk and not _has_uk_role(raw):
                return None
            name = str(data.get("organizationName") or _label_from_domain(slug)).strip()
            return name, "ashby", slug
        if ats == "greenhouse":
            raw = _fetch(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", timeout=6.0)
            data = json.loads(raw)
            jobs = data.get("jobs") or []
            if not jobs:
                return None
            if require_uk and not _has_uk_role(raw):
                return None
            return _label_from_domain(slug), "greenhouse", slug
        if ats == "lever_eu":
            raw = _fetch(f"https://api.eu.lever.co/v0/postings/{slug}?mode=json", timeout=6.0)
            jobs = json.loads(raw)
            if not isinstance(jobs, list) or not jobs:
                return None
            if require_uk and not _has_uk_role(raw):
                return None
            return _label_from_domain(slug), "lever", f"eu:{slug}"
        if ats == "lever":
            raw = _fetch(f"https://api.lever.co/v0/postings/{slug}?mode=json", timeout=6.0)
            jobs = json.loads(raw)
            if not isinstance(jobs, list) or not jobs:
                return None
            if require_uk and not _has_uk_role(raw):
                return None
            return _label_from_domain(slug), "lever", slug
        if ats == "pinpoint":
            raw = _fetch(f"https://{slug}.pinpointhq.com/postings.json", timeout=6.0)
            data = json.loads(raw)
            jobs = data.get("data") or []
            if not jobs:
                return None
            if require_uk and not _has_uk_role(raw):
                return None
            return _label_from_domain(slug), "pinpoint", slug
        if ats == "teamtailor":
            raw = _fetch(f"https://{slug}.teamtailor.com/jobs.rss", timeout=6.0)
            if "<item>" not in raw:
                return None
            if require_uk and not _has_uk_role(raw):
                return None
            m = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", raw)
            name = m.group(1).split(" - ")[0].strip() if m else _label_from_domain(slug)
            return name or _label_from_domain(slug), "teamtailor", slug
        if ats == "recruitee":
            raw = _fetch(f"https://{slug}.recruitee.com/api/offers/", timeout=6.0)
            data = json.loads(raw)
            jobs = data.get("offers") or []
            if not jobs:
                return None
            if require_uk and not _has_uk_role(raw):
                return None
            return _label_from_domain(slug), "recruitee", slug
    except Exception:
        return None
    return None


def vector1_vc_job_boards() -> set[tuple[str, str]]:
    """Extract (ats_kind, slug) candidates from hosted VC Getro/Consider job boards."""
    found: set[tuple[str, str]] = set()

    def _scrape_one(url: str) -> list[tuple[str, str]]:
        hits: list[tuple[str, str]] = []
        try:
            html_txt = _fetch(url, timeout=10.0)
        except Exception:
            return hits
        for ats_kind, pat in ATS_LINK_PATTERNS:
            for m in pat.finditer(html_txt):
                hits.append((ats_kind, m.group(1)))
        # Also try Consider API endpoint if host supports /api-boards/search-jobs
        host = url.split("/jobs")[0]
        try:
            req = Request(
                f"{host}/api-boards/search-jobs",
                data=json.dumps({"meta": {"size": 100}, "board": {"id": "", "isParent": True}, "query": {"locations": ["London, UK"]}}).encode("utf-8"),
                headers={"User-Agent": DEFAULT_USER_AGENT, "Content-Type": "application/json"},
            )
            with urlopen(req, timeout=8.0) as r:  # noqa: S310
                body = r.read().decode("utf-8", errors="ignore")
            for ats_kind, pat in ATS_LINK_PATTERNS:
                for m in pat.finditer(body):
                    hits.append((ats_kind, m.group(1)))
        except Exception:
            pass
        return hits

    with ThreadPoolExecutor(max_workers=16) as pool:
        for res in pool.map(_scrape_one, VC_JOB_BOARDS):
            found.update(res)
    print(f"[Vector 1] VC Job Boards extracted {len(found)} raw ATS candidate links.")
    return found


def vector2_crtsh_subdomains(limit_per_ats: int = 350) -> set[tuple[str, str]]:
    """Query crt.sh Certificate Transparency logs for Pinpoint, Teamtailor, and Recruitee slugs."""
    found: set[tuple[str, str]] = set()
    targets = [
        ("pinpoint", "pinpointhq.com"),
        ("teamtailor", "teamtailor.com"),
        ("recruitee", "recruitee.com"),
    ]
    for ats_kind, base_domain in targets:
        try:
            raw = _fetch(f"https://crt.sh/?q=%25.{base_domain}&output=json", timeout=20.0)
            rows = json.loads(raw)
            slugs: list[str] = []
            seen: set[str] = set()
            for row in rows:
                nv = str(row.get("name_value", ""))
                for line in nv.splitlines():
                    h = line.strip().lower().lstrip("*.")
                    if h.endswith("." + base_domain):
                        sub = h[: -(len(base_domain) + 1)]
                        if "." not in sub and sub and sub not in seen and sub not in BAD_ATS_SLUGS and not sub.startswith("www"):
                            seen.add(sub)
                            slugs.append(sub)
                            if len(slugs) >= limit_per_ats:
                                break
                if len(slugs) >= limit_per_ats:
                    break
            for s in slugs:
                found.add((ats_kind, s))
            print(f"[Vector 2] crt.sh {base_domain}: {len(slugs)} unique slugs sampled.")
        except Exception as exc:
            print(f"[Vector 2] crt.sh {base_domain} skipped: {exc}")
    return found


def vector3_subdomains_and_footers(domains: dict[str, str]) -> set[tuple[str, str]]:
    """Probe careers.<domain>, jobs.<domain>, and homepage footer for missed ATS links."""
    found: set[tuple[str, str]] = set()

    def _probe(dom: str) -> list[tuple[str, str]]:
        hits: list[tuple[str, str]] = []
        for url in (f"https://careers.{dom}", f"https://jobs.{dom}", f"https://{dom}/"):
            try:
                html_txt = _fetch(url, timeout=5.0)
            except (HTTPError, URLError, TimeoutError, OSError):
                continue
            for ats_kind, pat in ATS_LINK_PATTERNS:
                m = pat.search(html_txt)
                if m:
                    hits.append((ats_kind, m.group(1)))
                    return hits
        return hits

    with ThreadPoolExecutor(max_workers=64) as pool:
        for res in pool.map(_probe, list(domains.keys())):
            found.update(res)
    print(f"[Vector 3] Subdomain + footer probe extracted {len(found)} raw ATS candidate links.")
    return found


def main() -> None:
    boards_path = Path("config/boards.yaml")
    raw_yaml = yaml.safe_load(boards_path.read_text(encoding="utf-8")) or {}
    existing_boards: list[dict] = raw_yaml.get("boards", [])
    existing_keys = {(b["ats"].strip().lower(), b["slug"].strip().lower()) for b in existing_boards}

    print("=== Deep Round 2 Phase A: Vectors 1, 2, and 3 ===")
    v1 = vector1_vc_job_boards()
    v2 = vector2_crtsh_subdomains(limit_per_ats=350)
    domains = gather_candidate_domains()
    v3 = vector3_subdomains_and_footers(domains)

    all_candidates = v1 | v2 | v3
    to_verify: list[tuple[str, str]] = []
    for ats_kind, slug in all_candidates:
        norm_ats = "lever" if ats_kind == "lever_eu" else ats_kind
        norm_slug = f"eu:{slug}".lower() if ats_kind == "lever_eu" else slug.lower()
        if (norm_ats, norm_slug) not in existing_keys:
            to_verify.append((ats_kind, slug))

    print(f"Verifying {len(to_verify)} unique new ATS candidates (UK/EMEA active-role gated, 64 workers)...")
    verified: list[tuple[str, str, str]] = []
    with ThreadPoolExecutor(max_workers=64) as pool:
        futs = {pool.submit(_verify_ats_uk_active, ats, slug, require_uk=True): (ats, slug) for ats, slug in to_verify}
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
            verified.append(res)
            print(f"  [OK] {name} -> {real_ats}:{real_slug}")

    verified.sort(key=lambda x: (x[1], x[0].lower()))
    print(f"\nPhase A (Vectors 1+2+3) complete: +{len(verified)} verified UK/EMEA-active boards.")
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
    text += "\n\n  # --- Deep Round 2 Phase A (VC Job Boards + crt.sh UK + Subdomain/Footer Probe) ---\n"
    for name, ats, slug in verified:
        safe_name = name.replace('"', '\\"')
        text += f'  - company: "{safe_name}"\n    ats: {ats}\n    slug: "{slug}"\n    vertical: ai_startup\n\n'
    boards_path.write_text(text, encoding="utf-8")
    print(f"Merged {len(verified)} verified boards into {boards_path} (new total: {new_total}).")


if __name__ == "__main__":
    main()
