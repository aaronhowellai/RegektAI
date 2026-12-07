# Development Process

## Local Commands
- Python tests: `.venv/bin/pytest -q`
- Dashboard API: `PYTHONPATH=src .venv/bin/uvicorn regektai.dashboard_api:app --reload --port 8000`
- Dashboard UI dev: `cd dashboard && npm run dev`
- Dashboard checks: `cd dashboard && npm run typecheck && npm test && npm run build`

## Workflow
1. **Plan:** For multi-phase changes, write concise acceptance criteria and confirm scope before coding.
2. **Implement:** Build cleanly with unit tests (stubbing LLMs/external APIs).
3. **Verify:** Run `pytest`, TypeScript `typecheck`, `vitest`, production `vite build`, and inspect UI changes live via Playwright MCP.
4. **Record & Commit:** Update `docs/STATUS.md` (and `docs/adr/` for architectural decisions), then commit with a clear summary. Never push unless explicitly asked.
