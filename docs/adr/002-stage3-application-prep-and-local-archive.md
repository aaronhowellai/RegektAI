# ADR-002: Stage 3 Zero-Chrome Application Prep Pipeline & Local SQLite Archive

**Date:** 2026-12-09  
**Status:** Accepted

## Context
With Stage 1 (190-board crawler) and Stage 2 (deterministic rubric + OpenAI/OpenRouter circuit-breaker verifier) reliably filtering daily alerts to `<= 12` high-fit roles, two operational bottlenecks remained:
1. Manually navigating from each job listing to its ATS application form (e.g. Ashby's `/application` tab), extracting custom screening questions, and drafting grounded answers created repetitive manual work.
2. Storing single-use application prep drafts and tailored cover letters as individual Google Docs created Drive backlog sprawl with no full-text search or relational tracking.

## Decisions

### 1. Zero-Chrome 3-Tier Application Prep Pipeline (Stage 3)
Implemented in [form_extractor.py](../../src/regektai/form_extractor.py), [prep_generator.py](../../src/regektai/prep_generator.py), and [doc_writer.py](../../src/regektai/doc_writer.py), wired inline into [cli.py](../../src/regektai/cli.py) and [mailer.py](../../src/regektai/mailer.py):

- **Tier 1 (Deterministic ATS API Extractors - ~80% of matches):**
  - **Ashby:** Public GraphQL endpoint (`jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobPosting`) querying `applicationForm.sections.fieldEntries`.
  - **Greenhouse:** Public `?questions=true` job endpoint (`boards-api.greenhouse.io/v1/boards/<org>/jobs/<id>?questions=true`).
  - **Workable:** Public `/form` JSON endpoint (`apply.workable.com/api/v2/accounts/<org>/jobs/<shortcode>/form`).
  - **Hacker News:** Firebase API (`hacker-news.firebaseio.com/v0/item/<id>.json`) to detect `mailto:` vs. thread-reply instructions.
- **Tier 2 (HTTP Hydration + SSR Form Extractor - ~15% of matches, Zero Chrome):**
  - Uses Python stdlib `urllib` with a standard browser `User-Agent` and stdlib `HTMLParser` to inspect:
    1. Embedded ATS `<iframe src>` tags (automatically delegated back to Tier 1 APIs).
    2. Standard SSR `<form>`, `<label>`, `<input>`, `<textarea>`, `<select>`, and `mailto:` elements (also handles Lever `/apply`).
    3. Embedded framework hydration JSON (`__NEXT_DATA__`, `__NUXT__`, `__remixContext`, `AF_initDataCallback`, `application/ld+json`).
  - **Explicitly rejected headless Playwright/Chromium in Cloud Run:** Avoids ~400MB container bloat, `2Gi+` RAM requirements, and browser flakiness. The remaining ~5% of pages (empty CSR-only SPAs, auth-gated enterprise portals such as Workday/Taleo/iCIMS, WAF/CAPTCHA walls, or closed/404 roles) fail-safe cleanly to `MANUAL_PREP_REQUIRED` without attempting to bypass access controls.
- **Tier 3 (Second Reasoning Gate & Consolidated Daily Google Doc):**
  - Deterministically filters boilerplate fields (Name, Email, Phone, CV, LinkedIn, GitHub, EEO demographics) before invoking the LLM.
  - Reuses the Stage 2 OpenAI primary + OpenRouter `FallbackCircuitBreaker` pattern to classify each role into `SKIP_NO_SCREENING_QS`, `DRAFT_SCREENING_QA`, `DRAFT_OUTREACH` (enforcing HN's ban on AI-generated comments by outputting human-rewrite talking points only), or `MANUAL_PREP_REQUIRED`.
  - Writes **1 consolidated daily Google Doc** (`regektai-prep-YYYY-MM-DD`, H1 per role) and embeds a direct link at the top of the morning HTML and plain-text digest email.

### 2. Inline Fail-Safe GCP Execution & Secret Isolation
- Runs inline inside the existing `1Gi` `regektai-job` Cloud Run Job gated by `REGEKTAI_ENABLE_APPLICATION_PREP=true` (zero new Cloud Run services, zero new Cloud Scheduler triggers).
- Wrapped in `try/except` so any Drive or extractor error degrades gracefully without blocking the morning digest email.
- All personal context stays strictly out of git: private prep dossier (`data/private/prep_context.md`) and Drive OAuth token (`tokens/drive_token.json`) are gitignored locally and injected via GCP Secret Manager (`regektai-prep-context`, `regektai-drive-token`) in [gcp_deploy.sh](../../deploy/gcp_deploy.sh).

### 3. Local SQLite + FTS5 Archive for Historical Application Artifacts
- Adopted a local, gitignored SQLite database (`data/private/applications.db`) with normalized relational tables (`companies`, `applications`, `cover_letters`, `screening_qa`), flexible `metadata_json`, and auto-synced FTS5 full-text search virtual tables.
- Rejected **Firestore** (non-relational, no native full-text search over past screening answers), **Google Sheets** (unsuited to 1-to-many multi-paragraph Q&A), and **raw JSON files** (no relational joins or outcome tracking).

## Consequences & Verification
- **Lean Production Footprint:** Zero Chromium binary in Docker; Stage 3 adds ~15 to 20s per run on `<= 12` matches inside the existing `1Gi` Cloud Run container.
- **Verification:**
  - `pytest` suite expanded to **23 passing tests** ([test_application_prep.py](../../tests/test_application_prep.py)) with 100% stubbed HTTP/API/LLM calls.
  - Live 6-URL dry-run across Ashby (3), Greenhouse (1), Hacker News (1), and custom SSR HTML (1) achieved a 100% extraction hit rate without a browser.
  - Deployed to Cloud Run (`regektai-job`) with `REGEKTAI_ENABLE_APPLICATION_PREP=true` and all 6 Secret Manager bindings verified.
