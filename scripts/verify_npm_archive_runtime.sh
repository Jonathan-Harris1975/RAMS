#!/usr/bin/env bash
# Smoke test for the tar-8 migration of the pinned npm runtime, run against
# local, benign fixtures only.
#
# Covers the tar-8 call sites reachable from offline npm operations:
#   - npm pack         -> node_modules/pacote/lib/dir.js        (tar create)
#   - npm install/ci   -> node_modules/pacote/lib/fetcher.js    (tar extract)
#   - npm diff         -> node_modules/libnpmdiff/lib/untar.js  (tar list)
#                           node_modules/libnpmdiff/lib/tarball.js (tar create)
#
# Intentionally out of scope for this offline smoke test:
#   - lib/commands/stage/download.js (#readManifestFromTarball) -
#     reached only by `npm download <stage-id>`, which needs a registry
#     staging endpoint and credentials.
#   - node_modules/node-gyp/lib/install.js -
#     reached only by `--foreground-scripts` native builds, which need a
#     native toolchain; asserted where a build toolchain is provisioned.
#
# The test proves archive creation, lockfile installation, and archive
# diffing for the migrated surface — nothing more.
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
# Bump the fixture and diff the two packed archives: exercises libnpmdiff's
# tar-8 list/create call sites (untar.js, tarball.js) end to end.
printf '%s\n' '{"name":"rams-archive-smoke","version":"1.0.1","private":true}' > "$tmp/pkg/package.json"
printf 'archive smoke v2\n' > "$tmp/pkg/proof.txt"
(
  cd "$tmp/pkg"
  npm pack --offline --ignore-scripts --pack-destination "$tmp"
)
npm diff --diff "$tmp/rams-archive-smoke-1.0.0.tgz" --diff "$tmp/rams-archive-smoke-1.0.1.tgz" > "$tmp/diff.out"
grep -Fq '"version":"1.0.1"' "$tmp/diff.out"
grep -Fq 'archive smoke v2' "$tmp/diff.out"
