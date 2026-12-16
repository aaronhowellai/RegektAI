"""Phase 2: Google Cloud Firestore implementation of StateStore for Cloud Run Jobs."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any

from regektai.store import (
    StateStore,
    is_company_in_applied_set,
    normalize_company as normalise_company,
)
from regektai.telemetry import log_event

FIRESTORE_BATCH_LIMIT = 500
BOARD_HEALTH_DOC_ID = "board_health"
BOARD_STALE_THRESHOLD = 7


class FirestoreStateStore(StateStore):
    """Serverless Firestore state backend (collections: {prefix}_applied_companies, {prefix}_seen_jobs)."""

    def __init__(
        self,
        *,
        project: str | None = None,
        collection_prefix: str = "regektai",
        client: Any | None = None,
    ) -> None:
        self.collection_prefix = collection_prefix
        if client is not None:
            self._db = client
        else:
            from google.cloud import firestore

            self._db = firestore.Client(project=project)

    @property
    def _applied_col(self) -> Any:
        return self._db.collection(f"{self.collection_prefix}_applied_companies")

    @property
    def _seen_col(self) -> Any:
        return self._db.collection(f"{self.collection_prefix}_seen_jobs")

    @property
    def _overflow_col(self) -> Any:
        return self._db.collection(f"{self.collection_prefix}_overflow_queue")

    @property
    def _meta_col(self) -> Any:
        return self._db.collection(f"{self.collection_prefix}_meta")

    @staticmethod
    def _doc_id(key: str) -> str:
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]

    def get_applied_companies(self) -> set[str]:
        stream_fn = getattr(self._applied_col, "stream", None)
        if not callable(stream_fn):
            return set()
        out: set[str] = set()
        for snap in stream_fn():
            data = snap.to_dict() if hasattr(snap, "to_dict") else None
            if not isinstance(data, dict):
                continue
            norm = str(data.get("company_norm") or "").strip()
            if not norm and data.get("display_name"):
                norm = normalise_company(str(data["display_name"]))
            if norm:
                out.add(norm)
        return out

    def is_company_applied(self, company: str) -> bool:
        norm = normalise_company(company)
        if not norm:
            return False
        doc = self._applied_col.document(self._doc_id(norm)).get()
        if bool(doc.exists):
            return True
        return is_company_in_applied_set(company, self.get_applied_companies())

    def mark_company_applied(self, company: str, source: str = "gmail") -> None:
        norm = normalise_company(company)
        if not norm:
            return
        self._applied_col.document(self._doc_id(norm)).set(
            {
                "company_norm": norm,
                "display_name": company.strip(),
                "source": source,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
            merge=True,
        )

    @staticmethod
    def _where_eq(col: Any, field: str, value: Any) -> Any:
        """Apply equality filter using FieldFilter (avoids Firestore UserWarning) with mock-client fallback."""
        try:
            from google.cloud.firestore_v1.base_query import FieldFilter

            return col.where(filter=FieldFilter(field, "==", value))
        except (ImportError, TypeError):
            return col.where(field, "==", value)

    def is_job_seen(self, fingerprint: str, url: str) -> bool:
        if self._seen_col.document(fingerprint).get().exists:
            return True
        if url:
            matches = list(self._where_eq(self._seen_col, "url", url.strip()).limit(1).stream())
            return bool(matches)
        return False

    @staticmethod
    def _snap_doc_id(snap: Any) -> str:
        """Resolve a Firestore snapshot's document ID without relying on get_all() positional order."""
        doc_id = str(getattr(snap, "id", "") or "").strip()
        if not doc_id and hasattr(snap, "reference"):
            doc_id = str(getattr(snap.reference, "id", "") or "").strip()
        if not doc_id and hasattr(snap, "to_dict"):
            raw = snap.to_dict() or {}
            if isinstance(raw, dict):
                doc_id = str(raw.get("fingerprint") or "").strip()
        return doc_id

    def _get_all_docs(self, doc_refs: list[Any]) -> list[Any]:
        if not doc_refs:
            return []
        get_all_fn = getattr(self._db, "get_all", None)
        if callable(get_all_fn):
            return list(get_all_fn(doc_refs))
        return [ref.get() for ref in doc_refs]

    def get_seen_fingerprints(self, fingerprints: list[str]) -> set[str]:
        unique_fps = list(dict.fromkeys(fp.strip() for fp in fingerprints if fp and fp.strip()))
        if not unique_fps:
            return set()
        found: set[str] = set()
        for idx in range(0, len(unique_fps), FIRESTORE_BATCH_LIMIT):
            chunk = unique_fps[idx : idx + FIRESTORE_BATCH_LIMIT]
            refs = [self._seen_col.document(fp) for fp in chunk]
            # Firestore get_all() does not guarantee return order matches refs; always key by snap.id.
            for snap in self._get_all_docs(refs):
                if getattr(snap, "exists", False):
                    doc_id = self._snap_doc_id(snap)
                    if doc_id:
                        found.add(doc_id)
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
        self._seen_col.document(fingerprint).set(
            {
                "fingerprint": fingerprint,
                "url": url.strip(),
                "company_norm": normalise_company(company),
                "company": company.strip(),
                "title": title.strip(),
                "adjusted_score": adjusted_score,
                "verdict": verdict,
                "sent_in_email": bool(sent_in_email),
                "sent_day_uk": sent_day_uk if sent_in_email else "",
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
            merge=True,
        )

    def record_seen_jobs_batch(self, items: list[dict[str, Any]]) -> None:
        if not items:
            return
        # Keep the latest entry per fingerprint (matches SQLite INSERT OR REPLACE and avoids duplicate batch writes)
        deduped_by_fp: dict[str, dict[str, Any]] = {}
        for item in items:
            fp = str(item["fingerprint"]).strip()
            if fp:
                deduped_by_fp[fp] = item
        deduped_items = list(deduped_by_fp.values())
        if not deduped_items:
            return

        now = datetime.now(timezone.utc).isoformat()
        batch_fn = getattr(self._db, "batch", None)
        if not callable(batch_fn):
            for item in deduped_items:
                self.record_seen_job(
                    fingerprint=str(item["fingerprint"]).strip(),
                    url=str(item["url"]),
                    company=str(item["company"]),
                    title=str(item["title"]),
                    adjusted_score=float(item["adjusted_score"]),
                    verdict=str(item["verdict"]),
                    sent_in_email=bool(item["sent_in_email"]),
                    sent_day_uk=str(item.get("sent_day_uk", "")),
                )
            return

        for idx in range(0, len(deduped_items), FIRESTORE_BATCH_LIMIT):
            chunk = deduped_items[idx : idx + FIRESTORE_BATCH_LIMIT]
            batch = batch_fn()
            for item in chunk:
                fp = str(item["fingerprint"]).strip()
                sent = bool(item["sent_in_email"])
                doc_ref = self._seen_col.document(fp)
                batch.set(
                    doc_ref,
                    {
                        "fingerprint": fp,
                        "url": str(item["url"]).strip(),
                        "company_norm": normalise_company(str(item["company"])),
                        "company": str(item["company"]).strip(),
                        "title": str(item["title"]).strip(),
                        "adjusted_score": float(item["adjusted_score"]),
                        "verdict": str(item["verdict"]),
                        "sent_in_email": sent,
                        "sent_day_uk": str(item.get("sent_day_uk", "")) if sent else "",
                        "updated_at": now,
                    },
                    merge=True,
                )
            batch.commit()

    def count_sent_on_day(self, day_uk: str) -> int:
        q = self._where_eq(self._seen_col, "sent_in_email", True)
        q = self._where_eq(q, "sent_day_uk", day_uk)
        return sum(1 for _ in q.stream())

    def enqueue_overflow_job(self, fingerprint: str, payload: dict[str, Any]) -> None:
        doc_ref = self._overflow_col.document(fingerprint)
        if doc_ref.get().exists:
            return
        data = dict(payload)
        data["fingerprint"] = fingerprint
        data["status"] = "pending"
        data["adjusted_score"] = float(payload.get("adjusted_score", 0.0))
        data["queued_at_utc"] = datetime.now(timezone.utc).isoformat()
        doc_ref.set(data, merge=True)

    def enqueue_overflow_jobs_batch(self, items: list[tuple[str, dict[str, Any]]]) -> None:
        if not items:
            return
        batch_fn = getattr(self._db, "batch", None)
        if not callable(batch_fn):
            for fp, payload in items:
                self.enqueue_overflow_job(fp, payload)
            return

        # Deduplicate input by fingerprint preserving first occurrence
        deduped: list[tuple[str, dict[str, Any]]] = []
        seen_in_call: set[str] = set()
        for raw_fp, payload in items:
            fp = str(raw_fp or "").strip()
            if fp and fp not in seen_in_call:
                seen_in_call.add(fp)
                deduped.append((fp, payload))

        now = datetime.now(timezone.utc).isoformat()
        for idx in range(0, len(deduped), FIRESTORE_BATCH_LIMIT):
            chunk = deduped[idx : idx + FIRESTORE_BATCH_LIMIT]
            refs_by_fp = {fp: self._overflow_col.document(fp) for fp, _ in chunk}
            snaps = self._get_all_docs(list(refs_by_fp.values()))
            # Firestore get_all() does not preserve input order; key existing docs by snap.id / fingerprint.
            existing_ids: set[str] = set()
            for snap in snaps:
                if getattr(snap, "exists", False):
                    doc_id = self._snap_doc_id(snap)
                    if doc_id:
                        existing_ids.add(doc_id)
            to_write: list[tuple[Any, dict[str, Any]]] = []
            for fp, payload in chunk:
                if fp in existing_ids:
                    continue
                data = dict(payload)
                data["fingerprint"] = fp
                data["status"] = "pending"
                data["adjusted_score"] = float(payload.get("adjusted_score", 0.0))
                data["queued_at_utc"] = now
                to_write.append((refs_by_fp[fp], data))
            if to_write:
                batch = batch_fn()
                for ref, data in to_write:
                    batch.set(ref, data, merge=True)
                batch.commit()

    def list_pending_overflow(self, limit: int = 10) -> list[dict[str, Any]]:
        docs = self._where_eq(self._overflow_col, "status", "pending").stream()
        items: list[dict[str, Any]] = []
        for d in docs:
            raw = d.to_dict()
            data = dict(raw) if isinstance(raw, dict) else {"_corrupt_payload": raw}
            doc_id = getattr(d, "id", "")
            if doc_id:
                data["fingerprint"] = str(doc_id)
            items.append(data)

        def _sort_key(item: dict[str, Any]) -> tuple[float, str, str]:
            try:
                score = -float(item.get("adjusted_score", 0.0))
            except (TypeError, ValueError):
                score = 0.0
            return (
                score,
                str(item.get("queued_at_utc", "")),
                str(item.get("fingerprint", "")),
            )

        items.sort(key=_sort_key)
        return items[:limit]

    def mark_overflow_sent(self, fingerprints: list[str], day_uk: str) -> None:
        self.mark_overflow_status(fingerprints, status="sent", day_uk=day_uk)

    def mark_overflow_status(self, fingerprints: list[str], status: str, day_uk: str = "") -> None:
        unique_fps = list(dict.fromkeys(fp.strip() for fp in fingerprints if fp and fp.strip()))
        if not unique_fps:
            return
        now = datetime.now(timezone.utc).isoformat()
        payload: dict[str, Any] = {
            "status": status,
            "sent_day_uk": day_uk if status == "sent" else "",
            "updated_at_utc": now,
        }
        if status == "sent":
            payload["sent_at_utc"] = now
        batch_fn = getattr(self._db, "batch", None)
        if callable(batch_fn):
            for idx in range(0, len(unique_fps), FIRESTORE_BATCH_LIMIT):
                batch = batch_fn()
                for fp in unique_fps[idx : idx + FIRESTORE_BATCH_LIMIT]:
                    batch.set(self._overflow_col.document(fp), dict(payload), merge=True)
                batch.commit()
            return
        for fp in unique_fps:
            self._overflow_col.document(fp).set(dict(payload), merge=True)

    def delete_seen_jobs(self, fingerprints: list[str]) -> None:
        unique_fps = list(dict.fromkeys(fp.strip() for fp in fingerprints if fp and fp.strip()))
        if not unique_fps:
            return
        batch_fn = getattr(self._db, "batch", None)
        if callable(batch_fn):
            for idx in range(0, len(unique_fps), FIRESTORE_BATCH_LIMIT):
                batch = batch_fn()
                for fp in unique_fps[idx : idx + FIRESTORE_BATCH_LIMIT]:
                    batch.delete(self._seen_col.document(fp))
                batch.commit()
            return
        for fp in unique_fps:
            self._seen_col.document(fp).delete()

    def delete_overflow_jobs(self, fingerprints: list[str]) -> None:
        unique_fps = list(dict.fromkeys(fp.strip() for fp in fingerprints if fp and fp.strip()))
        if not unique_fps:
            return
        batch_fn = getattr(self._db, "batch", None)
        if callable(batch_fn):
            for idx in range(0, len(unique_fps), FIRESTORE_BATCH_LIMIT):
                batch = batch_fn()
                for fp in unique_fps[idx : idx + FIRESTORE_BATCH_LIMIT]:
                    batch.delete(self._overflow_col.document(fp))
                batch.commit()
            return
        for fp in unique_fps:
            self._overflow_col.document(fp).delete()

    def get_last_digest_sent_at(self) -> datetime | None:
        doc = self._meta_col.document("digest_state").get()
        if not doc.exists:
            return None
        raw = (doc.to_dict() or {}).get("last_digest_sent_at")
        if not raw:
            return None
        dt = datetime.fromisoformat(str(raw))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)

    def record_digest_sent_at(self, dt_utc: datetime) -> None:
        self._meta_col.document("digest_state").set(
            {"last_digest_sent_at": dt_utc.astimezone(timezone.utc).isoformat()},
            merge=True,
        )

    def restore_digest_sent_at(self, dt_utc: datetime | None) -> None:
        if dt_utc is None:
            self._meta_col.document("digest_state").set({"last_digest_sent_at": None}, merge=True)
            return
        self.record_digest_sent_at(dt_utc)

    def get_last_crawl_run_at(self) -> datetime | None:
        doc = self._meta_col.document("digest_state").get()
        if not doc.exists:
            return None
        raw = (doc.to_dict() or {}).get("last_crawl_run_at")
        if not raw:
            return None
        dt = datetime.fromisoformat(str(raw))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)

    def record_crawl_run_at(self, dt_utc: datetime) -> None:
        self._meta_col.document("digest_state").set(
            {"last_crawl_run_at": dt_utc.astimezone(timezone.utc).isoformat()},
            merge=True,
        )

    def get_whatsapp_prefs(self) -> dict[str, Any]:
        doc = self._meta_col.document("whatsapp_prefs").get()
        if not getattr(doc, "exists", False):
            return {"enabled": True, "sleep_until": None, "last_command": ""}
        data = doc.to_dict() or {}
        if not isinstance(data, dict):
            return {"enabled": True, "sleep_until": None, "last_command": ""}
        return {
            "enabled": bool(data.get("enabled", True)),
            "sleep_until": data.get("sleep_until"),
            "last_command": str(data.get("last_command") or ""),
        }

    def set_whatsapp_prefs(
        self,
        *,
        enabled: bool,
        sleep_until: datetime | None = None,
        last_command: str = "",
    ) -> None:
        self._meta_col.document("whatsapp_prefs").set(
            {
                "enabled": bool(enabled),
                "sleep_until": sleep_until.astimezone(timezone.utc).isoformat() if sleep_until is not None else None,
                "last_command": last_command.strip(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
            merge=True,
        )


def compute_board_health_delta(
    current_streaks: dict[str, int],
    outcomes: dict[str, str],
    *,
    stale_threshold: int = BOARD_STALE_THRESHOLD,
) -> tuple[dict[str, int], bool, list[tuple[str, int]]]:
    """Update permanent 404/410/NXDOMAIN failure streaks, ignoring transient WAF errors (403/401/429/5xx).

    Returns (updated_streaks, changed, stale_boards) where stale_boards holds (board_key, streak)
    pairs reaching >= stale_threshold on this run.
    """
    updated: dict[str, int] = {
        str(k): int(v)
        for k, v in current_streaks.items()
        if isinstance(v, (int, float)) and not isinstance(v, bool) and int(v) > 0
    }
    changed = False
    stale_boards: list[tuple[str, int]] = []

    for board_key, outcome in sorted(outcomes.items()):
        if outcome == "permanent_failure":
            streak = updated.get(board_key, 0) + 1
            updated[board_key] = streak
            changed = True
            if streak >= stale_threshold:
                stale_boards.append((board_key, streak))
        elif outcome == "ok":
            if board_key in updated:
                del updated[board_key]
                changed = True
        # transient_failure (403/401/429/5xx/timeout) leaves streaks untouched

    return updated, changed, stale_boards


def sync_firestore_board_health(
    store: FirestoreStateStore,
    outcomes: dict[str, str],
    *,
    run_id: str | None = None,
    stale_threshold: int = BOARD_STALE_THRESHOLD,
) -> tuple[bool, list[tuple[str, int]]]:
    """Persist permanent board failure streaks to {prefix}_meta/board_health ONLY on delta (outside StateStore ABC).

    Clean runs with no existing failure streaks perform 0 Firestore writes.
    """
    if not outcomes:
        return False, []

    doc_ref = store._meta_col.document(BOARD_HEALTH_DOC_ID)
    snap = doc_ref.get()
    raw_doc = (snap.to_dict() or {}) if getattr(snap, "exists", False) else {}
    existing_streaks = raw_doc.get("streaks") if isinstance(raw_doc, dict) else {}
    if not isinstance(existing_streaks, dict):
        existing_streaks = {}

    updated, changed, stale_boards = compute_board_health_delta(
        existing_streaks,
        outcomes,
        stale_threshold=stale_threshold,
    )
    if changed:
        # Replace document cleanly so recovered boards are deleted from the streaks map
        doc_ref.set(
            {
                "streaks": updated,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        )

    for board_key, streak in stale_boards:
        log_event(
            "board_stale",
            f"Board reached {streak} consecutive permanent 404/410/NXDOMAIN failures",
            severity="WARNING",
            run_id=run_id,
            board=board_key,
            consecutive_failures=streak,
        )

    return changed, stale_boards
