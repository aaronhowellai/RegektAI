"""Stage 2: Deterministic Structured-Output LLM Verifier (Gemini Flash + Thinking)."""

from __future__ import annotations

import os
import re
from typing import Literal

from pydantic import BaseModel, Field

from regektai.config import LLMVerifierConfig
from regektai.profile import CandidateProfile


class JobCandidate(BaseModel):
    company: str
    title: str
    location: str
    url: str
    vertical: str
    jd_text: str
    raw_score: float
    effective_score: float
    regex_ko_flags: str = "None"
    regex_ko_evidence: str = ""
    matched_skills: str = ""


class JDVerificationResult(BaseModel):
    true_verdict: Literal["APPLY_PRIORITY", "APPLY_SELECTIVE", "SKIP"]
    adjusted_score: float = Field(ge=0.0, le=100.0)
    false_positive_kos: list[str] = Field(default_factory=list)
    hidden_kos: list[str] = Field(default_factory=list)
    yoe_requirement_read: str
    one_line_fit_reason: str
    skip_justification: str = ""
    confidence: float = Field(ge=0.0, le=1.0)


SYSTEM_PROMPT = """You are a strict, pragmatic UK technical recruiting auditor verifying an automated ATS rubric score against the candidate's constraints.
Your job is to catch TWO error classes:
1. FALSE-POSITIVE KOs: Regex flagged a stack/degree/YoE KO when the JD actually says "e.g. Python, Go, Java or TypeScript" (OR-list), "Nice to Have / Desirable", "computer science fundamentals" (not a CS degree), or "we don't set a minimum number of years".
2. HIDDEN KOs (MUST return true_verdict="SKIP" and adjusted_score <= 40):
   - Seniority / YoE mismatch: Role is Senior/Staff/Lead/Principal/Manager OR requires > candidate's max_yoe_required (e.g., 4+, 5+, 6+, 7+ years of commercial experience, or senior-level architecture/mentoring expectations). Always check YoE explicitly and record it in yoe_requirement_read.
   - University / degree gate: "Oxbridge/Russell Group STEM required" or mandatory CS/PhD degree when candidate has_cs_degree=False.
   - Clearance gate: "must already hold active SC/DV clearance" when candidate has_security_clearance=False.
   - Location gate: US-only, non-UK EU-only (e.g., Ireland/Germany Remote), or non-target UK city on-site.
   - Paid training course / fee refund scam.

Return strictly valid JSON matching the schema. Be concise and factual."""


def resolve_verifier_mode(cfg: LLMVerifierConfig) -> tuple[str, str | None]:
    """Return ('openai' | 'gemini' | 'vertexai' | 'offline', project_or_none) based on config & env."""
    if cfg.provider == "offline":
        return "offline", None
    if cfg.provider == "openai":
        return ("openai", None) if os.getenv("OPENAI_API_KEY") else ("offline", None)
    if os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"):
        return "gemini", None
    project = cfg.gcp_project or os.getenv("GOOGLE_CLOUD_PROJECT") or os.getenv("GCLOUD_PROJECT")
    if project and (cfg.provider == "vertexai" or os.getenv("GOOGLE_GENAI_USE_VERTEXAI", "").lower() == "true"):
        return "vertexai", project
    return "offline", None


def _build_user_prompt(candidate: JobCandidate, profile: CandidateProfile | None) -> str:
    profile_block = f"{profile.prompt_context()}\n\n" if profile else ""
    return (
        f"{profile_block}"
        f"Company: {candidate.company}\n"
        f"Title: {candidate.title}\n"
        f"Location: {candidate.location}\n"
        f"Vertical: {candidate.vertical}\n"
        f"Regex Raw Score: {candidate.raw_score:.1f} | Regex Effective Score: {candidate.effective_score:.1f}\n"
        f"Regex KO Flags: {candidate.regex_ko_flags} ({candidate.regex_ko_evidence})\n"
        f"Matched Skills: {candidate.matched_skills}\n\n"
        f"JD TEXT:\n{candidate.jd_text[:6000]}"
    )


def _verify_job_with_openai(
    candidate: JobCandidate,
    cfg: LLMVerifierConfig,
    profile: CandidateProfile | None = None,
) -> JDVerificationResult:
    """Verify a candidate JD using OpenAI Responses API (e.g. gpt-6-luna with low/medium reasoning)."""
    from openai import OpenAI

    client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
    response = client.responses.parse(
        model=cfg.model,
        instructions=SYSTEM_PROMPT,
        input=_build_user_prompt(candidate, profile),
        text_format=JDVerificationResult,
        reasoning={"effort": cfg.reasoning_effort},
    )
    if response.output_parsed is None:
        return verify_job_offline(candidate)
    return response.output_parsed


def verify_job_with_gemini(
    candidate: JobCandidate,
    cfg: LLMVerifierConfig,
    profile: CandidateProfile | None = None,
) -> JDVerificationResult:
    """Verify a candidate JD using the configured LLM provider (Vertex AI, Gemini API, OpenAI, or offline)."""
    mode, project = resolve_verifier_mode(cfg)
    if mode == "offline":
        return verify_job_offline(candidate)
    if mode == "openai":
        return _verify_job_with_openai(candidate, cfg, profile=profile)

    from google import genai
    from google.genai import types

    if mode == "vertexai":
        client = genai.Client(vertexai=True, project=project, location=cfg.gcp_location)
    else:
        api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
        client = genai.Client(api_key=api_key)
    user_prompt = _build_user_prompt(candidate, profile)

    gen_cfg = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT,
        response_mime_type="application/json",
        response_schema=JDVerificationResult,
        temperature=0.0,
        thinking_config=types.ThinkingConfig(thinking_budget=cfg.thinking_budget),
    )
    resp = client.models.generate_content(
        model=cfg.model,
        contents=user_prompt,
        config=gen_cfg,
    )
    return JDVerificationResult.model_validate_json(resp.text)


def verify_job_offline(candidate: JobCandidate) -> JDVerificationResult:
    """Deterministic offline verifier for --dry-run tests without an API key."""
    jd_lower = candidate.jd_text.lower()
    false_pos: list[str] = []
    hidden: list[str] = []

    if re.search(r"(oxbridge|russel+l?\s+group|world\s+top\s+10)", jd_lower):
        hidden.append("Oxbridge/Russell Group STEM gate")
    if re.search(r"(must\s+already\s+hold|active\s+(sc|dv)\s+clearance)", jd_lower):
        hidden.append("Pre-existing active SC/DV clearance required")
    if re.search(r"(no\s+previous\s+experience.*training\s+programme|job\s+guarantee\s+or\s+fee\s+refund)", jd_lower):
        hidden.append("Paid training / lead-gen course (not direct employment)")

    if "CS/STEM Degree" in candidate.regex_ko_flags and re.search(
        r"(computer\s+science\s+fundamentals|moving\s+into.*from\s+another\s+career|no\s+degree)", jd_lower
    ):
        false_pos.append("CS/STEM Degree (JD asks for fundamentals / welcomes switchers)")
    if "Mandatory Stack Missing" in candidate.regex_ko_flags and re.search(
        r"(nice\s+to\s+have|desirable|at\s+least\s+one\s+modern\s+programming|not\s+a\s+requirement)", jd_lower
    ):
        false_pos.append("Mandatory Stack Missing (OR-list or Desirable)")

    adj = candidate.effective_score
    if false_pos and not hidden:
        adj = min(95.0, max(candidate.raw_score, candidate.effective_score + 20.0))
    if hidden:
        adj = min(adj, 30.0)

    if hidden or adj < 52.0:
        verdict: Literal["APPLY_PRIORITY", "APPLY_SELECTIVE", "SKIP"] = "SKIP"
    elif adj >= 63.0:
        verdict = "APPLY_PRIORITY"
    else:
        verdict = "APPLY_SELECTIVE"

    return JDVerificationResult(
        true_verdict=verdict,
        adjusted_score=round(adj, 1),
        false_positive_kos=false_pos,
        hidden_kos=hidden,
        yoe_requirement_read="No hard YoE gate" if not re.search(r"\b[3-9]\+?\s*years?\b", jd_lower) else "3+ yrs stated",
        one_line_fit_reason=(
            f"Matches {candidate.matched_skills or 'core AI/full-stack profile'} in {candidate.location}."
            if verdict != "SKIP"
            else ""
        ),
        skip_justification="; ".join(hidden) if hidden else (candidate.regex_ko_evidence if verdict == "SKIP" else ""),
        confidence=0.88 if not hidden else 0.95,
    )
