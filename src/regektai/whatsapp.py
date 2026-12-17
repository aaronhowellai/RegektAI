"""Fail-safe WhatsApp <24h Flash alert notifier (Official Meta WhatsApp Cloud API + CallMeBot fallback)."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

import httpx

from regektai.config import StreamingConfig
from regektai.mailer import DigestMatchItem
from regektai.streaming import format_ats_label

META_GRAPH_VERSION = "v22.0"
CALLMEBOT_ENDPOINT = "https://api.callmebot.com/whatsapp.php"
MAX_WHATSAPP_CHARS = 3400


def format_whatsapp_flash_alert(
    matches: list[DigestMatchItem],
    *,
    cfg: StreamingConfig,
    prep_doc_url: str | None = None,
    now_utc: datetime | None = None,
) -> str:
    """Format a compact, scannable WhatsApp summary mirroring the <24h Flash email digest."""
    ref_now = now_utc or datetime.now(timezone.utc)
    n = len(matches)
    role_word = "role" if n == 1 else "roles"
    if cfg.whatsapp_compact_inbox_ping:
        return (
            f"Hi Aaron,\n\n"
            f"*{n} new {role_word}* just landed in your Gmail inbox. "
            "Check it to review and apply."
        )

    lines = [f"*RegektAI Flash* ({n} new {role_word})", ""]

    for item in matches:
        age = item.posted_age_label(ref_now) or "<24h"
        meta: list[str] = [f"{item.adjusted_score:.0f}/100", age]
        if cfg.include_ats_badge:
            meta.append(format_ats_label(item.ats_source))
        if item.gateway:
            meta.append("Gateway")
        lines.append(f"* {item.company} - {item.title}")
        lines.append(f"  {item.location} | {' · '.join(meta)}")
        if cfg.whatsapp_include_links and item.url:
            lines.append(f"  {item.url}")
        lines.append("")

    if prep_doc_url:
        lines.append(f"Prep Doc: {prep_doc_url}")

    text = "\n".join(lines).strip()
    if len(text) > MAX_WHATSAPP_CHARS:
        text = text[: MAX_WHATSAPP_CHARS - 28].rstrip() + "\n...(full list in email)"
    return text


def build_meta_whatsapp_payload(
    *,
    recipient_phone: str,
    message: str,
    template_name: str = "",
    template_lang: str = "en_GB",
) -> dict[str, Any]:
    """Build an official Meta WhatsApp Cloud API JSON payload (template for 24/7 initiation, or text)."""
    clean_to = recipient_phone.lstrip("+").replace(" ", "").strip()
    if template_name.strip():
        tmpl_clean = template_name.strip()
        # For compact inbox templates (regektai_inbox_alert / regektai_inbox_ping), extract just "{n} new role(s)"
        # so the template wrapper does not duplicate "Hi Aaron, ...".
        if tmpl_clean in ("regektai_inbox_alert", "regektai_inbox_ping"):
            import re

            m = re.search(r"\*?(\d+\s+new\s+roles?)\*?", message, re.IGNORECASE)
            compact = m.group(1) if m else " ".join(line.strip() for line in message.splitlines() if line.strip())[:100]
        else:
            # Meta template parameters cannot contain raw newlines >4 or tabs; keep compact single-block summary
            compact = " | ".join(line.strip() for line in message.splitlines() if line.strip())[:1000]
        return {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": clean_to,
            "type": "template",
            "template": {
                "name": tmpl_clean,
                "language": {"code": template_lang},
                "components": [
                    {
                        "type": "body",
                        "parameters": [{"type": "text", "text": compact}],
                    }
                ],
            },
        }
    return {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": clean_to,
        "type": "text",
        "text": {"preview_url": False, "body": message},
    }


def send_meta_whatsapp_cloud(
    message: str,
    *,
    access_token: str | None = None,
    phone_number_id: str | None = None,
    recipient_phone: str | None = None,
    template_name: str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Send a WhatsApp message via official Meta WhatsApp Cloud API. Never raises on missing creds."""
    token = (access_token if access_token is not None else os.getenv("WHATSAPP_ACCESS_TOKEN", "")).strip()
    phone_id = (phone_number_id if phone_number_id is not None else os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")).strip()
    to_phone = (recipient_phone if recipient_phone is not None else os.getenv("WHATSAPP_RECIPIENT_PHONE", "")).strip()
    tmpl = (template_name if template_name is not None else os.getenv("WHATSAPP_TEMPLATE_NAME", "")).strip()

    if not token or not phone_id or not to_phone:
        return {
            "sent": False,
            "reason": "skipped_missing_credentials",
            "detail": "Set WHATSAPP_ACCESS_TOKEN, WHATSAPP_PHONE_NUMBER_ID, and WHATSAPP_RECIPIENT_PHONE.",
        }

    url = f"https://graph.facebook.com/{META_GRAPH_VERSION}/{phone_id}/messages"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    payload = build_meta_whatsapp_payload(
        recipient_phone=to_phone,
        message=message,
        template_name=tmpl,
    )
    try:
        r = httpx.post(url, json=payload, headers=headers, timeout=timeout)
        ok = r.status_code in (200, 201)
        if not ok and tmpl:
            # Automatic fallback to free-form text if the template is still PENDING/rejected
            fallback_payload = build_meta_whatsapp_payload(
                recipient_phone=to_phone,
                message=message,
                template_name="",
            )
            r_fb = httpx.post(url, json=fallback_payload, headers=headers, timeout=timeout)
            fb_ok = r_fb.status_code in (200, 201)
            return {
                "sent": fb_ok,
                "status_code": r_fb.status_code,
                "reason": "sent_fallback_text" if fb_ok else f"http_{r_fb.status_code}",
                "template_error": r.text[:160],
                "body_preview": r_fb.text[:200],
            }
        return {
            "sent": ok,
            "status_code": r.status_code,
            "reason": "sent" if ok else f"http_{r.status_code}",
            "body_preview": r.text[:200],
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "sent": False,
            "reason": f"error_{type(exc).__name__}",
            "detail": str(exc)[:160],
        }


def send_callmebot_whatsapp(
    message: str,
    *,
    phone: str | None = None,
    api_key: str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Send a WhatsApp alert via CallMeBot API. Never raises on missing creds (fail-safe)."""
    target_phone = (phone if phone is not None else os.getenv("CALLMEBOT_PHONE", "")).strip()
    key = (api_key if api_key is not None else os.getenv("CALLMEBOT_API_KEY", "")).strip()
    if not target_phone or not key:
        return {
            "sent": False,
            "reason": "skipped_missing_credentials",
            "detail": "Set CALLMEBOT_PHONE and CALLMEBOT_API_KEY to enable WhatsApp alerts.",
        }

    qs = urlencode({"phone": target_phone, "text": message, "apikey": key})
    url = f"{CALLMEBOT_ENDPOINT}?{qs}"
    try:
        r = httpx.get(url, timeout=timeout, follow_redirects=True)
        ok = r.status_code == 200
        return {
            "sent": ok,
            "status_code": r.status_code,
            "reason": "sent" if ok else f"http_{r.status_code}",
            "body_preview": r.text[:160],
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "sent": False,
            "reason": f"error_{type(exc).__name__}",
            "detail": str(exc)[:160],
        }


def send_whatsapp_flash_alert(message: str, *, provider: str = "meta_cloud") -> dict[str, Any]:
    """Dispatch a WhatsApp Flash alert via the configured provider ('meta_cloud' or 'callmebot')."""
    if provider == "callmebot":
        return send_callmebot_whatsapp(message)
    return send_meta_whatsapp_cloud(message)
