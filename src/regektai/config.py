"""Pydantic v2 configuration models and scheduling/cap controls for RegektAI."""

from __future__ import annotations

import math
import os
from datetime import date, datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, Field, field_validator

DayName = Literal["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
DAY_INDEX_TO_NAME: dict[int, DayName] = {
    0: "Mon",
    1: "Tue",
    2: "Wed",
    3: "Thu",
    4: "Fri",
    5: "Sat",
    6: "Sun",
}


class ScheduleConfig(BaseModel):
    enabled: bool = True
    active_days: list[DayName] = Field(default_factory=lambda: ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"])
    run_times_uk: list[str] = Field(default_factory=lambda: ["07:30"])
    rest_until: date | None = None

    def is_run_allowed(self, now_uk: datetime) -> tuple[bool, str]:
        """Check enabled flag, resting period, and active day-of-week toggles."""
        if not self.enabled:
            return False, "Schedule is disabled (schedule.enabled=false)."
        if self.rest_until is not None and now_uk.date() <= self.rest_until:
            return False, f"Resting period active until {self.rest_until.isoformat()}."
        today_name = DAY_INDEX_TO_NAME[now_uk.weekday()]
        if today_name not in self.active_days:
            return False, f"{today_name} is not enabled in active_days ({', '.join(self.active_days)})."
        return True, f"Active run window ({today_name})."


class FilteringConfig(BaseModel):
    min_score_threshold: float = Field(default=70.0, ge=0.0, le=100.0)
    daily_cap: int = Field(default=12, gt=1, lt=40)
    morning_split_ratio: float = Field(default=1.0, gt=0.0, le=1.0)
    allowed_locations: list[str] = Field(
        default_factory=lambda: [
            "London",
            "Bristol",
            "Cambridge",
            "Remote",
            "UK Remote",
            "EMEA Remote",
            "Europe Remote",
            "United Kingdom Remote",
        ]
    )
    send_if_empty: bool = True
    max_per_email: int = Field(default=10, ge=1, le=25)
    min_email_spacing_hours: float = Field(default=2.0, ge=0.0, le=24.0)
    enable_overflow_queue: bool = True

    def compute_slot_cap(self, slot: Literal["morning", "evening"], already_sent_today: int) -> int:
        """Compute exact cap for morning vs. evening run, strictly honouring daily_cap."""
        remaining = max(0, self.daily_cap - already_sent_today)
        if remaining == 0:
            return 0
        if slot == "morning":
            morning_target = max(1, math.floor(self.daily_cap * self.morning_split_ratio))
            return min(remaining, morning_target)
        # Evening run absorbs any unused morning carry-over up to daily_cap
        return remaining


class VerticalsConfig(BaseModel):
    previous_job_parity: bool = True
    junior_ai: bool = True
    ai_startup: bool = True

    def enabled_names(self) -> list[str]:
        out: list[str] = []
        if self.previous_job_parity:
            out.append("previous_job_parity")
        if self.junior_ai:
            out.append("junior_ai")
        if self.ai_startup:
            out.append("ai_startup")
        return out


class LLMVerifierConfig(BaseModel):
    provider: Literal["openai", "openrouter", "vertexai", "google-genai", "offline"] = "openai"
    model: str = "gpt-6-luna"
    thinking_budget: int = Field(default=512, ge=0, le=8192)
    reasoning_effort: Literal["none", "low", "medium", "high"] = "low"
    backup_provider: Literal["openrouter", "none"] = "openrouter"
    backup_model: str = "meta/muse-ember"
    backup_reasoning_effort: Literal["none", "low", "medium", "high"] = "low"
    backup_circuit_breaker_threshold: int = Field(default=2, ge=1, le=10)
    enable_agent_audit: bool = True
    min_raw_score_for_llm: float = Field(default=50.0, ge=0.0, le=100.0)
    max_llm_candidates_per_run: int = Field(default=500, ge=5, le=2000)
    gcp_project: str | None = None
    gcp_location: str = "global"


class GmailTriageConfig(BaseModel):
    enabled: bool = True
    modify_gmail: bool = False
    mark_confirmations_read: bool = True
    mark_holding_updates_read: bool = True
    mark_rejections_read: bool = True
    min_confidence_to_mark_read: float = Field(default=0.85, ge=0.5, le=1.0)


class StorageConfig(BaseModel):
    backend: Literal["sqlite", "firestore"] = "sqlite"
    sqlite_path: str = "data/private/regektai.db"
    firestore_collection_prefix: str = "regektai"


class ApplicationPrepConfig(BaseModel):
    enabled: bool = False
    prep_context_path: str = "data/private/prep_context.md"
    drive_token_path: str = "tokens/drive_token.json"
    doc_title_prefix: str = "regektai-prep"
    timeout_seconds: int = Field(default=12, ge=3, le=60)
    create_google_doc: bool = True


class StreamingConfig(BaseModel):
    """Freshness-gated streaming rules & WhatsApp duplicate alerts (all individually toggleable)."""

    enabled: bool = True
    tier1_flash_enabled: bool = True
    tier1_quiet_start_hour: int = Field(default=2, ge=0, le=23)
    tier1_quiet_end_hour: int = Field(default=4, ge=0, le=23)
    tier2_priority_enabled: bool = True
    tier3_closing_enabled: bool = True
    tier4_normal_enabled: bool = True
    include_ats_badge: bool = True
    whatsapp_enabled: bool = True
    whatsapp_include_links: bool = False
    whatsapp_compact_inbox_ping: bool = True
    whatsapp_provider: Literal["meta_cloud", "callmebot"] = "meta_cloud"
    send_empty_on_intraday: bool = False


class RegektConfig(BaseModel):
    recipient_name: str = "there"
    recipient_email: str = "you@example.com"
    timezone: str = "Europe/London"
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    filtering: FilteringConfig = Field(default_factory=FilteringConfig)
    verticals: VerticalsConfig = Field(default_factory=VerticalsConfig)
    llm_verifier: LLMVerifierConfig = Field(default_factory=LLMVerifierConfig)
    gmail_triage: GmailTriageConfig = Field(default_factory=GmailTriageConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    application_prep: ApplicationPrepConfig = Field(default_factory=ApplicationPrepConfig)
    streaming: StreamingConfig = Field(default_factory=StreamingConfig)

    @field_validator("timezone")
    @classmethod
    def _validate_tz(cls, v: str) -> str:
        ZoneInfo(v)
        return v

    def now_local(self) -> datetime:
        return datetime.now(ZoneInfo(self.timezone))


def load_dotenv_file(path: str | Path = ".env") -> None:
    """Load KEY=VALUE pairs from a local gitignored .env file without overriding existing env vars."""
    p = Path(path)
    if not p.exists():
        return
    for raw_line in p.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def load_config(path: str | Path) -> RegektConfig:
    """Load YAML config into validated RegektConfig, with optional .env and env-var overrides."""
    load_dotenv_file()
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if env_name := os.getenv("REGEKTAI_RECIPIENT_NAME"):
        raw["recipient_name"] = env_name
    if env_email := os.getenv("REGEKTAI_RECIPIENT_EMAIL"):
        raw["recipient_email"] = env_email
    if env_backend := os.getenv("REGEKTAI_STORAGE_BACKEND"):
        raw.setdefault("storage", {})["backend"] = env_backend
    if env_prep := os.getenv("REGEKTAI_ENABLE_APPLICATION_PREP"):
        raw.setdefault("application_prep", {})["enabled"] = env_prep.strip().lower() in ("1", "true", "yes")
    if env_triage := os.getenv("REGEKTAI_ENABLE_GMAIL_TRIAGE"):
        raw.setdefault("gmail_triage", {})["enabled"] = env_triage.strip().lower() in ("1", "true", "yes")
    if env_empty := os.getenv("REGEKTAI_SEND_IF_EMPTY"):
        raw.setdefault("filtering", {})["send_if_empty"] = env_empty.strip().lower() in ("1", "true", "yes")
    if env_stream := os.getenv("REGEKTAI_STREAMING_ENABLED"):
        raw.setdefault("streaming", {})["enabled"] = env_stream.strip().lower() in ("1", "true", "yes")
    if env_wa := os.getenv("REGEKTAI_WHATSAPP_ENABLED"):
        raw.setdefault("streaming", {})["whatsapp_enabled"] = env_wa.strip().lower() in ("1", "true", "yes")
    if env_ats := os.getenv("REGEKTAI_INCLUDE_ATS_BADGE"):
        raw.setdefault("streaming", {})["include_ats_badge"] = env_ats.strip().lower() in ("1", "true", "yes")
    return RegektConfig.model_validate(raw)


def save_config(cfg: RegektConfig, path: str | Path) -> None:
    """Persist RegektConfig cleanly to YAML."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = cfg.model_dump(mode="json")
    p.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
