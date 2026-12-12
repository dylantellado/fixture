#!/usr/bin/env bash
# Build and push Fixture's images to Artifact Registry, tagged with the commit.
#
# Usage: deploy/build_images.sh [--tag TAG] [SERVICE ...]     (default: every service in config.sh)
#
# Each image is built from the last commit (git HEAD), never from uncommitted edits, so a tag always
# names the exact code inside. An image whose tag already exists is not rebuilt. The classifier's
# build folder comes from src/classifier/cloud/build_context.sh: its code plus the exact
# docs/data/labeling_rules.md of the commit (the same image Cloud Run's deploy.sh builds).
#
# Where the images are built (IMAGE_BUILDER), both for linux/amd64 (GKE's nodes), same tags:
#   cloudbuild (default)  Cloud Build in the project, as fixture-builder@ (BUILD_SA in config.sh):
#                         only the source is uploaded, so nothing is built or stored on this machine
#   docker                local docker buildx, pushing from here (emulated on an Apple Silicon Mac,
#                         so slower). CI uses it: its service account may push images but not run
#                         Cloud Build.
# Prints one image per line on stdout.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
source "$here/config.sh"
repo="$(git -C "$here" rev-parse --show-toplevel)"

tag=""
while [ $# -gt 0 ]; do
  case "$1" in
    --tag) tag="$2"; shift 2 ;;
    -*) echo "unknown option $1" >&2; exit 1 ;;
    *) break ;;
  esac
done
tag="${tag:-$(git -C "$repo" rev-parse --short=12 HEAD)}"
services="${*:-$SERVICES}"
builder="${IMAGE_BUILDER:-cloudbuild}"
case "$builder" in
  cloudbuild) ;;
  docker) gcloud auth configure-docker "${REGION}-docker.pkg.dev" --quiet >/dev/null 2>&1 ;;
  *) echo "IMAGE_BUILDER must be cloudbuild or docker, not $builder" >&2; exit 1 ;;
esac

for service in $services; do
  image="$REGISTRY/$service:$tag"
  if gcloud artifacts docker images describe "$image" --project "$PROJECT_ID" >/dev/null 2>&1; then
    echo "== $image already exists" >&2
    echo "$image"
    continue
  fi
  context="$(mktemp -d)"
  if [ "$service" = classifier ]; then
    "$repo/src/classifier/cloud/build_context.sh" "$context"
  else
    [ -f "$repo/src/$service/Dockerfile" ] || { echo "no src/$service/Dockerfile" >&2; exit 1; }
    git -C "$repo" archive HEAD "src/$service" | tar -x -C "$context" --strip-components=2
  fi
  echo "== Building $image ($builder)" >&2
  if [ "$builder" = docker ]; then
    docker buildx build --platform linux/amd64 --tag "$image" --push "$context" >&2
  else
    # Uploads the folder, builds it with deploy/cloudbuild.yaml and pushes the image; waits until done.
    gcloud builds submit "$context" --project "$PROJECT_ID" --region "$REGION" \
      --config "$here/cloudbuild.yaml" --substitutions "_IMAGE=$image" \
      --service-account "projects/$PROJECT_ID/serviceAccounts/$BUILD_SA" \
      --gcs-source-staging-dir "$BUILD_BUCKET/source" >&2
  fi
  rm -rf "$context"
  echo "$image"
done
