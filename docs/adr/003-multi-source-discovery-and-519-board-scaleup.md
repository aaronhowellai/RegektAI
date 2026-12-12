# ADR-003: Multi-Source Discovery, Self-Hosted FAANG+ Connectors, Source-Quality Gating, and 519-Board Scale-Up

- **Status:** Accepted & Deployed
- **Date:** 2026-12-12
- **Supersedes / Extends:** ADR-000 (initial 62-board ATS crawler), ADR-002 (Stage 3 prep & local archive)

## 1. Context

After stabilising the core RegektAI pipeline (268-280 boards, Stage 2b OpenAI/OpenRouter verifier, Stage 3 zero-Chrome application prep), four operational and coverage gaps surfaced in production:

1. **OAuth 7-Day Token Expiry:** The GCP OAuth consent screen was in `Testing` mode, causing `tokens/gmail_token.json` to fail with `invalid_grant` 7 days after issuance on Cloud Run.
2. **Schedule & Secret Drift:** Cloud Scheduler was updated to 7 days/week (`30 7 * * *`) while `config/regektai.example.yaml` still restricted `active_days` to `Mon-Fri`, causing Saturday's run to exit early (`[SKIPPED RUN]`). Local private config (`candidate_profile.yaml`) also risked drifting from Secret Manager.
3. **Blind Spots Outside Standard ATS Slugs:** Smaller companies self-hosting `/careers/` pages, FAANG+ / MANGO firms (Google/DeepMind, Amazon, Apple, Netflix), EU Lever tenants (`api.eu.lever.co`), and newer ATS platforms (Rippling, BambooHR, Dayforce HCM, enterprise suites) were invisible to the original 11 connectors. Conversely, naive web/Google Jobs search results introduced dead soft-404 links (`jobilize.com`) and nested job-board redirects (`jooble.org`).
4. **Throughput Ceiling for High-Volume Discovery:** Expanding from ~290 to 500+ boards required higher crawler concurrency, a higher Stage 2b candidate ceiling, and stronger Cloud Run compute.

## 2. Decisions

### 2.1 Production OAuth Lifecycle
- Promoted the Google Cloud OAuth consent screen to **In production** and minted fresh non-expiring refresh tokens for Gmail and Drive, synced to Secret Manager (`:latest`).

### 2.2 Multi-Source Search & 2-Hop Source-Quality Gating
- **Direct Company Search (`src/regektai/web_search.py`):** Upgraded Brave Search (primary) + Serper.dev (graceful backup) to `count=20`, `offset=0,1` pagination, inline `-site:` aggregator exclusions (within Brave's 600-char / 75-word limit), and a dynamic rolling 60-day freshness window (`YYYY-MM-DDtoYYYY-MM-DD`).
- **Google Jobs 2-Hop Resolver (`src/regektai/google_jobs.py`):** Added SerpApi (`engine=google_jobs`, 5 UK queries/day = ~150/250 free monthly quota) with 2-hop URL resolution:
  - **Hop 1:** Ranks `apply_options[]` to prefer Tier 1 (direct company career page) and Tier 2 (40+ official ATS domains including Dayforce HCM, Rippling, BambooHR, SAP SuccessFactors, Oracle HCM, Workday, Eploy, Tribepad, Applied, etc.) while stripping tracking params.
  - **Hop 2:** Unwraps non-walled Tier 3 boards via a single `robots.txt`-compliant HTTP GET (never scraping auth/WAF-walled boards).
- **Hard Source-Quality Gate (`verify_live_job_url`):** Drops unresolved Tier 3/4 aggregator URLs, runs a live HTTP check rejecting `404/410/5xx`, soft-404 redirects to bare `/careers/` indexes, post-redirect aggregator hops, and expired-posting HTML markers. Recruitment-agency-named companies on unresolved boards are dropped, while direct/ATS roles pass through to the Stage 2b LLM judge.

### 2.3 Zero-Chrome Self-Hosted FAANG+ & Additional ATS Connectors
- Added **`src/regektai/self_hosted.py`** using plain HTTP GET over public JSON and SSR hydration payloads (zero Chromium in Docker):
  - `google_careers` (Google & DeepMind via `AF_initDataCallback` `ds:1`)
  - `amazon_jobs` (`amazon.jobs/en/search.json` filtered by `normalized_country_code[]=GBR`)
  - `apple_jobs` (`jobs.apple.com` SSR `window.__staticRouterHydrationData`)
  - `netflix_jobs` (`explore.jobs.netflix.net/api/apply/v2/jobs`)
- Extended **`src/regektai/crawler.py`** with **Lever EU** (`eu:<slug>` -> `api.eu.lever.co`), **Rippling ATS**, and **BambooHR**, bringing RegektAI to **19 connectors**.

### 2.4 Mass Board Discovery, Title Vector Expansion, and Throughput Scale-Up
- Built **`scripts/discover_boards_mass.py`** to harvest public tenant slugs across 18 months of HN "Who is hiring?" (Algolia API with HTML unescaping), public GitHub tech job lists, `yc-oss` active companies, and UK/EU startup seeds, live-verifying every board concurrently for HTTP 200 + `>= 1` active UK/EMEA tech role.
- Expanded `config/boards.yaml` from **291 -> 519 verified UK/EMEA sources across 19 connectors** (+228 new verified boards covering 1,500+ additional live UK/EMEA tech roles).
- Expanded `target_title_keywords` and boolean search vectors (never regex in external search APIs) to cover `Forward Deployed Engineer`, `Agentic Engineer`, `Software Developer`, `Backend/Python/TypeScript Engineer`, `Software Development Engineer (SDE)`, `Design Engineer`, and `Member of Technical Staff`.
- Scaled execution for 7-day-per-week operation (`active_days: Mon-Sun`, `send_if_empty: true`, `max_workers=64`, `max_llm_candidates_per_run=500`, Cloud Run `2 CPU / 2Gi RAM`).
- **Concurrency & Threading Architecture:** Kept pure multithreaded I/O (`ThreadPoolExecutor`) across 6 concurrent stages (`64` crawl workers, `8` Brave HTML verification workers, `8` Google Jobs 2-hop/soft-404 workers, parallel Stage 2b LLM verification, `6` Stage 3 prep workers) while deliberately avoiding `asyncio` (synchronous GCP/Gmail/Drive/urllib SDKs release the GIL on socket I/O) and `ProcessPoolExecutor` (CPU scoring is <50ms). Rate-limited Brave pagination (`1.1s`) and final Firestore/Gmail/Drive writes remain sequential to guarantee race-free state transitions.

### 2.5 Config & Secret Drift Guardrails
- Wired `./deploy/sync_secrets.sh` (SHA-256 idempotent) directly into `deploy/gcp_deploy.sh` Step 4b so local private files cannot drift from Secret Manager on deploy.
- Added **`tests/test_config_drift.py`** to assert `gcp_deploy.sh` `CRON` matches `regektai.example.yaml` `active_days`, `allowed_locations` stays aligned across example config and profile, and `config/boards.yaml` contains zero duplicate `(ats, slug)` entries.

## 3. Consequences

- **Positive:** Broad UK/EMEA startup + FAANG+ coverage (519 verified sources, 19 connectors) with zero Chromium overhead, zero 7-day OAuth expiry, automated drift prevention, and strict live-link quality gating.
- **Trade-offs:** Cloud Run container runs on `2 CPU / 2Gi RAM` (still negligible cost at ~2-4 minutes/day) and `google_jobs` consumes ~150 of SerpApi's 250/month free tier; raising query count further would require monitoring free-tier quota.
- **Verification:** All 46 unit tests (`pytest -q`) pass 100% offline with stubbed HTTP/LLM/Firestore providers.
