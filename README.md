# RegektAI

Autonomous UK job-search intelligence pipeline: multi-vertical ATS crawling, deterministic rubric scoring, **Gemini Flash + Thinking** false-KO / hidden-KO verification, **fail-safe Gmail auto-triage**, and **Apple-style HTML digests** built for Google Cloud (`Cloud Run Jobs` + `Cloud Scheduler` + `Firestore`).

## Architecture (ADR-000)

Full architectural decisions, model/cost math, fail-safe triage invariants, and PII hygiene rules live in [ADR-000](docs/adr/000-autonomous-job-hunter-architecture.md).

### Current Baseline vs. Target GCP System
| Current Local Pipeline | Target GCP Autonomous Pipeline |
|---|---|
| ![Current Built Pipeline](docs/diagrams/system_design_01_current_built.jpg) | ![Target GCP Architecture](docs/diagrams/system_design_02_target_gcp.jpg) |

## Quickstart (Phase 1 Local)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# Copy example config (config/local.yaml is gitignored for PII safety)
cp config/regektai.example.yaml config/local.yaml

# Run automated tests
pytest -v

# Preview an Apple-style HTML digest locally (including false-KO override & hidden-KO catch)
regekt run --dry-run --force
open output/digest_preview.html

# Run a live UK ATS crawl dry-run (no emails sent)
regekt run --live-crawl --dry-run --force

# Test the "No new matches" empty digest state
regekt run --dry-run --empty --force --preview-out output/digest_empty.html
```

## Controls (CLI)

```bash
# View current controls
regekt config show

# Update min score threshold, daily cap (1 < x < 40), active days, or resting period
regekt config set --min-score 68 --daily-cap 16 --days Mon,Tue,Wed,Thu,Fri --rest-until 2026-12-28
```
