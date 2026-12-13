# ADR-004: Overflow Email Batching (Max 10 / Email, Zero Minimum, 2-Hour Spacing)

- **Status:** Accepted & Deployed
- **Date:** 2026-12-12
- **Extends:** ADR-000, ADR-003 (519-board scale-up)

## 1. Context

Scaling RegektAI to 519 verified UK/EMEA sources across 19 connectors (with `max_llm_candidates_per_run=500`) means high-volume runs (such as board-expansion backfills or Monday morning surges) can produce more than 10 qualifying matches in a single execution. Sending 25+ roles in one long digest creates email fatigue, while hard-dropping matches beyond a static cap discards legitimate leads. At the same time, delaying small batches (1 to 9 matches) to wait for a full batch of 10 introduces unacceptable opportunity cost on fast-moving startup roles.

## 2. Decision

Implement a durable **Overflow Email Queue with Minimum 2-Hour Spacing**:

1. **Immediate Send, Zero Minimum (`max_per_email: 10`, `min_per_email: 0`):**
   - `regekt run` sorts all qualifying matches by `adjusted_score` descending and sends the top **`<= 10`** roles immediately (even if only 1 role matches, or 0 when `send_if_empty=true`).
   - Matches ranked `#11+` are persisted to a durable overflow queue (`overflow_queue` table in SQLite; `{prefix}_overflow_queue` collection in Cloud Firestore) and marked as seen (`sent_in_email=False`) so subsequent crawls never re-evaluate them.
2. **Spaced Asynchronous Drain (`regekt drain-overflow`):**
   - Persists `last_digest_sent_at` (UTC) in `digest_meta` (SQLite) / `{prefix}_meta/digest_state` (Firestore) on every live email send.
   - `regekt drain-overflow --send-live` checks pending overflow items, filters out any company marked applied since enqueueing, enforces `now_utc - last_digest_sent_at >= min_email_spacing_hours` (`2.0h`), and sends the next batch of up to **10** highest-scoring roles (with zero minimum: a 1-role remainder sends cleanly once 2 hours have elapsed).
   - Never sends an empty email when the overflow queue is empty (exits `0` in ~2 seconds).
   - Runs fail-safe Stage 3 Google Doc application prep per overflow batch (`regektai-prep-YYYY-MM-DD-overflow-HHMM`).
3. **Serverless GCP Deployment (`deploy/gcp_deploy.sh`):**
   - Reuses the exact same Docker image and Secret Manager bindings in a lightweight second serverless **Cloud Run Job** (`regektai-drain-job`, `512Mi / 1 CPU`, `args: ["drain-overflow", "--send-live"]`, `max-retries=0`), avoiding extra Docker builds or widened IAM permissions (`roles/run.invoker` suffices) and scaling to zero immediately after each run.
   - Triggered hourly at `:45` from `09:45` to `23:45` UK (`45 9-23 * * *`, `Europe/London`, clean `00:00-08:59` blackout avoiding `07:30` main runs) by a second **Cloud Scheduler managed cron job** (`regektai-overflow-drain`, within GCP's 3-job free tier), paired with a 5-minute spacing grace window (`1h 55m` effective floor for `2.0h` spacing).

## 3. Consequences

- **Positive:** Zero dropped leads on high-volume runs, zero opportunity-cost delay on small batches (1-10 roles), clean inbox pacing (`<= 10` roles/email, `>= 2h` apart), and £0.00 incremental GCP cost (2nd Scheduler job + ~2s empty-queue checks stay well inside Cloud Run and Cloud Scheduler free tiers).
- **Verification:** Covered by `tests/test_overflow_queue.py` (100% offline with stubbed Gmail): verifies `< 2h` deferral, `>= 2h` top-10 batching, applied-company filtering, 1-role zero-minimum drain, and empty-queue silence.
