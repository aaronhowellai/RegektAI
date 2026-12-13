"""Structured JSON logging & stage timing telemetry (GCP Cloud Logging native, zero external deps)."""

from __future__ import annotations

import json
import os
import resource
import sys
import threading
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


_STDOUT_LOG_LOCK = threading.Lock()


def log_event(
    stage: str,
    message: str,
    *,
    severity: str = "INFO",
    **fields: Any,
) -> dict[str, Any]:
    """Emit a structured telemetry event to stdout (parsed automatically by GCP Cloud Logging)."""
    line = format_event(stage, message, severity=severity, **fields)
    with _STDOUT_LOG_LOCK:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
    return {"severity": severity.upper(), "stage": stage, "message": message, **fields}


class StageTimer:
    """Lightweight wall-clock timer for measuring pipeline stage duration_ms."""

    def __init__(self) -> None:
        self._start = time.perf_counter()

    def elapsed_ms(self) -> int:
        return int((time.perf_counter() - self._start) * 1000)


def get_peak_rss_mb() -> float:
    """Return normalized process peak RSS in MiB (macOS bytes vs Linux KiB)."""
    ru_maxrss = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    if sys.platform == "darwin":
        return round(ru_maxrss / (1024.0 * 1024.0), 2)
    return round(ru_maxrss / 1024.0, 2)


class LLMUsageTracker:
    """Thread-safe raw LLM token usage accumulator (no hardcoded provider pricing)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.input_tokens: int = 0
        self.cached_tokens: int = 0
        self.output_tokens: int = 0

    def record(
        self,
        *,
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:
        with self._lock:
            self.input_tokens += max(0, int(input_tokens))
            self.cached_tokens += max(0, int(cached_tokens))
            self.output_tokens += max(0, int(output_tokens))

    def record_response(self, response: Any) -> None:
        """Extract raw input/cached/output token counts from OpenAI Responses or Chat Completions objects."""
        usage = getattr(response, "usage", None)
        if usage is None:
            return
        in_tok = getattr(usage, "input_tokens", None)
        if in_tok is None:
            in_tok = getattr(usage, "prompt_tokens", 0)
        out_tok = getattr(usage, "output_tokens", None)
        if out_tok is None:
            out_tok = getattr(usage, "completion_tokens", 0)
        cached = 0
        in_details = getattr(usage, "input_tokens_details", None)
        if in_details is not None:
            cached = getattr(in_details, "cached_tokens", 0) or 0
        else:
            prompt_details = getattr(usage, "prompt_tokens_details", None)
            if prompt_details is not None:
                cached = getattr(prompt_details, "cached_tokens", 0) or 0
        self.record(
            input_tokens=int(in_tok or 0),
            cached_tokens=int(cached or 0),
            output_tokens=int(out_tok or 0),
        )

    def to_dict(self) -> dict[str, int]:
        with self._lock:
            return {
                "input_tokens": self.input_tokens,
                "cached_tokens": self.cached_tokens,
                "output_tokens": self.output_tokens,
            }
