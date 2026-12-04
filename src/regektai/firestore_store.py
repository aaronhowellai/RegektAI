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

    def is_job_seen(self, fingerprint: str, url: str) -> bool:
        if self._seen_col.document(fingerprint).get().exists:
            return True
        if url:
            matches = list(self._seen_col.where("url", "==", url.strip()).limit(1).stream())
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
        docs = self._seen_col.where("sent_in_email", "==", True).where("sent_day_uk", "==", day_uk).stream()
        return sum(1 for _ in docs)
