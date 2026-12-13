"""SDLC Golden-Set Evaluation Harness for RegektAI (offline CI gate + optional live LLM A/B mode)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from regektai.config import LLMVerifierConfig
from regektai.profile import CandidateProfile
from regektai.scorer import RawATSJob, is_excluded_title, score_raw_job
from regektai.verifier import (
    VERIFIER_PROMPT_TEMPLATE,
    FallbackCircuitBreaker,
    verify_job_with_fallback,
)


class GoldenCase(BaseModel):
    id: str
    bucket: Literal["true_positive", "false_positive_ko_rescue", "hard_ko"]
    expected: Literal["APPLY", "SKIP"]
    company: str
    title: str
    location: str
    vertical: str = "ai_startup"
    jd_text: str


class EvalCaseOutcome(BaseModel):
    id: str
    bucket: str
    expected: str
    predicted: str
    passed: bool
    raw_score: float
    effective_score: float
    adjusted_score: float
    verdict: str
    regex_ko_flags: str


class EvalReport(BaseModel):
    mode: str
    prompt_tag: str
    total_cases: int
    passed_cases: int
    accuracy: float
    precision: float
    recall: float
    f1: float
    ko_leak_rate: float
    ko_leaks: int
    total_hard_kos: int
    outcomes: list[EvalCaseOutcome]


def load_golden_set(path: str | Path = "evals/golden_set.json") -> list[GoldenCase]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return [GoldenCase.model_validate(item) for item in raw]


def run_golden_eval(
    *,
    golden_path: str | Path = "evals/golden_set.json",
    profile: CandidateProfile | None = None,
    llm_cfg: LLMVerifierConfig | None = None,
    min_score_threshold: float = 65.0,
    live: bool = False,
) -> EvalReport:
    """Evaluate Stage 2a + Stage 2b against the fixed golden set and compute precision/recall/KO-leak."""
    cases = load_golden_set(golden_path)
    prof = profile or CandidateProfile(
        has_cs_degree=False,
        has_security_clearance=False,
        max_yoe_required=3,
        allowed_locations=[
            "london",
            "bristol",
            "cambridge",
            "uk",
            "united kingdom",
            "remote",
            "uk remote",
            "emea remote",
            "europe remote",
            "united kingdom remote",
        ],
    )
    cfg = llm_cfg.model_copy() if llm_cfg is not None else LLMVerifierConfig(provider="offline")
    if not live:
        cfg.provider = "offline"
        cfg.backup_provider = "none"
    breaker = FallbackCircuitBreaker(threshold=cfg.backup_circuit_breaker_threshold)

    tp = fp = fn = tn = 0
    ko_leaks = 0
    total_hard_kos = 0
    outcomes: list[EvalCaseOutcome] = []

    for case in cases:
        if case.bucket == "hard_ko":
            total_hard_kos += 1
        raw_job = RawATSJob(
            company=case.company,
            title=case.title,
            location=case.location,
            url=f"https://eval.local/{case.id}",
            vertical=case.vertical,
            jd_text=case.jd_text,
            ats_source="eval",
        )

        if is_excluded_title(case.title, prof):
            predicted = "SKIP"
            raw_score = 0.0
            eff_score = 0.0
            adj_score = 0.0
            verdict = "SKIP"
            ko_flags = "Excluded Title"
        else:
            cand = score_raw_job(raw_job, prof)
            raw_score = cand.raw_score
            eff_score = cand.effective_score
            ko_flags = cand.regex_ko_flags
            ver, _used = verify_job_with_fallback(
                cand,
                cfg,
                profile=prof,
                breaker=breaker,
                min_score_threshold=min_score_threshold,
            )
            adj_score = ver.adjusted_score
            verdict = ver.true_verdict
            predicted = "APPLY" if (verdict != "SKIP" and adj_score >= min_score_threshold) else "SKIP"

        if case.expected == "APPLY" and predicted == "APPLY":
            tp += 1
        elif case.expected == "SKIP" and predicted == "APPLY":
            fp += 1
            if case.bucket == "hard_ko":
                ko_leaks += 1
        elif case.expected == "APPLY" and predicted == "SKIP":
            fn += 1
        else:
            tn += 1

        outcomes.append(
            EvalCaseOutcome(
                id=case.id,
                bucket=case.bucket,
                expected=case.expected,
                predicted=predicted,
                passed=(predicted == case.expected),
                raw_score=raw_score,
                effective_score=eff_score,
                adjusted_score=adj_score,
                verdict=verdict,
                regex_ko_flags=ko_flags,
            )
        )

    total = len(cases)
    passed = tp + tn
    precision = round(tp / (tp + fp), 4) if (tp + fp) > 0 else 1.0
    recall = round(tp / (tp + fn), 4) if (tp + fn) > 0 else 1.0
    f1 = round(2 * precision * recall / (precision + recall), 4) if (precision + recall) > 0 else 0.0
    accuracy = round(passed / total, 4) if total > 0 else 1.0
    ko_leak_rate = round(ko_leaks / total_hard_kos, 4) if total_hard_kos > 0 else 0.0

    return EvalReport(
        mode="live" if live else "offline",
        prompt_tag=VERIFIER_PROMPT_TEMPLATE.tag,
        total_cases=total,
        passed_cases=passed,
        accuracy=accuracy,
        precision=precision,
        recall=recall,
        f1=f1,
        ko_leak_rate=ko_leak_rate,
        ko_leaks=ko_leaks,
        total_hard_kos=total_hard_kos,
        outcomes=outcomes,
    )
