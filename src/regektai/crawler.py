"""Stage 1a: Official Public ATS & Curated Feed Crawler (Ashby, Greenhouse, Lever, Workable, Pinpoint, SmartRecruiters, Teamtailor, Recruitee, Personio, HN, Remotive)."""

from __future__ import annotations

import html
import json
import re
import threading
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Literal
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import yaml
from pydantic import BaseModel

from regektai.profile import CandidateProfile
from regektai.scorer import RawATSJob, is_excluded_title, is_uk_or_target_location

USER_AGENT = "RegektAI/0.3 (+https://github.com/RegektAI)"
TEAMTAILOR_LOC_NS = "https://teamtailor.com/locations"
# Bound concurrent Workable API calls so 64-worker crawls do not trip Workable 429 rate limits
_WORKABLE_SEMAPHORE = threading.Semaphore(4)
HN_LOCATION_HINT_RE = re.compile(
    r"\b(?:remote|london|uk|united kingdom|bristol|cambridge|emea|europe|us|usa|nyc|sf|san francisco|berlin|paris|canada|onsite|hybrid)\b",
    re.IGNORECASE,
)


class BoardTarget(BaseModel):
    company: str
    ats: Literal[
        "ashby",
        "greenhouse",
        "lever",
        "workable",
        "pinpoint",
        "smartrecruiters",
        "teamtailor",
        "recruitee",
        "personio",
        "rippling",
        "bamboohr",
        "hn_hiring",
        "remotive",
        "web_search_direct",
        "google_jobs",
        "google_careers",
        "amazon_jobs",
        "apple_jobs",
        "netflix_jobs",
        "sitemap_careers",
    ]
    slug: str
    vertical: Literal["previous_job_parity", "junior_ai", "ai_startup"]


def strip_html(raw: str) -> str:
    """Convert ATS HTML job descriptions to clean plain text."""
    if not raw:
        return ""
    text = html.unescape(raw)
    text = re.sub(r"<(?:br|p|div|li|h[1-6])\b[^>]*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _fetch_text(
    url: str,
    *,
    timeout: float = 12.0,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> str:
    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json, application/xml, text/xml;q=0.9, */*;q=0.8"}
    if headers:
        req_headers.update(headers)
    req = Request(url, data=data, headers=req_headers)
    with urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return resp.read().decode("utf-8", errors="replace")


def _fetch_json(
    url: str,
    timeout: float = 12.0,
    *,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> Any:
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    return json.loads(_fetch_text(url, timeout=timeout, data=data, headers=req_headers))


def parse_ashby_payload(board: BoardTarget, payload: dict[str, Any]) -> list[RawATSJob]:
    jobs: list[RawATSJob] = []
    for item in payload.get("jobs", []):
        title = str(item.get("title", "")).strip()
        loc = str(item.get("location", "") or item.get("locationName", "")).strip()
        secondary = item.get("secondaryLocations") or []
        if secondary and isinstance(secondary, list):
            extra_locs = [str(s.get("location", "")) for s in secondary if isinstance(s, dict) and s.get("location")]
            if extra_locs:
                loc = ", ".join([loc, *extra_locs]) if loc else ", ".join(extra_locs)
        url = str(item.get("jobUrl", "") or item.get("applyUrl", "")).strip()
        jd = strip_html(str(item.get("descriptionHtml", "") or item.get("descriptionPlain", "")))
        if title and url:
            jobs.append(
                RawATSJob(
                    company=board.company,
                    title=title,
                    location=loc or "Unknown",
                    url=url,
                    vertical=board.vertical,
                    ats_source="ashby",
                    jd_text=jd,
                )
            )
    return jobs


def parse_greenhouse_payload(board: BoardTarget, payload: dict[str, Any]) -> list[RawATSJob]:
    jobs: list[RawATSJob] = []
    for item in payload.get("jobs", []):
        title = str(item.get("title", "")).strip()
        loc_obj = item.get("location") or {}
        loc = str(loc_obj.get("name", "") if isinstance(loc_obj, dict) else loc_obj).strip()
        url = str(item.get("absolute_url", "")).strip()
        jd = strip_html(str(item.get("content", "")))
        if title and url:
            jobs.append(
                RawATSJob(
                    company=board.company,
                    title=title,
                    location=loc or "Unknown",
                    url=url,
                    vertical=board.vertical,
                    ats_source="greenhouse",
                    jd_text=jd,
                )
            )
    return jobs


def parse_lever_payload(board: BoardTarget, payload: list[dict[str, Any]]) -> list[RawATSJob]:
    jobs: list[RawATSJob] = []
    for item in payload:
        title = str(item.get("text", "")).strip()
        cats = item.get("categories") or {}
        loc = str(cats.get("location", "")).strip()
        if item.get("workplaceType") == "remote" and "remote" not in loc.lower():
            loc = f"{loc} (Remote)" if loc else "Remote"
        url = str(item.get("hostedUrl", "") or item.get("applyUrl", "")).strip()
        jd_parts = [
            strip_html(str(item.get("description", ""))),
            strip_html(str(item.get("additional", ""))),
        ]
        for lst in item.get("lists", []) or []:
            if isinstance(lst, dict):
                jd_parts.append(str(lst.get("text", "")))
                jd_parts.append(strip_html(str(lst.get("content", ""))))
        jd = "\n\n".join(p for p in jd_parts if p)
        if title and url:
            jobs.append(
                RawATSJob(
                    company=board.company,
                    title=title,
                    location=loc or "Unknown",
                    url=url,
                    vertical=board.vertical,
                    ats_source="lever",
                    jd_text=jd,
                )
            )
    return jobs


def _format_workable_location(item: dict[str, Any]) -> str:
    parts: list[str] = []
    locs = item.get("locations") or []
    if isinstance(locs, list) and locs:
        for loc in locs:
            if not isinstance(loc, dict):
                continue
            pieces = [str(loc.get(k) or "").strip() for k in ("city", "region", "country")]
            label = ", ".join(p for p in pieces if p)
            if label and label not in parts:
                parts.append(label)
    if not parts and isinstance(item.get("location"), dict):
        loc = item["location"]
        pieces = [str(loc.get(k) or "").strip() for k in ("city", "region", "country")]
        label = ", ".join(p for p in pieces if p)
        if label:
            parts.append(label)
    loc_str = " / ".join(parts)
    is_remote = bool(item.get("remote")) or str(item.get("workplace") or "").lower() == "remote"
    if is_remote and "remote" not in loc_str.lower():
        loc_str = f"{loc_str} (Remote)" if loc_str else "Remote"
    return loc_str or "Unknown"


def parse_workable_payload(
    board: BoardTarget,
    items: list[dict[str, Any]],
    details_by_shortcode: dict[str, dict[str, Any]] | None = None,
) -> list[RawATSJob]:
    details = details_by_shortcode or {}
    jobs: list[RawATSJob] = []
    for item in items:
        title = str(item.get("title", "")).strip()
        shortcode = str(item.get("shortcode", "")).strip()
        if not title or not shortcode:
            continue
        url = str(item.get("url") or f"https://apply.workable.com/{board.slug}/j/{shortcode}/").strip()
        loc = _format_workable_location(item)
        det = details.get(shortcode) or item
        jd_parts = [
            strip_html(str(det.get("description") or "")),
            strip_html(str(det.get("requirements") or "")),
            strip_html(str(det.get("benefits") or "")),
        ]
        jd = "\n\n".join(p for p in jd_parts if p)
        jobs.append(
            RawATSJob(
                company=board.company,
                title=title,
                location=loc,
                url=url,
                vertical=board.vertical,
                ats_source="workable",
                jd_text=jd,
            )
        )
    return jobs


def parse_pinpoint_payload(board: BoardTarget, payload: dict[str, Any]) -> list[RawATSJob]:
    jobs: list[RawATSJob] = []
    for item in payload.get("data", []) or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title", "")).strip()
        url = str(item.get("url", "")).strip()
        if not title or not url:
            continue
        loc_obj = item.get("location") or {}
        loc_parts = []
        if isinstance(loc_obj, dict):
            for key in ("name", "city", "province"):
                val = str(loc_obj.get(key) or "").strip()
                if val and val not in loc_parts:
                    loc_parts.append(val)
        loc = ", ".join(loc_parts)
        workplace = str(item.get("workplace_type") or "").lower()
        if workplace == "remote" and "remote" not in loc.lower():
            loc = f"{loc} (Remote)" if loc else "Remote"
        jd_parts = [
            strip_html(str(item.get("description") or "")),
            strip_html(str(item.get("key_responsibilities") or "")),
            strip_html(str(item.get("skills_knowledge_expertise") or "")),
            strip_html(str(item.get("benefits") or "")),
        ]
        jd = "\n\n".join(p for p in jd_parts if p)
        jobs.append(
            RawATSJob(
                company=board.company,
                title=title,
                location=loc or "Unknown",
                url=url,
                vertical=board.vertical,
                ats_source="pinpoint",
                jd_text=jd,
            )
        )
    return jobs


def _format_smartrecruiters_location(item: dict[str, Any]) -> str:
    loc_obj = item.get("location") or {}
    if not isinstance(loc_obj, dict):
        return "Unknown"
    full = str(loc_obj.get("fullLocation") or "").strip()
    if full:
        loc = re.sub(r"\s*,\s*,\s*", ", ", full).strip(" ,")
    else:
        pieces = [str(loc_obj.get(k) or "").strip() for k in ("city", "region", "country")]
        loc = ", ".join(p for p in pieces if p)
    if loc_obj.get("remote") and "remote" not in loc.lower():
        loc = f"{loc} (Remote)" if loc else "Remote"
    elif loc_obj.get("hybrid") and "hybrid" not in loc.lower():
        loc = f"{loc} (Hybrid)" if loc else "Hybrid"
    return loc or "Unknown"


def parse_smartrecruiters_payload(
    board: BoardTarget,
    items: list[dict[str, Any]],
    details_by_id: dict[str, dict[str, Any]] | None = None,
) -> list[RawATSJob]:
    details = details_by_id or {}
    jobs: list[RawATSJob] = []
    for item in items:
        title = str(item.get("name", "")).strip()
        job_id = str(item.get("id", "")).strip()
        if not title or not job_id:
            continue
        det = details.get(job_id) or {}
        url = str(
            det.get("postingUrl")
            or det.get("applyUrl")
            or f"https://jobs.smartrecruiters.com/{board.slug}/{job_id}"
        ).strip()
        loc = _format_smartrecruiters_location(item)
        sections = (det.get("jobAd") or {}).get("sections") or {}
        jd_parts = []
        for sec_key in ("companyDescription", "jobDescription", "qualifications", "additionalInformation"):
            sec = sections.get(sec_key)
            if isinstance(sec, dict) and sec.get("text"):
                jd_parts.append(strip_html(str(sec["text"])))
        jd = "\n\n".join(p for p in jd_parts if p)
        jobs.append(
            RawATSJob(
                company=board.company,
                title=title,
                location=loc,
                url=url,
                vertical=board.vertical,
                ats_source="smartrecruiters",
                jd_text=jd,
            )
        )
    return jobs


def parse_teamtailor_rss(board: BoardTarget, xml_text: str) -> list[RawATSJob]:
    jobs: list[RawATSJob] = []
    root = ET.fromstring(xml_text)
    ns_locs = f"{{{TEAMTAILOR_LOC_NS}}}locations"
    ns_loc = f"{{{TEAMTAILOR_LOC_NS}}}location"
    ns_city = f"{{{TEAMTAILOR_LOC_NS}}}city"
    ns_country = f"{{{TEAMTAILOR_LOC_NS}}}country"
    ns_name = f"{{{TEAMTAILOR_LOC_NS}}}name"

    for item in root.findall("./channel/item"):
        title = (item.findtext("title") or "").strip()
        url = (item.findtext("link") or "").strip()
        if not title or not url:
            continue
        loc_labels: list[str] = []
        locs_el = item.find(ns_locs)
        if locs_el is not None:
            for loc_el in locs_el.findall(ns_loc):
                city = (loc_el.findtext(ns_city) or "").strip()
                country = (loc_el.findtext(ns_country) or "").strip()
                name = (loc_el.findtext(ns_name) or "").strip()
                pieces = [p for p in (city or name, country) if p]
                label = ", ".join(pieces)
                if label and label not in loc_labels:
                    loc_labels.append(label)
        loc = " / ".join(loc_labels)
        remote_status = (item.findtext("remoteStatus") or "").strip().lower()
        if remote_status in {"fully", "remote"} and "remote" not in loc.lower():
            loc = f"{loc} (Remote)" if loc else "Remote"
        jd = strip_html(item.findtext("description") or "")
        jobs.append(
            RawATSJob(
                company=board.company,
                title=title,
                location=loc or "Unknown",
                url=url,
                vertical=board.vertical,
                ats_source="teamtailor",
                jd_text=jd,
            )
        )
    return jobs


def _fetch_workable_jobs(
    board: BoardTarget,
    timeout: float,
    *,
    profile: CandidateProfile | None = None,
    allowed_locations: list[str] | None = None,
) -> list[RawATSJob]:
    base_url = f"https://apply.workable.com/api/v3/accounts/{board.slug}/jobs"
    all_items: list[dict[str, Any]] = []
    token: str | None = None
    for _ in range(8):
        payload: dict[str, Any] = {"query": "", "location": [], "department": [], "worktype": [], "remote": []}
        if token:
            payload["token"] = token
        res = _fetch_json(
            base_url,
            timeout=timeout,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        results = res.get("results") or []
        all_items.extend(results)
        token = res.get("nextPage")
        if not token or not results:
            break

    candidate_items: list[dict[str, Any]] = []
    for item in all_items:
        title = str(item.get("title", "")).strip()
        if not title:
            continue
        loc = _format_workable_location(item)
        if profile is not None and is_excluded_title(title, profile):
            continue
        if allowed_locations is not None and not is_uk_or_target_location(loc, allowed_locations):
            continue
        candidate_items.append(item)

    details: dict[str, dict[str, Any]] = {}
    for item in candidate_items[:40]:
        sc = str(item.get("shortcode", "")).strip()
        if not sc:
            continue
        try:
            details[sc] = _fetch_json(
                f"https://apply.workable.com/api/v2/accounts/{board.slug}/jobs/{sc}",
                timeout=timeout,
            )
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError):
            continue
    return parse_workable_payload(board, candidate_items, details)


def _fetch_smartrecruiters_jobs(
    board: BoardTarget,
    timeout: float,
    *,
    profile: CandidateProfile | None = None,
    allowed_locations: list[str] | None = None,
) -> list[RawATSJob]:
    all_items: list[dict[str, Any]] = []
    offset = 0
    limit = 100
    for _ in range(5):
        url = f"https://api.smartrecruiters.com/v1/companies/{board.slug}/postings?limit={limit}&offset={offset}"
        res = _fetch_json(url, timeout=timeout)
        batch = res.get("content") or []
        all_items.extend(batch)
        total = int(res.get("totalFound") or 0)
        offset += len(batch)
        if not batch or offset >= total:
            break

    candidate_items: list[dict[str, Any]] = []
    for item in all_items:
        title = str(item.get("name", "")).strip()
        if not title:
            continue
        loc = _format_smartrecruiters_location(item)
        if profile is not None and is_excluded_title(title, profile):
            continue
        if allowed_locations is not None and not is_uk_or_target_location(loc, allowed_locations):
            continue
        candidate_items.append(item)

    details: dict[str, dict[str, Any]] = {}
    for item in candidate_items[:40]:
        job_id = str(item.get("id", "")).strip()
        ref = str(item.get("ref") or f"https://api.smartrecruiters.com/v1/companies/{board.slug}/postings/{job_id}")
        if not job_id:
            continue
        try:
            details[job_id] = _fetch_json(ref, timeout=timeout)
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError):
            continue
    return parse_smartrecruiters_payload(board, candidate_items, details)


def parse_recruitee_payload(board: BoardTarget, payload: dict[str, Any]) -> list[RawATSJob]:
    jobs: list[RawATSJob] = []
    for item in payload.get("offers", []) or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title", "")).strip()
        url = str(item.get("careers_url") or item.get("url") or "").strip()
        if not title or not url:
            continue
        loc = str(item.get("location") or "").strip()
        if not loc:
            pieces = [str(item.get(k) or "").strip() for k in ("city", "country")]
            loc = ", ".join(p for p in pieces if p)
        if item.get("remote") and "remote" not in loc.lower():
            loc = f"{loc} (Remote)" if loc else "Remote"
        jd_parts = [
            strip_html(str(item.get("description") or "")),
            strip_html(str(item.get("requirements") or "")),
        ]
        jd = "\n\n".join(p for p in jd_parts if p)
        jobs.append(
            RawATSJob(
                company=board.company,
                title=title,
                location=loc or "Unknown",
                url=url,
                vertical=board.vertical,
                ats_source="recruitee",
                jd_text=jd,
            )
        )
    return jobs


def parse_personio_xml(board: BoardTarget, xml_text: str) -> list[RawATSJob]:
    jobs: list[RawATSJob] = []
    root = ET.fromstring(xml_text)
    for pos in root.findall(".//position"):
        title = (pos.findtext("name") or "").strip()
        pos_id = (pos.findtext("id") or "").strip()
        if not title or not pos_id:
            continue
        url = (pos.findtext("applyUrl") or "").strip() or f"https://{board.slug}.jobs.personio.de/job/{pos_id}"
        locs: list[str] = []
        office = (pos.findtext("office") or "").strip()
        if office:
            locs.append(office)
        for extra in pos.findall("./additionalOffices/office"):
            txt = (extra.text or "").strip()
            if txt and txt not in locs:
                locs.append(txt)
        loc = " / ".join(locs) or "Unknown"
        jd_parts: list[str] = []
        for desc in pos.findall("./jobDescriptions/jobDescription"):
            heading = (desc.findtext("name") or "").strip()
            val = strip_html(desc.findtext("value") or "")
            if val:
                jd_parts.append(f"{heading}\n{val}" if heading else val)
        jd = "\n\n".join(jd_parts)
        jobs.append(
            RawATSJob(
                company=board.company,
                title=title,
                location=loc,
                url=url,
                vertical=board.vertical,
                ats_source="personio",
                jd_text=jd,
            )
        )
    return jobs


def parse_hn_hiring_comments(
    board: BoardTarget,
    hits: list[dict[str, Any]],
    *,
    story_id: str | int | None = None,
) -> list[RawATSJob]:
    jobs: list[RawATSJob] = []
    sid_str = str(story_id) if story_id is not None else None
    for hit in hits:
        if sid_str is not None and str(hit.get("parent_id", "")) != sid_str:
            continue
        raw_html = str(hit.get("comment_text") or "")
        if not raw_html:
            continue
        text = strip_html(raw_html)
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if not lines:
            continue
        header = lines[0]
        parts = [p.strip() for p in header.split("|") if p.strip()]
        if len(parts) < 2:
            continue
        company = parts[0][:80]
        # Identify location segments vs role title from pipe-separated HN header
        loc_parts = [p for p in parts[1:] if HN_LOCATION_HINT_RE.search(p)]
        role_parts = [p for p in parts[1:] if p not in loc_parts and not p.lower().startswith("http")]
        title = (role_parts[0] if role_parts else parts[1])[:120]
        location = " | ".join(loc_parts)[:120] if loc_parts else "Unknown"
        obj_id = str(hit.get("objectID") or "").strip()
        if not obj_id or not company or not title:
            continue
        url = f"https://news.ycombinator.com/item?id={obj_id}"
        jobs.append(
            RawATSJob(
                company=company,
                title=title,
                location=location,
                url=url,
                vertical=board.vertical,
                ats_source="hn_hiring",
                jd_text=text,
            )
        )
    return jobs


def parse_remotive_payload(board: BoardTarget, payload: dict[str, Any]) -> list[RawATSJob]:
    jobs: list[RawATSJob] = []
    for item in payload.get("jobs", []) or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title", "")).strip()
        company = str(item.get("company_name") or board.company).strip()
        url = str(item.get("url", "")).strip()
        if not title or not url:
            continue
        loc = str(item.get("candidate_required_location") or "").strip()
        if loc and "remote" not in loc.lower():
            loc = f"{loc} (Remote)"
        elif not loc:
            loc = "Remote"
        jd = strip_html(str(item.get("description") or ""))
        jobs.append(
            RawATSJob(
                company=company,
                title=title,
                location=loc,
                url=url,
                vertical=board.vertical,
                ats_source="remotive",
                jd_text=jd,
            )
        )
    return jobs


def _fetch_hn_hiring_jobs(board: BoardTarget, timeout: float) -> list[RawATSJob]:
    story_url = (
        "https://hn.algolia.com/api/v1/search_by_date"
        "?query=%22Ask+HN:+Who+is+hiring?%22&tags=story,author_whoishiring&hitsPerPage=1"
    )
    story_res = _fetch_json(story_url, timeout=timeout)
    story_hits = story_res.get("hits") or []
    if not story_hits:
        return []
    story_id = story_hits[0].get("objectID")
    if not story_id:
        return []
    comments_url = (
        f"https://hn.algolia.com/api/v1/search_by_date?tags=comment,story_{story_id}&hitsPerPage=300"
    )
    comments_res = _fetch_json(comments_url, timeout=timeout)
    return parse_hn_hiring_comments(board, comments_res.get("hits") or [], story_id=story_id)


def parse_rippling_payload(
    board: BoardTarget,
    items: list[dict[str, Any]],
    details: dict[str, dict[str, Any]] | None = None,
) -> list[RawATSJob]:
    """Parse Rippling ATS public JSON job list + optional per-job detail payloads."""
    details = details or {}
    jobs: list[RawATSJob] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("name") or "").strip()
        uid = str(item.get("uuid") or "").strip()
        url = str(item.get("url") or (f"https://ats.rippling.com/{board.slug}/jobs/{uid}" if uid else "")).strip()
        if not title or not url:
            continue
        wl = item.get("workLocation") or {}
        loc = str(wl.get("label") or "").strip() if isinstance(wl, dict) else str(wl or "").strip()
        det = details.get(uid) or {}
        raw_desc = det.get("description") or item.get("description") or ""
        if isinstance(raw_desc, dict):
            jd_parts = [strip_html(str(v)) for v in raw_desc.values() if v]
            jd = "\n\n".join(p for p in jd_parts if p)
        else:
            jd = strip_html(str(raw_desc))
        jobs.append(
            RawATSJob(
                company=board.company,
                title=title,
                location=loc or "Unknown",
                url=url,
                vertical=board.vertical,
                ats_source="rippling",
                jd_text=jd,
            )
        )
    return jobs


def _fetch_rippling_jobs(
    board: BoardTarget,
    timeout: float,
    *,
    profile: CandidateProfile | None = None,
    allowed_locations: list[str] | None = None,
) -> list[RawATSJob]:
    url = f"https://api.rippling.com/platform/api/ats/v1/board/{board.slug}/jobs"
    items = _fetch_json(url, timeout=timeout)
    if not isinstance(items, list):
        return []
    candidate_items: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("name") or "").strip()
        if not title:
            continue
        wl = item.get("workLocation") or {}
        loc = str(wl.get("label") or "").strip() if isinstance(wl, dict) else ""
        if profile is not None and is_excluded_title(title, profile):
            continue
        if allowed_locations is not None and not is_uk_or_target_location(loc, allowed_locations):
            continue
        candidate_items.append(item)

    details: dict[str, dict[str, Any]] = {}
    for item in candidate_items[:40]:
        uid = str(item.get("uuid") or "").strip()
        if not uid:
            continue
        try:
            details[uid] = _fetch_json(
                f"https://api.rippling.com/platform/api/ats/v1/board/{board.slug}/jobs/{uid}",
                timeout=timeout,
            )
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError):
            continue
    return parse_rippling_payload(board, candidate_items, details)


def _format_bamboohr_location(item: dict[str, Any]) -> str:
    loc_obj = item.get("location") or {}
    ats_loc = item.get("atsLocation") or {}
    parts: list[str] = []
    for src in (loc_obj, ats_loc):
        if isinstance(src, dict):
            for k in ("city", "state", "province", "country"):
                val = str(src.get(k) or "").strip()
                if val and val not in parts:
                    parts.append(val)
    loc = ", ".join(parts)
    if item.get("isRemote") and "remote" not in loc.lower():
        loc = f"{loc} (Remote)" if loc else "Remote"
    return loc or "Unknown"


def parse_bamboohr_payload(
    board: BoardTarget,
    items: list[dict[str, Any]],
    details: dict[str, dict[str, Any]] | None = None,
) -> list[RawATSJob]:
    """Parse BambooHR public /careers/list + optional /careers/{id}/detail payloads."""
    details = details or {}
    jobs: list[RawATSJob] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("jobOpeningName") or "").strip()
        jid = str(item.get("id") or "").strip()
        if not title or not jid:
            continue
        det = details.get(jid) or {}
        opening = (det.get("result") or {}).get("jobOpening") if isinstance(det.get("result"), dict) else det
        if not isinstance(opening, dict):
            opening = {}
        url = str(opening.get("jobOpeningShareUrl") or f"https://{board.slug}.bamboohr.com/careers/{jid}").strip()
        loc = _format_bamboohr_location(item)
        jd = strip_html(str(opening.get("description") or ""))
        jobs.append(
            RawATSJob(
                company=board.company,
                title=title,
                location=loc,
                url=url,
                vertical=board.vertical,
                ats_source="bamboohr",
                jd_text=jd,
            )
        )
    return jobs


def _fetch_bamboohr_jobs(
    board: BoardTarget,
    timeout: float,
    *,
    profile: CandidateProfile | None = None,
    allowed_locations: list[str] | None = None,
) -> list[RawATSJob]:
    payload = _fetch_json(f"https://{board.slug}.bamboohr.com/careers/list", timeout=timeout)
    items = (payload.get("result") if isinstance(payload, dict) else []) or []
    candidate_items: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("jobOpeningName") or "").strip()
        if not title:
            continue
        loc = _format_bamboohr_location(item)
        if profile is not None and is_excluded_title(title, profile):
            continue
        if allowed_locations is not None and not is_uk_or_target_location(loc, allowed_locations):
            continue
        candidate_items.append(item)

    details: dict[str, dict[str, Any]] = {}
    for item in candidate_items[:40]:
        jid = str(item.get("id") or "").strip()
        if not jid:
            continue
        try:
            details[jid] = _fetch_json(
                f"https://{board.slug}.bamboohr.com/careers/{jid}/detail",
                timeout=timeout,
            )
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError):
            continue
    return parse_bamboohr_payload(board, candidate_items, details)


def fetch_board_jobs(
    board: BoardTarget,
    timeout: float = 12.0,
    *,
    profile: CandidateProfile | None = None,
    allowed_locations: list[str] | None = None,
) -> tuple[list[RawATSJob], str | None]:
    """Fetch and normalise all open roles from a single public ATS board or curated feed."""
    try:
        if board.ats == "ashby":
            url = f"https://api.ashbyhq.com/posting-api/job-board/{board.slug}"
            return parse_ashby_payload(board, _fetch_json(url, timeout=timeout)), None
        if board.ats == "greenhouse":
            url = f"https://boards-api.greenhouse.io/v1/boards/{board.slug}/jobs?content=true"
            return parse_greenhouse_payload(board, _fetch_json(url, timeout=timeout)), None
        if board.ats == "lever":
            if board.slug.startswith("eu:"):
                eu_slug = board.slug.split(":", 1)[1]
                url = f"https://api.eu.lever.co/v0/postings/{eu_slug}?mode=json"
            else:
                url = f"https://api.lever.co/v0/postings/{board.slug}?mode=json"
            return parse_lever_payload(board, _fetch_json(url, timeout=timeout)), None
        if board.ats == "workable":
            with _WORKABLE_SEMAPHORE:
                return _fetch_workable_jobs(
                    board, timeout=timeout, profile=profile, allowed_locations=allowed_locations
                ), None
        if board.ats == "pinpoint":
            url = f"https://{board.slug}.pinpointhq.com/postings.json"
            return parse_pinpoint_payload(board, _fetch_json(url, timeout=timeout)), None
        if board.ats == "smartrecruiters":
            return _fetch_smartrecruiters_jobs(
                board, timeout=timeout, profile=profile, allowed_locations=allowed_locations
            ), None
        if board.ats == "teamtailor":
            host = board.slug if "." in board.slug else f"{board.slug}.teamtailor.com"
            url = f"https://{host}/jobs.rss"
            return parse_teamtailor_rss(board, _fetch_text(url, timeout=timeout)), None
        if board.ats == "recruitee":
            url = f"https://{board.slug}.recruitee.com/api/offers/"
            return parse_recruitee_payload(board, _fetch_json(url, timeout=timeout)), None
        if board.ats == "personio":
            url = f"https://{board.slug}.jobs.personio.de/xml"
            return parse_personio_xml(board, _fetch_text(url, timeout=timeout)), None
        if board.ats == "rippling":
            return _fetch_rippling_jobs(
                board, timeout=timeout, profile=profile, allowed_locations=allowed_locations
            ), None
        if board.ats == "bamboohr":
            return _fetch_bamboohr_jobs(
                board, timeout=timeout, profile=profile, allowed_locations=allowed_locations
            ), None
        if board.ats == "hn_hiring":
            return _fetch_hn_hiring_jobs(board, timeout=timeout), None
        if board.ats == "remotive":
            url = f"https://remotive.com/api/remote-jobs?category={board.slug}"
            return parse_remotive_payload(board, _fetch_json(url, timeout=timeout)), None
        if board.ats == "web_search_direct":
            from regektai.web_search import search_direct_company_jobs

            return search_direct_company_jobs(vertical=board.vertical, timeout=timeout)
        if board.ats == "google_jobs":
            from regektai.google_jobs import search_google_jobs

            return search_google_jobs(vertical=board.vertical, timeout=timeout)
        if board.ats == "google_careers":
            from regektai.self_hosted import fetch_google_careers_jobs

            return fetch_google_careers_jobs(vertical=board.vertical, timeout=timeout)
        if board.ats == "amazon_jobs":
            from regektai.self_hosted import fetch_amazon_jobs

            return fetch_amazon_jobs(vertical=board.vertical, timeout=timeout)
        if board.ats == "apple_jobs":
            from regektai.self_hosted import fetch_apple_jobs

            return fetch_apple_jobs(vertical=board.vertical, timeout=timeout)
        if board.ats == "netflix_jobs":
            from regektai.self_hosted import fetch_netflix_jobs

            return fetch_netflix_jobs(vertical=board.vertical, timeout=timeout)
        if board.ats == "sitemap_careers":
            from regektai.sitemap_careers import fetch_sitemap_careers_jobs

            return fetch_sitemap_careers_jobs(
                company=board.company,
                domain=board.slug,
                vertical=board.vertical,
                timeout=timeout,
            )
        return [], f"Unsupported ATS: {board.ats}"
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, ET.ParseError, OSError) as exc:
        return [], f"{board.company} ({board.ats}:{board.slug}): {exc}"


def load_board_registry(path: str | Path = "config/boards.yaml") -> list[BoardTarget]:
    """Load curated ATS boards from YAML."""
    p = Path(path)
    if not p.exists():
        return []
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return [BoardTarget.model_validate(item) for item in raw.get("boards", [])]


def crawl_boards(
    boards: list[BoardTarget],
    *,
    enabled_verticals: list[str],
    profile: CandidateProfile,
    allowed_locations: list[str],
    max_workers: int = 64,
) -> tuple[list[RawATSJob], list[str]]:
    """Concurrently crawl enabled ATS boards and return UK-filtered engineering roles + non-fatal errors."""
    active_boards = [b for b in boards if b.vertical in enabled_verticals]
    matched_jobs: list[RawATSJob] = []
    errors: list[str] = []

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {
            pool.submit(
                fetch_board_jobs,
                b,
                profile=profile,
                allowed_locations=allowed_locations,
            ): b
            for b in active_boards
        }
        for fut in as_completed(futs):
            jobs, err = fut.result()
            if err:
                errors.append(err)
                continue
            for job in jobs:
                if is_excluded_title(job.title, profile):
                    continue
                if not is_uk_or_target_location(job.location, allowed_locations):
                    continue
                matched_jobs.append(job)

    return matched_jobs, errors
