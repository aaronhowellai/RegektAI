"""Shared pytest fixtures ensuring no unit test ever sends live WhatsApp messages."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _block_live_whatsapp_in_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent any CLI or pipeline test from making live WhatsApp HTTP calls even if .env is loaded."""
    for env_key in (
        "WHATSAPP_ACCESS_TOKEN",
        "WHATSAPP_PHONE_NUMBER_ID",
        "WHATSAPP_RECIPIENT_PHONE",
        "WHATSAPP_TEMPLATE_NAME",
        "CALLMEBOT_PHONE",
        "CALLMEBOT_API_KEY",
    ):
        monkeypatch.delenv(env_key, raising=False)

    monkeypatch.setattr(
        "regektai.cli.send_whatsapp_flash_alert",
        lambda *args, **kwargs: {"sent": False, "reason": "stubbed_in_pytest"},
    )
