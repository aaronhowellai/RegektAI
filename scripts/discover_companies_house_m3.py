#!/usr/bin/env python3
"""Method 3: UK Companies House Official Bulk Dataset (10-30 yr old established UK firms, MEDIUM/FULL accounts).

Streams the official UK Government BasicCompanyDataAsOneFile ZIP directly from download.companieshouse.gov.uk,
filters strictly to:
  - CompanyStatus == 'Active'
  - IncorporationDate between 1996-01-01 and 2016-12-31 (10 to 30 years old)
  - Accounts.AccountCategory in {'MEDIUM', 'FULL', 'GROUP', 'AUDIT EXEMPTION SUBSIDIARY'} (excludes micro/dormant)
  - Exact SIC codes across 3 industry waves:
      Wave 1: Software Development & IT Consultancy (62012, 62020, 62090, 63110)
      Wave 2: Financial Services & Professional/Management Consulting (64191, 64999, 66190, 66300, 69102, 69201, 70229)
      Wave 3: Staffing & Recruiting + Event Services & B2B Media/Research (78109, 78200, 82301, 82302, 58141, 73200)

Converts clean company names into ATS slug variants and queues them across Pinpoint, Teamtailor,
SmartRecruiters, Lever, Greenhouse, Ashby, Recruitee, and BambooHR.
"""

from __future__ import annotations

import argparse
import csv
import io
import re
import sys
import zipfile
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

import discover_bfs_queue as bfs  # noqa: E402

BULK_ZIP_PATH = REPO_ROOT / "data" / "private" / "companies_house_bulk.zip"

WAVE_SICS: dict[int, tuple[str, set[str]]] = {
    1: ("ch_w1_software", {"62012", "62020", "62090", "63110"}),
    2: ("ch_w2_fin_consult", {"64191", "64999", "66190", "66300", "69102", "69201", "70229"}),
    3: ("ch_w3_staff_events", {"78109", "78200", "82301", "82302", "58141", "73200"}),
}

TARGET_ACCOUNT_CATS = {"MEDIUM", "FULL", "GROUP", "AUDIT EXEMPTION SUBSIDIARY"}

TARGET_TOWNS_RE = re.compile(
    r"\b(london|bristol|cambridge|oxford|reading|manchester|edinburgh|birmingham|leeds|"
    r"guildford|brighton|bath|milton keynes|st albans|watford|maidenhead|slough|woking|"
    r"basingstoke|southampton|nottingham|sheffield|glasgow|cardiff|belfast|newcastle|"
    r"york|exeter|norwich|coventry|warwick|cheltenham|swindon|harrogate|chester)\b",
    re.I,
)

LEGAL_SUFFIX_RE = re.compile(
    r"\b(limited|ltd|plc|llp|uk|u\.k\.|group|holdings|holding|services|solutions|"
    r"international|europe|global|partners|partnership|associates|company|co|"
    r"consulting|consultancy|recruitment|staffing|events|media|technologies|technology|software|systems)\b",
    re.I,
)


def ensure_bulk_zip() -> Path:
    if BULK_ZIP_PATH.exists() and BULK_ZIP_PATH.stat().st_size > 100_000_000:
        print(f"[CH] Using cached bulk zip: {BULK_ZIP_PATH} ({BULK_ZIP_PATH.stat().st_size / 1e6:.1f} MB)")
        return BULK_ZIP_PATH

    BULK_ZIP_PATH.parent.mkdir(parents=True, exist_ok=True)
    r = httpx.get("https://download.companieshouse.gov.uk/en_output.html", headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
    r.raise_for_status()
    m = re.search(r'href="(BasicCompanyDataAsOneFile-[^"]+\.zip)"', r.text)
    if not m:
        raise RuntimeError("Could not find BasicCompanyDataAsOneFile ZIP link on Companies House output page")
    zip_url = f"https://download.companieshouse.gov.uk/{m.group(1)}"
    print(f"[CH] Downloading official bulk dataset: {zip_url} ...")
    with httpx.stream("GET", zip_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=300, follow_redirects=True) as resp:
        resp.raise_for_status()
        total = 0
        with open(BULK_ZIP_PATH, "wb") as f:
            for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                f.write(chunk)
                total += len(chunk)
    print(f"[CH] Downloaded {total / 1e6:.1f} MB -> {BULK_ZIP_PATH}")
    return BULK_ZIP_PATH


def company_name_to_slugs(raw_name: str) -> list[str]:
    """Generate 1-2 clean ATS slug candidates from a UK Companies House legal name."""
    s = raw_name.strip().lower()
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"&", " and ", s)
    s = re.sub(r"[^a-z0-9\s-]", "", s)
    # Full brand minus legal tail (Ltd/PLC/UK/Holdings)
    core = re.sub(r"\b(limited|ltd|plc|llp|uk|holdings|holding|group)\b", " ", s)
    core = re.sub(r"\s+", " ", core).strip()
    variants: list[str] = []
    if core:
        joined = core.replace(" ", "")
        hyphen = core.replace(" ", "-")
        if 3 <= len(joined) <= 32:
            variants.append(joined)
        if hyphen != joined and 3 <= len(hyphen) <= 32:
            variants.append(hyphen)
    # Tighter brand root (strip generic industry words if multi-word)
    tight = LEGAL_SUFFIX_RE.sub(" ", s)
    tight = re.sub(r"\s+", " ", tight).strip()
    if tight and tight != core:
        tj = tight.replace(" ", "")
        if 3 <= len(tj) <= 28 and tj not in variants:
            variants.append(tj)
    return variants[:2]


def extract_wave_companies(zip_path: Path, sics: set[str], max_companies: int = 1200) -> list[tuple[str, str]]:
    """Stream CSV inside ZIP and return (company_name, town) matching age 10-30 yrs, MEDIUM/FULL accounts, SICs."""
    matches: list[tuple[str, str]] = []
    scanned = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        csv_names = [n for n in zf.namelist() if n.endswith(".csv")]
        if not csv_names:
            raise RuntimeError("No CSV found inside Companies House ZIP")
        with zf.open(csv_names[0], "r") as raw_f:
            reader = csv.DictReader(io.TextIOWrapper(raw_f, encoding="utf-8", errors="ignore"))
            for row in reader:
                scanned += 1
                if row.get("CompanyStatus") != "Active":
                    continue
                acct = (row.get("Accounts.AccountCategory") or "").strip().upper()
                if acct not in TARGET_ACCOUNT_CATS:
                    continue
                inc = (row.get("IncorporationDate") or "").strip()
                # Format is DD/MM/YYYY
                if len(inc) != 10:
                    continue
                try:
                    year = int(inc[6:10])
                except ValueError:
                    continue
                if not (1996 <= year <= 2016):
                    continue
                sic_blob = " ".join(
                    row.get(f"SICCode.SicText_{i}") or "" for i in (1, 2, 3, 4)
                )
                if not any(sic in sic_blob for sic in sics):
                    continue
                town = (row.get("RegAddress.PostTown") or "").strip()
                if not TARGET_TOWNS_RE.search(town):
                    continue
                name = (row.get("CompanyName") or "").strip()
                if name:
                    matches.append((name, town))
                    if len(matches) >= max_companies:
                        break
    print(f"[CH] Scanned {scanned:,} rows -> matched {len(matches)} active 10-30yr MEDIUM/FULL UK firms")
    return matches


def main() -> int:
    parser = argparse.ArgumentParser(description="Method 3: Companies House 3-Wave SIC + Age (10-30yr) Discovery")
    parser.add_argument("--wave", type=int, choices=[1, 2, 3], required=True)
    parser.add_argument("--max-companies", type=int, default=650)
    args = parser.parse_args()

    tag, sics = WAVE_SICS[args.wave]
    zip_path = ensure_bulk_zip()
    companies = extract_wave_companies(zip_path, sics, max_companies=args.max_companies)

    boards_path = REPO_ROOT / "config" / "boards.yaml"
    db_path = REPO_ROOT / "data" / "private" / "bfs_discovery_queue.db"
    _, existing = bfs.load_existing_boards(boards_path)

    # Mid-market UK established firms overwhelmingly use Pinpoint, Teamtailor, Lever, Greenhouse, Ashby, Recruitee, SmartRecruiters
    ats_targets = ("ashby", "greenhouse", "lever", "teamtailor", "pinpoint", "recruitee", "smartrecruiters")

    rows: list[tuple[str, str, str, str, int]] = []
    seen_local: set[tuple[str, str]] = set()
    for name, _town in companies:
        for slug in company_name_to_slugs(name):
            cleaned = bfs.clean_slug(slug)
            if not cleaned:
                continue
            for plat in ats_targets:
                key = (plat, cleaned)
                if key in existing or key in seen_local:
                    continue
                seen_local.add(key)
                rows.append((plat, cleaned, name.title()[:60], tag, 1))

    conn = bfs.init_db(db_path)
    inserted = bfs.enqueue_batch(conn, existing, rows)
    print(f"[{tag}] Generated {len(rows)} ATS probes from {len(companies)} firms -> Newly queued: {inserted}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
