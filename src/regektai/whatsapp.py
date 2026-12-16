"""Fail-safe CallMeBot WhatsApp alert duplicate notifier for <24h Flash opportunities."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

import httpx

from regektai.config import StreamingConfig
from regektai.mailer import DigestMatchItem
from regektai.streaming import format_ats_label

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
    lines = [f"RegektAI Flash (<24h) - {n} new {role_word}", ""]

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


def send_callmebot_whatsapp(
    message: str,
    *,
    phone: str | None = None,
    api_key: str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Send a WhatsApp alert via CallMeBot API. Never raises on missing creds (fail-safe)."""
    target_phone = (phone or os.getenv("CALLMEBOT_PHONE", "")).strip()
    key = (api_key or os.getenv("CALLMEBOT_API_KEY", "")).strip()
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
