#!/usr/bin/env bash
# Lightweight bootstrap script for isolated Staging Cloud Run Job (`orange-intel-daily-job-staging`).
#
# Why this exists:
#   - Cloud Run Service (`/api/refresh`) has a 300s HTTP timeout (meant for fast scoped refreshes).
#   - This isolated Cloud Run Job mirrors production `orange-intel-daily-job` (`--task-timeout=30m`,
#     `--cpu=2`, `--memory=2Gi`, `GEMINI_MODEL_FAST=gemini-4-hydrogen`, `GEMINI_MODEL_DEEP=gemini-4-neon`)
#     while strictly bound to isolated Staging Google Drive `orange-intel-hub-data-staging`.
#   - Zero idle cost: no Cloud Scheduler trigger is created by default; run on demand via `gcloud run jobs execute`.
#   - Reuses the already-built `orange-intel-hub-staging:latest` image (no Docker rebuild required; finishes in ~15s).
#
# Usage in Google Cloud Shell (https://shell.cloud.google.com):
#   export PROJECT_ID="your-gcp-project-id"
#   export REGION="europe-west1"
#   chmod +x deploy/setup_staging_job.sh && ./deploy/setup_staging_job.sh

set -euo pipefail

PROJECT_ID="${PROJECT_ID:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${REGION:-europe-west1}"
REPO_NAME="${REPO_NAME:-orange-intel}"
IMAGE_NAME="${IMAGE_NAME:-orange-intel-hub-staging}"
IMAGE_TAG="${IMAGE_TAG:-latest}"
STAGING_DAILY_JOB_NAME="${STAGING_DAILY_JOB_NAME:-orange-intel-daily-job-staging}"

# Isolated staging storage defaults (NEVER points to production folder 1-Qf4RhHtfGlIeHD-iw5gAuG2fQWGZ6qF)
STAGING_STORAGE_BACKEND="${STAGING_STORAGE_BACKEND:-gdrive}"
STAGING_GDRIVE_ROOT_FOLDER_NAME="${STAGING_GDRIVE_ROOT_FOLDER_NAME:-orange-intel-hub-data-staging}"
STAGING_GDRIVE_ROOT_FOLDER_ID="${STAGING_GDRIVE_ROOT_FOLDER_ID:-1j535_FIqoE1I0unCu1wdT-aV7AVD1pu4}"

PROD_GDRIVE_ROOT_FOLDER_ID="1-Qf4RhHtfGlIeHD-iw5gAuG2fQWGZ6qF"
PROD_GDRIVE_ROOT_FOLDER_NAME="orange-intel-hub-data"

GEMINI_MODEL_FAST="${GEMINI_MODEL_FAST:-gemini-4-hydrogen}"
GEMINI_MODEL_DEEP="${GEMINI_MODEL_DEEP:-gemini-4-neon}"

if [[ -z "${PROJECT_ID}" ]]; then
  echo "ERROR: Please set PROJECT_ID (e.g. export PROJECT_ID=your-gcp-project-id)" >&2
  exit 1
fi

# Hard safety guardrails against accidental production overwrite
if [[ "${STAGING_DAILY_JOB_NAME}" == "orange-intel-daily-job" || "${STAGING_DAILY_JOB_NAME}" == "orange-intel-monthly-cluster-job" ]]; then
  echo "ERROR: Refusing to touch production Cloud Run Job '${STAGING_DAILY_JOB_NAME}'." >&2
  exit 1
fi
if [[ "${IMAGE_NAME}" == "orange-intel-hub" ]]; then
  echo "ERROR: IMAGE_NAME cannot be production image '${IMAGE_NAME}'." >&2
  exit 1
fi
if [[ "${STAGING_STORAGE_BACKEND}" == "gdrive" ]]; then
  if [[ "${STAGING_GDRIVE_ROOT_FOLDER_ID}" == "${PROD_GDRIVE_ROOT_FOLDER_ID}" ]] || \
     [[ "${STAGING_GDRIVE_ROOT_FOLDER_NAME}" == "${PROD_GDRIVE_ROOT_FOLDER_NAME}" ]]; then
    echo "ERROR: Refusing to bind staging job to production Google Drive folder!" >&2
    exit 1
  fi
fi

gcloud config set project "${PROJECT_ID}" >/dev/null
PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
RUNTIME_SA="${RUNTIME_SA:-${PROJECT_NUMBER}-compute@developer.gserviceaccount.com}"
IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/${IMAGE_NAME}:${IMAGE_TAG}"

secret_exists() {
  gcloud secrets describe "$1" --project="${PROJECT_ID}" >/dev/null 2>&1
}

SECRET_ITEMS=()
for SEC in GEMINI_API_KEY TAVILY_API_KEY BRAVE_SEARCH_API_KEY SERPAPI_API_KEY; do
  if secret_exists "${SEC}"; then
    SECRET_ITEMS+=("${SEC}=${SEC}:latest")
  else
    echo "   Note: Secret '${SEC}' not found in Secret Manager; skipping."
  fi
done

if [[ "${STAGING_STORAGE_BACKEND}" == "gdrive" ]]; then
  if secret_exists "GDRIVE_OAUTH_TOKEN_JSON"; then
    SECRET_ITEMS+=("GDRIVE_OAUTH_TOKEN_JSON=GDRIVE_OAUTH_TOKEN_JSON:latest")
  else
    echo "ERROR: Secret 'GDRIVE_OAUTH_TOKEN_JSON' is required when STAGING_STORAGE_BACKEND=gdrive." >&2
    exit 1
  fi
fi

STAGING_JOB_ENV_VARS="APP_ENV=staging,STORAGE_BACKEND=${STAGING_STORAGE_BACKEND},GDRIVE_TRANSPORT=sdk,GDRIVE_ROOT_FOLDER_NAME=${STAGING_GDRIVE_ROOT_FOLDER_NAME},GDRIVE_ROOT_FOLDER_ID=${STAGING_GDRIVE_ROOT_FOLDER_ID},EMBEDDING_PROVIDER=gemini,GEMINI_MODEL_FAST=${GEMINI_MODEL_FAST},GEMINI_MODEL_DEEP=${GEMINI_MODEL_DEEP},AUTO_ARCHIVE_DAYS=7,WATCHLIST_EXPIRE_DAYS=7,ACTIVE_WINDOW_DAYS=30"

SECRETS_ARG=""
if [[ ${#SECRET_ITEMS[@]} -gt 0 ]]; then
  SECRETS_ARG="$(IFS=,; echo "${SECRET_ITEMS[*]}")"
fi

echo "==> Deploying isolated Staging Cloud Run Job '${STAGING_DAILY_JOB_NAME}' (${IMAGE_URI})..."
JOB_CMD=(
  gcloud run jobs deploy "${STAGING_DAILY_JOB_NAME}"
  --image="${IMAGE_URI}"
  --region="${REGION}"
  --service-account="${RUNTIME_SA}"
  --memory=2Gi
  --cpu=2
  --task-timeout=30m
  --max-retries=1
  --command="python"
  --args="-m,backend.cloud_job,--task,daily"
  --set-env-vars="${STAGING_JOB_ENV_VARS}"
)
if [[ -n "${SECRETS_ARG}" ]]; then
  JOB_CMD+=(--set-secrets="${SECRETS_ARG}")
fi
"${JOB_CMD[@]}"

echo ""
echo "========================================================================"
echo " Isolated Staging Cloud Run Job Deployed!"
echo "========================================================================"
echo " Job Name        : ${STAGING_DAILY_JOB_NAME}"
echo " Image           : ${IMAGE_URI}"
echo " Models          : fast=${GEMINI_MODEL_FAST}, deep=${GEMINI_MODEL_DEEP}"
echo " Timeout / CPU   : 30m / 2 vCPU / 2Gi RAM (zero idle cost, no cron)"
echo " Drive Folder    : ${STAGING_GDRIVE_ROOT_FOLDER_NAME} (${STAGING_GDRIVE_ROOT_FOLDER_ID})"
echo " Prod Isolation  : Production 'orange-intel-daily-job' & Drive untouched"
echo ""
echo " Run full 5-BU daily refresh on Staging on demand:"
echo "   gcloud run jobs execute ${STAGING_DAILY_JOB_NAME} --region=${REGION} --wait"
echo ""
echo " Run single-BU daily refresh on Staging (e.g. FRANCE):"
echo "   gcloud run jobs execute ${STAGING_DAILY_JOB_NAME} --region=${REGION} --args='-m,backend.cloud_job,--task,daily,--bu,FRANCE' --wait"
echo ""
echo " Subsequent pushes to 'staging' will automatically keep this Job's image"
echo " and Gemini model env vars in lockstep via cloudbuild.staging.yaml."
echo "========================================================================"
