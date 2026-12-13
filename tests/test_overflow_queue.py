"""Unit tests for overflow email batching, replay safety, poison isolation, staleness, and Cloud Run read-only paths."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from regektai.cli import cmd_drain_overflow, cmd_run
from regektai.config import RegektConfig, save_config
from regektai.crawler import (
    BoardTarget,
    crawl_boards,
    fetch_board_jobs,
    parse_ashby_payload,
    parse_bamboohr_payload,
    parse_greenhouse_payload,
    parse_lever_payload,
    parse_personio_xml,
    parse_pinpoint_payload,
    parse_recruitee_payload,
    parse_remotive_payload,
    parse_rippling_payload,
    parse_smartrecruiters_payload,
    parse_teamtailor_rss,
    parse_workable_payload,
)
from regektai.firestore_store import FirestoreStateStore
from regektai.gmail_client import GmailClientError
from regektai.google_jobs import search_google_jobs
from regektai.mailer import DigestMatchItem
from regektai.models import JobCandidate as LeafJobCandidate
from regektai.models import OverflowJobPayload, is_valid_https_url
from regektai.models import RawATSJob as LeafRawATSJob
from regektai.profile import load_candidate_profile
from regektai.scorer import RawATSJob
from regektai.self_hosted import parse_amazon_jobs_payload, parse_netflix_jobs_payload
from regektai.sitemap_careers import parse_career_page_html
from regektai.store import SQLiteStateStore
from regektai.verifier import JobCandidate
from regektai.web_search import SearchHit, verify_and_parse_company_job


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
    cfg.filtering.min_score_threshold = 70.0
    cfg.application_prep.enabled = False
    cfg.gmail_triage.enabled = False
    cfg.llm_verifier.provider = "offline"
    cfg.llm_verifier.enable_agent_audit = False
    save_config(cfg, cfg_path)
    return cfg_path, SQLiteStateStore(db_path)


def _drain_args(
    cfg_path: Path,
    tmp_path: Path,
    *,
    send_live: bool = True,
    force: bool = False,
    preview_out: str | None = None,
    prep_preview_out: str | None = None,
) -> argparse.Namespace:
    return argparse.Namespace(
        config=str(cfg_path),
        dry_run=not send_live,
        send_live=send_live,
        with_prep=False,
        force=force,
        profile=None,
        prep_preview_out=prep_preview_out if prep_preview_out is not None else str(tmp_path / "prep.md"),
        preview_out=preview_out if preview_out is not None else str(tmp_path / "digest.html"),
    )


def _run_args(
    cfg_path: Path,
    tmp_path: Path,
    *,
    live_crawl: bool = True,
    send_live: bool = True,
    dry_run: bool = False,
    preview_out: str | None = None,
    prep_preview_out: str | None = None,
    log_path: str | None = None,
) -> argparse.Namespace:
    return argparse.Namespace(
        config=str(cfg_path),
        slot="morning",
        dry_run=dry_run,
        offline=True,
        provider="offline",
        model=None,
        reasoning_effort=None,
        no_agent_audit=True,
        live_crawl=live_crawl,
        boards="config/boards.yaml",
        profile="config/candidate_profile.example.yaml",
        log_run=True,
        log_path=log_path if log_path is not None else str(tmp_path / "runs.jsonl"),
        empty=False,
        force=True,
        send_test=False,
        send_live=send_live,
        with_prep=False,
        create_prep_doc=False,
        prep_preview_out=prep_preview_out if prep_preview_out is not None else str(tmp_path / "prep_run.md"),
        preview_out=preview_out if preview_out is not None else str(tmp_path / "digest_run.html"),
    )


def _make_fake_firestore() -> object:
    class _FakeSnap:
        def __init__(self, doc_id: str, data: dict | None):
            self.id = doc_id
            self._data = data
            self.exists = data is not None

        def to_dict(self) -> dict | None:
            return dict(self._data) if self._data is not None else None

    class _FakeQuery:
        def __init__(self, docs: dict[str, dict], filters: list[tuple[str, object]]):
            self._docs = docs
            self._filters = filters

        def where(self, field: str | None = None, _op: str | None = None, value: object = None, *, filter=None):  # noqa: A002
            if filter is not None:
                return _FakeQuery(self._docs, [*self._filters, (filter.field_path, filter.value)])
            return _FakeQuery(self._docs, [*self._filters, (str(field), value)])

        def limit(self, _n: int) -> "_FakeQuery":
            return self

        def stream(self):
            for doc_id, data in list(self._docs.items()):
                if all(data.get(f) == v for f, v in self._filters):
                    yield _FakeSnap(doc_id, data)

    class _FakeDocRef:
        def __init__(self, docs: dict[str, dict], doc_id: str):
            self._docs = docs
            self._doc_id = doc_id

        def get(self) -> _FakeSnap:
            return _FakeSnap(self._doc_id, self._docs.get(self._doc_id))

        def set(self, data: dict, merge: bool = False) -> None:
            if merge and self._doc_id in self._docs:
                self._docs[self._doc_id].update(data)
            else:
                self._docs[self._doc_id] = dict(data)

        def delete(self) -> None:
            self._docs.pop(self._doc_id, None)

    class _FakeCollection:
        def __init__(self):
            self._docs: dict[str, dict] = {}

        def document(self, doc_id: str) -> _FakeDocRef:
            return _FakeDocRef(self._docs, doc_id)

        def where(self, field: str | None = None, op: str | None = None, value: object = None, *, filter=None):  # noqa: A002
            return _FakeQuery(self._docs, []).where(field, op, value, filter=filter)

    class _FakeFirestore:
        def __init__(self):
            self._cols: dict[str, _FakeCollection] = {}

        def collection(self, name: str) -> _FakeCollection:
            return self._cols.setdefault(name, _FakeCollection())

    return _FakeFirestore()


def test_models_leaf_reexports_and_https_url_validation() -> None:
    """Verify backwards-compatible re-exports and https://-only URL validation on domain models."""
    assert RawATSJob is LeafRawATSJob
    assert JobCandidate is LeafJobCandidate

    models_src = Path("src/regektai/models.py").read_text(encoding="utf-8")
    assert "from regektai" not in models_src and "import regektai" not in models_src

    for bad_url in ("javascript:alert(1)", "data:text/html,<h1>x</h1>", "http://example.com/job", "", "   "):
        with pytest.raises(ValidationError):
            RawATSJob(
                company="Acme",
                title="AI Engineer",
                location="London",
                url=bad_url,
                vertical="ai_startup",
                ats_source="ashby",
                jd_text="Python",
            )
        with pytest.raises(ValidationError):
            DigestMatchItem(
                company="Acme",
                title="AI Engineer",
                location="London",
                url=bad_url,
                vertical="ai_startup",
                adjusted_score=85.0,
            )
        with pytest.raises(ValidationError):
            OverflowJobPayload(
                fingerprint="fp-bad",
                company="Acme",
                title="AI Engineer",
                url=bad_url,
                adjusted_score=85.0,
            )


def test_overflow_queue_spacing_batch_cap_and_no_minimum(tmp_path: Path) -> None:
    cfg_path, store = _make_cfg(tmp_path)

    # Enqueue 12 matches using legacy field names (why_match/matched_skills) to verify fallback upgrade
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

    # 1. Last digest sent 1 hour ago -> MUST defer (< 1h 55m effective spacing)
    t0 = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
    store.record_digest_sent_at(t0 - timedelta(hours=1))
    mock_gmail = MagicMock()
    with patch("regektai.cli.GmailClient", return_value=mock_gmail):
        rc = cmd_drain_overflow(_drain_args(cfg_path, tmp_path), now_utc=t0)
    assert rc == 0
    assert mock_gmail.send_digest.call_count == 0

    # 2. Last digest sent 2.5 hours ago -> MUST send top 10 with tech_stack populated in HTML
    store.record_digest_sent_at(t0 - timedelta(hours=2, minutes=30))
    mock_gmail.send_digest.return_value = "msg-batch-1"
    with patch("regektai.cli.GmailClient", return_value=mock_gmail):
        rc2 = cmd_drain_overflow(_drain_args(cfg_path, tmp_path), now_utc=t0)
    assert rc2 == 0
    assert mock_gmail.send_digest.call_count == 1
    sent_digest = mock_gmail.send_digest.call_args.kwargs["digest"]
    assert "Startup 10" in sent_digest.html_body
    assert "Python, TypeScript" in sent_digest.html_body
    assert "Already Applied Co" not in sent_digest.html_body
    remaining = store.list_pending_overflow(limit=20)
    assert len(remaining) == 1
    assert remaining[0]["fingerprint"] == "fp-0"

    # 3. Immediately after batch 1 -> deferred again
    with patch("regektai.cli.GmailClient", return_value=mock_gmail):
        cmd_drain_overflow(_drain_args(cfg_path, tmp_path), now_utc=t0 + timedelta(minutes=10))
    assert mock_gmail.send_digest.call_count == 1

    # 4. After >= 2h -> sends single remaining role (ZERO minimum batch size!)
    mock_gmail.send_digest.return_value = "msg-batch-2"
    with patch("regektai.cli.GmailClient", return_value=mock_gmail):
        rc3 = cmd_drain_overflow(_drain_args(cfg_path, tmp_path), now_utc=t0 + timedelta(hours=2, minutes=5))
    assert rc3 == 0
    assert mock_gmail.send_digest.call_count == 2
    assert store.list_pending_overflow(limit=20) == []

    # 5. Empty queue -> never sends empty email
    with patch("regektai.cli.GmailClient", return_value=mock_gmail):
        rc4 = cmd_drain_overflow(_drain_args(cfg_path, tmp_path), now_utc=t0 + timedelta(hours=5))
    assert rc4 == 0
    assert mock_gmail.send_digest.call_count == 2


def test_end_to_end_cmd_run_gt10_matches_into_overflow_and_drain(tmp_path: Path) -> None:
    """Verify cmd_run with >10 matches queues OverflowJobPayload without AttributeError and drains with tech_stack."""
    cfg_path, store = _make_cfg(tmp_path)
    posted_ts = datetime(2026, 12, 12, 6, 0, 0, tzinfo=timezone.utc)
    raw_jobs = [
        RawATSJob(
            company=f"VentureAI {i}",
            title="AI & Automation Engineer",
            location="London, UK",
            url=f"https://jobs.ashbyhq.com/venture-{i}/role-{i}",
            vertical="ai_startup",
            ats_source="ashby",
            jd_text=(
                "Build Python FastAPI services, React TypeScript frontends, n8n workflows, "
                "PostgreSQL pgvector RAG pipelines, AWS Lambdas, and LLM agents. No minimum years required."
            ),
            posted_at=posted_ts,
        )
        for i in range(13)
    ]

    t_run = datetime(2026, 12, 12, 7, 35, 0, tzinfo=timezone.utc)
    mock_gmail = MagicMock()
    mock_gmail.send_digest.side_effect = ["msg-email-1", "msg-overflow-1"]

    with (
        patch("regektai.cli.load_board_registry", return_value=[]),
        patch("regektai.cli.crawl_boards", return_value=(raw_jobs, [])),
        patch("regektai.cli.GmailClient", return_value=mock_gmail),
        patch("regektai.cli._utc_now", return_value=t_run),
    ):
        rc = cmd_run(_run_args(cfg_path, tmp_path))

    assert rc == 0
    assert mock_gmail.send_digest.call_count == 1
    assert store.get_last_crawl_run_at() == t_run

    queued = store.list_pending_overflow(limit=20)
    assert len(queued) == 3
    for row in queued:
        parsed = OverflowJobPayload.model_validate(row)
        assert parsed.one_line_fit_reason != ""
        assert "Python" in parsed.tech_stack
        assert parsed.posted_at == posted_ts

    # Drain at +1h 56m (within the 5-minute spacing grace window for 2.0h spacing)
    t_drain = t_run + timedelta(hours=1, minutes=56)
    with patch("regektai.cli.GmailClient", return_value=mock_gmail):
        rc_drain = cmd_drain_overflow(_drain_args(cfg_path, tmp_path), now_utc=t_drain)

    assert rc_drain == 0
    assert mock_gmail.send_digest.call_count == 2
    overflow_digest = mock_gmail.send_digest.call_args.kwargs["digest"]
    assert "Python" in overflow_digest.html_body
    assert store.list_pending_overflow(limit=20) == []


def test_overflow_poison_row_isolation_sqlite_and_firestore(tmp_path: Path) -> None:
    """Corrupt overflow rows transition to status='poison' instead of crashing or stalling drains."""
    cfg_path, store = _make_cfg(tmp_path)

    # 1. Valid row + schema-invalid row (XSS URL) + broken JSON row in SQLite
    store.enqueue_overflow_job(
        "fp-valid",
        OverflowJobPayload(
            fingerprint="fp-valid",
            company="Good Startup",
            title="AI Engineer",
            location="London",
            url="https://jobs.ashbyhq.com/good/1",
            adjusted_score=84.0,
            one_line_fit_reason="Strong Python/LLM fit",
            tech_stack="Python, GenAI/LLMs",
        ).to_storage_dict(),
    )
    store.enqueue_overflow_job(
        "fp-xss",
        {
            "company": "Evil Corp",
            "title": "Engineer",
            "url": "javascript:alert(1)",
            "adjusted_score": 99.0,
        },
    )
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            "INSERT INTO overflow_queue (fingerprint, adjusted_score, status, payload_json, queued_at_utc) "
            "VALUES (?, ?, 'pending', ?, ?)",
            ("fp-bad-json", 98.0, "{broken-json", datetime.now(timezone.utc).isoformat()),
        )

    t0 = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
    mock_gmail = MagicMock()
    mock_gmail.send_digest.return_value = "msg-clean"
    with patch("regektai.cli.GmailClient", return_value=mock_gmail):
        rc = cmd_drain_overflow(_drain_args(cfg_path, tmp_path), now_utc=t0)

    assert rc == 0
    assert mock_gmail.send_digest.call_count == 1
    sent_html = mock_gmail.send_digest.call_args.kwargs["digest"].html_body
    assert "Good Startup" in sent_html
    assert "Evil Corp" not in sent_html
    assert store.list_pending_overflow(limit=20) == []

    with sqlite3.connect(store.db_path) as conn:
        statuses = dict(conn.execute("SELECT fingerprint, status FROM overflow_queue").fetchall())
    assert statuses == {"fp-valid": "sent", "fp-xss": "poison", "fp-bad-json": "poison"}

    # 2. Verify FirestoreStateStore poison/rollback/crawl_run_at parity with fake Firestore client
    fs = FirestoreStateStore(client=_make_fake_firestore(), collection_prefix="regektai")
    fs.enqueue_overflow_job("fp-bad", {"company": "", "url": "http://bad", "adjusted_score": 90.0})
    fs.mark_overflow_status(["fp-bad"], status="poison", day_uk="2026-12-12")
    assert fs.list_pending_overflow(limit=10) == []
    fs.record_crawl_run_at(t0)
    assert fs.get_last_crawl_run_at() == t0
    fs.record_digest_sent_at(t0)
    assert fs.get_last_digest_sent_at() == t0
    fs.restore_digest_sent_at(None)
    assert fs.get_last_digest_sent_at() is None


def test_overflow_spacing_grace_window_boundary(tmp_path: Path) -> None:
    """Verify 5-minute spacing grace window (1h 55m floor for 2.0h spacing) prevents clock-slip."""
    cfg_path, store = _make_cfg(tmp_path)
    store.enqueue_overflow_job(
        "fp-1",
        OverflowJobPayload(
            fingerprint="fp-1",
            company="ClockSafe AI",
            title="AI Engineer",
            location="London",
            url="https://jobs.ashbyhq.com/clocksafe/1",
            adjusted_score=85.0,
            one_line_fit_reason="Strong match",
            tech_stack="Python, AWS",
        ).to_storage_dict(),
    )
    last_sent = datetime(2026, 12, 12, 9, 45, 10, tzinfo=timezone.utc)
    store.record_digest_sent_at(last_sent)

    mock_gmail = MagicMock()
    mock_gmail.send_digest.return_value = "msg-grace"

    # 1h 54m 59s elapsed -> MUST defer
    with patch("regektai.cli.GmailClient", return_value=mock_gmail):
        rc_early = cmd_drain_overflow(
            _drain_args(cfg_path, tmp_path),
            now_utc=last_sent + timedelta(hours=1, minutes=54, seconds=59),
        )
    assert rc_early == 0
    assert mock_gmail.send_digest.call_count == 0

    # Exactly 1h 55m 00s elapsed -> MUST send
    with patch("regektai.cli.GmailClient", return_value=mock_gmail):
        rc_exact = cmd_drain_overflow(
            _drain_args(cfg_path, tmp_path),
            now_utc=last_sent + timedelta(hours=1, minutes=55, seconds=0),
        )
    assert rc_exact == 0
    assert mock_gmail.send_digest.call_count == 1
    assert store.list_pending_overflow(limit=10) == []


def test_presend_commit_and_rollback_on_gmail_client_error(tmp_path: Path) -> None:
    """Verify state commits before Gmail send and rolls back ONLY on pre-send GmailClientError."""
    cfg_path, store = _make_cfg(tmp_path)
    prev_sent = datetime(2026, 12, 12, 6, 0, 0, tzinfo=timezone.utc)
    store.record_digest_sent_at(prev_sent)

    # Part A: cmd_run pre-send commit + GmailClientError rollback
    raw_jobs = [
        RawATSJob(
            company=f"RollbackCo {i}",
            title="AI & Automation Engineer",
            location="London, UK",
            url=f"https://jobs.ashbyhq.com/rb-{i}/role-{i}",
            vertical="ai_startup",
            ats_source="ashby",
            jd_text="Python FastAPI React TypeScript n8n PostgreSQL AWS LLM agents.",
        )
        for i in range(11)
    ]

    saw_committed_before_send = False

    def _fail_presend(**_kwargs) -> str:
        nonlocal saw_committed_before_send
        # Verify state was ALREADY committed before Gmail send ran
        saw_committed_before_send = (
            len(store.list_pending_overflow(limit=10)) == 1
            and store.get_last_digest_sent_at() != prev_sent
        )
        raise GmailClientError("Missing OAuth token before send")

    mock_gmail = MagicMock()
    mock_gmail.send_digest.side_effect = _fail_presend
    t_run = datetime(2026, 12, 12, 7, 30, 0, tzinfo=timezone.utc)
    with (
        patch("regektai.cli.load_board_registry", return_value=[]),
        patch("regektai.cli.crawl_boards", return_value=(raw_jobs, [])),
        patch("regektai.cli.GmailClient", return_value=mock_gmail),
        patch("regektai.cli._utc_now", return_value=t_run),
    ):
        rc = cmd_run(_run_args(cfg_path, tmp_path))

    assert rc == 1
    assert saw_committed_before_send is True
    assert store.list_pending_overflow(limit=10) == []
    assert store.get_last_digest_sent_at() == prev_sent
    assert store.count_sent_on_day("2026-12-12") == 0
    assert store.get_last_crawl_run_at() is None

    # Part B: cmd_drain_overflow pre-send commit + GmailClientError rollback
    payload = OverflowJobPayload(
        fingerprint="fp-rb-1",
        company="DrainRollback AI",
        title="AI Engineer",
        location="London",
        url="https://jobs.ashbyhq.com/drb/1",
        adjusted_score=86.0,
        one_line_fit_reason="Great fit",
        tech_stack="Python, TypeScript",
    )
    store.enqueue_overflow_job(payload.fingerprint, payload.to_storage_dict())
    store.record_seen_job(
        payload.fingerprint,
        payload.url,
        payload.company,
        payload.title,
        payload.adjusted_score,
        payload.verdict,
        False,
        "2026-12-12",
    )

    drain_committed_before_send = False

    def _fail_drain_presend(**_kwargs) -> str:
        nonlocal drain_committed_before_send
        drain_committed_before_send = (
            store.list_pending_overflow(limit=10) == []
            and store.count_sent_on_day("2026-12-12") == 1
        )
        raise GmailClientError("OAuth refresh failed pre-send")

    mock_gmail.send_digest.side_effect = _fail_drain_presend
    t_drain = prev_sent + timedelta(hours=3)
    with patch("regektai.cli.GmailClient", return_value=mock_gmail):
        rc_drain = cmd_drain_overflow(_drain_args(cfg_path, tmp_path), now_utc=t_drain)

    assert rc_drain == 1
    assert drain_committed_before_send is True
    # Rolled back to pending and previous timestamp restored
    pending_after = store.list_pending_overflow(limit=10)
    assert len(pending_after) == 1
    assert pending_after[0]["fingerprint"] == "fp-rb-1"
    assert store.get_last_digest_sent_at() == prev_sent
    assert store.count_sent_on_day("2026-12-12") == 0

    # Part C: Ambiguous post-dispatch error (non-GmailClientError) MUST NOT roll back (prevents replay)
    mock_gmail.send_digest.side_effect = TimeoutError("Socket read timed out after dispatch")
    with patch("regektai.cli.GmailClient", return_value=mock_gmail):
        with pytest.raises(TimeoutError):
            cmd_drain_overflow(_drain_args(cfg_path, tmp_path), now_utc=t_drain)
    assert store.list_pending_overflow(limit=10) == []
    assert store.get_last_digest_sent_at() == t_drain


def test_overflow_drain_26h_crawl_staleness_error_log(tmp_path: Path, monkeypatch, capsys) -> None:
    """Emit severity=ERROR overflow_staleness event when last_crawl_run_at > 26h, even on empty queue."""
    cfg_path, store = _make_cfg(tmp_path)
    monkeypatch.setenv("REGEKTAI_JSON_LOGS", "true")
    now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)

    # 27h stale -> MUST emit ERROR overflow_staleness with drain_id
    store.record_crawl_run_at(now - timedelta(hours=27))
    rc = cmd_drain_overflow(_drain_args(cfg_path, tmp_path), now_utc=now)
    assert rc == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines() if line.strip()]
    staleness_events = [e for e in lines if e.get("stage") == "overflow_staleness"]
    assert len(staleness_events) == 1
    assert staleness_events[0]["severity"] == "ERROR"
    assert staleness_events[0]["drain_id"]
    assert staleness_events[0]["age_hours"] == 27.0

    # 25h fresh -> MUST NOT emit overflow_staleness
    store.record_crawl_run_at(now - timedelta(hours=25))
    rc2 = cmd_drain_overflow(_drain_args(cfg_path, tmp_path), now_utc=now)
    assert rc2 == 0
    lines2 = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines() if line.strip()]
    assert not any(e.get("stage") == "overflow_staleness" for e in lines2)


def test_cloud_run_job_readonly_app_dir_zero_writes(tmp_path: Path, monkeypatch) -> None:
    """Verify cmd_run and cmd_drain_overflow perform zero writes under read-only cwd when CLOUD_RUN_JOB is set."""
    cfg_path, store = _make_cfg(tmp_path)
    store.enqueue_overflow_job(
        "fp-ro-1",
        OverflowJobPayload(
            fingerprint="fp-ro-1",
            company="ReadOnly AI",
            title="AI Engineer",
            location="London",
            url="https://jobs.ashbyhq.com/ro/1",
            adjusted_score=85.0,
            one_line_fit_reason="Strong match",
            tech_stack="Python, React",
        ).to_storage_dict(),
    )

    ro_app = tmp_path / "readonly_app"
    ro_app.mkdir()
    os.chmod(ro_app, 0o555)
    monkeypatch.chdir(ro_app)
    monkeypatch.setenv("CLOUD_RUN_JOB", "regektai-job")

    mock_gmail = MagicMock()
    mock_gmail.send_digest.return_value = "msg-ro"
    t0 = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)

    tmp_run_preview = Path("/tmp/regektai/digest_preview.html")
    tmp_drain_preview = Path("/tmp/regektai/digest_overflow_preview.html")
    for p in (tmp_run_preview, tmp_drain_preview):
        if p.exists():
            p.unlink()

    try:
        with patch("regektai.cli.GmailClient", return_value=mock_gmail):
            rc_run = cmd_run(
                _run_args(
                    cfg_path,
                    tmp_path,
                    live_crawl=False,
                    send_live=False,
                    dry_run=True,
                    preview_out="output/digest_preview.html",
                    prep_preview_out="output/prep_preview.md",
                    log_path="data/private/logs/runs.jsonl",
                )
            )
            rc_drain = cmd_drain_overflow(
                _drain_args(
                    cfg_path,
                    tmp_path,
                    send_live=True,
                    preview_out="output/digest_overflow_preview.html",
                    prep_preview_out="output/prep_overflow_preview.md",
                ),
                now_utc=t0,
            )
        assert rc_run == 0
        assert rc_drain == 0
        assert list(ro_app.iterdir()) == []
        assert tmp_run_preview.exists()
        assert tmp_drain_preview.exists()
    finally:
        os.chmod(ro_app, 0o755)
        for p in (tmp_run_preview, tmp_drain_preview):
            if p.exists():
                p.unlink()


def test_connectors_skip_invalid_non_https_urls_without_crashing_crawl(monkeypatch) -> None:
    """Mixed https:// + http:// + javascript: payloads preserve valid jobs without crashing parse_* or crawl_boards."""
    assert is_valid_https_url("https://boards.greenhouse.io/acme/jobs/1") is True
    assert is_valid_https_url("http://boards.greenhouse.io/acme/jobs/1") is False
    assert is_valid_https_url("javascript:alert(1)") is False
    assert is_valid_https_url("https://example.com/has space") is False
    assert is_valid_https_url("") is False

    gh_board = BoardTarget(company="Acme", ats="greenhouse", slug="acme", vertical="ai_startup")
    gh_payload = {
        "jobs": [
            {
                "title": "Legacy HTTP Role",
                "location": {"name": "London, UK"},
                "absolute_url": "http://boards.greenhouse.io/acme/jobs/1",
                "content": "<p>Python</p>",
            },
            {
                "title": "XSS Role",
                "location": {"name": "London, UK"},
                "absolute_url": "javascript:alert(1)",
                "content": "<p>Python</p>",
            },
            {
                "title": "AI Engineer",
                "location": {"name": "London, UK"},
                "absolute_url": "https://boards.greenhouse.io/acme/jobs/2",
                "content": "<p>Build Python and LLM workflows.</p>",
            },
        ]
    }
    gh_jobs = parse_greenhouse_payload(gh_board, gh_payload)
    assert [j.url for j in gh_jobs] == ["https://boards.greenhouse.io/acme/jobs/2"]

    # Spot-check other ATS & self-hosted parsers preserve valid jobs while skipping invalid URLs
    ashby_board = BoardTarget(company="Acme", ats="ashby", slug="acme", vertical="ai_startup")
    ashby_jobs = parse_ashby_payload(
        ashby_board,
        {
            "jobs": [
                {"title": "Bad", "location": "London", "jobUrl": "http://jobs.ashbyhq.com/acme/1"},
                {"title": "Good", "location": "London", "jobUrl": "https://jobs.ashbyhq.com/acme/2"},
            ]
        },
    )
    assert [j.url for j in ashby_jobs] == ["https://jobs.ashbyhq.com/acme/2"]

    lever_board = BoardTarget(company="Acme", ats="lever", slug="acme", vertical="ai_startup")
    lever_jobs = parse_lever_payload(
        lever_board,
        [
            {"text": "Bad", "hostedUrl": "http://jobs.lever.co/acme/1", "categories": {"location": "London"}},
            {"text": "Good", "hostedUrl": "https://jobs.lever.co/acme/2", "categories": {"location": "London"}},
        ],
    )
    assert [j.url for j in lever_jobs] == ["https://jobs.lever.co/acme/2"]

    workable_board = BoardTarget(company="Acme", ats="workable", slug="acme", vertical="ai_startup")
    workable_jobs = parse_workable_payload(
        workable_board,
        [
            {"title": "Bad", "shortcode": "AAA", "url": "http://apply.workable.com/acme/j/AAA/"},
            {"title": "Good", "shortcode": "BBB", "url": "https://apply.workable.com/acme/j/BBB/"},
        ],
    )
    assert [j.url for j in workable_jobs] == ["https://apply.workable.com/acme/j/BBB/"]

    pinpoint_board = BoardTarget(company="Acme", ats="pinpoint", slug="acme", vertical="ai_startup")
    assert [
        j.url
        for j in parse_pinpoint_payload(
            pinpoint_board,
            {
                "data": [
                    {"title": "Bad", "url": "javascript:alert(1)"},
                    {"title": "Good", "url": "https://acme.pinpointhq.com/en/postings/1"},
                ]
            },
        )
    ] == ["https://acme.pinpointhq.com/en/postings/1"]

    sr_board = BoardTarget(company="Acme", ats="smartrecruiters", slug="acme", vertical="ai_startup")
    assert [
        j.url
        for j in parse_smartrecruiters_payload(
            sr_board,
            [{"id": "1", "name": "Bad"}, {"id": "2", "name": "Good"}],
            {"1": {"postingUrl": "http://jobs.smartrecruiters.com/acme/1"}, "2": {"postingUrl": "https://jobs.smartrecruiters.com/acme/2"}},
        )
    ] == ["https://jobs.smartrecruiters.com/acme/2"]

    tt_board = BoardTarget(company="Acme", ats="teamtailor", slug="acme", vertical="ai_startup")
    tt_xml = """<rss><channel>
      <item><title>Bad</title><link>http://acme.teamtailor.com/jobs/1</link><description>Python</description></item>
      <item><title>Good</title><link>https://acme.teamtailor.com/jobs/2</link><description>Python</description></item>
    </channel></rss>"""
    assert [j.url for j in parse_teamtailor_rss(tt_board, tt_xml)] == ["https://acme.teamtailor.com/jobs/2"]

    rec_board = BoardTarget(company="Acme", ats="recruitee", slug="acme", vertical="ai_startup")
    assert [
        j.url
        for j in parse_recruitee_payload(
            rec_board,
            {"offers": [{"title": "Bad", "url": "http://acme.recruitee.com/o/1"}, {"title": "Good", "url": "https://acme.recruitee.com/o/2"}]},
        )
    ] == ["https://acme.recruitee.com/o/2"]

    pers_board = BoardTarget(company="Acme", ats="personio", slug="acme", vertical="ai_startup")
    pers_xml = """<workzag-jobs>
      <position><id>1</id><name>Bad</name><applyUrl>http://acme.jobs.personio.de/job/1</applyUrl></position>
      <position><id>2</id><name>Good</name><applyUrl>https://acme.jobs.personio.de/job/2</applyUrl></position>
    </workzag-jobs>"""
    assert [j.url for j in parse_personio_xml(pers_board, pers_xml)] == ["https://acme.jobs.personio.de/job/2"]

    rem_board = BoardTarget(company="Remotive", ats="remotive", slug="software-dev", vertical="ai_startup")
    assert [
        j.url
        for j in parse_remotive_payload(
            rem_board,
            {"jobs": [{"title": "Bad", "url": "http://remotive.com/1"}, {"title": "Good", "url": "https://remotive.com/2"}]},
        )
    ] == ["https://remotive.com/2"]

    rip_board = BoardTarget(company="Acme", ats="rippling", slug="acme", vertical="ai_startup")
    assert [
        j.url
        for j in parse_rippling_payload(
            rip_board,
            [{"name": "Bad", "uuid": "1", "url": "http://ats.rippling.com/acme/jobs/1"}, {"name": "Good", "uuid": "2", "url": "https://ats.rippling.com/acme/jobs/2"}],
        )
    ] == ["https://ats.rippling.com/acme/jobs/2"]

    bam_board = BoardTarget(company="Acme", ats="bamboohr", slug="acme", vertical="ai_startup")
    assert [
        j.url
        for j in parse_bamboohr_payload(
            bam_board,
            [{"id": "1", "jobOpeningName": "Bad"}, {"id": "2", "jobOpeningName": "Good"}],
            {"1": {"jobOpeningShareUrl": "http://acme.bamboohr.com/careers/1"}, "2": {"jobOpeningShareUrl": "https://acme.bamboohr.com/careers/2"}},
        )
    ] == ["https://acme.bamboohr.com/careers/2"]

    # Self-hosted, sitemap, web_search, and google_jobs skip non-HTTPS URLs cleanly
    amz_jobs = parse_amazon_jobs_payload(
        {
            "jobs": [
                {"title": "Bad", "job_path": "http://www.amazon.jobs/en/jobs/1"},
                {"title": "Good", "job_path": "/en/jobs/2/sde"},
            ]
        }
    )
    assert [j.url for j in amz_jobs] == ["https://www.amazon.jobs/en/jobs/2/sde"]

    nflx_jobs = parse_netflix_jobs_payload(
        {
            "positions": [
                {"id": "1", "name": "Bad", "canonicalPositionUrl": "javascript:alert(1)"},
                {"id": "2", "name": "Good", "canonicalPositionUrl": "https://explore.jobs.netflix.net/careers/job/2"},
            ]
        }
    )
    assert [j.url for j in nflx_jobs] == ["https://explore.jobs.netflix.net/careers/job/2"]

    valid_html = "<html><body><h1>AI Engineer</h1><p>" + ("London Python TypeScript LLM engineering role. " * 10) + "</p></body></html>"
    assert parse_career_page_html(company="Cortile", url="http://cortile.com/careers/ai", html_text=valid_html, vertical="ai_startup") is None
    assert verify_and_parse_company_job(SearchHit(title="AI Engineer", url="http://acme.co.uk/careers/ai"), vertical="ai_startup") is None

    monkeypatch.setenv("SERPAPI_API_KEY", "fake-key")
    google_cards = [
        {
            "title": "Bad HTTP Role",
            "company_name": "HttpCorp",
            "location": "London, UK",
            "description": "Python",
            "apply_options": [{"link": "http://httpcorp.co.uk/careers/1"}],
        },
        {
            "title": "Good HTTPS Role",
            "company_name": "HttpsCorp",
            "location": "London, UK",
            "description": "Python",
            "apply_options": [{"link": "https://httpscorp.co.uk/careers/2"}],
        },
    ]
    with (
        patch("regektai.google_jobs._query_serpapi_google_jobs", return_value=google_cards),
        patch("regektai.google_jobs.verify_live_job_url", return_value=(True, "https://httpscorp.co.uk/careers/2", "ok")),
    ):
        gj_jobs, gj_err = search_google_jobs(queries=(("AI Engineer", "London"),))
    assert gj_err is None
    assert [j.url for j in gj_jobs] == ["https://httpscorp.co.uk/careers/2"]

    # End-to-end crawl_boards with mixed payload preserves valid job with zero errors
    profile = load_candidate_profile("config/candidate_profile.example.yaml")
    with patch("regektai.crawler._fetch_json", return_value=gh_payload):
        crawled, errs = crawl_boards(
            [gh_board],
            enabled_verticals=["ai_startup"],
            profile=profile,
            allowed_locations=["London", "United Kingdom"],
            max_workers=2,
        )
    assert errs == []
    assert [j.url for j in crawled] == ["https://boards.greenhouse.io/acme/jobs/2"]

    # Safety-net: fetch_board_jobs catches unexpected ValidationError instead of crashing crawl_boards
    def _raise_val_error(*_args, **_kwargs):
        RawATSJob(
            company="Broken",
            title="Eng",
            location="London",
            url="http://not-https.example.com",
            vertical="ai_startup",
            ats_source="greenhouse",
            jd_text="Python",
        )

    with (
        patch("regektai.crawler._fetch_json", return_value={"jobs": []}),
        patch("regektai.crawler.parse_greenhouse_payload", side_effect=_raise_val_error),
    ):
        jobs_err, err_msg = fetch_board_jobs(gh_board)
    assert jobs_err == []
    assert err_msg is not None and "Acme (greenhouse:acme)" in err_msg


def test_firestore_poison_quarantine_uses_real_doc_id_even_on_mismatched_or_nonstring_fingerprint(
    tmp_path: Path,
) -> None:
    """Corrupt Firestore overflow docs with mismatched or non-string fingerprint must quarantine the real doc_id."""
    cfg_path, _ = _make_cfg(tmp_path)
    fake_db = _make_fake_firestore()
    fs = FirestoreStateStore(client=fake_db, collection_prefix="regektai")

    col = fake_db.collection("regektai_overflow_queue")
    col.document("doc-valid").set(
        {
            **OverflowJobPayload(
                fingerprint="doc-valid",
                company="Clean AI",
                title="AI Engineer",
                location="London",
                url="https://jobs.ashbyhq.com/clean/1",
                adjusted_score=88.0,
                one_line_fit_reason="Great fit",
                tech_stack="Python, TypeScript",
            ).to_storage_dict(),
            "status": "pending",
            "queued_at_utc": "2026-12-12T08:00:00+00:00",
        }
    )
    col.document("doc-mismatched-fp").set(
        {
            "fingerprint": "wrong-doc-id",
            "company": "Mismatched Corp",
            "title": "AI Engineer",
            "url": "javascript:alert(1)",
            "adjusted_score": 95.0,
            "status": "pending",
            "queued_at_utc": "2026-12-12T08:01:00+00:00",
        }
    )
    col.document("doc-nonstring-fp").set(
        {
            "fingerprint": 12345,
            "company": "",
            "title": "AI Engineer",
            "url": "http://legacy.example.com/1",
            "adjusted_score": 94.0,
            "status": "pending",
            "queued_at_utc": "2026-12-12T08:02:00+00:00",
        }
    )

    pending_before = fs.list_pending_overflow(limit=10)
    assert {item["fingerprint"] for item in pending_before} == {
        "doc-valid",
        "doc-mismatched-fp",
        "doc-nonstring-fp",
    }

    mock_gmail = MagicMock()
    mock_gmail.send_digest.return_value = "msg-fs-poison"
    t0 = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
    with (
        patch("regektai.cli._open_state_store", return_value=fs),
        patch("regektai.cli.GmailClient", return_value=mock_gmail),
    ):
        rc = cmd_drain_overflow(_drain_args(cfg_path, tmp_path), now_utc=t0)

    assert rc == 0
    assert mock_gmail.send_digest.call_count == 1
    assert "Clean AI" in mock_gmail.send_digest.call_args.kwargs["digest"].html_body
    # Real corrupt doc IDs are quarantined as poison; no orphan docs created under bogus fingerprints
    assert col.document("doc-valid").get().to_dict()["status"] == "sent"
    assert col.document("doc-mismatched-fp").get().to_dict()["status"] == "poison"
    assert col.document("doc-nonstring-fp").get().to_dict()["status"] == "poison"
    assert col.document("wrong-doc-id").get().exists is False
    assert col.document("12345").get().exists is False
    assert fs.list_pending_overflow(limit=10) == []


def test_overflow_payload_coalesces_explicit_null_optional_strings(tmp_path: Path) -> None:
    """Legacy overflow rows with explicit None for optional string fields validate cleanly without poisoning."""
    parsed_nulls = OverflowJobPayload.model_validate(
        {
            "fingerprint": None,
            "company": "NullFields AI",
            "title": "Software Engineer",
            "location": None,
            "vertical": None,
            "url": "https://jobs.ashbyhq.com/nullfields/1",
            "adjusted_score": 81.5,
            "yoe_requirement_read": None,
            "one_line_fit_reason": None,
            "tech_stack": None,
            "false_positive_kos": None,
            "verdict": None,
            "posted_at": None,
        }
    )
    assert parsed_nulls.fingerprint == ""
    assert parsed_nulls.yoe_requirement_read == ""
    assert parsed_nulls.one_line_fit_reason == ""
    assert parsed_nulls.tech_stack == ""
    assert parsed_nulls.location == "United Kingdom"
    assert parsed_nulls.vertical == "ai_startup"
    assert parsed_nulls.verdict == "APPLY_PRIORITY"
    assert parsed_nulls.false_positive_kos == []

    # Legacy fallback still applies when canonical field is None and why_match/matched_skills are set
    parsed_fallback = OverflowJobPayload.model_validate(
        {
            "fingerprint": None,
            "company": "LegacyNull AI",
            "title": "AI Engineer",
            "url": "https://jobs.ashbyhq.com/legacynull/1",
            "adjusted_score": 83.0,
            "yoe_requirement_read": None,
            "one_line_fit_reason": None,
            "tech_stack": None,
            "why_match": "Strong Python fit",
            "matched_skills": "Python, FastAPI",
        }
    )
    assert parsed_fallback.one_line_fit_reason == "Strong Python fit"
    assert parsed_fallback.tech_stack == "Python, FastAPI"
    assert parsed_fallback.yoe_requirement_read == ""

    # End-to-end drain confirms the legacy null-field row is delivered and NOT quarantined as poison
    cfg_path, store = _make_cfg(tmp_path)
    store.enqueue_overflow_job(
        "fp-legacy-nulls",
        {
            "company": "LegacyNull AI",
            "title": "AI Engineer",
            "location": None,
            "vertical": None,
            "url": "https://jobs.ashbyhq.com/legacynull/1",
            "adjusted_score": 83.0,
            "yoe_requirement_read": None,
            "one_line_fit_reason": None,
            "tech_stack": None,
            "why_match": None,
            "matched_skills": None,
            "false_positive_kos": None,
            "verdict": None,
        },
    )
    mock_gmail = MagicMock()
    mock_gmail.send_digest.return_value = "msg-legacy-nulls"
    t0 = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
    with patch("regektai.cli.GmailClient", return_value=mock_gmail):
        rc = cmd_drain_overflow(_drain_args(cfg_path, tmp_path), now_utc=t0)
    assert rc == 0
    assert mock_gmail.send_digest.call_count == 1
    with sqlite3.connect(store.db_path) as conn:
        statuses = dict(conn.execute("SELECT fingerprint, status FROM overflow_queue").fetchall())
    assert statuses == {"fp-legacy-nulls": "sent"}
