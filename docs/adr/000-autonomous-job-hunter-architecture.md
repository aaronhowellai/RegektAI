# ADR-000: RegektAI Autonomous Job Hunter & Fail-Safe Inbox Triage

- **Status:** Accepted (Phase 1 In Progress)
- **Date:** 2026-12-03
- **Author:** Aaron Howell
- **Target Repo:** `GitHub/RegektAI` (clean public-ready repo; zero PII in Git)

---

## 1. Context & Problem

Job-search aggregators and browser upsells (e.g., Comet, LinkedIn Alerts) suffer from four major failures:
1. **High noise & credential traps:** Senior roles, hidden CS-degree gates, active SC/DV clearance requirements, and paid-course spam waste hours every week.
2. **Regex false-positive knock-outs:** Pure regex ATS scorers (our existing `Rejections/src/` baseline, which achieved 100% pass recall and 2.17x lift on 41 historical applications) occasionally mis-flag `OR`-lists (*"Python, Go, Java, or TypeScript"*), *"Nice to Have"* stacks, or *"computer science fundamentals"* as hard knock-outs.
3. **Duplicate & already-applied leakage:** Cross-posted Greenhouse/Ashby/aggregator clones resurface companies the candidate has already applied to or been rejected by.
4. **Inbox clutter vs. critical alert risk:** Routine confirmation/EEO/rejection emails clutter the inbox, while missing a single interview invite, founder message, or timed Online Assessment (OA) is costly.

### Current Baseline (Built)
![Current Built Pipeline](../diagrams/system_design_01_current_built.jpg)

---

## 2. Architectural Decision (Strategy 1: Google Cloud Stack)

We adopt **Strategy 1 (GCP-Native Scales-to-Zero)** built in **100% Python** (no Node.js required; directly aligned with the dominant `Python + FastAPI/Pydantic + SQL + Docker` market stack):

![Target GCP Architecture](../diagrams/system_design_02_target_gcp.jpg)

### 2.1 Runtime & Infrastructure
- **Serverless Compute (Cloud Run Jobs):** Single Dockerised Python **Cloud Run Job** chosen for managed, automated, and scalable serverless containerised batch compute (similar to serverless functions but without function runtime/package constraints). It runs on demand to maximise crawl and verification volume at near-zero idle cost by scaling straight back to zero between runs.
- **Managed Cron Jobs (Cloud Scheduler):** Triggered by **Cloud Scheduler** (GCP's managed cron service with built-in OAuth authentication, timezone handling in `Europe/London`, and retry policies; originally `0 5,19 * * *`, later moved to daily `07:30` UK + 2-hour overflow drain), eliminating any need to maintain an always-on VM or crontab server.
- **Concurrency Model:** Uses Python `concurrent.futures.ThreadPoolExecutor` for I/O-bound HTTP crawling and API verification (releasing the GIL during socket waits while keeping full compatibility with synchronous Google Cloud SDKs and stdlib `urllib`), rather than `asyncio` or `ProcessPoolExecutor`.
- **State & Deduplication:** `StateStore` abstraction backed by **SQLite** locally in Phase 1 and **Cloud Firestore** (free tier) in Phase 2, storing:
  - `config/schedule` (controls below)
  - `seen_jobs` (keyed by canonical URL + `company::normalized_title` hash to eliminate cross-board duplicates)
  - `applied_companies` (synced automatically from Gmail `Confirmation` / `🔴` / `Screening` / `OA` labels)
  - `daily_dispatch_log` (enforces exact daily caps and morning/evening split)
- **Crawling Strategy:** Direct public JSON APIs for **Ashby, Greenhouse, Workable, Lever, SmartRecruiters** (free, fast, deterministic) supplemented by a pluggable web-discovery search API (e.g., Serper/Brave/Tavily) to discover new UK startup ATS boards across 3 verticals:
  1. `gds_parity` — AI & Automation / n8n / RAG / Internal Ops (no STEM, no hard YoE)
  2. `junior_ai` — Junior / Graduate / Associate AI, Product, Full-Stack, Backend, FDE
  3. `ai_startup` — Capability-led UK AI Startups (London, Bristol, Cambridge, UK Remote)

### 2.2 User-Configurable Controls
Stored in config (`config/local.yaml` in Phase 1; Firestore doc in Phase 2) and controllable via CLI:
- **`active_days`**: Day-of-week toggles (e.g., `["Mon", "Tue", "Wed", "Thu", "Fri"]`).
- **`rest_until`**: Optional ISO date (`YYYY-MM-DD`) pausing all job digests during resting/holiday periods.
- **`daily_cap` & `run_split`**: Configurable daily target `1 < x < 40` (default `20`), split cleanly across the 05:00 and 19:00 runs (e.g., `10` morning + `10` evening, with carry-over if morning had fewer than 10, strictly capped at `daily_cap` per UK calendar day).
- **`min_score_threshold`**: Configurable floor (default `63.0`) to prioritise only top opportunities.
- **`send_if_empty`**: When `true`, sends a concise Apple-style *"No new matches above threshold"* confirmation email so silent failures are immediately distinguishable from quiet days.

### 2.3 Stage 0: Fail-Safe Gmail Auto-Triage
Runs **before** crawling so `applied_companies` is always current:
- **Routine Emails (Label + Mark Read):**
  - Application confirmations -> `Confirmation` + mark read + add company to `applied_companies`.
  - Optional EEO surveys / holding updates -> `Confirmation` or `Follow-up (1)` + mark read.
  - Standard automated rejections -> `🔴` + mark read (configurable via `mark_rejections_read`).
- **Critical Emails (Label + NEVER Mark Read + Star):**
  - Recruiter/Founder screening invites -> `Screening` + **KEEP UNREAD + Star**.
  - Online Assessments / take-homes -> `OA 1` / `OA 2` + **KEEP UNREAD + Star**.
  - Direct human replies / offers -> `Follow-up (1)` / `🟢` + **KEEP UNREAD + Star**.
- **Hard Fail-Safe Invariant:** If `is_action_required == True` **OR** `confidence < 0.85`, the triage agent is **forbidden** from removing `UNREAD`.

### 2.4 Model Selection & Cost Discipline (Two-Tier Cascade)
- **Stage 1 (Deterministic Python — £0.00):** ATS crawl + dedup + regex/rubric scorer (`decision_engine.py`).
- **Stage 2 (Vertex AI / Gemini Flash + Thinking with Pydantic `response_schema`):**
  - Runs **only** on JDs scoring `>= 50` raw or triggering potentially false-positive KOs (`Mandatory Stack Missing`, `CS/STEM Degree`, `Distant On-Site`).
  - Thinking enabled (capped `thinking_budget` ~512–1024 tokens) catches subtle false KOs (e.g., *"computer science fundamentals"*, `OR`-lists, *"Nice to Have"* stacks) and hidden KOs (e.g., *"Oxbridge/Russell Group STEM"*, paid-course scams).
  - Estimated monthly cost at ~30–50 verified JDs/day: **~£2–£4/month** on Flash + Thinking (vs. ~£14–£22/month on Pro).

### 2.5 Email Presentation (Apple-Style HTML)
- `multipart/alternative` (`text/plain` + `text/html`) rendered via **Jinja2**.
- Single-column `600px` max-width HTML `<table>` with **inline CSS** (`-apple-system, BlinkMacSystemFont, 'Helvetica Neue', Arial, sans-serif`), `#0066cc` hyperlinked role titles, muted `#6e6e73` metadata (`Company · Location · True Score · Vertical`), 1-line fit rationale, critical unread inbox alerts banner at top (if any), and a compact bottom `SKIP` summary table with 1-line KO justifications.

---

## 3. Repository & PII Hygiene Strategy

- **Repo Location:** Dedicated standalone repository (`RegektAI`), completely decoupled from any private job-application records.
- **Zero PII in Git:** `.gitignore` blocks `.env`, `config/local*.yaml`, `config/candidate_profile.yaml`, `data/private/`, `*.pdf`, `*.db`, `*.sqlite*`, `tokens/`, `*credentials*.json`, and `output/`.
- Only synthetic example configs (`config/*.example.yaml`) and clean source code/tests/docs are ever committed.

---

## 4. Phased Delivery Plan

- **Phase 1 (Local Prototype & Verification):** Package scaffold, ADR-000, Pydantic config with all controls (`active_days`, `rest_until`, `daily_cap` `1 < x < 40`, `min_score_threshold`), SQLite `StateStore`, deterministic rubric + Gemini Flash Thinking structured-output verifier (with offline mock mode), fail-safe Gmail triage policy engine, Apple-style Jinja2 HTML mailer, CLI (`regektai run --dry-run` / `--send-test` / `regektai config`), and full `pytest` suite.
- **Phase 2 (GCP Deployment):** Dockerfile, Cloud Firestore `StateStore` adapter, live Gmail OAuth / Secret Manager integration, Cloud Run Job + Cloud Scheduler (`05:00` & `19:00` `Europe/London`), and optional tiny FastAPI control endpoint.
