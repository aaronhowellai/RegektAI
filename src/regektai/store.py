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


def is_company_in_applied_set(company: str, applied_companies: set[str]) -> bool:
    """Match a company name against a prefetched set of normalized applied companies (SQLite/Firestore parity)."""
    norm = normalize_company(company)
    if not norm or not applied_companies:
        return False
    if norm in applied_companies:
        return True
    for existing in applied_companies:
        if len(existing) >= 4 and (existing in norm or norm in existing):
            return True
    return False


_LOCATION_WORKMODE_PHRASES_RE = re.compile(
    r"\b(?:united\s+kingdom|u\.?\s*k\.?|on[\s-]?site|in[\s-]?office|work\s+from\s+home)\b",
    re.IGNORECASE,
)
_LOCATION_WORKMODE_TOKENS: frozenset[str] = frozenset(
    {
        "remote",
        "hybrid",
        "onsite",
        "inoffice",
        "flexible",
        "wfh",
        "london",
        "bristol",
        "cambridge",
        "oxford",
        "manchester",
        "edinburgh",
        "birmingham",
        "leeds",
        "glasgow",
        "uk",
        "england",
        "britain",
        "gb",
        "gbr",
        "emea",
        "europe",
        "eu",
        "only",
        "based",
    }
)
_LOCATION_CONNECTORS: frozenset[str] = frozenset({"or", "and"})
_TRAILING_BRACKET_RE = re.compile(r"\s*[\(\[]([^\(\)\[\]]+)[\)\]]\s*$")
_TRAILING_DELIM_RE = re.compile(r"(?:\s+[-\u2013\u2014]\s*|\s*[-\u2013\u2014]\s+|\s*[|/,]\s*)")


def _is_location_or_workmode_segment(segment: str) -> bool:
    """Return True if a title suffix consists solely of location/work-mode tokens."""
    replaced = _LOCATION_WORKMODE_PHRASES_RE.sub(" uk ", segment)
    tokens = re.findall(r"[a-z0-9]+", replaced.lower())
    if not tokens:
        return False
    has_location_tok = any(tok in _LOCATION_WORKMODE_TOKENS for tok in tokens)
    return has_location_tok and all(
        tok in _LOCATION_WORKMODE_TOKENS or tok in _LOCATION_CONNECTORS for tok in tokens
    )


def normalize_job_title(title: str) -> str:
    """Normalize a job title by stripping trailing location/work-mode suffixes for cross-source dedup."""
    cleaned = title.strip()
    for _ in range(5):
        changed = False
        bracket_match = _TRAILING_BRACKET_RE.search(cleaned)
        if bracket_match and _is_location_or_workmode_segment(bracket_match.group(1)):
            candidate = cleaned[: bracket_match.start()].strip()
            if candidate:
                cleaned = candidate
                changed = True
                continue
        for delim_match in reversed(list(_TRAILING_DELIM_RE.finditer(cleaned))):
            tail = cleaned[delim_match.end() :].strip()
            head = cleaned[: delim_match.start()].strip()
            if head and tail and _is_location_or_workmode_segment(tail):
                cleaned = head
                changed = True
                break
        if not changed:
            break
    norm = re.sub(r"[^a-z0-9]+", " ", cleaned.lower()).strip()
    return norm or re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def make_job_fingerprint(company: str, title: str, url: str) -> str:
    """Stable dedup fingerprint combining normalised company + location-stripped title (catches cross-board clones)."""
    norm_co = normalize_company(company)
    norm_title = normalize_job_title(title)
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

    def get_applied_companies(self) -> set[str]:
        """Prefetch all normalized applied company names once per run for in-memory matching."""
        return set()

    def get_seen_fingerprints(self, fingerprints: list[str]) -> set[str]:
        """Batch-check which fingerprints already exist in seen_jobs."""
        return set()

    def record_seen_jobs_batch(self, items: list[dict[str, Any]]) -> None:
        """Batch-persist seen_jobs rows (Firestore WriteBatch <= 500 ops / SQLite single-transaction executemany)."""
        for item in items:
            self.record_seen_job(
                fingerprint=str(item["fingerprint"]),
                url=str(item["url"]),
                company=str(item["company"]),
                title=str(item["title"]),
                adjusted_score=float(item["adjusted_score"]),
                verdict=str(item["verdict"]),
                sent_in_email=bool(item["sent_in_email"]),
                sent_day_uk=str(item.get("sent_day_uk", "")),
            )

    def enqueue_overflow_jobs_batch(self, items: list[tuple[str, dict[str, Any]]]) -> None:
        """Batch-enqueue overflow jobs preserving insert-if-absent semantics."""
        for fp, payload in items:
            self.enqueue_overflow_job(fp, payload)

    def enqueue_overflow_job(self, fingerprint: str, payload: dict[str, Any]) -> None:
        """Persist a verified match into the overflow queue for spaced delivery."""
        return None

    def list_pending_overflow(self, limit: int = 10) -> list[dict[str, Any]]:
        """Return up to `limit` pending overflow job payloads ordered by adjusted_score DESC."""
        return []

    def mark_overflow_sent(self, fingerprints: list[str], day_uk: str) -> None:
        """Mark overflow queue items as sent (or skipped) so they are not re-delivered."""
        return None

    def mark_overflow_status(self, fingerprints: list[str], status: str, day_uk: str = "") -> None:
        """Transition overflow queue items to an explicit status (pending, sent, poison)."""
        return None

    def delete_seen_jobs(self, fingerprints: list[str]) -> None:
        """Delete seen_jobs rows for rollback after a deterministic pre-send delivery failure."""
        return None

    def delete_overflow_jobs(self, fingerprints: list[str]) -> None:
        """Delete overflow_queue rows for rollback after a deterministic pre-send delivery failure."""
        return None

    def get_last_digest_sent_at(self) -> datetime | None:
        """Return UTC timestamp of the last sent digest email, if recorded."""
        return None

    def record_digest_sent_at(self, dt_utc: datetime) -> None:
        """Record UTC timestamp of the latest sent digest email for spacing enforcement."""
        return None

    def restore_digest_sent_at(self, dt_utc: datetime | None) -> None:
        """Restore or clear last_digest_sent_at during pre-send rollback."""
        return None

    def get_last_crawl_run_at(self) -> datetime | None:
        """Return UTC timestamp of the latest completed main crawl run, if recorded."""
        return None

    def record_crawl_run_at(self, dt_utc: datetime) -> None:
        """Record UTC timestamp of the latest completed main crawl run for staleness checks."""
        return None

    def get_whatsapp_prefs(self) -> dict[str, Any]:
        """Return persisted WhatsApp alert preferences (enabled, sleep_until, last_command)."""
        return {"enabled": True, "sleep_until": None, "last_command": ""}

    def set_whatsapp_prefs(
        self,
        *,
        enabled: bool,
        sleep_until: datetime | None = None,
        last_command: str = "",
    ) -> None:
        """Persist WhatsApp alert preferences (STOP / START / SLEEP)."""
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

    def get_applied_companies(self) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT company_norm FROM applied_companies").fetchall()
        return {str(row[0]) for row in rows if row and row[0]}

    def is_company_applied(self, company: str) -> bool:
        return is_company_in_applied_set(company, self.get_applied_companies())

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

    def get_seen_fingerprints(self, fingerprints: list[str]) -> set[str]:
        unique_fps = list(dict.fromkeys(fp.strip() for fp in fingerprints if fp and fp.strip()))
        if not unique_fps:
            return set()
        found: set[str] = set()
        chunk_size = 500
        with self._connect() as conn:
            for idx in range(0, len(unique_fps), chunk_size):
                chunk = unique_fps[idx : idx + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT fingerprint FROM seen_jobs WHERE fingerprint IN ({placeholders})",
                    chunk,
                ).fetchall()
                for (fp,) in rows:
                    if fp:
                        found.add(str(fp))
        return found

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
        self.record_seen_jobs_batch(
            [
                {
                    "fingerprint": fingerprint,
                    "url": url,
                    "company": company,
                    "title": title,
                    "adjusted_score": adjusted_score,
                    "verdict": verdict,
                    "sent_in_email": sent_in_email,
                    "sent_day_uk": sent_day_uk,
                }
            ]
        )

    def record_seen_jobs_batch(self, items: list[dict[str, Any]]) -> None:
        if not items:
            return
        now = datetime.now(timezone.utc).isoformat()
        rows = [
            (
                str(item["fingerprint"]),
                str(item["url"]).strip(),
                str(item["company"]),
                str(item["title"]),
                float(item["adjusted_score"]),
                str(item["verdict"]),
                int(bool(item["sent_in_email"])),
                str(item.get("sent_day_uk", "")),
                now,
            )
            for item in items
        ]
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO seen_jobs
                (fingerprint, url, company, title, score, verdict, sent_in_digest, day_uk, seen_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    def count_sent_on_day(self, day_uk: str) -> int:
        with self._connect() as conn:
            (cnt,) = conn.execute(
                "SELECT COUNT(*) FROM seen_jobs WHERE day_uk = ? AND sent_in_digest = 1",
                (day_uk,),
            ).fetchone()
        return int(cnt)

    def enqueue_overflow_job(self, fingerprint: str, payload: dict[str, Any]) -> None:
        self.enqueue_overflow_jobs_batch([(fingerprint, payload)])

    def enqueue_overflow_jobs_batch(self, items: list[tuple[str, dict[str, Any]]]) -> None:
        if not items:
            return
        now = datetime.now(timezone.utc).isoformat()
        rows = [
            (
                fp,
                float(payload.get("adjusted_score", 0.0)),
                json.dumps(payload),
                now,
            )
            for fp, payload in items
        ]
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT OR IGNORE INTO overflow_queue
                (fingerprint, adjusted_score, status, payload_json, queued_at_utc)
                VALUES (?, ?, 'pending', ?, ?)
                """,
                rows,
            )

    def list_pending_overflow(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT fingerprint, payload_json FROM overflow_queue
                WHERE status = 'pending'
                ORDER BY adjusted_score DESC, queued_at_utc ASC, fingerprint ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for fp, raw in rows:
            try:
                parsed = json.loads(raw)
                item = parsed if isinstance(parsed, dict) else {"_corrupt_payload": parsed}
            except (TypeError, json.JSONDecodeError) as exc:
                item = {"_corrupt_payload": str(exc)}
            item["fingerprint"] = fp
            out.append(item)
        return out

    def mark_overflow_sent(self, fingerprints: list[str], day_uk: str) -> None:
        self.mark_overflow_status(fingerprints, status="sent", day_uk=day_uk)

    def mark_overflow_status(self, fingerprints: list[str], status: str, day_uk: str = "") -> None:
        if not fingerprints:
            return
        sent_day = day_uk if status == "sent" else ""
        with self._connect() as conn:
            conn.executemany(
                "UPDATE overflow_queue SET status = ?, sent_day_uk = ? WHERE fingerprint = ?",
                [(status, sent_day, fp) for fp in fingerprints],
            )

    def delete_seen_jobs(self, fingerprints: list[str]) -> None:
        if not fingerprints:
            return
        with self._connect() as conn:
            conn.executemany(
                "DELETE FROM seen_jobs WHERE fingerprint = ?",
                [(fp,) for fp in fingerprints],
            )

    def delete_overflow_jobs(self, fingerprints: list[str]) -> None:
        if not fingerprints:
            return
        with self._connect() as conn:
            conn.executemany(
                "DELETE FROM overflow_queue WHERE fingerprint = ?",
                [(fp,) for fp in fingerprints],
            )

    def get_last_digest_sent_at(self) -> datetime | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM digest_meta WHERE key = 'last_digest_sent_at'").fetchone()
        if not row or not row[0]:
            return None
        dt = datetime.fromisoformat(row[0])
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)

    def record_digest_sent_at(self, dt_utc: datetime) -> None:
        iso = dt_utc.astimezone(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO digest_meta (key, value) VALUES ('last_digest_sent_at', ?)",
                (iso,),
            )

    def restore_digest_sent_at(self, dt_utc: datetime | None) -> None:
        if dt_utc is None:
            with self._connect() as conn:
                conn.execute("DELETE FROM digest_meta WHERE key = 'last_digest_sent_at'")
            return
        self.record_digest_sent_at(dt_utc)

    def get_last_crawl_run_at(self) -> datetime | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM digest_meta WHERE key = 'last_crawl_run_at'").fetchone()
        if not row or not row[0]:
            return None
        dt = datetime.fromisoformat(row[0])
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)

    def record_crawl_run_at(self, dt_utc: datetime) -> None:
        iso = dt_utc.astimezone(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO digest_meta (key, value) VALUES ('last_crawl_run_at', ?)",
                (iso,),
            )

    def get_whatsapp_prefs(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM digest_meta WHERE key = 'whatsapp_prefs'").fetchone()
        if not row or not row[0]:
            return {"enabled": True, "sleep_until": None, "last_command": ""}
        try:
            data = json.loads(row[0])
            if isinstance(data, dict):
                return {
                    "enabled": bool(data.get("enabled", True)),
                    "sleep_until": data.get("sleep_until"),
                    "last_command": str(data.get("last_command") or ""),
                }
        except json.JSONDecodeError:
            pass
        return {"enabled": True, "sleep_until": None, "last_command": ""}

    def set_whatsapp_prefs(
        self,
        *,
        enabled: bool,
        sleep_until: datetime | None = None,
        last_command: str = "",
    ) -> None:
        payload = {
            "enabled": bool(enabled),
            "sleep_until": sleep_until.astimezone(timezone.utc).isoformat() if sleep_until is not None else None,
            "last_command": last_command.strip(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO digest_meta (key, value) VALUES ('whatsapp_prefs', ?)",
                (json.dumps(payload),),
            )
