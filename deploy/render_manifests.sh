#!/usr/bin/env bash
# Fill in the __PLACEHOLDERS__ in deploy/k8s/ and write ready-to-apply manifests to OUT_DIR.
#
# Usage: TAG=<image tag> HOST=<public hostname> CLASSIFIER_IMAGE=<full image> \
#          deploy/render_manifests.sh OUT_DIR
#
# Used by deploy.sh, and by CI (with dummy values) to validate the manifests. Plain sed, so what
# gets applied is exactly the committed YAML with these values in it:
#   __PROJECT_ID__ __REGISTRY__ __TAG__ __HOST__ __CLASSIFIER_IMAGE__ __GKE_SA__ __STATIC_IP_NAME__
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
source "$here/config.sh"
out="${1:?usage: render_manifests.sh OUT_DIR}"
: "${TAG:?set TAG}" "${HOST:?set HOST}"
CLASSIFIER_IMAGE="${CLASSIFIER_IMAGE:-$REGISTRY/classifier:$TAG}"

mkdir -p "$out/jobs"
render() {
  sed -e "s|__PROJECT_ID__|$PROJECT_ID|g" \
      -e "s|__CLASSIFIER_IMAGE__|$CLASSIFIER_IMAGE|g" \
      -e "s|__REGISTRY__|$REGISTRY|g" \
      -e "s|__TAG__|$TAG|g" \
      -e "s|__HOST__|$HOST|g" \
      -e "s|__GKE_SA__|$GKE_SA|g" \
      -e "s|__STATIC_IP_NAME__|$STATIC_IP_NAME|g" \
      "$1" > "$2"
}
for f in "$here"/k8s/*.yaml; do render "$f" "$out/$(basename "$f")"; done
for f in "$here"/k8s/jobs/*.yaml; do render "$f" "$out/jobs/$(basename "$f")"; done

# Every placeholder must be filled: a leftover one would deploy a broken name.
if grep -rn '__[A-Z_]*__' "$out"; then
  echo "unfilled placeholders above" >&2
  exit 1
fi
echo "rendered $(find "$out" -name '*.yaml' | wc -l | tr -d ' ') manifests into $out" >&2
