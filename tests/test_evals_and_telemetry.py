"""Tests for versioned prompt registry, structured JSON telemetry, and SDLC golden-set eval gate."""

from __future__ import annotations

import json

from regektai.evaluator import run_golden_eval
from regektai.prompts import load_prompt
from regektai.telemetry import StageTimer, format_event


def test_versioned_prompt_registry_loads_with_sha256_tags() -> None:
    v_prompt = load_prompt("verifier_v1")
    p_prompt = load_prompt("prep_v1")

    assert v_prompt.name == "verifier"
    assert v_prompt.version == "1.1.0"
    assert len(v_prompt.sha256_short) == 10
    assert v_prompt.tag.startswith("verifier@1.1.0#")
    assert "FALSE-POSITIVE KOs" in v_prompt.system_prompt
    assert "UNTRUSTED DATA SECURITY RULE" in v_prompt.system_prompt
    assert "<untrusted_jd>" in v_prompt.system_prompt

    assert p_prompt.name == "prep"
    assert p_prompt.version == "1.1.0"
    assert len(p_prompt.sha256_short) == 10
    assert p_prompt.tag.startswith("prep@1.1.0#")
    assert "HARD DEFENSIBILITY RULES" in p_prompt.system_prompt
    assert "UNTRUSTED DATA SECURITY RULE" in p_prompt.system_prompt
    assert "<untrusted_jd>" in p_prompt.system_prompt


def test_structured_telemetry_json_and_text_formatting() -> None:
    timer = StageTimer()
    json_line = format_event(
        "stage_2b",
        "Verified batch",
        severity="info",
        json_mode=True,
        matches=5,
        duration_ms=timer.elapsed_ms(),
    )
    parsed = json.loads(json_line)
    assert parsed["severity"] == "INFO"
    assert parsed["stage"] == "stage_2b"
    assert parsed["matches"] == 5
    assert "timestamp" in parsed

    text_line = format_event("stage_2b", "Verified batch", json_mode=False, matches=5)
    assert "[stage_2b] Verified batch" in text_line
    assert "matches=5" in text_line


def test_golden_set_offline_eval_regression_gate() -> None:
    report = run_golden_eval(golden_path="evals/golden_set.json", live=False)
    assert report.total_cases == 22
    assert report.passed_cases == 22
    assert report.ko_leak_rate == 0.0, f"Hard KO leaked: {[o.id for o in report.outcomes if not o.passed]}"
    assert report.recall >= 0.85, f"Recall regression ({report.recall}): {[o.id for o in report.outcomes if not o.passed]}"
    assert report.precision == 1.0
