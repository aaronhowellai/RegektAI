"""Unit tests for interactive WhatsApp STOP / START / SLEEP commands and webhook server."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from regektai.store import SQLiteStateStore
from regektai.whatsapp_commands import (
    extract_incoming_whatsapp_messages,
    handle_whatsapp_command,
    is_whatsapp_alert_allowed,
    parse_whatsapp_command,
)
from regektai.whatsapp_webhook import process_whatsapp_webhook_event


def test_parse_whatsapp_commands() -> None:
    assert parse_whatsapp_command("STOP").action == "stop"
    assert parse_whatsapp_command("  stop  ").action == "stop"
    assert parse_whatsapp_command("START").action == "start"

    c_default = parse_whatsapp_command("SLEEP")
    assert c_default is not None
    assert c_default.action == "sleep"
    assert c_default.hours == 12

    c_custom = parse_whatsapp_command("sleep 6")
    assert c_custom is not None
    assert c_custom.action == "sleep"
    assert c_custom.hours == 6

    c_h = parse_whatsapp_command("SLEEP 4h")
    assert c_h is not None
    assert c_h.action == "sleep"
    assert c_h.hours == 4

    assert parse_whatsapp_command("SLEEP 0").action == "invalid_sleep"
    assert parse_whatsapp_command("SLEEP abc").action == "invalid_sleep"
    assert parse_whatsapp_command("hello there") is None


def test_stop_start_sleep_persistence_and_gate(tmp_path: Path) -> None:
    store = SQLiteStateStore(tmp_path / "state.db")
    now = datetime(2026, 12, 16, 16, 0, tzinfo=timezone.utc)

    # Default state allows alerts
    allowed, reason = is_whatsapp_alert_allowed(store.get_whatsapp_prefs(), now)
    assert allowed is True
    assert reason == "allowed"

    # STOP pauses alerts
    handled, reply = handle_whatsapp_command("STOP", store=store, now_utc=now)
    assert handled is True
    assert "paused" in (reply or "").lower()
    allowed, reason = is_whatsapp_alert_allowed(store.get_whatsapp_prefs(), now)
    assert allowed is False
    assert reason == "paused_by_user_stop"

    # START resumes alerts
    handled, reply = handle_whatsapp_command("START", store=store, now_utc=now)
    assert handled is True
    assert "resumed" in (reply or "").lower()
    allowed, _ = is_whatsapp_alert_allowed(store.get_whatsapp_prefs(), now)
    assert allowed is True

    # SLEEP (default 12h) snoozes for 12h then auto-resumes
    handled, reply = handle_whatsapp_command("SLEEP", store=store, now_utc=now)
    assert handled is True
    assert "12 hours" in (reply or "")
    assert "04:00 UK" in (reply or "")
    allowed_during, reason_during = is_whatsapp_alert_allowed(
        store.get_whatsapp_prefs(),
        now + timedelta(hours=6),
    )
    assert allowed_during is False
    assert reason_during.startswith("snoozed_until_")

    allowed_after, _ = is_whatsapp_alert_allowed(
        store.get_whatsapp_prefs(),
        now + timedelta(hours=12, minutes=1),
    )
    assert allowed_after is True

    # SLEEP 3 snoozes for 3h and START clears it early
    handled, reply = handle_whatsapp_command("SLEEP 3", store=store, now_utc=now)
    assert handled is True
    assert "3 hours" in (reply or "")
    assert "19:00 UK" in (reply or "")
    assert is_whatsapp_alert_allowed(store.get_whatsapp_prefs(), now + timedelta(hours=1))[0] is False

    handle_whatsapp_command("START", store=store, now_utc=now + timedelta(hours=1))
    assert is_whatsapp_alert_allowed(store.get_whatsapp_prefs(), now + timedelta(hours=1))[0] is True


def test_webhook_event_processing_and_allowlist(tmp_path: Path) -> None:
    store = SQLiteStateStore(tmp_path / "state.db")
    sent_replies: list[tuple[str, str]] = []

    def fake_reply(to_phone: str, text: str) -> dict:
        sent_replies.append((to_phone, text))
        return {"sent": True, "reason": "sent"}

    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {"from": "447867868863", "type": "text", "text": {"body": "SLEEP 5"}},
                                {"from": "441111111111", "type": "text", "text": {"body": "STOP"}},
                            ]
                        }
                    }
                ]
            }
        ],
    }

    msgs = extract_incoming_whatsapp_messages(payload)
    assert len(msgs) == 2

    outcomes = process_whatsapp_webhook_event(
        payload,
        store=store,
        allowed_phone="+44 7867 868863",
        reply_fn=fake_reply,
    )
    assert len(outcomes) == 2
    assert outcomes[0]["handled"] is True
    assert outcomes[1]["handled"] is False
    assert outcomes[1]["reason"] == "unauthorized_sender"
    assert len(sent_replies) == 1
    assert sent_replies[0][0] == "447867868863"
    assert "5 hours" in sent_replies[0][1]
    # Unauthorized STOP did not override authorized SLEEP 5
    assert store.get_whatsapp_prefs()["enabled"] is True
    assert store.get_whatsapp_prefs()["sleep_until"] is not None
