"""Unit tests for gateway ('golden-ticket') board tagging, ranking boost, and Apple digest rendering."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import yaml

from regektai.crawler import BoardTarget
from regektai.mailer import DigestMatchItem, render_apple_digest
from regektai.models import GATEWAY_SURFACE_BONUS, OverflowJobPayload, RawATSJob, compute_surface_score
from regektai.scorer import CandidateProfile, score_raw_job


def test_gateway_surface_score_boost() -> None:
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    base = compute_surface_score(80.0, None, now, gateway=False)
    boosted = compute_surface_score(80.0, None, now, gateway=True)
    assert boosted == base + GATEWAY_SURFACE_BONUS


def test_gateway_propagates_through_scorer_and_overflow_payload() -> None:
    job = RawATSJob(
        company="OpenAI Deployment Company (Deploy)",
        title="Forward Deployed Engineer - UK",
        location="London, UK",
        url="https://jobs.ashbyhq.com/openai-deployment-company/86f12c1d-d3fa-4bf0-a398-cfbe37b63263",
        vertical="ai_startup",
        ats_source="ashby",
        jd_text="Python TypeScript React FastAPI LLM agents evaluation London",
        gateway=True,
    )
    profile = CandidateProfile(
        core_skills={"Python": [r"\bpython\b"], "GenAI/LLMs": [r"\bllm\b"]},
        secondary_skills={},
        target_titles=["forward deployed engineer"],
        excluded_titles=[],
        target_locations=["london"],
    )
    cand = score_raw_job(job, profile)
    assert cand.gateway is True

    payload = OverflowJobPayload(
        fingerprint="fp1",
        company=cand.company,
        title=cand.title,
        location=cand.location,
        vertical=cand.vertical,
        url=cand.url,
        adjusted_score=85.0,
        gateway=cand.gateway,
    )
    restored = OverflowJobPayload.model_validate(payload.model_dump(mode="json"))
    assert restored.gateway is True


def test_apple_digest_renders_subtle_gateway_tag() -> None:
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    item = DigestMatchItem(
        company="Anthropic",
        title="Product Engineer",
        location="London",
        url="https://jobs.ashbyhq.com/anthropic/123",
        vertical="ai_startup",
        adjusted_score=88.0,
        tech_stack="Python, TypeScript",
        posted_at=datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc),
        gateway=True,
    )
    rendered = render_apple_digest(
        recipient_name="Aaron",
        slot_label="Morning",
        run_date_uk="2026-12-15",
        min_score=70.0,
        daily_cap=10,
        sent_today_total=1,
        verticals=["ai_startup"],
        matches=[item],
        skips=[],
        now_utc=now,
    )
    assert "&middot; Gateway" in rendered.html_body
    assert "3h ago · Gateway" in rendered.text_body


def test_boards_yaml_has_valid_gateway_targets() -> None:
    boards = yaml.safe_load(Path("config/boards.yaml").read_text(encoding="utf-8"))["boards"]
    gw_targets = [BoardTarget(**b) for b in boards if b.get("gateway")]
    assert len(gw_targets) >= 20
    slugs = {b.slug.lower() for b in gw_targets}
    assert {"openai", "openai-deployment-company", "anthropic", "harvey", "isomorphiclabs"}.issubset(slugs)
