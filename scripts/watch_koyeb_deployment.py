#!/usr/bin/env python3
"""Poll the latest Koyeb production deployment and alert on terminal failure."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Iterable

from ops_notify import _safe_deployment, _sage_enabled, send_event

SUCCESS = {"healthy"}
FAILURE = {"error", "failed", "unhealthy", "cancelled", "canceled"}
PENDING = {"pending", "provisioning", "scheduled", "allocating", "starting", "stopping", "building", "deploying", "degraded"}


def _walk(value: Any) -> Iterable[dict[str, Any]]:
    """Read deployment records only, never nested builds or health-check steps."""
    records = value.get("deployments") if isinstance(value, dict) else value
    if not isinstance(records, list):
        raise ValueError("Koyeb deployment list has an unexpected structure")
    for item in records:
        if not isinstance(item, dict) or not item.get("id") or "status" not in item:
            raise ValueError("Koyeb deployment list contains an invalid record")
        yield item


def _created(item: dict[str, Any]) -> str:
    return str(item.get("created_at") or item.get("createdAt") or "")


def _deployments(service: str, token: str) -> list[dict[str, Any]]:
    result = subprocess.run(
        ["koyeb", "deployments", "list", "--service", service, "--token", token, "-o", "json"],
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=45,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Koyeb CLI failed with exit code {result.returncode}")
    payload = json.loads(result.stdout)
    deployments = list(_walk(payload))
    deployments.sort(key=_created, reverse=True)
    return deployments


def _status(item: dict[str, Any]) -> str:
    value = item.get("status")
    if isinstance(value, dict):
        value = value.get("status") or value.get("state") or value.get("name")
    return str(value or "unknown").strip().lower()


def _parse_timestamp(value: str) -> datetime | None:
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        parsed = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _deployment_sha(item: dict[str, Any]) -> str:
    # Build steps, logs and annotations are not authoritative deployment identity.
    keys = {"commit_sha", "commitSha", "git_sha", "gitSha", "sha", "revision"}
    values: set[str] = set()
    containers = [item, item.get("git"), item.get("definition")]
    definition = item.get("definition")
    if isinstance(definition, dict):
        containers.append(definition.get("git"))
    for container in containers:
        if not isinstance(container, dict):
            continue
        for key in keys:
            if key not in container:
                continue
            value = container[key]
            if not isinstance(value, str):
                return ""
            cleaned = value.strip().lower()
            if len(cleaned) != 40 or any(c not in "0123456789abcdef" for c in cleaned):
                return ""
            values.add(cleaned)
    return next(iter(values)) if len(values) == 1 else ""


def _matches_expected_deployment(item: dict[str, Any], expected_sha: str, expected_after: datetime | None) -> bool:
    candidate_sha = _deployment_sha(item)
    if expected_sha:
        if not candidate_sha or len(expected_sha) != 40 or len(candidate_sha) != 40:
            return False
        if candidate_sha.lower() != expected_sha.lower():
            return False
    if expected_after is not None:
        created = _parse_timestamp(_created(item))
        if created is None or created < expected_after - timedelta(minutes=5):
            return False
    return True


def _image_digest(item: dict[str, Any], build_log_digest: str = "") -> str:
    """Accept an observed immutable sha256 digest, not a mutable image tag."""
    values = []
    for container in (item, item.get("image"), item.get("definition")):
        if not isinstance(container, dict):
            continue
        for key in ("image_digest", "imageDigest", "digest"):
            value = container.get(key)
            if isinstance(value, str):
                values.append(value)
    if not values and build_log_digest:
        values.append(build_log_digest)
    values = [v.lower().removeprefix("sha256:") for v in values]
    if len(set(values)) != 1 or not values:
        return ""
    digest = values[0]
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        return ""
    return "sha256:" + digest


def _log_messages(value: Any) -> Iterable[str]:
    """Yield only message fields from the structured Koyeb CLI log response."""
    if isinstance(value, dict):
        message = value.get("msg")
        if isinstance(message, str):
            yield message
        for key, child in value.items():
            if key != "msg":
                yield from _log_messages(child)
    elif isinstance(value, list):
        for child in value:
            yield from _log_messages(child)


def _build_log_digest_from_output(output: str, deployment_id: str) -> str:
    """Return a digest only from a manifest tag scoped to this exact deployment."""
    if not deployment_id or not output:
        return ""
    payloads = []
    for line in output.splitlines():
        if not line.strip():
            continue
        try:
            payloads.append(json.loads(line))
        except (TypeError, ValueError):
            # The Koyeb CLI emits one JSON log record per line. Reject malformed
            # output instead of attesting from a partial log stream.
            return ""
    if not payloads:
        return ""
    pattern = re.compile(
        rf"pushing manifest for \S+:{re.escape(deployment_id)}@sha256:([0-9a-fA-F]{{64}})(?:\b|$)"
    )
    digests = {
        match.group(1).lower()
        for payload in payloads
        for message in _log_messages(payload)
        if (match := pattern.search(message))
    }
    if len(digests) != 1:
        return ""
    return "sha256:" + next(iter(digests))


def _deployment_build_digest(token: str, item: dict[str, Any]) -> str:
    """Read Koyeb build logs scoped to one deployment and extract its immutable manifest."""
    deployment_id = item.get("id")
    created = _parse_timestamp(_created(item))
    if not isinstance(deployment_id, str) or not deployment_id or created is None:
        return ""
    end = datetime.now(UTC)
    command = [
        "koyeb", "deployments", "logs", deployment_id,
        "--type", "build",
        "--text-search", "pushing manifest for ",
        "--start-time", (created - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"),
        "--end-time", end.strftime("%Y-%m-%d %H:%M:%S"),
        "--order", "asc", "--full", "-o", "json", "--token", token,
    ]
    try:
        result = subprocess.run(
            command,
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=45,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode != 0:
        return ""
    return _build_log_digest_from_output(result.stdout, deployment_id)

def _attestation_refused(
    item: dict[str, Any],
    expected_sha: str,
    service: str,
    reason: str,
    *,
    status: str,
    expected_commit_matched: bool,
    immutable_image_digest_present: bool,
    deployment_id_present: bool,
    service_identity_conflict: bool,
) -> bool:
    """Record a fail-closed attestation refusal without copying provider payloads."""
    print(f"Deployment attestation refused: {reason}", file=sys.stderr)
    deployment_id = item.get("id")
    if not isinstance(deployment_id, str) or not deployment_id:
        deployment_id = "unknown"
    deployment_id = "".join(char for char in deployment_id if char.isalnum() or char in "-_.")[:80] or "unknown"
    if status not in (SUCCESS | FAILURE | PENDING):
        status = "unknown"
    run_id = os.getenv("GITHUB_RUN_ID", "").strip() or "unknown"
    repository = os.getenv("GITHUB_REPOSITORY", "").strip()
    run_url = ""
    if repository and run_id.isdigit():
        run_url = f"{os.getenv('GITHUB_SERVER_URL', 'https://github.com').rstrip('/')}/{repository}/actions/runs/{run_id}"
    event_id = f"koyeb:{service}:attestation-refused:{deployment_id}:{run_id}"
    if _sage_enabled():
        safe_id = deployment_id if _safe_deployment(deployment_id) else "unknown"
        event_id = f"koyeb:RAMS:attestation-refused:{safe_id}:{run_id}"
    event = {
        "event_id": event_id,
        "source": "koyeb_deployment_watcher",
        "service": os.getenv("SERVICE_DISPLAY_NAME", service).strip() or "Koyeb service",
        "severity": "critical",
        "event_type": "deployment_attestation_refused",
        "title": "Koyeb deployment attestation was refused",
        "summary": reason,
        "release_id": expected_sha,
        "url": run_url or None,
        "details": {
            "repository": repository or None,
            "workflow": os.getenv("GITHUB_WORKFLOW"),
            "runId": run_id,
            "deploymentId": deployment_id,
            "providerStatus": status,
            "expectedCommitMatched": expected_commit_matched,
            "immutableImageDigestPresent": immutable_image_digest_present,
            "deploymentIdPresent": deployment_id_present,
            "serviceIdentityConflict": service_identity_conflict,
        },
    }
    try:
        delivered = send_event(event)
    except Exception as exc:
        print(f"Attestation refusal alert failed: {exc.__class__.__name__}", file=sys.stderr)
        delivered = False
    if not delivered:
        print("::warning::Deployment attestation refusal could not be delivered to the operational alert inbox.", file=sys.stderr)
    return False


def _write_attestation(item: dict[str, Any], expected_sha: str, service: str, build_log_digest: str = "") -> bool:
    # Revalidate provider identity once at the attestation boundary.
    status = _status(item)
    expected_commit_matched = _matches_expected_deployment(item, expected_sha, None)
    digest = _image_digest(item, build_log_digest)
    deployment_id = item.get("id")
    service_identity_conflict = False
    for key in ("service_id", "serviceId", "service_reference"):
        observed = item.get(key)
        if observed is not None and (not isinstance(observed, str) or observed != service):
            service_identity_conflict = True
            break

    refusal_facts = {
        "status": status,
        "expected_commit_matched": expected_commit_matched,
        "immutable_image_digest_present": bool(digest),
        "deployment_id_present": isinstance(deployment_id, str) and bool(deployment_id),
        "service_identity_conflict": service_identity_conflict,
    }
    if status != "healthy" or not expected_commit_matched:
        return _attestation_refused(
            item, expected_sha, service,
            "Deployment status or provider-observed commit does not match the requested release.",
            **refusal_facts,
        )
    # Reject explicit provider service identities that contradict the requested service.
    # Some Koyeb API versions omit this field, so absence remains a documented
    # provider-provenance gate rather than fabricated verification.
    if service_identity_conflict:
        return _attestation_refused(
            item, expected_sha, service,
            "Provider deployment service identity conflicts with the requested service.",
            **refusal_facts,
        )
    if not digest:
        return _attestation_refused(
            item, expected_sha, service,
            "Provider deployment does not expose an immutable image digest.",
            **refusal_facts,
        )
    if not isinstance(deployment_id, str) or not deployment_id:
        return _attestation_refused(
            item, expected_sha, service,
            "Provider deployment does not expose an immutable deployment ID.",
            **refusal_facts,
        )
    output = os.getenv("DEPLOYMENT_ATTESTATION_PATH", "").strip()
    if not output:
        return _attestation_refused(
            item, expected_sha, service,
            "Deployment attestation output path is not configured.",
            **refusal_facts,
        )
    with open(output, "w", encoding="utf-8") as handle:
        json.dump({"repository": os.getenv("GITHUB_REPOSITORY", ""), "sha": expected_sha,
                   "workflow_run": os.getenv("GITHUB_RUN_ID", ""), "service_reference": service,
                   "deployment_id": deployment_id, "image_digest": digest,
                   "image_digest_source": "deployment_record" if _image_digest(item) else "deployment_build_logs",
                   "environment": os.getenv("DEPLOYMENT_ENVIRONMENT", "production"),
                   "status": "healthy", "observed_at": datetime.now(UTC).isoformat()}, handle, sort_keys=True)
        handle.write("\n")
    return True


def main() -> int:
    service = os.getenv("KOYEB_SERVICE", "").strip()
    token = os.getenv("KOYEB_TOKEN", "").strip()
    display_name = os.getenv("SERVICE_DISPLAY_NAME", service or "Koyeb service").strip()
    if not service or not token:
        print("Koyeb deployment watcher is not configured; refusing to attest.", file=sys.stderr)
        return 1
    attempts = min(40, max(1, int(os.getenv("KOYEB_DEPLOYMENT_MAX_ATTEMPTS", "40"))))
    poll_seconds = min(30, max(5, int(os.getenv("KOYEB_DEPLOYMENT_POLL_SECONDS", "15"))))
    expected_sha = os.getenv("EXPECTED_DEPLOYMENT_SHA", os.getenv("GITHUB_SHA", "")).strip()
    raw_expected_after = os.getenv("EXPECTED_DEPLOYMENT_AFTER", "").strip()
    expected_after = _parse_timestamp(raw_expected_after)
    if raw_expected_after and expected_after is None:
        print("Invalid EXPECTED_DEPLOYMENT_AFTER timestamp; refusing to attest.", file=sys.stderr)
        return 1
    if len(expected_sha) != 40 or any(ch not in "0123456789abcdefABCDEF" for ch in expected_sha):
        print("A full expected commit SHA is mandatory.", file=sys.stderr)
        return 1
    degraded_seen = 0
    last: dict[str, Any] | None = None
    for attempt in range(1, attempts + 1):
        try:
            candidates = _deployments(service, token)
        except (RuntimeError, subprocess.TimeoutExpired):
            # CLI failures are provider/transport incidents, not repairable code.
            # Never print stderr: provider errors can contain credentials.
            print(f"Provider query unavailable ({attempt}/{attempts}).", file=sys.stderr)
            if attempt < attempts:
                time.sleep(min(30, poll_seconds * (2 ** min(attempt - 1, 3))))
            continue
        last = next(
            (item for item in candidates if _matches_expected_deployment(item, expected_sha, expected_after)),
            None,
        )
        if last is None:
            print(f"Expected Koyeb deployment not visible yet ({attempt}/{attempts}).")
            time.sleep(poll_seconds)
            continue
        status = _status(last)
        deployment_id = str(last.get("id") or last.get("name") or "unknown")
        print(f"{display_name} deployment {deployment_id}: {status} ({attempt}/{attempts})")
        if status in SUCCESS:
            build_log_digest = ""
            if not _image_digest(last):
                build_log_digest = _deployment_build_digest(token, last)
            return 0 if _write_attestation(last, expected_sha, service, build_log_digest) else 1
        if status == "degraded":
            degraded_seen += 1
            if degraded_seen < 4:
                time.sleep(poll_seconds)
                continue
        if status in FAILURE or degraded_seen >= 4:
            run_id = os.getenv("GITHUB_RUN_ID", "unknown")
            run_url = (
                f"{os.getenv('GITHUB_SERVER_URL', 'https://github.com').rstrip('/')}/"
                f"{os.getenv('GITHUB_REPOSITORY', '')}/actions/runs/{run_id}"
            )
            send_event(
                {
                    "event_id": f"koyeb:{display_name}:{expected_sha}:{deployment_id}:{run_id}",
                    "source": "koyeb_deployment_watcher",
                    "service": display_name,
                    "severity": "critical" if status != "degraded" else "warning",
                    "event_type": "deployment_failed" if status != "degraded" else "deployment_sustained_degradation",
                    "title": f"{display_name} Koyeb deployment did not become healthy",
                    "summary": f"Deployment {deployment_id} reached status {status}.",
                    "release_id": expected_sha,
                    "url": run_url,
                    "details": {
                        "deploymentId": deployment_id,
                        "status": status,
                        "serviceReference": service,
                        "expectedSha": expected_sha,
                        "workflowRunId": run_id,
                        "attempt": attempt,
                        "maxAttempts": attempts,
                        "partialState": "deployment-visible-unhealthy",
                        "recoveryGuidance": "Keep release closure blocked; inspect this deployment and use the approved operator rollback procedure if recovery is required.",
                    },
                }
            )
            return 1
        if status not in PENDING:
            print(f"Unknown Koyeb status {status}; continuing bounded polling.")
        time.sleep(poll_seconds)

    deployment_id = str((last or {}).get("id") or "not-found")
    status = _status(last or {})
    run_id = os.getenv("GITHUB_RUN_ID", "unknown")
    run_url = (
        f"{os.getenv('GITHUB_SERVER_URL', 'https://github.com').rstrip('/')}/"
        f"{os.getenv('GITHUB_REPOSITORY', '')}/actions/runs/{run_id}"
    )
    last_observed = _created(last) if last else ""
    send_event(
        {
            "event_id": f"koyeb:{display_name}:{expected_sha}:timeout:{run_id}",
            "source": "koyeb_deployment_watcher",
            "service": display_name,
            "severity": "warning",
            "event_type": "deployment_watch_timeout",
            "title": f"{display_name} Koyeb deployment confirmation timed out",
            "summary": f"The watcher ended before deployment {deployment_id} became healthy. Last status: {status}.",
            "release_id": expected_sha,
            "url": run_url,
            "details": {
                "deploymentId": deployment_id,
                "status": status,
                "serviceReference": service,
                "expectedSha": expected_sha,
                "workflowRunId": run_id,
                "attempt": attempts,
                "maxAttempts": attempts,
                "lastObservedAt": last_observed or None,
                "partialState": "deployment-visible-incomplete" if last else "deployment-not-visible-or-provider-unavailable",
                "recoveryGuidance": "Keep release closure blocked; verify Koyeb service, environment and deployment state before a bounded retry. Do not infer success or roll back automatically.",
            },
        }
    )
    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, ValueError, json.JSONDecodeError, subprocess.TimeoutExpired) as exc:
        print(f"Koyeb deployment watcher failed: {exc.__class__.__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)

