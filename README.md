# RegektAI

**Status: Live in Production on Google Cloud (`europe-west2`)** — running autonomously every **Mon / Wed / Fri at 05:00 UK** (~1m 53s per cloud run, ~£0.25/month steady-state).

Autonomous UK job-search intelligence pipeline: **62 official ATS JSON APIs** (`Ashby`, `Greenhouse`, `Lever`), deterministic weighted rubric scoring (`0–100`), a Pareto-benchmarked **OpenAI Responses API (`gpt-6-luna`, medium reasoning)** two-stage verifier + native multi-turn tool-calling agent, **fail-safe Gmail auto-triage**, **Cloud Firestore** deduplication, and **Apple-inspired responsive HTML digests** (Light & Dark Mode) deployed as a Dockerised **Cloud Run Job** + **Cloud Scheduler**.

## Live Production Output (Mobile Gmail Dark Mode)

Real digest delivered directly to inbox from the first production Cloud Run execution (`regektai-job` in `europe-west2`) after screening 62 live UK ATS boards down to high-signal, CV-verified matches (97% noise reduction):

| Top of Digest (Subject, Intro & Lead Roles) | Matched Roles & Responsive Dark Footer |
|---|---|
| <img src="docs/screenshots/email_digest_mobile_top.jpg" alt="RegektAI live production email digest top in mobile Gmail Dark Mode" width="320" /> | <img src="docs/screenshots/email_digest_mobile_bottom.jpg" alt="RegektAI live production email digest bottom in mobile Gmail Dark Mode" width="320" /> |

## Architecture (ADR-000)

Full architectural decisions, model Pareto benchmarking ([verifier_benchmark_pareto.ipynb](notebooks/verifier_benchmark_pareto.ipynb)), fail-safe triage invariants, and PII hygiene rules live in [ADR-000](docs/adr/000-autonomous-job-hunter-architecture.md).

### Logical Architecture vs. Production GCP Deployment
| Local Job Intelligence & ATS Pipeline | Dockerised Job Intelligence Pipeline on GCP |
|---|---|
| ![Local Job Intelligence & ATS Pipeline](docs/diagrams/system_design_01_current_built.jpg) | ![Dockerised Job Intelligence Pipeline on GCP](docs/diagrams/system_design_02_target_gcp.jpg) |

## Quickstart (Local Development)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev,openai,gmail,gcp]"

# Copy example configs (local configs & .env are strictly gitignored for PII safety)
cp .env.example .env
cp config/regektai.example.yaml config/local.yaml
cp config/candidate_profile.example.yaml config/candidate_profile.yaml

# Run automated test suite (13 tests)
pytest -v

# Preview an Apple-style HTML digest locally (offline, zero API spend)
regekt run --dry-run --offline --force
open output/digest_preview.html

# Run a live 62-board UK ATS crawl dry-run with Stage 2b agent audit (no email sent)
regekt run --live-crawl --dry-run --force

# Test the "No new matches" empty digest state
regekt run --dry-run --offline --empty --force --preview-out output/digest_empty.html
```

## Controls (CLI)

```bash
# View current controls
regekt config show

# Update min score threshold, daily cap (1 < x < 40), active days, or resting period
regekt config set --min-score 63 --daily-cap 20 --days Mon,Wed,Fri --rest-until none

# Run read-only Stage 0 fail-safe Gmail triage dry-run
regekt triage --dry-run --max-results 20
```

## Production Deployment (GCP Cloud Run Job)

```bash
PROJECT_ID=<your-gcp-project> \
RECIPIENT_NAME=<YourName> \
RECIPIENT_EMAIL=<you@example.com> \
./deploy/gcp_deploy.sh
```
