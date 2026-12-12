#!/usr/bin/env bash
# Phase 2: Idempotent GCP Cloud Run Job + Cloud Scheduler Deployment for RegektAI
# Usage:
#   PROJECT_ID=<your-gcp-project> RECIPIENT_NAME=<Name> RECIPIENT_EMAIL=<email> ./deploy/gcp_deploy.sh
set -euo pipefail

PROJECT_ID="${PROJECT_ID:?Set PROJECT_ID=<your-gcp-project>}"
REGION="${REGION:-europe-west2}"
REPO_NAME="${REPO_NAME:-regektai}"
JOB_NAME="${JOB_NAME:-regektai-job}"
SA_NAME="${SA_NAME:-regektai-runner}"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/regektai:latest"

RECIPIENT_NAME="${RECIPIENT_NAME:?Set RECIPIENT_NAME}"
RECIPIENT_EMAIL="${RECIPIENT_EMAIL:?Set RECIPIENT_EMAIL}"

echo "=== 1. Enabling required GCP APIs on ${PROJECT_ID} ==="
gcloud services enable \
  run.googleapis.com \
  cloudscheduler.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  secretmanager.googleapis.com \
  firestore.googleapis.com \
  --project="${PROJECT_ID}"

echo "=== 2. Ensuring Artifact Registry repository (${REPO_NAME} in ${REGION}) ==="
gcloud artifacts repositories describe "${REPO_NAME}" \
  --location="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1 || \
gcloud artifacts repositories create "${REPO_NAME}" \
  --repository-format=docker \
  --location="${REGION}" \
  --project="${PROJECT_ID}"

echo "=== 3. Ensuring dedicated least-privilege service account (${SA_EMAIL}) ==="
gcloud iam service-accounts describe "${SA_EMAIL}" --project="${PROJECT_ID}" >/dev/null 2>&1 || \
gcloud iam service-accounts create "${SA_NAME}" \
  --display-name="RegektAI Cloud Run Job Runner" \
  --project="${PROJECT_ID}"

for ROLE in roles/datastore.user roles/secretmanager.secretAccessor roles/run.invoker; do
  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:${SA_EMAIL}" \
    --role="${ROLE}" \
    --quiet >/dev/null
done

echo "=== 4. Building container image via Cloud Build ==="
gcloud builds submit --tag "${IMAGE}" --project="${PROJECT_ID}" .

echo "=== 4b. Syncing local private config/CV/prep secrets (idempotent SHA-256 check) ==="
if [ -x "./deploy/sync_secrets.sh" ]; then
  PROJECT_ID="${PROJECT_ID}" ./deploy/sync_secrets.sh
fi

echo "=== 5. Deploying Cloud Run Job (${JOB_NAME}) ==="
ENABLE_APPLICATION_PREP="${ENABLE_APPLICATION_PREP:-false}"
ENV_VARS="REGEKTAI_STORAGE_BACKEND=firestore,GOOGLE_CLOUD_PROJECT=${PROJECT_ID},REGEKTAI_RECIPIENT_NAME=${RECIPIENT_NAME},REGEKTAI_RECIPIENT_EMAIL=${RECIPIENT_EMAIL},REGEKTAI_ENABLE_APPLICATION_PREP=${ENABLE_APPLICATION_PREP}"
SECRETS="OPENAI_API_KEY=regektai-openai-api-key:latest,OPENROUTER_API_KEY=regektai-openrouter-api-key:latest,GMAIL_TOKEN_JSON=regektai-gmail-token:latest,REGEKTAI_CV_TEXT=regektai-cv-text:latest,REGEKTAI_CANDIDATE_PROFILE_YAML=regektai-candidate-profile:latest"
if [ "${ENABLE_APPLICATION_PREP}" = "true" ]; then
  SECRETS="${SECRETS},DRIVE_TOKEN_JSON=regektai-drive-token:latest,REGEKTAI_PREP_CONTEXT=regektai-prep-context:latest"
fi
# Auto-mount optional search/discovery API keys whenever their Secret Manager secrets exist
if gcloud secrets describe regektai-brave-search-api-key --project="${PROJECT_ID}" >/dev/null 2>&1; then
  SECRETS="${SECRETS},BRAVE_SEARCH_API_KEY=regektai-brave-search-api-key:latest"
fi
if gcloud secrets describe regektai-serper-api-key --project="${PROJECT_ID}" >/dev/null 2>&1; then
  SECRETS="${SECRETS},SERPER_API_KEY=regektai-serper-api-key:latest"
fi
if gcloud secrets describe regektai-serpapi-api-key --project="${PROJECT_ID}" >/dev/null 2>&1; then
  SECRETS="${SECRETS},SERPAPI_API_KEY=regektai-serpapi-api-key:latest"
fi

gcloud run jobs deploy "${JOB_NAME}" \
  --image="${IMAGE}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --service-account="${SA_EMAIL}" \
  --memory=2Gi \
  --cpu=2 \
  --task-timeout=15m \
  --max-retries=1 \
  --set-env-vars="${ENV_VARS}" \
  --set-secrets="${SECRETS}"

echo "=== 6. Scheduling daily UK morning trigger (07:30 daily Europe/London) ==="
RUN_URI="https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT_ID}/jobs/${JOB_NAME}:run"

SCHED_NAME="regektai-every-other-day-uk"
CRON="30 7 * * *"
# Omit containerOverrides so roles/run.invoker (run.jobs.run) suffices;
# Dockerfile CMD already runs ["run", "--live-crawl", "--send-live"] with default --slot=morning.
BODY='{}'

if gcloud scheduler jobs describe "${SCHED_NAME}" --location="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud scheduler jobs update http "${SCHED_NAME}" \
    --location="${REGION}" \
    --project="${PROJECT_ID}" \
    --schedule="${CRON}" \
    --time-zone="Europe/London" \
    --uri="${RUN_URI}" \
    --http-method=POST \
    --oauth-service-account-email="${SA_EMAIL}" \
    --message-body="${BODY}" \
    --update-headers="Content-Type=application/json"
else
  gcloud scheduler jobs create http "${SCHED_NAME}" \
    --location="${REGION}" \
    --project="${PROJECT_ID}" \
    --schedule="${CRON}" \
    --time-zone="Europe/London" \
    --uri="${RUN_URI}" \
    --http-method=POST \
    --oauth-service-account-email="${SA_EMAIL}" \
    --message-body="${BODY}" \
    --headers="Content-Type=application/json"
fi

echo "=== 7. Deploying overflow drain Cloud Run Job (regektai-drain-job) & 2-hour scheduler ==="
DRAIN_JOB_NAME="regektai-drain-job"
gcloud run jobs deploy "${DRAIN_JOB_NAME}" \
  --image="${IMAGE}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --service-account="${SA_EMAIL}" \
  --memory=512Mi \
  --cpu=1 \
  --task-timeout=5m \
  --max-retries=0 \
  --args="drain-overflow,--send-live" \
  --set-env-vars="${ENV_VARS}" \
  --set-secrets="${SECRETS}"

DRAIN_URI="https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT_ID}/jobs/${DRAIN_JOB_NAME}:run"
DRAIN_SCHED_NAME="regektai-overflow-drain"
DRAIN_CRON="0 */2 * * *"

if gcloud scheduler jobs describe "${DRAIN_SCHED_NAME}" --location="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud scheduler jobs update http "${DRAIN_SCHED_NAME}" \
    --location="${REGION}" \
    --project="${PROJECT_ID}" \
    --schedule="${DRAIN_CRON}" \
    --time-zone="Europe/London" \
    --uri="${DRAIN_URI}" \
    --http-method=POST \
    --oauth-service-account-email="${SA_EMAIL}" \
    --message-body="${BODY}" \
    --update-headers="Content-Type=application/json"
else
  gcloud scheduler jobs create http "${DRAIN_SCHED_NAME}" \
    --location="${REGION}" \
    --project="${PROJECT_ID}" \
    --schedule="${DRAIN_CRON}" \
    --time-zone="Europe/London" \
    --uri="${DRAIN_URI}" \
    --http-method=POST \
    --oauth-service-account-email="${SA_EMAIL}" \
    --message-body="${BODY}" \
    --headers="Content-Type=application/json"
fi

echo "=== Done! Test manually with: ==="
echo "gcloud run jobs execute ${JOB_NAME} --region=${REGION} --project=${PROJECT_ID} --wait"
