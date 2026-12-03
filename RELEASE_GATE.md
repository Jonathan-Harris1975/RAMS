> **Document status:** Production release gate  
> **Last reviewed:** 21 September 2026  
> **Operational authority:** README, SECURITY policy and operations guide.

# RAMS production release gate

This gate protects the paid Koyeb production contract: one process, one Uvicorn worker, one heavyweight RAMS pipeline at a time, bounded local resources, authenticated operational endpoints and fail-closed live writes.

## Required local checks

Start from a new environment and use only the committed hashed manifests:

```bash
python -m venv .venv-release
source .venv-release/bin/activate
python -m pip install --require-hashes -r requirements-bootstrap.txt
python -m pip install --require-hashes -r requirements-dev.txt
python -m pip install --no-index --no-deps --no-build-isolation -e .
python -m pip check
```

Then run these before approving a deployment candidate:

```bash
python -m compileall -q repo_mgmt tests scripts/emicro_benchmark.py
python scripts/verify_dependency_lock.py --compile
python scripts/verify_hash_enforcement.py
python scripts/secret_scan.py
python -m pytest tests/ -q --tb=short
python -m pytest --cov=repo_mgmt --cov-report=term-missing -q
python -m ruff check .
python -m mypy repo_mgmt/ --no-incremental --show-error-codes
python -m bandit -q -r repo_mgmt -ll
python -m pip_audit
python scripts/disposable_live_branch_check.py
python scripts/emicro_benchmark.py --label candidate
```

These checks must not make paid OpenRouter requests.

## Docker checks

A Linux runner with Docker must run:

```bash
docker build --target runtime -t rams-production-check .
docker run --rm rams-production-check id -u
docker run --rm rams-production-check python --version
docker run --rm rams-production-check git --version
docker run --rm rams-production-check node --version
docker run --rm --network=none -i rams-production-check sh -s < scripts/verify_node_script_runtime.sh
docker run --rm rams-production-check node -e "process.exit(Number(process.versions.node.split('.')[0]) === 24 ? 0 : 1)"
```

Then boot the image with `.env.example-dry-run` and verify:

- `/health` and `/livez` return the exact lightweight health contract.
- `/readiness` and `/readyz` require bearer auth and may report `degraded` without failing liveness.
- `/ops/warmup` requires bearer auth, returns `status=warm`, and lists repositories, R2, audits, validation and OpenRouter requests as excluded work.
- `/ops/excellence` requires bearer auth and exposes live-write controls, model privacy policy, release identity and R2 verification state.
- A second pipeline cannot start while any pipeline is active.
- Replaying an idempotency key returns the original admission instead of a duplicate run.
- The runtime user is non-root, `/app` is not writable, `/tmp` is writable, `pip check` passes and application imports succeed.
- Docker reports the container `healthy`, and `docker stop --time 30` records `Application shutdown complete.` with exit status `0` or Uvicorn's expected post-shutdown `SIGTERM` status (`143`).
- A pinned image scanner rejects fixable Critical or High OS/library vulnerabilities.

`scripts/release_gate.sh` performs the local checks plus Docker boot probes when Docker is installed.

## Deployment invariants

Production and staging must preserve these unless a new engineering review explicitly changes the contract:

```env
WEB_CONCURRENCY=1
UVICORN_WORKERS=1
RMS_MAX_CONCURRENT_PIPELINES=1
RMS_MAX_ISSUES_PER_RUN=1
RMS_WEBSITE_MAX_ISSUES_PER_RUN=5
RMS_SINGLE_WORKER_MODE=true
RMS_DEPLOYMENT_INSTANCE_COUNT=1
RMS_OPENROUTER_LOG_PROMPTS=false
RMS_OPENROUTER_DATA_COLLECTION=deny
RMS_MIN_FREE_DISK_MB=256
RMS_TEMP_CLEANUP_ENABLED=true
RMS_VALIDATE_AFTER_EACH_TASK=true
RMS_REVERT_ON_VALIDATION_FAILURE=true
RMS_ALLOW_UNAUTHENTICATED_DEV=false
```

Dry-run or staging mode:

```env
RMS_DRY_RUN=true
RMS_LIVE_WRITE_ENABLED=false
RMS_PUSH_ENABLED=false
RMS_CREATE_PR=false
```

Paid production live-write permission:

```env
RMS_DRY_RUN=false
RMS_LIVE_WRITE_ENABLED=true
RMS_PUSH_ENABLED=true
RMS_CREATE_PR=true
```

A production candidate is not release-ready unless it can authenticate to and refresh the private target repositories, apply a bounded change in the ephemeral checkout, and complete the configured validation. The production profile publishes only validated changes to governed `rms-qa/*` branches and creates non-draft pull requests; it never writes directly to or auto-merges the protected base branch.

## Manual Koyeb verification

After deployment:

```bash
curl -fsS "$BASE_URL/health"
curl -fsS "$BASE_URL/livez"
curl -fsS -H "Authorization: Bearer $RMS_API_KEY" "$BASE_URL/readiness"
curl -fsS -H "Authorization: Bearer $RMS_API_KEY" "$BASE_URL/readyz"
curl -fsS -H "Authorization: Bearer $RMS_API_KEY" "$BASE_URL/ops/warmup"
curl -fsS -H "Authorization: Bearer $RMS_API_KEY" "$BASE_URL/ops/excellence"
```

Safe dry-run trigger with idempotency:

```bash
curl -fsS -X POST \
  -H "Authorization: Bearer $RMS_API_KEY" \
  -H "Content-Type: application/json" \
  -H "X-Idempotency-Key: rams-production-smoke-$(date -u +%Y%m%dT%H%M%SZ)" \
  -d '{"dry_run":true}' \
  "$BASE_URL/rebuild/seo-aeo-geo/run"
```

Do not run a live-write request until dry-run evidence, release-gate evidence and target-repository validation evidence are all clean. In the current production profile, admitted live-write work may publish validated commits to the governed `rms-qa/*` branch and create a non-draft pull request because `RMS_PUSH_ENABLED=true` and `RMS_CREATE_PR=true`.

For AIMS validation, the production image runs the existing `test` and
`build` package scripts through the pinned Node executable, without npm.
Existing exact `npm test` and `npm run build` settings are accepted as legacy
aliases. npm lifecycle hooks and other npm commands are not silently skipped
or translated. AIMS test validation requires a trusted dependency tree hydrated
with the checked-out package-lock.json before RAMS runs; RAMS does not install
dependencies at runtime. A fresh Git-only bootstrap is not a hydrated target.
