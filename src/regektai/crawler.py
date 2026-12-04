"""Stage 1a: Official Public ATS JSON Board Crawler (Ashby, Greenhouse, Lever)."""

from __future__ import annotations

import html
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Literal
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import yaml
from pydantic import BaseModel

from regektai.profile import CandidateProfile
from regektai.scorer import RawATSJob, is_excluded_title, is_uk_or_target_location

USER_AGENT = "RegektAI/0.1 (+https://github.com/RegektAI)"


class BoardTarget(BaseModel):
    company: str
    ats: Literal["ashby", "greenhouse", "lever"]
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


def _fetch_json(url: str, timeout: float = 12.0) -> Any:
    req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8", errors="replace"))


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


def fetch_board_jobs(board: BoardTarget, timeout: float = 12.0) -> tuple[list[RawATSJob], str | None]:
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
        return [], f"Unsupported ATS: {board.ats}"
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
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
    max_workers: int = 8,
) -> tuple[list[RawATSJob], list[str]]:
    """Concurrently crawl enabled ATS boards and return UK-filtered engineering roles + non-fatal errors."""
    active_boards = [b for b in boards if b.vertical in enabled_verticals]
    matched_jobs: list[RawATSJob] = []
    errors: list[str] = []

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {pool.submit(fetch_board_jobs, b): b for b in active_boards}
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
