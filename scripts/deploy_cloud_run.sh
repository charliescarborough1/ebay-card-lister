#!/usr/bin/env bash
set -euo pipefail

# Deploy the eBay Card Lister MCP server to Google Cloud Run.
# Required environment variables:
#   GCP_PROJECT_ID       - Google Cloud project ID
#   GCP_REGION           - Cloud Run region (default: us-central1)
#   SERVICE_NAME         - Cloud Run service name (default: ebay-lister-mcp)
#   GCS_BUCKET_NAME      - Staging Cloud Storage bucket name
#   ALLOWED_GOOGLE_EMAILS - Comma-separated allowlisted Google account(s)
#   EBAY_ENV             - sandbox | production (default: sandbox)
#   SERVICE_ACCOUNT      - Service account email with GCS, Secret Manager, Drive access

GCP_PROJECT_ID="${GCP_PROJECT_ID:?Set GCP_PROJECT_ID}"
GCP_REGION="${GCP_REGION:-us-central1}"
SERVICE_NAME="${SERVICE_NAME:-ebay-lister-mcp}"
GCS_BUCKET_NAME="${GCS_BUCKET_NAME:?Set GCS_BUCKET_NAME}"
ALLOWED_GOOGLE_EMAILS="${ALLOWED_GOOGLE_EMAILS:?Set ALLOWED_GOOGLE_EMAILS}"
EBAY_ENV="${EBAY_ENV:-sandbox}"
DRIVE_INBOX_FOLDER_ID="${DRIVE_INBOX_FOLDER_ID:-}"
SERVICE_ACCOUNT="${SERVICE_ACCOUNT:-}"

SA_FLAG=()
if [[ -n "$SERVICE_ACCOUNT" ]]; then
  SA_FLAG=(--service-account "$SERVICE_ACCOUNT")
fi

echo "Deploying ${SERVICE_NAME} to Cloud Run (${GCP_PROJECT_ID}/${GCP_REGION}, EBAY_ENV=${EBAY_ENV})..."

gcloud run deploy "${SERVICE_NAME}" \
  --project "${GCP_PROJECT_ID}" \
  --region "${GCP_REGION}" \
  --source . \
  --allow-unauthenticated \
  --memory 1Gi \
  --cpu 1 \
  --min-instances 0 \
  --max-instances 3 \
  --timeout 300 \
  ${SA_FLAG[@]+"${SA_FLAG[@]}"} \
  --set-env-vars "GCP_PROJECT_ID=${GCP_PROJECT_ID},GCS_BUCKET_NAME=${GCS_BUCKET_NAME},STORAGE_BACKEND=gcs,USE_SECRET_MANAGER=true,AUTH_ENABLED=true,ALLOWED_GOOGLE_EMAILS=${ALLOWED_GOOGLE_EMAILS},EBAY_ENV=${EBAY_ENV},DRIVE_INBOX_FOLDER_ID=${DRIVE_INBOX_FOLDER_ID}"

SERVICE_URL="$(gcloud run services describe "${SERVICE_NAME}" --project "${GCP_PROJECT_ID}" --region "${GCP_REGION}" --format 'value(status.url)')"
echo "Updating SERVER_BASE_URL=${SERVICE_URL}..."
gcloud run services update "${SERVICE_NAME}" \
  --project "${GCP_PROJECT_ID}" \
  --region "${GCP_REGION}" \
  --update-env-vars "SERVER_BASE_URL=${SERVICE_URL},EBAY_NOTIFICATION_ENDPOINT_URL=${SERVICE_URL}/ebay/account-deletion"

echo ""
echo "Deployment complete!"
echo "  MCP endpoint:     ${SERVICE_URL}/mcp"
echo "  Health check:     ${SERVICE_URL}/healthz"
echo "  OAuth callback:   ${SERVICE_URL}/auth/callback"
echo "  eBay MADN hook:   ${SERVICE_URL}/ebay/account-deletion"
