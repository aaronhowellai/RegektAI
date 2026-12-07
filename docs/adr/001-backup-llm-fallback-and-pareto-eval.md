# ADR-001: Backup LLM Verifier Selection & Circuit-Breaker Failover

**Date:** 2026-12-07  
**Status:** Accepted

## Context
With RegektAI expanded to 190 verified UK/EMEA-Remote job sources and a `>= 70.0` gating threshold, a primary OpenAI rate-limit (`429`) or transient outage would previously force Stage 2 verification all the way down to the regex offline heuristic (`verify_job_offline`), which leaks 50% of hidden Hard KOs on our adversarial benchmark.

## Benchmark Design
We built a PII-free stratified 50-JD benchmark ([verifier_eval_v2.jsonl](../../data/benchmarks/verifier_eval_v2.jsonl)) with 70 calls per model config (3× repeats on 10 borderline cases) across 5 failure-mode buckets (`clean_strong_match`, `fp_regex_ko_rescue`, `hidden_yoe_seniority_ko`, `hidden_gate_ko`, `borderline_ambiguous`), evaluated via OpenRouter ([run_verifier_benchmark.py](../../scripts/run_verifier_benchmark.py)) and visualized in [pareto_frontier_backup_models.ipynb](../../notebooks/pareto_frontier_backup_models.ipynb).

### Live 6-Model Head-to-Head Results

| Model Config | Composite | Gate F1 @70 | Hard-KO Leak | Band Acc | Spearman $\rho$ | Borderline Flip | Schema OK | Cost / 100 JDs | P50 / P95 Lat | Pareto |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---:|
| **`muse-ember:low`** | **0.9720** | **1.000** | **0.0%** | **72%** | 0.789 | 10% | **100%** | $0.0343 | **1.90s** / 3.80s | **Yes** |
| **`gpt-6-luna:low`** | 0.9660 | **1.000** | **0.0%** | 66% | **0.827** | **0%** | **100%** | **$0.0202** | 3.04s / **3.61s** | **Yes** |
| `gpt-6-luna:medium` | 0.9640 | 1.000 | 0.0% | 64% | 0.794 | 10% | 100% | $0.0232 | 2.97s / 4.82s | No |
| `muse-ember:medium` | 0.9585 | 0.981 | 0.0% | 66% | 0.790 | 20% | 100% | $0.0582 | 2.27s / 5.72s | No |
| `beam-1.0:low` | 0.9013 | 0.902 | 5.6% | 60% | 0.790 | 40% | 94% | $0.9272 | 1.84s / 63.32s | No |
| `beam-1.0:medium` | 0.7065 | 0.784 | 22.2% | 48% | 0.594 | 0% | 43% | $1.0886 | 0.72s / 140.86s | No |

## Decision
1. **Primary (Lead) Verifier:** `openai/gpt-6-luna` with `reasoning_effort="low"` (downgraded from `medium`, which was strictly Pareto-dominated). Cheapest (`$0.020/100 JDs`), `0%` borderline flip rate, highest rank correlation (`0.827`), `1.000` F1 @ 70.0, `0%` Hard-KO leak.
2. **Backup Verifier:** `meta/muse-ember` with `reasoning_effort="low"` routed via **OpenRouter** (`OPENROUTER_API_KEY` stored in GCP Secret Manager as `regektai-openrouter-api-key`) for an independent quota/billing bucket. Ties on `1.000` F1 / `0%` Hard-KO leak / `100%` schema compliance at `70.0` (no threshold offset required), at `$0.034/100 JDs` (~$0.08–$0.38/month).
3. **Per-Run Circuit Breaker:** `FallbackCircuitBreaker(threshold=2)` in [verifier.py](../../src/regektai/verifier.py). Any primary failure falls back immediately to `meta/muse-ember:low` for that JD; after 2 consecutive primary failures, the breaker trips and routes all remaining JDs in the run straight to OpenRouter without wasting retries. Stage 2b (`audit_job_with_agent`) only runs when primary OpenAI is active and degrades gracefully on error.
