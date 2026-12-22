# RAMS production operations

**Status:** Paid Koyeb production service  
**Last reviewed:** 21 September 2026

RAMS runs as a single-worker, single-instance FastAPI service on the paid Koyeb production instance. Use public `/livez` for process liveness and bearer-protected `/readyz`, `/readiness`, `/ops/warmup` and `/ops/excellence` for operational evidence.

## Normal operating contract

- Koyeb health check path: `/health`.
- Exactly one deployment instance, one process and one Uvicorn worker.
- One heavyweight pipeline at a time across primary `website`, independent `on-brand`, and the retained legacy compatibility lanes `seo-aeo-geo` / `mobile-ux`.
- Website repository target for `website` and the legacy `seo-aeo-geo` / `mobile-ux` lanes.
- AIMS repository target for `on-brand`.
- Repository checkouts materialised on demand beneath `/tmp/rams-repos`.
- Reports and live evidence are read/written in the governed `audits` bucket through authenticated R2/S3 access; RAMS does not require `R2_PUBLIC_BASE_URL_AUDITS`.
- RAMS capability metadata is bundled under `config/skills`; no shared skills bucket or external descriptor service is required.

## Dependency integrity

Runtime, bootstrap, build and development dependencies have separate source files and pip-tools-generated SHA-256 locks. Docker, CI and the canonical `scripts/install_production.sh` path use `pip install --require-hashes`; the local RAMS package is installed offline without dependency resolution or build isolation. Run `python scripts/verify_dependency_lock.py --compile` and `python scripts/verify_hash_enforcement.py` before release.

## Scale and idempotency contract

The admission lock and idempotency replay cache are process-local. `RMS_SINGLE_WORKER_MODE=true`, worker count `1` and `RMS_DEPLOYMENT_INSTANCE_COUNT=1` are therefore correctness requirements, not tuning hints. `/readiness` exposes `single_worker_mode`, `single_instance_mode`, `process_local_idempotency_safe` and idempotency metadata. `/ops/excellence` declares `horizontalScalingSupported=false`. RAMS rejects dry-run and live-run admission with HTTP 409 when the contract is unsafe. Add a shared durable admission/idempotency store before any horizontal scale-out.

## Durable live-operation admission

Live API runs require a stable `X-Idempotency-Key` (or the existing `X-Trigger-Run-Key`), reused for the same incident, including after a timeout or process restart. RAMS writes a create-once claim in the existing audits bucket before background execution using R2's atomic `PutObject / If-None-Match: *` contract. The key is hashed; claims record the pipeline, target worktree and exact source SHA, request digest, run ID, observation time and a single admitted attempt. The single-worker/single-instance restriction remains required; this does not enable horizontal scaling.

Live run IDs include the operation digest so distinct incidents cannot overwrite reports created in the same second. Legacy timestamp run IDs remain readable.

Results are create-only and become terminal only after the exact run report is readable from R2. Repeated completed requests return the original run/report reference. An interrupted, abandoned, conflicting or uncertain operation remains UNKNOWN and cannot automatically replay repository writes. No claim expires or is deleted to admit a retry; use the retained run report and repository/PR state to reconcile uncertain acceptance. A new key is a new operation, never a retry key.

The admission response includes `operationId`, `claimKey`, `resultKey`, `targetSha` and `attempt`. Authenticated `GET /operations/<operationId>` reads reconciliation state without running a pipeline; missing or unreadable evidence remains non-terminal. Dry-run admission keeps its existing process-local replay cache. Direct CLI invocation is not covered by the API incident ledger.

The retired in-process scheduler stays disabled. Existing external dispatchers must supply the stable incident/run key; live requests without one fail visibly. No new scheduler, notification destination, storage bucket, credentials or recurring job is required.

R2 contract reference: https://developers.cloudflare.com/r2/reference/consistency/#conditional-writes

## R2 readiness, reads and recovery

R2 uses the S3-compatible endpoint and governed `audits` bucket configured by `R2_ENDPOINT`, `R2_REGION` and `R2_BUCKET_AUDITS`; access-key and secret-key values must come from Koyeb Secrets. Never paste live credential values into operator commands, tickets or logs.

`R2Client` construction does not prove storage availability. Authenticated `/readiness`, `/readyz` and `/ops/excellence` use a live `HeadBucket` probe. Endpoint, network, credentials, permission and missing-bucket failures degrade readiness while `/health` and `/livez` remain available for process diagnosis. The client uses short timeouts and botocore standard retries with one retry after the initial attempt.

Storage SDK/transport failures are converted to `R2Error`. Diagnostics retain the operation, bucket/key context and safe error code/status but do not echo raw provider messages. Report/evidence paths use bounded reads where configured and reject objects over their byte ceilings. Operators should treat an R2 failure as a storage/configuration incident, repair the endpoint/bucket/credential binding, re-check authenticated readiness, then run a dry-run before resuming live-write work.

## Production gate meaning

Production live-write permission is controlled by:

```env
RMS_DRY_RUN=false
RMS_LIVE_WRITE_ENABLED=true
```

The current production publication contract is:

```env
RMS_PUSH_ENABLED=true
RMS_CREATE_PR=true
RMS_MAX_ISSUES_PER_RUN=1
```

Each run remains bounded to one issue. RAMS can make and validate governed changes in the ephemeral checkout, but this profile does not push `rms-qa/*` branches or create GitHub pull requests.

## Recovery procedure

1. Preserve audit evidence and report artefacts.
2. Check `/health` and `/livez` first.
3. Check authenticated `/readiness` and `/ops/excellence`.
4. Repair missing R2, GitHub, OpenRouter or repository-bootstrap configuration without printing secrets.
5. Run authenticated `/ops/warmup` to prepare local clients only.
6. Run one safe dry-run pipeline before resuming any live-write work.
7. Exercise `python scripts/disposable_live_branch_check.py` (or the equivalent isolated staging branch recovery) and retain the result.
8. Resume live writes only after clean release-gate evidence and clean target-repository validation evidence; the current production profile enables governed GitHub push and non-draft PR creation.

## Operator commands

```bash
curl -fsS "$BASE_URL/health"
curl -fsS "$BASE_URL/livez"
curl -fsS -H "Authorization: Bearer $RMS_API_KEY" "$BASE_URL/readiness"
curl -fsS -H "Authorization: Bearer $RMS_API_KEY" "$BASE_URL/ops/excellence"
```

Dry-run unified website smoke, using an actual retained AIMS report key:

```bash
curl -fsS -X POST \
  -H "Authorization: Bearer $RMS_API_KEY" \
  -H "Content-Type: application/json" \
  -H "X-Idempotency-Key: rams-production-smoke-$(date -u +%Y%m%dT%H%M%SZ)" \
  -d '{"dry_run":true,"audit_json_key":"audits/website/2026-07/SESSION_ID/website-audit.json","audit_session_id":"SESSION_ID"}' \
  "$BASE_URL/rebuild/website/run"
```

### Unified website remediation trigger

curl -fsS -X POST \
  -H "Authorization: Bearer $RMS_API_KEY" \
  -H "Content-Type: application/json" \
  -H "X-Idempotency-Key: website-remediation-SESSION_ID" \
  -d '{"audit_json_key":"audits/website/2026-07/SESSION_ID/website-audit.json","audit_session_id":"SESSION_ID"}' \
  "$BASE_URL/rebuild/website/run"

AIMS normally sends this request automatically after final report publication and temporary cleanup. Operators should use it manually only for recovery/replay with the same exact JSON key. Replace `SESSION_ID` with the audit's existing session ID in both the body and idempotency header; keep that header unchanged on retries.

The current JSON contract is `website-audit-report/v2` with remediation contract `rams-website/v1`; RAMS also accepts retained `website-audit-report/v1` reports for backward compatibility. Version 2 is accepted only when `reportStatus` is `complete`, `operational.ramsDispatchPermitted` is true, and its retention policy matches the governed post-acceptance contract. RAMS consumes the council `masterIssueLedger` as the governed work queue. A row can become an autonomous code fix only when it explicitly carries `classification: code_fix`, `confidence: Confirmed`, an approved `fixClass`, exact `affectedPaths`, deterministic remediation, evidence, and non-empty `sourceFindingIds`; everything else fails closed to review/guidance.

### Reconcile an existing merged replacement

Use `POST /remediation/{pipeline}/{runId}/replacement` only after a replacement has
merged through the repository's ordinary protections. The route uses the same
bearer authentication and single-worker, single-instance live-write requirement
as existing mutations. It performs evidence reconciliation without dispatching
provider work or changing either PR. The proposal is deliberately revision-bound:

```json
{
  "repository": "OWNER/REPOSITORY",
  "batchId": "ORIGINAL_64_HEX_BATCH_ID",
  "planDigest": "SHA256_OF_ORIGINAL_PLAN_CANONICAL_JSON",
  "providerReservationDigest": "SHA256_OF_ORIGINAL_RESERVATION_CANONICAL_JSON",
  "sourceFindingIds": ["ORIGINAL_FINDING_ID"],
  "replacementPr": 123,
  "replacementHeadSha": "EXACT_40_HEX_REVIEWED_HEAD"
}
```

Read the existing authenticated remediation status to identify its immutable
`planKey`. Read that private plan and its adjacent `provider-reservation.json`
through the existing authorised storage access. Digests use the existing
`repo_mgmt.audit_remediation.digest()` algorithm: SHA-256 over UTF-8 JSON with
sorted keys, separators `(',', ':')` and ASCII escaping. Do not hash an API
wrapper or substitute current `latest` evidence. The route independently checks
the retained source audit digest, repository, run, batch, complete finding set,
plan and reservation before collecting any replacement evidence.

The original PR must remain closed and unmerged. The replacement must be merged
on the exact proposed head in the configured repository/base. RAMS re-fetches the
complete diff, scoped regression test, required head workflows, actual merge
revision's deployment workflow and live revision. A later deployed descendant
qualifies only when the repaired source and regression artefacts are unchanged.
An existing generated-page-to-canonical-source mapping, or changes to protected
test infrastructure, additionally require the real owner's exact-head approval
to have been valid at merge time. A service credential cannot grant that approval.

Successful reconciliation writes a create-once adjacent `replacement.json` with
schema `audit-remediation-replacement/v1`. It preserves the original batch,
closed/unmerged PR, plan and reservation, and links the reviewed replacement head,
merge SHA, deployed SHA and verification evidence. State adds
`resolutionBasis: verified_replacement` and `replacementReceipt`; existing batch
fields retain their original identities. `findingDispositions` lists each retained
row, its source digest and either verified mapping, pending work, unchanged review
hold or original deferred guidance. Resolving one batch never clears unrelated
mandatory review rows or creates a completion receipt while they remain.

Identical requests replay the receipt; conflicting replacements return 409. A
crash after receipt persistence is repaired by the existing sweep/status path.
An unavailable GitHub/storage source returns 503 and retains the original fence.
After a lost response, read the same status or replay exactly the same proposal;
do not delete the reservation or launch another repair. Roll back runtime code
through the ordinary protected release path if necessary, preserving the private
receipt. An older reader may ignore additive fields; it must not erase them or
relabel the original PR as merged. Forward repair is the preferred response to a
new evidence-validation defect.

#### Fixed Website #222 to #226 runtime operation

The deployment watch's optional `replacement_action` is `none` by default.
Only an explicit manual dispatch may select `inspect` or `verify`. Ordinary
main CI recovery and scheduled/native deployment checks must leave it at `none`.
The runtime module `repo_mgmt.website_replacement_operation` fixes the retained
7 December run, MUX-001 batch, original plan/reservation digests and replacement
#226 reviewed head in code. It accepts no URL, repository, run, proposal, command,
callback, credential or model override.

After its normal exact-main deployment attestation, the workflow resolves one
healthy instance using the authenticated provider's deployment/service filter.
It executes the fixed module with the attested source SHA and the resolved
instance, regional deployment and service IDs. The module requires all four to
match the provider's resident `KOYEB_GIT_SHA`, `KOYEB_INSTANCE_ID`,
`KOYEB_REGIONAL_DEPLOYMENT_ID` and `KOYEB_SERVICE_ID` before reading the API key.
Koyeb documents these variables in its [runtime environment contract](https://www.koyeb.com/docs/build-and-deploy/environment-variables);
`KOYEB_GIT_SHA` is available for GitHub deployments. Missing identity fails closed;
never set these variables in an exec command to manufacture a match.

The fixed invocation inside the selected instance is:

```text
python -m repo_mgmt.website_replacement_operation inspect|verify EXPECTED_SHA INSTANCE_ID REGIONAL_DEPLOYMENT_ID SERVICE_ID
```

`inspect` reads the existing authenticated status. That status may restore the
projection of an already persisted replacement receipt; it does not acquire
source evidence or dispatch repair work. `verify` first checks that status, then
submits the fixed proposal only when its receipt is absent. It uses the resident
`RMS_API_KEY` solely against the local API, with redirects and environment proxies
disabled. A lost response causes one status read, never another POST in the same
invocation. A subsequent explicit invocation reuses a recorded receipt.

Output includes only the runtime binding and bounded factual outcome. Success
must still report `auditStatus: attention_required`, `auditComplete: false` and
all 152 retained manual-review rows. The original PR remains closed and unmerged;
the output identifies #226 as its separately verified replacement. A changed
identity/disposition, unavailable evidence, mismatched runtime, or ambiguous
write holds the operation. Keep the evidence and inspect the same run; do not
reset its provider reservation or infer that the complete audit has passed.

### Kilo missing-outcome contract boundary

The current production router calls a configured Kilo **webhook trigger**. HTTP
acceptance is evidence of a handoff, not task completion. With the existing
durable-coordination flag enabled, the router now retains the original repository,
PR, branch, source/base SHAs, incident/attempt, owner fence, workflow run/attempt,
request digest and maintenance-origin receipt before contacting the provider.
It retains the same context and GitHub reservation ID after acceptance. Private
trigger URLs and tokens never enter these receipts; a trigger fingerprint is
only configuration correlation and does not establish a provider account.

As verified on 13 December 2026, the existing trigger contract does not supply a
supported task/account identity and authenticated lookup/callback binding to this
dispatch. The official [Cloud Agent documentation](https://kilo.ai/docs/code-with-ai/platforms/cloud-agent)
describes trigger execution history. The official hosted-client
[contract](https://github.com/Kilo-Org/kilocode/blob/a360e0ee2a86c9bfab2aa46565dfe7e2571c75a1/packages/opencode/src/kilocode/cloud/contracts.ts)
and [client](https://github.com/Kilo-Org/kilocode/blob/a360e0ee2a86c9bfab2aa46565dfe7e2571c75a1/packages/opencode/src/kilocode/cloud/client.ts)
use cloud-agent session/message identities and scoped hosted authentication;
they do not establish how the current trigger reservation maps to those identities.
The retained legacy website reservation contains only `planKey`, `repository`
and `workflowRun`.

Consequently, `reconcile_provider_task()` remains a trusted-runtime helper, with
no guessed production adapter. `provider_task_identity` and `provider_account`
are explicitly unknown in dispatch context. The accepted receipt can preserve a validated webhook acknowledgement UUID as
`provider_capture_request_id`; this is not an authenticated account-scoped task
identity or terminal state. Missing or malformed acknowledgement bodies do not
undo observed HTTP acceptance. Activation still needs a supported account-scoped
execution mapping, authenticated terminal-state readback/callback, and a supported
means of correlating a response lost after acceptance. Any eventual failed/cancelled state
must establish that the original task can no longer write the authorised branch.
Provider completion must then link an authorised repaired head to the original
dispatch before normal checks, protected merge and release verification can close
the maintenance operation.

The main-branch carrier workflow also fences every trusted reservation for the same failed source revision and workflow, regardless of GitHub rerun ID. Only definitive HTTP 4xx rejections (excluding 408 and 409) permit one bounded second attempt. Historic retryable markers, timeouts, redirects, connection failures, HTTP 5xx and accepted handoffs are not proof that no task exists; they suppress automatic redispatch. The current sweep keeps accepted/uncertain reservations fenced. At six hours (or
when reservation age is unavailable), it annotates the existing trusted GitHub
reservation with one durable reconciliation escalation; duplicate sweeps and a
lost PATCH acknowledgement reuse that comment. Two definitive rejected attempts
produce one exhaustion escalation. Neither escalation renews a budget, deletes
history, releases a coordinator claim or dispatches another task. Resolve the
named evidence prerequisite through existing provider access; do not treat time,
404s, a missing callback or a green unrelated revision as terminal evidence.

## Model defaults

Model defaults are operator-configured with bounded provider fallback. Automatic model qualification and downstream promotion are retired. See `docs/MODEL_GOVERNANCE.md`.

## GitHub write token contract

The `RMS_GITHUB_TOKEN` / `GITHUB_TOKEN` used by production must be a fine-grained token scoped only to repositories RAMS may remediate, with at least:

- **Contents: Read** for authenticated clone/fetch of the private target repositories.
- Repository metadata read access (implicit/default for fine-grained repository tokens).

With `RMS_PUSH_ENABLED=true` and `RMS_CREATE_PR=true`, the GitHub token requires repository **Contents: Read and write** and **Pull requests: Read and write** permissions for the approved target repositories.

RAMS sends Git credentials through an ephemeral Git HTTP extra-header and never stores the token in `origin`. GitHub REST authentication is sent only in the HTTPS Authorization header.
