# RegektAI FinOps & Capacity Cost Report (17 Dec 2026)

## 1. One-Off Board Expansion Spend (Brave Search API)

Receipts verified from Gmail (`Brave Software, Inc.` via Stripe) during the `1,635 -> 4,870` verified board scale-up:

| Date (UTC) | Receipt | USD | GBP Charged | Note |
|---|---|---:|---:|---|
| 11 Dec 2026, 00:59 | `#2639-2128` | `$5.00` | `£4.03` | Initial top-up (balance `$10.00` incl. `$5` starter credit) |
| 16 Dec 2026, 13:39 | `#2886-3210` | `$5.00` | `£4.07` | Auto top-up after balance hit `$0.18` during board discovery |
| 16 Dec 2026, 14:10 | `#2923-1363` | `$5.00` | `£4.07` | Final top-up after hitting `$0.00` during 851-query drain (new balance `$5.00`) |
| **Total Paid** | **3 top-ups** | **`$15.00`** | **`£12.17`** | **`$10.00` (`£8.14`) specifically for the 16 Dec expansion sprint** |

- **Estimated remaining Brave balance:** `~$4.80 - $5.00` as of `17 Dec 2026`.

## 2. Observed Cloud Run Telemetry (4,870 Boards / 24 Connectors)

From live `europe-west2` `regektai-job` (`2 vCPU / 2Gi RAM`) logs on `17 Dec 2026`:

- **One-time backlog runs (`05:51` & `07:30` UK):** `450s` (`7.5 min`, `500` JDs verified) and `477s` (`8.0 min`, `376` JDs verified) clearing the initial ~3,200 newly added boards into Firestore `seen_jobs`.
- **Steady-state intraday runs (`09:30`, `11:30`, `13:30` UK):** `317s`, `372s`, `332s` -> **average `340.2s` (`5.67 min`) per crawl**, verifying `2` to `20` newly posted JDs per run.

## 3. Updated Daily & Monthly Run-Rate (`1 USD = 0.7837 GBP`)

Schedule: `1` daily run (`07:30 UK`) + `10` bi-hourly intraday sweeps (`1,5,9,11,13,15,17,19,21,23:30 UK`) = **`11` full runs/day**, plus `15` hourly overflow drain checks (`regektai-drain-job`) and the scale-to-zero `regektai-whatsapp-webhook` service.

| Component | Monthly Volume | Daily Cost | Monthly Cost (Net) |
|---|---|---:|---:|
| **GCP Cloud Run Compute** (`2 vCPU / 2Gi`) | `228,132` vCPU-s (`180k` free -> `48,132` billable); `228,132` GiB-s (`360k` free -> `0` billable) | `£0.030` | **`£0.91`** *(gross `£4.74` without Always Free)* |
| **OpenAI `gpt-6-luna:low` Verifier** | ~100 new JDs/day steady state (~`$0.0202`/100 JDs) | `£0.016` | **`£0.47`** |
| **Firestore, Cloud Scheduler, Secret Manager, WhatsApp Webhook & Test Number** | Within GCP Always Free tiers & free Meta sandbox number | `£0.000` | **`£0.00`** |
| **Brave Search API (`web_search_direct`)** | `4` queries/run x `11` runs/day = `1,320` queries/month (`$5`/1k) | `£0.172` | **`£5.17`** |
| **Total (Current 11x/day Brave)** | **All services combined** | **`£0.22/day`** | **`~£6.55/month`** |

## 4. Recommended Cost Optimisation

Restricting paid search connectors (`web_search_direct` and `google_jobs`) to the scheduled `07:30 UK` daily run while letting the 10 bi-hourly `--slot intraday` sweeps crawl the 4,870 free direct ATS endpoints reduces Brave usage from `1,320` to `120` queries/month (`£0.47/month`), bringing total platform run-rate down to **`~£1.85/month` (`£0.06/day`)**.
