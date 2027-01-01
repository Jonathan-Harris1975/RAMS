#!/usr/bin/env bash
# Same OWASP ZAP full-scan engine formerly used on the public origin.
# Fixture and scanner share an isolated, network-none namespace. This script
# has no target input, production credentials, Docker socket mount or host port.
set -euo pipefail
image='ghcr.io/zaproxy/zaproxy@sha256:d0fa70b1d435b883ed66ab97f8b50a5406dc75e9fbaeef80a8884293c8f9437c'
fixture='rams-ci-zap-api'
scanner='rams-ci-zap-scanner'
docker pull "$image"
api_token="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
cleanup() {
  docker rm -f "$scanner" "$fixture" >/dev/null 2>&1 || true
}
trap cleanup EXIT
docker run -d --name "$fixture" --network none \
  -e R2_ENDPOINT='https://127.0.0.1:9' \
  -e R2_ACCESS_KEY_ID='test-key' -e R2_SECRET_ACCESS_KEY='test-secret' \
  -e OPENROUTER_API_KEY='test-or-key' -e OPENROUTER_API_BASE='https://127.0.0.1:9/api/v1' \
  -e RMS_ENVIRONMENT='production' -e RMS_ALLOW_UNAUTHENTICATED_DEV='false' \
  -e RMS_REPO_BOOTSTRAP_ENABLED='false' -e RMS_DRY_RUN='true' \
  -e RMS_LIVE_WRITE_ENABLED='false' -e RMS_PUSH_ENABLED='false' -e RMS_CREATE_PR='false' \
  -e RMS_POWER_DRAIN_ENABLED='false' -e RMS_API_KEY="$api_token" rams:ci
test "$(docker inspect --format '{{.HostConfig.NetworkMode}}' "$fixture")" = none
case "$(docker inspect --format '{{json .HostConfig.PortBindings}}' "$fixture")" in
  "{}"|null) ;;
  *) exit 1 ;;
esac
started=false
for _ in {1..90}; do
  if docker exec "$fixture" python -c 'import urllib.request; assert urllib.request.urlopen("http://127.0.0.1:8000/livez", timeout=1).status == 200' >/dev/null 2>&1; then
    started=true
    break
  fi
  sleep 1
done
test "$started" = true
# No bearer is provided to ZAP, so it exercises the same unauthenticated attack
# surface as the old public scan. The separate HTTP contract gate tests every
# protected route and credential boundary using generated synthetic keys.
# A timeout/nonzero result is a security failure, never a passing receipt.
timeout 15m docker run --name "$scanner" --rm --network "container:$fixture" "$image" \
  zap-full-scan.py -t http://127.0.0.1:8000 -I -m 2 -T 5 \
  -z '-config scanner.maxScanDurationInMins=10'
echo 'Isolated RAMS ZAP full scan completed'
