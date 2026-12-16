#!/usr/bin/env bash
# Show the api's autoscaler reacting to load (MS5: "vary the load and show how the cluster
# responds"). Starts one temporary pod in the cluster that sends many parallel requests to the
# api's /health (no Gemini, no Vertex AI, no user data) for LOAD_SECONDS, records the autoscaler
# and the api pods every 20 seconds while it scales up and, after the load stops, back down, then
# deletes the pod. Saves everything to docs/evidence/ms5/load_test.log.
#
# Usage (kubectl pointed at the cluster, as for deploy/scaling_demo.sh): deploy/load_test.sh
set -euo pipefail
repo="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
source "$repo/deploy/config.sh"
ns="${NAMESPACE:-fixture}"
log="$repo/docs/evidence/ms5/load_test.log"
pod="fixture-load-test"
LOAD_SECONDS="${LOAD_SECONDS:-360}"   # long enough for the autoscaler to reach 3 pods
WORKERS="${WORKERS:-40}"              # parallel request loops in the load pod
WATCH_DOWN_SECONDS="${WATCH_DOWN_SECONDS:-480}"  # the autoscaler waits 5 minutes before scaling down

: > "$log"
say() { echo "$*" | tee -a "$log"; }
run() { say "\$ $*"; "$@" 2>&1 | tee -a "$log"; say ""; }
snapshot() {  # one line of the autoscaler, then the api pods
  say "# $(date -u +%H:%M:%S) UTC"
  kubectl -n "$ns" get hpa api --no-headers 2>&1 | tee -a "$log"
  kubectl -n "$ns" get pods -l app=api --no-headers 2>&1 | awk '{print "  pod", $1, $2, $3}' | tee -a "$log"
}
cleanup() { kubectl -n "$ns" delete pod "$pod" --ignore-not-found --wait=false >/dev/null 2>&1 || true; }
trap cleanup EXIT

say "# Load test of the api autoscaler, $(date -u +%Y-%m-%dT%H:%M:%SZ)"
say "# The api asks for 250m CPU; its HPA adds pods (1 to 3) when the average is above 70% of that."
run kubectl -n "$ns" get hpa api
run kubectl -n "$ns" get deployment api

say "# Start the load: $WORKERS parallel loops of GET http://api:8000/health for ${LOAD_SECONDS}s"
run kubectl -n "$ns" run "$pod" --image=busybox:1.36 --restart=Never --labels=app=load-test \
  --command -- sh -c "for i in \$(seq $WORKERS); do (while true; do wget -q -O /dev/null http://api:8000/health; done) & done; sleep $LOAD_SECONDS"
kubectl -n "$ns" wait --for=condition=Ready "pod/$pod" --timeout=180s >/dev/null 2>&1 || true

say "# Under load: the autoscaler every 20 seconds"
end=$((SECONDS + LOAD_SECONDS))
while [ "$SECONDS" -lt "$end" ]; do snapshot; sleep 20; done

say "# Stop the load"
run kubectl -n "$ns" delete pod "$pod" --wait=true

say "# After the load: the autoscaler scales back down (after its 5-minute stabilization window)"
end=$((SECONDS + WATCH_DOWN_SECONDS))
while [ "$SECONDS" -lt "$end" ]; do
  snapshot
  [ "$(kubectl -n "$ns" get hpa api -o jsonpath='{.status.currentReplicas}')" = 1 ] && break
  sleep 20
done
run kubectl -n "$ns" describe hpa api
say "Saved to ${log#"$repo"/}"
