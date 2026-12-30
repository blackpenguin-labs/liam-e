#!/usr/bin/env bash
# Run the production Compose stack against synthetic OIDC and model servers. Each run has its own
# Compose project, dynamically published ports and temporary secrets. KEEP_STACK=1 retains them.
set -euo pipefail
shopt -s inherit_errexit
cd "$(dirname "$0")/.."

die() { echo "$*" >&2; exit 1; }

umask 077
work=$(mktemp -d /tmp/liam-e-smoke.XXXXXXXX)
project="liam-e-smoke-${work##*.}"
project=${project,,}
secrets="$work/secrets"
env_file="$work/selfhost.env"
# Give Compose only the smoke configuration. Inherited provider and app settings could otherwise
# override --env-file. Preserve HOME so Docker can find its CLI plugin and normal configuration.
docker_cli=(env -i "PATH=$PATH" "HOME=$HOME" docker compose --env-file "$env_file" -f compose.selfhost.yaml)
compose=("${docker_cli[@]}" --project-name "$project" -f deploy/selfhost/compose.ci.yaml)

cleanup() {
  local status=$?
  if [ -f "$env_file" ]; then
    if [ "$status" -ne 0 ]; then
      "${compose[@]}" --profile log-probe logs --no-color 2>&1 | python3 -c '
import pathlib, sys, urllib.parse
values = [p.read_text() for p in pathlib.Path(sys.argv[1]).glob("*") if p.is_file()]
for line in sys.stdin:
    for value in filter(None, values):
        line = line.replace(value, "[redacted]").replace(urllib.parse.quote(value, safe=""), "[redacted]")
    sys.stdout.write(line.replace("unverified@example.org", "[redacted]"))
' "$secrets" || true
    fi
    if [ "${KEEP_STACK:-0}" = 1 ]; then
      echo "retained smoke project $project and its temporary files"
      exit "$status"
    fi
    "${compose[@]}" --profile log-probe down --volumes || true
  fi
  rm -rf "$work"
  exit "$status"
}
trap cleanup EXIT

mkdir -p "$secrets/mail" "$secrets/optional"
python3 - "$secrets" <<'PY'
import base64, pathlib, secrets, sys

directory = pathlib.Path(sys.argv[1])
for name, value in {
    "postgres_password": secrets.token_urlsafe(32) + "%@/",
    "selfhost_proxy_secret": secrets.token_urlsafe(32),
    "oidc_client_secret": secrets.token_urlsafe(32),
    "mail_token_encryption_key": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
    "oauth2_proxy_cookie_secret": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
}.items():
    path = directory / name
    path.write_text(value)
    path.chmod(0o444)
PY
# The mounted subdirectories must be accessible to the container user.
chmod 0755 "$secrets/mail" "$secrets/optional"

issuer=http://mock-oidc:8080/default
cat > "$env_file" <<ENV
LIAM_DOMAIN=localhost
LIAM_HTTP_PORT=${SMOKE_HTTP_PORT:-0}
LIAM_HTTPS_PORT=${SMOKE_HTTPS_PORT:-0}
OIDC_ISSUER_URL=$issuer
OIDC_CLIENT_ID=liam-e-test
SELFHOST_OWNER_SUBJECT=owner-test
LLM_BASE_URL=http://smoke-model:8080/v1
LLM_CHAT_MODELS=test-model
LLM_ALLOW_INSECURE_HTTP=true
SMOKE_SECRETS_DIR=$secrets
ENV

echo "== the production defaults preserve the project name and the basic OIDC scope"
"${docker_cli[@]}" config --format json | jq --exit-status '
  .name == "liam-e-selfhost" and
  .services.api.environment.MAIL_BACKFILL_DAYS == "365" and
  .services["oauth2-proxy"].environment.OAUTH2_PROXY_SCOPE == "openid email profile"
' > /dev/null
printf 'COMPOSE_PROJECT_NAME=liam-e-second-test\n' > "$work/second.env"
"${docker_cli[@]}" --env-file "$work/second.env" config --format json | jq --exit-status '
  .name == "liam-e-second-test" and .volumes["db-data"].name == "liam-e-second-test_db-data"
' > /dev/null

printf 'OIDC_ALLOWED_GROUPS=app-test\nMAIL_BACKFILL_DAYS=0\n' >> "$env_file"
"${compose[@]}" config --format json | jq --exit-status --arg dir "$secrets" '
  .services.api.environment.MAIL_BACKFILL_DAYS == "0" and
  .services["oauth2-proxy"].environment.OAUTH2_PROXY_SCOPE == "openid email profile groups" and
  (.secrets | length == 5 and all(to_entries[]; .value.file == ($dir + "/" + .key))) and
  ([.services.api.volumes, .services.migrate.volumes] | all(.[];
    length == 2 and all(.[]; .source == ($dir + "/" + (.target | split("/") | last)) and .read_only)))
' > /dev/null
"${compose[@]}" up --detach mock-oidc
oidc_binding=$("${compose[@]}" port mock-oidc 8080)
curl_oidc=(curl --disable --noproxy '*' --silent --show-error --max-time 20
  --connect-to "mock-oidc:8080:127.0.0.1:${oidc_binding##*:}")
# oauth2-proxy discovers the issuer during startup.
"${curl_oidc[@]}" --fail --retry 12 --retry-max-time 75 --retry-all-errors --output /dev/null \
  "$issuer/.well-known/openid-configuration"
"${compose[@]}" up --build --detach --wait --wait-timeout "${WAIT_TIMEOUT:-900}"

echo "== the published ports are limited to Caddy and the mock login page"
"${compose[@]}" ps --all --format '{{json .}}' | jq --exit-status --slurp '
  [ .[] | .Service as $service | .Publishers[]? | select(.PublishedPort > 0) |
    [$service, .TargetPort, .Protocol] ] | unique ==
  [["caddy",80,"tcp"], ["caddy",443,"tcp"], ["caddy",443,"udp"], ["mock-oidc",8080,"tcp"]]
' > /dev/null
https_binding=$("${compose[@]}" port caddy 443)
base=https://localhost
curl_tls=(curl --disable --noproxy '*' --silent --show-error --insecure --max-time 20
  --connect-to "localhost:443:127.0.0.1:${https_binding##*:}")
owner="$work/owner.cookies"
nonowner="$work/nonowner.cookies"
deep_link=/mail/inbox

status_and_location() { "${curl_tls[@]}" --output /dev/null --write-out '%{http_code} %{redirect_url}' "$@"; }

expect_api_refusal() {
  local detail=$1 status
  shift
  status=$("${curl_tls[@]}" --output "$work/refusal.json" --write-out '%{http_code}' "$@")
  test "$status" = 403 || die "expected 403 $detail, got $status"
  jq --exit-status --arg detail "$detail" '.detail == $detail' "$work/refusal.json" >/dev/null
}

expect_sign_in() {
  local result
  result=$(status_and_location "$@")
  [[ "$result" == "302 $base/oauth2/sign_in?rd="* ]] || die "expected a redirect to sign-in"
  printf '%s\n' "${result#302 }"
}

login_callback() {
  local jar=$1 subject=$2 claims=$3
  local result authorize
  result=$(status_and_location --cookie-jar "$jar" "$sign_in")
  [[ "$result" == "302 $issuer/authorize?"* ]] || die "sign-in did not redirect to the mock provider"
  authorize=${result#302 }
  python3 - "$authorize" <<'PY'
from urllib.parse import parse_qs, urlsplit
import sys
query = parse_qs(urlsplit(sys.argv[1]).query)
assert set(query.get("scope", [""])[0].split()) == {"openid", "email", "profile", "groups"}
PY
  "${curl_oidc[@]}" --fail --output /dev/null "$authorize"
  result=$("${curl_oidc[@]}" --output /dev/null --write-out '%{http_code} %{redirect_url}' \
    --data-urlencode "username=$subject" --data-urlencode "claims=$claims" "$authorize")
  [[ "$result" == "302 $base/oauth2/callback?"* ]] || die "mock provider did not redirect to the callback"
  status_and_location --cookie "$jar" --cookie-jar "$jar" "${result#302 }"
}

session_exists() {
  awk '$6 == "_oauth2_proxy" {found=1} END {exit !found}' "$1"
}

echo "== without sign-in, the UI and the API redirect to sign-in"
# Retry while oauth2-proxy starts serving and Caddy issues its local certificate.
expect_sign_in --fail --retry 12 --retry-max-time 75 --retry-all-errors "$base/" >/dev/null
expect_sign_in "$base/api/v1/mail/accounts" >/dev/null
expect_sign_in "$base/api/health/ready" >/dev/null
expect_sign_in -H 'X-Auth-Request-User: owner-test' -H 'X-Liam-Proxy-Secret: test-only-forged' \
  "$base/api/v1/mail/accounts" >/dev/null

echo "== the app icons are public, so iOS can load the home screen icon"
for icon in app-180.png app-192.png app-512.png; do
  result=$("${curl_tls[@]}" --output /dev/null --write-out '%{http_code} %{content_type}' "$base/$icon")
  test "$result" = '200 image/png' || die "expected a public $icon, got $result"
done
for path in /APP-180.png /app-180.png/x //app-180.png /app-1.png /favicon.svg; do
  expect_sign_in "$base$path" >/dev/null
done
expect_sign_in -X POST "$base/app-180.png" >/dev/null

echo "== only MCP transport, discovery and the two public OAuth endpoints bypass sign-in"
expect_api_refusal agent_access_disabled -X POST "$base/api/mcp"
expect_api_refusal agent_access_disabled -X POST "$base/api/oauth/register"
expect_api_refusal agent_access_disabled -X POST "$base/api/oauth/token"
"${curl_tls[@]}" --fail "$base/.well-known/oauth-protected-resource/api/mcp" |
  jq --exit-status --arg base "$base" '.resource == ($base + "/api/mcp") and .authorization_servers == [$base]' >/dev/null
"${curl_tls[@]}" --fail "$base/.well-known/oauth-authorization-server" |
  jq --exit-status --arg base "$base" '.issuer == $base and .authorization_endpoint == ($base + "/api/oauth/authorize")' >/dev/null
for path in /api/agent-read/v1/mail/accounts /api/mcp/other /api/oauth/token/ /api/v1/settings/mcp/clients /mcp-consent; do
  expect_sign_in "$base$path" >/dev/null
done
expect_sign_in -X POST "$base/api/oauth/authorize" >/dev/null
request_path='/api/oauth/authorize?response_type=code&resource=https%3A%2F%2Flocalhost%2Fapi%2Fmcp'
sign_in=$(expect_sign_in "$base$request_path")
result=$(login_callback "$work/mcp.cookies" owner-test '{"email":"owner@example.org","email_verified":true,"groups":["app-test"]}')
test "$result" = "302 $base$request_path" || die "MCP authorization parameters lost through sign-in"

echo "== browser sign-in returns to the requested page"
sign_in=$(expect_sign_in "$base$deep_link?q=signin-query-marker")
test "$sign_in" = "$base/oauth2/sign_in?rd=%2Fmail%2Finbox" || die "unexpected deep-link sign-in redirect"
result=$(expect_sign_in "$base/mail/smoke+marker")
test "$result" = "$base/oauth2/sign_in?rd=%2Fmail%2Fsmoke%2Bmarker" || die "return path was not encoded"
result=$(login_callback "$owner" owner-test '{"email":"owner@example.org","email_verified":true,"groups":["app-test"]}')
test "$result" = "302 $base$deep_link" || die "owner callback did not return to the requested page"
session_exists "$owner" || die "owner did not get a browser session"

echo "== the signed-in owner reaches the API and the requested page"
"${curl_tls[@]}" --fail --cookie "$owner" "$base/api/health/ready" | jq --exit-status '.status == "ready"' >/dev/null
"${curl_tls[@]}" --fail --cookie "$owner" "$base/api/v1/mail/accounts" | jq --exit-status 'type == "array"' >/dev/null
result=$("${curl_tls[@]}" --fail --cookie "$owner" --output /dev/null --write-out '%{http_code} %{content_type}' \
  "$base$deep_link")
[[ "$result" == '200 text/html'* ]] || die "expected the requested page to serve HTML"
"${curl_tls[@]}" --fail --cookie "$owner" -H 'X-Auth-Request-User: someone-else' --output /dev/null "$base/api/v1/mail/accounts"

echo "== signing in with another subject still gives an exact API refusal"
result=$(login_callback "$nonowner" other-test '{"email":"other@example.org","email_verified":true,"groups":["app-test"]}')
test "$result" = "302 $base$deep_link" || die "non-owner callback did not complete"
session_exists "$nonowner" || die "non-owner did not get a browser session"
"${curl_tls[@]}" --fail --cookie "$nonowner" "$base/oauth2/userinfo" | jq --exit-status '.user == "other-test"' >/dev/null
expect_api_refusal owner_required --cookie "$nonowner" \
  -H 'X-Auth-Request-User: owner-test' "$base/api/v1/mail/accounts"
expect_api_refusal owner_required --cookie "$nonowner" \
  -X PATCH -H 'Content-Type: application/json' -H "Origin: $base" --data '{}' "$base/api/v1/settings/ui"

echo "== the provider must verify email and include an allowed group"
result=$(login_callback "$work/unverified.cookies" unverified-test \
  '{"email":"unverified@example.org","email_verified":false,"groups":["app-test"]}')
test "$result" = "403 " || die "expected 403 for an unverified email"
! session_exists "$work/unverified.cookies" || die "unverified email received a session"
result=$(login_callback "$work/ungrouped.cookies" ungrouped-test '{"email":"ungrouped@example.org","email_verified":true}')
test "$result" = "403 " || die "expected 403 without the allowed group"
! session_exists "$work/ungrouped.cookies" || die "user without the allowed group received a session"

echo "== a write without the bound origin is refused"
expect_api_refusal origin_refused --cookie "$owner" \
  -X PATCH -H 'Content-Type: application/json' -H 'Origin: https://attacker.example' \
  --data '{}' "$base/api/v1/settings/ui"

echo "== the owner completes a chat turn with the mock model"
conversation=$("${curl_tls[@]}" --fail --cookie "$owner" -H "Origin: $base" -H 'Content-Type: application/json' \
  --data '{"message":"Synthetic smoke-test turn.","model":"test-model"}' "$base/api/v1/chat" |
  jq --exit-status --raw-output '
    select(.messages | any(.role == "assistant" and .content == "Synthetic model reply." and (.stopped | not))) |
    .conversation_id | select(type == "string" and length > 0)
  ')
"${curl_tls[@]}" --fail --cookie "$owner" --get --data-urlencode "conversation_id=$conversation" "$base/api/v1/chat/history" |
  jq --exit-status 'any(.role == "assistant" and .content == "Synthetic model reply.")' >/dev/null

echo "== Caddy error logs omit request URIs and the forwarded proxy secret"
"${compose[@]}" stop api
status=$("${curl_tls[@]}" --cookie "$owner" --output /dev/null --write-out '%{http_code}' \
  "$base/api/v1/smoke-502-probe?q=smoke-query-marker")
test "$status" = 502 || die "expected 502 with the API stopped, got $status"
"${compose[@]}" up --detach --wait --wait-timeout 60 --no-deps broken-upstream
stream_exit=0
status=$("${curl_tls[@]}" --http1.1 --cookie "$owner" --output "$work/stream" --write-out '%{http_code}' \
  "$base/api/v1/smoke-stream-probe?q=smoke-query-marker" 2>"$work/stream-error") || stream_exit=$?
[[ "$status" == 200 && "$stream_exit" == 18 && $(cat "$work/stream") == partial ]] ||
  die "expected a partial HTTP response from the stream probe (status $status, curl exit $stream_exit)"

"${compose[@]}" logs --no-color --no-log-prefix caddy | jq --exit-status --raw-input --slurp '
  [split("\n")[] | fromjson?] as $logs |
  any($logs[]; .status == 502 and .request.method == "GET" and (.request | has("uri") | not)) and
  any($logs[]; .msg == "aborting with incomplete response" and
    .request.headers["X-Auth-Request-User"] == null and .request.headers["X-Liam-Proxy-Secret"] == null and
    .request.method == "GET" and (.request | has("uri") | not))
' > /dev/null || die "missing filtered Caddy error records"

logs="$work/logs.txt"
"${compose[@]}" --profile log-probe logs --no-color > "$logs"
grep --text -qF 'Error redeeming code during OAuth2 callback: email not verified' "$logs" ||
  die "missing the redacted unverified-email error"
if grep --text -qF -e smoke-502-probe -e smoke-stream-probe -e smoke-query-marker -e signin-query-marker \
    -e unverified@example.org -f "$secrets/selfhost_proxy_secret" "$logs"; then
  die "a container log contains a value that should have been removed"
else
  test "$?" = 1 || die "could not search the container logs"
fi

if [ "${KEEP_STACK:-0}" = 1 ]; then
  "${compose[@]}" --profile log-probe rm --stop --force broken-upstream
  "${compose[@]}" start api
fi
echo "self-hosted smoke test passed"
