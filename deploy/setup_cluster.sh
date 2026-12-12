#!/usr/bin/env bash
# One-time Google Cloud and Kubernetes setup for Fixture on GKE. Safe to run again: every step
# checks before it creates.
#
# Usage (as a project owner, from the repo root, with .env and secrets/web_credentials.json):
#   deploy/setup_cluster.sh
#
# Creates in project fixture-ac215-96dhbm (region us-east1):
#   1. APIs: GKE, Artifact Registry, Compute (load balancer, static IP), Vertex AI
#   2. Artifact Registry repository "fixture" (exists already if the classifier was deployed in MS3)
#   3. GKE Autopilot cluster "fixture-cluster": Google manages the nodes and scales them with the
#      pods, and Workload Identity is always on
#   4. Global static IP "fixture-ip" for the load balancer (the app's address)
#   5. Workload Identity for Vertex AI: Google service account fixture-gke@ (Vertex AI user and
#      log writer only), which the Kubernetes service account fixture/fixture-vertex may act as.
#      No key files.
#   6. The ML pipeline's account (fixture-tuning@) may update Deployments in the cluster, for the
#      pipeline's deploy step (roles/container.developer)
#   7. Kubernetes namespace "fixture" and two Secrets, from local files (values never printed or
#      committed):
#        fixture-web-secrets   SESSION_SECRET and TOKEN_ENCRYPTION_KEY, from .env
#        fixture-oauth-client  web_credentials.json, from secrets/ (the "Fixture Web" OAuth client)
#
# Then: deploy/deploy.sh --index (docs/deployment.md has the full order, including the redirect
# URI to add to the OAuth client and the GitHub Actions setup).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
source "$here/config.sh"
repo="$(git -C "$here" rev-parse --show-toplevel)"
cd "$repo"

# Check the local files first, so nothing is created if they're missing.
[ -f .env ] || { echo ".env is missing (copy .env.example and fill it in)" >&2; exit 1; }
[ -f secrets/web_credentials.json ] || { echo "secrets/web_credentials.json is missing (ask a teammate)" >&2; exit 1; }
for key in SESSION_SECRET TOKEN_ENCRYPTION_KEY; do
  grep -q "^$key=." .env || { echo "$key is empty in .env" >&2; exit 1; }
done

echo "== 1. APIs"
gcloud services enable container.googleapis.com artifactregistry.googleapis.com compute.googleapis.com \
  aiplatform.googleapis.com iamcredentials.googleapis.com --project "$PROJECT_ID"

echo "== 2. Artifact Registry repository $REPOSITORY"
if ! gcloud artifacts repositories describe "$REPOSITORY" --location "$REGION" --project "$PROJECT_ID" >/dev/null 2>&1; then
  gcloud artifacts repositories create "$REPOSITORY" --repository-format docker --location "$REGION" \
    --project "$PROJECT_ID" --description "Fixture images"
fi

echo "== 3. GKE Autopilot cluster $CLUSTER (creating one takes 5-10 minutes)"
if ! gcloud container clusters describe "$CLUSTER" --region "$REGION" --project "$PROJECT_ID" >/dev/null 2>&1; then
  gcloud container clusters create-auto "$CLUSTER" --region "$REGION" --project "$PROJECT_ID" \
    --release-channel regular
fi
gcloud container clusters get-credentials "$CLUSTER" --region "$REGION" --project "$PROJECT_ID"

echo "== 4. Static IP $STATIC_IP_NAME"
if ! gcloud compute addresses describe "$STATIC_IP_NAME" --global --project "$PROJECT_ID" >/dev/null 2>&1; then
  gcloud compute addresses create "$STATIC_IP_NAME" --global --project "$PROJECT_ID"
fi
ip="$(gcloud compute addresses describe "$STATIC_IP_NAME" --global --project "$PROJECT_ID" --format 'value(address)')"
host="${FIXTURE_HOST:-${ip//./-}.$HOST_SUFFIX}"

echo "== 5. Workload Identity: $GKE_SA <- $NAMESPACE/fixture-vertex"
if ! gcloud iam service-accounts describe "$GKE_SA" --project "$PROJECT_ID" >/dev/null 2>&1; then
  gcloud iam service-accounts create "${GKE_SA%%@*}" --project "$PROJECT_ID" \
    --display-name "Fixture on GKE (Vertex AI calls)"
  sleep 10  # a new account takes a few seconds before it can get roles
fi
for role in roles/aiplatform.user roles/logging.logWriter; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member "serviceAccount:$GKE_SA" --role "$role" \
    --condition None >/dev/null
done
gcloud iam service-accounts add-iam-policy-binding "$GKE_SA" --project "$PROJECT_ID" \
  --role roles/iam.workloadIdentityUser \
  --member "serviceAccount:$PROJECT_ID.svc.id.goog[$NAMESPACE/fixture-vertex]" >/dev/null

echo "== 6. The pipeline's deploy step ($TUNING_SA) may update the classifier's Deployment"
if gcloud iam service-accounts describe "$TUNING_SA" --project "$PROJECT_ID" >/dev/null 2>&1; then
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member "serviceAccount:$TUNING_SA" \
    --role roles/container.developer --condition None >/dev/null
else
  echo "   $TUNING_SA doesn't exist yet: run experiments/classifier_tuning/cloud/setup.sh, then this again" >&2
fi

echo "== 7. Namespace and Secrets"
kubectl apply -f "$here/k8s/namespace.yaml"
# The two values go through a private temporary file, never the command line or the terminal.
env_file="$(mktemp)"
trap 'rm -f "$env_file"' EXIT
chmod 600 "$env_file"
grep -E '^(SESSION_SECRET|TOKEN_ENCRYPTION_KEY)=' .env > "$env_file"
kubectl -n "$NAMESPACE" create secret generic fixture-web-secrets --from-env-file "$env_file" \
  --dry-run=client -o yaml | kubectl apply -f - >/dev/null
kubectl -n "$NAMESPACE" create secret generic fixture-oauth-client \
  --from-file web_credentials.json=secrets/web_credentials.json \
  --dry-run=client -o yaml | kubectl apply -f - >/dev/null
echo "   Secrets fixture-web-secrets and fixture-oauth-client are set"

cat <<EOF

Done. The app's address will be https://$host

Next:
  1. Google Auth Platform -> Clients -> "Fixture Web": add this authorized redirect URI:
       https://$host/auth/callback
     (and $host under Branding -> Authorized domains if Google asks for it)
  2. dvc pull && deploy/deploy.sh --index
  3. Optional, for deploys from GitHub Actions: deploy/setup_github_ci.sh
EOF
