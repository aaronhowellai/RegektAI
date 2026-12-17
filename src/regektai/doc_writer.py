"""Stage 3: Consolidated Daily Application Prep Google Doc & Markdown Writer.

Creates a single Google Doc per run (e.g. regektai-prep-YYYY-MM-DD) with one H1
section per qualifying job so Drive stays clean and uncluttered.
Supports both GCP Secret Manager (DRIVE_TOKEN_JSON env var) and local OAuth token files.
"""

from __future__ import annotations

import html
import json
import os
from pathlib import Path

from regektai.models import is_valid_https_url
from regektai.prep_generator import JobPrepResult


def render_prep_markdown(doc_title: str, results: list[JobPrepResult]) -> str:
    """Render all non-skipped job prep results into a clean Markdown dossier."""
    actionable = [r for r in results if r.action != "SKIP_NO_SCREENING_QS"]
    skipped = [r for r in results if r.action == "SKIP_NO_SCREENING_QS"]

    lines: list[str] = [f"# {doc_title}", ""]
    lines.append(
        f"Summary: {len(actionable)} role(s) with prep drafts or notes | "
        f"{len(skipped)} role(s) skipped (no screening questions)."
    )
    lines.append("")

    for r in actionable:
        lines.append(f"# {r.company} - {r.title}")
        lines.append(f"- URL: {r.url}")
        lines.append(f"- Platform: {r.platform} | Action: {r.action}")
        if r.recommended_cv:
            lines.append(f"- Best-Fit CV: {r.recommended_cv}")
        if r.recommended_cv_path:
            lines.append(f"- PATH: {r.recommended_cv_path}")
        if r.reason:
            lines.append(f"- Note: {r.reason}")
        lines.append("")

        if r.action == "DRAFT_SCREENING_QA" and r.qa_answers:
            for idx, qa in enumerate(r.qa_answers, 1):
                lines.append(f"### {idx}. {qa.question}")
                lines.append(qa.answer)
                if qa.notes:
                    lines.append(f"_({qa.notes})_")
                lines.append("")
        elif r.action == "DRAFT_OUTREACH":
            if r.outreach_target:
                lines.append(f"- Target: {r.outreach_target}")
            if r.outreach_subject:
                lines.append(f"- Subject: {r.outreach_subject}")
            lines.append("")
            if r.outreach_body:
                lines.append(r.outreach_body)
                lines.append("")
        elif r.action == "MANUAL_PREP_REQUIRED":
            lines.append("Manual application required (auth-gated, WAF-blocked, or JS-only SPA).")
            lines.append("")

    if skipped:
        lines.append("## Skipped (No Screening Questions)")
        for r in skipped:
            lines.append(f"- {r.company} - {r.title} ({r.url})")
            if r.recommended_cv:
                lines.append(f"  - Best-Fit CV: {r.recommended_cv}")
            if r.recommended_cv_path:
                lines.append(f"  - PATH: {r.recommended_cv_path}")
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def render_prep_html(doc_title: str, results: list[JobPrepResult]) -> str:
    """Render consolidated HTML for clean Google Docs conversion (H1 per company/role)."""
    actionable = [r for r in results if r.action != "SKIP_NO_SCREENING_QS"]
    skipped = [r for r in results if r.action == "SKIP_NO_SCREENING_QS"]

    esc = html.escape
    chunks: list[str] = [
        "<!DOCTYPE html><html><head><meta charset='utf-8'><style>",
        "body { font-family: Arial, Helvetica, sans-serif; font-size: 10pt; line-height: 1.4; color: #111; }",
        "h1 { font-size: 15pt; margin-top: 18pt; border-bottom: 1pt solid #ccc; padding-bottom: 3pt; }",
        "h2 { font-size: 12pt; margin-top: 14pt; }",
        "h3 { font-size: 10.5pt; margin-top: 10pt; margin-bottom: 3pt; }",
        "p { margin: 3pt 0 6pt 0; }",
        ".meta { color: #444; font-size: 9.5pt; }",
        "</style></head><body>",
        f"<p class='meta'><b>{esc(doc_title)}</b> - {len(actionable)} actionable role(s), {len(skipped)} skipped (no screening questions).</p>",
    ]

    for r in actionable:
        chunks.append(f"<h1>{esc(r.company)} - {esc(r.title)}</h1>")
        url_html = f"<a href='{esc(r.url)}'>{esc(r.url)}</a>" if is_valid_https_url(r.url) else esc(r.url)
        chunks.append(
            f"<p class='meta'><b>URL:</b> {url_html}<br>"
            f"<b>Platform:</b> {esc(r.platform)} | <b>Action:</b> {esc(r.action)}"
            + (f"<br><b>Best-Fit CV:</b> {esc(r.recommended_cv)}" if r.recommended_cv else "")
            + (f"<br><b>PATH:</b> {esc(r.recommended_cv_path)}" if r.recommended_cv_path else "")
            + (f"<br><b>Note:</b> {esc(r.reason)}" if r.reason else "")
            + "</p>"
        )
        if r.action == "DRAFT_SCREENING_QA" and r.qa_answers:
            for idx, qa in enumerate(r.qa_answers, 1):
                chunks.append(f"<h3>{idx}. {esc(qa.question)}</h3>")
                ans_html = esc(qa.answer).replace("\n", "<br>")
                chunks.append(f"<p>{ans_html}</p>")
                if qa.notes:
                    chunks.append(f"<p class='meta'><i>{esc(qa.notes)}</i></p>")
        elif r.action == "DRAFT_OUTREACH":
            if r.outreach_target:
                chunks.append(f"<p class='meta'><b>Target:</b> {esc(r.outreach_target)}</p>")
            if r.outreach_subject:
                chunks.append(f"<p class='meta'><b>Subject:</b> {esc(r.outreach_subject)}</p>")
            if r.outreach_body:
                body_html = esc(r.outreach_body).replace("\n", "<br>")
                chunks.append(f"<p>{body_html}</p>")
        elif r.action == "MANUAL_PREP_REQUIRED":
            chunks.append("<p>Manual application required (auth-gated, WAF-blocked, or JS-only SPA).</p>")

    if skipped:
        chunks.append("<h2>Skipped (No Screening Questions)</h2><ul>")
        for r in skipped:
            url_html = f"<a href='{esc(r.url)}'>{esc(r.url)}</a>" if is_valid_https_url(r.url) else esc(r.url)
            cv_suffix = ""
            if r.recommended_cv:
                cv_suffix += f"<br><b>Best-Fit CV:</b> {esc(r.recommended_cv)}"
            if r.recommended_cv_path:
                cv_suffix += f"<br><b>PATH:</b> {esc(r.recommended_cv_path)}"
            chunks.append(
                f"<li>{esc(r.company)} - {esc(r.title)} "
                f"({url_html}){cv_suffix}</li>"
            )
        chunks.append("</ul>")

    chunks.append("</body></html>")
    return "\n".join(chunks)


def write_prep_preview(doc_title: str, results: list[JobPrepResult], output_path: str | Path) -> Path:
    """Write a local Markdown preview of the consolidated prep dossier."""
    p = Path(output_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(render_prep_markdown(doc_title, results), encoding="utf-8")
    return p


def create_consolidated_google_doc(
    *,
    doc_title: str,
    results: list[JobPrepResult],
    token_path: str | Path = "tokens/drive_token.json",
) -> tuple[str, str]:
    """Create a single Google Doc in Drive and return (doc_id, web_view_link)."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaInMemoryUpload

    env_token = os.getenv("DRIVE_TOKEN_JSON", "").strip()
    if env_token:
        creds = Credentials.from_authorized_user_info(json.loads(env_token))
    else:
        tp = Path(token_path)
        if not tp.exists():
            raise FileNotFoundError(f"Drive OAuth token not found at {tp} and DRIVE_TOKEN_JSON is unset.")
        creds = Credentials.from_authorized_user_file(str(tp))

    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        if not env_token:
            Path(token_path).write_text(creds.to_json(), encoding="utf-8")

    drive = build("drive", "v3", credentials=creds)
    html_payload = render_prep_html(doc_title, results).encode("utf-8")
    media = MediaInMemoryUpload(html_payload, mimetype="text/html", resumable=False)
    created = (
        drive.files()
        .create(
            body={"name": doc_title, "mimeType": "application/vnd.google-apps.document"},
            media_body=media,
            fields="id, webViewLink",
        )
        .execute()
    )
    return str(created["id"]), str(created["webViewLink"])
