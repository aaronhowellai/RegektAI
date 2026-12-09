"""Stage 3 (Tier 3): Second Reasoning Gate & Grounded Application Prep Drafter.

Triages extracted application forms and drafts concise, defensible screening answers
or outreach templates grounded strictly in the candidate's CV and private prep context.
Uses the same OpenAI primary + OpenRouter circuit-breaker fallback pattern as Stage 2.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from regektai.config import LLMVerifierConfig
from regektai.form_extractor import ExtractedForm
from regektai.profile import CandidateProfile
from regektai.verifier import OPENROUTER_BASE_URL, FallbackCircuitBreaker, resolve_verifier_mode

PrepAction = Literal[
    "SKIP_NO_SCREENING_QS",
    "DRAFT_SCREENING_QA",
    "DRAFT_OUTREACH",
    "MANUAL_PREP_REQUIRED",
]


class ScreeningAnswer(BaseModel):
    question: str
    answer: str
    notes: str = ""


class JobPrepResult(BaseModel):
    company: str
    title: str
    url: str
    platform: str
    action: PrepAction
    reason: str
    outreach_target: str = ""
    outreach_subject: str = ""
    outreach_body: str = ""
    qa_answers: list[ScreeningAnswer] = Field(default_factory=list)


class _LLMPrepPayload(BaseModel):
    action: PrepAction
    reason: str
    outreach_target: str = ""
    outreach_subject: str = ""
    outreach_body: str = ""
    qa_answers: list[ScreeningAnswer] = Field(default_factory=list)


PREP_SYSTEM_PROMPT = """You are a precise UK technical application-prep assistant acting as a second reasoning gate.
Given a job listing, its extracted application form fields (or non-standard apply instructions), and the candidate's verified CV and private prep context, decide the exact prep action and draft ready-to-use content.

ACTIONS:
- SKIP_NO_SCREENING_QS: Only boilerplate fields (Name, Email, CV, Phone, LinkedIn, EEO) exist and no cover letter / outreach is needed.
- DRAFT_SCREENING_QA: Real screening questions exist. Answer every non-boilerplate question cleanly in qa_answers.
- DRAFT_OUTREACH: Direct email application (mailto:) or Hacker News thread.
  * For email: draft a concise, tailored email body and subject (never claim it was sent; end with "Thanks." so the user's email signature is not duplicated).
  * For Hacker News (platform="hackernews" and apply_method="hn_comment"): HN strictly bans AI-generated comments. Do NOT write a copy-paste comment; instead write concise bulleted human-rewrite talking points and flag the HN policy clearly.
- MANUAL_PREP_REQUIRED: The page is login-gated, WAF-blocked, closed, or an empty JS-only SPA with no extractable questions.

HARD DEFENSIBILITY RULES:
1. Ground every claim, date, metric, and technology strictly in the provided CV and private prep context. Never invent experience, production cutovers, or metrics.
2. Use plain, direct British English. Avoid buzzwords, AI cliches, and em dashes (use hyphens or commas instead).
3. For dropdown/boolean fields, pick the exact matching option from the provided options list when available.
Return strictly valid JSON matching the schema."""


def load_prep_context(path: str | Path | None = None) -> str:
    """Load private candidate prep context from REGEKTAI_PREP_CONTEXT env var or local gitignored file."""
    if env_ctx := os.getenv("REGEKTAI_PREP_CONTEXT", "").strip():
        return env_ctx
    if path:
        p = Path(path)
        if p.exists():
            return p.read_text(encoding="utf-8").strip()
    return ""


def _build_prep_prompt(
    *,
    company: str,
    title: str,
    location: str,
    extracted: ExtractedForm,
    profile: CandidateProfile | None,
    prep_context: str,
) -> str:
    parts = [
        f"Company: {company}",
        f"Role: {title}",
        f"Location: {location}",
        f"URL: {extracted.url}",
        f"Platform: {extracted.platform} | Tier: {extracted.tier} | Status: {extracted.status} | Apply Method: {extracted.apply_method}",
    ]
    if extracted.note:
        parts.append(f"Extractor Note: {extracted.note}")
    if extracted.mailto_links:
        parts.append(f"Mailto Links: {', '.join(extracted.mailto_links)}")

    screening = extracted.screening_fields
    if screening:
        parts.append("\nNON-BOILERPLATE SCREENING FIELDS:")
        for i, f in enumerate(screening, 1):
            req_tag = "REQUIRED" if f.required else "optional"
            opt_str = f" | Options: {f.options}" if f.options else ""
            desc_str = f" | Help: {f.description[:250]}" if f.description else ""
            parts.append(f"{i}. [{f.field_type}, {req_tag}] {f.label}{opt_str}{desc_str}")
    elif extracted.raw_context:
        parts.append(f"\nPAGE / POSTING CONTEXT:\n{extracted.raw_context[:2500]}")

    if extracted.hydration_hints:
        parts.append("\nHYDRATION HINTS:\n" + "\n".join(extracted.hydration_hints[:2]))

    if profile:
        parts.append(f"\nCANDIDATE PROFILE:\n{profile.prompt_context()}")
    if prep_context:
        parts.append(f"\nPRIVATE PREP CONTEXT:\n{prep_context[:4000]}")

    return "\n".join(parts)


def draft_job_prep_offline(
    *,
    company: str,
    title: str,
    extracted: ExtractedForm,
) -> JobPrepResult:
    """Deterministic zero-LLM fallback for offline mode, dry-runs, and unit tests."""
    if extracted.status in ("blocked", "error"):
        return JobPrepResult(
            company=company,
            title=title,
            url=extracted.url,
            platform=extracted.platform,
            action="MANUAL_PREP_REQUIRED",
            reason=extracted.note or "Posting is blocked, auth-gated, closed, or could not be fetched.",
        )

    if extracted.status == "non_standard":
        target = extracted.mailto_links[0] if extracted.mailto_links else extracted.url
        body = (
            "Human-rewrite talking points required (HN bans AI-generated comments). "
            "Highlight relevant shipped work from CV."
            if extracted.apply_method == "hn_comment"
            else f"Direct outreach required to {target}. Attach CV and highlight role-aligned work."
        )
        return JobPrepResult(
            company=company,
            title=title,
            url=extracted.url,
            platform=extracted.platform,
            action="DRAFT_OUTREACH",
            reason=extracted.note or f"Non-standard apply method ({extracted.apply_method}).",
            outreach_target=target,
            outreach_subject=f"Application: {title}",
            outreach_body=body,
        )

    screening = extracted.screening_fields
    if not screening:
        return JobPrepResult(
            company=company,
            title=title,
            url=extracted.url,
            platform=extracted.platform,
            action="SKIP_NO_SCREENING_QS",
            reason="Only standard boilerplate application fields detected.",
        )

    answers = [
        ScreeningAnswer(
            question=f.label,
            answer="[Offline dry-run placeholder: enable LLM provider to draft grounded answer.]",
            notes=f"type={f.field_type}, required={f.required}",
        )
        for f in screening
    ]
    return JobPrepResult(
        company=company,
        title=title,
        url=extracted.url,
        platform=extracted.platform,
        action="DRAFT_SCREENING_QA",
        reason=f"Extracted {len(screening)} non-boilerplate screening question(s).",
        qa_answers=answers,
    )


def _draft_with_openai(prompt: str, cfg: LLMVerifierConfig) -> _LLMPrepPayload:
    from openai import OpenAI

    client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
    resp = client.responses.parse(
        model=cfg.model,
        instructions=PREP_SYSTEM_PROMPT,
        input=prompt,
        text_format=_LLMPrepPayload,
        reasoning={"effort": cfg.reasoning_effort},
    )
    if resp.output_parsed is None:
        raise RuntimeError("OpenAI returned empty parsed prep payload")
    return resp.output_parsed


def _draft_with_openrouter(prompt: str, cfg: LLMVerifierConfig) -> _LLMPrepPayload:
    from openai import OpenAI

    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("OPENROUTER_API_KEY not configured")

    schema = _LLMPrepPayload.model_json_schema()
    schema["additionalProperties"] = False
    schema["required"] = list(schema.get("properties", {}).keys())

    client = OpenAI(
        base_url=OPENROUTER_BASE_URL,
        api_key=api_key,
        default_headers={"HTTP-Referer": "https://github.com/aaronhowellai/RegektAI", "X-Title": "RegektAI"},
    )
    resp = client.chat.completions.create(
        model=cfg.backup_model,
        messages=[
            {"role": "system", "content": PREP_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        response_format={
            "type": "json_schema",
            "json_schema": {"name": "JobPrepPayload", "strict": True, "schema": schema},
        },
        extra_body={"reasoning": {"effort": cfg.backup_reasoning_effort}},
    )
    content = resp.choices[0].message.content or "{}"
    return _LLMPrepPayload.model_validate(json.loads(content))


def generate_job_prep(
    *,
    company: str,
    title: str,
    location: str,
    extracted: ExtractedForm,
    llm_cfg: LLMVerifierConfig,
    profile: CandidateProfile | None = None,
    prep_context: str = "",
    breaker: FallbackCircuitBreaker | None = None,
) -> JobPrepResult:
    """Run Tier 3 reasoning gate + grounded answer drafting for a single extracted job."""
    # Short-circuit deterministically before spending any LLM tokens
    if extracted.status in ("blocked", "error"):
        return draft_job_prep_offline(company=company, title=title, extracted=extracted)
    if extracted.status == "no_questions" and not extracted.screening_fields and not extracted.mailto_links:
        return draft_job_prep_offline(company=company, title=title, extracted=extracted)

    mode, _ = resolve_verifier_mode(llm_cfg)
    if mode == "offline":
        return draft_job_prep_offline(company=company, title=title, extracted=extracted)

    prompt = _build_prep_prompt(
        company=company,
        title=title,
        location=location,
        extracted=extracted,
        profile=profile,
        prep_context=prep_context,
    )

    payload: _LLMPrepPayload | None = None
    use_backup = breaker is not None and breaker.is_tripped

    if mode == "openai" and not use_backup:
        try:
            payload = _draft_with_openai(prompt, llm_cfg)
            if breaker is not None:
                breaker.record_success()
        except Exception as exc:  # noqa: BLE001
            if breaker is not None:
                breaker.record_failure(f"prep_openai:{type(exc).__name__}")
            if llm_cfg.backup_provider == "openrouter" and os.getenv("OPENROUTER_API_KEY"):
                use_backup = True
            else:
                return draft_job_prep_offline(company=company, title=title, extracted=extracted)

    if payload is None and (mode == "openrouter" or use_backup):
        try:
            payload = _draft_with_openrouter(prompt, llm_cfg)
        except Exception:  # noqa: BLE001
            return draft_job_prep_offline(company=company, title=title, extracted=extracted)

    if payload is None:
        return draft_job_prep_offline(company=company, title=title, extracted=extracted)

    return JobPrepResult(
        company=company,
        title=title,
        url=extracted.url,
        platform=extracted.platform,
        action=payload.action,
        reason=payload.reason,
        outreach_target=payload.outreach_target,
        outreach_subject=payload.outreach_subject,
        outreach_body=payload.outreach_body,
        qa_answers=payload.qa_answers,
    )
