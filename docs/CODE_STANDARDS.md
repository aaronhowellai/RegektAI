# Code Standards

1. Keep it simple; do not overcomplicate or add speculative abstractions.
2. Avoid hardcoded values: derive thresholds, rubric weights, board counts, model costs, and FX rates from config, scorer constants, or API responses.
3. No emojis in code, docs, or UI copy. Plain, concise UK/neutral English.
4. Python: type hints on public functions; run tests via `.venv/bin/pytest`.
5. TypeScript: `strict: true`, never use `any`.
6. Tests must never call live LLMs or external paid APIs; stub providers cleanly.
7. Never commit secrets, `.env`, raw CVs, or `data/private/`.
