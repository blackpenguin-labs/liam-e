#!/usr/bin/env bash
# Smoke test for the self-hosted stack (#256): starts compose.selfhost.yaml with the CI override
# (a mock OIDC provider) and checks that nothing is reachable without sign-in, that client-supplied
# identity headers are ignored, and that the signed-in owner reaches the API. Synthetic secrets are
# generated into a temporary directory each run; the stack and its volumes are removed at the end
# unless KEEP_STACK=1.
#
#   bash tools/selfhost_smoke.sh
set -euo pipefail
cd "$(dirname "$0")/.."

secrets=deploy/selfhost/secrets
if [ -e "$secrets" ]; then
  echo "refusing to run: $secrets exists (an operator's secrets); move it away first" >&2
  exit 1
fi
work=$(mktemp -d)
env_file="$work/selfhost.env"
compose=(docker compose --project-name liam-e-smoke --env-file "$env_file" -f compose.selfhost.yaml -f deploy/selfhost/compose.ci.yaml)

cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then
    # Print the logs without the proxy secret, even though it is synthetic.
    "${compose[@]}" logs --no-color 2>&1 | python3 -c 'import sys; s = open(sys.argv[1]).read(); [sys.stdout.write(l.replace(s, "[redacted]")) for l in sys.stdin]' "$secrets/selfhost_proxy_secret" || true
  fi
  if [ "${KEEP_STACK:-0}" != 1 ]; then
    "${compose[@]}" down --volumes || true
    rm -rf "$secrets"
  fi
  rm -rf "$work"
  exit "$status"
}
trap cleanup EXIT

umask 077
mkdir -p "$secrets/mail" "$secrets/optional"
random() { python3 -c 'import secrets; print(secrets.token_urlsafe(32), end="")'; }
random > "$secrets/postgres_password"
random > "$secrets/selfhost_proxy_secret"
random > "$secrets/oidc_client_secret"
python3 -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode(), end="")' > "$secrets/mail_token_encryption_key"
python3 -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode(), end="")' > "$secrets/oauth2_proxy_cookie_secret"
# Containers run as other users, so files are world-readable and the mounted folders listable;
# the 0700 top folder keeps other host users out.
chmod 0700 "$secrets"
chmod 0755 "$secrets/mail" "$secrets/optional"
chmod 0444 "$secrets"/*_*

cat > "$env_file" <<ENV
LIAM_DOMAIN=localhost
# CI runners may already use 80 and 443; curl maps localhost:443 to this port below.
LIAM_HTTP_PORT=${SMOKE_HTTP_PORT:-8081}
LIAM_HTTPS_PORT=${SMOKE_HTTPS_PORT:-8443}
OIDC_ISSUER_URL=http://mock-oidc:8080/default
OIDC_CLIENT_ID=liam-e-test
SELFHOST_OWNER_SUBJECT=owner-test
LLM_BASE_URL=http://model.invalid/v1
LLM_CHAT_MODELS=test-model
LLM_ALLOW_INSECURE_HTTP=true
ENV

"${compose[@]}" config --quiet
"${compose[@]}" up --build --detach --wait --wait-timeout "${WAIT_TIMEOUT:-900}"

base=https://localhost
# Browser-visible URLs stay https://localhost (port 443); curl dials the published port instead.
curl_tls=(curl --silent --show-error --insecure --max-time 20 --connect-to "localhost:443:127.0.0.1:${SMOKE_HTTPS_PORT:-8443}")
jar="$work/cookies"

status_and_location() { "${curl_tls[@]}" --output /dev/null --write-out '%{http_code} %{redirect_url}' "$@"; }

expect_sign_in() {
  local result
  result=$(status_and_location "$@")
  case "$result" in
    "302 $base/oauth2/sign_in"*) ;;
    *) echo "expected a redirect to sign-in for $*, got: $result" >&2; exit 1 ;;
  esac
}

echo "== without sign-in, the UI and the API redirect to sign-in"
expect_sign_in "$base/"
expect_sign_in "$base/api/v1/mail/accounts"
expect_sign_in "$base/api/health/ready"

echo "== the sign-in redirect keeps the path but drops the query"
result=$(status_and_location "$base/mail/inbox?q=signin-query-marker")
test "$result" = "302 $base/oauth2/sign_in?rd=%2Fmail%2Finbox" || { echo "unexpected sign-in redirect: $result" >&2; exit 1; }
"${curl_tls[@]}" --output /dev/null "$base/oauth2/sign_in?rd=%2Fmail%2Finbox"

echo "== client-supplied identity and secret headers do not sign in"
expect_sign_in -H 'X-Auth-Request-User: owner-test' -H 'X-Liam-Proxy-Secret: test-only-forged' "$base/api/v1/mail/accounts"

echo "== only Caddy publishes ports"
for port in 3000 3001 4180 5432; do
  if curl --silent --max-time 3 --output /dev/null "http://127.0.0.1:$port/"; then
    echo "port $port answers on the host" >&2; exit 1
  fi
done

echo "== sign in through the mock provider"
"${curl_tls[@]}" --location --cookie-jar "$jar" --cookie "$jar" \
  --connect-to mock-oidc:8080:127.0.0.1:8080 --output /dev/null "$base/oauth2/start?rd=%2F"
grep -q _oauth2_proxy "$jar" || { echo "no session cookie after sign-in" >&2; exit 1; }

echo "== the signed-in owner reaches the API and the UI"
"${curl_tls[@]}" --fail --cookie "$jar" "$base/api/health/ready" | python3 -c 'import json, sys; assert json.load(sys.stdin)["status"] == "ready"'
"${curl_tls[@]}" --fail --cookie "$jar" "$base/api/v1/mail/accounts" | python3 -c 'import json, sys; assert isinstance(json.load(sys.stdin), list)'
"${curl_tls[@]}" --fail --cookie "$jar" --output /dev/null --write-out '%{content_type}\n' "$base/mail" | grep -q '^text/html'

echo "== a forged identity header cannot change the signed-in subject"
"${curl_tls[@]}" --fail --cookie "$jar" -H 'X-Auth-Request-User: someone-else' --output /dev/null "$base/api/v1/mail/accounts"

echo "== a write without the bound origin is refused"
status=$("${curl_tls[@]}" --cookie "$jar" --output /dev/null --write-out '%{http_code}' \
  -X PATCH -H 'Content-Type: application/json' -H 'Origin: https://attacker.example' \
  --data '{}' "$base/api/v1/settings/ui")
test "$status" = 403 || { echo "expected 403 for a cross-origin write, got $status" >&2; exit 1; }

echo "== logs hold neither the proxy secret nor query strings"
# Stop the API so that Caddy writes a real 502 error record for a request with a query marker.
"${compose[@]}" stop api
status=$("${curl_tls[@]}" --cookie "$jar" --output /dev/null --write-out '%{http_code}' \
  "$base/api/v1/smoke-502-probe?q=smoke-query-marker")
test "$status" = 502 || { echo "expected 502 with the API stopped, got $status" >&2; exit 1; }
logs="$work/logs.txt"
"${compose[@]}" logs --no-color > "$logs"
"${compose[@]}" start api
# --text: a container may write bytes that make grep treat the whole log as binary and print
# only "binary file matches" instead of the matching line.
grep --text '/api/v1/smoke-502-probe?redacted' "$logs" | grep -q '"status":502' \
  || { echo "no redacted 502 error record for the probe in the Caddy log" >&2; exit 1; }
for needle in smoke-query-marker signin-query-marker "$(cat "$secrets/selfhost_proxy_secret")"; do
  set +e; grep --text -qF -- "$needle" "$logs"; found=$?; set -e
  case "$found" in
    1) ;;
    0) echo "a container log holds a value that must stay out of logs" >&2; exit 1 ;;
    *) echo "could not search the container logs" >&2; exit 1 ;;
  esac
done

echo "self-hosted smoke test passed"
