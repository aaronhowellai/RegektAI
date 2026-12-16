"""Stage 1a: Official Public ATS & Curated Feed Crawler (Ashby, Greenhouse, Lever, Workable, Pinpoint, SmartRecruiters, Teamtailor, Recruitee, Personio, HN, Remotive)."""

from __future__ import annotations

import html
import json
import re
import threading
import xml.etree.ElementTree as ET
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as wait_futures
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import quote

import yaml
from pydantic import BaseModel, ValidationError

from regektai.http_transport import (
    USER_AGENT,
    ExpectedKind,
    HttpTransport,
    HttpTransportError,
    redact_url_secrets,
)
from regektai.models import RawATSJob, is_valid_https_url, parse_utc_datetime, sanitize_untrusted_text
from regektai.profile import CandidateProfile
from regektai.scorer import is_excluded_title, is_uk_or_target_location

TEAMTAILOR_LOC_NS = "https://teamtailor.com/locations"
MAX_DETAIL_FETCH_ERRORS = 3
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
        "workday",
        "breezy",
        "gem",
        "polymer",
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
    gateway: bool = False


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
    transport: HttpTransport | None = None,
    expected_kind: ExpectedKind | None = None,
) -> str:
    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json, application/xml, text/xml;q=0.9, */*;q=0.8"}
    if headers:
        req_headers.update(headers)
    method = "POST" if data is not None else "GET"
    if transport is not None:
        return transport.request(
            method,
            url,
            headers=req_headers,
            content=data,
            timeout=timeout,
            expected_kind=expected_kind,
            raise_for_status=True,
        ).text
    with HttpTransport() as client:
        return client.request(
            method,
            url,
            headers=req_headers,
            content=data,
            timeout=timeout,
            expected_kind=expected_kind,
            raise_for_status=True,
        ).text


def _fetch_json(
    url: str,
    timeout: float = 12.0,
    *,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    transport: HttpTransport | None = None,
) -> Any:
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    if transport is not None:
        return json.loads(
            _fetch_text(
                url,
                timeout=timeout,
                data=data,
                headers=req_headers,
                transport=transport,
                expected_kind="json",
            )
        )
    return json.loads(
        _fetch_text(
            url,
            timeout=timeout,
            data=data,
            headers=req_headers,
            expected_kind="json",
        )
    )


def parse_ashby_payload(board: BoardTarget, payload: dict[str, Any]) -> list[RawATSJob]:
    jobs: list[RawATSJob] = []
    if not isinstance(payload, dict):
        return jobs
    raw_jobs = payload.get("jobs")
    if not isinstance(raw_jobs, list):
        return jobs
    for item in raw_jobs:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        loc = str(item.get("location") or item.get("locationName") or "").strip()
        secondary = item.get("secondaryLocations") or []
        if secondary and isinstance(secondary, list):
            extra_locs = [str(s.get("location") or "") for s in secondary if isinstance(s, dict) and s.get("location")]
            if extra_locs:
                loc = ", ".join([loc, *extra_locs]) if loc else ", ".join(extra_locs)
        url = str(item.get("jobUrl") or item.get("applyUrl") or "").strip()
        jd = strip_html(str(item.get("descriptionHtml") or item.get("descriptionPlain") or ""))
        posted_at = parse_utc_datetime(item.get("publishedAt"))
        if title and is_valid_https_url(url):
            jobs.append(
                RawATSJob(
                    company=board.company,
                    title=title,
                    location=loc or "Unknown",
                    url=url,
                    vertical=board.vertical,
                    ats_source="ashby",
                    jd_text=jd,
                    posted_at=posted_at,
                )
            )
    return jobs


def parse_greenhouse_payload(board: BoardTarget, payload: dict[str, Any]) -> list[RawATSJob]:
    jobs: list[RawATSJob] = []
    if not isinstance(payload, dict):
        return jobs
    raw_jobs = payload.get("jobs")
    if not isinstance(raw_jobs, list):
        return jobs
    for item in raw_jobs:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        loc_obj = item.get("location")
        loc = str((loc_obj.get("name") or "") if isinstance(loc_obj, dict) else (loc_obj or "")).strip()
        url = str(item.get("absolute_url") or "").strip()
        jd = strip_html(str(item.get("content") or ""))
        posted_at = parse_utc_datetime(item.get("first_published")) or parse_utc_datetime(item.get("updated_at"))
        if title and is_valid_https_url(url):
            jobs.append(
                RawATSJob(
                    company=board.company,
                    title=title,
                    location=loc or "Unknown",
                    url=url,
                    vertical=board.vertical,
                    ats_source="greenhouse",
                    jd_text=jd,
                    posted_at=posted_at,
                )
            )
    return jobs


def parse_lever_payload(board: BoardTarget, payload: list[dict[str, Any]]) -> list[RawATSJob]:
    jobs: list[RawATSJob] = []
    if not isinstance(payload, list):
        return jobs
    for item in payload:
        if not isinstance(item, dict):
            continue
        title = str(item.get("text") or "").strip()
        raw_cats = item.get("categories")
        cats = raw_cats if isinstance(raw_cats, dict) else {}
        loc = str(cats.get("location") or "").strip()
        if item.get("workplaceType") == "remote" and "remote" not in loc.lower():
            loc = f"{loc} (Remote)" if loc else "Remote"
        url = str(item.get("hostedUrl") or item.get("applyUrl") or "").strip()
        jd_parts = [
            strip_html(str(item.get("description") or "")),
            strip_html(str(item.get("additional") or "")),
        ]
        raw_lists = item.get("lists")
        if isinstance(raw_lists, list):
            for lst in raw_lists:
                if isinstance(lst, dict):
                    jd_parts.append(str(lst.get("text") or ""))
                    jd_parts.append(strip_html(str(lst.get("content") or "")))
        jd = "\n\n".join(p for p in jd_parts if p)
        posted_at = parse_utc_datetime(item.get("createdAt"))
        if title and is_valid_https_url(url):
            jobs.append(
                RawATSJob(
                    company=board.company,
                    title=title,
                    location=loc or "Unknown",
                    url=url,
                    vertical=board.vertical,
                    ats_source="lever",
                    jd_text=jd,
                    posted_at=posted_at,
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
    if not isinstance(items, list):
        return jobs
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        shortcode = str(item.get("shortcode") or "").strip()
        if not title or not shortcode:
            continue
        url = str(item.get("url") or f"https://apply.workable.com/{board.slug}/j/{shortcode}/").strip()
        if not is_valid_https_url(url):
            continue
        loc = _format_workable_location(item)
        raw_det = details.get(shortcode)
        det = raw_det if isinstance(raw_det, dict) else item
        jd_parts = [
            strip_html(str(det.get("description") or "")),
            strip_html(str(det.get("requirements") or "")),
            strip_html(str(det.get("benefits") or "")),
        ]
        jd = "\n\n".join(p for p in jd_parts if p)
        posted_at = (
            parse_utc_datetime(item.get("published"))
            or parse_utc_datetime(item.get("published_on"))
            or parse_utc_datetime(det.get("published"))
            or parse_utc_datetime(det.get("published_on"))
        )
        jobs.append(
            RawATSJob(
                company=board.company,
                title=title,
                location=loc,
                url=url,
                vertical=board.vertical,
                ats_source="workable",
                jd_text=jd,
                posted_at=posted_at,
            )
        )
    return jobs


def parse_pinpoint_payload(board: BoardTarget, payload: dict[str, Any]) -> list[RawATSJob]:
    jobs: list[RawATSJob] = []
    if not isinstance(payload, dict):
        return jobs
    raw_data = payload.get("data")
    if not isinstance(raw_data, list):
        return jobs
    for item in raw_data:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        url = str(item.get("url") or "").strip()
        if not title or not is_valid_https_url(url):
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
        posted_at = parse_utc_datetime(item.get("created_at"))
        jobs.append(
            RawATSJob(
                company=board.company,
                title=title,
                location=loc or "Unknown",
                url=url,
                vertical=board.vertical,
                ats_source="pinpoint",
                jd_text=jd,
                posted_at=posted_at,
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
    if not isinstance(items, list):
        return jobs
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("name") or "").strip()
        job_id = str(item.get("id") or "").strip()
        if not title or not job_id:
            continue
        raw_det = details.get(job_id)
        det = raw_det if isinstance(raw_det, dict) else {}
        url = str(
            det.get("postingUrl")
            or det.get("applyUrl")
            or f"https://jobs.smartrecruiters.com/{board.slug}/{job_id}"
        ).strip()
        if not is_valid_https_url(url):
            continue
        loc = _format_smartrecruiters_location(item)
        job_ad = det.get("jobAd")
        raw_sections = job_ad.get("sections") if isinstance(job_ad, dict) else {}
        sections = raw_sections if isinstance(raw_sections, dict) else {}
        jd_parts = []
        for sec_key in ("companyDescription", "jobDescription", "qualifications", "additionalInformation"):
            sec = sections.get(sec_key)
            if isinstance(sec, dict) and sec.get("text"):
                jd_parts.append(strip_html(str(sec["text"])))
        jd = "\n\n".join(p for p in jd_parts if p)
        posted_at = parse_utc_datetime(item.get("releasedDate")) or parse_utc_datetime(det.get("releasedDate"))
        jobs.append(
            RawATSJob(
                company=board.company,
                title=title,
                location=loc,
                url=url,
                vertical=board.vertical,
                ats_source="smartrecruiters",
                jd_text=jd,
                posted_at=posted_at,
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
        if not title or not is_valid_https_url(url):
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
        posted_at = parse_utc_datetime(item.findtext("pubDate"))
        jobs.append(
            RawATSJob(
                company=board.company,
                title=title,
                location=loc or "Unknown",
                url=url,
                vertical=board.vertical,
                ats_source="teamtailor",
                jd_text=jd,
                posted_at=posted_at,
            )
        )
    return jobs


def _fetch_workable_jobs(
    board: BoardTarget,
    timeout: float,
    *,
    profile: CandidateProfile | None = None,
    allowed_locations: list[str] | None = None,
    transport: HttpTransport | None = None,
) -> list[RawATSJob]:
    base_url = f"https://apply.workable.com/api/v3/accounts/{board.slug}/jobs"
    all_items: list[dict[str, Any]] = []
    token: str | None = None
    for _ in range(8):
        payload: dict[str, Any] = {"query": "", "location": [], "department": [], "worktype": [], "remote": []}
        if token:
            payload["token"] = token
        fetch_kwargs: dict[str, Any] = {
            "timeout": timeout,
            "data": json.dumps(payload).encode("utf-8"),
            "headers": {"Content-Type": "application/json"},
        }
        if transport is not None:
            fetch_kwargs["transport"] = transport
        res = _fetch_json(base_url, **fetch_kwargs)
        if not isinstance(res, dict):
            break
        results = res.get("results")
        if not isinstance(results, list):
            break
        all_items.extend(r for r in results if isinstance(r, dict))
        raw_token = res.get("nextPage")
        token = str(raw_token) if raw_token else None
        if not token or not results:
            break

    candidate_items: list[dict[str, Any]] = []
    for item in all_items:
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        loc = _format_workable_location(item)
        if profile is not None and is_excluded_title(title, profile):
            continue
        if allowed_locations is not None and not is_uk_or_target_location(loc, allowed_locations):
            continue
        candidate_items.append(item)

    details: dict[str, dict[str, Any]] = {}
    detail_errors = 0
    for item in candidate_items[:40]:
        sc = str(item.get("shortcode") or "").strip()
        if not sc:
            continue
        try:
            detail_url = f"https://apply.workable.com/api/v2/accounts/{board.slug}/jobs/{quote(sc, safe='')}"
            det_res = (
                _fetch_json(detail_url, timeout=timeout, transport=transport)
                if transport is not None
                else _fetch_json(detail_url, timeout=timeout)
            )
            if isinstance(det_res, dict):
                details[sc] = det_res
        except (HttpTransportError, HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError):
            detail_errors += 1
            if detail_errors >= MAX_DETAIL_FETCH_ERRORS:
                break
            continue
    return parse_workable_payload(board, candidate_items, details)


def _fetch_smartrecruiters_jobs(
    board: BoardTarget,
    timeout: float,
    *,
    profile: CandidateProfile | None = None,
    allowed_locations: list[str] | None = None,
    transport: HttpTransport | None = None,
) -> list[RawATSJob]:
    all_items: list[dict[str, Any]] = []
    offset = 0
    limit = 100
    encoded_slug = quote(board.slug, safe="")
    for _ in range(5):
        url = f"https://api.smartrecruiters.com/v1/companies/{encoded_slug}/postings?limit={limit}&offset={offset}"
        res = _fetch_json(url, timeout=timeout, transport=transport) if transport is not None else _fetch_json(url, timeout=timeout)
        if not isinstance(res, dict):
            break
        batch = res.get("content")
        if not isinstance(batch, list):
            break
        all_items.extend(b for b in batch if isinstance(b, dict))
        try:
            total = int(res.get("totalFound") or 0)
        except (TypeError, ValueError):
            total = 0
        offset += len(batch)
        if not batch or offset >= total:
            break

    candidate_items: list[dict[str, Any]] = []
    for item in all_items:
        title = str(item.get("name") or "").strip()
        if not title:
            continue
        loc = _format_smartrecruiters_location(item)
        if profile is not None and is_excluded_title(title, profile):
            continue
        if allowed_locations is not None and not is_uk_or_target_location(loc, allowed_locations):
            continue
        candidate_items.append(item)

    details: dict[str, dict[str, Any]] = {}
    detail_errors = 0
    for item in candidate_items[:40]:
        job_id = str(item.get("id") or "").strip()
        if not job_id:
            continue
        # Always build canonical SmartRecruiters API URL instead of fetching untrusted item.get("ref")
        canonical_detail_url = (
            f"https://api.smartrecruiters.com/v1/companies/{encoded_slug}/postings/{quote(job_id, safe='')}"
        )
        try:
            det_res = (
                _fetch_json(canonical_detail_url, timeout=timeout, transport=transport)
                if transport is not None
                else _fetch_json(canonical_detail_url, timeout=timeout)
            )
            if isinstance(det_res, dict):
                details[job_id] = det_res
        except (HttpTransportError, HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError):
            detail_errors += 1
            if detail_errors >= MAX_DETAIL_FETCH_ERRORS:
                break
            continue
    return parse_smartrecruiters_payload(board, candidate_items, details)


def parse_recruitee_payload(board: BoardTarget, payload: dict[str, Any]) -> list[RawATSJob]:
    jobs: list[RawATSJob] = []
    if not isinstance(payload, dict):
        return jobs
    raw_offers = payload.get("offers")
    if not isinstance(raw_offers, list):
        return jobs
    for item in raw_offers:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        url = str(item.get("careers_url") or item.get("url") or "").strip()
        if not title or not is_valid_https_url(url):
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
        posted_at = parse_utc_datetime(item.get("published_at")) or parse_utc_datetime(item.get("created_at"))
        jobs.append(
            RawATSJob(
                company=board.company,
                title=title,
                location=loc or "Unknown",
                url=url,
                vertical=board.vertical,
                ats_source="recruitee",
                jd_text=jd,
                posted_at=posted_at,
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
        if not is_valid_https_url(url):
            continue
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
        posted_at = parse_utc_datetime(pos.findtext("createdAt"))
        jobs.append(
            RawATSJob(
                company=board.company,
                title=title,
                location=loc,
                url=url,
                vertical=board.vertical,
                ats_source="personio",
                jd_text=jd,
                posted_at=posted_at,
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
    if not isinstance(hits, list):
        return jobs
    sid_str = str(story_id) if story_id is not None else None
    for hit in hits:
        if not isinstance(hit, dict):
            continue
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
        if not is_valid_https_url(url):
            continue
        posted_at = (
            parse_utc_datetime(hit.get("created_at"))
            or parse_utc_datetime(hit.get("time"))
            or parse_utc_datetime(hit.get("created_at_i"))
        )
        jobs.append(
            RawATSJob(
                company=company,
                title=title,
                location=location,
                url=url,
                vertical=board.vertical,
                ats_source="hn_hiring",
                jd_text=text,
                posted_at=posted_at,
            )
        )
    return jobs


def parse_remotive_payload(board: BoardTarget, payload: dict[str, Any]) -> list[RawATSJob]:
    jobs: list[RawATSJob] = []
    if not isinstance(payload, dict):
        return jobs
    raw_jobs = payload.get("jobs")
    if not isinstance(raw_jobs, list):
        return jobs
    for item in raw_jobs:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        company = str(item.get("company_name") or board.company).strip()
        url = str(item.get("url") or "").strip()
        if not title or not is_valid_https_url(url):
            continue
        loc = str(item.get("candidate_required_location") or "").strip()
        if loc and "remote" not in loc.lower():
            loc = f"{loc} (Remote)"
        elif not loc:
            loc = "Remote"
        jd = strip_html(str(item.get("description") or ""))
        posted_at = parse_utc_datetime(item.get("publication_date"))
        jobs.append(
            RawATSJob(
                company=company,
                title=title,
                location=loc,
                url=url,
                vertical=board.vertical,
                ats_source="remotive",
                jd_text=jd,
                posted_at=posted_at,
            )
        )
    return jobs


def _fetch_hn_hiring_jobs(
    board: BoardTarget,
    timeout: float,
    *,
    transport: HttpTransport | None = None,
) -> list[RawATSJob]:
    story_url = (
        "https://hn.algolia.com/api/v1/search_by_date"
        "?query=%22Ask+HN:+Who+is+hiring?%22&tags=story,author_whoishiring&hitsPerPage=1"
    )
    story_res = _fetch_json(story_url, timeout=timeout, transport=transport) if transport is not None else _fetch_json(story_url, timeout=timeout)
    if not isinstance(story_res, dict):
        return []
    story_hits = story_res.get("hits")
    if not isinstance(story_hits, list) or not story_hits or not isinstance(story_hits[0], dict):
        return []
    story_id = story_hits[0].get("objectID")
    if not story_id:
        return []
    comments_url = (
        f"https://hn.algolia.com/api/v1/search_by_date?tags=comment,story_{story_id}&hitsPerPage=300"
    )
    comments_res = _fetch_json(comments_url, timeout=timeout, transport=transport) if transport is not None else _fetch_json(comments_url, timeout=timeout)
    if not isinstance(comments_res, dict):
        return []
    comments_hits = comments_res.get("hits")
    return parse_hn_hiring_comments(
        board,
        comments_hits if isinstance(comments_hits, list) else [],
        story_id=story_id,
    )


def parse_rippling_payload(
    board: BoardTarget,
    items: list[dict[str, Any]],
    details: dict[str, dict[str, Any]] | None = None,
) -> list[RawATSJob]:
    """Parse Rippling ATS public JSON job list + optional per-job detail payloads."""
    details = details or {}
    jobs: list[RawATSJob] = []
    if not isinstance(items, list):
        return jobs
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("name") or "").strip()
        uid = str(item.get("uuid") or "").strip()
        url = str(item.get("url") or (f"https://ats.rippling.com/{board.slug}/jobs/{uid}" if uid else "")).strip()
        if not title or not is_valid_https_url(url):
            continue
        wl = item.get("workLocation") or {}
        loc = str(wl.get("label") or "").strip() if isinstance(wl, dict) else str(wl or "").strip()
        raw_det = details.get(uid)
        det = raw_det if isinstance(raw_det, dict) else {}
        raw_desc = det.get("description") or item.get("description") or ""
        if isinstance(raw_desc, dict):
            jd_parts = [strip_html(str(v)) for v in raw_desc.values() if v]
            jd = "\n\n".join(p for p in jd_parts if p)
        else:
            jd = strip_html(str(raw_desc))
        posted_at = (
            parse_utc_datetime(item.get("createdOn"))
            or parse_utc_datetime(det.get("createdOn"))
            or parse_utc_datetime(item.get("created_at"))
            or parse_utc_datetime(det.get("created_at"))
        )
        jobs.append(
            RawATSJob(
                company=board.company,
                title=title,
                location=loc or "Unknown",
                url=url,
                vertical=board.vertical,
                ats_source="rippling",
                jd_text=jd,
                posted_at=posted_at,
            )
        )
    return jobs


def _fetch_rippling_jobs(
    board: BoardTarget,
    timeout: float,
    *,
    profile: CandidateProfile | None = None,
    allowed_locations: list[str] | None = None,
    transport: HttpTransport | None = None,
) -> list[RawATSJob]:
    url = f"https://api.rippling.com/platform/api/ats/v1/board/{board.slug}/jobs"
    items = _fetch_json(url, timeout=timeout, transport=transport) if transport is not None else _fetch_json(url, timeout=timeout)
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
    detail_errors = 0
    for item in candidate_items[:40]:
        uid = str(item.get("uuid") or "").strip()
        if not uid:
            continue
        try:
            detail_url = f"https://api.rippling.com/platform/api/ats/v1/board/{board.slug}/jobs/{quote(uid, safe='')}"
            det_res = (
                _fetch_json(detail_url, timeout=timeout, transport=transport)
                if transport is not None
                else _fetch_json(detail_url, timeout=timeout)
            )
            if isinstance(det_res, dict):
                details[uid] = det_res
        except (HttpTransportError, HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError):
            detail_errors += 1
            if detail_errors >= MAX_DETAIL_FETCH_ERRORS:
                break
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
    if not isinstance(items, list):
        return jobs
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("jobOpeningName") or "").strip()
        jid = str(item.get("id") or "").strip()
        if not title or not jid:
            continue
        raw_det = details.get(jid)
        det = raw_det if isinstance(raw_det, dict) else {}
        res_obj = det.get("result")
        opening = res_obj.get("jobOpening") if isinstance(res_obj, dict) else det
        if not isinstance(opening, dict):
            opening = {}
        url = str(opening.get("jobOpeningShareUrl") or f"https://{board.slug}.bamboohr.com/careers/{jid}").strip()
        if not is_valid_https_url(url):
            continue
        loc = _format_bamboohr_location(item)
        jd = strip_html(str(opening.get("description") or ""))
        posted_at = parse_utc_datetime(opening.get("datePosted")) or parse_utc_datetime(item.get("datePosted"))
        jobs.append(
            RawATSJob(
                company=board.company,
                title=title,
                location=loc,
                url=url,
                vertical=board.vertical,
                ats_source="bamboohr",
                jd_text=jd,
                posted_at=posted_at,
            )
        )
    return jobs


def _fetch_bamboohr_jobs(
    board: BoardTarget,
    timeout: float,
    *,
    profile: CandidateProfile | None = None,
    allowed_locations: list[str] | None = None,
    transport: HttpTransport | None = None,
) -> list[RawATSJob]:
    list_url = f"https://{board.slug}.bamboohr.com/careers/list"
    payload = _fetch_json(list_url, timeout=timeout, transport=transport) if transport is not None else _fetch_json(list_url, timeout=timeout)
    raw_items = payload.get("result") if isinstance(payload, dict) else []
    items = raw_items if isinstance(raw_items, list) else []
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
    detail_errors = 0
    for item in candidate_items[:40]:
        jid = str(item.get("id") or "").strip()
        if not jid:
            continue
        try:
            detail_url = f"https://{board.slug}.bamboohr.com/careers/{quote(jid, safe='')}/detail"
            det_res = (
                _fetch_json(detail_url, timeout=timeout, transport=transport)
                if transport is not None
                else _fetch_json(detail_url, timeout=timeout)
            )
            if isinstance(det_res, dict):
                details[jid] = det_res
        except (HttpTransportError, HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError):
            detail_errors += 1
            if detail_errors >= MAX_DETAIL_FETCH_ERRORS:
                break
            continue
    return parse_bamboohr_payload(board, candidate_items, details)


_PERMANENT_HTTP_ERROR_RE = re.compile(r"\bHTTP\s+(?:Error\s+)?(?:404|410)\b", re.IGNORECASE)
_PERMANENT_DNS_ERROR_RE = re.compile(
    r"(?:nxdomain|nodename nor servname|name or service not known|"
    r"no address associated with hostname|dns lookup returned no addresses|"
    r"eai_noname|getaddrinfo failed)",
    re.IGNORECASE,
)
_TRANSIENT_DNS_ERROR_RE = re.compile(
    r"(?:temporary failure in name resolution|try again|timed?\s*out)",
    re.IGNORECASE,
)


def classify_board_error(err: str) -> Literal["permanent_failure", "transient_failure"]:
    """Classify a board crawl error as permanent (404/410/NXDOMAIN) vs transient (403/401/429/5xx/timeout)."""
    if not err:
        return "transient_failure"
    if _PERMANENT_HTTP_ERROR_RE.search(err):
        return "permanent_failure"
    if _TRANSIENT_DNS_ERROR_RE.search(err):
        return "transient_failure"
    if _PERMANENT_DNS_ERROR_RE.search(err):
        return "permanent_failure"
    return "transient_failure"


class ConnectorFn(Protocol):
    """Unified callable contract for flat ATS connector registry entries."""

    def __call__(
        self,
        board: BoardTarget,
        *,
        timeout: float,
        profile: CandidateProfile | None,
        allowed_locations: list[str] | None,
        transport: HttpTransport | None,
    ) -> tuple[list[RawATSJob], str | None]: ...


def _board_get_json(url: str, *, timeout: float, transport: HttpTransport | None) -> Any:
    if transport is not None:
        return _fetch_json(url, timeout=timeout, transport=transport)
    return _fetch_json(url, timeout=timeout)


def _board_get_xml(url: str, *, timeout: float, transport: HttpTransport | None) -> str:
    if transport is not None:
        return _fetch_text(url, timeout=timeout, transport=transport, expected_kind="xml")
    return _fetch_text(url, timeout=timeout, expected_kind="xml")


def _connector_ashby(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    url = f"https://api.ashbyhq.com/posting-api/job-board/{board.slug}"
    return parse_ashby_payload(board, _board_get_json(url, timeout=timeout, transport=transport)), None


def _connector_greenhouse(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{board.slug}/jobs?content=true"
    return parse_greenhouse_payload(board, _board_get_json(url, timeout=timeout, transport=transport)), None


def _connector_lever(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    if board.slug.startswith("eu:"):
        eu_slug = board.slug.split(":", 1)[1]
        url = f"https://api.eu.lever.co/v0/postings/{eu_slug}?mode=json"
    else:
        url = f"https://api.lever.co/v0/postings/{board.slug}?mode=json"
    return parse_lever_payload(board, _board_get_json(url, timeout=timeout, transport=transport)), None


def _connector_workable(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    return (
        _fetch_workable_jobs(
            board,
            timeout=timeout,
            profile=profile,
            allowed_locations=allowed_locations,
            transport=transport,
        ),
        None,
    )


def _connector_pinpoint(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    url = f"https://{board.slug}.pinpointhq.com/postings.json"
    return parse_pinpoint_payload(board, _board_get_json(url, timeout=timeout, transport=transport)), None


def _connector_smartrecruiters(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    return (
        _fetch_smartrecruiters_jobs(
            board,
            timeout=timeout,
            profile=profile,
            allowed_locations=allowed_locations,
            transport=transport,
        ),
        None,
    )


def _connector_teamtailor(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    host = board.slug if "." in board.slug else f"{board.slug}.teamtailor.com"
    url = f"https://{host}/jobs.rss"
    return parse_teamtailor_rss(board, _board_get_xml(url, timeout=timeout, transport=transport)), None


def _connector_recruitee(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    url = f"https://{board.slug}.recruitee.com/api/offers/"
    return parse_recruitee_payload(board, _board_get_json(url, timeout=timeout, transport=transport)), None


def _connector_personio(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    url = f"https://{board.slug}.jobs.personio.de/xml"
    return parse_personio_xml(board, _board_get_xml(url, timeout=timeout, transport=transport)), None


def _connector_rippling(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    return (
        _fetch_rippling_jobs(
            board,
            timeout=timeout,
            profile=profile,
            allowed_locations=allowed_locations,
            transport=transport,
        ),
        None,
    )


def _connector_bamboohr(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    return (
        _fetch_bamboohr_jobs(
            board,
            timeout=timeout,
            profile=profile,
            allowed_locations=allowed_locations,
            transport=transport,
        ),
        None,
    )


def _connector_hn_hiring(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    return _fetch_hn_hiring_jobs(board, timeout=timeout, transport=transport), None


def _connector_remotive(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    url = f"https://remotive.com/api/remote-jobs?category={board.slug}"
    return parse_remotive_payload(board, _board_get_json(url, timeout=timeout, transport=transport)), None


def _connector_web_search_direct(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    from regektai.web_search import search_direct_company_jobs

    return search_direct_company_jobs(vertical=board.vertical, timeout=timeout, transport=transport)


def _connector_google_jobs(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    from regektai.google_jobs import search_google_jobs

    return search_google_jobs(vertical=board.vertical, timeout=timeout, transport=transport)


def _connector_google_careers(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    from regektai.self_hosted import fetch_google_careers_jobs

    return fetch_google_careers_jobs(vertical=board.vertical, timeout=timeout, transport=transport)


def _connector_amazon_jobs(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    from regektai.self_hosted import fetch_amazon_jobs

    return fetch_amazon_jobs(vertical=board.vertical, timeout=timeout, transport=transport)


def _connector_apple_jobs(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    from regektai.self_hosted import fetch_apple_jobs

    return fetch_apple_jobs(vertical=board.vertical, timeout=timeout, transport=transport)


def _connector_netflix_jobs(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    from regektai.self_hosted import fetch_netflix_jobs

    return fetch_netflix_jobs(vertical=board.vertical, timeout=timeout, transport=transport)


def _connector_sitemap_careers(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    from regektai.sitemap_careers import fetch_sitemap_careers_jobs

    return fetch_sitemap_careers_jobs(
        company=board.company,
        domain=board.slug,
        vertical=board.vertical,
        timeout=timeout,
        transport=transport,
    )


def parse_breezy_payload(board: BoardTarget, payload: Any) -> list[RawATSJob]:
    """Parse Breezy HR public JSON array (https://{slug}.breezy.hr/json)."""
    if not isinstance(payload, list):
        return []
    jobs: list[RawATSJob] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        title = str(item.get("name") or "").strip()
        url = str(item.get("url") or "").strip()
        if not title or not url:
            continue
        loc_obj = item.get("location")
        loc_parts: list[str] = []
        if isinstance(loc_obj, dict):
            if loc_obj.get("name"):
                loc_parts.append(str(loc_obj["name"]).strip())
            elif loc_obj.get("city") or loc_obj.get("country"):
                city = str(loc_obj.get("city") or "").strip()
                country = str((loc_obj.get("country") or {}).get("name") if isinstance(loc_obj.get("country"), dict) else loc_obj.get("country") or "").strip()
                loc_parts.append(", ".join(p for p in (city, country) if p))
            if loc_obj.get("is_remote"):
                loc_parts.append("Remote")
        loc = " / ".join(p for p in loc_parts if p) or "Unknown"
        dept = str(item.get("department") or "").strip()
        jd = f"{title}\n{dept}\n{loc}".strip()
        posted = parse_utc_datetime(item.get("published_date") or item.get("creation_date"))
        jobs.append(
            RawATSJob(
                company=board.company,
                title=title,
                location=loc,
                url=url,
                vertical=board.vertical,
                ats_source="breezy",
                jd_text=jd,
                posted_at=posted,
            )
        )
    return jobs


def parse_gem_payload(board: BoardTarget, payload: Any) -> list[RawATSJob]:
    """Parse Gem public job board JSON (https://api.gem.com/job_board/v0/{slug}/job_posts)."""
    items = payload if isinstance(payload, list) else (payload.get("job_posts") if isinstance(payload, dict) else [])
    if not isinstance(items, list):
        return []
    jobs: list[RawATSJob] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        url = str(item.get("absolute_url") or item.get("url") or "").strip()
        if not title or not url:
            continue
        loc_obj = item.get("location")
        if isinstance(loc_obj, dict):
            loc = str(loc_obj.get("name") or "").strip() or "Unknown"
        elif isinstance(loc_obj, str):
            loc = loc_obj.strip() or "Unknown"
        else:
            locs = item.get("locations") or []
            loc = ", ".join(str(x.get("name") if isinstance(x, dict) else x) for x in locs if x) or "Unknown"
        jd = strip_html(str(item.get("content") or item.get("description") or "")) or f"{title} - {loc}"
        posted = parse_utc_datetime(item.get("first_published_at") or item.get("updated_at") or item.get("created_at"))
        jobs.append(
            RawATSJob(
                company=board.company,
                title=title,
                location=loc,
                url=url,
                vertical=board.vertical,
                ats_source="gem",
                jd_text=jd,
                posted_at=posted,
            )
        )
    return jobs


def parse_polymer_payload(board: BoardTarget, payload: Any) -> list[RawATSJob]:
    """Parse Polymer public job board JSON (https://api.polymer.co/v1/hire/organizations/{slug}/jobs)."""
    items = payload.get("items") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        return []
    jobs: list[RawATSJob] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        url = str(item.get("job_post_url") or item.get("url") or "").strip()
        if not title or not url:
            continue
        loc_parts = [str(item.get(k) or "").strip() for k in ("city", "state", "country", "remoteness")]
        loc = ", ".join(p for p in loc_parts if p) or "Unknown"
        jd = strip_html(str(item.get("description") or "")) or f"{title} - {loc}"
        posted = parse_utc_datetime(item.get("published_at") or item.get("created_at"))
        jobs.append(
            RawATSJob(
                company=board.company,
                title=title,
                location=loc,
                url=url,
                vertical=board.vertical,
                ats_source="polymer",
                jd_text=jd,
                posted_at=posted,
            )
        )
    return jobs


def _parse_workday_slug(slug: str) -> tuple[str, str, str]:
    """Parse 'tenant|wdN|site' slug into (tenant, wd_host, site)."""
    parts = [p.strip() for p in slug.split("|")]
    if len(parts) != 3 or not all(parts):
        raise ValueError(f"Invalid workday slug {slug!r}; expected 'tenant|wdN|site'")
    return parts[0], parts[1], parts[2]


def parse_workday_payload(
    board: BoardTarget,
    items: list[dict[str, Any]],
    details: dict[str, dict[str, Any]],
) -> list[RawATSJob]:
    """Convert Workday CXS jobPostings + optional detail payloads into RawATSJob records."""
    tenant, wd, site = _parse_workday_slug(board.slug)
    base_web = f"https://{tenant}.{wd}.myworkdayjobs.com/{site}"
    jobs: list[RawATSJob] = []
    seen_paths: set[str] = set()
    for item in items:
        ext_path = str(item.get("externalPath") or "").strip()
        title = str(item.get("title") or "").strip()
        if not ext_path or not title or ext_path in seen_paths:
            continue
        seen_paths.add(ext_path)
        detail = details.get(ext_path) or {}
        info = detail.get("jobPostingInfo") if isinstance(detail.get("jobPostingInfo"), dict) else {}
        url = str(info.get("externalUrl") or f"{base_web}{ext_path}").strip()
        loc = str(info.get("location") or item.get("locationsText") or "Unknown").strip() or "Unknown"
        jd_html = str(info.get("jobDescription") or "")
        jd = strip_html(jd_html) if jd_html else f"{title} - {loc}"
        posted = parse_utc_datetime(info.get("startDate") or item.get("postedOn"))
        jobs.append(
            RawATSJob(
                company=board.company,
                title=title,
                location=loc,
                url=url,
                vertical=board.vertical,
                ats_source="workday",
                jd_text=jd,
                posted_at=posted,
            )
        )
    return jobs


def _fetch_workday_jobs(
    board: BoardTarget,
    timeout: float,
    *,
    profile: CandidateProfile | None = None,
    allowed_locations: list[str] | None = None,
    transport: HttpTransport | None = None,
) -> list[RawATSJob]:
    """Fetch UK/EMEA software postings from a Workday CXS endpoint with targeted geo search."""
    tenant, wd, site = _parse_workday_slug(board.slug)
    api_base = f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}"
    list_url = f"{api_base}/jobs"

    all_items: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    # Probe page 0 unfiltered first; if total > 60, also run targeted UK/London queries so large enterprise boards never hide UK jobs
    search_terms = [""]
    for idx, term in enumerate(search_terms):
        payload = {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": term}
        fetch_kwargs: dict[str, Any] = {
            "timeout": timeout,
            "data": json.dumps(payload).encode("utf-8"),
            "headers": {"Content-Type": "application/json", "Accept": "application/json"},
        }
        if transport is not None:
            fetch_kwargs["transport"] = transport
        res = _fetch_json(list_url, **fetch_kwargs)
        if not isinstance(res, dict):
            continue
        postings = res.get("jobPostings")
        if isinstance(postings, list):
            for p in postings:
                if isinstance(p, dict):
                    ep = str(p.get("externalPath") or "").strip()
                    if ep and ep not in seen_paths:
                        seen_paths.add(ep)
                        all_items.append(p)
        if idx == 0 and int(res.get("total") or 0) > 20:
            search_terms.extend(["United Kingdom", "London", "Remote"])

    candidate_items: list[dict[str, Any]] = []
    for item in all_items:
        title = str(item.get("title") or "").strip()
        loc = str(item.get("locationsText") or "").strip()
        if allowed_locations and loc and not _location_matches(loc, allowed_locations):
            continue
        if profile is not None and title and not _title_matches_profile(title, profile):
            continue
        candidate_items.append(item)

    details: dict[str, dict[str, Any]] = {}
    detail_errors = 0
    for item in candidate_items[:25]:
        ep = str(item.get("externalPath") or "").strip()
        if not ep:
            continue
        detail_url = f"{api_base}{ep}"
        try:
            d_kwargs: dict[str, Any] = {"timeout": timeout}
            if transport is not None:
                d_kwargs["transport"] = transport
            d_res = _fetch_json(detail_url, **d_kwargs)
            if isinstance(d_res, dict):
                details[ep] = d_res
        except Exception:
            detail_errors += 1
            if detail_errors >= MAX_DETAIL_FETCH_ERRORS:
                break

    return parse_workday_payload(board, candidate_items, details)


def _connector_workday(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    return (
        _fetch_workday_jobs(
            board,
            timeout=timeout,
            profile=profile,
            allowed_locations=allowed_locations,
            transport=transport,
        ),
        None,
    )


def _connector_breezy(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    url = f"https://{board.slug}.breezy.hr/json"
    return parse_breezy_payload(board, _board_get_json(url, timeout=timeout, transport=transport)), None


def _connector_gem(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    url = f"https://api.gem.com/job_board/v0/{board.slug}/job_posts"
    return parse_gem_payload(board, _board_get_json(url, timeout=timeout, transport=transport)), None


def _connector_polymer(
    board: BoardTarget,
    *,
    timeout: float,
    profile: CandidateProfile | None,
    allowed_locations: list[str] | None,
    transport: HttpTransport | None,
) -> tuple[list[RawATSJob], str | None]:
    url = f"https://api.polymer.co/v1/hire/organizations/{board.slug}/jobs"
    return parse_polymer_payload(board, _board_get_json(url, timeout=timeout, transport=transport)), None


CONNECTORS: dict[str, ConnectorFn] = {
    "ashby": _connector_ashby,
    "greenhouse": _connector_greenhouse,
    "lever": _connector_lever,
    "workable": _connector_workable,
    "pinpoint": _connector_pinpoint,
    "smartrecruiters": _connector_smartrecruiters,
    "teamtailor": _connector_teamtailor,
    "recruitee": _connector_recruitee,
    "personio": _connector_personio,
    "rippling": _connector_rippling,
    "bamboohr": _connector_bamboohr,
    "workday": _connector_workday,
    "breezy": _connector_breezy,
    "gem": _connector_gem,
    "polymer": _connector_polymer,
    "hn_hiring": _connector_hn_hiring,
    "remotive": _connector_remotive,
    "web_search_direct": _connector_web_search_direct,
    "google_jobs": _connector_google_jobs,
    "google_careers": _connector_google_careers,
    "amazon_jobs": _connector_amazon_jobs,
    "apple_jobs": _connector_apple_jobs,
    "netflix_jobs": _connector_netflix_jobs,
    "sitemap_careers": _connector_sitemap_careers,
}


def _normalize_fetched_jobs(
    raw_jobs: list[RawATSJob],
    *,
    profile: CandidateProfile | None = None,
    allowed_locations: list[str] | None = None,
) -> list[RawATSJob]:
    """Enforce https:// URLs, strip zero-width/control chars, normalize timestamps, and apply optional UK/title filters."""
    normalized: list[RawATSJob] = []
    for job in raw_jobs:
        if not is_valid_https_url(job.url):
            continue
        clean_company = sanitize_untrusted_text(job.company).strip()
        clean_title = sanitize_untrusted_text(job.title).strip()
        clean_location = sanitize_untrusted_text(job.location).strip() or "Unknown"
        clean_jd = sanitize_untrusted_text(job.jd_text)
        clean_posted = parse_utc_datetime(job.posted_at)
        if not clean_company or not clean_title:
            continue
        if profile is not None and is_excluded_title(clean_title, profile):
            continue
        if allowed_locations is not None and not is_uk_or_target_location(clean_location, allowed_locations):
            continue
        if (
            clean_company != job.company
            or clean_title != job.title
            or clean_location != job.location
            or clean_jd != job.jd_text
            or clean_posted != job.posted_at
        ):
            normalized.append(
                job.model_copy(
                    update={
                        "company": clean_company,
                        "title": clean_title,
                        "location": clean_location,
                        "jd_text": clean_jd,
                        "posted_at": clean_posted,
                    }
                )
            )
        else:
            normalized.append(job)
    return normalized


def fetch_board_jobs(
    board: BoardTarget,
    timeout: float = 12.0,
    *,
    profile: CandidateProfile | None = None,
    allowed_locations: list[str] | None = None,
    transport: HttpTransport | None = None,
) -> tuple[list[RawATSJob], str | None]:
    """Template-Method harness fetching and normalising open roles from a single registered ATS connector."""
    connector = CONNECTORS.get(board.ats)
    if connector is None:
        return [], f"Unsupported ATS: {board.ats}"

    try:
        jobs, err = connector(
            board,
            timeout=timeout,
            profile=profile,
            allowed_locations=allowed_locations,
            transport=transport,
        )
    except (
        HttpTransportError,
        HTTPError,
        URLError,
        TimeoutError,
        json.JSONDecodeError,
        ET.ParseError,
        OSError,
        ValidationError,
        AttributeError,
        TypeError,
        KeyError,
        ValueError,
        OverflowError,
    ) as exc:
        return [], f"{board.company} ({board.ats}:{board.slug}): {redact_url_secrets(str(exc))}"

    if err:
        return [], redact_url_secrets(err)
    normalized = _normalize_fetched_jobs(
        jobs,
        profile=profile,
        allowed_locations=allowed_locations,
    )
    if board.gateway:
        normalized = [j.model_copy(update={"gateway": True}) for j in normalized]
    return normalized, None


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
    transport: HttpTransport | None = None,
    shutdown_event: threading.Event | None = None,
    board_outcomes: dict[str, str] | None = None,
) -> tuple[list[RawATSJob], list[str]]:
    """Concurrently crawl enabled ATS boards and return UK-filtered engineering roles + non-fatal errors."""
    active_boards = [b for b in boards if b.vertical in enabled_verticals]
    matched_jobs: list[RawATSJob] = []
    errors: list[str] = []
    owns_transport = transport is None
    active_transport = transport if transport is not None else HttpTransport(shutdown_event=shutdown_event)

    def _run_one(board: BoardTarget) -> tuple[list[RawATSJob], str | None]:
        if shutdown_event is not None and shutdown_event.is_set():
            return [], None
        return fetch_board_jobs(
            board,
            profile=profile,
            allowed_locations=allowed_locations,
            transport=active_transport,
        )

    interrupted = False
    had_unexpected_error = False
    pool = ThreadPoolExecutor(max_workers=max_workers)
    try:
        futs = {pool.submit(_run_one, b): b for b in active_boards}
        pending = set(futs.keys())
        while pending:
            if shutdown_event is not None and shutdown_event.is_set():
                interrupted = True
                break
            done, pending = wait_futures(pending, timeout=0.25, return_when=FIRST_COMPLETED)
            if not done:
                continue
            for fut in done:
                if shutdown_event is not None and shutdown_event.is_set():
                    interrupted = True
                    break
                board = futs[fut]
                board_key = f"{board.ats}:{board.slug}"
                try:
                    jobs, err = fut.result()
                except Exception as exc:  # noqa: BLE001
                    errors.append(
                        f"{board.company} ({board.ats}:{board.slug}): {type(exc).__name__}: {redact_url_secrets(str(exc))}"
                    )
                    if board_outcomes is not None:
                        board_outcomes[board_key] = "transient_failure"
                    continue
                if err:
                    errors.append(err)
                    if board_outcomes is not None:
                        board_outcomes[board_key] = classify_board_error(err)
                    continue
                if board_outcomes is not None:
                    board_outcomes[board_key] = "ok"
                for job in jobs:
                    if is_excluded_title(job.title, profile):
                        continue
                    if not is_uk_or_target_location(job.location, allowed_locations):
                        continue
                    matched_jobs.append(job)
            if interrupted:
                break
    except BaseException:
        had_unexpected_error = True
        raise
    finally:
        abort_pool = interrupted or had_unexpected_error
        pool.shutdown(wait=not abort_pool, cancel_futures=abort_pool)
        if owns_transport:
            active_transport.close()

    return matched_jobs, errors
