# shellcheck shell=bash disable=SC2034  # sourced by the other scripts, which use these values
# Shared settings for the Kubernetes scripts in deploy/. Sourced, not run.
# Any value can be overridden from the environment, e.g. CLUSTER=fixture-test deploy/deploy.sh

PROJECT_ID="${PROJECT_ID:-fixture-ac215-96dhbm}"
REGION="${REGION:-us-east1}"                  # GKE, Artifact Registry (Gemini itself is called on "global")
CLUSTER="${CLUSTER:-fixture-cluster}"         # GKE Autopilot cluster (regional)
NAMESPACE="${NAMESPACE:-fixture}"             # every Fixture object lives in this namespace

# Images: the Artifact Registry repository the classifier (MS3) and the tuning images already use.
REPOSITORY="${REPOSITORY:-fixture}"
REGISTRY="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPOSITORY}"
# Every service the cluster runs from our own images (chromadb uses the pinned public image).
SERVICES="api chat classifier drafter frontend rag tracker"

# Google service accounts.
#   GKE_SA       what the pods that call Vertex AI run as, through Workload Identity
#                (Kubernetes service account fixture-vertex). Vertex AI user + log writer only.
#   TUNING_SA    the Vertex AI pipeline's account (experiments/classifier_tuning/cloud/setup.sh);
#                its deploy step may update the classifier's image in the cluster.
#   CI_SA        what GitHub Actions deploys as, through Workload Identity Federation (no key file).
GKE_SA="fixture-gke@${PROJECT_ID}.iam.gserviceaccount.com"
TUNING_SA="fixture-tuning@${PROJECT_ID}.iam.gserviceaccount.com"
CI_SA="fixture-github-ci@${PROJECT_ID}.iam.gserviceaccount.com"
#   BUILD_SA     what Cloud Build runs as when build_images.sh builds the images (created for the
#                classifier in MS3 by src/classifier/cloud/setup.sh: push to the "fixture"
#                repository, read the uploaded source, write build logs). BUILD_BUCKET is where
#                Cloud Build stages the uploaded source.
BUILD_SA="fixture-builder@${PROJECT_ID}.iam.gserviceaccount.com"
BUILD_BUCKET="gs://${PROJECT_ID}_cloudbuild"
GITHUB_REPO="${GITHUB_REPO:-dylantellado/fixture}"

# The public address: a reserved global IP, and a hostname that resolves to it through sslip.io
# (34.1.2.3 -> 34-1-2-3.sslip.io), so the Google-managed certificate can be issued without buying
# a domain. Set FIXTURE_HOST to use a real domain instead (point its A record at the IP).
STATIC_IP_NAME="${STATIC_IP_NAME:-fixture-ip}"
HOST_SUFFIX="${HOST_SUFFIX:-sslip.io}"
