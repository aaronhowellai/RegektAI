"""Unit tests for Workday, Breezy HR, Gem, and Polymer ATS connectors (100% stubbed HTTP)."""

from __future__ import annotations

import json
from typing import Any

from regektai.crawler import (
    BoardTarget,
    CONNECTORS,
    parse_breezy_payload,
    parse_gem_payload,
    parse_polymer_payload,
    parse_workday_payload,
)


def test_new_connectors_registered() -> None:
    for name in ("workday", "breezy", "gem", "polymer"):
        assert name in CONNECTORS


def test_parse_breezy_payload() -> None:
    board = BoardTarget(company="Acme UK", ats="breezy", slug="acme-uk", vertical="ai_startup")
    payload = [
        {
            "id": "abc123",
            "name": "Software Engineer (Python)",
            "url": "https://acme-uk.breezy.hr/p/abc123-software-engineer",
            "published_date": "2026-12-15T10:00:00Z",
            "department": "Engineering",
            "location": {"name": "London, UK", "is_remote": True},
        }
    ]
    jobs = parse_breezy_payload(board, payload)
    assert len(jobs) == 1
    assert jobs[0].ats_source == "breezy"
    assert "London, UK" in jobs[0].location
    assert "Remote" in jobs[0].location


def test_parse_gem_payload() -> None:
    board = BoardTarget(company="GemAI", ats="gem", slug="gemai", vertical="ai_startup")
    payload = [
        {
            "title": "Applied AI Engineer",
            "absolute_url": "https://jobs.gem.com/gemai/post-1",
            "location": {"name": "London, United Kingdom"},
            "content": "<p>Build LLM agents in Python and TypeScript.</p>",
            "first_published_at": "2026-12-15T12:00:00Z",
        }
    ]
    jobs = parse_gem_payload(board, payload)
    assert len(jobs) == 1
    assert jobs[0].ats_source == "gem"
    assert "LLM agents" in jobs[0].jd_text


def test_parse_polymer_payload() -> None:
    board = BoardTarget(company="PolyCo", ats="polymer", slug="polyco", vertical="ai_startup")
    payload = {
        "items": [
            {
                "title": "Full Stack Engineer",
                "job_post_url": "https://jobs.polymer.co/polyco/123",
                "city": "London",
                "country": "United Kingdom",
                "remoteness": "Hybrid",
                "description": "<p>React and FastAPI.</p>",
                "published_at": "2026-12-15T09:00:00Z",
            }
        ]
    }
    jobs = parse_polymer_payload(board, payload)
    assert len(jobs) == 1
    assert jobs[0].ats_source == "polymer"
    assert "London" in jobs[0].location


def test_parse_workday_payload() -> None:
    board = BoardTarget(
        company="NVIDIA",
        ats="workday",
        slug="nvidia|wd5|NVIDIAExternalCareerSite",
        vertical="previous_job_parity",
    )
    items = [
        {
            "title": "Software Engineer - AI Infrastructure",
            "externalPath": "/job/UK-London/SWE-AI_JR123",
            "locationsText": "UK, London",
            "postedOn": "Posted Today",
        }
    ]
    details: dict[str, dict[str, Any]] = {
        "/job/UK-London/SWE-AI_JR123": {
            "jobPostingInfo": {
                "externalUrl": "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite/job/UK-London/SWE-AI_JR123",
                "location": "UK, London",
                "jobDescription": "<p>Python, CUDA, distributed systems.</p>",
                "startDate": "2026-12-15",
            }
        }
    }
    jobs = parse_workday_payload(board, items, details)
    assert len(jobs) == 1
    assert jobs[0].ats_source == "workday"
    assert "CUDA" in jobs[0].jd_text
    assert jobs[0].url.startswith("https://nvidia.wd5.myworkdayjobs.com/")
