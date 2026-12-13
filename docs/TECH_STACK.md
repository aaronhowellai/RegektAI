# Tech Stack

- **Python:** Python 3.12 (Cloud Run container & CI) / Python 3.14 (local `.venv`, `requires-python >= 3.11`, managed via `uv` and root `pyproject.toml`).
- **Pipeline (`src/regektai/`):** Pydantic v2, httpx (pooled `HttpTransport`), PyYAML, Jinja2, OpenAI SDK (direct OpenAI + OpenRouter failover), Google Cloud Firestore (prod) / SQLite (local), Gmail API.
- **Dashboard API (`src/regektai/dashboard_api.py`):** FastAPI + Uvicorn serving dynamic read-only `/api/metrics` (no hardcoded UI metrics).
- **Dashboard Frontend (`dashboard/`):** React 19, Vite, TypeScript (strict mode, zero `any`), pure CSS design tokens from `docs/DESIGN.md`, Vitest + Testing Library.
- **Verification & Benchmarks:** `pytest`, `vitest`, `tsc --noEmit`, Playwright MCP, Plotly + pandas (`notebooks/`).
- **Runtime:** Node 26 (`v26.14`), GCP Cloud Run Jobs + Cloud Scheduler + Secret Manager (`europe-west2`).
