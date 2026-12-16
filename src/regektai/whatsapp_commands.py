"""Interactive WhatsApp command parser and state gate (STOP, START, SLEEP [hours])."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from regektai.store import StateStore

UK_TZ = ZoneInfo("Europe/London")
DEFAULT_SLEEP_HOURS = 12
MIN_SLEEP_HOURS = 1
MAX_SLEEP_HOURS = 168  # 7 days

_CMD_SLEEP_RE = re.compile(r"^sleep(?:\s+(\S+))?$", re.IGNORECASE)


@dataclass(frozen=True)
class ParsedWhatsAppCommand:
    action: str  # "stop" | "start" | "sleep" | "invalid_sleep"
    hours: int | None = None
    raw: str = ""


def parse_whatsapp_command(text: str) -> ParsedWhatsAppCommand | None:
    """Parse STOP, START, SLEEP, or SLEEP <hours> from an incoming WhatsApp message."""
    cleaned = " ".join((text or "").strip().split())
    if not cleaned:
        return None
    low = cleaned.lower()
    if low == "stop":
        return ParsedWhatsAppCommand(action="stop", raw=cleaned)
    if low == "start":
        return ParsedWhatsAppCommand(action="start", raw=cleaned)

    m = _CMD_SLEEP_RE.match(cleaned)
    if m:
        arg = m.group(1)
        if arg is None:
            return ParsedWhatsAppCommand(action="sleep", hours=DEFAULT_SLEEP_HOURS, raw=cleaned)
        # Allow optional trailing "h" like "SLEEP 4h" as a nice ergonomic touch
        num_str = arg[:-1] if arg.lower().endswith("h") and len(arg) > 1 else arg
        if not num_str.isdigit():
            return ParsedWhatsAppCommand(action="invalid_sleep", raw=cleaned)
        hours = int(num_str)
        if hours < MIN_SLEEP_HOURS or hours > MAX_SLEEP_HOURS:
            return ParsedWhatsAppCommand(action="invalid_sleep", raw=cleaned)
        return ParsedWhatsAppCommand(action="sleep", hours=hours, raw=cleaned)

    return None


def is_whatsapp_alert_allowed(
    prefs: dict[str, Any] | None,
    now_utc: datetime | None = None,
) -> tuple[bool, str]:
    """Check persisted STOP / SLEEP state before sending an outbound WhatsApp alert."""
    if not prefs:
        return True, "allowed"
    if prefs.get("enabled") is False:
        return False, "paused_by_user_stop"

    raw_until = prefs.get("sleep_until")
    if isinstance(raw_until, str) and raw_until.strip():
        try:
            until_dt = datetime.fromisoformat(raw_until.strip().replace("Z", "+00:00"))
            if until_dt.tzinfo is None:
                until_dt = until_dt.replace(tzinfo=timezone.utc)
            ref = now_utc or datetime.now(timezone.utc)
            if ref.tzinfo is None:
                ref = ref.replace(tzinfo=timezone.utc)
            if ref < until_dt:
                return False, f"snoozed_until_{until_dt.isoformat()}"
        except ValueError:
            pass

    return True, "allowed"


def handle_whatsapp_command(
    text: str,
    *,
    store: StateStore,
    now_utc: datetime | None = None,
) -> tuple[bool, str | None]:
    """Execute a parsed WhatsApp command against StateStore and return (handled, ack_reply)."""
    cmd = parse_whatsapp_command(text)
    if cmd is None:
        return False, None

    ref = now_utc or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)

    if cmd.action == "stop":
        store.set_whatsapp_prefs(enabled=False, sleep_until=None, last_command="STOP")
        return True, "WhatsApp alerts paused. Reply START anytime to resume. 🔕"

    if cmd.action == "start":
        store.set_whatsapp_prefs(enabled=True, sleep_until=None, last_command="START")
        return True, "WhatsApp alerts resumed. You're back on the radar. 🔔"

    if cmd.action == "sleep" and cmd.hours is not None:
        wake_utc = ref + timedelta(hours=cmd.hours)
        wake_uk = wake_utc.astimezone(UK_TZ)
        store.set_whatsapp_prefs(enabled=True, sleep_until=wake_utc, last_command=f"SLEEP {cmd.hours}")
        unit = "hour" if cmd.hours == 1 else "hours"
        wake_label = wake_uk.strftime("%H:%M UK")
        return (
            True,
            f"Alerts snoozed for {cmd.hours} {unit} (until {wake_label}). Reply START anytime to resume. 😴",
        )

    if cmd.action == "invalid_sleep":
        return (
            True,
            f"Use SLEEP for {DEFAULT_SLEEP_HOURS}h, or SLEEP <hours> ({MIN_SLEEP_HOURS}-{MAX_SLEEP_HOURS}). 😴",
        )

    return False, None


def normalise_phone(phone: str) -> str:
    """Strip +, spaces, and dashes to compare E.164 phone numbers consistently."""
    return re.sub(r"[^0-9]", "", phone or "")


def extract_incoming_whatsapp_messages(payload: dict[str, Any]) -> list[tuple[str, str]]:
    """Extract (sender_phone, text_body) pairs from a Meta WhatsApp Cloud API webhook payload."""
    results: list[tuple[str, str]] = []
    entries = payload.get("entry")
    if not isinstance(entries, list):
        return results
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        changes = entry.get("changes")
        if not isinstance(changes, list):
            continue
        for change in changes:
            if not isinstance(change, dict):
                continue
            value = change.get("value")
            if not isinstance(value, dict):
                continue
            messages = value.get("messages")
            if not isinstance(messages, list):
                continue
            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                if msg.get("type") != "text":
                    continue
                sender = str(msg.get("from") or "").strip()
                text_obj = msg.get("text")
                body = str(text_obj.get("body") or "").strip() if isinstance(text_obj, dict) else ""
                if sender and body:
                    results.append((sender, body))
    return results
