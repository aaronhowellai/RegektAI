"""Tests for automatic inline Best-Fit CV + PATH recommendations in Stage 3 prep docs."""

from __future__ import annotations

from regektai.doc_writer import render_prep_html, render_prep_markdown
from regektai.form_extractor import ExtractedForm
from regektai.prep_generator import draft_job_prep_offline, recommend_best_cv


def test_recommend_best_cv_profiles_and_variations() -> None:
    label, path = recommend_best_cv(
        title="AI Engineer",
        company="51d",
        cv_suite_dir="/cv/17-dec",
    )
    assert "AI-Engineer" in label
    assert "trimmed-gds-and-removed-mazago" in label
    assert path == "/cv/17-dec/trimmed-gds-and-removed-mazago/Aaron-Howell-AI-Engineer-CV.pdf"

    label_fe, path_fe = recommend_best_cv(
        title="Front-end Engineer",
        company="Comand AI",
        cv_suite_dir="/cv/17-dec",
    )
    assert "Frontend-Design-Engineer" in label_fe
    assert "trimmed-gds-experience" in label_fe
    assert path_fe == "/cv/17-dec/trimmed-gds-experience/Aaron-Howell-Frontend-Design-Engineer-CV.pdf"

    label_growth, path_growth = recommend_best_cv(
        title="AI Associate, Growth",
        company="CFOInsights",
        drafted_text="I also worked on an outbound pilot using LLM personalisation.",
        cv_suite_dir="/cv/17-dec",
    )
    assert "AI-Engineer" in label_growth
    assert "removed-mazago-project" in label_growth
    assert path_growth == "/cv/17-dec/removed-mazago-project/Aaron-Howell-AI-Engineer-CV.pdf"

    label_fde, path_fde = recommend_best_cv(
        title="Forward Deployed Engineer",
        company="DeployCo",
        cv_suite_dir="/cv/17-dec",
    )
    assert "Forward-Deployed-Engineer" in label_fde
    assert "removed-mazago-project" in label_fde
    assert path_fde == "/cv/17-dec/removed-mazago-project/Aaron-Howell-Forward-Deployed-Engineer-CV.pdf"


def test_doc_writer_renders_inline_cv_and_path() -> None:
    extracted = ExtractedForm(
        url="https://jobs.ashbyhq.com/getground/123",
        platform="ashby",
        tier="tier1_api",
        status="no_questions",
        apply_method="ats_form",
    )
    res = draft_job_prep_offline(company="GetGround", title="Product Engineer", extracted=extracted)
    assert "AI-Product-Engineer" in res.recommended_cv
    assert res.recommended_cv_path.endswith("Aaron-Howell-AI-Product-Engineer-CV.pdf")

    md = render_prep_markdown("regektai-prep-2026-12-17", [res])
    assert "Best-Fit CV:" in md
    assert "PATH:" in md
    assert "Aaron-Howell-AI-Product-Engineer-CV.pdf" in md

    html_out = render_prep_html("regektai-prep-2026-12-17", [res])
    assert "<b>Best-Fit CV:</b>" in html_out
    assert "<b>PATH:</b>" in html_out
    assert "Aaron-Howell-AI-Product-Engineer-CV.pdf" in html_out
