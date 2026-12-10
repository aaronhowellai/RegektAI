"""Unit tests for Stage 3 Application Prep (Tier 1/2 extraction, Tier 3 triage, doc & email rendering)."""

from __future__ import annotations

import json
from unittest.mock import patch

from regektai.config import LLMVerifierConfig
from regektai.doc_writer import render_prep_html, render_prep_markdown
from regektai.form_extractor import (
    ExtractedForm,
    FormField,
    extract_application_form,
    is_boilerplate_label,
)
from regektai.mailer import DigestMatchItem, render_apple_digest
from regektai.prep_generator import JobPrepResult, ScreeningAnswer, generate_job_prep


def test_boilerplate_detection() -> None:
    assert is_boilerplate_label("Full Name") is True
    assert is_boilerplate_label("Email Address") is True
    assert is_boilerplate_label("Resume/CV") is True
    assert is_boilerplate_label("LinkedIn Profile") is True
    assert is_boilerplate_label("Gender / EEO") is True
    assert is_boilerplate_label("Why do you want to join Lightdash?") is False
    assert is_boilerplate_label("What are your salary expectations?") is False


def test_tier1_ashby_graphql_extraction() -> None:
    fake_payload = {
        "data": {
            "jobPosting": {
                "id": "be8d39ac-a346-41b6-b57c-f8fb9b911423",
                "title": "Full Stack Engineer",
                "applicationForm": {
                    "sections": [
                        {
                            "title": "Application",
                            "fieldEntries": [
                                {"isRequired": True, "descriptionHtml": "", "field": {"title": "Name", "type": "String"}},
                                {"isRequired": True, "descriptionHtml": "", "field": {"title": "Email", "type": "Email"}},
                                {
                                    "isRequired": True,
                                    "descriptionHtml": "<p>Include base salary</p>",
                                    "field": {"title": "Salary expectations", "type": "String"},
                                },
                                {
                                    "isRequired": True,
                                    "descriptionHtml": "",
                                    "field": {
                                        "title": "Do you have UK right to work?",
                                        "type": "Boolean",
                                        "selectableValues": [{"label": "Yes"}, {"label": "No"}],
                                    },
                                },
                            ],
                        }
                    ]
                },
            }
        }
    }
    with patch("regektai.form_extractor._http_post_json", return_value=(200, fake_payload)):
        res = extract_application_form("https://jobs.ashbyhq.com/faculty/be8d39ac-a346-41b6-b57c-f8fb9b911423/application")

    assert res.platform == "ashby"
    assert res.tier == "tier1_api"
    assert res.status == "ok"
    assert len(res.fields) == 4
    assert [f.label for f in res.screening_fields] == ["Salary expectations", "Do you have UK right to work?"]
    assert res.screening_fields[0].description == "Include base salary"
    assert res.screening_fields[1].options == ["Yes", "No"]


def test_tier1_greenhouse_no_screening_questions() -> None:
    fake_json = json.dumps(
        {
            "questions": [
                {"label": "First Name", "required": True, "fields": [{"type": "input_text"}]},
                {"label": "Email", "required": True, "fields": [{"type": "input_text"}]},
                {"label": "Resume/CV", "required": True, "fields": [{"type": "input_file"}]},
            ]
        }
    )
    with patch("regektai.form_extractor._http_get", return_value=(200, fake_json)):
        res = extract_application_form("https://job-boards.greenhouse.io/dataiku/jobs/5420293004")

    assert res.platform == "greenhouse"
    assert res.status == "no_questions"
    assert res.screening_fields == []


def test_tier1_hackernews_extracts_mailto_and_comment_mode() -> None:
    hn_with_email = json.dumps({"text": "Hiring AI Engineer in London. Email jobs@example.com with CV."})
    with patch("regektai.form_extractor._http_get", return_value=(200, hn_with_email)):
        res = extract_application_form("https://news.ycombinator.com/item?id=50718897")
    assert res.platform == "hackernews"
    assert res.status == "non_standard"
    assert res.apply_method == "email"
    assert res.mailto_links == ["jobs@example.com"]

    hn_comment_only = json.dumps({"text": "Hiring Product Engineer. Reply to this thread with your best shipped project."})
    with patch("regektai.form_extractor._http_get", return_value=(200, hn_comment_only)):
        res2 = extract_application_form("https://news.ycombinator.com/item?id=50718898")
    assert res2.apply_method == "hn_comment"


def test_tier2_http_ssr_form_and_hydration() -> None:
    html_page = """
    <html><body>
      <form>
        <label for="name">Full Name</label><input id="name" type="text" required />
        <label for="why">Why do you want to join ClearWatt?</label><textarea id="why" required></textarea>
      </form>
      <script id="__NEXT_DATA__">{"props":{"role":"Product Engineer"}}</script>
    </body></html>
    """
    with patch("regektai.form_extractor._http_get", return_value=(200, html_page)):
        res = extract_application_form("https://clearwatt.co.uk/careers/3#apply")

    assert res.tier == "tier2_http"
    assert res.status == "ok"
    assert [f.label for f in res.screening_fields] == ["Why do you want to join ClearWatt?"]
    assert any(h.startswith("[next_data]") for h in res.hydration_hints)


def test_tier2_iframe_delegates_to_tier1_greenhouse() -> None:
    outer_html = '<html><body><iframe src="https://boards.greenhouse.io/acme/jobs/12345"></iframe></body></html>'
    gh_json = json.dumps(
        {
            "questions": [
                {"label": "Describe a system you shipped", "required": True, "fields": [{"type": "textarea"}]}
            ]
        }
    )

    def _fake_get(url: str, **kwargs: object) -> tuple[int, str]:
        if "boards-api.greenhouse.io" in url:
            return 200, gh_json
        return 200, outer_html

    with patch("regektai.form_extractor._http_get", side_effect=_fake_get):
        res = extract_application_form("https://acme.example.com/careers/engineer")

    assert res.platform == "greenhouse"
    assert res.tier == "tier1_api"
    assert len(res.screening_fields) == 1
    assert "embedded iframe" in res.note


def test_tier2_blocks_workday_waf_and_csr_shell() -> None:
    wd = extract_application_form("https://acme.wd3.myworkdayjobs.com/en-US/careers/job/123")
    assert wd.status == "blocked"
    assert wd.apply_method == "blocked"

    with patch("regektai.form_extractor._http_get", return_value=(200, "<html><body><div id='root'></div></body></html>")):
        csr = extract_application_form("https://spa-only.example.com/jobs/1")
    assert csr.status == "blocked"
    assert "SPA shell" in csr.note


def test_tier3_offline_triage_and_doc_and_digest_rendering() -> None:
    cfg = LLMVerifierConfig(provider="offline")

    skip_form = ExtractedForm(url="https://ex.com/1", platform="greenhouse", tier="tier1_api", status="no_questions")
    r_skip = generate_job_prep(company="Alpha", title="SWE", location="London", extracted=skip_form, llm_cfg=cfg)
    assert r_skip.action == "SKIP_NO_SCREENING_QS"

    qa_form = ExtractedForm(
        url="https://ex.com/2",
        platform="ashby",
        tier="tier1_api",
        status="ok",
        fields=[FormField(label="Why Alpha?", field_type="textarea", required=True, is_boilerplate=False)],
    )
    r_qa = generate_job_prep(company="Beta", title="AI Eng", location="London", extracted=qa_form, llm_cfg=cfg)
    assert r_qa.action == "DRAFT_SCREENING_QA"
    assert len(r_qa.qa_answers) == 1

    md = render_prep_markdown("regektai-prep-2026-12-09", [r_qa, r_skip])
    assert "# Beta - AI Eng" in md
    assert "Skipped (No Screening Questions)" in md

    html_doc = render_prep_html("regektai-prep-2026-12-09", [r_qa, r_skip])
    assert "<h1>Beta - AI Eng</h1>" in html_doc

    digest = render_apple_digest(
        recipient_name="Aaron",
        slot_label="Morning",
        run_date_uk="09 Dec 2026, 07:30 UK",
        min_score=70.0,
        daily_cap=12,
        sent_today_total=1,
        verticals=["ai_startup"],
        matches=[
            DigestMatchItem(
                company="Beta",
                title="AI Eng",
                location="London",
                url="https://ex.com/2",
                vertical="ai_startup",
                adjusted_score=82.0,
            )
        ],
        skips=[],
    )
    assert "Open today's Application Prep Doc" not in digest.html_body
    assert "Application Prep Doc" not in digest.text_body


def test_load_candidate_profile_env_override(monkeypatch) -> None:
    from regektai.profile import load_candidate_profile

    monkeypatch.setenv(
        "REGEKTAI_CANDIDATE_PROFILE_YAML",
        "summary: Custom Cloud Run Profile with GraphQL and Docker\nmax_yoe_required: 2\n",
    )
    prof = load_candidate_profile()
    assert "GraphQL and Docker" in prof.summary
    assert prof.max_yoe_required == 2
