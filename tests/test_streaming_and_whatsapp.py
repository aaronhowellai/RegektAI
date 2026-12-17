"""Stubbed unit tests for 4-tier freshness streaming rules, ATS email badges, and CallMeBot WhatsApp alerts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from regektai.config import StreamingConfig
from regektai.mailer import DigestMatchItem, render_apple_digest
from regektai.streaming import (
    classify_freshness_tier,
    format_ats_label,
    is_in_quiet_hours,
    should_stream_now,
)
from regektai.whatsapp import (
    build_meta_whatsapp_payload,
    format_whatsapp_flash_alert,
    send_callmebot_whatsapp,
    send_meta_whatsapp_cloud,
)

UK_TZ = ZoneInfo("Europe/London")


def test_classify_freshness_tiers() -> None:
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    assert classify_freshness_tier(now - timedelta(hours=3), now) == "flash_24h"
    assert classify_freshness_tier(now - timedelta(hours=23, minutes=59), now) == "flash_24h"
    assert classify_freshness_tier(now - timedelta(hours=24), now) == "priority_48h"
    assert classify_freshness_tier(now - timedelta(hours=47), now) == "priority_48h"
    assert classify_freshness_tier(now - timedelta(hours=48), now) == "closing_72h"
    assert classify_freshness_tier(now - timedelta(hours=71), now) == "closing_72h"
    assert classify_freshness_tier(now - timedelta(hours=72), now) == "normal"
    assert classify_freshness_tier(None, now) == "normal"


def test_tier1_flash_quiet_hours_2am_to_4am_uk() -> None:
    cfg = StreamingConfig()
    assert cfg.tier1_quiet_start_hour == 2
    assert cfg.tier1_quiet_end_hour == 4

    # Quiet between 02:00 and 03:59 UK
    assert is_in_quiet_hours(datetime(2026, 12, 16, 2, 0, tzinfo=UK_TZ), 2, 4) is True
    assert is_in_quiet_hours(datetime(2026, 12, 16, 3, 59, tzinfo=UK_TZ), 2, 4) is True
    assert should_stream_now("flash_24h", datetime(2026, 12, 16, 2, 30, tzinfo=UK_TZ), cfg) is False

    # Active around the clock outside 02:00-04:00 (01:59, 04:00, 14:00, 23:45)
    for h in (0, 1, 4, 7, 14, 21, 23):
        assert should_stream_now("flash_24h", datetime(2026, 12, 16, h, 15, tzinfo=UK_TZ), cfg) is True


def test_individual_boolean_toggles() -> None:
    midday = datetime(2026, 12, 16, 14, 0, tzinfo=UK_TZ)
    afternoon_closing = datetime(2026, 12, 16, 16, 30, tzinfo=UK_TZ)

    # Master kill switch
    off_cfg = StreamingConfig(enabled=False)
    assert should_stream_now("flash_24h", midday, off_cfg) is False
    assert should_stream_now("priority_48h", midday, off_cfg) is False

    # Individual tier switches
    assert should_stream_now("flash_24h", midday, StreamingConfig(tier1_flash_enabled=False)) is False
    assert should_stream_now("priority_48h", midday, StreamingConfig(tier2_priority_enabled=False)) is False
    assert should_stream_now("closing_72h", afternoon_closing, StreamingConfig(tier3_closing_enabled=True)) is True
    assert should_stream_now("closing_72h", afternoon_closing, StreamingConfig(tier3_closing_enabled=False)) is False
    assert should_stream_now("normal", midday, StreamingConfig(tier4_normal_enabled=True), is_scheduled_morning=False) is False
    assert should_stream_now("normal", midday, StreamingConfig(tier4_normal_enabled=True), is_scheduled_morning=True) is True
    assert should_stream_now("normal", midday, StreamingConfig(tier4_normal_enabled=False), is_scheduled_morning=True) is False


def test_ats_badge_in_email_and_whatsapp() -> None:
    assert format_ats_label("ashby") == "Ashby"
    assert format_ats_label("workday") == "Workday"
    assert format_ats_label("sitemap_careers") == "Custom / Proprietary"
    assert format_ats_label("") == "Custom / Proprietary"

    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    item = DigestMatchItem(
        company="Board Intelligence",
        title="Product Engineer - AI Evaluation",
        location="London",
        url="https://jobs.lever.co/boardintelligence/123",
        vertical="ai_startup",
        adjusted_score=86.5,
        posted_at=now - timedelta(hours=4),
        gateway=True,
        ats_source="lever",
    )

    # Email with ATS badge enabled
    d_on = render_apple_digest(
        recipient_name="Aaron",
        slot_label="Intraday Flash",
        run_date_uk="16 Dec 2026, 12:00 UK",
        min_score=70.0,
        daily_cap=12,
        sent_today_total=1,
        verticals=["ai_startup"],
        matches=[item],
        skips=[],
        now_utc=now,
        include_ats_badge=True,
    )
    assert "Lever" in d_on.html_body
    assert "Lever" in d_on.text_body

    # Email with ATS badge toggled off
    d_off = render_apple_digest(
        recipient_name="Aaron",
        slot_label="Intraday Flash",
        run_date_uk="16 Dec 2026, 12:00 UK",
        min_score=70.0,
        daily_cap=12,
        sent_today_total=1,
        verticals=["ai_startup"],
        matches=[item],
        skips=[],
        now_utc=now,
        include_ats_badge=False,
    )
    assert "&middot; Lever" not in d_off.html_body

    # Default compact inbox ping mode (link-free count + prompt to check Gmail)
    wa_compact = format_whatsapp_flash_alert(
        [item],
        cfg=StreamingConfig(),
        prep_doc_url="https://docs.google.com/document/d/abc/edit",
        now_utc=now,
    )
    assert wa_compact == "Hi Aaron,\n\n*1 new role* just landed in your Gmail inbox. Check it to review and apply."
    assert "http" not in wa_compact

    p_compact_tmpl = build_meta_whatsapp_payload(
        recipient_phone="+44 7867 868863",
        message=wa_compact,
        template_name="regektai_inbox_alert",
    )
    assert p_compact_tmpl["template"]["components"][0]["parameters"][0]["text"] == "1 new role"

    # Detailed WhatsApp flash alert formatting when compact mode is disabled
    wa_msg = format_whatsapp_flash_alert(
        [item],
        cfg=StreamingConfig(
            include_ats_badge=True,
            whatsapp_include_links=True,
            whatsapp_compact_inbox_ping=False,
        ),
        prep_doc_url="https://docs.google.com/document/d/abc/edit",
        now_utc=now,
    )
    assert "*RegektAI Flash* (1 new role)" in wa_msg
    assert "Board Intelligence" in wa_msg
    assert "Lever" in wa_msg
    assert "Gateway" in wa_msg
    assert "https://jobs.lever.co/boardintelligence/123" in wa_msg
    assert "Prep Doc: https://docs.google.com/document/d/abc/edit" in wa_msg

    # WhatsApp fail-safe when credentials are missing (both Meta Cloud and CallMeBot)
    res_meta = send_meta_whatsapp_cloud(wa_msg, access_token="", phone_number_id="", recipient_phone="")
    assert res_meta["sent"] is False
    assert res_meta["reason"] == "skipped_missing_credentials"

    res_cb = send_callmebot_whatsapp(wa_msg, phone="", api_key="")
    assert res_cb["sent"] is False
    assert res_cb["reason"] == "skipped_missing_credentials"

    # Official Meta WhatsApp Cloud API payload builders (text + 24/7 utility template)
    p_text = build_meta_whatsapp_payload(recipient_phone="+44 7867 868863", message=wa_msg)
    assert p_text["messaging_product"] == "whatsapp"
    assert p_text["to"] == "447867868863"
    assert p_text["type"] == "text"
    assert "Board Intelligence" in p_text["text"]["body"]

    p_tmpl = build_meta_whatsapp_payload(
        recipient_phone="+44 7867 868863",
        message=wa_msg,
        template_name="regektai_role_update",
    )
    assert p_tmpl["type"] == "template"
    assert p_tmpl["template"]["name"] == "regektai_role_update"
    assert p_tmpl["template"]["components"][0]["parameters"][0]["type"] == "text"


def test_meta_whatsapp_template_fallback_to_text(monkeypatch) -> None:
    calls: list[dict] = []

    class FakeResp:
        def __init__(self, status_code: int, text: str) -> None:
            self.status_code = status_code
            self.text = text

    def fake_post(url: str, *, json: dict, headers: dict, timeout: float):
        calls.append(json)
        if json.get("type") == "template":
            return FakeResp(400, '{"error":{"message":"Template pending review"}}')
        return FakeResp(200, '{"messages":[{"id":"wamid.test123"}]}')

    monkeypatch.setattr("regektai.whatsapp.httpx.post", fake_post)
    res = send_meta_whatsapp_cloud(
        "*RegektAI Flash* (1 new role)",
        access_token="tok",
        phone_number_id="12345",
        recipient_phone="447867868863",
        template_name="regektai_role_update",
    )
    assert res["sent"] is True
    assert res["reason"] == "sent_fallback_text"
    assert len(calls) == 2
    assert calls[0]["type"] == "template"
    assert calls[1]["type"] == "text"


def test_intraday_slot_mutes_empty_digest_even_when_send_if_empty_true(tmp_path, monkeypatch) -> None:
    import argparse
    from regektai import cli
    from regektai.config import RegektConfig, save_config

    cfg = RegektConfig()
    cfg.filtering.send_if_empty = True
    cfg.streaming.send_empty_on_intraday = False
    cfg.storage.backend = "sqlite"
    cfg.storage.sqlite_path = str(tmp_path / "state.db")
    cfg_path = tmp_path / "cfg.yaml"
    save_config(cfg, cfg_path)

    sent_emails: list = []
    monkeypatch.setattr(cli.GmailClient, "send_digest", lambda self, **kw: sent_emails.append(kw) or "msg_1")

    args = argparse.Namespace(
        config=str(cfg_path),
        slot="intraday",
        dry_run=False,
        offline=True,
        provider="offline",
        model=None,
        reasoning_effort=None,
        no_agent_audit=True,
        live_crawl=False,
        boards="config/boards.yaml",
        profile=None,
        log_run=False,
        log_path=str(tmp_path / "runs.jsonl"),
        empty=True,
        force=True,
        send_test=False,
        send_live=True,
        with_prep=False,
        create_prep_doc=False,
        prep_preview_out=str(tmp_path / "prep.md"),
        preview_out=str(tmp_path / "preview.html"),
    )
    rc = cli.cmd_run(args)
    assert rc == 0
    assert sent_emails == []

    # Scheduled morning slot with send_if_empty=True still sends the empty heartbeat email
    args.slot = "morning"
    rc_morning = cli.cmd_run(args)
    assert rc_morning == 0
    assert len(sent_emails) == 1
