#!/bin/sh
set -eu
if command -v npm >/dev/null 2>&1 || command -v npx >/dev/null 2>&1; then
  printf '%s\n' 'Unexpected npm or npx in the production image' >&2
  exit 1
fi
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
cd "$work"
mkdir -p node_modules/example
printf '%s\n' '{"scripts":{"test":"node --test *.test.js","build":"node build.js"}}' > package.json
printf '%s\n' '{"lockfileVersion":3,"packages":{"node_modules/example":{"version":"1.0.0"}}}' > package-lock.json
printf '%s\n' '{"name":"example","version":"1.0.0"}' > node_modules/example/package.json
printf '%s\n' 'process.exit(0);' > build.js
cp package-lock.json node_modules/.package-lock.json
printf '%s\n' 'module.exports = 42;' > node_modules/example/index.js
printf '%s\n' 'require("node:assert/strict").equal(require("example"), 42)' > smoke.test.js
python - <<'PY'
from pathlib import Path

from repo_mgmt.validation_runner import run_commands

outcome = run_commands(["npm test", "npm run build"], cwd=Path.cwd())
if not outcome.passed:
    raise SystemExit(outcome.output_tail)
PY
