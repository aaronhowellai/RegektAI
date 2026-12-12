"""Versioned prompt registry with SHA-256 content hashing for eval and production traceability."""

from __future__ import annotations

import hashlib
from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel

PROMPTS_DIR = Path(__file__).resolve().parent


class PromptTemplate(BaseModel):
    name: str
    version: str
    description: str = ""
    system_prompt: str
    sha256_short: str

    @property
    def tag(self) -> str:
        return f"{self.name}@{self.version}#{self.sha256_short}"


@lru_cache(maxsize=16)
def load_prompt(name: str) -> PromptTemplate:
    """Load a versioned YAML prompt template from src/regektai/prompts/."""
    path = PROMPTS_DIR / f"{name}.yaml"
    if not path.exists():
        raise FileNotFoundError(f"Prompt template not found: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    text = str(raw.get("system_prompt") or "").strip()
    if not text:
        raise ValueError(f"Prompt template {path} is missing non-empty system_prompt.")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]
    return PromptTemplate(
        name=str(raw.get("name") or name),
        version=str(raw.get("version") or "1.0.0"),
        description=str(raw.get("description") or ""),
        system_prompt=text,
        sha256_short=digest,
    )
