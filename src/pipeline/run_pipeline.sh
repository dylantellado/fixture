#!/usr/bin/env bash
# Run the Vertex AI pipeline on the data version checked out here: rebuild the data, score the
# classifier on the held-out users, and deploy it to GKE only if it passes the gate (gate.py).
#
# Usage, from the repo root after `dvc pull` and experiments/classifier_tuning/cloud/setup.sh once:
#   src/pipeline/run_pipeline.sh [--harness harnesses/prod_v1.yaml] [--notes "..."] [--direct [--wait]]
#                                [--classifier-image IMAGE] [--no-deploy] [--no-upload]
#
# 1. Copies data/base and data/generated to gs://<dvc bucket>/pipeline-inputs/<version id>/,
#    where the id comes from their DVC hashes (skipped when already there). With --no-upload (CI,
#    which has no data), the id is read from data/base.dvc and dvc.lock and the version must
#    already be uploaded: if it isn't, the script exits 2 without starting anything.
# 2. Builds the two images (data steps, tuning) by content hash, unless they exist. The classifier
#    image the deploy step may roll out is --classifier-image, or the one built from HEAD
#    (deploy/build_images.sh classifier: HEAD's code and labeling rules, tagged with the commit).
# 3. Compiles the pipeline with those images and saves it to gs://<bucket>/pipeline-templates/
#    (also as latest.json, which the trigger uses).
# 4. Writes <version id>/READY, which fires the trigger function (deploy_trigger.sh) to start
#    the run. With --direct, submits the run from here instead (no trigger needed); --no-deploy
#    (with --direct) scores and validates without deploying.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(git -C "$here" rev-parse --show-toplevel)"
cloud="$repo/experiments/classifier_tuning/cloud"
source "$cloud/config.sh"
cd "$repo"

harness="harnesses/prod_v1.yaml"; notes="pipeline run"; wait=""; direct=""
classifier_image=""; no_deploy=""; upload=1
while [ $# -gt 0 ]; do
  case "$1" in
    --harness) harness="$2"; shift 2 ;;
    --notes) notes="$2"; shift 2 ;;
    --wait) wait="--wait"; shift ;;
    --direct) direct=1; shift ;;  # submit from here instead of through the trigger
    --classifier-image) classifier_image="$2"; shift 2 ;;
    --no-deploy) no_deploy="--no-deploy"; shift ;;
    --no-upload) upload=""; shift ;;
    *) echo "unknown option $1" >&2; exit 1 ;;
  esac
done
[ -z "$no_deploy" ] || [ -n "$direct" ] || { echo "--no-deploy needs --direct (trigger runs always may deploy)" >&2; exit 1; }

# 1. The data version: DVC's hashes of data/base and data/generated.
if [ -n "$upload" ]; then
  for d in data/base data/generated; do
    [ -d "$d" ] || { echo "$d is missing: run dvc pull first" >&2; exit 1; }
  done
fi
base_md5="$(grep -m1 'md5:' data/base.dvc | awk '{print $NF}' | cut -c1-12)"
gen_md5="$(uv run --directory src/pipeline python -c "
import yaml; lock = yaml.safe_load(open('$repo/dvc.lock'))
print(next(o['md5'] for o in lock['stages']['generate']['outs'] if o['path'] == 'data/generated')[:12])")"
inputs="$DVC_BUCKET/pipeline-inputs/${base_md5}-${gen_md5}"
if [ -z "$upload" ]; then
  # Read access to this one object is enough (CI may only use pipeline-* in the bucket).
  if ! gcloud storage objects describe "$inputs/UPLOADED" >/dev/null 2>&1; then
    echo "Data version ${base_md5}-${gen_md5} isn't uploaded yet: run src/pipeline/run_pipeline.sh locally" \
         "after dvc pull (it uploads it and starts the run)." >&2
    exit 2
  fi
elif ! gcloud storage ls "$inputs/UPLOADED" >/dev/null 2>&1; then
  echo "== Uploading the data version to $inputs"
  gcloud storage cp --recursive --quiet data/base "$inputs/"
  gcloud storage cp --recursive --quiet data/generated "$inputs/"
  date -u +%FT%TZ | gcloud storage cp --quiet - "$inputs/UPLOADED"
fi

# 2. Images.
data_image="$("$cloud/build_image.sh" data | tail -1)"
tuning_image="$("$cloud/build_image.sh" tuning | tail -1)"
if [ -z "$classifier_image" ]; then
  classifier_image="$("$repo/deploy/build_images.sh" classifier | tail -1)"
fi
echo "== Classifier the deploy step may roll out: $classifier_image" >&2

# 3. Compile, save, submit.
template="$(mktemp -d)/pipeline.json"
uv run --directory src/pipeline python pipeline.py compile --data-image "$data_image" \
  --tuning-image "$tuning_image" --classifier-image "$classifier_image" --out "$template"
name="${data_image##*:}-${tuning_image##*:}-${classifier_image##*:}"
gcloud storage cp --quiet "$template" "$DVC_BUCKET/pipeline-templates/$name.json"
gcloud storage cp --quiet "$template" "$DVC_BUCKET/pipeline-templates/latest.json"
if [ -n "$direct" ]; then
  run_name="fixture-$(date -u +%Y%m%d-%H%M%S)"
  uv run --directory src/pipeline python pipeline.py submit --template "$template" --inputs "$inputs" \
    --run-name "$run_name" --harness "$harness" --notes "$notes" --region "$REGION" $wait $no_deploy
else
  # Writing READY (last, after the data and template) fires the trigger function,
  # which starts the run. Rewriting it starts another run on the same data.
  date -u +%FT%TZ | gcloud storage cp --quiet - "$inputs/READY"
  echo "== Wrote $inputs/READY: the trigger starts the pipeline (Vertex AI > Pipelines)"
fi
