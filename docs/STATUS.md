# Project Status

## Live Production (GCP `europe-west2`)
- **Cloud Run Job (`regektai-job`):** 1,515 verified zero-404 UK/EMEA-Remote sources across 20 connectors (`ashby`, `greenhouse`, `lever` US/EU, `workable`, `pinpoint`, `smartrecruiters`, `teamtailor`, `recruitee`, `personio`, `rippling`, `bamboohr`, `google_careers`, `amazon_jobs`, `apple_jobs`, `netflix_jobs`, `sitemap_careers`, `hn_hiring`, `remotive`, `web_search_direct`, `google_jobs`), running daily at 07:30 UK (`regektai-daily-uk`, `30 7 * * *`) on 2 CPU / 2Gi RAM (`--max-retries=0`, `max_workers=64`, `max_llm_candidates_per_run=500`) with Stage 3 application prep opt-in (`REGEKTAI_ENABLE_APPLICATION_PREP=false` by default; set `ENABLE_APPLICATION_PREP=true` in `deploy/gcp_deploy.sh` to enable).
- **Overflow Drain (`regektai-drain-job` + `regektai-overflow-drain`):** Max 10 roles per email, zero minimum batch size, `>= 2.0h` spacing (with 5-minute grace window) via Firestore `regektai_overflow_queue`, drained hourly at `:45` from `09:45` to `23:45` UK (`45 9-23 * * *`, clean `00:00-08:59` blackout).
- **Verifier:** Primary `openai/gpt-6-luna:low` (`$0.020/100 JDs`) with `FallbackCircuitBreaker(threshold=2)` to OpenRouter `meta/muse-ember:low` (`$0.034/100 JDs`, Secret Manager `regektai-openrouter-api-key`). See `docs/adr/001-backup-llm-fallback-and-pareto-eval.md`.
- **Alert Cadence:** `30 7 * * *` (`Europe/London`), `min_score_threshold: 70.0`, `daily_cap: 12`, `send_if_empty: true`, `max_llm_candidates_per_run: 500`.

## Dashboard (v1 P0 — Complete)
- Read-only FastAPI endpoint (`src/regektai/dashboard_api.py` -> `GET /api/metrics`) serving dynamic config, live ECB FX (`USD->GBP`), board/connector counts, vertical distribution, scorer rubric constants, and Pareto benchmark telemetry.
- OpenAI-styled single-page scroll React + Vite + TypeScript app (`dashboard/`) verified with `tsc --noEmit`, `vitest`, `vite build`, and Playwright visual inspection (`docs/screenshots/dashboard_v1.png`).
- **Bookmarked P1:** Filterable returned-JD table, 14-run historical trend chart, circuit-breaker/Gmail triage status pill.
