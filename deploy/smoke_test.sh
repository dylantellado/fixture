#!/usr/bin/env bash
# Check the deployed app from the outside, the way someone sees it before signing in: the sign-in,
# About and Privacy pages, the health check, and that the chat needs sign-in. Calls no model.
# Saves every request and its (shortened) answer to docs/evidence/ms5/smoke_test.log.
#
# Usage: deploy/smoke_test.sh https://<host>
set -euo pipefail
url="${1:?usage: deploy/smoke_test.sh https://<host>}"
url="${url%/}"
repo="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
log="$repo/docs/evidence/ms5/smoke_test.log"
mkdir -p "$(dirname "$log")"
: > "$log"
failed=0

check() {  # check NAME EXPECTED_TEXT CURL_ARGS...
  local name="$1" expected="$2"; shift 2
  local body status
  body="$(mktemp)"
  status="$(curl -sS -o "$body" -w '%{http_code}' --max-time 150 "$@" || echo 000)"
  if [ "$status" = 200 ] && grep -q -- "$expected" "$body"; then
    echo "PASS $name (HTTP $status)" | tee -a "$log"
  else
    echo "FAIL $name (HTTP $status, expected 200 and \"$expected\")" | tee -a "$log"
    failed=1
  fi
  head -c 400 "$body" | tr '\n' ' ' | sed 's/^/     /' >> "$log"
  printf '\n' >> "$log"
  rm -f "$body"
}

echo "# Smoke test of $url, $(date -u +%Y-%m-%dT%H:%M:%SZ)" | tee -a "$log"
check "web app health" '"ok"' "$url/health"
check "sign-in page" "Sign in with Google" "$url/"
check "about page" "How Fixture works" "$url/about"
check "privacy page (Google's consent screen links to it)" "Limited Use" "$url/privacy"
# The chat is for signed-in users: signed out, it sends the browser to the sign-in page.
chat_status="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 20 "$url/chat" || echo 000)"
case "$chat_status" in
  303) echo "PASS chat needs sign-in (HTTP $chat_status)" | tee -a "$log" ;;
  *) echo "FAIL chat should send signed-out visitors to sign in (HTTP $chat_status)" | tee -a "$log"; failed=1 ;;
esac
# Plain http must redirect to https (Google sign-in needs https).
http_status="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 20 "http://${url#https://}/health" || echo 000)"
case "$http_status" in
  301|302|307|308) echo "PASS http redirects to https (HTTP $http_status)" | tee -a "$log" ;;
  *) echo "FAIL http does not redirect to https (HTTP $http_status)" | tee -a "$log"; failed=1 ;;
esac

echo "Saved to ${log#"$repo"/}"
exit "$failed"
