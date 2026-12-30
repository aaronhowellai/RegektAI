# ADR-006: Telemetry Dashboard Latency Optimization, Pre-Compiled Registry & Stale-While-Revalidate Caching

- **Status:** Accepted & Deployed
- **Date:** 2026-12-30
- **Extends:** ADR-000, ADR-005 (architecture scale hardening)

## 1. Context

Live `curl -w` profiling against `https://regekt.mazago.io` showed that visitors experienced a long `Loading telemetry...` wait state (`{!error && !metrics && <div className="state-box">Loading telemetry...</div>}` in `dashboard/src/App.tsx`) whenever a scale-to-zero Cloud Run container booted cold or whenever the 120-second `_METRICS_CACHE` TTL expired:

- **Cold `GET /` HTML shell:** `4.83 s` (`4.81 s` TTFB)
- **Cold / cache-miss `GET /api/metrics`:** `5.83 s` (`5.78 s` TTFB, `71,653 B` uncompressed)
- **Cold end-to-end time to graphics (`/` + JS/CSS + `/api/metrics`):** `~10.91 s`
- **Warm cache hit `GET /api/metrics` (5-run average):** `193.7 ms` (`71,653 B` uncompressed)

Root-cause profiling of `src/regektai/dashboard_api.py` and `Dockerfile.dashboard` identified six compounding bottlenecks:

1. **Serial blocking I/O on the request path:** `build_dashboard_metrics()` executed `boards.yaml` parsing, Firestore `regektai_seen_jobs` streaming (`2,270` docs), ECB FX lookup (`frankfurter.app`), Firestore `run_telemetry` lookup, and Cloud Scheduler REST lookup sequentially on the request thread.
2. **Pure-Python YAML parsing of 4,870 boards:** `load_board_registry()` parsed `config/boards.yaml` via pure-Python `yaml.SafeLoader` on every cache miss (`462 ms` locally, `>1.5 s` on 1 vCPU Cloud Run) with no in-memory caching.
3. **Suboptimal Firestore field-mask projection & duplicate clients:** `_load_firestore_records()` used `.select([...])` across 6 fields (`541 ms` vs `191 ms` for full `.stream()` on small documents) and instantiated a separate `firestore.Client()` from `_load_live_telemetry_cost_usd()`.
4. **Blocking TTL expiry:** Once the 120-second `_METRICS_CACHE` TTL elapsed, the next visitor blocked synchronously on a full rebuild instead of receiving the cached snapshot while refreshing asynchronously.
5. **Cold-start bytecode compilation:** `Dockerfile.dashboard` set `PYTHONDONTWRITEBYTECODE=1`, forcing Python to recompile application modules from source on every scale-to-zero boot.
6. **Uncompressed payloads:** Neither `/api/metrics` (`71.7 KB`) nor the Vite JS/CSS bundles (`246.9 KB`) were served with HTTP gzip compression or `Cache-Control` headers.

## 2. Decision

Optimize the read-only FastAPI telemetry backend (`src/regektai/dashboard_api.py`) and container build (`Dockerfile.dashboard`) while preserving zero idle cost (scale-to-zero Cloud Run, no `min-instances=1`) and strict read-only Firestore semantics:

1. **Build-Time Registry Pre-Compilation + Mtime Cache (`_load_boards_cached`):**
   - `Dockerfile.dashboard` compiles `config/boards.yaml` into a sibling `config/boards.json` during Docker build (`json.loads` runs in `1.7 ms` locally vs `462 ms` for pure-Python PyYAML, `265x` faster; `37.3 ms` on 1 vCPU Cloud Run).
   - `_load_boards_cached()` prefers `boards.json` when its `mtime >= boards.yaml` and caches the parsed `list[BoardTarget]` in memory keyed by `(path, mtime)`, keeping `config/boards.yaml` as the sole git-tracked source of truth.
2. **Concurrent External I/O + Shared Firestore Client:**
   - Reuse a single thread-safe `firestore.Client` singleton per project (`_get_firestore_client`).
   - Replace `.select([...]).stream()` with `.stream()` on `regektai_seen_jobs` (`~2.8x` faster).
   - Run Firestore records, live FX, telemetry cost, and scheduler metadata concurrently via `ThreadPoolExecutor(max_workers=4)` while parsing local benchmark JSON and prompt YAML on the main thread.
   - Cap non-critical scheduler metadata retries (`max_retries=0`, `timeout=2.0s`) and emit structured `metrics_built` component timings to `uvicorn.error` logs.
3. **Startup Pre-Warm, Single-Flight Cold Join & Stale-While-Revalidate (SWR):**
   - FastAPI `lifespan` eagerly initializes the Firestore client under Cloud Run Startup CPU Boost (`--cpu-boost`) and kicks off a daemon background refresh (`_trigger_background_refresh`).
   - Cold requests arriving before warm-up completes join the single in-flight `threading.Event` instead of triggering duplicate Firestore scans.
   - After `_METRICS_TTL_SECONDS` (`120 s`) elapses, `_get_cached_metrics()` returns the cached snapshot immediately and refreshes asynchronously in the background, eliminating post-TTL request stalls.
   - All caching and startup pre-warming remain bypassed under `PYTEST_CURRENT_TEST` so unit tests stay deterministic and offline.
4. **Transport Compression, Caching Headers & Pre-Compiled Bytecode:**
   - Register `GZipMiddleware(minimum_size=500)` on FastAPI and return `Cache-Control: public, max-age=60, stale-while-revalidate=300` on `GET /api/metrics`.
   - Remove `PYTHONDONTWRITEBYTECODE=1` and run `python -m compileall -q /app/src` in `Dockerfile.dashboard`.
5. **Delayed Frontend Loading Threshold (`250 ms`):**
   - Defer rendering `<div className="state-box" role="status">Loading telemetry...</div>` in `dashboard/src/App.tsx` by `250 ms` (`LOADING_DELAY_MS`). Warm visits (`~81 ms`) never flash a loading box, while cold boots (`~0.96 s`) and slow mobile connections still show clear loading feedback.

## 3. Verified Results (Live `curl -w` Before vs. After on `https://regekt.mazago.io`)

**Headline metric (Total time from click to rendered charts):**
- **Before (cold / cache-expiry):** **`10.91 s`** (`4.83 s` HTML shell + `0.25 s` JS/CSS + `5.83 s` `/api/metrics`)
- **After (cold, after 35m scale-to-zero idle):** **`1.35 s`** (`-87.6%`, `8.1x` faster)
- **After (warm browser average, HTTP/2 keep-alive):** **`0.33 s`** (`-97.0%` vs cold baseline; `Loading telemetry...` visible for `81 ms`)

| Metric | Before | After | Improvement |
|---|---:|---:|---:|
| **Total time from click to rendered charts (cold)** | `10.91 s` | **`1.35 s`** | **-87.6%** (`8.1x` faster) |
| **Total time from click to rendered charts (warm avg, HTTP/2)** | `0.58 s` | **`0.33 s`** | **-43.1%** |
| **Cold `GET /` HTML shell** | `4.83 s` | **`0.18-0.30 s`** | **-93.8% to -96.3%** |
| **Cold `GET /api/metrics` (`Loading telemetry...`)** | `5.83 s` | **`0.96 s`** (post-35m idle) | **-83.5%** (`6.1x` faster) |
| **Cache-TTL-expiry `GET /api/metrics`** | `5.83 s` | **`0.08 s`** (HTTP/2 SWR) | **-98.6%** (`72x` faster) |
| **Warm `GET /api/metrics` (5-run avg, HTTP/2 keep-alive)** | `193.7 ms` (fresh TLS) | **`80.8 ms`** (`177 ms` fresh TLS; `~18 ms` server) | **-58.3% browser RTT** |
| **`/api/metrics` transfer size** | `71,653 B` | **`31,005 B`** (gzip) | **-56.7%** |
| **Frontend JS + CSS bundle transfer size** | `246,955 B` | **`75,456 B`** (gzip) | **-69.4%** |

## 4. Consequences & Trade-Offs

- **Positive:** Cuts total time from click to rendered charts from `10.91 s` down to `1.35 s` cold (`0.33 s` warm browser average) and eliminates cache-expiry stalls (`5.83 s -> 0.08 s` over HTTP/2) at `£0.00` incremental GCP cost (preserving scale-to-zero Cloud Run and strictly read-only Firestore access).
- **Trade-Off (Eventual Freshness):** Under Stale-While-Revalidate, the first request after the 120-second TTL expires receives the previous snapshot (at most ~2 minutes old) while the background thread updates the cache for subsequent requests. Because upstream crawl jobs run every 2 hours, 2-minute staleness is imperceptible.
- **Verification:** Covered by `tests/test_regektai_phase1.py` (`test_dashboard_api_metrics_endpoint` verifying gzip encoding and `Cache-Control: stale-while-revalidate`; `test_dashboard_api_swr_and_boards_cache` verifying mtime cache reuse, `boards.json` fast path bypassing PyYAML, and non-blocking SWR serving). Full suite passes (`172 passed`).
