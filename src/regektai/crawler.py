"""Stage 1a: Official Public ATS Board Crawler (Ashby, Greenhouse, Lever, Workable, Pinpoint, SmartRecruiters, Teamtailor)."""

from __future__ import annotations

import html
import json
import re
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

USER_AGENT = "RegektAI/0.2 (+https://github.com/RegektAI)"
TEAMTAILOR_LOC_NS = "https://teamtailor.com/locations"


class BoardTarget(BaseModel):
    company: str
    ats: Literal["ashby", "greenhouse", "lever", "workable", "pinpoint", "smartrecruiters", "teamtailor"]
    slug: str
    vertical: Literal["gds_parity", "junior_ai", "ai_startup"]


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


def fetch_board_jobs(
    board: BoardTarget,
    timeout: float = 12.0,
    *,
    profile: CandidateProfile | None = None,
    allowed_locations: list[str] | None = None,
) -> tuple[list[RawATSJob], str | None]:
    """Fetch and normalise all open roles from a single public ATS board."""
    try:
        if board.ats == "ashby":
            url = f"https://api.ashbyhq.com/posting-api/job-board/{board.slug}"
            return parse_ashby_payload(board, _fetch_json(url, timeout=timeout)), None
        if board.ats == "greenhouse":
            url = f"https://boards-api.greenhouse.io/v1/boards/{board.slug}/jobs?content=true"
            return parse_greenhouse_payload(board, _fetch_json(url, timeout=timeout)), None
        if board.ats == "lever":
            url = f"https://api.lever.co/v0/postings/{board.slug}?mode=json"
            return parse_lever_payload(board, _fetch_json(url, timeout=timeout)), None
        if board.ats == "workable":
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
    max_workers: int = 16,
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
