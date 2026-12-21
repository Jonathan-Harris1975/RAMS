# RAMS professional operations and alerting

**Status:** Paid Koyeb production service  
**Last reviewed:** 22 September 2026

RAMS exposes authenticated operational evidence through `GET /ops/excellence`. The response includes release identity, periodic audits-bucket verification, retention metadata, repository-bootstrap state, Koyeb deployment contract, live-write controls and model-provider privacy policy.

## Runtime controls

```env
RMS_R2_VERIFY_INTERVAL_SECONDS=900
RMS_REPORT_RETENTION_DAYS=180
RMS_RELEASE_ID={{ secret.RMS_RELEASE_ID }}
OPS_ALERT_WEBHOOK_URL={{ secret.OPS_ALERT_WEBHOOK_URL }}
OPS_ALERT_WEBHOOK_TOKEN={{ secret.OPS_EVENT_INGEST_TOKEN }}
OPS_ALERT_TIMEOUT_SECONDS=8
```

`RMS_RELEASE_ID` may be the Git commit SHA or Koyeb deployment identifier. Store it as a secret-style binding if the deployment platform cannot inject a non-secret runtime variable reliably.

The periodic R2 check uses the governed `audits` bucket. It sends a central HIVE Ops event only when verification moves from healthy to failed, avoiding repeated alert noise during one incident. Each published report carries redacted release evidence and the intended retention period.

## Repository bootstrap recovery

1. Confirm `RMS_REPO_BOOTSTRAP_ENABLED=true`.
2. Confirm `RMS_WEBSITE_REPO_URL` and `RMS_AIMS_REPO_URL` secret bindings resolve to repository URLs.
3. Check GitHub credential scope without printing the token.
4. Remove only the failed temporary checkout beneath `/tmp/rams-repos`; never delete audit evidence.
5. Run authenticated `/ops/warmup`, then `/readyz`.
6. Perform one dry-run audit before resuming live-write work.

## Deployment notifications

The post-CI Koyeb watcher needs GitHub secrets:

```text
KOYEB_TOKEN
KOYEB_SERVICE
OPS_ALERT_WEBHOOK_URL
OPS_ALERT_WEBHOOK_TOKEN
```

GitHub Actions uses the explicitly configured alert URL (secret or repository variable), falling back to the existing central HIVE Ops endpoint. The token resolves from `OPS_ALERT_WEBHOOK_TOKEN` or the documented `OPS_EVENT_INGEST_TOKEN` alias; neither credential is printed or created by the workflows. If both token bindings are absent, delivery remains unverified.

CI failures and failed paid-production deployments are sent to HIVE-UI Ops independently of provider email. Event delivery is bounded, redacted and non-blocking. The sender accepts only the matching HIVE response with `ok`, `accepted` and `persisted` all true; HTTP acceptance alone is not durable evidence. Transient failures receive at most three attempts using the identical event ID and payload. Redirects are not followed. The protected-main `Operational alert durable receipt probe` runs once when introduced, or on explicit dispatch, creating a clearly labelled informational event keyed by the exact release SHA. This is not a failed production signal and does not authorise a repair; a failed probe is evidence that the alert path still needs attention.

`KOYEB_TOKEN` and `KOYEB_SERVICE` are mandatory for the automatic `main` production watcher. If either is absent, the workflow lists only the missing variable name and exits non-zero; it cannot skip to a green result. The triggering source SHA must still be the current default-branch head. The bounded watch must then observe that exact SHA, a healthy deployment, an immutable deployment ID and image digest before `deployment-attestation.json` is written and retained for 90 days. Stale, partial, timed-out or unhealthy observations remain failed incidents with run, SHA and deployment correlation; they do not authorize automatic rollback. The separate OIDC readiness workflow is a GitHub token/claim smoke test, not proof of provider trust or ecosystem-wide federation.

Run `python -m pytest tests/test_deployment_watch_workflow.py -q` for deterministic workflow checks without live Koyeb credentials. For a watcher failure, confirm the two required secret names, the service identifier, token scope and expected SHA, then rerun the same post-CI workflow. Alert-delivery failure remains non-blocking inside the watcher and never changes the underlying verification result.
