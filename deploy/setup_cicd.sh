#!/usr/bin/env bash
# One-shot CI/CD setup helper for GCP Cloud Build Trigger + Artifact Registry auto-cleanup
#
# What this script configures:
#   1) Grants Cloud Build service accounts IAM permissions to deploy Cloud Run Service/Jobs
#   2) Applies deploy/ar_cleanup_policy.json to keep only the most recent 2 images in Artifact Registry
#   3) Prints the Cloud Console link to connect GitHub (Chaoding1215/orange-intel-hub -> ^main$)
#
# Usage in Google Cloud Shell:
#   export PROJECT_ID="your-gcp-project-id"
#   export REGION="europe-west1"
#   chmod +x deploy/setup_cicd.sh && ./deploy/setup_cicd.sh

set -euo pipefail

PROJECT_ID="${PROJECT_ID:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${REGION:-europe-west1}"
REPO_NAME="${REPO_NAME:-orange-intel}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
POLICY_FILE="${SCRIPT_DIR}/ar_cleanup_policy.json"

if [[ -z "${PROJECT_ID}" ]]; then
  echo "ERROR: Please set PROJECT_ID (e.g. export PROJECT_ID=your-gcp-project-id)" >&2
  exit 1
fi

if [[ ! -f "${POLICY_FILE}" ]]; then
  echo "ERROR: Cleanup policy file not found: ${POLICY_FILE}" >&2
  exit 1
fi

echo "==> [1/3] Enabling Cloud Build & Artifact Registry APIs (project=${PROJECT_ID}, region=${REGION})..."
gcloud config set project "${PROJECT_ID}" >/dev/null
gcloud services enable cloudbuild.googleapis.com artifactregistry.googleapis.com run.googleapis.com

PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
CB_LEGACY_SA="${PROJECT_NUMBER}@cloudbuild.gserviceaccount.com"
COMPUTE_SA="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"

echo "==> [2/3] Granting Cloud Build deployment permissions (Cloud Run Admin + SA User + AR Writer)..."
for SA in "${CB_LEGACY_SA}" "${COMPUTE_SA}"; do
  for ROLE in roles/run.admin roles/iam.serviceAccountUser roles/artifactregistry.writer roles/logging.logWriter; do
    gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
      --member="serviceAccount:${SA}" \
      --role="${ROLE}" \
      --condition=None >/dev/null
  done
done

echo "==> [3/3] Applying Artifact Registry cleanup policy (keep latest 2 images, auto-delete older)..."
gcloud artifacts repositories set-cleanup-policies "${REPO_NAME}" \
  --project="${PROJECT_ID}" \
  --location="${REGION}" \
  --policy="${POLICY_FILE}" \
  --no-dry-run

echo ""
echo "==> Active Artifact Registry cleanup policies for '${REPO_NAME}':"
gcloud artifacts repositories list-cleanup-policies "${REPO_NAME}" \
  --project="${PROJECT_ID}" \
  --location="${REGION}"

echo ""
echo "========================================================================"
echo " CI/CD IAM & Artifact Registry Cleanup (Keep 2) Configured!"
echo "========================================================================"
echo " Next step (1-time in browser, ~1 min):"
echo " 1. Open Cloud Build Triggers:"
echo "    https://console.cloud.google.com/cloud-build/triggers/add?project=${PROJECT_ID}&region=${REGION}"
echo " 2. Event         : Push to a branch"
echo " 3. Source        : Connect GitHub repository 'Chaoding1215/orange-intel-hub'"
echo " 4. Branch regex  : ^main$"
echo " 5. Configuration : Cloud Build configuration file (cloudbuild.yaml)"
echo " 6. Click Create -> Every push/merge to 'main' will now auto-test & deploy!"
echo "========================================================================"
