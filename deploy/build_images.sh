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
# Images are built for linux/amd64 (GKE's nodes) with docker buildx, also on an Apple Silicon Mac
# (emulated, so slower). Prints one image per line on stdout.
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

gcloud auth configure-docker "${REGION}-docker.pkg.dev" --quiet >/dev/null 2>&1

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
  echo "== Building $image" >&2
  docker buildx build --platform linux/amd64 --tag "$image" --push "$context" >&2
  rm -rf "$context"
  echo "$image"
done
