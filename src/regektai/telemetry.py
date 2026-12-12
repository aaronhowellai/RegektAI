"""Structured JSON logging & stage timing telemetry (GCP Cloud Logging native, zero external deps)."""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any


def _use_json_logs() -> bool:
    """Emit GCP Cloud Logging JSON on Cloud Run (K_SERVICE / CLOUD_RUN_JOB) or when REGEKTAI_JSON_LOGS=true."""
    if os.getenv("REGEKTAI_JSON_LOGS", "").strip().lower() in ("1", "true", "yes"):
        return True
    return bool(os.getenv("CLOUD_RUN_JOB") or os.getenv("K_SERVICE"))


def format_event(
    stage: str,
    message: str,
    *,
    severity: str = "INFO",
    json_mode: bool | None = None,
    **fields: Any,
) -> str:
    """Format a structured pipeline telemetry event as single-line JSON or compact text."""
    use_json = _use_json_logs() if json_mode is None else json_mode
    record: dict[str, Any] = {
        "severity": severity.upper(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "stage": stage,
        "message": message,
        **{k: v for k, v in fields.items() if v is not None},
    }
    if use_json:
        return json.dumps(record, default=str, ensure_ascii=False)
    extras = " | ".join(f"{k}={v}" for k, v in fields.items() if v is not None)
    return f"[{stage}] {message}" + (f" | {extras}" if extras else "")


def log_event(
    stage: str,
    message: str,
    *,
    severity: str = "INFO",
    **fields: Any,
) -> dict[str, Any]:
    """Emit a structured telemetry event to stdout (parsed automatically by GCP Cloud Logging)."""
    line = format_event(stage, message, severity=severity, **fields)
    print(line, file=sys.stdout, flush=True)
    return {"severity": severity.upper(), "stage": stage, "message": message, **fields}


class StageTimer:
    """Lightweight wall-clock timer for measuring pipeline stage duration_ms."""

    def __init__(self) -> None:
        self._start = time.perf_counter()

    def elapsed_ms(self) -> int:
        return int((time.perf_counter() - self._start) * 1000)
