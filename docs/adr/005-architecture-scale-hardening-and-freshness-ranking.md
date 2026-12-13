# ADR-005: 1,515-Source Scale Hardening, Freshness-Weighted Ranking, Pooled HttpTransport & Zero-Bloat Architecture

- **Status:** Accepted & Deployed in Production (`europe-west2`, image `regektai:164b0daf2fe2`)
- **Date:** 2026-12-13
- **Context:** Scaling RegektAI from 519 sources / 19 connectors (ADR-003, ADR-004) to **1,515 verified direct-employer sources across 20 connectors** (adding `sitemap_careers`, UK VC dual-discovery, 138 Workable boards, and 8-platform deep harvests), followed by a 66-book 7-loop micro-to-macro architecture audit (`27,824` pages scanned across `~/Documents/Books`), Top-Down SDLC Controller implementation (`P0-P3`), and a 4-agent post-deploy bug-hunt swarm (`23` confirmed defects patched, `151` stubbed unit tests + `22/22` golden-set evals).

---

## 1. Context & Problem Statement

Expanding to 1,515 direct-employer endpoints exposed structural risks across five dimensions:

1. **Overflow Serialization & Replay Risk:** `cli.py:cmd_run` attempted to serialize nonexistent `why_match` / `matched_skills` attributes on `DigestMatchItem` (which defines `one_line_fit_reason` / `tech_stack`), risking a live `AttributeError` on any run with `>10` matches; `--max-retries=1` on `regektai-job` risked duplicate Gmail sends; `regektai-every-other-day-uk` drifted from its daily `30 7 * * *` schedule; and `0 */2 * * *` drain ticks suffered a 2-hour clock-slip whenever a drain finished past `:00:00`.
2. **Firestore N+1 Read Storm:** Checking `is_job_seen` serially per crawled job before applying the deterministic `raw_score >= min_raw_score_for_llm` filter threatened 6,000-16,000 serial Firestore RPCs per morning crawl.
3. **Pure-Score Ranking Starving Fresh Roles:** Ranking purely by `adjusted_score` allowed 20-day-old roles (`88/100`) to crowd out freshly posted roles (`84/100`, 3 hours old) from Email #1, reducing Batch-1 Ashby/Greenhouse conversion probability.
4. **Outbound HTTP Overhead, SSRF & Prompt-Injection Surface:** Per-request `urllib.request.urlopen` performed 1,515+ fresh TCP/TLS handshakes per run, lacked unified SSRF/redirect/body-size/query-redaction controls across `form_extractor.py`, `sitemap_careers.py`, and `google_jobs.py`, and lacked `<untrusted_jd>` delimiters + post-LLM deterministic clamps across both Stage 2a and Stage 2b.
5. **Solo Maintainability & Budget Guardrail:** All upgrades had to preserve a `~£1-2/month` GCP serverless footprint (`2 vCPU / 2Gi` crawl, `1 vCPU / 512Mi` drain) with zero new GCP services, clusters, daemons, or speculative bloat.

---

## 2. Informed Architectural Decisions & Literature Citations

### Decision 1: Leaf Domain Models, Overflow Safety, Daily Scheduler Rename & Pre-Send Commit with Rollback (`P0`)
- **Decision:**
  - Extracted leaf Pydantic models (`RawATSJob`, `JobCandidate`, `OverflowJobPayload`, `validate_https_url`, `parse_utc_datetime`, `compute_surface_score`) into `src/regektai/models.py` (zero internal `regektai.*` imports, backwards-compatible re-exports in `scorer.py` and `verifier.py`).
  - Added `status='poison'` quarantine (`mark_overflow_status`) across `StateStore`, `SQLiteStateStore`, and `FirestoreStateStore` so corrupt overflow documents never stall future drains.
  - Renamed primary Cloud Scheduler job from `regektai-every-other-day-uk` -> **`regektai-daily-uk`** (`30 7 * * *`) and deleted the legacy job in GCP.
  - Shifted `regektai-overflow-drain` to **`45 9-23 * * *`** (15 starts/day, clean `00:00-08:59` morning blackout avoiding `07:30` crawl collisions) paired with a **5-minute spacing grace window** (`1h 55m` effective spacing for `2.0h`).
  - Set `--max-retries=0` on `regektai-job` (matching `regektai-drain-job`) and committed sent/overflow state BEFORE `gmail.send_digest`, rolling back ONLY on deterministic pre-delivery `GmailClientError` (including wrapped OAuth `RefreshError`, `JSONDecodeError`, and `400/401/403 HttpError`), never replaying ambiguous post-dispatch failures.
  - Added `last_crawl_run_at` staleness check (`> 26h` -> `severity=ERROR`) inside `cmd_drain_overflow`, wired to one free-tier GCP Cloud Logging alert policy (`severity >= ERROR`).
- **Book Citations:**
  - *Balancing Coupling in Software Design* (Ch. 6-8: Connascence, Integration Strength, Distance; p. 47 balanced integration, p. 164 evaluating dependency arrows, p. 357 hierarchical integration strength) -> leaf `models.py` breaking the inverted `crawler -> scorer -> verifier` chain.
  - *Domain-Driven Design* (Ch. 2: Ubiquitous Language; Ch. 9: Making Implicit Concepts Explicit, p. 205; p. 202 unidirectional associations; p. 553 isolating domain rules) -> renaming `regektai-daily-uk` and making `OverflowJobPayload` / `compute_surface_score` explicit shared domain contracts.
  - *Foundations of Scalable Systems* (Ch. 1: Scalability and Costs; p. 451 poison messages & polling) -> `status='poison'` quarantine for malformed overflow rows.
  - *Understanding Distributed Systems* (Ch. 16 / Section 16.2.2, p. 167: do not retry non-idempotent calls & retry amplification) -> `--max-retries=0` on `regektai-job` and pre-send state commit.
  - *Prometheus, Up and Running* (p. 358: batch job staleness alerting and batch-job idempotency / schedule staggering) -> `45 9-23 * * *` blackout schedule and `26h` crawl-staleness ERROR emission.
  - *Fundamentals of Software Architecture* (Ch. 6: Measuring and Governing Architecture Characteristics; p. 161 stubbed testability) -> executable drift assertions in `tests/test_config_drift.py`.

### Decision 2: Immutable `posted_at` Extraction & Freshness-Weighted `surface_score` (`P1`)
- **Decision:**
  - Centralized `parse_utc_datetime(raw) -> datetime | None` handling ISO-8601 (naive + tz-aware), epoch seconds/milliseconds, RFC-2822 RSS, XML timestamps, and relative Google Jobs strings (`"2 days ago"`).
  - Extracted immutable creation timestamps across connectors (`Ashby.publishedAt`, `Greenhouse.first_published`, `Lever.createdAt`, `SmartRecruiters.releasedDate`, `Pinpoint.created_at`, `Teamtailor.<pubDate>`, `Recruitee.published_at`, `Personio.<createdAt>`, `Workable.published/published_on`, `Remotive`, `HN Hiring`, `Amazon`, `Google Jobs`, `JSON-LD datePosted` / `Sitemap.<lastmod>`), sorting sitemap URLs by `<lastmod>` descending before slicing `MAX_ROLE_PAGES_PER_DOMAIN = 15`.
  - Kept eligibility strictly quality-gated (`adjusted_score >= min_score_threshold`), while ordering Email #1 (`<= 10`) and dynamic overflow drain batches via:
    `surface_score = adjusted_score + 6.0 * exp(-ln(2) * max(0.0, age_days) / 3.0)` (3-day half-life, future clock skew clamped to `0.0`, missing timestamps receive `+0.0`).
  - Preserved clean Apple digest cards by displaying ONLY a subtle optional age badge (`3h ago`, `1d ago`) with no raw numeric score clutter.
- **Book Citations:**
  - *Designing Machine Learning Systems* (Ch. 1; p. 280 feature performance vs. stability) -> preferring immutable creation timestamps over mutable `updated_at` to prevent ATS edit-churn freshness spoofing.
  - *Web Data Mining, 2nd Edition* (Ch. 7.3.3, p. 17 & p. 286 recency scoring; Ch. 8.2, p. 332 / book p. 315 best-first priority crawling) -> sorting sitemap URLs by `<lastmod>` descending before the 15-page cap and dynamically recomputing `surface_score` at overflow drain time.
  - *Test-Driven Development with Python, 3rd Edition* (Ch. 1; p. 233 avoiding timing-flaky tests) and *Dependency Injection Principles, Practices, and Patterns* (Ch. 5, p. 279 Ambient Context anti-pattern / `ITimeProvider`) -> explicit injected `now_utc` parameter for deterministic unit testing.
  - *Lessons Learned in Software Testing* (Ch. 1 Lesson 5 & 10; p. 194, p. 255, p. 358 risk-targeted regression testing) -> clock-skew clamping, epoch-ms/RFC-2822/malformed-date edge tests.

### Decision 3: Consolidated Pooled `HttpTransport`, End-to-End SSRF/Redaction Hardening & Batched Firestore I/O (`P2`)
- **Decision:**
  - Promoted `httpx>=0.27` into core dependencies (`pyproject.toml`, bumped to `0.3.0`, dynamic `importlib.metadata` `USER_AGENT`) and built one deep `HttpTransport` module (`src/regektai/http_transport.py`) routing **100%** of outbound HTTP callers (`crawler.py`, `sitemap_careers.py`, `self_hosted.py`, `google_jobs.py` incl. `_robots_allows`, `web_search.py`, `form_extractor.py`, and `dashboard_api.py` FX lookup).
  - Configured HTTP/1.1 Keep-Alive connection pooling (`max_connections=96`, `max_keepalive_connections=64`), split timeouts (`connect=5s, read=12s, write=10s, pool=15s`), `trust_env=False`, per-request cookie isolation, `5 MiB` streaming body cap, and query-param secret redaction (`api_key`/`key`/`token`).
  - Replaced automatic redirects with a manual 5-hop loop validating all DNS `socket.getaddrinfo()` IPs (`ipv4_mapped`-unwrapped, `is_global and not is_multicast`, blocking `fec0::/10`, loopback, RFC1918, and GCP metadata `169.254.169.254`), DNS-pinning resolved IPs, stripping `Authorization`/`X-API-KEY`/`X-Subscription-Token` cross-origin, locking `sitemap_careers.py` `<loc>` & redirect targets to exact host/subdomain (closing `.co.uk` PSL bypass), and constructing canonical SmartRecruiters detail URLs from `(board.slug, job_id)`.
  - Generalized `_WORKABLE_SEMAPHORE` into lock-guarded per-host `threading.BoundedSemaphore` bulkheads (`default=16`, `apply.workable.com=4`, `api.smartrecruiters.com=12`), paired with jittered `Retry-After` backoff, a half-open per-host circuit breaker (`12` post-retry failures, `45s` cooldown with single-probe ownership), a `3`-error per-board detail-fetch abort, and `text/html` anti-bot interstitial rejection on JSON/XML endpoints.
  - Eliminated Firestore N+1 `is_job_seen` reads by prefetching `applied_companies` once, scoring `raw_score >= min_raw_score_for_llm` first, batch-checking fingerprints via `db.get_all()` / SQLite `IN (...)`, and committing mutations via Firestore `WriteBatch` (`<= 500` ops) / SQLite single-transaction `executemany`.
  - Held `max_workers=64` and `2 vCPU / 2Gi` (`--task-timeout=20m`), added a `signal.SIGTERM` graceful-shutdown handler, and replaced per-call `OpenAI(...)` clients with thread-safe run-scoped singletons (`timeout=45.0, max_retries=1`) preserving static prompt prefixes for KV-cache reuse.
- **Book Citations:**
  - *A Philosophy of Software Design* (Ch. 4: Deep Modules & Classitis; p. 67 auto-computed retry behavior; p. 161 information hiding; p. 168 start simple unless measured evidence exists) -> single deep `HttpTransport` module.
  - *Designing Data-Intensive Applications, 1st Edition* (Ch. 8: The Trouble with Distributed Systems, p. 306 & p. 600 network delays & noisy neighbors) -> explicit split connect/read timeouts.
  - *Developing Open Cloud Native Microservices* (Ch. 1-2; p. 69 compound availability `0.99999^N` & fault isolation; p. 92 bulkheads & backpressure) -> per-host semaphores + half-open circuit breaker.
  - *POSIX, Multithreading* (Module 1, pp. 1-3: Semaphores vs Mutex) -> `threading.BoundedSemaphore` guarded by `threading.Lock`.
  - *Grokking Web Application Security* (Ch. 14; p. 193 exponential backoff; p. 317 server-side domain origin lock; p. 332 / pp. 292-293 offsite redirects & p. 177 credential forwarding) -> manual redirects, `is_global` DNS check, cross-origin auth-header stripping, and sitemap host lock.
  - *Full Stack Python Security* (Ch. 6 TLS, Ch. 13 Never trust input, Ch. 14 XSS) -> `https://`-only URL validation blocking `javascript:`/`data:` XSS and `5 MiB` body cap.
  - *Secure by Design* (Ch. 5 Domain primitives, Ch. 6-7 State integrity & complexity; p. 14 / Sections 9.3.3-9.3.4 & 9.4.1 don't repair invalid data before validation; p. 428 code-level bulkheads) -> rejecting malformed sitemap URLs instead of repairing them, and sizing `max_workers=64` to bulkheads.
  - *Hypermodern Python Tooling* (Ch. 4, p. 198 consuming APIs with HTTPX & contactable User-Agent; p. 302 offline `httpx.MockTransport` testing) and *Unit Testing* (Ch. 5, 6, 9; p. 146, p. 235, p. 298 classical boundary-only stubbing) -> `httpx.MockTransport` tests at the single out-of-process boundary.
  - *Building ETL Pipelines with Python* (Ch. 2; p. 113 Table 4.1 HTTP status-code conditional validation & connection pooling) -> `text/html` interstitial rejection and permanent vs. transient status taxonomy.
  - *Systems Performance* (Ch. 1-2; pp. 42-45 Anti-Methods & Scientific Method; p. 57 Method R; pp. 69-73 capacity planning & observation-based tuning) -> refusing speculative `max_workers` bump (`64 -> 96`) until real `peak_rss_mb` and stage-timing telemetry justifies it.
  - *AI Systems Performance Engineering* (Ch. 1 Goodput; Ch. 17, p. 1139 & p. 1195 KV-cache prefix reuse) and *Understanding Distributed Systems* (Ch. 2 Connection lifecycle; Ch. 21, p. 217 observability of resiliency controls) -> singleton OpenAI/OpenRouter clients with static prompt prefixes.
  - *Full Stack React, TypeScript and Node, 2nd Edition* (Ch. 13, p. 540 & p. 600 graceful shutdown & production readiness) -> `signal.SIGTERM` cooperative shutdown within Cloud Run's 10s grace window.
  - *Pro Git* (Git Basics: Commit History & Tagging; p. 487 HTTP client timeouts, TLS verification & redirect bounds) and *Docker in Action* (Ch. 6, p. 131 memory resource controls; Ch. 9, p. 211 Table 9.3 private registry artifact integrity) -> immutable `regektai:${GIT_SHA}` tags, Artifact Registry keep-last-5 cleanup, and `ru_maxrss` peak memory telemetry.
  - *Container Security, 2nd Edition* (Ch. 2 File Permissions; p. 33 least privilege per container; p. 153 Dockerfile best practices) -> root-owned read-only `/app` (with Cloud Run disk writes routed to `/tmp`) and `DRAIN_SECRETS` scoping.
  - *Learning GitHub Actions* (Ch. 9, p. 174, pp. 188-189, p. 231, p. 406) and *GitHub Actions - The Complete Guide* (Module 7 & Module 10, p. 2) -> `permissions: { contents: read }`, 40-char SHA-pinned actions, `concurrency` cancel-in-progress, `timeout-minutes: 10`, and `cache: pip`.

### Decision 4: Hotspot Refactoring, Untrusted Prompt Framing, Post-LLM Clamps & Compact Telemetry (`P3`)
- **Decision:**
  - Replaced the 20-branch `if board.ats == ...` chain in `crawler.py` with a flat `CONNECTORS: dict[str, ConnectorFn]` registry wrapped by one invariant Template-Method `fetch_board_jobs` harness, and split `cli.py:cmd_run` into pure testable phase helpers (`crawl_and_filter`, `dedupe_candidates`, `rank_and_partition_digest`, `deliver_digest`).
  - Upgraded `make_job_fingerprint` + `dedupe_candidates` to strip trailing location/work-mode suffixes (`(London)`, `- UK Remote`, `| Hybrid`) and deterministically choose the richest direct-ATS record regardless of `ThreadPoolExecutor` completion order.
  - Stripped invisible/Unicode tag control chars and wrapped untrusted JD/tool payloads in `<untrusted_jd>...</untrusted_jd>` across `verifier.py`, `agent_verifier.py` (`search_full_jd`), and `prep_generator.py` (bumping prompt versions to `1.1.0`), enforced deterministic post-LLM guardrails (`enforce_verification_invariants`) after BOTH Stage 2a and Stage 2b (plus outreach URL validation in Stage 3), and added 2 adversarial prompt-injection `hard_ko` cases to `evals/golden_set.json` (`22/22` in CI).
  - Replaced silent `verify_job_offline` fallbacks and raw `print()` in `cmd_drain_overflow` with bounded-cardinality structured `log_event` JSON (`run_id`, `drain_id`, `git_sha`, stage durations, Linux/macOS-normalized `peak_rss_mb`, `http_status_counts`, `overflow_queue_depth`, `verifier_provider_counts`, `posted_at_coverage_pct`, raw `llm_usage`), and packed permanent `404`/`410`/NXDOMAIN failure streaks into a single delta-only `{prefix}_meta/board_health` Firestore doc (`0` writes on clean runs, warning `board_stale` at `>= 7` failures).
- **Book Citations:**
  - *Your Code as a Crime Scene, 2nd Edition* (Ch. 3 Discover Hotspots; Ch. 6 Remediate Complicated Code; Ch. 9 Data-Supported Redesigns; p. 300 / p. 108 avoiding over-modularization & p. 128 change coupling) -> refactoring top churn hotspots (`cli.py`, `crawler.py`) in-place without exploding into 20 files.
  - *Design Patterns* (Ch. 5 Behavioral Patterns, p. 338 Strategy eliminates conditional dispatch) and *Head First Design Patterns, 2nd Edition* (Ch. 1 separating what changes from what stays the same; p. 267 callables for thread pools; p. 446 fixed state transitions in Context; p. 669 Strategy & Template Method) -> `CONNECTORS` Strategy map + Template-Method harness.
  - *Refactoring, Improving the Design of Existing Code* (Ch. 1 Split Phase & Decomposing Large Functions; Ch. 2, p. 68 & p. 75 YAGNI; p. 425 Delegation over Inheritance) -> Split Phase on `cmd_run` and injected `HttpTransport` delegation.
  - *Introduction to Information Retrieval* (Ch. 2 document/term normalization) -> trailing-location title stripping + deterministic direct-ATS winner selection.
  - *AI Engineering* (Index p. 524, pp. 238-243 defensive prompt engineering against prompt injection; pp. 399-400 deduplication; p. 531 / p. 269 reranking) and *Zero Trust Security Engineering* (p. 342 CI drift detection; p. 416 independent post-LLM output inspection rather than relying solely on system prompts) -> `<untrusted_jd>` framing, `enforce_verification_invariants`, and 2 adversarial golden-set evals.
  - *Observability Engineering, 2nd Edition* (Ch. 3, p. 89 five LLM telemetry signals; p. 95 multidimensional error grouping; p. 113 connecting observability to evals), *The DevOps Handbook, 2nd Edition* (Part I Ch. 03 Second Way fast feedback; p. 389 frictionless production telemetry), *Designing Machine Learning Systems* (p. 287 tagging/slicing outputs), *Cloud Observability in Action* (Ch. 1, p. 28; Ch. 2.2 instrumentation costs; p. 260 cardinality discipline), *Mastering API Architecture* (Ch. 2 contract testing; p. 178 structured logging with correlation IDs), and *Web Application Security, 1st Edition* (p. 26 maintenance trade-offs; p. 329 / pp. 191, 218, 235-237 XSS & security regression testing).

### Decision 5: Post-Deploy 4-Agent Bug-Hunt Swarm Verification (`23` Real Bugs Patched)
After deploying `cf2ec0da606f`, a 4-agent parallel swarm (`Runtime/Overflow`, `Security/SSRF/Prompt`, `Concurrency/Ranking`, `Docker/GCP/CI`) audited the live codebase and cross-synthesized findings via compressed architectural packets, catching and fixing 23 real defects before final sign-off, including:
- Wrapping OAuth `RefreshError`, `JSONDecodeError`, and `400/401/403 HttpError` in `GmailClientError` and moving `record_digest_sent_at` after batch writes so rollback never silently drops matches.
- Fixing `--dry-run --send-live` guard precedence, read-only `/app` SQLite fallback when `CLOUD_RUN_JOB` is unset, `dashboard_api.py` SQLite column (`sent_in_digest` vs nonexistent `sent_in_email`), and `App.tsx` connector display labels for all 20 connectors.
- Closing DNS rebinding TOCTOU, cross-origin cookie leakage, `sitemap_careers` 30x redirect host bypass, `.lstrip("www.")` / port host-blocklist bypasses, Unicode tag prompt breakout, unanchored `form_extractor` Tier-1 URL matching, Apple JSON `raw_decode` truncation, and per-host breaker probe-ownership races.

---

## 3. Deliberately Rejected as Bloat (Zero-Bloat Discipline)

Grounded in *Laws of Software Engineering* (Ch. 1 Gall's Law, Ch. 6 Second-System Effect, p. 233 YAGNI, p. 301 first-principles bottleneck analysis), *Software Architecture: The Hard Parts* (Ch. 1-2, p. 44 discerning coupling), *Practical MLOps* (p. 204 configuration by convention), *Observability with Grafana* (Ch. 2, p. 72 control metric scope creep), and *Full Stack Testing* (Ch. 3, p. 377 production-parity benchmarking), we explicitly rejected:

1. **Firestore Conditional HTTP ETag / `If-None-Match` Caching** (*Secure by Design* Ch. 6-7; *Foundations of Scalable Systems* Ch. 2; *Cloud Observability in Action* Ch. 2.2) -> would add 1,515-3,030 daily Firestore ops and stale-profile skip bugs when scoring rules change.
2. **Speculative `max_workers` `64 -> 96` Bump & `httpx[http2]`** (*Systems Performance* Ch. 1-2, pp. 42-45) -> held at `64` + HTTP/1.1 Keep-Alive until prod `2 vCPU / 2Gi` telemetry proves I/O starvation.
3. **Dual-Backend Transactional TTL Lease State Machines** -> replaced by the `45 9-23 * * *` morning-blackout schedule + 5-minute spacing grace + pre-send commit/rollback.
4. **Enterprise Infrastructure & Framework Bloat:**
   - Microservices, Kubernetes, multi-region active-active DBs, CockroachDB/Spanner (*Strategic Monoliths and Microservices* Part III-IV; *Architecting Distributed Transactional Applications* Ch. 2-3, p. 33; *Cloud Native* Ch. 2-3; *Building Event-Driven Microservices* Ch. 1-2, p. 62).
   - Kafka, Pub/Sub, RabbitMQ, Redis/Memcached, Flink/Beam/Lambda Architecture, Airflow/Step Functions, ESBs (*Grokking Streaming Systems* Ch. 5, p. 204; *Middleware Architectures* Ch. 4-5; *Building ETL Pipelines with Python* p. 224, p. 236).
   - Prometheus/Pushgateway/Grafana/Loki/Tempo/OTel Collector sidecars, NGINX reverse proxies, Istio/API gateways, OPA/Rego/Gatekeeper (*Prometheus, Up and Running*; *Observability with Grafana* Ch. 1; *NGINX Cookbook* Ch. 10-11; *Policy as Code* Ch. 1-2; *Container Security* p. 223).
   - Jenkins/GitLab CI/GitFlow, SQLAlchemy/Alembic/PostgreSQL, Next.js/Node/GraphQL/MongoDB/OAuth2-OIDC dashboard servers, Python DI containers, 20-file OOP Strategy hierarchies, GPU inference serving, inverted indexes/LTR/clickstream personalization, and computational-physics model order reduction (*Pipeline as Code* Ch. 1-2; *Automating DevOps with GitLab CI/CD*; *FastAPI* Modules 8-13; *The Complete Developer* Part I; *Securing the API Stronghold*; *Build AI into Your Web Apps* p. 443; *Web Performance Engineering in the Age of AI* Ch. 2; *Invisible Search and Online Search Engines* p. 75; *AI for Qualitative Research* Ch. 2; *A Gentle Introduction to Data, Learning and Model Order Reduction* Ch. 3-5; *Clean Code - Uncle Bob* & *Grokking SOLID* course syllabi).

---

## 4. Consequences & Verification

- **Automated Gates:** `151/151` stubbed `pytest` tests (`2.05s`, zero live LLM/network calls), `22/22` golden-set evals (`accuracy=1.0`, `ko_leak_rate=0.0`, `prompt_tag=verifier@1.1.0#e686287edf`), and `dashboard/` (`tsc --noEmit`, `vitest 2/2`, `vite build`).
- **Live GCP State:** Deployed immutable image `regektai:164b0daf2fe2` on `regektai-job` (`2 vCPU / 2Gi`, `20m` timeout, `--max-retries=0`) and `regektai-drain-job` (`1 vCPU / 512Mi`, `5m` timeout, `--max-retries=0`) with `regektai-daily-uk` (`30 7 * * *`) and `regektai-overflow-drain` (`45 9-23 * * *`), legacy `regektai-every-other-day-uk` deleted, Artifact Registry keep-last-5 active, and Cloud Logging error alerting enabled.
