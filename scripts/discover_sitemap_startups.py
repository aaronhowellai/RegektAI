"""Discover and verify non-ATS UK/London startup domains exposing /careers/* in /sitemap.xml.

Pulls candidate domains from:
1. YC UK / London / Europe startups (yc-oss public JSON)
2. UK Tech News (UKTN) & EU-Startups RSS funding feeds
3. Curated London VC-backed seed/Series A startup seed list (incl. Cortile)

Concurrently verifies each domain's /sitemap.xml (zero-Chrome) and appends only
live, 200-OK domains with actual /careers/* or /jobs/* role URLs to config/boards.yaml.
"""

from __future__ import annotations

import json
import re
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from regektai.form_extractor import DEFAULT_USER_AGENT  # noqa: E402
from regektai.sitemap_careers import fetch_sitemap_careers_jobs, parse_sitemap_urls  # noqa: E402

YC_ALL_URL = "https://yc-oss.github.io/api/companies/all.json"
RSS_FEEDS: tuple[str, ...] = (
    "https://www.uktech.news/feed",
    "https://www.eu-startups.com/feed/",
)

# Curated UK/London seed & Series A-C startup domains (Seedcamp, LocalGlobe, EF, Balderton, Index, Episode 1, Concept, Hoxton)
CURATED_UK_SEEDS: dict[str, str] = {
    "cortile.com": "Cortile",
    "granola.ai": "Granola",
    "elevenlabs.io": "ElevenLabs",
    "synthesia.io": "Synthesia",
    "wayve.ai": "Wayve",
    "poly.ai": "PolyAI",
    "robinai.com": "Robin AI",
    "luminance.com": "Luminance",
    "faculty.ai": "Faculty",
    "stability.ai": "Stability AI",
    "isomorphiclabs.com": "Isomorphic Labs",
    "physicsx.ai": "PhysicsX",
    "cleerlyhealth.com": "Cleerly",
    "monzo.com": "Monzo",
    "starlingbank.com": "Starling Bank",
    "oaknorth.co.uk": "OakNorth",
    "cleomoney.com": "Cleo",
    "zilch.com": "Zilch",
    "marshmallow.com": "Marshmallow",
    "plum.com": "Plum",
    "emma-app.com": "Emma",
    "sifted.eu": "Sifted",
    "multiverse.io": "Multiverse",
    "semble.io": "Semble",
    "accurx.com": "Accurx",
    "flo.health": "Flo Health",
    "cera.co.uk": "Cera",
    "heidihealth.com": "Heidi Health",
    "nory.ai": "Nory",
    "huel.com": "Huel",
    "octopus.energy": "Octopus Energy",
    "kraken.tech": "Kraken Tech",
    "stripe.com": "Stripe",
    "linear.app": "Linear",
    "raycast.com": "Raycast",
    "vercel.com": "Vercel",
    "supabase.com": "Supabase",
    "posthog.com": "PostHog",
    "incident.io": "incident.io",
    "attio.com": "Attio",
    "plain.com": "Plain",
    "lightdash.com": "Lightdash",
    "tines.com": "Tines",
    "snyk.io": "Snyk",
    "darktrace.com": "Darktrace",
    "tessian.com": "Tessian",
    "panaseer.com": "Panaseer",
    "elliptic.co": "Elliptic",
    "truelayer.com": "TrueLayer",
    "yapily.com": "Yapily",
    "gocardless.com": "GoCardless",
    "checkout.com": "Checkout.com",
    "wise.com": "Wise",
    "revolut.com": "Revolut",
    "curve.com": "Curve",
    "tide.co": "Tide",
    "allica.bank": "Allica Bank",
    "primer.io": "Primer",
    "paddle.com": "Paddle",
    "cord.com": "Cord",
    "pleo.io": "Pleo",
    "moss.io": "Moss",
    "payhawk.com": "Payhawk",
    "hived.space": "HIVED",
    "zeneducate.com": "Zen Educate",
    "autograph.ai": "Autograph",
    "wordsmith.ai": "Wordsmith AI",
    "harvey.ai": "Harvey",
    "legora.com": "Legora",
    "definely.com": "Definely",
    "juro.com": "Juro",
    "dealhub.io": "DealHub",
    "prolific.com": "Prolific",
    "beehiiv.com": "beehiiv",
    "perplexity.ai": "Perplexity",
    "mistral.ai": "Mistral AI",
    "cohere.com": "Cohere",
    "cursor.com": "Cursor",
    "replit.com": "Replit",
    "modal.com": "Modal",
    "runwayml.com": "Runway",
    "pika.art": "Pika",
    "luma.ai": "Luma AI",
    "blackforestlabs.ai": "Black Forest Labs",
    "deepmind.google": "Google DeepMind",
    "anthropic.com": "Anthropic",
    "openai.com": "OpenAI",
}

SKIP_HOSTS: frozenset[str] = frozenset(
    {
        "uktech.news",
        "eu-startups.com",
        "techcrunch.com",
        "sifted.eu",
        "linkedin.com",
        "twitter.com",
        "x.com",
        "github.com",
        "youtube.com",
        "google.com",
        "apple.com",
        "amazon.com",
        "facebook.com",
        "instagram.com",
        "medium.com",
        "substack.com",
        "ycombinator.com",
        "crunchbase.com",
        "dealroom.co",
        "wp.com",
        "w3.org",
    }
)


def _fetch(url: str, timeout: float = 10.0) -> str:
    req = Request(url, headers={"User-Agent": DEFAULT_USER_AGENT})
    with urlopen(req, timeout=timeout) as r:  # noqa: S310
        return r.read().decode("utf-8", errors="replace")


def _clean_domain(url: str) -> str:
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    if not host or "." not in host:
        return ""
    if any(host == bad or host.endswith("." + bad) for bad in SKIP_HOSTS):
        return ""
    return host


def gather_candidate_domains() -> dict[str, str]:
    candidates: dict[str, str] = dict(CURATED_UK_SEEDS)

    # 1. YC UK / London / Europe active startups
    try:
        yc_raw = json.loads(_fetch(YC_ALL_URL, timeout=15.0))
        uk_tokens = ("london", "united kingdom", "uk", "bristol", "cambridge", "oxford", "manchester", "edinburgh")
        for c in yc_raw:
            if str(c.get("status", "")).lower() != "active":
                continue
            loc_blob = f"{c.get('all_locations', '')} {' '.join(c.get('regions', []) or [])}".lower()
            if not any(tok in loc_blob for tok in uk_tokens):
                continue
            dom = _clean_domain(str(c.get("website", "")))
            name = str(c.get("name", "")).strip()
            if dom and name and dom not in candidates:
                candidates[dom] = name
    except Exception as exc:
        print(f"[WARN] YC fetch failed: {exc}")

    # 2. UKTN + EU-Startups RSS feeds for newly funded startup domains
    for feed_url in RSS_FEEDS:
        try:
            xml_txt = _fetch(feed_url, timeout=12.0)
            root = ET.fromstring(xml_txt)
            for item in root.findall(".//item")[:40]:
                desc = (item.findtext("description") or "") + " " + (item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or "")
                for href in re.findall(r'href=["\'](https?://[^"\']+)["\']', desc):
                    dom = _clean_domain(href)
                    if dom and dom not in candidates:
                        label = dom.split(".")[0].replace("-", " ").title()
                        candidates[dom] = label
        except Exception as exc:
            print(f"[WARN] RSS fetch failed ({feed_url}): {exc}")

    return candidates


def verify_domain(domain: str, company: str) -> tuple[str, str, int] | None:
    try:
        xml_txt = _fetch(f"https://{domain}/sitemap.xml", timeout=8.0)
    except (HTTPError, URLError, TimeoutError, OSError):
        return None
    role_urls, child_sitemaps = parse_sitemap_urls(xml_txt)
    if not role_urls and not child_sitemaps:
        return None
    # Verify at least 1 real parseable career page (avoids false positives / WAF pages)
    jobs, err = fetch_sitemap_careers_jobs(company=company, domain=domain, vertical="ai_startup", timeout=8.0, max_pages=4)
    if err or not jobs:
        return None
    return domain, company, len(jobs)


def main() -> None:
    boards_path = Path("config/boards.yaml")
    raw_yaml = yaml.safe_load(boards_path.read_text(encoding="utf-8")) or {}
    existing_boards: list[dict] = raw_yaml.get("boards", [])
    existing_companies = {b["company"].strip().lower() for b in existing_boards}
    existing_sitemaps = {b["slug"].strip().lower() for b in existing_boards if b.get("ats") == "sitemap_careers"}

    candidates = gather_candidate_domains()
    # Filter out already-covered companies unless it's cortile.com
    to_check = {
        dom: name
        for dom, name in candidates.items()
        if dom not in existing_sitemaps and (dom == "cortile.com" or name.lower() not in existing_companies)
    }
    print(f"Probing {len(to_check)} candidate UK/London startup domains for /sitemap.xml -> /careers/* ...")

    verified: list[tuple[str, str, int]] = []
    with ThreadPoolExecutor(max_workers=48) as pool:
        futs = {pool.submit(verify_domain, dom, name): (dom, name) for dom, name in to_check.items()}
        for fut in as_completed(futs):
            res = fut.result()
            if res is not None:
                verified.append(res)
                print(f"  [OK] {res[1]} ({res[0]}) -> {res[2]} live role page(s)")

    verified.sort(key=lambda x: x[1].lower())
    print(f"\nVerified {len(verified)} new non-ATS UK startup sitemap boards.")
    if not verified:
        return

    for dom, name, _ in verified:
        existing_boards.append(
            {
                "company": name,
                "ats": "sitemap_careers",
                "slug": dom,
                "vertical": "ai_startup",
            }
        )

    lines = boards_path.read_text(encoding="utf-8").rstrip() + "\n\n  # --- Self-Hosted Startup Sitemaps (/sitemap.xml -> /careers/*) ---\n"
    for dom, name, _ in verified:
        safe_name = name.replace('"', '\\"')
        lines += f'  - company: "{safe_name}"\n    ats: sitemap_careers\n    slug: "{dom}"\n    vertical: ai_startup\n\n'
    boards_path.write_text(lines, encoding="utf-8")
    print(f"Merged {len(verified)} verified sitemap_careers boards into {boards_path} (total: {len(existing_boards)}).")


if __name__ == "__main__":
    main()
