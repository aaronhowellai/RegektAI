"""StateStore abstraction for job deduplication, applied-company exclusions, and daily caps."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def normalize_company(name: str) -> str:
    """Normalise company names for cross-board deduplication."""
    cleaned = re.sub(r"\b(ltd|limited|plc|inc|llc|llp|group|technologies|tech|uk)\b", "", name.lower())
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned).strip()
    return cleaned or name.lower().strip()


def make_job_fingerprint(company: str, title: str, url: str) -> str:
    """Stable dedup fingerprint combining normalised company + title (catches cross-board clones)."""
    norm_co = normalize_company(company)
    norm_title = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
    key = f"{norm_co}::{norm_title}" if norm_co and norm_title else url.strip().lower()
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


class StateStore(ABC):
    """Backend-agnostic state interface (SQLite in Phase 1, Firestore in Phase 2)."""

    @abstractmethod
    def is_company_applied(self, company: str) -> bool: ...

    @abstractmethod
    def mark_company_applied(self, company: str, source: str = "gmail") -> None: ...

    @abstractmethod
    def is_job_seen(self, fingerprint: str, url: str) -> bool: ...

    @abstractmethod
    def record_seen_job(
        self,
        fingerprint: str,
        url: str,
        company: str,
        title: str,
        adjusted_score: float,
        verdict: str,
        sent_in_email: bool,
        sent_day_uk: str,
    ) -> None: ...

    @abstractmethod
    def count_sent_on_day(self, day_uk: str) -> int: ...

    def enqueue_overflow_job(self, fingerprint: str, payload: dict[str, Any]) -> None:
        """Persist a verified match into the overflow queue for spaced delivery."""
        return None

    def list_pending_overflow(self, limit: int = 10) -> list[dict[str, Any]]:
        """Return up to `limit` pending overflow job payloads ordered by adjusted_score DESC."""
        return []

    def mark_overflow_sent(self, fingerprints: list[str], day_uk: str) -> None:
        """Mark overflow queue items as sent (or skipped) so they are not re-delivered."""
        return None

    def get_last_digest_sent_at(self) -> datetime | None:
        """Return UTC timestamp of the last sent digest email, if recorded."""
        return None

    def record_digest_sent_at(self, dt_utc: datetime) -> None:
        """Record UTC timestamp of the latest sent digest email for spacing enforcement."""
        return None


class SQLiteStateStore(StateStore):
    """Zero-infra local SQLite store for Phase 1 development and testing."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS applied_companies (
                    company_norm TEXT PRIMARY KEY,
                    company_raw  TEXT NOT NULL,
                    source       TEXT NOT NULL,
                    added_at_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS seen_jobs (
                    fingerprint    TEXT PRIMARY KEY,
                    url            TEXT NOT NULL,
                    company        TEXT NOT NULL,
                    title          TEXT NOT NULL,
                    score          REAL NOT NULL,
                    verdict        TEXT NOT NULL,
                    sent_in_digest INTEGER NOT NULL DEFAULT 0,
                    day_uk         TEXT NOT NULL,
                    seen_at_utc    TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_seen_jobs_url ON seen_jobs(url);
                CREATE INDEX IF NOT EXISTS idx_seen_jobs_day ON seen_jobs(day_uk, sent_in_digest);
                CREATE TABLE IF NOT EXISTS overflow_queue (
                    fingerprint    TEXT PRIMARY KEY,
                    adjusted_score REAL NOT NULL,
                    status         TEXT NOT NULL DEFAULT 'pending',
                    payload_json   TEXT NOT NULL,
                    queued_at_utc  TEXT NOT NULL,
                    sent_day_uk    TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_overflow_status_score ON overflow_queue(status, adjusted_score DESC);
                CREATE TABLE IF NOT EXISTS digest_meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

    def is_company_applied(self, company: str) -> bool:
        norm = normalize_company(company)
        with self._connect() as conn:
            rows = conn.execute("SELECT company_norm FROM applied_companies").fetchall()
        for (existing,) in rows:
            if existing == norm or (len(existing) >= 4 and (existing in norm or norm in existing)):
                return True
        return False

    def mark_company_applied(self, company: str, source: str = "gmail") -> None:
        norm = normalize_company(company)
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO applied_companies (company_norm, company_raw, source, added_at_utc)
                VALUES (?, ?, ?, ?)
                """,
                (norm, company.strip(), source, now),
            )

    def is_job_seen(self, fingerprint: str, url: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM seen_jobs WHERE fingerprint = ? OR url = ? LIMIT 1",
                (fingerprint, url.strip()),
            ).fetchone()
        return row is not None

    def record_seen_job(
        self,
        fingerprint: str,
        url: str,
        company: str,
        title: str,
        adjusted_score: float,
        verdict: str,
        sent_in_email: bool,
        sent_day_uk: str,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO seen_jobs
                (fingerprint, url, company, title, score, verdict, sent_in_digest, day_uk, seen_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (fingerprint, url.strip(), company, title, adjusted_score, verdict, int(sent_in_email), sent_day_uk, now),
            )

    def count_sent_on_day(self, day_uk: str) -> int:
        with self._connect() as conn:
            (cnt,) = conn.execute(
                "SELECT COUNT(*) FROM seen_jobs WHERE day_uk = ? AND sent_in_digest = 1",
                (day_uk,),
            ).fetchone()
        return int(cnt)

    def enqueue_overflow_job(self, fingerprint: str, payload: dict[str, Any]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        score = float(payload.get("adjusted_score", 0.0))
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO overflow_queue
                (fingerprint, adjusted_score, status, payload_json, queued_at_utc)
                VALUES (?, ?, 'pending', ?, ?)
                """,
                (fingerprint, score, json.dumps(payload), now),
            )

    def list_pending_overflow(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT fingerprint, payload_json FROM overflow_queue
                WHERE status = 'pending'
                ORDER BY adjusted_score DESC, queued_at_utc ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for fp, raw in rows:
            item = json.loads(raw)
            item["fingerprint"] = fp
            out.append(item)
        return out

    def mark_overflow_sent(self, fingerprints: list[str], day_uk: str) -> None:
        if not fingerprints:
            return
        with self._connect() as conn:
            conn.executemany(
                "UPDATE overflow_queue SET status = 'sent', sent_day_uk = ? WHERE fingerprint = ?",
                [(day_uk, fp) for fp in fingerprints],
            )

    def get_last_digest_sent_at(self) -> datetime | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM digest_meta WHERE key = 'last_digest_sent_at'").fetchone()
        if not row or not row[0]:
            return None
        return datetime.fromisoformat(row[0])

    def record_digest_sent_at(self, dt_utc: datetime) -> None:
        iso = dt_utc.astimezone(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO digest_meta (key, value) VALUES ('last_digest_sent_at', ?)",
                (iso,),
            )
