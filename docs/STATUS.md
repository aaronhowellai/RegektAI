# Project Status

## Live Production (GCP `europe-west2`)
- **Cloud Run Job (`regektai-job`):** **4,870 verified zero-404 UK/EMEA-Remote sources across 24 connectors** (`ashby`, `greenhouse`, `lever` US/EU, `workable`, `pinpoint`, `smartrecruiters`, `teamtailor`, `recruitee`, `personio`, `rippling`, `bamboohr`, `workday`, `breezy`, `gem`, `polymer`, `google_careers`, `amazon_jobs`, `apple_jobs`, `netflix_jobs`, `sitemap_careers`, `hn_hiring`, `remotive`, `web_search_direct`, `google_jobs`), running on `2 CPU / 2Gi RAM` (`--task-timeout=3600s`, `--max-retries=0`, `max_workers=64`, `max_llm_candidates_per_run=500`, ~7.5m full crawl) with Stage 3 application prep enabled, inline CID brand avatar in Gmail digests, ATS platform accessibility badges, Gateway tagging, and strictly read-only Stage 0 Gmail applied-company sync (`modify_gmail=false`, `gmail_writes=0`).
- **4-Tier Freshness Streaming & Intraday Cadence:**
  - `regektai-daily-uk` (`30 7 * * *`, `Europe/London`): daily morning digest run.
  - `regektai-intraday-flash` (`30 1,5,9,11,13,15,17,19,21,23 * * *`, `Europe/London`): 2-hourly intraday sweeps streaming `<24h` Flash hits immediately to Gmail + Official Meta WhatsApp Cloud API (outside `02:00-04:00` UK quiet hours, with automatic template-to-text fallback and individual boolean toggles in `StreamingConfig`).
  - `regektai-overflow-drain` (`45 9-23 * * *`, `Europe/London`): drains `regektai_overflow_queue` via `regektai-drain-job` (max 10 roles/email, zero minimum, `>= 2.0h` spacing with 5m grace, bypassed for `<24h` Flash roles).
- **Interactive WhatsApp Webhook (`regektai-whatsapp-webhook`):** Scale-to-zero Cloud Run Service (`min-instances=0`, `256Mi RAM`) handling sender-allowlisted `STOP`, `START`, `SLEEP` (default 12h), and `SLEEP <hours>` (`1-168`) replies with Firestore persistence (`regektai_meta/whatsapp_prefs`) and instant 1-line acknowledgements.
- **Verifier:** Primary `openai/gpt-6-luna:low` (`$0.020/100 JDs`) with `FallbackCircuitBreaker(threshold=2)` to OpenRouter `meta/muse-ember:low` (`$0.034/100 JDs`, Secret Manager `regektai-openrouter-api-key`). See `docs/adr/001-backup-llm-fallback-and-pareto-eval.md`.
- **Tests:** `168` stubbed `pytest` tests (`tests/conftest.py` globally blocks live WhatsApp HTTP calls) + `22/22` CI golden-set evals + dashboard `vitest`/`tsc`/`vite build`.

## Dashboard (v1 P0 — Complete)
- Read-only FastAPI endpoint (`src/regektai/dashboard_api.py` -> `GET /api/metrics`) serving dynamic config, live ECB FX (`USD->GBP`), board/connector counts, vertical distribution, scorer rubric constants, and Pareto benchmark telemetry.
- OpenAI-styled single-page scroll React + Vite + TypeScript app (`dashboard/`) verified with `tsc --noEmit`, `vitest`, `vite build`, and Playwright visual inspection (`docs/screenshots/dashboard_v1.png`).
- **Bookmarked P1:** Filterable returned-JD table, 14-run historical trend chart, circuit-breaker/Gmail triage status pill.
