#!/usr/bin/env bash
# Exercise pack and lockfile installation against a local, benign fixture.
set -euo pipefail
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir "$tmp/pkg" "$tmp/consumer"
printf '%s\n' '{"name":"rams-archive-smoke","version":"1.0.0","private":true}' > "$tmp/pkg/package.json"
printf 'archive smoke\n' > "$tmp/pkg/proof.txt"
printf '%s\n' '{"name":"rams-smoke-consumer","version":"1.0.0","private":true}' > "$tmp/consumer/package.json"
export npm_config_cache="$tmp/cache"
(
  cd "$tmp/pkg"
  npm pack --offline --ignore-scripts --pack-destination "$tmp"
)
(
  cd "$tmp/consumer"
  npm install --offline --ignore-scripts --no-audit --no-fund ../rams-archive-smoke-1.0.0.tgz
  rm -rf node_modules
  npm ci --offline --ignore-scripts --no-audit --no-fund
  grep -Fx 'archive smoke' node_modules/rams-archive-smoke/proof.txt
)
