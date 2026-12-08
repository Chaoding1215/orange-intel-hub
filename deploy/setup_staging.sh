#!/usr/bin/env bash
# One-shot bootstrap script for Option 1A: Isolated Staging Cloud Run Service + CI/CD
#
# What this script configures:
#   1) Verifies strict isolation guardrails (never touches production service, image, or Drive data)
#   2) Grants Cloud Build & Runtime Service Account IAM permissions (idempotent)
#   3) Builds & tests initial `orange-intel-hub-staging:latest` image via `cloudbuild.staging.yaml`
#   4) Deploys independent Cloud Run Service `orange-intel-hub-staging` (min-instances=0, zero idle cost)
#      bound to isolated Google Drive folder `orange-intel-hub-data-staging` (or `local` if chosen)
#      while reusing existing Secret Manager API keys (GEMINI/TAVILY/BRAVE/GDRIVE/DASHBOARD_AUTH_PASS)
#   5) Probes Staging `/health` and prints the Cloud Console link to create the `^staging$` Trigger
#
# Usage in Google Cloud Shell (https://shell.cloud.google.com):
#   export PROJECT_ID="your-gcp-project-id"
#   export REGION="europe-west1"
#   chmod +x deploy/setup_staging.sh && ./deploy/setup_staging.sh

set -euo pipefail

PROJECT_ID="${PROJECT_ID:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${REGION:-europe-west1}"
REPO_NAME="${REPO_NAME:-orange-intel}"
PROD_SERVICE_NAME="${PROD_SERVICE_NAME:-orange-intel-hub}"
IMAGE_NAME="${IMAGE_NAME:-orange-intel-hub-staging}"
SERVICE_NAME="${SERVICE_NAME:-orange-intel-hub-staging}"

# Isolated staging storage defaults (NEVER points to production folder 1-Qf4RhHtfGlIeHD-iw5gAuG2fQWGZ6qF)
STAGING_STORAGE_BACKEND="${STAGING_STORAGE_BACKEND:-gdrive}"
STAGING_GDRIVE_ROOT_FOLDER_NAME="${STAGING_GDRIVE_ROOT_FOLDER_NAME:-orange-intel-hub-data-staging}"
STAGING_GDRIVE_ROOT_FOLDER_ID="${STAGING_GDRIVE_ROOT_FOLDER_ID:-1j535_FIqoE1I0unCu1wdT-aV7AVD1pu4}"

PROD_GDRIVE_ROOT_FOLDER_ID="1-Qf4RhHtfGlIeHD-iw5gAuG2fQWGZ6qF"
PROD_GDRIVE_ROOT_FOLDER_NAME="orange-intel-hub-data"

if [[ -z "${PROJECT_ID}" ]]; then
  echo "ERROR: Please set PROJECT_ID (e.g. export PROJECT_ID=your-gcp-project-id)" >&2
  exit 1
fi

# Hard safety guardrails against accidental production overwrite
if [[ "${SERVICE_NAME}" == "${PROD_SERVICE_NAME}" || "${SERVICE_NAME}" == "orange-intel-hub" ]]; then
  echo "ERROR: SERVICE_NAME cannot be production service '${SERVICE_NAME}'." >&2
  exit 1
fi
if [[ "${IMAGE_NAME}" == "orange-intel-hub" ]]; then
  echo "ERROR: IMAGE_NAME cannot be production image '${IMAGE_NAME}'." >&2
  exit 1
fi
if [[ "${STAGING_STORAGE_BACKEND}" == "gdrive" ]]; then
  if [[ "${STAGING_GDRIVE_ROOT_FOLDER_ID}" == "${PROD_GDRIVE_ROOT_FOLDER_ID}" ]] || \
     [[ "${STAGING_GDRIVE_ROOT_FOLDER_NAME}" == "${PROD_GDRIVE_ROOT_FOLDER_NAME}" ]]; then
    echo "ERROR: Refusing to bind staging service to production Google Drive folder!" >&2
    exit 1
  fi
fi

echo "==> [1/6] Configuring GCP project=${PROJECT_ID}, region=${REGION}, staging service=${SERVICE_NAME}"
gcloud config set project "${PROJECT_ID}" >/dev/null
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  secretmanager.googleapis.com \
  drive.googleapis.com >/dev/null

PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
RUNTIME_SA="${RUNTIME_SA:-${PROJECT_NUMBER}-compute@developer.gserviceaccount.com}"
CB_LEGACY_SA="${PROJECT_NUMBER}@cloudbuild.gserviceaccount.com"

# Helper: read an env var from existing production Cloud Run service if user did not explicitly set it
read_prod_env() {
  local key="$1"
  gcloud run services describe "${PROD_SERVICE_NAME}" \
    --region="${REGION}" \
    --format="value(spec.template.spec.containers[0].env[?(@.name=='${key}')].value)" 2>/dev/null || true
}

GEMINI_MODEL_FAST="${GEMINI_MODEL_FAST:-$(read_prod_env GEMINI_MODEL_FAST)}"
GEMINI_MODEL_FAST="${GEMINI_MODEL_FAST:-gemini-4-hydrogen}"
GEMINI_MODEL_DEEP="${GEMINI_MODEL_DEEP:-$(read_prod_env GEMINI_MODEL_DEEP)}"
GEMINI_MODEL_DEEP="${GEMINI_MODEL_DEEP:-gemini-4-neon}"
DASHBOARD_AUTH_USER="${DASHBOARD_AUTH_USER:-$(read_prod_env DASHBOARD_AUTH_USER)}"

echo "==> [2/6] Ensuring IAM permissions & Artifact Registry repo '${REPO_NAME}'..."
if ! gcloud artifacts repositories describe "${REPO_NAME}" --location="${REGION}" >/dev/null 2>&1; then
  gcloud artifacts repositories create "${REPO_NAME}" \
    --repository-format=docker \
    --location="${REGION}" \
    --description="Orange Group Global Intelligence Hub container images"
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "${SCRIPT_DIR}/ar_cleanup_policy.json" ]]; then
  # Cleanup policy applies per image package, so prod & staging each keep their own latest 2 images
  gcloud artifacts repositories set-cleanup-policies "${REPO_NAME}" \
    --project="${PROJECT_ID}" \
    --location="${REGION}" \
    --policy="${SCRIPT_DIR}/ar_cleanup_policy.json" \
    --no-dry-run >/dev/null
fi

for SA in "${CB_LEGACY_SA}" "${RUNTIME_SA}"; do
  for ROLE in roles/run.admin roles/iam.serviceAccountUser roles/artifactregistry.writer roles/logging.logWriter; do
    gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
      --member="serviceAccount:${SA}" \
      --role="${ROLE}" \
      --condition=None >/dev/null
  done
done

gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${RUNTIME_SA}" \
  --role="roles/secretmanager.secretAccessor" \
  --condition=None >/dev/null

IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/${IMAGE_NAME}:latest"

echo "==> [3/6] Building & testing initial Staging image (${IMAGE_URI})..."
gcloud builds submit \
  --config=cloudbuild.staging.yaml \
  --substitutions="_REGION=${REGION},_REPO=${REPO_NAME},_IMAGE=${IMAGE_NAME},_TAG=latest,_DEPLOY=false"

echo "==> [4/6] Resolving Secret Manager bindings (reusing existing secrets, zero duplicate setup)..."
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

STAGING_ENV_VARS="APP_ENV=staging,STORAGE_BACKEND=${STAGING_STORAGE_BACKEND},GDRIVE_TRANSPORT=sdk,GDRIVE_ROOT_FOLDER_NAME=${STAGING_GDRIVE_ROOT_FOLDER_NAME},GDRIVE_ROOT_FOLDER_ID=${STAGING_GDRIVE_ROOT_FOLDER_ID},EMBEDDING_PROVIDER=gemini,GEMINI_MODEL_FAST=${GEMINI_MODEL_FAST},GEMINI_MODEL_DEEP=${GEMINI_MODEL_DEEP},AUTO_ARCHIVE_DAYS=7,WATCHLIST_EXPIRE_DAYS=7,ACTIVE_WINDOW_DAYS=30"

if [[ -n "${DASHBOARD_AUTH_USER}" ]] && secret_exists "DASHBOARD_AUTH_PASS"; then
  STAGING_ENV_VARS="${STAGING_ENV_VARS},DASHBOARD_AUTH_USER=${DASHBOARD_AUTH_USER}"
  SECRET_ITEMS+=("DASHBOARD_AUTH_PASS=DASHBOARD_AUTH_PASS:latest")
  echo "   Enabled HTTP Basic Auth on Staging (user=${DASHBOARD_AUTH_USER}, secret=DASHBOARD_AUTH_PASS:latest)"
fi

SECRETS_ARG=""
if [[ ${#SECRET_ITEMS[@]} -gt 0 ]]; then
  SECRETS_ARG="$(IFS=,; echo "${SECRET_ITEMS[*]}")"
fi

echo "==> [5/6] Deploying isolated Staging Cloud Run Service '${SERVICE_NAME}'..."
DEPLOY_CMD=(
  gcloud run deploy "${SERVICE_NAME}"
  --image="${IMAGE_URI}"
  --region="${REGION}"
  --platform=managed
  --service-account="${RUNTIME_SA}"
  --allow-unauthenticated
  --memory=2Gi
  --cpu=1
  --timeout=300
  --min-instances=0
  --max-instances=1
  --concurrency=20
  --set-env-vars="${STAGING_ENV_VARS}"
)
if [[ -n "${SECRETS_ARG}" ]]; then
  DEPLOY_CMD+=(--set-secrets="${SECRETS_ARG}")
fi
"${DEPLOY_CMD[@]}"

STAGING_URL="$(gcloud run services describe "${SERVICE_NAME}" --region="${REGION}" --format='value(status.url)')"

echo "==> [5b/6] Deploying isolated Staging Cloud Run Job '${STAGING_DAILY_JOB_NAME:-orange-intel-daily-job-staging}'..."
PROJECT_ID="${PROJECT_ID}" REGION="${REGION}" REPO_NAME="${REPO_NAME}" IMAGE_NAME="${IMAGE_NAME}" \
  STAGING_STORAGE_BACKEND="${STAGING_STORAGE_BACKEND}" \
  STAGING_GDRIVE_ROOT_FOLDER_NAME="${STAGING_GDRIVE_ROOT_FOLDER_NAME}" \
  STAGING_GDRIVE_ROOT_FOLDER_ID="${STAGING_GDRIVE_ROOT_FOLDER_ID}" \
  GEMINI_MODEL_FAST="${GEMINI_MODEL_FAST}" GEMINI_MODEL_DEEP="${GEMINI_MODEL_DEEP}" \
  bash "${SCRIPT_DIR}/setup_staging_job.sh"

echo "==> [6/6] Probing Staging /health endpoint (${STAGING_URL}/health)..."
curl -fsS "${STAGING_URL}/health" || true
echo ""

echo ""
echo "========================================================================"
echo " Isolated Staging Service Deployed!"
echo "========================================================================"
echo " Staging URL     : ${STAGING_URL}"
echo " Storage Backend : ${STAGING_STORAGE_BACKEND}"
if [[ "${STAGING_STORAGE_BACKEND}" == "gdrive" ]]; then
  echo " Drive Folder    : ${STAGING_GDRIVE_ROOT_FOLDER_NAME} (${STAGING_GDRIVE_ROOT_FOLDER_ID:-auto})"
fi
echo " Prod Isolation  : Production 'orange-intel-hub' & Jobs untouched"
echo ""
echo " Final 1-time step in browser (~1 min) to enable auto-deploy on staging:"
echo " 1. Open Cloud Build Triggers:"
echo "    https://console.cloud.google.com/cloud-build/triggers/add?project=${PROJECT_ID}&region=${REGION}"
echo " 2. Name          : Push-to-staging-auto-deployment"
echo " 3. Event         : Push to a branch"
echo " 4. Source        : Connect GitHub repository 'Chaoding1215/orange-intel-hub'"
echo " 5. Branch regex  : ^staging$"
echo " 6. Configuration : Cloud Build configuration file -> cloudbuild.staging.yaml"
echo " 7. Click Create -> Every push to 'staging' now auto-tests & updates Staging ONLY!"
echo "========================================================================"
