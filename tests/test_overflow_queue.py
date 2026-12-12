"""Unit tests for overflow email batching (max 10/email, no minimum, >= 2h spacing)."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from regektai.cli import cmd_drain_overflow
from regektai.config import RegektConfig, save_config
from regektai.store import SQLiteStateStore


def _make_cfg(tmp_path: Path) -> tuple[Path, SQLiteStateStore]:
    db_path = tmp_path / "state.db"
    cfg_path = tmp_path / "cfg.yaml"
    cfg = RegektConfig(
        recipient_name="Aaron",
        recipient_email="test@example.com",
    )
    cfg.storage.backend = "sqlite"
    cfg.storage.sqlite_path = str(db_path)
    cfg.filtering.max_per_email = 10
    cfg.filtering.min_email_spacing_hours = 2.0
    cfg.filtering.enable_overflow_queue = True
    cfg.application_prep.enabled = False
    save_config(cfg, cfg_path)
    return cfg_path, SQLiteStateStore(db_path)


def _drain_args(cfg_path: Path, tmp_path: Path, *, send_live: bool = True, force: bool = False) -> argparse.Namespace:
    return argparse.Namespace(
        config=str(cfg_path),
        dry_run=not send_live,
        send_live=send_live,
        with_prep=False,
        force=force,
        profile=None,
        prep_preview_out=str(tmp_path / "prep.md"),
        preview_out=str(tmp_path / "digest.html"),
    )


def test_overflow_queue_spacing_batch_cap_and_no_minimum(tmp_path: Path) -> None:
    cfg_path, store = _make_cfg(tmp_path)

    # Enqueue 12 matches (11 eligible + 1 whose company was already applied to)
    for i in range(11):
        store.enqueue_overflow_job(
            f"fp-{i}",
            {
                "company": f"Startup {i}",
                "title": f"AI Engineer {i}",
                "location": "London",
                "url": f"https://jobs.ashbyhq.com/s{i}/{i}",
                "adjusted_score": 70.0 + i,
                "why_match": "Strong fit",
                "matched_skills": "Python, TypeScript",
                "verdict": "APPLY_PRIORITY",
            },
        )
    store.enqueue_overflow_job(
        "fp-applied",
        {
            "company": "Already Applied Co",
            "title": "Software Engineer",
            "location": "London",
            "url": "https://jobs.ashbyhq.com/applied/1",
            "adjusted_score": 95.0,
            "why_match": "Fit",
            "matched_skills": "Python",
            "verdict": "APPLY_PRIORITY",
        },
    )
    store.mark_company_applied("Already Applied Co", source="gmail")

    # 1. Last digest sent 1 hour ago -> MUST defer (< 2h spacing)
    store.record_digest_sent_at(datetime.now(timezone.utc) - timedelta(hours=1))
    mock_gmail = MagicMock()
    with patch("regektai.cli.GmailClient", return_value=mock_gmail):
        rc = cmd_drain_overflow(_drain_args(cfg_path, tmp_path))
    assert rc == 0
    assert mock_gmail.send_digest.call_count == 0

    # 2. Last digest sent 2.5 hours ago -> MUST send top 10 (leaving 1 queued, filtering applied co)
    store.record_digest_sent_at(datetime.now(timezone.utc) - timedelta(hours=2, minutes=30))
    mock_gmail.send_digest.return_value = "msg-batch-1"
    with patch("regektai.cli.GmailClient", return_value=mock_gmail):
        rc2 = cmd_drain_overflow(_drain_args(cfg_path, tmp_path))
    assert rc2 == 0
    assert mock_gmail.send_digest.call_count == 1
    sent_digest = mock_gmail.send_digest.call_args.kwargs["digest"]
    assert "Startup 10" in sent_digest.html_body
    assert "Already Applied Co" not in sent_digest.html_body
    remaining = store.list_pending_overflow(limit=20)
    assert len(remaining) == 1
    assert remaining[0]["fingerprint"] == "fp-0"  # lowest-scoring 11th item remains

    # 3. Immediately after batch 1 -> deferred again (< 2h)
    with patch("regektai.cli.GmailClient", return_value=mock_gmail):
        cmd_drain_overflow(_drain_args(cfg_path, tmp_path))
    assert mock_gmail.send_digest.call_count == 1

    # 4. After another >= 2h -> sends the single remaining role (ZERO minimum batch size!)
    store.record_digest_sent_at(datetime.now(timezone.utc) - timedelta(hours=2, minutes=5))
    mock_gmail.send_digest.return_value = "msg-batch-2"
    with patch("regektai.cli.GmailClient", return_value=mock_gmail):
        rc3 = cmd_drain_overflow(_drain_args(cfg_path, tmp_path))
    assert rc3 == 0
    assert mock_gmail.send_digest.call_count == 2
    assert store.list_pending_overflow(limit=20) == []

    # 5. Empty queue -> never sends empty email
    store.record_digest_sent_at(datetime.now(timezone.utc) - timedelta(hours=5))
    with patch("regektai.cli.GmailClient", return_value=mock_gmail):
        rc4 = cmd_drain_overflow(_drain_args(cfg_path, tmp_path))
    assert rc4 == 0
    assert mock_gmail.send_digest.call_count == 2
