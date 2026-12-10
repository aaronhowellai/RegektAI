#!/usr/bin/env bash
# Idempotent helper to sync gitignored local profile/CV/prep files to GCP Secret Manager.
# Only creates a new secret version when the local file differs from :latest.
#
# Usage:
#   PROJECT_ID=<your-gcp-project> ./deploy/sync_secrets.sh
#   PROJECT_ID=<your-gcp-project> ./deploy/sync_secrets.sh --include-tokens
set -euo pipefail

PROJECT_ID="${PROJECT_ID:?Set PROJECT_ID=<your-gcp-project>}"
INCLUDE_TOKENS="false"
if [[ "${1:-}" == "--include-tokens" ]]; then
  INCLUDE_TOKENS="true"
fi

sync_one() {
  local secret_name="$1"
  local file_path="$2"

  if [[ ! -f "${file_path}" ]]; then
    echo "[SKIP] ${secret_name}: local file not found (${file_path})"
    return 0
  fi

  local local_hash
  local_hash="$(shasum -a 256 "${file_path}" | awk '{print $1}')"

  if gcloud secrets describe "${secret_name}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    local remote_hash
    remote_hash="$(gcloud secrets versions access latest --secret="${secret_name}" --project="${PROJECT_ID}" 2>/dev/null | shasum -a 256 | awk '{print $1}' || true)"
    if [[ "${local_hash}" == "${remote_hash}" ]]; then
      echo "[OK]   ${secret_name}: unchanged (${file_path})"
      return 0
    fi
  else
    gcloud secrets create "${secret_name}" --replication-policy=automatic --project="${PROJECT_ID}" >/dev/null
    echo "[NEW]  Created secret ${secret_name}"
  fi

  gcloud secrets versions add "${secret_name}" --data-file="${file_path}" --project="${PROJECT_ID}" >/dev/null
  echo "[SYNC] ${secret_name}: uploaded new version from ${file_path}"
}

sync_one "regektai-cv-text" "data/private/cv.txt"
sync_one "regektai-candidate-profile" "config/candidate_profile.yaml"
sync_one "regektai-prep-context" "data/private/prep_context.md"

if [[ "${INCLUDE_TOKENS}" == "true" ]]; then
  sync_one "regektai-gmail-token" "tokens/gmail_token.json"
  sync_one "regektai-drive-token" "tokens/drive_token.json"
fi

echo "Done."
