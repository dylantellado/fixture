#!/usr/bin/env bash
# One-time setup so GitHub Actions can deploy to GKE without a key file (Workload Identity
# Federation). Safe to run again. Run deploy/setup_cluster.sh first.
#
# Usage (as a project owner): deploy/setup_github_ci.sh
#
# Creates in project fixture-ac215-96dhbm:
#   1. Workload identity pool "github" with an OIDC provider "github-actions" that trusts GitHub's
#      tokens only for the repository $GITHUB_REPO and only on refs/heads/main (pull requests and
#      other branches can't get Google credentials).
#   2. Service account fixture-github-ci@, which those tokens may act as, with:
#        - Artifact Registry writer on the "fixture" repository (push images)
#        - Kubernetes Engine developer (apply manifests, wait for rollouts)
#        - Vertex AI user, and acting as fixture-tuning@ (start a retraining run after a code change)
#        - read/write in the DVC bucket, but only under pipeline-* (inputs check, compiled
#          templates), and listing only with a pipeline- prefix (gcloud storage cp lists the
#          destination first); not the DVC store itself, which may hold real email (rule 6 in
#          docs/data/versions.md)
#   It prints the two GitHub secrets and the variable to set (with `gh`, or in the repo's settings).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
source "$here/config.sh"
source "$here/../experiments/classifier_tuning/cloud/config.sh"  # DVC_BUCKET
number="$(gcloud projects describe "$PROJECT_ID" --format 'value(projectNumber)')"
pool="github"; provider="github-actions"

echo "== 1. Workload identity pool and GitHub provider (repo $GITHUB_REPO, main only)"
if ! gcloud iam workload-identity-pools describe "$pool" --location global --project "$PROJECT_ID" >/dev/null 2>&1; then
  gcloud iam workload-identity-pools create "$pool" --location global --project "$PROJECT_ID" \
    --display-name "GitHub Actions"
fi
if ! gcloud iam workload-identity-pools providers describe "$provider" --workload-identity-pool "$pool" \
     --location global --project "$PROJECT_ID" >/dev/null 2>&1; then
  gcloud iam workload-identity-pools providers create-oidc "$provider" --workload-identity-pool "$pool" \
    --location global --project "$PROJECT_ID" --display-name "GitHub Actions (main)" \
    --issuer-uri "https://token.actions.githubusercontent.com" \
    --attribute-mapping "google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.ref=assertion.ref" \
    --attribute-condition "assertion.repository == '$GITHUB_REPO' && assertion.ref == 'refs/heads/main'"
fi

echo "== 2. Service account $CI_SA and its roles"
if ! gcloud iam service-accounts describe "$CI_SA" --project "$PROJECT_ID" >/dev/null 2>&1; then
  gcloud iam service-accounts create "${CI_SA%%@*}" --project "$PROJECT_ID" \
    --display-name "GitHub Actions deploys (Workload Identity Federation)"
  sleep 10
fi
gcloud iam service-accounts add-iam-policy-binding "$CI_SA" --project "$PROJECT_ID" \
  --role roles/iam.workloadIdentityUser \
  --member "principalSet://iam.googleapis.com/projects/$number/locations/global/workloadIdentityPools/$pool/attribute.repository/$GITHUB_REPO" >/dev/null
gcloud artifacts repositories add-iam-policy-binding "$REPOSITORY" --location "$REGION" --project "$PROJECT_ID" \
  --member "serviceAccount:$CI_SA" --role roles/artifactregistry.writer >/dev/null
for role in roles/container.developer roles/aiplatform.user; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member "serviceAccount:$CI_SA" --role "$role" \
    --condition None >/dev/null
done
gcloud iam service-accounts add-iam-policy-binding "$TUNING_SA" --project "$PROJECT_ID" \
  --member "serviceAccount:$CI_SA" --role roles/iam.serviceAccountUser >/dev/null
gcloud storage buckets add-iam-policy-binding "$DVC_BUCKET" --member "serviceAccount:$CI_SA" \
  --role roles/storage.objectUser \
  --condition "expression=resource.name.startsWith('projects/_/buckets/${DVC_BUCKET#gs://}/objects/pipeline-'),title=pipeline-folders-only" >/dev/null
# Listing is checked on the bucket, not on objects, so the condition above never allows it. This
# one does, but only for a list whose prefix starts with pipeline- (the attribute is empty for any
# other request). The ^;^ makes ; the separator, because the expression contains a comma.
gcloud storage buckets add-iam-policy-binding "$DVC_BUCKET" --member "serviceAccount:$CI_SA" \
  --role roles/storage.objectViewer \
  --condition "^;^expression=api.getAttribute('storage.googleapis.com/objectListPrefix', '').startsWith('pipeline-');title=pipeline-list-only" >/dev/null

provider_name="projects/$number/locations/global/workloadIdentityPools/$pool/providers/$provider"
ip="$(gcloud compute addresses describe "$STATIC_IP_NAME" --global --project "$PROJECT_ID" --format 'value(address)')"
cat <<EOF

Done. In GitHub (Settings -> Secrets and variables -> Actions), or with the gh CLI:
  gh secret set GCP_WORKLOAD_IDENTITY_PROVIDER --body "$provider_name"
  gh secret set GCP_SERVICE_ACCOUNT --body "$CI_SA"
  gh variable set DEPLOY_TO_GKE --body true
  gh variable set FIXTURE_HOST --body "${ip//./-}.$HOST_SUFFIX"   # the CI account can't look up the IP itself

The deploy job in .github/workflows/ci.yml runs only when DEPLOY_TO_GKE is true, so set it after
the first manual deploy works, and set it to false before deleting the cluster.
EOF
