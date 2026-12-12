"""Phase 2: Google Cloud Firestore implementation of StateStore for Cloud Run Jobs."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any

from regektai.store import StateStore, normalize_company as normalise_company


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

    def is_company_applied(self, company: str) -> bool:
        norm = normalise_company(company)
        if not norm:
            return False
        doc = self._applied_col.document(self._doc_id(norm)).get()
        return bool(doc.exists)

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

    def list_pending_overflow(self, limit: int = 10) -> list[dict[str, Any]]:
        docs = self._where_eq(self._overflow_col, "status", "pending").stream()
        items = [d.to_dict() for d in docs]
        items.sort(key=lambda x: (-float(x.get("adjusted_score", 0.0)), str(x.get("queued_at_utc", ""))))
        return items[:limit]

    def mark_overflow_sent(self, fingerprints: list[str], day_uk: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        for fp in fingerprints:
            self._overflow_col.document(fp).set(
                {"status": "sent", "sent_day_uk": day_uk, "sent_at_utc": now},
                merge=True,
            )

    def get_last_digest_sent_at(self) -> datetime | None:
        doc = self._meta_col.document("digest_state").get()
        if not doc.exists:
            return None
        raw = (doc.to_dict() or {}).get("last_digest_sent_at")
        if not raw:
            return None
        return datetime.fromisoformat(str(raw))

    def record_digest_sent_at(self, dt_utc: datetime) -> None:
        self._meta_col.document("digest_state").set(
            {"last_digest_sent_at": dt_utc.astimezone(timezone.utc).isoformat()},
            merge=True,
        )
