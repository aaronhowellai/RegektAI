# RegektAI — Agent Guide

RegektAI is an autonomous UK/EMEA-Remote job discovery, ATS rubric scoring, LLM verification, and email digest platform with a read-only React telemetry dashboard.

## Progressive Disclosure Routing

Read **only** the documents required for the current prompt. Do not preload the entire `docs/` tree on every turn.

| Prompt Scope | Read Only |
|---|---|
| Quick question, status check, or log lookup | Stop here + `docs/STATUS.md` |
| Crawler, scorer, verifier, CLI, or GCP deploy | `docs/SPEC.md`, `docs/TECH_STACK.md`, `docs/CODE_STANDARDS.md` |
| Dashboard, React, CSS, or UX changes | `docs/DESIGN.md`, `.agents/skills/reductive-web-design/SKILL.md`, `docs/CODE_STANDARDS.md` |
| Planning or multi-phase feature work | `docs/PROCESS.md` + target `docs/PLAN_<NAME>.md` |
| LLM model selection, fallback, or architecture | Relevant ADR in `docs/adr/` |

## Hard Guardrails

- **No bloat:** Build only what is requested. Do not inject unasked-for widgets, fake telemetry, or decorative UI chrome.
- **No hardcoded values:** Read thresholds, rubric weights, board counts, model costs, and FX rates dynamically from config/code/API.
- **No PII in git:** Never commit `.env`, raw CVs, Gmail tokens, or `data/private/`.
- **No live LLM calls in unit tests:** Always stub OpenAI/OpenRouter/Firestore in `pytest` and mock `/api/metrics` in `vitest`.
- **Verify before handoff:** Run `.venv/bin/pytest -q`, dashboard `npm test` + `npm run build`, and Playwright visual checks for UI changes.
- **Never push** or delete GCP resources unless explicitly asked.

## Key Paths

- `src/regektai/` — Python 3.14 pipeline (`crawler.py`, `scorer.py`, `verifier.py`, `streaming.py`, `whatsapp.py`, `whatsapp_webhook.py`, `dashboard_api.py`, `cli.py`)
- `config/` — `boards.yaml` (4,870 verified sources across 24 connectors), `regektai.example.yaml`, `candidate_profile.example.yaml`
- `dashboard/` — React + Vite + TypeScript (strict) telemetry dashboard
- `docs/` — ADLC specs, `DESIGN.md`, `STATUS.md`, and `adr/`
- `scripts/` & `notebooks/` — OpenRouter Pareto benchmark runner and Plotly analysis
