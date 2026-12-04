"""Append-only structured JSONL run logging (keeps TMI & audit telemetry out of emails)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field


class RunLogEntry(BaseModel):
    timestamp_utc: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    run_id: str
    slot: str
    mode: str  # "dry_run_sample" | "dry_run_live_crawl" | "live"
    fingerprint: str
    company: str
    title: str
    location: str
    vertical: str
    url: str
    raw_score: float
    effective_score: float
    regex_ko_flags: str
    matched_skills: str
    verifier_mode: str  # "gemini" | "offline"
    verdict: str
    adjusted_score: float
    false_positive_kos: list[str] = Field(default_factory=list)
    hidden_kos: list[str] = Field(default_factory=list)
    agent_tools_used: list[str] = Field(default_factory=list)
    skip_justification: str = ""
    included_in_digest: bool = False


class RunLogger:
    """Writes one JSON line per evaluated job into data/private/logs/runs.jsonl."""

    def __init__(self, log_path: str | Path = "data/private/logs/runs.jsonl") -> None:
        self.log_path = Path(log_path)

    def append(self, entry: RunLogEntry) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry.model_dump(mode="json"), ensure_ascii=False) + "\n")

    def append_many(self, entries: list[RunLogEntry]) -> None:
        if not entries:
            return
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as fh:
            for entry in entries:
                fh.write(json.dumps(entry.model_dump(mode="json"), ensure_ascii=False) + "\n")
