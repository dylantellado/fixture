#!/usr/bin/env bash
# Deploy Fixture to the GKE cluster: build and push the images, apply the manifests, wait for the
# rollout. Run deploy/setup_cluster.sh once first. CI runs this on every merge to main.
#
# Usage, from anywhere in the repo:
#   deploy/deploy.sh                     build HEAD, deploy it
#   deploy/deploy.sh --index             ... and (re)build the demo search index (needs `dvc pull`)
#   deploy/deploy.sh --tag 0123abcd4567  deploy images already pushed with this tag (CI passes the commit)
#   deploy/deploy.sh --no-build          don't build; the images for the tag must exist
#   deploy/deploy.sh --classifier-image IMAGE   force the classifier's image (e.g. roll back); see below
#   IMAGE_BUILDER=docker deploy/deploy.sh       build with local Docker instead of Cloud Build (CI does)
#
# Steps:
#   1. Tag = the commit (12 characters). Only committed code is built (build_images.sh).
#   2. Hostname = the reserved IP as <a-b-c-d>.sslip.io (or FIXTURE_HOST).
#   3. Build and push every image that doesn't exist yet (Cloud Build by default; build_images.sh).
#   4. Point kubectl at the cluster.
#   5. The classifier keeps the image it runs: only the ML gate changes it (src/pipeline,
#      docs/ml_workflow.md). On the very first deploy there is none, so it gets this commit's.
#   6. Render deploy/k8s/ with these values and kubectl apply it.
#   7. Wait until every Deployment has rolled out.
#   8. With --index: load the demo corpus into the ConfigMap rag-corpus and run the rag-index Job.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
source "$here/config.sh"
repo="$(git -C "$here" rev-parse --show-toplevel)"
cd "$repo"

tag=""; index=""; build=1; classifier_image=""
while [ $# -gt 0 ]; do
  case "$1" in
    --tag) tag="$2"; shift 2 ;;
    --index) index=1; shift ;;
    --no-build) build=""; shift ;;
    --classifier-image) classifier_image="$2"; shift 2 ;;
    *) echo "unknown option $1 (see the top of deploy/deploy.sh)" >&2; exit 1 ;;
  esac
done

# 1. Tag.
if [ -z "$tag" ]; then
  tag="$(git rev-parse --short=12 HEAD)"
  if [ -n "$(git status --porcelain -- src deploy docs/data/labeling_rules.md)" ]; then
    echo "== Note: uncommitted changes are NOT deployed; images are built from commit $tag" >&2
  fi
fi

# 2. Public hostname.
if [ -z "${FIXTURE_HOST:-}" ]; then
  ip="$(gcloud compute addresses describe "$STATIC_IP_NAME" --global --project "$PROJECT_ID" --format 'value(address)')"
  [ -n "$ip" ] || { echo "no static IP $STATIC_IP_NAME: run deploy/setup_cluster.sh first" >&2; exit 1; }
  FIXTURE_HOST="${ip//./-}.$HOST_SUFFIX"
fi
echo "== Deploying commit $tag to https://$FIXTURE_HOST" >&2

# 3. Images.
if [ -n "$build" ]; then
  "$here/build_images.sh" --tag "$tag" >/dev/null
fi

# 4. kubectl context (also installs nothing: needs kubectl and gke-gcloud-auth-plugin).
gcloud container clusters get-credentials "$CLUSTER" --region "$REGION" --project "$PROJECT_ID" >/dev/null
kubectl get namespace "$NAMESPACE" >/dev/null 2>&1 || kubectl apply -f "$here/k8s/namespace.yaml"
for secret in fixture-web-secrets fixture-oauth-client; do
  kubectl -n "$NAMESPACE" get secret "$secret" >/dev/null 2>&1 \
    || { echo "missing Secret $secret: run deploy/setup_cluster.sh first" >&2; exit 1; }
done

# 5. Which classifier image.
if [ -z "$classifier_image" ]; then
  classifier_image="$(kubectl -n "$NAMESPACE" get deployment classifier \
    -o jsonpath='{.spec.template.spec.containers[0].image}' 2>/dev/null || true)"
  if [ -n "$classifier_image" ]; then
    echo "== Classifier keeps $classifier_image (only the ML gate changes it)" >&2
  else
    classifier_image="$REGISTRY/classifier:$tag"
    [ -n "$build" ] || "$here/build_images.sh" --tag "$tag" classifier >/dev/null
    echo "== First deploy: classifier from this commit ($classifier_image)." >&2
    echo "   Validate it with the pipeline: src/pipeline/run_pipeline.sh --direct (docs/ml_workflow.md)" >&2
  fi
fi

# 6. Render and apply. Jobs are applied separately (step 8): a Job can't be changed in place.
rendered="$(mktemp -d)"
trap 'rm -rf "$rendered"' EXIT
TAG="$tag" HOST="$FIXTURE_HOST" CLASSIFIER_IMAGE="$classifier_image" "$here/render_manifests.sh" "$rendered"
kubectl apply -f "$rendered/namespace.yaml"
kubectl apply -f "$rendered"

# 7. Rollout. ChromaDB first: the api and the index need it.
for deployment in chromadb api classifier drafter tracker chat frontend; do
  kubectl -n "$NAMESPACE" rollout status "deployment/$deployment" --timeout=600s
done

# 8. Search index for the demo mailboxes (fictional emails only).
if [ -n "$index" ]; then
  for f in data/processed/messages.jsonl data/processed/manifest.json data/source/users.json; do
    [ -f "$f" ] || { echo "$f is missing: run dvc pull first" >&2; exit 1; }
  done
  # Warn if the local data isn't the version this commit's dvc.lock names.
  locked="$(awk '/path: data\/processed\/messages.jsonl/{f=1} f && /md5:/{print $2; exit}' dvc.lock)"
  actual="$(python3 -c 'import hashlib,sys; print(hashlib.md5(open(sys.argv[1],"rb").read()).hexdigest())' \
    data/processed/messages.jsonl)"
  [ "$locked" = "$actual" ] || echo "== Warning: data/processed/messages.jsonl differs from dvc.lock (run dvc pull)" >&2
  echo "== Loading the demo corpus (md5 $actual) into ConfigMap rag-corpus" >&2
  # Server-side apply: the corpus is ~600 KB, too big for kubectl's client-side annotation.
  kubectl -n "$NAMESPACE" create configmap rag-corpus \
    --from-file=messages.jsonl=data/processed/messages.jsonl \
    --from-file=manifest.json=data/processed/manifest.json \
    --from-file=users.json=data/source/users.json \
    --dry-run=client -o yaml | kubectl apply --server-side --force-conflicts -f -
  kubectl -n "$NAMESPACE" delete job rag-index --ignore-not-found
  kubectl apply -f "$rendered/jobs/rag-index.yaml"
  echo "== Waiting for the rag-index Job (a few minutes)" >&2
  status=""
  for _ in $(seq 1 120); do
    status="$(kubectl -n "$NAMESPACE" get job rag-index \
      -o jsonpath='{.status.conditions[?(@.status=="True")].type}')"
    case "$status" in *Complete*|*Failed*) break ;; esac
    sleep 10
  done
  kubectl -n "$NAMESPACE" logs job/rag-index --tail 20 || true
  case "$status" in
    *Complete*) echo "== Index built" >&2 ;;
    *) echo "== rag-index did not complete (status: ${status:-running}); see the logs above" >&2; exit 1 ;;
  esac
fi

echo
echo "Deployed commit $tag (classifier: $classifier_image)."
echo "App:         https://$FIXTURE_HOST   (the certificate needs 15-60 min after the first deploy)"
echo "Certificate: kubectl -n $NAMESPACE get managedcertificate fixture-cert"
echo "Pods:        kubectl -n $NAMESPACE get pods"
