"""Read-only FastAPI telemetry backend for the RegektAI React dashboard.

Serves dynamically computed metrics from config, boards.yaml, scorer constants,
run logs / SQLite / Firestore state, OpenRouter benchmark results, and live FX rates.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
import threading
from typing import Any

from fastapi import FastAPI, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import yaml

from regektai.config import RegektConfig, load_config
from regektai.crawler import BoardTarget, load_board_registry
from regektai.http_transport import HttpTransport, HttpTransportError
from regektai.scorer import KO_PENALTIES, RUBRIC_WEIGHTS

VERTICAL_META: dict[str, dict[str, str]] = {
    "previous_job_parity": {
        "label": "Previous-Job-Parity",
        "description": "AI automation, workflow platforms, and developer tools",
    },
    "junior_ai": {
        "label": "Early-Career UK",
        "description": "Junior and early-career UK AI, fintech, and product engineering",
    },
    "ai_startup": {
        "label": "AI-Native Startups",
        "description": "Applied AI, forward-deployed, and full-stack LLM product teams",
    },
}

_FX_CACHE: dict[str, Any] = {"rate": None, "fetched_at": 0.0, "source": "fallback"}
_FX_TTL_SECONDS = 6 * 3600
_FIRESTORE_CACHE: dict[str, Any] = {"records": None, "fetched_at": 0.0, "source": ""}
_FIRESTORE_TTL_SECONDS = 60.0
_SCHEDULER_CACHE: dict[str, Any] = {"summary": None, "fetched_at": 0.0}
_SCHEDULER_TTL_SECONDS = 300.0
_TELEMETRY_CACHE: dict[str, Any] = {"cost_per_100_usd": None, "fetched_at": 0.0}
_TELEMETRY_TTL_SECONDS = 60.0
_METRICS_CACHE: dict[str, Any] = {"response": None, "fetched_at": 0.0}
_METRICS_TTL_SECONDS = 120.0
_BOARDS_CACHE: dict[tuple[str, float], list[BoardTarget]] = {}
_FIRESTORE_CLIENTS: dict[str, Any] = {}
_FIRESTORE_CLIENT_LOCK = threading.Lock()
_REFRESH_LOCK = threading.Lock()
_REFRESH_EVENT: threading.Event | None = None
_LOGGER = logging.getLogger("uvicorn.error")


def _get_firestore_client(project: str | None) -> Any:
    """Return a cached Cloud Firestore client per project to avoid repeated gRPC/TLS handshakes."""
    key = project or ""
    client = _FIRESTORE_CLIENTS.get(key)
    if client is not None:
        return client
    with _FIRESTORE_CLIENT_LOCK:
        client = _FIRESTORE_CLIENTS.get(key)
        if client is None:
            from google.cloud import firestore  # type: ignore[import-untyped]

            client = firestore.Client(project=project or None)
            _FIRESTORE_CLIENTS[key] = client
        return client


def _load_boards_cached(boards_path: Path) -> list[BoardTarget]:
    """Load boards registry with mtime-keyed cache and pre-compiled JSON fast path (~250x faster than PyYAML)."""
    json_path = boards_path.with_suffix(".json")
    use_json = False
    try:
        yaml_mtime = boards_path.stat().st_mtime
        if json_path.exists() and json_path.stat().st_mtime >= yaml_mtime:
            use_json = True
            cache_key = (str(json_path.resolve()), json_path.stat().st_mtime)
        else:
            cache_key = (str(boards_path.resolve()), yaml_mtime)
    except OSError:
        return load_board_registry(boards_path)
    cached = _BOARDS_CACHE.get(cache_key)
    if cached is not None:
        return cached
    if use_json:
        raw = json.loads(json_path.read_text(encoding="utf-8"))
        entries = raw.get("boards", []) if isinstance(raw, dict) else []
        boards = [
            BoardTarget(
                company=str(item["company"]),
                ats=str(item["ats"]),
                slug=str(item["slug"]),
                vertical=str(item.get("vertical", "ai_startup")),
                url=str(item.get("url", "")),
                gateway_company=bool(item.get("gateway_company", False)),
            )
            for item in entries
        ]
    else:
        boards = load_board_registry(boards_path)
    _BOARDS_CACHE.clear()
    _BOARDS_CACHE[cache_key] = boards
    return boards


class VerticalMetric(BaseModel):
    key: str
    label: str
    description: str
    boards_count: int
    returned_count: int
    screened_count: int
    avg_score: float | None
    share_pct: float


class ConnectorMetric(BaseModel):
    ats: str
    boards_count: int
    returned_count: int
    companies: list[str]


class ModelEvalRow(BaseModel):
    model_label: str
    model_id: str
    reasoning_effort: str
    role: str
    composite_quality: float
    gate_f1_70: float
    hard_ko_leak_rate: float
    fp_rescue_rate: float
    band_accuracy: float
    spearman_rho: float
    borderline_flip_rate: float
    schema_compliance: float
    cost_per_100_usd: float
    p50_latency_s: float
    p95_latency_s: float
    pareto_cost: bool


class RubricComponent(BaseModel):
    key: str
    label: str
    weight: float


class KORule(BaseModel):
    rule: str
    penalty: float


class PolicyRuleItem(BaseModel):
    title: str
    detail: str
    badge: str


class DashboardMetricsResponse(BaseModel):
    generated_at: str
    data_source: str
    fx_usd_to_gbp: float
    fx_source: str
    lead_model_label: str
    backup_model_label: str
    lead_cost_per_100_usd: float
    backup_cost_per_100_usd: float
    min_score_threshold: float
    daily_cap: int
    max_llm_candidates_per_run: int
    schedule_summary: str
    allowed_locations: list[str]
    total_boards: int
    total_connectors: int
    total_screened_jds: int
    total_returned_jds: int
    pass_rate_pct: float
    avg_returned_score: float | None
    verticals: list[VerticalMetric]
    connectors: list[ConnectorMetric]
    rubric_weights: list[RubricComponent]
    ko_penalties: list[KORule]
    fp_rescue_rules: list[PolicyRuleItem]
    hard_ko_rules: list[PolicyRuleItem]
    model_evals: list[ModelEvalRow]


def get_usd_to_gbp_rate() -> tuple[float, str]:
    """Return live ECB USD->GBP rate (cached 6h), env override, or safe fallback."""
    env_rate = os.getenv("REGEKTAI_FX_USD_GBP", "").strip()
    if env_rate:
        try:
            return float(env_rate), "env:REGEKTAI_FX_USD_GBP"
        except ValueError:
            pass

    now = time.monotonic()
    if _FX_CACHE["rate"] is not None and (now - float(_FX_CACHE["fetched_at"])) < _FX_TTL_SECONDS:
        return float(_FX_CACHE["rate"]), str(_FX_CACHE["source"])

    try:
        with HttpTransport(max_retries=1) as client:
            payload = client.get_json("https://api.frankfurter.app/latest?from=USD&to=GBP", timeout=4.0)
        rate = float(payload["rates"]["GBP"])
        _FX_CACHE.update({"rate": rate, "fetched_at": now, "source": "ECB (frankfurter.app)"})
        return rate, "ECB (frankfurter.app)"
    except (HttpTransportError, KeyError, ValueError, TypeError, OSError):
        fallback = float(_FX_CACHE["rate"] or 0.79)
        return fallback, "cached_fallback"


def _load_active_config(root: Path) -> RegektConfig:
    for rel in ("config/local.yaml", "config/regektai.example.yaml"):
        p = root / rel
        if p.exists():
            return load_config(p)
    return RegektConfig()


def _infer_ats_from_url(url: str) -> str:
    low = (url or "").lower()
    for token, ats in (
        ("ashbyhq.com", "ashby"),
        ("greenhouse.io", "greenhouse"),
        ("lever.co", "lever"),
        ("workable.com", "workable"),
        ("pinpointhq.com", "pinpoint"),
        ("smartrecruiters.com", "smartrecruiters"),
        ("teamtailor.com", "teamtailor"),
        ("recruitee.com", "recruitee"),
        ("personio.", "personio"),
        ("rippling.com", "rippling"),
        ("bamboohr.com", "bamboohr"),
        ("myworkdayjobs.com", "workday"),
        ("breezy.hr", "breezy"),
        ("gem.com", "gem"),
        ("polymer.co", "polymer"),
    ):
        if token in low:
            return ats
    return "other"


def _load_firestore_records(
    cfg: RegektConfig, company_to_board: dict[str, BoardTarget]
) -> tuple[list[dict[str, Any]], str] | None:
    """Load live production telemetry from Cloud Firestore regektai_seen_jobs (cached 60s)."""
    if os.getenv("PYTEST_CURRENT_TEST") or os.getenv("REGEKTAI_DASHBOARD_OFFLINE", "").strip() == "1":
        return None
    project = (
        os.getenv("REGEKTAI_GCP_PROJECT", "").strip()
        or os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
        or os.getenv("GCP_PROJECT", "").strip()
        or (cfg.gcp_project if hasattr(cfg, "gcp_project") and cfg.gcp_project else "")
    )
    now = time.monotonic()
    if _FIRESTORE_CACHE["records"] is not None and (now - float(_FIRESTORE_CACHE["fetched_at"])) < _FIRESTORE_TTL_SECONDS:
        return list(_FIRESTORE_CACHE["records"]), str(_FIRESTORE_CACHE["source"])
    try:
        client = _get_firestore_client(project or None)
        docs = list(client.collection("regektai_seen_jobs").stream())
        if not docs:
            return None
        threshold = float(cfg.filtering.min_score_threshold)
        records: list[dict[str, Any]] = []
        for snap in docs:
            row = snap.to_dict() or {}
            comp = str(row.get("company") or "")
            board = company_to_board.get(comp.lower())
            raw_v = str(row.get("vertical") or (board.vertical if board else "ai_startup"))
            norm_v = "previous_job_parity" if raw_v == "gds_parity" else raw_v
            score = float(row.get("adjusted_score") or row.get("score") or 0.0)
            verdict = str(row.get("verdict") or "").upper()
            returned = bool(row.get("sent_in_email")) or (verdict != "SKIP" and score >= threshold)
            ats = board.ats if board else _infer_ats_from_url(str(row.get("url") or ""))
            records.append(
                {
                    "company": comp,
                    "vertical": norm_v,
                    "ats": ats,
                    "score": score,
                    "returned": returned,
                }
            )
        source_label = f"firestore (regektai_seen_jobs: {len(records)})"
        _FIRESTORE_CACHE.update({"records": records, "fetched_at": now, "source": source_label})
        return records, source_label
    except Exception:
        return None


def _load_run_records(
    root: Path, boards: list[BoardTarget], cfg: RegektConfig | None = None
) -> tuple[list[dict[str, Any]], str]:
    """Load real evaluated job records from Cloud Firestore, run logs, or SQLite (never fabricates rows)."""
    company_to_board = {b.company.lower(): b for b in boards}

    # 0. Prefer live Cloud Firestore production telemetry when available (skipped in pytest/offline)
    if cfg is not None:
        fs_res = _load_firestore_records(cfg, company_to_board)
        if fs_res is not None:
            return fs_res

    # 1. Prefer structured JSONL run logs if present
    log_dir = root / "data" / "private" / "logs"
    jsonl_files = sorted(log_dir.glob("*.jsonl")) if log_dir.exists() else []
    records: list[dict[str, Any]] = []
    for jf in jsonl_files:
        for line in jf.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            comp = str(row.get("company") or "")
            board = company_to_board.get(comp.lower())
            raw_v = str(row.get("vertical") or (board.vertical if board else "ai_startup"))
            norm_v = "previous_job_parity" if raw_v == "gds_parity" else raw_v
            records.append(
                {
                    "company": comp,
                    "vertical": norm_v,
                    "ats": board.ats if board else "other",
                    "score": float(row.get("adjusted_score") or row.get("effective_score") or 0.0),
                    "returned": bool(row.get("included_in_digest"))
                    or (str(row.get("verdict") or "") != "SKIP" and float(row.get("adjusted_score") or 0.0) >= 70.0),
                }
            )
    if records:
        return records, f"run_logs ({len(jsonl_files)} file{'s' if len(jsonl_files) != 1 else ''})"

    # 2. Fall back to local SQLite seen_jobs table if present
    db_path = root / "data" / "private" / "regektai.db"
    if db_path.exists():
        try:
            with sqlite3.connect(db_path) as conn:
                conn.row_factory = sqlite3.Row
                cols = {r[1] for r in conn.execute("PRAGMA table_info(seen_jobs)").fetchall()}
                if {"company", "score", "verdict", "sent_in_digest"}.issubset(cols):
                    rows = conn.execute("SELECT company, score, verdict, sent_in_digest FROM seen_jobs").fetchall()
                    for r in rows:
                        comp = str(r["company"] or "")
                        board = company_to_board.get(comp.lower())
                        records.append(
                            {
                                "company": comp,
                                "vertical": board.vertical if board else "ai_startup",
                                "ats": board.ats if board else "other",
                                "score": float(r["score"] or 0.0),
                                "returned": bool(r["sent_in_digest"]) or str(r["verdict"] or "") != "SKIP",
                            }
                        )
            if records:
                return records, "sqlite (seen_jobs)"
        except sqlite3.Error:
            pass

    return [], "board_registry_only"


def _load_policy_rules_from_prompt(root: Path) -> tuple[list[PolicyRuleItem], list[PolicyRuleItem]]:
    """Load FP rescue & Hard KO rule metadata from the versioned verifier prompt YAML (single source of truth)."""
    prompt_path = Path(__file__).resolve().parent / "prompts" / "verifier_v1.yaml"
    if not prompt_path.exists():
        prompt_path = root / "src" / "regektai" / "prompts" / "verifier_v1.yaml"
    raw = yaml.safe_load(prompt_path.read_text(encoding="utf-8")) if prompt_path.exists() else {}
    fp_items: list[PolicyRuleItem] = []
    for entry in raw.get("fp_rescue_rules") or []:
        fp_items.append(
            PolicyRuleItem(
                title=str(entry.get("title", "")),
                detail=str(entry.get("detail", "")),
                badge=str(entry.get("badge", "Rescued")),
            )
        )
    ko_items: list[PolicyRuleItem] = []
    for entry in raw.get("hard_ko_rules") or []:
        pkeys = entry.get("penalty_keys") or []
        if pkeys:
            vals = [int(KO_PENALTIES[k]) for k in pkeys if k in KO_PENALTIES]
            if len(vals) >= 2:
                badge = f"-{min(vals)} to -{max(vals)} pts · <= 40"
            elif len(vals) == 1:
                badge = f"-{vals[0]} pts · <= 40"
            else:
                badge = "Hard cap <= 40"
        else:
            badge = str(entry.get("badge", "Hard cap <= 40"))
        ko_items.append(
            PolicyRuleItem(
                title=str(entry.get("title", "")),
                detail=str(entry.get("detail", "")),
                badge=badge,
            )
        )
    return fp_items, ko_items


def _load_live_telemetry_cost_usd(cfg: RegektConfig) -> float | None:
    """Optional live rolling cost/100 jobs from Firestore regektai_meta/run_telemetry (60s cache)."""
    if os.getenv("PYTEST_CURRENT_TEST") or os.getenv("REGEKTAI_DASHBOARD_OFFLINE", "").strip() == "1":
        return None
    now = time.monotonic()
    if _TELEMETRY_CACHE["fetched_at"] and (now - float(_TELEMETRY_CACHE["fetched_at"])) < _TELEMETRY_TTL_SECONDS:
        return _TELEMETRY_CACHE["cost_per_100_usd"]
    try:
        project = (
            os.getenv("REGEKTAI_GCP_PROJECT", "").strip()
            or os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
            or os.getenv("GCP_PROJECT", "").strip()
            or None
        )
        snap = _get_firestore_client(project).collection("regektai_meta").document("run_telemetry").get()
        if snap.exists:
            data = snap.to_dict() or {}
            val = data.get("rolling_cost_per_100_usd")
            if val is not None and float(val) > 0:
                _TELEMETRY_CACHE.update({"cost_per_100_usd": float(val), "fetched_at": now})
                return float(val)
    except Exception:
        pass
    _TELEMETRY_CACHE.update({"cost_per_100_usd": None, "fetched_at": now})
    return None


def _load_live_scheduler_summary(cfg: RegektConfig) -> str | None:
    """Read live GCP Cloud Scheduler crons for regektai-* jobs (5m cache, offline-safe)."""
    if os.getenv("PYTEST_CURRENT_TEST") or os.getenv("REGEKTAI_DASHBOARD_OFFLINE", "").strip() == "1":
        return None
    now = time.monotonic()
    if _SCHEDULER_CACHE["summary"] is not None and (now - float(_SCHEDULER_CACHE["fetched_at"])) < _SCHEDULER_TTL_SECONDS:
        return str(_SCHEDULER_CACHE["summary"])
    project = (
        os.getenv("REGEKTAI_GCP_PROJECT", "").strip()
        or os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
        or os.getenv("GCP_PROJECT", "").strip()
    )
    if not project:
        return None
    region = os.getenv("REGEKTAI_GCP_REGION", "europe-west2").strip() or "europe-west2"
    try:
        import google.auth  # type: ignore[import-untyped]
        from google.auth.transport.requests import Request as AuthRequest  # type: ignore[import-untyped]

        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        creds.refresh(AuthRequest())
        url = f"https://cloudscheduler.googleapis.com/v1/projects/{project}/locations/{region}/jobs"
        with HttpTransport(max_retries=0) as client:
            payload = client.get_json(url, headers={"Authorization": f"Bearer {creds.token}"}, timeout=2.0)
        parts = []
        for j in payload.get("jobs", []) or []:
            name = str(j.get("name", "")).rsplit("/", 1)[-1]
            if name.startswith("regektai-") and str(j.get("state", "")) == "ENABLED":
                parts.append(f"{name.removeprefix('regektai-')}: {j.get('schedule', '')}")
        if parts:
            summary = " | ".join(sorted(parts)) + f" ({cfg.timezone})"
            _SCHEDULER_CACHE.update({"summary": summary, "fetched_at": now})
            return summary
    except Exception:
        pass
    _SCHEDULER_CACHE.update({"summary": "", "fetched_at": now})
    return None


def _load_benchmark_rows(root: Path, cfg: RegektConfig) -> list[ModelEvalRow]:
    summary_path = root / "output" / "benchmarks" / "latest_summary.json"
    if not summary_path.exists():
        summary_path = root / "config" / "benchmarks_latest_summary.json"
    if not summary_path.exists():
        return []
    raw = json.loads(summary_path.read_text(encoding="utf-8"))
    lead_label = f"{cfg.llm_verifier.model}:{cfg.llm_verifier.reasoning_effort}"
    backup_short = cfg.llm_verifier.backup_model.split("/")[-1]
    backup_label = f"{backup_short}:{cfg.llm_verifier.backup_reasoning_effort}"

    out: list[ModelEvalRow] = []
    for item in raw:
        lbl = str(item.get("model_label", ""))
        if lbl == lead_label:
            role = "Lead Agent"
        elif lbl == backup_label:
            role = "Backup Agent"
        else:
            role = "Benchmarked"
        out.append(
            ModelEvalRow(
                model_label=lbl,
                model_id=str(item.get("model_id", "")),
                reasoning_effort=str(item.get("reasoning_effort", "")),
                role=role,
                composite_quality=float(item.get("composite_quality", 0.0)),
                gate_f1_70=float(item.get("gate_f1_70", 0.0)),
                hard_ko_leak_rate=float(item.get("hard_ko_leak_rate", 0.0)),
                fp_rescue_rate=float(item.get("fp_rescue_rate", 0.0)),
                band_accuracy=float(item.get("band_accuracy", 0.0)),
                spearman_rho=float(item.get("spearman_rho", 0.0)),
                borderline_flip_rate=float(item.get("borderline_flip_rate", 0.0)),
                schema_compliance=float(item.get("schema_compliance", 0.0)),
                cost_per_100_usd=float(item.get("cost_per_100_usd", 0.0)),
                p50_latency_s=float(item.get("p50_latency_s", 0.0)),
                p95_latency_s=float(item.get("p95_latency_s", 0.0)),
                pareto_cost=bool(item.get("pareto_cost", False)),
            )
        )
    out.sort(key=lambda r: r.composite_quality, reverse=True)
    return out


def build_dashboard_metrics(root: Path | None = None) -> DashboardMetricsResponse:
    t0 = time.perf_counter()
    repo_root = root or Path.cwd()
    cfg = _load_active_config(repo_root)
    t_b0 = time.perf_counter()
    boards = _load_boards_cached(repo_root / "config" / "boards.yaml")
    boards_ms = (time.perf_counter() - t_b0) * 1000.0

    def _timed(fn, *args, **kwargs):
        s = time.perf_counter()
        res = fn(*args, **kwargs)
        return res, (time.perf_counter() - s) * 1000.0

    # Run external I/O (Firestore stream, ECB FX, telemetry doc, Cloud Scheduler) concurrently
    with ThreadPoolExecutor(max_workers=4) as pool:
        fut_records = pool.submit(_timed, _load_run_records, repo_root, boards, cfg)
        fut_fx = pool.submit(_timed, get_usd_to_gbp_rate)
        fut_cost = pool.submit(_timed, _load_live_telemetry_cost_usd, cfg)
        fut_sched = pool.submit(_timed, _load_live_scheduler_summary, cfg)

        model_evals = _load_benchmark_rows(repo_root, cfg)
        fp_rules, ko_policy_rules = _load_policy_rules_from_prompt(repo_root)

        (records, data_source), fs_ms = fut_records.result()
        (fx_rate, fx_source), fx_ms = fut_fx.result()
        live_cost, cost_ms = fut_cost.result()
        live_sched, sched_ms = fut_sched.result()

    _LOGGER.info(
        "metrics_built total_ms=%.1f boards_ms=%.1f firestore_ms=%.1f fx_ms=%.1f cost_ms=%.1f sched_ms=%.1f",
        (time.perf_counter() - t0) * 1000.0,
        boards_ms,
        fs_ms,
        fx_ms,
        cost_ms,
        sched_ms,
    )

    lead_label = f"{cfg.llm_verifier.model}:{cfg.llm_verifier.reasoning_effort}"
    backup_short = cfg.llm_verifier.backup_model.split("/")[-1]
    backup_label = f"{backup_short}:{cfg.llm_verifier.backup_reasoning_effort}"

    eval_by_label = {m.model_label: m for m in model_evals}
    lead_cost_usd = live_cost if live_cost is not None else (eval_by_label[lead_label].cost_per_100_usd if lead_label in eval_by_label else 0.0)
    backup_cost_usd = eval_by_label[backup_label].cost_per_100_usd if backup_label in eval_by_label else 0.0

    # Vertical breakdown
    boards_by_v = Counter(b.vertical for b in boards)
    screened_by_v: dict[str, int] = defaultdict(int)
    returned_by_v: dict[str, int] = defaultdict(int)
    scores_by_v: dict[str, list[float]] = defaultdict(list)

    for rec in records:
        v = rec["vertical"]
        screened_by_v[v] += 1
        if rec["returned"]:
            returned_by_v[v] += 1
            scores_by_v[v].append(rec["score"])

    total_screened = len(records)
    total_returned = sum(returned_by_v.values())
    all_returned_scores = [s for lst in scores_by_v.values() for s in lst]
    avg_returned_score = round(sum(all_returned_scores) / len(all_returned_scores), 1) if all_returned_scores else None
    pass_rate_pct = round((total_returned / total_screened) * 100.0, 1) if total_screened else 0.0

    denom = total_returned if total_returned > 0 else len(boards)
    vertical_rows: list[VerticalMetric] = []
    for v_key, meta in VERTICAL_META.items():
        v_ret = returned_by_v[v_key]
        v_boards = boards_by_v[v_key]
        v_scores = scores_by_v[v_key]
        share = ((v_ret if total_returned > 0 else v_boards) / denom * 100.0) if denom else 0.0
        vertical_rows.append(
            VerticalMetric(
                key=v_key,
                label=meta["label"],
                description=meta["description"],
                boards_count=v_boards,
                returned_count=v_ret,
                screened_count=screened_by_v[v_key],
                avg_score=round(sum(v_scores) / len(v_scores), 1) if v_scores else None,
                share_pct=round(share, 1),
            )
        )

    # Connector breakdown
    companies_by_ats: dict[str, list[str]] = defaultdict(list)
    for b in boards:
        companies_by_ats[b.ats].append(b.company)
    returned_by_ats = Counter(rec["ats"] for rec in records if rec["returned"])
    connector_rows = [
        ConnectorMetric(
            ats=ats,
            boards_count=len(comps),
            returned_count=returned_by_ats.get(ats, 0),
            companies=sorted(comps),
        )
        for ats, comps in sorted(companies_by_ats.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    ]

    rubric_labels = {
        "core_skills": "Core Skills Match",
        "title_fit": "Target Title Fit",
        "secondary_skills": "Secondary Skills",
        "location": "UK / Regional Remote Fit",
    }
    rubric_rows = [
        RubricComponent(key=k, label=rubric_labels.get(k, k), weight=v)
        for k, v in RUBRIC_WEIGHTS.items()
    ]
    ko_rows = [KORule(rule=k, penalty=v) for k, v in KO_PENALTIES.items()]

    days = ", ".join(cfg.schedule.active_days)
    times = ", ".join(cfg.schedule.run_times_uk)
    schedule_summary = live_sched or f"{days} at {times} {cfg.timezone}"

    return DashboardMetricsResponse(
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        data_source=data_source,
        fx_usd_to_gbp=round(fx_rate, 4),
        fx_source=fx_source,
        lead_model_label=lead_label,
        backup_model_label=backup_label,
        lead_cost_per_100_usd=round(lead_cost_usd, 4),
        backup_cost_per_100_usd=round(backup_cost_usd, 4),
        min_score_threshold=cfg.filtering.min_score_threshold,
        daily_cap=cfg.filtering.daily_cap,
        max_llm_candidates_per_run=cfg.llm_verifier.max_llm_candidates_per_run,
        schedule_summary=schedule_summary,
        allowed_locations=cfg.filtering.allowed_locations,
        total_boards=len(boards),
        total_connectors=len(connector_rows),
        total_screened_jds=total_screened,
        total_returned_jds=total_returned,
        pass_rate_pct=pass_rate_pct,
        avg_returned_score=avg_returned_score,
        verticals=vertical_rows,
        connectors=connector_rows,
        rubric_weights=rubric_rows,
        ko_penalties=ko_rows,
        fp_rescue_rules=fp_rules,
        hard_ko_rules=ko_policy_rules,
        model_evals=model_evals,
    )


def _refresh_metrics_sync() -> DashboardMetricsResponse:
    resp = build_dashboard_metrics()
    _METRICS_CACHE.update({"response": resp, "fetched_at": time.monotonic()})
    return resp


def _trigger_background_refresh() -> threading.Event:
    """Start a single-flight background refresh if one is not already running."""
    global _REFRESH_EVENT
    with _REFRESH_LOCK:
        if _REFRESH_EVENT is not None and not _REFRESH_EVENT.is_set():
            return _REFRESH_EVENT
        ev = threading.Event()
        _REFRESH_EVENT = ev

        def _worker() -> None:
            try:
                _refresh_metrics_sync()
            except Exception:
                pass
            finally:
                ev.set()

        threading.Thread(target=_worker, name="regektai-metrics-warm", daemon=True).start()
        return ev


def _get_cached_metrics() -> DashboardMetricsResponse:
    """Serve cached metrics with startup pre-warm, single-flight cold wait, and stale-while-revalidate."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return build_dashboard_metrics()

    now = time.monotonic()
    cached = _METRICS_CACHE["response"]
    if cached is not None:
        if (now - float(_METRICS_CACHE["fetched_at"])) >= _METRICS_TTL_SECONDS:
            _trigger_background_refresh()
        return cached

    # Cold cache: join in-flight startup warm-up if present, otherwise trigger one and wait
    ev = _trigger_background_refresh()
    ev.wait(timeout=15.0)
    cached = _METRICS_CACHE["response"]
    if cached is not None:
        return cached
    return _refresh_metrics_sync()


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    if not os.getenv("PYTEST_CURRENT_TEST") and os.getenv("REGEKTAI_DASHBOARD_OFFLINE", "").strip() != "1":
        # Eagerly import Firestore client under Cloud Run Startup CPU Boost, then pre-warm metrics in background
        try:
            project = (
                os.getenv("REGEKTAI_GCP_PROJECT", "").strip()
                or os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
                or os.getenv("GCP_PROJECT", "").strip()
                or None
            )
            _get_firestore_client(project)
        except Exception:
            pass
        _trigger_background_refresh()
    yield


app = FastAPI(title="RegektAI Dashboard API", version="0.1.0", lifespan=_lifespan)
app.add_middleware(GZipMiddleware, minimum_size=500)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["GET"],
    allow_headers=["*"],
)


@app.get("/api/metrics", response_model=DashboardMetricsResponse, operation_id="getDashboardMetrics")
def get_dashboard_metrics(response: Response) -> DashboardMetricsResponse:
    """Return dynamic RegektAI telemetry, vertical/source distribution, rubric weights, and model evals."""
    response.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=300"
    return _get_cached_metrics()


@app.get("/api/health", operation_id="getHealth")
def get_health() -> dict[str, str]:
    """Return service health status."""
    return {"status": "ok"}


@app.get("/api/badge/{metric}", operation_id="getBadge")
def get_badge(metric: str) -> dict[str, Any]:
    """Return Shields.io dynamic endpoint JSON for live README badges."""
    m = _get_cached_metrics()
    if metric == "sources":
        return {"schemaVersion": 1, "label": "sources", "message": f"{m.total_boards:,} ({m.total_connectors} connectors)", "color": "0070c9", "cacheSeconds": 3600}
    if metric == "screened":
        return {"schemaVersion": 1, "label": "screened", "message": f"{m.total_returned_jds} / {m.total_screened_jds:,} ({m.pass_rate_pct}%)", "color": "2ea44f", "cacheSeconds": 3600}
    if metric == "avg_score":
        return {"schemaVersion": 1, "label": "avg score", "message": f"{m.avg_returned_score or 0}/100", "color": "2ea44f", "cacheSeconds": 3600}
    if metric == "cost":
        gbp = m.lead_cost_per_100_usd * m.fx_usd_to_gbp
        return {"schemaVersion": 1, "label": "cost / 100 jobs", "message": f"£{gbp:.3f}", "color": "0070c9", "cacheSeconds": 3600}
    raise HTTPException(status_code=404, detail="Unknown badge metric")


_DASHBOARD_DIST = Path(__file__).resolve().parents[2] / "dashboard" / "dist"
if not _DASHBOARD_DIST.exists():
    _DASHBOARD_DIST = Path.cwd() / "dashboard" / "dist"
if (_DASHBOARD_DIST / "assets").exists():
    app.mount("/assets", StaticFiles(directory=str(_DASHBOARD_DIST / "assets")), name="dashboard-assets")


@app.get("/", include_in_schema=False)
def serve_spa_root() -> FileResponse:
    index = _DASHBOARD_DIST / "index.html"
    if not index.exists():
        raise HTTPException(status_code=404, detail="Dashboard bundle not built")
    return FileResponse(str(index))


@app.get("/icon.svg", include_in_schema=False)
def serve_favicon_svg() -> FileResponse:
    icon = _DASHBOARD_DIST / "icon.svg"
    if not icon.exists():
        raise HTTPException(status_code=404, detail="Favicon not found")
    return FileResponse(str(icon), media_type="image/svg+xml")
