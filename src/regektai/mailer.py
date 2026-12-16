"""Apple-style HTML + plain-text multipart/alternative digest renderer."""

from __future__ import annotations

from datetime import datetime, timezone
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape
from pydantic import BaseModel, Field, field_validator

from regektai.models import format_posted_age, parse_utc_datetime, validate_https_url
from regektai.streaming import format_ats_label
from regektai.theme import DEFAULT_EMAIL_TOKENS, EmailDesignTokens

TEMPLATE_DIR = Path(__file__).parent / "templates"
BRAND_AVATAR_PATH = Path(__file__).parent / "assets" / "regektai_avatar.jpg"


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
    false_positive_kos: list[str] = Field(default_factory=list)
    posted_at: datetime | None = None
    gateway: bool = False
    ats_source: str = ""

    @property
    def ats_label(self) -> str:
        """Human-readable ATS platform badge (e.g. 'Ashby', 'Workday', 'Custom / Proprietary')."""
        return format_ats_label(self.ats_source)

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        return validate_https_url(value)

    @field_validator("posted_at", mode="before")
    @classmethod
    def _check_posted_at(cls, value: Any) -> datetime | None:
        return parse_utc_datetime(value)

    def posted_age_label(self, now_utc: datetime | None = None) -> str:
        """Return compact relative posting age (e.g. '3h ago', '1d ago') or empty string."""
        return format_posted_age(self.posted_at, now_utc)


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
    tokens: EmailDesignTokens | None = None,
    now_utc: datetime | None = None,
    include_ats_badge: bool = True,
) -> RenderedDigest:
    """Render Apple-inspired HTML email (design-tokenised) and plain-text fallback."""
    critical_alerts = critical_alerts or []
    active_tokens = tokens or DEFAULT_EMAIL_TOKENS
    for item in matches:
        validate_https_url(item.url)
    ref_now = parse_utc_datetime(now_utc) if now_utc is not None else datetime.now(timezone.utc)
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
        now_utc=ref_now,
        include_ats_badge=include_ats_badge,
    )

    lines = [f"Hi {recipient_name},", ""]
    if matches:
        role_word = "role" if len(matches) == 1 else "roles"
        lines.append(f"The following {role_word} match the criteria you selected.")
        lines.append("Use the link(s) below to view the role(s) in detail and apply directly.")
        lines.append("")
        for m in matches:
            age_label = m.posted_age_label(ref_now)
            meta_parts = [
                p
                for p in (
                    age_label,
                    "Gateway" if m.gateway else "",
                    m.ats_label if include_ats_badge else "",
                )
                if p
            ]
            meta_suffix = f" ({' · '.join(meta_parts)})" if meta_parts else ""
            lines.append(f"{m.title} – {m.company}, {m.location}{meta_suffix}")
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
    """Build RFC-compliant MIME message with inline brand avatar CID when referenced in HTML."""
    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(digest.text_body, "plain", "utf-8"))
    alt.attach(MIMEText(digest.html_body, "html", "utf-8"))

    if "cid:regektai-logo" in digest.html_body and BRAND_AVATAR_PATH.exists():
        msg = MIMEMultipart("related")
        msg["Subject"] = digest.subject
        msg["From"] = sender
        msg["To"] = recipient
        msg.attach(alt)
        img = MIMEImage(BRAND_AVATAR_PATH.read_bytes(), _subtype="jpeg")
        img.add_header("Content-ID", "<regektai-logo>")
        img.add_header("Content-Disposition", "inline", filename="regektai_avatar.jpg")
        msg.attach(img)
        return msg

    alt["Subject"] = digest.subject
    alt["From"] = sender
    alt["To"] = recipient
    return alt


def write_preview_html(digest: RenderedDigest, output_path: str | Path) -> Path:
    """Write rendered HTML locally so the user can preview it in a browser."""
    p = Path(output_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(digest.html_body, encoding="utf-8")
    return p
