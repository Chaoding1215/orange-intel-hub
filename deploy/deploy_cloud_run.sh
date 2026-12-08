#!/usr/bin/env bash
# One-shot Google Cloud Run deployment script (Google Cloud Shell / Linux / macOS)
# Deploys:
#   1) Cloud Run Service: orange-intel-hub (Frontend Dashboard + FastAPI REST API)
#   2) Cloud Run Job 1  : orange-intel-daily-job (Daily Brief + 7-Day Auto-Archive)
#   3) Cloud Run Job 2  : orange-intel-monthly-cluster-job (Monthly UMAP/HDBSCAN Clustering)
#   4) Cloud Scheduler  : Automated triggers for both Cloud Run Jobs
#
# Prerequisites:
#   - Run in Google Cloud Shell (https://shell.cloud.google.com) or machine with gcloud CLI logged in
#   - Pre-create Secret Manager secrets (see deploy/CLOUD_RUN_GUIDE.md):
#       GEMINI_API_KEY, TAVILY_API_KEY, BRAVE_SEARCH_API_KEY, GDRIVE_OAUTH_TOKEN_JSON
#       (Optional: DASHBOARD_AUTH_PASS if DASHBOARD_AUTH_USER is set)

set -euo pipefail

PROJECT_ID="${PROJECT_ID:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${REGION:-europe-west1}"
TIMEZONE="${TIMEZONE:-Asia/Shanghai}"
REPO_NAME="${REPO_NAME:-orange-intel}"
IMAGE_NAME="${IMAGE_NAME:-orange-intel-hub}"
SERVICE_NAME="${SERVICE_NAME:-orange-intel-hub}"
DAILY_JOB_NAME="${DAILY_JOB_NAME:-orange-intel-daily-job}"
CLUSTER_JOB_NAME="${CLUSTER_JOB_NAME:-orange-intel-monthly-cluster-job}"
GDRIVE_ROOT_FOLDER_ID="${GDRIVE_ROOT_FOLDER_ID:-1-Qf4RhHtfGlIeHD-iw5gAuG2fQWGZ6qF}"
GDRIVE_ROOT_FOLDER_NAME="${GDRIVE_ROOT_FOLDER_NAME:-orange-intel-hub-data}"
GEMINI_MODEL_FAST="${GEMINI_MODEL_FAST:-gemini-4-hydrogen}"
GEMINI_MODEL_DEEP="${GEMINI_MODEL_DEEP:-gemini-4-neon}"
DASHBOARD_AUTH_USER="${DASHBOARD_AUTH_USER:-}"

if [[ -z "${PROJECT_ID}" ]]; then
  echo "ERROR: Please set PROJECT_ID (e.g. export PROJECT_ID=your-gcp-project-id)" >&2
  exit 1
fi

echo "==> [1/7] Configuring GCP project=${PROJECT_ID}, region=${REGION}"
gcloud config set project "${PROJECT_ID}" >/dev/null

echo "==> [2/7] Enabling required GCP APIs..."
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  secretmanager.googleapis.com \
  cloudscheduler.googleapis.com \
  drive.googleapis.com

PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
RUNTIME_SA="${RUNTIME_SA:-${PROJECT_NUMBER}-compute@developer.gserviceaccount.com}"

echo "==> [3/7] Ensuring Artifact Registry repository '${REPO_NAME}', cleanup policy & IAM roles..."
if ! gcloud artifacts repositories describe "${REPO_NAME}" --location="${REGION}" >/dev/null 2>&1; then
  gcloud artifacts repositories create "${REPO_NAME}" \
    --repository-format=docker \
    --location="${REGION}" \
    --description="Orange Group Global Intelligence Hub container images"
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "${SCRIPT_DIR}/ar_cleanup_policy.json" ]]; then
  gcloud artifacts repositories set-cleanup-policies "${REPO_NAME}" \
    --location="${REGION}" \
    --policy="${SCRIPT_DIR}/ar_cleanup_policy.json" \
    --no-dry-run >/dev/null
fi

# Grant runtime SA Secret Manager access & Cloud Run Job invocation permission (for Cloud Scheduler)
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${RUNTIME_SA}" \
  --role="roles/secretmanager.secretAccessor" \
  --condition=None >/dev/null

gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${RUNTIME_SA}" \
  --role="roles/run.invoker" \
  --condition=None >/dev/null

IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO_NAME}/${IMAGE_NAME}:latest"

echo "==> [4/7] Building & testing container image in Cloud Build (${IMAGE_URI})..."
gcloud builds submit \
  --config=cloudbuild.yaml \
  --substitutions="_REGION=${REGION},_REPO=${REPO_NAME},_IMAGE=${IMAGE_NAME},_TAG=latest,_DEPLOY=false"

COMMON_ENV_VARS="STORAGE_BACKEND=gdrive,GDRIVE_TRANSPORT=sdk,GDRIVE_ROOT_FOLDER_NAME=${GDRIVE_ROOT_FOLDER_NAME},GDRIVE_ROOT_FOLDER_ID=${GDRIVE_ROOT_FOLDER_ID},EMBEDDING_PROVIDER=gemini,GEMINI_MODEL_FAST=${GEMINI_MODEL_FAST},GEMINI_MODEL_DEEP=${GEMINI_MODEL_DEEP},AUTO_ARCHIVE_DAYS=7,WATCHLIST_EXPIRE_DAYS=7,ACTIVE_WINDOW_DAYS=30"
COMMON_SECRETS="GEMINI_API_KEY=GEMINI_API_KEY:latest,TAVILY_API_KEY=TAVILY_API_KEY:latest,BRAVE_SEARCH_API_KEY=BRAVE_SEARCH_API_KEY:latest,GDRIVE_OAUTH_TOKEN_JSON=GDRIVE_OAUTH_TOKEN_JSON:latest"
if gcloud secrets describe SERPAPI_API_KEY --project="${PROJECT_ID}" >/dev/null 2>&1; then
  COMMON_SECRETS="${COMMON_SECRETS},SERPAPI_API_KEY=SERPAPI_API_KEY:latest"
fi

SERVICE_ENV_VARS="${COMMON_ENV_VARS}"
SERVICE_SECRETS="${COMMON_SECRETS}"
if [[ -n "${DASHBOARD_AUTH_USER}" ]]; then
  SERVICE_ENV_VARS="${SERVICE_ENV_VARS},DASHBOARD_AUTH_USER=${DASHBOARD_AUTH_USER}"
  SERVICE_SECRETS="${SERVICE_SECRETS},DASHBOARD_AUTH_PASS=DASHBOARD_AUTH_PASS:latest"
fi

echo "==> [5/7] Deploying Cloud Run Service '${SERVICE_NAME}' (Dashboard + API)..."
gcloud run deploy "${SERVICE_NAME}" \
  --image="${IMAGE_URI}" \
  --region="${REGION}" \
  --platform=managed \
  --service-account="${RUNTIME_SA}" \
  --allow-unauthenticated \
  --memory=2Gi \
  --cpu=1 \
  --timeout=300 \
  --min-instances=0 \
  --max-instances=2 \
  --concurrency=20 \
  --set-env-vars="${SERVICE_ENV_VARS}" \
  --set-secrets="${SERVICE_SECRETS}"

SERVICE_URL="$(gcloud run services describe "${SERVICE_NAME}" --region="${REGION}" --format='value(status.url)')"

echo "==> [6/7] Deploying Cloud Run Jobs ('${DAILY_JOB_NAME}' & '${CLUSTER_JOB_NAME}')..."
gcloud run jobs deploy "${DAILY_JOB_NAME}" \
  --image="${IMAGE_URI}" \
  --region="${REGION}" \
  --service-account="${RUNTIME_SA}" \
  --memory=2Gi \
  --cpu=2 \
  --task-timeout=30m \
  --max-retries=1 \
  --command="python" \
  --args="-m,backend.cloud_job,--task,daily" \
  --set-env-vars="${COMMON_ENV_VARS}" \
  --set-secrets="${COMMON_SECRETS}"

gcloud run jobs deploy "${CLUSTER_JOB_NAME}" \
  --image="${IMAGE_URI}" \
  --region="${REGION}" \
  --service-account="${RUNTIME_SA}" \
  --memory=2Gi \
  --cpu=2 \
  --task-timeout=20m \
  --max-retries=1 \
  --command="python" \
  --args="-m,backend.cloud_job,--task,monthly-cluster,--months,3" \
  --set-env-vars="${COMMON_ENV_VARS}" \
  --set-secrets="${COMMON_SECRETS}"

echo "==> [7/7] Configuring Cloud Scheduler triggers (${TIMEZONE})..."
DAILY_SCHED="orange-daily-morning-brief"
MONTHLY_SCHED="orange-monthly-cluster-review"
DAILY_URI="https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT_ID}/jobs/${DAILY_JOB_NAME}:run"
MONTHLY_URI="https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT_ID}/jobs/${CLUSTER_JOB_NAME}:run"

if gcloud scheduler jobs describe "${DAILY_SCHED}" --location="${REGION}" >/dev/null 2>&1; then
  gcloud scheduler jobs update http "${DAILY_SCHED}" \
    --location="${REGION}" \
    --schedule="30 7 * * *" \
    --time-zone="${TIMEZONE}" \
    --uri="${DAILY_URI}" \
    --http-method=POST \
    --oauth-service-account-email="${RUNTIME_SA}"
else
  gcloud scheduler jobs create http "${DAILY_SCHED}" \
    --location="${REGION}" \
    --schedule="30 7 * * *" \
    --time-zone="${TIMEZONE}" \
    --uri="${DAILY_URI}" \
    --http-method=POST \
    --oauth-service-account-email="${RUNTIME_SA}"
fi

if gcloud scheduler jobs describe "${MONTHLY_SCHED}" --location="${REGION}" >/dev/null 2>&1; then
  gcloud scheduler jobs update http "${MONTHLY_SCHED}" \
    --location="${REGION}" \
    --schedule="0 9 1 * *" \
    --time-zone="${TIMEZONE}" \
    --uri="${MONTHLY_URI}" \
    --http-method=POST \
    --oauth-service-account-email="${RUNTIME_SA}"
else
  gcloud scheduler jobs create http "${MONTHLY_SCHED}" \
    --location="${REGION}" \
    --schedule="0 9 1 * *" \
    --time-zone="${TIMEZONE}" \
    --uri="${MONTHLY_URI}" \
    --http-method=POST \
    --oauth-service-account-email="${RUNTIME_SA}"
fi

echo ""
echo "=================================================================="
echo "Deployment complete!"
echo "  Dashboard URL  : ${SERVICE_URL}"
echo "  Health Check   : ${SERVICE_URL}/healthz"
echo "  Daily Job      : ${DAILY_JOB_NAME} (07:30 ${TIMEZONE})"
echo "  Monthly Job    : ${CLUSTER_JOB_NAME} (1st of month 09:00 ${TIMEZONE})"
echo "=================================================================="
echo "Quick verify:"
echo "  curl -fsS ${SERVICE_URL}/healthz"
echo "  gcloud run jobs execute ${DAILY_JOB_NAME} --region=${REGION} --args='-m,backend.cloud_job,--task,healthcheck' --wait"
