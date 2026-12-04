"""StateStore abstraction for job deduplication, applied-company exclusions, and daily caps."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path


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
        score: float,
        verdict: str,
        sent_in_digest: bool,
        day_uk: str,
    ) -> None: ...

    @abstractmethod
    def count_sent_on_day(self, day_uk: str) -> int: ...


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
        score: float,
        verdict: str,
        sent_in_digest: bool,
        day_uk: str,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO seen_jobs
                (fingerprint, url, company, title, score, verdict, sent_in_digest, day_uk, seen_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (fingerprint, url.strip(), company, title, score, verdict, int(sent_in_digest), day_uk, now),
            )

    def count_sent_on_day(self, day_uk: str) -> int:
        with self._connect() as conn:
            (cnt,) = conn.execute(
                "SELECT COUNT(*) FROM seen_jobs WHERE day_uk = ? AND sent_in_digest = 1",
                (day_uk,),
            ).fetchone()
        return int(cnt)
