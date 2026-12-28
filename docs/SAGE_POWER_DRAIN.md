# RAMS private demand-managed lifecycle

This is an opt-in protocol, not a deployment or public ingress change.
Set `RMS_POWER_DRAIN_ENABLED=true` only in a coordinated non-overlapping
deployment with MAST's guarded protocol and verified private caller URLs.
Provision a distinct, scoped `RMS_POWER_API_KEY` (at least 32 characters)
for RAMS and MAST only; the normal readiness/rebuild key cannot mutate the
drain. Never place a secret in this document, GitHub, or a URL.

All writer entry points (rebuild admission and terminal receipts, remediation
sweep, replacement, and historical repair-on-status) share an R2 CAS record.
A drain can only hold the gate exclusively after dependencies are ready and
the durable active-remediation index is empty. A paused process is not the
lock authority: the durable token survives a cold start and remains closed
until the exact MAST holder verifies Koyeb and the new boot and releases it.
Readiness returns degraded while drained or held by a different boot.
Liveness stays separate. No work or drain lease silently expires, and an
unknown result never authorises replay. An uncertain, stranded work fence
requires exact provider and durable operation reconciliation; this rollout
does not implement unsafe automatic recovery or removing a held gate by
deleting storage.

Before activation: deploy the opt-in code with flags off; verify exact
revisions, synthetic CAS/no-replay, authenticated private origins and real
ordinary workload. Keep old RAMS stopped/zero-active before changing
instance type or removing any route; avoid rolling mixed-version writers.
Preserve scheduled audits, exact operation claims, and existing DAST until
equivalent coverage and origin denial are independently proven. Rollback
must also use non-overlap and must never remove an unconfirmed fence.
