"""Standalone Gmail API client for RegektAI (digest delivery + Stage 0 fail-safe triage)."""

from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from regektai.mailer import RenderedDigest, build_mime_message
from regektai.triage import TriageAction

GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
]


@dataclass(frozen=True)
class GmailMessageSummary:
    message_id: str
    sender: str
    subject: str
    snippet: str
    body_text: str = ""
    label_ids: tuple[str, ...] = ()


class GmailClientError(RuntimeError):
    """Raised when Gmail API dependencies or OAuth credentials are unavailable."""


class GmailClient:
    """Thin wrapper over the official Google Gmail v1 API (OAuth2 desktop or token JSON)."""

    def __init__(
        self,
        *,
        credentials_path: str | Path = "tokens/gmail_oauth_credentials.json",
        token_path: str | Path = "tokens/gmail_token.json",
    ) -> None:
        self.credentials_path = Path(credentials_path)
        self.token_path = Path(token_path)
        self._service: Any | None = None
        self._label_cache: dict[str, str] | None = None

    def _get_service(self) -> Any:
        if self._service is not None:
            return self._service
        try:
            from google.auth.exceptions import GoogleAuthError
            from google.auth.transport.requests import Request
            from google.oauth2.credentials import Credentials
            from google_auth_oauthlib.flow import InstalledAppFlow
            from googleapiclient.discovery import build
            from googleapiclient.errors import HttpError
        except ImportError as exc:
            raise GmailClientError(
                "Gmail API libraries are not installed. Run: pip install -e '.[gmail]'"
            ) from exc

        try:
            creds = None
            if env_token := os.getenv("GMAIL_TOKEN_JSON"):
                creds = Credentials.from_authorized_user_info(json.loads(env_token), GMAIL_SCOPES)
            elif self.token_path.exists():
                creds = Credentials.from_authorized_user_file(str(self.token_path), GMAIL_SCOPES)
            if not creds or not creds.valid:
                if creds and creds.expired and creds.refresh_token:
                    creds.refresh(Request())
                else:
                    if not self.credentials_path.exists():
                        raise GmailClientError(
                            f"Missing OAuth client secrets at {self.credentials_path} (and GMAIL_TOKEN_JSON not set). "
                            "Place your Google Cloud Desktop OAuth JSON there or mount GMAIL_TOKEN_JSON in Secret Manager."
                        )
                    flow = InstalledAppFlow.from_client_secrets_file(str(self.credentials_path), GMAIL_SCOPES)
                    creds = flow.run_local_server(port=0)
                if not os.getenv("GMAIL_TOKEN_JSON"):
                    self.token_path.parent.mkdir(parents=True, exist_ok=True)
                    self.token_path.write_text(creds.to_json(), encoding="utf-8")

            self._service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        except GmailClientError:
            raise
        except (json.JSONDecodeError, ValueError, GoogleAuthError, HttpError) as exc:
            raise GmailClientError(
                f"Gmail authentication or client initialization failed ({type(exc).__name__}): {exc}"
            ) from exc
        return self._service

    def send_digest(self, sender: str, recipient: str, digest: RenderedDigest) -> str:
        """Send a multipart/alternative HTML + plain-text digest via Gmail API. Returns message ID."""
        service = self._get_service()
        mime_msg = build_mime_message(sender=sender, recipient=recipient, digest=digest)
        raw = base64.urlsafe_b64encode(mime_msg.as_bytes()).decode("ascii")
        try:
            from googleapiclient.errors import HttpError
        except ImportError:
            HttpError = None  # type: ignore[assignment,misc]

        try:
            resp = service.users().messages().send(userId="me", body={"raw": raw}).execute()
        except Exception as exc:  # noqa: BLE001
            if HttpError is not None and isinstance(exc, HttpError):
                raw_status = getattr(getattr(exc, "resp", None), "status", None)
                try:
                    status_code = int(raw_status) if raw_status is not None else None
                except (TypeError, ValueError):
                    status_code = None
                if status_code in (400, 401, 403):
                    raise GmailClientError(
                        f"Gmail API rejected send pre-delivery (HTTP {status_code}): {exc}"
                    ) from exc
            raise
        return str(resp.get("id", ""))

    def search_messages(self, query: str, max_results: int = 30) -> list[GmailMessageSummary]:
        """Fetch recent Gmail messages matching a Gmail search query."""
        service = self._get_service()
        listing = service.users().messages().list(userId="me", q=query, maxResults=max_results).execute()
        msg_refs = listing.get("messages", [])
        results: list[GmailMessageSummary] = []
        for ref in msg_refs:
            msg = service.users().messages().get(userId="me", id=ref["id"], format="metadata").execute()
            headers = {h["name"].lower(): h["value"] for h in msg.get("payload", {}).get("headers", [])}
            results.append(
                GmailMessageSummary(
                    message_id=msg["id"],
                    sender=headers.get("from", ""),
                    subject=headers.get("subject", ""),
                    snippet=msg.get("snippet", ""),
                    body_text=msg.get("snippet", ""),
                    label_ids=tuple(msg.get("labelIds", [])),
                )
            )
        return results

    def _get_label_id(self, label_name: str) -> str | None:
        if self._label_cache is None:
            service = self._get_service()
            resp = service.users().labels().list(userId="me").execute()
            self._label_cache = {lbl["name"]: lbl["id"] for lbl in resp.get("labels", [])}
        return self._label_cache.get(label_name)

    def apply_triage_action(self, action: TriageAction, *, dry_run: bool = True) -> dict[str, Any]:
        """Apply a fail-safe TriageAction to Gmail (no-op returning planned payload when dry_run=True)."""
        add_labels: list[str] = []
        remove_labels: list[str] = []

        if action.star_message:
            add_labels.append("STARRED")
        if action.mark_as_read:
            remove_labels.append("UNREAD")

        if dry_run:
            if action.label_to_add:
                add_labels.append(f"LABEL:{action.label_to_add}")
            return {
                "dry_run": True,
                "message_id": action.message_id,
                "addLabelIds": add_labels,
                "removeLabelIds": remove_labels,
                "reason": action.reason,
            }

        service = self._get_service()
        if action.label_to_add:
            lbl_id = self._get_label_id(action.label_to_add)
            if lbl_id:
                add_labels.append(lbl_id)

        body: dict[str, Any] = {}
        if add_labels:
            body["addLabelIds"] = add_labels
        if remove_labels:
            body["removeLabelIds"] = remove_labels
        if body:
            service.users().messages().modify(userId="me", id=action.message_id, body=body).execute()
        return {
            "dry_run": False,
            "message_id": action.message_id,
            "addLabelIds": add_labels,
            "removeLabelIds": remove_labels,
            "reason": action.reason,
        }
