#!/usr/bin/env bash
# Manual scaling demo for MS5: scale stateless services up to 3 replicas and back down to 1, and
# show the autoscalers. Every command and its output is saved to docs/evidence/ms5/scaling_demo.log.
#
# Usage (after deploy/deploy.sh): deploy/scaling_demo.sh [DEPLOYMENT ...]   (default: tracker drafter)
#
# Only stateless services are scaled here. The api and chat have HorizontalPodAutoscalers, which
# would undo a manual `kubectl scale`; the frontend and chromadb keep data on a single-node disk
# and stay at one replica (docs/deployment.md, "Scaling").
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
source "$here/config.sh"
repo="$(git -C "$here" rev-parse --show-toplevel)"
log="$repo/docs/evidence/ms5/scaling_demo.log"
deployments="${*:-tracker drafter}"
mkdir -p "$(dirname "$log")"

gcloud container clusters get-credentials "$CLUSTER" --region "$REGION" --project "$PROJECT_ID" >/dev/null 2>&1
k() { kubectl -n "$NAMESPACE" "$@"; }

# Print a command like a terminal would, run it, and save both.
run() {
  echo "\$ kubectl -n $NAMESPACE $*" | tee -a "$log"
  k "$@" 2>&1 | tee -a "$log"
  echo | tee -a "$log"
}
note() { echo "# $*" | tee -a "$log"; }

# Wait until a Deployment has exactly N pods (terminating ones included) and all are ready.
wait_for() {
  local deployment="$1" want="$2"
  for _ in $(seq 1 60); do
    local pods ready
    pods="$(k get pods -l "app=$deployment" --no-headers 2>/dev/null | wc -l | tr -d ' ')"
    ready="$(k get deployment "$deployment" -o jsonpath='{.status.readyReplicas}')"
    [ "$pods" = "$want" ] && [ "${ready:-0}" = "$want" ] && return 0
    sleep 5
  done
  echo "timed out waiting for $want ready pods of $deployment" >&2
  return 1
}

: > "$log"
note "Fixture on GKE: manual scaling demo, $(date -u +%Y-%m-%dT%H:%M:%SZ)"
note "cluster $CLUSTER ($REGION), namespace $NAMESPACE, kubectl $(kubectl version --client -o json | python3 -c 'import json,sys; print(json.load(sys.stdin)["clientVersion"]["gitVersion"])')"
echo | tee -a "$log"

note "Before: every Deployment, and the autoscalers on api and chat"
run get deployments
run get hpa

for d in $deployments; do
  note "Scale $d UP to 3 replicas"
  run scale "deployment/$d" --replicas=3
  run rollout status "deployment/$d" --timeout=300s
  wait_for "$d" 3
  run get pods -l "app=$d" -o wide
  note "The Service now spreads requests over all 3 pods:"
  run get endpointslices -l "kubernetes.io/service-name=$d"
done

note "All pods while scaled up"
run get pods

for d in $deployments; do
  note "Scale $d DOWN to 1 replica"
  run scale "deployment/$d" --replicas=1
  wait_for "$d" 1
  run get pods -l "app=$d" -o wide
done

note "After: back to one replica each"
run get deployments
note "Autoscalers (they scale api and chat between 1 and 3 replicas on CPU, by themselves)"
run get hpa
run describe hpa chat

echo "Saved to ${log#"$repo"/}"
