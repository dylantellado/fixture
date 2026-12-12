#!/usr/bin/env bash
# Delete the GKE deployment to stop its cost (about $4 a day while it runs; docs/deployment.md).
#
# Usage: deploy/teardown.sh --yes
#
# Deletes the cluster (with every pod, disk and the demo index), the load balancer and certificate
# it created, and the static IP. Keeps the images in Artifact Registry, the service accounts and
# the GitHub setup, so deploy/setup_cluster.sh and deploy/deploy.sh --index bring it all back
# (with a new IP, hence a new hostname and redirect URI). Signed-in users' stored logins and rules
# (fixture.db on the frontend's disk) are deleted too.
# Set the GitHub variable DEPLOY_TO_GKE to false first, or the next merge's deploy job fails.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
source "$here/config.sh"
[ "${1:-}" = "--yes" ] || { echo "This deletes the cluster $CLUSTER and the IP $STATIC_IP_NAME. Rerun with --yes." >&2; exit 1; }

gcloud container clusters get-credentials "$CLUSTER" --region "$REGION" --project "$PROJECT_ID" >/dev/null 2>&1 || true
# Delete the Ingress first, so GKE removes the load balancer it made before the cluster goes away.
kubectl -n "$NAMESPACE" delete ingress fixture --ignore-not-found --wait=true || true
gcloud container clusters delete "$CLUSTER" --region "$REGION" --project "$PROJECT_ID" --quiet
gcloud compute addresses delete "$STATIC_IP_NAME" --global --project "$PROJECT_ID" --quiet
echo "Deleted. Images, service accounts and the GitHub setup are kept."
