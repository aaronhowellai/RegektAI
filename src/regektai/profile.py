"""Candidate profile model (loaded from gitignored config/candidate_profile.yaml)."""

from __future__ import annotations

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, Field


class CandidateProfile(BaseModel):
    """Structured candidate skills, target roles, and hard constraints for scoring & LLM verification."""

    summary: str = "Early-career AI & full-stack software engineer focused on Python, TypeScript, React, LLMs, and workflow automation."
    core_skills: dict[str, list[str]] = Field(
        default_factory=lambda: {
            "Python": [r"\bpython\b"],
            "TypeScript": [r"\btypescript\b"],
            "React": [r"\breact(?:\.js|js)?\b"],
            "GenAI/LLMs": [r"\b(?:llm|llms|genai|generative\s+ai|openai|anthropic|gemini|claude|ai\s+agents?)\b"],
            "RAG": [r"\b(?:rag|retrieval[- ]augmented|pgvector|vector\s+db|embeddings?)\b"],
            "n8n": [r"\bn8n\b"],
            "PostgreSQL": [r"\b(?:postgres|postgresql|pgvector|supabase)\b"],
            "REST APIs": [r"\b(?:rest\s+api|restful|fastapi|flask|express|api\s+integrations?)\b"],
            "Automation": [r"\b(?:workflow\s+automation|process\s+automation|zapier|make\.com|n8n|rpa|automation)\b"],
        }
    )
    secondary_skills: dict[str, list[str]] = Field(
        default_factory=lambda: {
            "FastAPI": [r"\bfastapi\b"],
            "Next.js": [r"\bnext\.?js\b"],
            "Node.js": [r"\bnode\.?js\b"],
            "Docker": [r"\bdocker\b"],
            "GCP": [r"\b(?:gcp|google\s+cloud|cloud\s+run|bigquery|vertex\s+ai|firestore)\b"],
            "AWS": [r"\b(?:aws|amazon\s+web\s+services|lambda|s3)\b"],
            "SQL": [r"\bsql\b"],
            "LangChain": [r"\b(?:langchain|langgraph|llamaindex)\b"],
            "Playwright": [r"\b(?:playwright|puppeteer|selenium)\b"],
            "Git": [r"\b(?:git|github|ci/cd)\b"],
        }
    )
    target_title_keywords: list[str] = Field(
        default_factory=lambda: [
            "ai engineer",
            "ai & automation",
            "ai and automation",
            "ai developer",
            "genai engineer",
            "llm engineer",
            "agentic",
            "ai evaluation",
            "ai solutions",
            "automation engineer",
            "automation developer",
            "workflow engineer",
            "applied ai",
            "product engineer",
            "forward deployed",
            "deployment engineer",
            "deployment strategist",
            "member of technical staff",
            "design engineer",
            "full stack",
            "full-stack",
            "software engineer",
            "software developer",
            "software development engineer",
            "sde",
            "backend engineer",
            "back-end engineer",
            "backend developer",
            "python engineer",
            "python developer",
            "typescript engineer",
            "typescript developer",
            "react engineer",
            "internal tools",
            "implementation engineer",
            "integration engineer",
            "customer engineer",
            "junior",
            "graduate",
            "early career",
            "associate",
            "founding engineer",
            "solutions engineer",
        ]
    )
    exclude_title_keywords: list[str] = Field(
        default_factory=lambda: [
            "senior ",
            "senior,",
            "sr.",
            "sr ",
            "lead ",
            "staff ",
            "principal",
            "distinguished",
            "director",
            "vp ",
            "vice president",
            "head of",
            "chief ",
            "manager",
            "architect",
            "account executive",
            "sales ",
            "recruiter",
            "talent ",
            "marketing",
            "finance",
            "legal",
            "counsel",
            "people ops",
            "designer",
            "product manager",
            "data analyst",
            "investment professional",
            "systems administrator",
            "model validation",
            "private credit",
        ]
    )
    senior_title_keywords: list[str] = Field(
        default_factory=lambda: ["senior ", "sr.", "sr ", "lead ", "manager"]
    )
    max_yoe_required: int = Field(default=3, ge=0, le=20)
    has_cs_degree: bool = False
    has_security_clearance: bool = False
    cv_path: str | None = "data/private/cv.txt"
    allowed_locations: list[str] = Field(
        default_factory=lambda: ["london", "bristol", "cambridge", "uk", "united kingdom", "remote"]
    )

    def prompt_context(self) -> str:
        """Compact, PII-free summary passed to the Stage 2 Gemini verifier."""
        core = ", ".join(self.core_skills.keys())
        sec = ", ".join(self.secondary_skills.keys())
        return (
            f"Candidate Summary: {self.summary}\n"
            f"Core Skills: {core}\n"
            f"Secondary Skills: {sec}\n"
            f"Constraints: max_yoe_required<={self.max_yoe_required}, "
            f"has_cs_degree={self.has_cs_degree}, "
            f"has_security_clearance={self.has_security_clearance}, "
            f"allowed_locations={', '.join(self.allowed_locations)}"
        )


def load_candidate_profile(path: str | Path | None = None) -> CandidateProfile:
    """Load candidate profile from explicit path, REGEKTAI_CANDIDATE_PROFILE_YAML env var, local YAML, or example fallback."""
    if path is None:
        env_yaml = os.getenv("REGEKTAI_CANDIDATE_PROFILE_YAML", "").strip()
        if env_yaml:
            raw = yaml.safe_load(env_yaml) or {}
            return CandidateProfile.model_validate(raw)
    candidates = (
        [Path(path)]
        if path
        else [Path("config/candidate_profile.yaml"), Path("config/candidate_profile.example.yaml")]
    )
    for p in candidates:
        if p.exists():
            raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            return CandidateProfile.model_validate(raw)
    return CandidateProfile()
