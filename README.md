# RegektAI

[![Live Telemetry Dashboard](https://img.shields.io/badge/Live_Telemetry_Dashboard-regekt.mazago.io-111111?logo=googlecloud&logoColor=white)](https://regekt.mazago.io)

**Status: Live in Production on Google Cloud (`europe-west2`)**, running autonomously **daily at 07:30 UK** plus **intraday Flash sweeps every 2 hours** (`regektai-intraday-flash`, ~7.5m live crawl across **4,870 sources and 24 connectors**, ~£0.016 per 100 jobs screened, ~£1.38/mo net GCP + OpenAI compute).

Autonomous UK and EMEA-Remote job-search intelligence platform: **4,870 verified sources across 24 ATS, enterprise, self-hosted FAANG+, startup sitemap, and search connectors** (`Ashby`, `Greenhouse`, `Lever` US/EU, `Workable`, `Pinpoint`, `SmartRecruiters`, `Teamtailor`, `Recruitee`, `Personio`, `Rippling`, `BambooHR`, `Workday`, `Breezy HR`, `Gem`, `Polymer`, `Google & DeepMind`, `Amazon`, `Apple`, `Netflix`, `Sitemap Careers`, `HN Who is Hiring`, `Remotive`, `Brave/Serper Direct`, `SerpApi Google Jobs` 2-hop), deterministic weighted rubric scoring (`0-100`, gate `>= 70.0`), a Pareto-benchmarked **OpenAI Responses API (`gpt-6-luna:low`)** lead verifier with automatic **OpenRouter (`meta/muse-ember:low`) circuit-breaker failover**, **4-tier freshness streaming** (`<24h` Flash spacing bypass with `02:00-04:00` UK quiet hours and `send_empty_on_intraday: false`, `24-48h` Priority, `48-72h` Closing, `>72h` Normal, all individually toggleable), **Official Meta WhatsApp Cloud API** link-free compact `<24h` Flash inbox pings (`*x new role(s)* just landed in your Gmail inbox`) paired with a **scale-to-zero interactive webhook service** (`regektai-whatsapp-webhook` handling `STOP`, `START`, `SLEEP`, and `SLEEP <hours>` commands), **Stage 3 zero-Chrome GraphQL/REST/HTTP application form extraction & consolidated Google Doc prep with automatic Best-Fit CV + local `PATH` recommendations**, **spaced overflow email batching** (max 10 roles/email, zero minimum, `>= 2h` spacing via Firestore queue + `regektai-drain-job`), **strictly read-only Stage 0 Gmail applied-company sync** (`gmail_writes=0`), **Cloud Firestore** deduplication, **responsive Apple-style HTML email digests** (Light & Dark Mode, inline CID brand avatar, ATS platform & Gateway badges), and a **read-only React + TypeScript telemetry dashboard** backed by FastAPI.

## Telemetry Dashboard

A read-only React + TypeScript telemetry dashboard (`dashboard/`) served over a FastAPI backend (`src/regektai/dashboard_api.py`) — **live at [regekt.mazago.io](https://regekt.mazago.io)** — that surfaces live Cloud Firestore (`regektai_seen_jobs`) pipeline economics, source coverage across 4,870 boards, deterministic rubric weights, single-source prompt policy rules, and 6-model Pareto evaluation results with zero hardcoded UI metrics.

### Overview & Source Coverage
Live KPI cards (cost per 100 jobs with live ECB `USD -> GBP` FX conversion and currency switcher, sources monitored, average score, and screening pass rate), breakdown across the three target verticals (`Previous-Job-Parity`, `Early-Career UK`, `AI-Native Startups`), and distribution across all ATS and feed connectors with an expandable `View companies` drawer.

![RegektAI Telemetry Dashboard Overview and Sources](docs/screenshots/dashboard_overview_sources.png)

### Scoring Pipeline & Deterministic Rubric Weights
Three-stage pipeline summary (`Stage 1a: Crawl & Location Gate`, `Stage 1b: Deterministic Rubric`, `Stage 2: LLM Audit & Failover`) paired with interactive `Rubric Weights`, `KO Rules`, and `Model Evals` tabs dynamically hydrated from `scorer.py` and benchmark artifacts.

![RegektAI Telemetry Dashboard Evaluation Pipeline and Rubric Weights](docs/screenshots/dashboard_evaluation_rubric.png)

### KO Rules & False-Positive Rescues
Side-by-side breakdown of Stage 2 LLM false-positive rescues (OR-list languages, optional/desirable gates, CS fundamentals, sponsored clearance, non-candidate tenure) versus hard knock-out gates with exact regex penalties and `<= 40` LLM caps.

![RegektAI Telemetry Dashboard KO Rules and False-Positive Rescues](docs/screenshots/dashboard_ko_rules.png)

### Dashboard Tech Stack & Features
- **Frontend:** React 19, Vite, TypeScript (strict), pure `Inter` typography with `tabular-nums`, monochrome hairline console design system (`docs/DESIGN.md`), Vitest + React Testing Library, and Playwright visual verification.
- **Backend API:** FastAPI (`GET /api/metrics`, `GET /api/health`) reading thresholds, rubric weights, KO penalties, board counts, and model benchmark summaries dynamically from Python config/code/JSON artifacts (zero hardcoded frontend numbers).
- **Live FX & Cost Transparency:** Real-time `USD -> GBP` conversion via `frankfurter.app` (cached 6h with `REGEKTAI_FX_USD_GBP` override) and instant GBP/USD currency switcher in the top bar.
- **Progressive Disclosure:** Clean single-page scroll (`Overview`, `Sources`, `Evaluation`) with expandable company chips (`View companies` / `Hide companies`) and tabbed scoring/benchmark views to keep dense telemetry scannable.

## Live Production Email Digest & Meta WhatsApp Cloud API Alerts

Real digest delivered directly to inbox from `regektai-job` in `europe-west2`, paired with a live `<24h` Flash push alert via the **Official Meta WhatsApp Cloud API**:

- **WhatsApp Cloud API Message Design:** Intentionally designed as a **link-free, compact bold inbox ping** (`*x new role(s)* just landed in your Gmail inbox. Check it to review and apply.`) using a Meta-approved Utility template (`regektai_inbox_alert`) with automatic free-form text fallback inside the 24h customer-service window. Keeping URLs out of WhatsApp eliminates Meta marketing reclassification risk and preserves fast mobile scan-and-triage while Gmail carries the full Apple-style HTML digest, apply links, and Stage 3 prep doc. Interactive `STOP`, `START`, `SLEEP`, and `SLEEP <hours>` replies route to the scale-to-zero `regektai-whatsapp-webhook` Cloud Run service and persist state in Firestore (`regektai_meta/whatsapp_prefs`).

| Top of Digest (Gmail Dark Mode) | Matched Roles & Dark Footer | Live Meta WhatsApp Cloud API Flash Ping |
|---|---|---|
| <img src="docs/screenshots/email_digest_mobile_top.jpg" alt="RegektAI live production email digest top in mobile Gmail Dark Mode" width="260" /> | <img src="docs/screenshots/email_digest_mobile_bottom.jpg" alt="RegektAI live production email digest bottom in mobile Gmail Dark Mode" width="260" /> | <img src="docs/screenshots/whatsapp_flash_mobile.jpg" alt="RegektAI live Meta WhatsApp Cloud API Flash alert paired with Gmail notification" width="260" /> |

## Architecture, Evals & Model Benchmarking

- **Core Architecture:** [ADR-000](docs/adr/000-autonomous-job-hunter-architecture.md) covers the multi-stage pipeline, fail-safe Gmail triage invariants, Firestore deduplication, and PII hygiene rules.
- **Backup LLM Failover & Pareto Frontier:** [ADR-001](docs/adr/001-backup-llm-fallback-and-pareto-eval.md) and [pareto_frontier_backup_models.ipynb](notebooks/pareto_frontier_backup_models.ipynb) document the 6-model stratified 50-job benchmark (70 calls/model with 3x repeat runs on 10 borderline jobs) comparing `gpt-6-luna`, `meta/muse-ember`, and `reflection/beam-1.0` at `low` and `medium` reasoning effort. Only `gpt-6-luna:low` (`0.966` composite, `$0.0202`/100 jobs, 0% KO leak, 0% flip rate) and `muse-ember:low` (`0.972` composite, `$0.0343`/100 jobs) sit on the Pareto frontier.
- **SDLC Golden-Set Evals, Versioned Prompts & CI:** Every push and PR runs SHA-pinned, least-privilege GitHub Actions CI (`.github/workflows/ci.yml`) executing `pytest` (171 stubbed unit, security, overflow, streaming, WhatsApp command, and config-drift tests, with `tests/conftest.py` globally blocking live WhatsApp HTTP calls), `regekt eval` against a 22-case golden dataset (`evals/golden_set.json`, currently `22/22`, `accuracy=1.0`, `ko_leak_rate=0.0`, including 2 adversarial prompt-injection `hard_ko` fixtures), and the React/TypeScript `typecheck + vitest + build` pipeline. LLM prompts live in a versioned YAML registry (`v1.1.0`, `<untrusted_jd>` framing + deterministic post-LLM clamps), and runs emit bounded-cardinality structured JSON telemetry (`src/regektai/telemetry.py`). On its first run, `regekt eval` caught a silent regression where `"staff "` in title exclusions was falsely dropping frontier-lab `"Member of Technical Staff"` roles.
- **Source-Quality & 2-Hop URL Gates:** Stage 1c (`src/regektai/google_jobs.py`) enforces a hard Tier 1/2 source gate across ~25+ official ATS domains and verified direct company pages, following redirects with DNS-pinned SSRF/host checks (blocking nested job-board aggregators) and running live HTTP + HTML soft-404 verification (`verify_live_job_url`) before roles reach LLM scoring.
- **Scale-Up, Freshness Ranking, Streaming & Hardening ADRs:** [ADR-003](docs/adr/003-multi-source-discovery-and-519-board-scaleup.md), [ADR-004](docs/adr/004-overflow-email-batching-and-spacing.md), and [ADR-005](docs/adr/005-architecture-scale-hardening-and-freshness-ranking.md) document the multi-wave expansion to 4,870 verified sources across 24 connectors (including Workday, Breezy HR, Gem, and Polymer), durable SQLite/Firestore-parity `regektai_overflow_queue` (`45 9-23 * * *` + 5m grace), immutable `posted_at` + exponential `surface_score` freshness ranking, 4-tier freshness streaming + Meta WhatsApp Cloud API (`STOP`/`START`/`SLEEP` webhook), shared pooled `HttpTransport` (Keep-Alive, per-host `BoundedSemaphore` bulkheads + half-open breaker, SSRF/secret-redaction guards), Firestore `db.get_all()` + `WriteBatch` reads/writes, and 66-book literature-grounded architectural trade-offs.

### Logical Architecture vs. Production GCP Deployment
| RegektAI Job Intelligence & Streaming Pipeline | Dockerised RegektAI Pipeline on GCP |
|---|---|
| ![RegektAI Job Intelligence & Streaming Pipeline](docs/diagrams/system_design_01_current_built.png) | ![Dockerised RegektAI Pipeline on GCP](docs/diagrams/system_design_02_target_gcp.png) |

## Concurrency & Serverless Compute Architecture

- **Multithreaded I/O Concurrency (`ThreadPoolExecutor`):** Because RegektAI's workload is overwhelmingly network I/O (HTTP calls to ATS APIs, LLM endpoints, Firestore, Gmail, and Drive, all of which release Python's GIL while waiting on sockets), the pipeline uses bounded `ThreadPoolExecutor` pools across 6 concurrent stages:
  - Stage 1 ATS & feed crawl (`64` workers via `as_completed`)
  - Stage 1b Brave direct-company HTML verification (`8` workers)
  - Stage 1c Google Jobs 2-hop URL resolution & live soft-404 verification (`8` workers)
  - Stage 2b OpenAI/OpenRouter LLM verification (parallel pool behind a circuit breaker)
  - Stage 3 application form extraction & prep doc drafting (`6` workers, rank-order preserved)
  - `asyncio` and `ProcessPoolExecutor` are intentionally avoided: official GCP/Google API SDKs and the shared pooled synchronous `httpx.Client` (`HttpTransport`, `max_connections=96 / max_keepalive_connections=64`) release Python's GIL during network socket I/O, and Stage 2a regex scoring takes under 50ms total, so multithreading gives full I/O parallelism without async ecosystem glue or multiprocessing IPC overhead. Rate-limited pagination (Brave's 1 req/sec limit) and final batched Firestore/Gmail/Drive writes remain deliberately sequential to keep state transitions race-free.
- **Serverless Compute (GCP Cloud Run Jobs & Webhook Service):** Chosen instead of always-on VMs because Cloud Run runs custom Docker containers on demand as managed, automated, scalable serverless compute:
  - `regektai-job` & `regektai-drain-job`: Scale up to `2 vCPU / 2Gi RAM` (`--task-timeout=3600s`) to crawl and verify across 4,870 sources (~7.5m full run), then scale straight to zero between runs.
  - `regektai-whatsapp-webhook`: Lightweight scale-to-zero Cloud Run Service (`min-instances=0`, `256Mi RAM`, Python stdlib `ThreadingHTTPServer`) receiving Meta WhatsApp Cloud API `STOP` / `START` / `SLEEP [hours]` replies, persisting preferences in Firestore (`regektai_meta/whatsapp_prefs`), and replying instantly (`£0/month` idle).
- **Managed Cron Scheduling (GCP Cloud Scheduler):** Acts as managed cron jobs in `Europe/London` with built-in OAuth authentication and retry backoff (zero VM or crontab maintenance):
  - `regektai-daily-uk` (`30 7 * * *`): triggers `regektai-job` daily at 07:30 UK.
  - `regektai-intraday-flash` (`30 1,5,9,11,13,15,17,19,21,23 * * *`): triggers `regektai-job --slot intraday` every 2 hours (skipping `02:00-04:00` UK quiet hours) to stream `<24h` Flash hits immediately to Gmail + WhatsApp.
  - `regektai-overflow-drain` (`45 9-23 * * *`): triggers `regektai-drain-job` hourly at :45 from 09:45 to 23:45 UK (clean 00:00-08:59 blackout avoiding the 07:30 main run) to send spaced overflow batches (max 10 roles/email, zero minimum, `>= 2h` spacing with 5m grace window, bypassed automatically for `<24h` Flash roles).

## Quickstart (Local Development)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev,openai,gmail,gcp,dashboard]"

# Copy example configs (local configs & .env are strictly gitignored for PII safety)
cp config/regektai.example.yaml config/local.yaml
cp config/candidate_profile.example.yaml config/candidate_profile.yaml

# Run backend test suite
pytest -q

# Preview an HTML digest locally (offline, zero API spend)
regekt run --dry-run --offline --force
open output/digest_preview.html

# Run a live 4,870-source UK/EMEA-Remote crawl dry-run (no email sent)
regekt run --live-crawl --dry-run --force
```

### Run the Telemetry Dashboard Locally

```bash
# Terminal 1: FastAPI telemetry backend (http://127.0.0.1:8000)
PYTHONPATH=src .venv/bin/uvicorn regektai.dashboard_api:app --reload --host 127.0.0.1 --port 8000

# Terminal 2: React + Vite frontend (http://localhost:5173)
cd dashboard
npm install
npm run dev

# Verify frontend types, tests, and production build
npm run typecheck && npm test && npm run build
```

## Controls (CLI)

```bash
# View current controls
regekt config show

# Update min score threshold, daily cap (1 < x < 40), active days, or resting period
regekt config set --min-score 70 --daily-cap 12 --days Mon,Tue,Wed,Thu,Fri --rest-until none

# Run read-only Stage 0 fail-safe Gmail triage dry-run
regekt triage --dry-run --max-results 20
```

## Production Deployment (GCP Cloud Run Job)

```bash
PROJECT_ID=<your-gcp-project> \
RECIPIENT_NAME=<YourName> \
RECIPIENT_EMAIL=<you@example.com> \
./deploy/gcp_deploy.sh
```
