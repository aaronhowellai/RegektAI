# RegektAI

**Status: Live in Production on Google Cloud (`europe-west2`)**, running autonomously **daily at 07:30 UK** (~5-6m live crawl across 1,515 sources and 20 connectors, ~£0.016 per 100 jobs screened).

Autonomous UK and EMEA-Remote job-search intelligence platform: **1,515 verified sources across 20 ATS, self-hosted FAANG+, startup sitemap, and search connectors** (`Ashby`, `Greenhouse`, `Lever` US/EU, `Workable`, `Pinpoint`, `SmartRecruiters`, `Teamtailor`, `Recruitee`, `Personio`, `Rippling`, `BambooHR`, `Google & DeepMind`, `Amazon`, `Apple`, `Netflix`, `Sitemap Careers`, `HN Who is Hiring`, `Remotive`, `Brave/Serper Direct`, `SerpApi Google Jobs` 2-hop), deterministic weighted rubric scoring (`0-100`, gate `>= 70.0`), a Pareto-benchmarked **OpenAI Responses API (`gpt-6-luna:low`)** lead verifier with automatic **OpenRouter (`meta/muse-ember:low`) circuit-breaker failover**, **Stage 3 zero-Chrome GraphQL/REST/HTTP application form extraction & consolidated Google Doc prep**, **spaced overflow email batching** (max 10 roles/email, zero minimum, `>= 2h` spacing via Firestore queue + `regektai-drain-job`), **fail-safe Gmail auto-triage**, **Cloud Firestore** deduplication, **responsive HTML email digests** (Light & Dark Mode), and a **read-only React + TypeScript telemetry dashboard** backed by FastAPI.

## Telemetry Dashboard

A read-only React + TypeScript telemetry dashboard (`dashboard/`) served over a FastAPI backend (`src/regektai/dashboard_api.py`) that surfaces live pipeline economics, source coverage across 1,515 boards, deterministic rubric weights, knock-out rules, and 6-model Pareto evaluation results with zero hardcoded UI metrics.

### Overview & Source Coverage
Live KPI cards (cost per 100 jobs with live ECB `USD -> GBP` FX conversion and currency switcher, sources monitored, average score, and screening pass rate), breakdown across the three target verticals (`Previous-Job-Parity`, `Early-Career UK`, `AI-Native Startups`), and distribution across all 11 ATS and feed connectors with an expandable `View companies` drawer.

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

## Live Production Email Digest (Mobile Gmail Dark Mode)

Real digest delivered directly to inbox from `regektai-job` in `europe-west2` after screening live UK ATS boards down to high-signal, CV-verified matches:

| Top of Digest (Subject, Intro & Lead Roles) | Matched Roles & Responsive Dark Footer |
|---|---|
| <img src="docs/screenshots/email_digest_mobile_top.jpg" alt="RegektAI live production email digest top in mobile Gmail Dark Mode" width="320" /> | <img src="docs/screenshots/email_digest_mobile_bottom.jpg" alt="RegektAI live production email digest bottom in mobile Gmail Dark Mode" width="320" /> |

## Architecture, Evals & Model Benchmarking

- **Core Architecture:** [ADR-000](docs/adr/000-autonomous-job-hunter-architecture.md) covers the multi-stage pipeline, fail-safe Gmail triage invariants, Firestore deduplication, and PII hygiene rules.
- **Backup LLM Failover & Pareto Frontier:** [ADR-001](docs/adr/001-backup-llm-fallback-and-pareto-eval.md) and [pareto_frontier_backup_models.ipynb](notebooks/pareto_frontier_backup_models.ipynb) document the 6-model stratified 50-job benchmark (70 calls/model with 3x repeat runs on 10 borderline jobs) comparing `gpt-6-luna`, `meta/muse-ember`, and `reflection/beam-1.0` at `low` and `medium` reasoning effort. Only `gpt-6-luna:low` (`0.966` composite, `$0.0202`/100 jobs, 0% KO leak, 0% flip rate) and `muse-ember:low` (`0.972` composite, `$0.0343`/100 jobs) sit on the Pareto frontier.
- **SDLC Golden-Set Evals, Versioned Prompts & CI:** Every push and PR runs SHA-pinned, least-privilege GitHub Actions CI (`.github/workflows/ci.yml`) executing `pytest` (151 stubbed unit, security, overflow, and config-drift tests), `regekt eval` against a 22-case golden dataset (`evals/golden_set.json`, currently `22/22`, `accuracy=1.0`, `ko_leak_rate=0.0`, including 2 adversarial prompt-injection `hard_ko` fixtures), and the React/TypeScript `typecheck + vitest + build` pipeline. LLM prompts live in a versioned YAML registry (`v1.1.0`, `<untrusted_jd>` framing + deterministic post-LLM clamps), and runs emit bounded-cardinality structured JSON telemetry (`src/regektai/telemetry.py`). On its first run, `regekt eval` caught a silent regression where `"staff "` in title exclusions was falsely dropping frontier-lab `"Member of Technical Staff"` roles.
- **Source-Quality & 2-Hop URL Gates:** Stage 1c (`src/regektai/google_jobs.py`) enforces a hard Tier 1/2 source gate across ~25+ official ATS domains and verified direct company pages, following redirects with DNS-pinned SSRF/host checks (blocking nested job-board aggregators) and running live HTTP + HTML soft-404 verification (`verify_live_job_url`) before roles reach LLM scoring.
- **Scale-Up, Freshness Ranking & Hardening ADRs:** [ADR-003](docs/adr/003-multi-source-discovery-and-519-board-scaleup.md), [ADR-004](docs/adr/004-overflow-email-batching-and-spacing.md), and [ADR-005](docs/adr/005-architecture-scale-hardening-and-freshness-ranking.md) document the 1,515-source expansion, durable SQLite/Firestore-parity `regektai_overflow_queue` (`45 9-23 * * *` + 5m grace), immutable `posted_at` + exponential `surface_score` freshness ranking, shared pooled `HttpTransport` (Keep-Alive, per-host `BoundedSemaphore` bulkheads + half-open breaker, SSRF/secret-redaction guards), Firestore `db.get_all()` + `WriteBatch` reads/writes, and 66-book literature-grounded architectural trade-offs.

### Logical Architecture vs. Production GCP Deployment
| Local Job Intelligence & ATS Pipeline | Dockerised Job Intelligence Pipeline on GCP |
|---|---|
| ![Local Job Intelligence & ATS Pipeline](docs/diagrams/system_design_01_current_built.jpg) | ![Dockerised Job Intelligence Pipeline on GCP](docs/diagrams/system_design_02_target_gcp.jpg) |

## Concurrency & Serverless Compute Architecture

- **Multithreaded I/O Concurrency (`ThreadPoolExecutor`):** Because RegektAI's workload is overwhelmingly network I/O (HTTP calls to ATS APIs, LLM endpoints, Firestore, Gmail, and Drive, all of which release Python's GIL while waiting on sockets), the pipeline uses bounded `ThreadPoolExecutor` pools across 6 concurrent stages:
  - Stage 1 ATS & feed crawl (`64` workers via `as_completed`)
  - Stage 1b Brave direct-company HTML verification (`8` workers)
  - Stage 1c Google Jobs 2-hop URL resolution & live soft-404 verification (`8` workers)
  - Stage 2b OpenAI/OpenRouter LLM verification (parallel pool behind a circuit breaker)
  - Stage 3 application form extraction & prep doc drafting (`6` workers, rank-order preserved)
  - `asyncio` and `ProcessPoolExecutor` are intentionally avoided: official GCP/Google API SDKs and the shared pooled synchronous `httpx.Client` (`HttpTransport`, `max_connections=96 / max_keepalive_connections=64`) release Python's GIL during network socket I/O, and Stage 2a regex scoring takes under 50ms total, so multithreading gives full I/O parallelism without async ecosystem glue or multiprocessing IPC overhead. Rate-limited pagination (Brave's 1 req/sec limit) and final batched Firestore/Gmail/Drive writes remain deliberately sequential to keep state transitions race-free.
- **Serverless Compute (GCP Cloud Run Jobs):** Chosen instead of always-on VMs because Cloud Run Jobs runs custom Docker containers on demand as managed, automated, scalable serverless batch compute (scaling up to `2 vCPU / 2Gi RAM` to maximise crawl and verification volume across 1,515 sources, then scaling straight to zero between runs so total operating cost stays around `£0.50 - £1.00/month`).
- **Managed Cron Scheduling (GCP Cloud Scheduler):** Acts as managed cron jobs in `Europe/London` with built-in OAuth authentication and retry backoff (zero VM or crontab maintenance):
  - `regektai-daily-uk` (`30 7 * * *`): triggers `regektai-job` daily at 07:30 UK.
  - `regektai-overflow-drain` (`45 9-23 * * *`): triggers `regektai-drain-job` hourly at :45 from 09:45 to 23:45 UK (clean 00:00-08:59 blackout avoiding the 07:30 main run) to send spaced overflow batches (max 10 roles/email, zero minimum, `>= 2h` spacing with 5m grace window).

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

# Run a live 1,515-source UK/EMEA-Remote crawl dry-run (no email sent)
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
