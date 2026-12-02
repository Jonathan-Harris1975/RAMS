#!/bin/sh
# Exercise archive operations, not just npm's version-only startup path.
set -eu

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
export npm_config_cache="$work/cache"
export npm_config_offline=true
export npm_config_ignore_scripts=true
export npm_config_audit=false
export npm_config_fund=false
export npm_config_update_notifier=false
mkdir -p "$work/fixture" "$work/install"

printf '%s\n' '{"name":"rams-npm-runtime-fixture","version":"1.0.0","main":"index.js"}' > "$work/fixture/package.json"
printf '%s\n' 'module.exports = "rams-npm-runtime-ok"' > "$work/fixture/index.js"

cd "$work/fixture"
npm pack --pack-destination "$work" --silent
cd "$work/install"
printf '%s\n' '{"name":"rams-npm-runtime-test","version":"1.0.0","private":true}' > package.json
npm install --silent "$work/rams-npm-runtime-fixture-1.0.0.tgz"
npm ci --silent
node -e 'if (require("rams-npm-runtime-fixture") !== "rams-npm-runtime-ok") process.exit(1)'
