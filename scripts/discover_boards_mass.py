#!/usr/bin/env python3
"""Mass ATS board discovery & live UK/EMEA verification pipeline for RegektAI.

Mines compliant public tenant sources:
  1. Hacker News "Who is hiring?" (past 12 months via Algolia API) -> Ashby, Greenhouse, Lever (US/EU),
     Workable, Pinpoint, Teamtailor, Recruitee, Personio, Rippling, BambooHR slugs.
  2. Public GitHub tech job lists (SimplifyJobs New-Grad / Internships raw markdown) -> ATS slugs.
  3. Certificate Transparency logs (crt.sh) for subdomain-hosted ATSs (Pinpoint, Teamtailor, Recruitee,
     Personio, BambooHR).
  4. Curated UK/EU AI, fintech, and scaleup seed slugs (including Letly) probed across major ATSs.

Every candidate (ats, slug) is live-verified concurrently (64 workers) against its official public API
and only admitted if:
  - HTTP 200 valid JSON/XML (zero 404s)
  - Not a Pinpoint demo sandbox
  - Has >= 1 active UK / London / Bristol / Cambridge / EMEA-Remote engineering/AI role
  - Not already in config/boards.yaml
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import yaml

# Allow running directly as a script from repo root
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from regektai.crawler import BoardTarget, load_board_registry  # noqa: E402
from regektai.scorer import is_uk_or_target_location  # noqa: E402

UA = "RegektAI-Discovery/1.0 (+https://github.com/aaronhowellai/RegektAI)"
TARGET_LOCATIONS = [
    "london",
    "bristol",
    "cambridge",
    "uk",
    "united kingdom",
    "remote",
    "uk remote",
    "emea remote",
    "europe remote",
    "united kingdom remote",
]

TECH_TITLE_RE = re.compile(
    r"\b(?:software|engineer|developer|ai\b|genai|llm|machine learning|ml\b|full[- ]?stack|backend|back[- ]?end|"
    r"frontend|front[- ]?end|python|typescript|react|data|platform|devops|sre|automation|forward deployed|"
    r"solutions engineer|member of technical staff|design engineer|cloud|security engineer|applied scientist)\b",
    re.IGNORECASE,
)

PINPOINT_DEMO_TITLES = {"head of dei - uk", "customer service rep", "marketing manager"}

BAD_SUBDOMAINS = {
    "www", "app", "api", "mail", "smtp", "staging", "stage", "dev", "test", "demo", "sandbox",
    "assets", "static", "cdn", "docs", "help", "support", "status", "blog", "login", "auth",
    "admin", "portal", "careers", "jobs", "eu", "us", "uk", "boards", "job-boards", "apply",
}

ATS_URL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ashby", re.compile(r"https?://jobs\.ashbyhq\.com/([a-zA-Z0-9._-]{2,60})", re.I)),
    ("greenhouse", re.compile(r"https?://(?:job-boards|boards)(?:\.eu)?\.greenhouse\.io/([a-zA-Z0-9._-]{2,60})", re.I)),
    ("lever", re.compile(r"https?://jobs\.lever\.co/([a-zA-Z0-9._-]{2,60})", re.I)),
    ("lever_eu", re.compile(r"https?://jobs\.eu\.lever\.co/([a-zA-Z0-9._-]{2,60})", re.I)),
    ("workable", re.compile(r"https?://apply\.workable\.com/([a-zA-Z0-9._-]{2,60})", re.I)),
    ("pinpoint", re.compile(r"https?://([a-zA-Z0-9-]{2,50})\.pinpointhq\.com", re.I)),
    ("teamtailor", re.compile(r"https?://([a-zA-Z0-9-]{2,50})\.teamtailor\.com", re.I)),
    ("recruitee", re.compile(r"https?://([a-zA-Z0-9-]{2,50})\.recruitee\.com", re.I)),
    ("personio", re.compile(r"https?://([a-zA-Z0-9-]{2,50})\.jobs\.personio\.de", re.I)),
    ("rippling", re.compile(r"https?://ats\.rippling\.com/([a-zA-Z0-9._-]{2,60})", re.I)),
    ("bamboohr", re.compile(r"https?://([a-zA-Z0-9-]{2,50})\.bamboohr\.com", re.I)),
    ("smartrecruiters", re.compile(r"https?://jobs\.smartrecruiters\.com/([a-zA-Z0-9._-]{2,60})", re.I)),
)

# High-value UK/EU startups & scaleups to probe directly across Ashby/Greenhouse/Lever/Workable/Rippling
UK_EU_SEED_SLUGS: tuple[str, ...] = (
    "letly", "legora", "harvey", "sierra", "decagon", "elevenlabs", "synthesia", "wayve", "polyai",
    "stability", "mistral", "cohere", "granola", "lovable", "cursor", "anysphere", "replit", "vanta",
    "ramp", "clay", "mercury", "brex", "deel", "linear", "posthog", "resend", "vercel", "supabase",
    "neon", "modal", "baseten", "together", "fireworks", "perplexity", "glean", "hebbia", "normai",
    "robinai", "luminance", "orbitalwitness", "tracts", "juro", "genei", "speechmatics", "soniox",
    "deepgram", "assemblyai", "runway", "pika", "luma", "heygen", "tavus", "cartesia", "hume",
    "nscale", "isomorphic", "isomorphiclabs", "benevolentai", "exscientia", "recursion", "bioptimus",
    "owkin", "healx", "charlottetilbury", "depop", "vinted", "whatnot", "klarna", "revolut", "monzo",
    "starlingbank", "oaknorth", "zopa", "lendable", "clearbank", "allica", "tide", "pleo", "spendesk",
    "payhawk", "qonto", "swan", "mangopay", "checkout", "truelayer", "yapily", "tink", "plaid",
    "gocardless", "paddle", "primer", "volt", "modulr", "griffin", "form3", "thoughtmachine", "10x",
    "marshmallow", "zego", "manypets", "yuLife", "yulife", "cuvva", "by-miles", "hyperexponential",
    "cytora", "tractable", "ki-insurance", "fintechos", "mambu", "n26", "bunq", "traderepublic",
    "scalable", "freetrade", "lightyear", "investengine", "plum", "chip", "emma", "cleopatra", "cleo",
    "snoop", "moneybox", "penfold", "pensionbee", "wealthify", "nutmeg", "interactiveinvestor",
    "octopusenergy", "octopuselectricvehicles", "kraken", "kaluza", "ovo", "field", "piclo", "fuseenergy",
    "habitatenergy", "modoenergy", "bezero", "sylvera", "patch", "watershed", "persefoni", "sweep",
    "plan-a", "normative", "greenly", "altruistiq", "carbonchain", "minimum", "lunaclimate", "greyparrot",
    "multiverse", "applied", "ashby", "screenloop", "metaview", "cord", "otta", "welcometothejungle",
    "jackandjill", "ben", "humaans", "charliehr", "hibob", "personio", "oyster", "remote", "omnipresent",
    "boundless", "papayaglobal", "velocityglobal", "deel", "rippling", "gusto", "lattice", "cultureamp",
    "incident", "incidentio", "rootly", "firehydrant", "pagerduty", "snyk", "wiz", "orca", "lacework",
    "tessian", "darktrace", "panaseer", "cydarm", "hackthebox", "tryhackme", "immersivelabs", "bud",
    "nory", "slerp", "taster", "gousto", "oddbox", "huel", "healf", "zoe", "thriva", "numan", "manual",
    "flo", "elvie", "peppermint", "florence", "patchwork", "accurx", "heidi", "heidihealth", "tortus",
    "cera", "babylon", "kry", "livi", "doctolib", "alan", "nilo", "spill", "unmind", "olivia",
    "autodesk", "canva", "figma", "miro", "notion", "coda", "airtable", "retool", "airplane", "superblocks",
    "temporal", "prefect", "dagster", "dbt-labs", "fivetran", "airbyte", "hightouch", "census", "hex",
    "sigma", "lightdash", "steep", "count", "deepnote", "observable", "wandb", "comet", "neptune",
    "langfuse", "braintrust", "humanloop", "vellum", "promptlayer", "helicone", "portkey", "litellm",
    "arize", "whylabs", "fiddler", "galileo", "lakera", "robustintelligence", "calypsoai", "patronus",
    "scale", "snorkel", "labelbox", "surge", "mercor", "turing", "andela", "toptal", "remotecom",
    "improbable", "wayfair", "deliveroo", "justeat", "wolt", "glovo", "bolt", "freenow", "tier", "voi",
    "citymapper", "trainline", "omio", "skyscanner", "hopper", "duffel", "amadeus", "unravel", "holidu",
    "plumguide", "hostmaker", "onder", "cazoo", "motorway", "carwow", "cinch", "autotrader", "zoopla",
    "rightmove", "onthemarket", "goodlord", "flatfair", "openrent", "propoly", "coadjute", "orbital",
    "helsing", "anduril", "shieldai", "palantir", "faculty", "quantexa", "causaly", "peak", "kortical",
    "seldon", "prowler", "graphcore", "fractile", "matx", "groq", "cerebras", "sambanova", "tenstorrent",
    "oxbotica", "oxa", "fiveai", "aurora", "nuro", "zoox", "waymo", "waabi", "kodiak", "gatik",
    "bristolrobotics", "ultraleap", "reachrobotics", "openbionics", "xmos", "bluwireless", "kets",
    "riverlane", "orca-computing", "universalquantum", "oxfordquantum", "phasecraft", "quantinuum",
    "psi-quantum", "iqm", "pasqal", "alice-bob", "q-ctrl", "classiq",
)


def _get(url: str, timeout: float = 8.0) -> str:
    req = Request(url, headers={"User-Agent": UA, "Accept": "application/json, text/plain, */*"})
    with urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return resp.read().decode("utf-8", errors="ignore")


def _extract_slugs_from_text(text: str, out: set[tuple[str, str]]) -> None:
    for ats, pat in ATS_URL_PATTERNS:
        for m in pat.finditer(text):
            slug = m.group(1).strip().strip("/").lower()
            if not slug or slug in BAD_SUBDOMAINS or len(slug) < 2:
                continue
            if ats == "lever_eu":
                out.add(("lever", f"eu:{slug}"))
            else:
                out.add((ats, slug))


def harvest_hn_hiring(months: int = 18) -> set[tuple[str, str]]:
    """Extract ATS board slugs from the past N months of Ask HN: Who is hiring? threads via Algolia."""
    found: set[tuple[str, str]] = set()
    try:
        search_url = (
            "https://hn.algolia.com/api/v1/search_by_date?"
            + urlencode({"tags": "story,author_whoishiring", "hitsPerPage": months * 3})
        )
        stories = json.loads(_get(search_url, timeout=25.0)).get("hits") or []
    except Exception as exc:
        print(f"[WARN] HN story search failed: {exc}")
        return found

    story_ids = [str(s.get("objectID")) for s in stories if s.get("objectID") and "who is hiring" in str(s.get("title", "")).lower()][:months]
    print(f"[HN] Scanning {len(story_ids)} monthly 'Who is hiring?' threads...")

    def _scan_story(sid: str) -> set[tuple[str, str]]:
        local: set[tuple[str, str]] = set()
        for page in range(2):
            u = f"https://hn.algolia.com/api/v1/search_by_date?tags=comment,story_{sid}&hitsPerPage=500&page={page}"
            try:
                hits = json.loads(_get(u, timeout=25.0)).get("hits") or []
            except Exception:
                break
            if not hits:
                break
            blob = html.unescape("\n".join(str(h.get("comment_text") or "") for h in hits))
            _extract_slugs_from_text(blob, local)
            if len(hits) < 500:
                break
        return local

    with ThreadPoolExecutor(max_workers=6) as pool:
        for s in pool.map(_scan_story, story_ids):
            found.update(s)
    print(f"[HN] Harvested {len(found)} unique (ats, slug) candidates")
    return found


def harvest_yc_oss() -> set[tuple[str, str]]:
    """Harvest active YC company slugs from yc-oss public API and probe Ashby/Greenhouse/Lever/Workable."""
    found: set[tuple[str, str]] = set()
    try:
        companies = json.loads(_get("https://yc-oss.github.io/api/companies/all.json", timeout=20.0))
    except Exception as exc:
        print(f"[WARN] YC OSS harvest failed: {exc}")
        return found
    slugs: set[str] = set()
    for c in companies:
        if not isinstance(c, dict):
            continue
        # Focus on companies that are either hiring OR based in Europe/UK OR recent batches (2019+)
        batch = str(c.get("batch") or "")
        is_hiring = bool(c.get("isHiring"))
        regions = " ".join(str(r) for r in (c.get("regions") or []))
        if not (is_hiring or "europe" in regions.lower() or "united kingdom" in regions.lower() or any(y in batch for y in ("2022", "2023", "2024", "2025", "2026"))):
            continue
        for raw_s in (c.get("slug"), c.get("name")):
            if raw_s:
                s = re.sub(r"[^a-z0-9-]+", "", str(raw_s).lower().replace(" ", "-")).strip("-")
                if 2 <= len(s) <= 45 and s not in BAD_SUBDOMAINS:
                    slugs.add(s)
                s_nodash = s.replace("-", "")
                if 2 <= len(s_nodash) <= 45 and s_nodash not in BAD_SUBDOMAINS:
                    slugs.add(s_nodash)
    for s in slugs:
        for ats in ("ashby", "greenhouse", "lever"):
            found.add((ats, s))
    print(f"[YC-OSS] Generated {len(found)} candidates from {len(slugs)} active/hiring YC slugs")
    return found


def harvest_github_job_lists() -> set[tuple[str, str]]:
    """Extract ATS slugs from well-known public GitHub tech job lists (raw markdown)."""
    found: set[tuple[str, str]] = set()
    urls = (
        "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/dev/README.md",
        "https://raw.githubusercontent.com/SimplifyJobs/Summer2026-Internships/dev/README.md",
        "https://raw.githubusercontent.com/SimplifyJobs/Summer2025-Internships/dev/README.md",
        "https://raw.githubusercontent.com/vanshb03/New-Grad-2026/dev/README.md",
        "https://raw.githubusercontent.com/speedyapply/2026-SWE-College-Jobs/main/NEW_GRAD_INTL.md",
        "https://raw.githubusercontent.com/speedyapply/2026-SWE-College-Jobs/main/INTERN_INTL.md",
    )
    for u in urls:
        try:
            txt = _get(u, timeout=12.0)
            _extract_slugs_from_text(txt, found)
        except Exception:
            continue
    print(f"[GitHub] Harvested {len(found)} unique (ats, slug) candidates")
    return found


def harvest_crt_sh(limit_per_ats: int = 250) -> set[tuple[str, str]]:
    """Mine public Certificate Transparency logs (crt.sh) for subdomain-hosted ATS tenants."""
    found: set[tuple[str, str]] = set()
    patterns = (
        ("pinpoint", "%.pinpointhq.com", ".pinpointhq.com"),
        ("teamtailor", "%.teamtailor.com", ".teamtailor.com"),
        ("recruitee", "%.recruitee.com", ".recruitee.com"),
        ("personio", "%.jobs.personio.de", ".jobs.personio.de"),
        ("bamboohr", "%.bamboohr.com", ".bamboohr.com"),
    )

    def _query_one(spec: tuple[str, str, str]) -> set[tuple[str, str]]:
        ats, q, suffix = spec
        local: set[tuple[str, str]] = set()
        try:
            url = f"https://crt.sh/?{urlencode({'q': q, 'output': 'json'})}"
            rows = json.loads(_get(url, timeout=20.0))
        except Exception as exc:
            print(f"[WARN] crt.sh {ats} failed: {exc}")
            return local
        for row in rows:
            nv = str(row.get("name_value") or "")
            for line in nv.splitlines():
                host = line.strip().lower().lstrip("*.")
                if not host.endswith(suffix):
                    continue
                sub = host[: -len(suffix)]
                if "." in sub or not sub or sub in BAD_SUBDOMAINS or len(sub) < 2:
                    continue
                if re.fullmatch(r"[a-z0-9-]{2,45}", sub):
                    local.add((ats, sub))
                    if len(local) >= limit_per_ats:
                        return local
        return local

    with ThreadPoolExecutor(max_workers=5) as pool:
        for s in pool.map(_query_one, patterns):
            found.update(s)
    print(f"[crt.sh] Harvested {len(found)} unique subdomain ATS candidates")
    return found


def harvest_seed_slugs() -> set[tuple[str, str]]:
    """Expand curated UK/EU startup slugs across high-density ATSs."""
    found: set[tuple[str, str]] = set()
    for slug in UK_EU_SEED_SLUGS:
        s = slug.lower().strip()
        for ats in ("ashby", "greenhouse", "lever", "workable", "rippling"):
            found.add((ats, s))
        found.add(("lever", f"eu:{s}"))
    print(f"[Seeds] Generated {len(found)} UK/EU seed probes")
    return found


def _title_from_slug(slug: str) -> str:
    clean = slug.split(":", 1)[1] if ":" in slug else slug
    return " ".join(w.capitalize() for w in re.split(r"[-_.]+", clean) if w)


def verify_board(ats: str, slug: str, timeout: float = 6.0) -> dict[str, Any] | None:
    """Live-verify a single (ats, slug) board for HTTP 200 + >=1 UK/EMEA tech role."""
    try:
        uk_tech_count = 0
        total_count = 0
        company_name = _title_from_slug(slug)

        if ats == "ashby":
            data = json.loads(_get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", timeout=timeout))
            jobs = data.get("jobs") or []
            total_count = len(jobs)
            for j in jobs:
                title = str(j.get("title") or "")
                loc = str(j.get("location") or j.get("locationName") or "")
                sec = j.get("secondaryLocations") or []
                if isinstance(sec, list):
                    loc += " " + " ".join(str(x.get("location") or "") for x in sec if isinstance(x, dict))
                if TECH_TITLE_RE.search(title) and is_uk_or_target_location(loc, TARGET_LOCATIONS):
                    uk_tech_count += 1

        elif ats == "greenhouse":
            data = json.loads(_get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", timeout=timeout))
            jobs = data.get("jobs") or []
            total_count = len(jobs)
            for j in jobs:
                title = str(j.get("title") or "")
                loc = str((j.get("location") or {}).get("name") or "")
                if TECH_TITLE_RE.search(title) and is_uk_or_target_location(loc, TARGET_LOCATIONS):
                    uk_tech_count += 1

        elif ats == "lever":
            if slug.startswith("eu:"):
                eu_s = slug.split(":", 1)[1]
                url = f"https://api.eu.lever.co/v0/postings/{eu_s}?mode=json"
            else:
                url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
            jobs = json.loads(_get(url, timeout=timeout))
            if not isinstance(jobs, list):
                return None
            total_count = len(jobs)
            for j in jobs:
                title = str(j.get("text") or "")
                cats = j.get("categories") or {}
                loc = str(cats.get("location") or "") + " " + " ".join(str(x) for x in (cats.get("allLocations") or []))
                if TECH_TITLE_RE.search(title) and is_uk_or_target_location(loc, TARGET_LOCATIONS):
                    uk_tech_count += 1

        elif ats == "workable":
            req = Request(
                f"https://apply.workable.com/api/v3/accounts/{slug}/jobs",
                data=json.dumps({"query": "", "location": [], "department": [], "worktype": [], "remote": []}).encode(),
                headers={"User-Agent": UA, "Content-Type": "application/json", "Accept": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=timeout) as resp:  # noqa: S310
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            jobs = data.get("results") or []
            total_count = len(jobs)
            for j in jobs:
                title = str(j.get("title") or "")
                loc_obj = j.get("location") or {}
                loc = " ".join(str(loc_obj.get(k) or "") for k in ("city", "region", "country"))
                if j.get("remote"):
                    loc += " Remote"
                if TECH_TITLE_RE.search(title) and is_uk_or_target_location(loc, TARGET_LOCATIONS):
                    uk_tech_count += 1

        elif ats == "pinpoint":
            data = json.loads(_get(f"https://{slug}.pinpointhq.com/postings.json", timeout=timeout))
            jobs = data.get("data") or []
            total_count = len(jobs)
            titles_low = {str(j.get("title") or "").strip().lower() for j in jobs}
            if titles_low and titles_low.issubset(PINPOINT_DEMO_TITLES):
                return None
            for j in jobs:
                title = str(j.get("title") or "")
                loc_obj = j.get("location") or {}
                loc = str(loc_obj.get("name") or "") + " " + str(j.get("workplace_type") or "")
                if TECH_TITLE_RE.search(title) and is_uk_or_target_location(loc, TARGET_LOCATIONS):
                    uk_tech_count += 1

        elif ats == "teamtailor":
            xml_text = _get(f"https://{slug}.teamtailor.com/jobs.rss", timeout=timeout)
            root = ET.fromstring(xml_text)
            items = root.findall(".//item")
            total_count = len(items)
            for it in items:
                title = (it.findtext("title") or "").strip()
                desc = (it.findtext("description") or "")[:400]
                loc = " ".join((el.text or "") for el in it.iter() if el.tag.endswith("city") or el.tag.endswith("country") or el.tag.endswith("name"))
                if TECH_TITLE_RE.search(title) and is_uk_or_target_location(loc + " " + desc, TARGET_LOCATIONS):
                    uk_tech_count += 1

        elif ats == "recruitee":
            data = json.loads(_get(f"https://{slug}.recruitee.com/api/offers/", timeout=timeout))
            jobs = data.get("offers") or []
            total_count = len(jobs)
            for j in jobs:
                title = str(j.get("title") or "")
                loc = " ".join(str(j.get(k) or "") for k in ("location", "city", "country"))
                if j.get("remote"):
                    loc += " Remote"
                if TECH_TITLE_RE.search(title) and is_uk_or_target_location(loc, TARGET_LOCATIONS):
                    uk_tech_count += 1

        elif ats == "personio":
            xml_text = _get(f"https://{slug}.jobs.personio.de/xml", timeout=timeout)
            root = ET.fromstring(xml_text)
            items = root.findall(".//position")
            total_count = len(items)
            for pos in items:
                title = (pos.findtext("name") or "").strip()
                loc = (pos.findtext("office") or "").strip()
                if TECH_TITLE_RE.search(title) and is_uk_or_target_location(loc, TARGET_LOCATIONS):
                    uk_tech_count += 1

        elif ats == "rippling":
            jobs = json.loads(_get(f"https://api.rippling.com/platform/api/ats/v1/board/{slug}/jobs", timeout=timeout))
            if not isinstance(jobs, list):
                return None
            total_count = len(jobs)
            for j in jobs:
                title = str(j.get("name") or "")
                wl = j.get("workLocation") or {}
                loc = str(wl.get("label") or "") if isinstance(wl, dict) else ""
                if TECH_TITLE_RE.search(title) and is_uk_or_target_location(loc, TARGET_LOCATIONS):
                    uk_tech_count += 1

        elif ats == "bamboohr":
            data = json.loads(_get(f"https://{slug}.bamboohr.com/careers/list", timeout=timeout))
            jobs = (data.get("result") if isinstance(data, dict) else []) or []
            total_count = len(jobs)
            for j in jobs:
                title = str(j.get("jobOpeningName") or "")
                loc_obj = j.get("location") or {}
                ats_loc = j.get("atsLocation") or {}
                loc = " ".join(
                    str(src.get(k) or "")
                    for src in (loc_obj, ats_loc)
                    if isinstance(src, dict)
                    for k in ("city", "state", "country")
                )
                if j.get("isRemote"):
                    loc += " Remote"
                if TECH_TITLE_RE.search(title) and is_uk_or_target_location(loc, TARGET_LOCATIONS):
                    uk_tech_count += 1

        elif ats == "smartrecruiters":
            data = json.loads(_get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=50", timeout=timeout))
            jobs = data.get("content") or []
            total_count = int(data.get("totalFound") or len(jobs))
            for j in jobs:
                title = str(j.get("name") or "")
                loc_obj = j.get("location") or {}
                loc = " ".join(str(loc_obj.get(k) or "") for k in ("city", "region", "country"))
                if loc_obj.get("remote"):
                    loc += " Remote"
                if TECH_TITLE_RE.search(title) and is_uk_or_target_location(loc, TARGET_LOCATIONS):
                    uk_tech_count += 1
        else:
            return None

        if uk_tech_count >= 1:
            return {
                "company": company_name,
                "ats": ats,
                "slug": slug,
                "vertical": "ai_startup",
                "uk_tech_jobs": uk_tech_count,
                "total_jobs": total_count,
            }
        return None
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, ET.ParseError, OSError, ValueError):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Mass ATS board discovery & live UK/EMEA verification")
    parser.add_argument("--workers", type=int, default=64, help="Concurrent verification workers")
    parser.add_argument("--crt-limit", type=int, default=200, help="Max crt.sh subdomains per ATS")
    parser.add_argument("--merge", action="store_true", help="Append verified new boards to config/boards.yaml")
    parser.add_argument("--output", default="data/private/mass_discovered_boards.json", help="Output JSON path")
    args = parser.parse_args()

    existing_boards = load_board_registry("config/boards.yaml")
    existing_keys = {(b.ats.lower(), b.slug.strip().lower()) for b in existing_boards}
    print(f"[Init] Existing boards in config/boards.yaml: {len(existing_boards)}")

    candidates: set[tuple[str, str]] = set()
    candidates.update(harvest_hn_hiring(months=18))
    candidates.update(harvest_yc_oss())
    candidates.update(harvest_github_job_lists())
    if args.crt_limit > 0:
        candidates.update(harvest_crt_sh(limit_per_ats=args.crt_limit))
    candidates.update(harvest_seed_slugs())

    fresh_candidates = sorted(c for c in candidates if c not in existing_keys)
    print(f"[Verify] Probing {len(fresh_candidates)} new unique (ats, slug) candidates with {args.workers} workers...")

    verified: list[dict[str, Any]] = []
    done = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(verify_board, ats, slug): (ats, slug) for ats, slug in fresh_candidates}
        for fut in as_completed(futs):
            done += 1
            res = fut.result()
            if res is not None:
                verified.append(res)
            if done % 250 == 0 or done == len(fresh_candidates):
                print(f"  progress: {done}/{len(fresh_candidates)} probed | {len(verified)} verified UK/EMEA tech boards")

    verified.sort(key=lambda x: (-x["uk_tech_jobs"], x["ats"], x["slug"]))
    by_ats: dict[str, int] = {}
    total_uk_jobs = 0
    total_all_jobs = 0
    for v in verified:
        by_ats[v["ats"]] = by_ats.get(v["ats"], 0) + 1
        total_uk_jobs += v["uk_tech_jobs"]
        total_all_jobs += v["total_jobs"]

    print(f"\n[Summary] Verified {len(verified)} NEW UK/EMEA tech boards ({total_uk_jobs} UK/EMEA tech roles, {total_all_jobs} total open roles)")
    print("  Breakdown by ATS:", by_ats)

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(verified, indent=2), encoding="utf-8")
    print(f"  Saved report to {out_path}")

    if args.merge and verified:
        boards_file = Path("config/boards.yaml")
        raw_text = boards_file.read_text(encoding="utf-8").rstrip()
        lines = ["\n\n  # --- Mass-Verified UK/EMEA Tech Boards (HN + GitHub + crt.sh + UK/EU Seeds) ---"]
        for v in verified:
            comp_escaped = v["company"].replace('"', '\\"')
            lines.append(f'  - company: "{comp_escaped}"')
            lines.append(f'    ats: {v["ats"]}')
            lines.append(f'    slug: "{v["slug"]}"')
            lines.append(f'    vertical: {v["vertical"]}')
            lines.append("")
        boards_file.write_text(raw_text + "\n" + "\n".join(lines), encoding="utf-8")
        new_total = len(load_board_registry("config/boards.yaml"))
        print(f"  Merged into config/boards.yaml -> NEW TOTAL: {new_total} boards")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
