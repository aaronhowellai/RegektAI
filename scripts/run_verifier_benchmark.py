#!/usr/bin/env python3
"""OpenRouter Pareto Frontier Benchmark Runner for RegektAI Backup Verifier Models.

Usage:
  # Live OpenRouter run (requires OPENROUTER_API_KEY in .env or environment):
  PYTHONPATH=src .venv/bin/python scripts/run_verifier_benchmark.py

  # Offline zero-cost pipeline smoke test:
  PYTHONPATH=src .venv/bin/python scripts/run_verifier_benchmark.py --dry-run
"""

from __future__ import annotations

import argparse
import json
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from regektai.config import load_dotenv_file
from regektai.profile import CandidateProfile, load_candidate_profile
from regektai.verifier import (
    SYSTEM_PROMPT,
    JDVerificationResult,
    JobCandidate,
    _build_user_prompt,
    verify_job_offline,
)

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
GATE_THRESHOLD = 70.0


@dataclass(frozen=True)
class BenchmarkModelSpec:
    label: str
    model_id: str
    family: str
    reasoning_effort: str
    input_usd_per_m: float
    output_usd_per_m: float


DEFAULT_MODELS: list[BenchmarkModelSpec] = [
    BenchmarkModelSpec("gpt-6-luna:low", "openai/gpt-6-luna", "GPT-6 Luna", "low", 0.10, 0.50),
    BenchmarkModelSpec("gpt-6-luna:medium", "openai/gpt-6-luna", "GPT-6 Luna", "medium", 0.10, 0.50),
    BenchmarkModelSpec("muse-ember:low", "meta/muse-ember", "Meta Muse Ember", "low", 0.10, 0.50),
    BenchmarkModelSpec("muse-ember:medium", "meta/muse-ember", "Meta Muse Ember", "medium", 0.10, 0.50),
    BenchmarkModelSpec("beam-1.0:low", "reflection/beam-1.0-501b-a23b", "Beam 1.0", "low", 0.30, 1.00),
    BenchmarkModelSpec("beam-1.0:medium", "reflection/beam-1.0-501b-a23b", "Beam 1.0", "medium", 0.30, 1.00),
]


def _strict_json_schema() -> dict[str, Any]:
    schema = JDVerificationResult.model_json_schema()
    schema["additionalProperties"] = False
    schema["required"] = list(schema.get("properties", {}).keys())
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "jd_verification_result",
            "strict": True,
            "schema": schema,
        },
    }


def _call_openrouter_once(
    client: Any,
    spec: BenchmarkModelSpec,
    cand: JobCandidate,
    profile: CandidateProfile,
    response_format: dict[str, Any],
) -> dict[str, Any]:
    t0 = time.monotonic()
    schema_ok = False
    error_msg = ""
    prompt_tokens = 0
    completion_tokens = 0
    reasoning_tokens = 0
    cost_usd = 0.0
    parsed: JDVerificationResult | None = None

    try:
        req_kwargs: dict[str, Any] = {
            "model": spec.model_id,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": _build_user_prompt(cand, profile)},
            ],
            "response_format": response_format,
            "extra_body": {
                "reasoning": {"effort": spec.reasoning_effort},
                "provider": {"require_parameters": True},
            },
        }
        # OpenAI reasoning models reject temperature alongside reasoning.effort on OpenRouter
        if not spec.model_id.startswith("openai/"):
            req_kwargs["temperature"] = 0.0
        resp = client.chat.completions.create(**req_kwargs)
        latency_s = time.monotonic() - t0
        usage = getattr(resp, "usage", None)
        if usage is not None:
            prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
            completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
            details = getattr(usage, "completion_tokens_details", None)
            if details is not None:
                reasoning_tokens = int(getattr(details, "reasoning_tokens", 0) or 0)
            extra = getattr(usage, "model_extra", None) or {}
            if extra.get("cost") is not None:
                cost_usd = float(extra["cost"])
            else:
                cost_usd = (
                    (prompt_tokens / 1_000_000.0) * spec.input_usd_per_m
                    + (completion_tokens / 1_000_000.0) * spec.output_usd_per_m
                )

        content = (resp.choices[0].message.content or "").strip()
        if content.startswith("```"):
            content = content.strip("`").removeprefix("json").strip()
        parsed = JDVerificationResult.model_validate_json(content)
        schema_ok = True
    except Exception as exc:  # noqa: BLE001
        latency_s = time.monotonic() - t0
        error_msg = f"{type(exc).__name__}: {exc}"
        parsed = verify_job_offline(cand)

    return {
        "schema_ok": schema_ok,
        "error": error_msg,
        "latency_s": round(latency_s, 3),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "reasoning_tokens": reasoning_tokens,
        "cost_usd": round(cost_usd, 6),
        "true_verdict": parsed.true_verdict,
        "adjusted_score": float(parsed.adjusted_score),
        "false_positive_kos": parsed.false_positive_kos,
        "hidden_kos": parsed.hidden_kos,
        "yoe_requirement_read": parsed.yoe_requirement_read,
        "confidence": float(parsed.confidence),
    }


def _call_dry_run_once(spec: BenchmarkModelSpec, cand: JobCandidate) -> dict[str, Any]:
    parsed = verify_job_offline(cand)
    est_in = 1450
    est_out = 450 if spec.reasoning_effort == "low" else 900
    cost_usd = (est_in / 1_000_000.0) * spec.input_usd_per_m + (est_out / 1_000_000.0) * spec.output_usd_per_m
    return {
        "schema_ok": True,
        "error": "",
        "latency_s": 0.05,
        "prompt_tokens": est_in,
        "completion_tokens": est_out,
        "reasoning_tokens": 250 if spec.reasoning_effort == "low" else 700,
        "cost_usd": round(cost_usd, 6),
        "true_verdict": parsed.true_verdict,
        "adjusted_score": float(parsed.adjusted_score),
        "false_positive_kos": parsed.false_positive_kos,
        "hidden_kos": parsed.hidden_kos,
        "yoe_requirement_read": parsed.yoe_requirement_read,
        "confidence": float(parsed.confidence),
    }


def _f1_at_threshold(df: pd.DataFrame, threshold: float) -> tuple[float, float, float]:
    pred = (df["true_verdict"] != "SKIP") & (df["adjusted_score"] >= threshold)
    gold = df["expected_pass"].astype(bool)
    tp = int((pred & gold).sum())
    fp = int((pred & ~gold).sum())
    fn = int((~pred & gold).sum())
    prec = tp / (tp + fp) if (tp + fp) else 0.0
    rec = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
    return f1, prec, rec


def compute_pareto_flags(summary_df: pd.DataFrame, x_col: str = "cost_per_100_usd", y_col: str = "composite_quality") -> list[bool]:
    """Mark rows that are Pareto-optimal (minimize x_col, maximize y_col)."""
    flags: list[bool] = []
    for idx, row in summary_df.iterrows():
        dominated = False
        for jdx, other in summary_df.iterrows():
            if idx == jdx:
                continue
            if (other[x_col] <= row[x_col] and other[y_col] >= row[y_col]) and (
                other[x_col] < row[x_col] or other[y_col] > row[y_col]
            ):
                dominated = True
                break
        flags.append(not dominated)
    return flags


def summarize_predictions(pred_df: pd.DataFrame, specs: list[BenchmarkModelSpec]) -> pd.DataFrame:
    spec_map = {s.label: s for s in specs}
    rows: list[dict[str, Any]] = []

    for model_label, grp in pred_df.groupby("model_label", sort=False):
        spec = spec_map[model_label]
        # Primary evaluation uses repeat_idx == 0 so every case has equal weight
        primary = grp[grp["repeat_idx"] == 0].copy()
        f1_70, prec_70, rec_70 = _f1_at_threshold(primary, GATE_THRESHOLD)

        # Hard-KO leak rate (lower is better; target 0%)
        hard_kos = primary[primary["is_hard_ko"]]
        hard_ko_leaks = int(((hard_kos["true_verdict"] != "SKIP") & (hard_kos["adjusted_score"] >= GATE_THRESHOLD)).sum())
        hard_ko_leak_rate = hard_ko_leaks / len(hard_kos) if len(hard_kos) else 0.0

        # FP-KO rescue rate (higher is better)
        fp_cases = primary[primary["bucket"] == "fp_regex_ko_rescue"]
        fp_rescued = int(((fp_cases["true_verdict"] != "SKIP") & (fp_cases["adjusted_score"] >= GATE_THRESHOLD)).sum())
        fp_rescue_rate = fp_rescued / len(fp_cases) if len(fp_cases) else 0.0

        # Score-band accuracy
        in_band = (primary["adjusted_score"] >= primary["score_min"]) & (primary["adjusted_score"] <= primary["score_max"])
        band_acc = float(in_band.mean()) if len(primary) else 0.0

        # Rank correlation against gold midpoint (Pearson on ranks == Spearman rho, no scipy needed)
        gold_mid = (primary["score_min"] + primary["score_max"]) / 2.0
        spearman_rho = float(primary["adjusted_score"].rank().corr(gold_mid.rank()))
        if math.isnan(spearman_rho):
            spearman_rho = 0.0

        # Borderline repeat flip rate (across repeats > 1)
        border = grp[grp["bucket"] == "borderline_ambiguous"].copy()
        border["pred_pass"] = (border["true_verdict"] != "SKIP") & (border["adjusted_score"] >= GATE_THRESHOLD)
        flips = border.groupby("case_id")["pred_pass"].nunique()
        border_flip_rate = float((flips > 1).mean()) if len(flips) else 0.0

        # Optimal threshold sweep (55..85)
        best_t, best_f1 = GATE_THRESHOLD, f1_70
        for t in range(55, 86):
            ft, _, _ = _f1_at_threshold(primary, float(t))
            if ft > best_f1:
                best_f1, best_t = ft, float(t)

        schema_rate = float(grp["schema_ok"].mean())
        cost_per_100 = float(grp["cost_usd"].mean() * 100.0)
        total_cost = float(grp["cost_usd"].sum())
        p50_lat = float(np.percentile(grp["latency_s"], 50))
        p95_lat = float(np.percentile(grp["latency_s"], 95))

        composite_quality = (
            0.40 * f1_70
            + 0.30 * (1.0 - hard_ko_leak_rate)
            + 0.15 * fp_rescue_rate
            + 0.10 * band_acc
            + 0.05 * schema_rate
        )

        rows.append(
            {
                "model_label": model_label,
                "model_id": spec.model_id,
                "family": spec.family,
                "reasoning_effort": spec.reasoning_effort,
                "calls": len(grp),
                "gate_f1_70": round(f1_70, 4),
                "precision_70": round(prec_70, 4),
                "recall_70": round(rec_70, 4),
                "hard_ko_leak_rate": round(hard_ko_leak_rate, 4),
                "fp_rescue_rate": round(fp_rescue_rate, 4),
                "band_accuracy": round(band_acc, 4),
                "spearman_rho": round(spearman_rho, 4),
                "borderline_flip_rate": round(border_flip_rate, 4),
                "schema_compliance": round(schema_rate, 4),
                "optimal_threshold": best_t,
                "optimal_f1": round(best_f1, 4),
                "cost_per_100_usd": round(cost_per_100, 4),
                "total_run_cost_usd": round(total_cost, 4),
                "p50_latency_s": round(p50_lat, 2),
                "p95_latency_s": round(p95_lat, 2),
                "composite_quality": round(composite_quality, 4),
            }
        )

    sdf = pd.DataFrame(rows)
    if not sdf.empty:
        sdf["pareto_cost"] = compute_pareto_flags(sdf, "cost_per_100_usd", "composite_quality")
        sdf["pareto_latency"] = compute_pareto_flags(sdf, "p95_latency_s", "composite_quality")
    return sdf


def main() -> int:
    parser = argparse.ArgumentParser(description="Run OpenRouter Pareto benchmark for RegektAI backup verifier models.")
    parser.add_argument("--dataset", default="data/benchmarks/verifier_eval_v2.jsonl")
    parser.add_argument("--profile", default="config/candidate_profile.example.yaml")
    parser.add_argument("--out-dir", default="output/benchmarks")
    parser.add_argument("--models", nargs="*", help="Optional subset of model labels (e.g. gpt-6-luna:low muse-ember:low)")
    parser.add_argument("--max-workers", type=int, default=6)
    parser.add_argument("--merge", action="store_true", help="Replace only selected models in existing latest_predictions.jsonl")
    parser.add_argument("--dry-run", action="store_true", help="Offline heuristic smoke run (no API calls)")
    args = parser.parse_args()

    load_dotenv_file()
    specs = [s for s in DEFAULT_MODELS if not args.models or s.label in args.models]
    if not specs:
        raise SystemExit("No matching model specs selected.")

    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not args.dry_run and not api_key:
        raise SystemExit(
            "OPENROUTER_API_KEY is not set. Add OPENROUTER_API_KEY=... to .env or pass --dry-run for an offline smoke test."
        )

    profile = load_candidate_profile(args.profile)
    cases = [json.loads(line) for line in Path(args.dataset).read_text(encoding="utf-8").splitlines() if line.strip()]

    client = None
    response_format = _strict_json_schema()
    if not args.dry_run:
        from openai import OpenAI

        client = OpenAI(
            base_url=OPENROUTER_BASE_URL,
            api_key=api_key,
            default_headers={"HTTP-Referer": "https://github.com/RegektAI", "X-Title": "RegektAI-Pareto-Benchmark"},
        )

    tasks: list[tuple[BenchmarkModelSpec, dict[str, Any], int]] = []
    for spec in specs:
        for case in cases:
            for r_idx in range(int(case.get("repeats", 1))):
                tasks.append((spec, case, r_idx))

    print(f"Running {len(tasks)} evaluations across {len(specs)} model configs (dry_run={args.dry_run})...")
    t_start = time.monotonic()
    records: list[dict[str, Any]] = []

    def _run_one(item: tuple[BenchmarkModelSpec, dict[str, Any], int]) -> dict[str, Any]:
        spec, case, r_idx = item
        cand = JobCandidate.model_validate(case["candidate"])
        res = _call_dry_run_once(spec, cand) if args.dry_run else _call_openrouter_once(client, spec, cand, profile, response_format)
        return {
            "model_label": spec.label,
            "model_id": spec.model_id,
            "family": spec.family,
            "reasoning_effort": spec.reasoning_effort,
            "case_id": case["case_id"],
            "bucket": case["bucket"],
            "repeat_idx": r_idx,
            "expected_pass": case["expected_pass"],
            "score_min": case["score_band"][0],
            "score_max": case["score_band"][1],
            "is_hard_ko": case["is_hard_ko"],
            "expected_fp_ko": case["expected_fp_ko"],
            "regex_effective_score": cand.effective_score,
            **res,
        }

    with ThreadPoolExecutor(max_workers=1 if args.dry_run else args.max_workers) as pool:
        futs = [pool.submit(_run_one, t) for t in tasks]
        done = 0
        for fut in as_completed(futs):
            records.append(fut.result())
            done += 1
            if done % 50 == 0 or done == len(tasks):
                print(f"  Progress: {done}/{len(tasks)} ({time.monotonic() - t_start:.1f}s)")

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    pred_path = out_dir / "latest_predictions.jsonl"
    selected_labels = {s.label for s in specs}
    if args.merge and pred_path.exists():
        kept = [
            json.loads(line)
            for line in pred_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        kept = [r for r in kept if r.get("model_label") not in selected_labels]
        records = kept + records
        all_specs = DEFAULT_MODELS
    else:
        all_specs = specs

    pred_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")

    pred_df = pd.DataFrame(records)
    summary_df = summarize_predictions(pred_df, all_specs)
    summary_path = out_dir / "latest_summary.json"
    summary_path.write_text(summary_df.to_json(orient="records", indent=2), encoding="utf-8")

    print("\n=== BENCHMARK SUMMARY ===")
    cols = [
        "model_label",
        "composite_quality",
        "gate_f1_70",
        "hard_ko_leak_rate",
        "fp_rescue_rate",
        "band_accuracy",
        "schema_compliance",
        "optimal_threshold",
        "cost_per_100_usd",
        "p95_latency_s",
        "pareto_cost",
    ]
    print(summary_df[cols].to_string(index=False))
    print(f"\nSaved predictions -> {pred_path}")
    print(f"Saved summary     -> {summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
