"""Stage 1b: Deterministic ATS Rubric Scorer (PII-free, profile-driven)."""

from __future__ import annotations

import re
from pydantic import BaseModel

from regektai.profile import CandidateProfile
from regektai.verifier import JobCandidate

RUBRIC_WEIGHTS: dict[str, float] = {
    "core_skills": 55.0,
    "title_fit": 20.0,
    "secondary_skills": 15.0,
    "location": 10.0,
}

KO_PENALTIES: dict[str, float] = {
    "Seniority/YoE": 15.0,
    "Seniority/YoE (Title + JD)": 22.0,
    "CS/STEM Degree": 18.0,
    "Security Clearance": 35.0,
    "Non-Target Location": 35.0,
}


class RawATSJob(BaseModel):
    """Normalised job posting returned by any ATS board connector."""

    company: str
    title: str
    location: str
    url: str
    vertical: str
    ats_source: str
    jd_text: str


NON_UK_COUNTRY_RE = re.compile(
    r"\b(?:san francisco|new york|nyc|seattle|austin|boston|chicago|los angeles|united states|usa|us only|"
    r"california|texas|sf|bay area|north america|canada|toronto|vancouver|ireland|dublin|germany|berlin|munich|"
    r"france|paris|spain|madrid|barcelona|netherlands|amsterdam|poland|warsaw|italy|milan|sweden|stockholm|"
    r"portugal|lisbon|belgium|denmark|czechia|prague|austria|vienna|switzerland|zurich|australia|sydney|"
    r"singapore|india|bengaluru|japan|tokyo)\b",
    re.IGNORECASE,
)
EXPLICIT_UK_RE = re.compile(
    r"\b(?:london|bristol|cambridge|uk|united kingdom|england|britain|gb)\b",
    re.IGNORECASE,
)
REMOTE_WORD_RE = re.compile(r"\bremote\b", re.IGNORECASE)
REMOTE_TARGET_REGION_RE = re.compile(
    r"\b(?:uk|united kingdom|emea|europe)\b",
    re.IGNORECASE,
)


def is_uk_or_target_location(location: str, allowed_locations: list[str]) -> bool:
    """Return True if location is explicitly UK, UK/EMEA/Europe Remote, or generic Remote without a non-UK country."""
    loc = location.strip().lower()
    if not loc:
        return False
    has_explicit_uk = bool(EXPLICIT_UK_RE.search(loc))
    # Reject US / non-UK EU / APAC locations (even if paired with "Remote") unless UK is explicitly included
    if NON_UK_COUNTRY_RE.search(loc) and not has_explicit_uk:
        return False
    # Accept UK / United Kingdom / EMEA / Europe paired with Remote in any word order (e.g., "Remote - EMEA", "Europe Remote")
    if REMOTE_WORD_RE.search(loc) and REMOTE_TARGET_REGION_RE.search(loc):
        return True
    return has_explicit_uk or any(tok.lower() in loc for tok in allowed_locations)


def normalise_uk_location(location: str) -> str:
    """Collapse verbose multi-country ATS location strings into clean UK display text."""
    raw = location.strip()
    if not raw:
        return "United Kingdom"
    # Keep short single-city / clean UK strings as-is (e.g. "London", "Bristol, UK", "London / UK Remote")
    if len(raw) <= 32 and raw.count(",") <= 1:
        return raw

    low = raw.lower()
    is_remote = "remote" in low
    for city in ("London", "Bristol", "Cambridge"):
        if city.lower() in low:
            return f"{city} / Remote" if is_remote else city
    if "united kingdom" in low or re.search(r"\buk\b", low):
        return "UK Remote" if is_remote else "United Kingdom"
    if is_remote and "emea" in low:
        return "EMEA Remote"
    if is_remote and "europe" in low:
        return "Europe Remote"
    return raw.split(",")[0].strip()


def is_excluded_title(title: str, profile: CandidateProfile) -> bool:
    """Fast pre-filter to drop non-engineering or executive roles before scoring."""
    # Allow "Member of Technical Staff" (frontier AI lab standard title) without tripping "staff "
    t = title.lower().replace("member of technical staff", "mts")
    return any(kw in t for kw in profile.exclude_title_keywords)


def score_raw_job(job: RawATSJob, profile: CandidateProfile) -> JobCandidate:
    """Compute deterministic rubric raw_score, effective_score, matched tech stack, and regex KO flags."""
    title_low = job.title.lower()
    jd_low = job.jd_text.lower()
    full_blob = f"{job.title}\n{job.jd_text}"

    # 1. Skill matching (drives both score and email tech-stack subline)
    matched_core: list[str] = []
    for name, patterns in profile.core_skills.items():
        if any(re.search(pat, full_blob, flags=re.IGNORECASE) for pat in patterns):
            matched_core.append(name)

    matched_sec: list[str] = []
    for name, patterns in profile.secondary_skills.items():
        if any(re.search(pat, full_blob, flags=re.IGNORECASE) for pat in patterns):
            matched_sec.append(name)

    # Cap displayed tech stack to top 6 clean skills for the email subline
    matched_all = matched_core + [s for s in matched_sec if s not in matched_core]
    tech_stack_str = ", ".join(matched_all[:6])

    # 2. Raw score (0-100): Core skills (55) + Secondary skills (15) + Title fit (20) + Location (10)
    core_ratio = min(1.0, len(matched_core) / 4.5)
    sec_ratio = min(1.0, len(matched_sec) / 4.0)

    title_hits = sum(1 for kw in profile.target_title_keywords if kw in title_low)
    title_score = 20.0 if title_hits >= 2 else (16.0 if title_hits == 1 else 6.0)
    loc_score = 10.0 if is_uk_or_target_location(job.location, profile.allowed_locations) else 0.0

    raw_score = round(min(98.0, core_ratio * 55.0 + sec_ratio * 15.0 + title_score + loc_score), 1)

    # 3. Potential KO detection (intentionally conservative; Stage 2 Gemini audits false positives!)
    ko_flags: list[str] = []
    ko_evidence: list[str] = []
    penalty = 0.0

    # Seniority / YoE check
    is_senior_title = any(kw in title_low for kw in profile.senior_title_keywords)
    yoe_matches = [int(m) for m in re.findall(r"\b(\d{1,2})\s*\+?\s*(?:to\s+\d+\s+)?years?(?:\s+of)?\s+(?:commercial\s+|professional\s+|industry\s+|relevant\s+)?experience\b", jd_low)]
    high_yoe = [y for y in yoe_matches if y > profile.max_yoe_required and y <= 15]
    if is_senior_title or high_yoe:
        ko_flags.append("Seniority/YoE")
        ev = []
        if is_senior_title:
            ev.append(f"title='{job.title}'")
        if high_yoe:
            ev.append(f"JD mentions {min(high_yoe)}+ yrs")
        ko_evidence.append("Seniority/YoE: " + ", ".join(ev))
        penalty += 22.0 if (is_senior_title and high_yoe) else 15.0

    # CS/STEM degree check
    if not profile.has_cs_degree and re.search(
        r"\b(?:bachelor|bsc|beng|msc|phd|degree)\s+(?:in\s+)?(?:computer\s+science|cs|stem|mathematics|engineering)\b",
        jd_low,
    ):
        ko_flags.append("CS/STEM Degree")
        ko_evidence.append("JD mentions CS/STEM degree")
        penalty += 18.0

    # Security clearance check
    if not profile.has_security_clearance and re.search(
        r"\b(?:active\s+(?:sc|dv)\s+clearance|must\s+(?:hold|have)\s+(?:sc|dv)\s+clearance|security\s+cleared)\b",
        jd_low,
    ):
        ko_flags.append("Security Clearance")
        ko_evidence.append("Active SC/DV clearance mentioned")
        penalty += 35.0

    # Location mismatch
    if loc_score == 0.0:
        ko_flags.append("Non-Target Location")
        ko_evidence.append(f"Location '{job.location}' outside target UK regions")
        penalty += 35.0

    effective_score = round(max(0.0, raw_score - penalty), 1)

    return JobCandidate(
        company=job.company,
        title=job.title,
        location=normalise_uk_location(job.location),
        url=job.url,
        vertical=job.vertical,
        jd_text=job.jd_text,
        raw_score=raw_score,
        effective_score=effective_score,
        regex_ko_flags="; ".join(ko_flags) if ko_flags else "None",
        regex_ko_evidence=" | ".join(ko_evidence),
        matched_skills=tech_stack_str,
    )
