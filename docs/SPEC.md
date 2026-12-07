# Product Specification — RegektAI

## Core Pipeline
1. **Stage 1a (Crawl):** Concurrently crawl verified public ATS boards and curated feeds in `config/boards.yaml` (currently 190 sources across 11 connectors) filtered to UK cities (`London`, `Bristol`, `Cambridge`) and regional remote (`Remote`, `UK Remote`, `EMEA Remote`, `Europe Remote`, `United Kingdom Remote`).
2. **Stage 1b (Deterministic Rubric):** Score each unseen JD on a 100-point rubric (`Core Skills 55`, `Title Fit 20`, `Secondary Skills 15`, `Location 10`) and flag conservative regex KOs.
3. **Stage 2 (LLM Verification + Circuit Breaker):** Verify top unseen candidates (`max_llm_candidates_per_run`, sorted by score) with lead `openai/gpt-6-luna:low`, failing over via `FallbackCircuitBreaker` to `openrouter/meta/muse-ember:low` on rate-limit/5xx errors. Gate digest inclusion at `adjusted_score >= 70.0`.
4. **Stage 3 (Digest & Triage):** Send weekday morning digests (`Mon–Fri 07:30 Europe/London`, `daily_cap: 12`, `send_if_empty: false`) and fail-safe Gmail triage.

## Dashboard v1 (P0 Scope — Read-Only Single-Page Scroll)
- **Top Bar:** Brand wordmark, anchor pills (`Overview · Sources · Evaluation`), last-updated metadata, and currency switcher (**GBP £ default**, dropdown to **USD $**).
- **Overview:** Cost per 100 JDs (live FX-converted), JDs sourced (boards + connectors), average score of returned JDs (vs. gate threshold), and returned/screened summary.
- **Sources:** Distribution of returned/sourced jobs across the 3 verticals (`previous_job_parity`, `junior_ai`, `ai_startup`) and breakdown by ATS connector with progressive disclosure for company samples.
- **Evaluation:** Reductive 3-stage pipeline summary decoupled into pill tabs (`Rubric Weights`, `KO Rules`, `Model Evals`) backed by live scorer constants and benchmark telemetry.

## Bookmarked Backlog (P1 — Deferred)
- Filterable table of returned JDs with direct apply links.
- 14-run historical trend chart (avg score & volume over time).
- Live circuit-breaker and Gmail triage health indicator.
