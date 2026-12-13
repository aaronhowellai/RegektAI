#!/usr/bin/env bash
# Phase 2: Idempotent GCP Cloud Run Job + Cloud Scheduler Deployment for RegektAI
# Usage:
#   PROJECT_ID=<your-gcp-project> RECIPIENT_NAME=<Name> RECIPIENT_EMAIL=<email> ./deploy/gcp_deploy.sh
set -euo pipefail

CLEANUP_POLICY_FILE=""
ALERT_POLICY_FILE=""
trap 'rm -f "${CLEANUP_POLICY_FILE:-}" "${ALERT_POLICY_FILE:-}"' EXIT

PROJECT_ID="${PROJECT_ID:?Set PROJECT_ID=<your-gcp-project>}"
REGION="${REGION:-europe-west2}"
REPO_NAME="${REPO_NAME:-regektai}"
JOB_NAME="${JOB_NAME:-regektai-job}"
SA_NAME="${SA_NAME:-regektai-runner}"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
GIT_SHA="${GIT_SHA:-$(git rev-parse --short=12 HEAD 2>/dev/null || date -u +%Y%m%d%H%M%S)}"
IMAGE_BASE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/regektai"
IMAGE_SHA="${IMAGE_BASE}:${GIT_SHA}"
IMAGE_LATEST="${IMAGE_BASE}:latest"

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
  logging.googleapis.com \
  monitoring.googleapis.com \
  --project="${PROJECT_ID}"

echo "=== 2. Ensuring Artifact Registry repository (${REPO_NAME} in ${REGION}) ==="
gcloud artifacts repositories describe "${REPO_NAME}" \
  --location="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1 || \
gcloud artifacts repositories create "${REPO_NAME}" \
  --repository-format=docker \
  --location="${REGION}" \
  --project="${PROJECT_ID}"

echo "=== 2b. Configuring Artifact Registry cleanup policy (keep last 5 images) ==="
CLEANUP_POLICY_FILE="$(mktemp)"
cat > "${CLEANUP_POLICY_FILE}" <<'EOF'
[
  {
    "name": "delete-older-images",
    "action": {"type": "Delete"},
    "condition": {
      "tagState": "ANY",
      "olderThan": "86400s"
    }
  },
  {
    "name": "keep-last-5-regektai",
    "action": {"type": "Keep"},
    "mostRecentVersions": {
      "keepCount": 5
    }
  }
]
EOF
gcloud artifacts repositories set-cleanup-policies "${REPO_NAME}" \
  --location="${REGION}" \
  --project="${PROJECT_ID}" \
  --policy="${CLEANUP_POLICY_FILE}" \
  --no-dry-run >/dev/null || \
  echo "  (Cleanup policy skipped or already configured; verify manually if needed)"
rm -f "${CLEANUP_POLICY_FILE}"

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

echo "=== 4. Building container image via Cloud Build (${IMAGE_SHA} + :latest) ==="
gcloud builds submit --tag "${IMAGE_SHA}" --project="${PROJECT_ID}" .
gcloud artifacts docker tags add "${IMAGE_SHA}" "${IMAGE_LATEST}" --quiet

echo "=== 4b. Syncing local private config/CV/prep secrets (idempotent SHA-256 check) ==="
if [ -x "./deploy/sync_secrets.sh" ]; then
  PROJECT_ID="${PROJECT_ID}" ./deploy/sync_secrets.sh
fi

echo "=== 5. Deploying Cloud Run Job (${JOB_NAME}) ==="
# Default false (matches ApplicationPrepConfig.enabled=false and docs/STATUS.md);
# override with ENABLE_APPLICATION_PREP=true (or 1/yes) to enable Stage 3 prep docs.
RAW_ENABLE_PREP="$(printf '%s' "${ENABLE_APPLICATION_PREP:-false}" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
case "${RAW_ENABLE_PREP}" in
  1|true|yes) ENABLE_APPLICATION_PREP="true" ;;
  *) ENABLE_APPLICATION_PREP="false" ;;
esac
# Use non-comma delimiter (^|^) so commas in RECIPIENT_NAME or @ in RECIPIENT_EMAIL never split env pairs.
ENV_VARS="^|^REGEKTAI_STORAGE_BACKEND=firestore|GOOGLE_CLOUD_PROJECT=${PROJECT_ID}|REGEKTAI_RECIPIENT_NAME=${RECIPIENT_NAME}|REGEKTAI_RECIPIENT_EMAIL=${RECIPIENT_EMAIL}|REGEKTAI_ENABLE_APPLICATION_PREP=${ENABLE_APPLICATION_PREP}|REGEKTAI_GIT_SHA=${GIT_SHA}"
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

# Note: regektai-job and regektai-drain-job share the regektai-runner service account,
# so scoping DRAIN_SECRETS is env-exposure hygiene rather than an IAM boundary.
DRAIN_SECRETS="GMAIL_TOKEN_JSON=regektai-gmail-token:latest"
if [ "${ENABLE_APPLICATION_PREP}" = "true" ]; then
  DRAIN_SECRETS="${DRAIN_SECRETS},OPENAI_API_KEY=regektai-openai-api-key:latest,OPENROUTER_API_KEY=regektai-openrouter-api-key:latest,REGEKTAI_CV_TEXT=regektai-cv-text:latest,REGEKTAI_CANDIDATE_PROFILE_YAML=regektai-candidate-profile:latest,DRIVE_TOKEN_JSON=regektai-drive-token:latest,REGEKTAI_PREP_CONTEXT=regektai-prep-context:latest"
fi

gcloud run jobs deploy "${JOB_NAME}" \
  --image="${IMAGE_SHA}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --service-account="${SA_EMAIL}" \
  --memory=2Gi \
  --cpu=2 \
  --task-timeout=20m \
  --max-retries=0 \
  --set-env-vars="${ENV_VARS}" \
  --set-secrets="${SECRETS}"

echo "=== 6. Scheduling daily UK morning trigger (07:30 daily Europe/London) ==="
RUN_URI="https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT_ID}/jobs/${JOB_NAME}:run"

SCHED_NAME="regektai-daily-uk"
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

echo "=== 7. Deploying overflow drain Cloud Run Job (regektai-drain-job) & spaced scheduler ==="
DRAIN_JOB_NAME="${DRAIN_JOB_NAME:-regektai-drain-job}"
gcloud run jobs deploy "${DRAIN_JOB_NAME}" \
  --image="${IMAGE_SHA}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --service-account="${SA_EMAIL}" \
  --memory=512Mi \
  --cpu=1 \
  --task-timeout=5m \
  --max-retries=0 \
  --args="drain-overflow,--send-live" \
  --set-env-vars="${ENV_VARS}" \
  --set-secrets="${DRAIN_SECRETS}"

DRAIN_URI="https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT_ID}/jobs/${DRAIN_JOB_NAME}:run"
DRAIN_SCHED_NAME="regektai-overflow-drain"
# Hourly at :45 from 09:45 to 23:45 UK (15 starts/day, clean 00:00-08:59 blackout avoiding 07:30 main run)
DRAIN_CRON="45 9-23 * * *"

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

echo "=== 8. Configuring Cloud Logging error alert policy (severity >= ERROR) ==="
ALERT_POLICY_NAME="${ALERT_POLICY_NAME:-RegektAI Cloud Run Job Errors}"
ALERT_CHANNEL="${ALERT_NOTIFICATION_CHANNEL:-}"
if [ -z "${ALERT_CHANNEL}" ]; then
  ALERT_CHANNEL="$(gcloud beta monitoring channels list \
    --project="${PROJECT_ID}" \
    --type=email \
    --filter="labels.email_address=\"${RECIPIENT_EMAIL}\"" \
    --format="value(name)" \
    --limit=1)"
fi
if [ -z "${ALERT_CHANNEL}" ]; then
  ALERT_CHANNEL="$(gcloud beta monitoring channels create \
    --project="${PROJECT_ID}" \
    --display-name="RegektAI Alerts (${RECIPIENT_EMAIL})" \
    --type=email \
    --channel-labels="email_address=${RECIPIENT_EMAIL}" \
    --format="value(name)")"
fi

ALERT_POLICY_FILE="$(mktemp)"
cat > "${ALERT_POLICY_FILE}" <<EOF
{
  "displayName": "${ALERT_POLICY_NAME}",
  "combiner": "OR",
  "enabled": true,
  "conditions": [
    {
      "displayName": "Cloud Run Job severity >= ERROR",
      "conditionMatchedLog": {
        "filter": "resource.type=\"cloud_run_job\" AND (resource.labels.job_name=\"${JOB_NAME}\" OR resource.labels.job_name=\"${DRAIN_JOB_NAME}\") AND severity>=ERROR"
      }
    }
  ],
  "alertStrategy": {
    "notificationRateLimit": {
      "period": "3600s"
    },
    "autoClose": "86400s"
  },
  "documentation": {
    "content": "RegektAI Cloud Run Job logged a severity >= ERROR event (fatal crash, zero-jobs-crawled anomaly, Gmail send failure, or 26h crawl staleness).",
    "mimeType": "text/markdown"
  },
  "notificationChannels": [
    "${ALERT_CHANNEL}"
  ]
}
EOF
EXISTING_ALERT_POLICY="$(gcloud monitoring policies list \
  --project="${PROJECT_ID}" \
  --filter="display_name=\"${ALERT_POLICY_NAME}\"" \
  --format="value(name)" \
  --limit=1)"
if [ -n "${EXISTING_ALERT_POLICY}" ]; then
  gcloud monitoring policies update "${EXISTING_ALERT_POLICY}" \
    --project="${PROJECT_ID}" \
    --policy-from-file="${ALERT_POLICY_FILE}" >/dev/null
else
  gcloud monitoring policies create \
    --project="${PROJECT_ID}" \
    --policy-from-file="${ALERT_POLICY_FILE}" >/dev/null
fi
rm -f "${ALERT_POLICY_FILE}"

echo "=== Done! Deployed ${IMAGE_SHA}. ==="
echo "If upgrading from legacy scheduler, remove the old trigger to avoid double-firing:"
echo "  gcloud scheduler jobs delete regektai-every-other-day-uk --location=${REGION} --project=${PROJECT_ID}"
echo "Test manually with:"
echo "  gcloud run jobs execute ${JOB_NAME} --region=${REGION} --project=${PROJECT_ID} --wait"
