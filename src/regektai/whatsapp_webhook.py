"""Lightweight HTTPS webhook server for Meta WhatsApp Cloud API (STOP / START / SLEEP)."""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from regektai.store import StateStore
from regektai.telemetry import log_event
from regektai.whatsapp import send_meta_whatsapp_cloud
from regektai.whatsapp_commands import (
    extract_incoming_whatsapp_messages,
    handle_whatsapp_command,
    normalise_phone,
)


def process_whatsapp_webhook_event(
    payload: dict[str, Any],
    *,
    store: StateStore,
    allowed_phone: str | None = None,
    reply_fn: Callable[[str, str], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Process an incoming Meta WhatsApp webhook JSON payload and send command acknowledgements."""
    allowed_norm = normalise_phone(
        allowed_phone if allowed_phone is not None else os.getenv("WHATSAPP_RECIPIENT_PHONE", "")
    )
    sender_fn = reply_fn or (
        lambda to_phone, text: send_meta_whatsapp_cloud(
            text,
            recipient_phone=to_phone,
            template_name="",
        )
    )

    outcomes: list[dict[str, Any]] = []
    for sender, body in extract_incoming_whatsapp_messages(payload):
        sender_norm = normalise_phone(sender)
        if allowed_norm and sender_norm != allowed_norm:
            log_event(
                "whatsapp_webhook_ignored_sender",
                "Ignored incoming WhatsApp message from non-allowlisted sender",
                sender_last4=sender_norm[-4:],
            )
            outcomes.append({"sender": sender_norm, "handled": False, "reason": "unauthorized_sender"})
            continue

        handled, reply_text = handle_whatsapp_command(body, store=store)
        if handled and reply_text:
            send_res = sender_fn(sender_norm, reply_text)
            log_event(
                "whatsapp_command_processed",
                f"Processed WhatsApp command: {body[:40]}",
                reply_sent=bool(send_res.get("sent")),
                reply_reason=str(send_res.get("reason", "")),
            )
            outcomes.append(
                {
                    "sender": sender_norm,
                    "handled": True,
                    "reply": reply_text,
                    "send_result": send_res,
                }
            )
        else:
            outcomes.append({"sender": sender_norm, "handled": False, "reason": "unrecognized_message"})
    return outcomes


def make_webhook_handler(
    *,
    store: StateStore,
    verify_token: str,
    allowed_phone: str,
) -> type[BaseHTTPRequestHandler]:
    """Build a request handler class bound to the given StateStore and verify token."""

    class WhatsAppWebhookHandler(BaseHTTPRequestHandler):
        def _send_bytes(self, status: int, body: bytes, content_type: str = "text/plain; charset=utf-8") -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/healthz"):
                self._send_bytes(200, b'{"status":"ok","service":"regektai-whatsapp-webhook"}', "application/json")
                return

            if parsed.path == "/webhooks/whatsapp":
                qs = parse_qs(parsed.query)
                mode = (qs.get("hub.mode") or [""])[0]
                token = (qs.get("hub.verify_token") or [""])[0]
                challenge = (qs.get("hub.challenge") or [""])[0]
                if mode == "subscribe" and verify_token and token == verify_token:
                    self._send_bytes(200, challenge.encode("utf-8"), "text/plain; charset=utf-8")
                    return
                self._send_bytes(403, b"Forbidden")
                return

            self._send_bytes(404, b"Not Found")

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path != "/webhooks/whatsapp":
                self._send_bytes(404, b"Not Found")
                return

            raw_len = int(self.headers.get("Content-Length") or "0")
            raw_body = self.rfile.read(raw_len) if raw_len > 0 else b"{}"
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_bytes(400, b'{"error":"invalid_json"}', "application/json")
                return

            if not isinstance(payload, dict):
                self._send_bytes(400, b'{"error":"invalid_payload"}', "application/json")
                return

            outcomes = process_whatsapp_webhook_event(
                payload,
                store=store,
                allowed_phone=allowed_phone,
            )
            resp = json.dumps({"status": "ok", "processed": len(outcomes)}).encode("utf-8")
            self._send_bytes(200, resp, "application/json")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

    return WhatsAppWebhookHandler


def serve_whatsapp_webhook(
    *,
    store: StateStore,
    host: str = "0.0.0.0",
    port: int = 8080,
    verify_token: str | None = None,
    allowed_phone: str | None = None,
) -> None:
    """Start the Cloud Run HTTPS webhook listener for Meta WhatsApp Cloud API."""
    vtok = (verify_token if verify_token is not None else os.getenv("WHATSAPP_WEBHOOK_VERIFY_TOKEN", "")).strip()
    phone = (allowed_phone if allowed_phone is not None else os.getenv("WHATSAPP_RECIPIENT_PHONE", "")).strip()
    handler_cls = make_webhook_handler(store=store, verify_token=vtok, allowed_phone=phone)
    server = ThreadingHTTPServer((host, port), handler_cls)
    log_event(
        "whatsapp_webhook_started",
        f"WhatsApp webhook listening on {host}:{port}",
        verify_token_configured=bool(vtok),
        allowed_phone_configured=bool(phone),
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()
