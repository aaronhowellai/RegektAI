"""Apple-style HTML + plain-text multipart/alternative digest renderer."""

from __future__ import annotations

from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape
from pydantic import BaseModel

from regektai.theme import DEFAULT_EMAIL_TOKENS, EmailDesignTokens

TEMPLATE_DIR = Path(__file__).parent / "templates"


class DigestMatchItem(BaseModel):
    company: str
    title: str
    location: str
    url: str
    vertical: str
    adjusted_score: float
    yoe_requirement_read: str = ""
    one_line_fit_reason: str = ""
    tech_stack: str = ""
    false_positive_kos: list[str] = []


class DigestSkipItem(BaseModel):
    company: str
    title: str
    adjusted_score: float
    skip_justification: str


class RenderedDigest(BaseModel):
    subject: str
    html_body: str
    text_body: str


def _build_subject(matches: list[DigestMatchItem], tokens: EmailDesignTokens) -> str:
    """Format the standardised email subject from tokenised templates."""
    role_word = "role" if len(matches) == 1 else "roles"
    context = {
        "agent_pronoun": tokens.agent_pronoun,
        "role_scope": tokens.role_scope,
        "count": len(matches),
        "role_word": role_word,
        "brand_name": tokens.brand_name,
    }
    template = tokens.subject_matched_template if matches else tokens.subject_empty_template
    return template.format(**context)


def _build_preheader(matches: list[DigestMatchItem]) -> str:
    """Create a concise inbox preview snippet for Gmail and Apple Mail."""
    if not matches:
        return "No new roles matched your criteria since the last update."
    first = matches[0]
    lead = f"{first.title} – {first.company}, {first.location}"
    extra = len(matches) - 1
    if extra == 0:
        return lead
    return f"{lead} and {extra} more."


def render_apple_digest(
    *,
    recipient_name: str = "there",
    slot_label: str,
    run_date_uk: str,
    min_score: float,
    daily_cap: int,
    sent_today_total: int,
    verticals: list[str],
    matches: list[DigestMatchItem],
    skips: list[DigestSkipItem],
    critical_alerts: list[dict[str, Any]] | None = None,
    routine_triaged_count: int = 0,
    prep_doc_url: str | None = None,
    prep_doc_summary: str = "",
    tokens: EmailDesignTokens | None = None,
) -> RenderedDigest:
    """Render Apple-inspired HTML email (design-tokenised) and plain-text fallback."""
    critical_alerts = critical_alerts or []
    active_tokens = tokens or DEFAULT_EMAIL_TOKENS
    subject = _build_subject(matches, active_tokens)
    preheader = _build_preheader(matches)

    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_DIR)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    tmpl = env.get_template("digest_apple.html")
    html_body = tmpl.render(
        recipient_name=recipient_name,
        subject=subject,
        preheader=preheader,
        tokens=active_tokens,
        slot_label=slot_label,
        run_date_uk=run_date_uk,
        min_score=min_score,
        daily_cap=daily_cap,
        sent_today_total=sent_today_total,
        verticals=verticals,
        matches=matches,
        skips=skips,
        critical_alerts=critical_alerts,
        routine_triaged_count=routine_triaged_count,
        prep_doc_url=prep_doc_url,
        prep_doc_summary=prep_doc_summary,
    )

    lines = [f"Hi {recipient_name},", ""]
    if matches:
        role_word = "role" if len(matches) == 1 else "roles"
        lines.append(f"The following {role_word} match the criteria you selected.")
        lines.append("Use the link(s) below to view the role(s) in detail and apply directly.")
        if prep_doc_url:
            summary_suffix = f" ({prep_doc_summary})" if prep_doc_summary else ""
            lines.append(f"Application Prep Doc{summary_suffix}: {prep_doc_url}")
        lines.append("")
        for m in matches:
            lines.append(f"{m.title} – {m.company}, {m.location}")
            if m.tech_stack:
                lines.append(f"  {m.tech_stack}")
            lines.append(f"  {m.url}")
            lines.append("")
    else:
        lines.append("No new roles matched your criteria since the last update.")
        lines.append("")
    lines.append("Please do not reply to this message; it was automatically generated.")
    lines.append(active_tokens.brand_name)

    return RenderedDigest(subject=subject, html_body=html_body, text_body="\n".join(lines))


def build_mime_message(sender: str, recipient: str, digest: RenderedDigest) -> MIMEMultipart:
    """Build RFC-compliant multipart/alternative MIME message ready for Gmail API."""
    msg = MIMEMultipart("alternative")
    msg["Subject"] = digest.subject
    msg["From"] = sender
    msg["To"] = recipient
    msg.attach(MIMEText(digest.text_body, "plain", "utf-8"))
    msg.attach(MIMEText(digest.html_body, "html", "utf-8"))
    return msg


def write_preview_html(digest: RenderedDigest, output_path: str | Path) -> Path:
    """Write rendered HTML locally so the user can preview it in a browser."""
    p = Path(output_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(digest.html_body, encoding="utf-8")
    return p
