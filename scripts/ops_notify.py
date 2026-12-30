#!/usr/bin/env python3
"""Send a bounded operational event to the HIVE event inbox."""

from __future__ import annotations

import argparse
import json
import http.client
import os
import re
import sys
import time
import urllib.error
import urllib.request
import urllib.parse
from datetime import UTC, datetime
from typing import Any


def _clean(name: str) -> str:
    value = os.getenv(name, "").strip()
    if value.startswith("{{") and "secret." in value:
        return ""
    return value


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open(request, timeout):
    return urllib.request.build_opener(_NoRedirect()).open(request, timeout=timeout)


def _persisted_receipt(response, event_id: str) -> bool:
    if not 200 <= response.status < 300:
        return False
    raw = response.read(32769)
    if not isinstance(raw, bytes) or len(raw) > 32768:
        return False
    try:
        receipt = json.loads(raw)
    except (ValueError, TypeError):
        return False
    return (isinstance(receipt, dict) and receipt.get("ok") is True
            and receipt.get("accepted") is True and receipt.get("persisted") is True
            and isinstance(receipt.get("event"), dict)
            and receipt["event"].get("event_id") == event_id)


_SAGE_URL = "https://sage.jonathan-harris.online/v1/ops/events"
_SAGE_REPO = "Jonathan-Harris1975/RAMS"
_SHA = r"[0-9a-fA-F]{40}"
_UUID = r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}"
_RUN = r"[0-9]{1,24}"
_ATTEMPT = r"[0-9]{1,12}"
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")
_DEPLOYMENT_TYPES = {
    "deployment_failed": "RAMS deployment failed",
    "deployment_sustained_degradation": "RAMS deployment sustained degradation",
    "deployment_watch_timeout": "RAMS deployment confirmation timed out",
    "deployment_attestation_refused": "RAMS deployment attestation was refused",
}
_PROVIDER_STATUS = {
    "failed", "error", "degraded", "unhealthy", "pending", "starting", "scheduled",
    "stopped", "unknown", "healthy", "running", "completed", "success", "allocating",
}


def _sage_enabled() -> bool:
    return os.getenv("OPS_EVENT_GITHUB_SAGE_ENABLED", "").strip() == "true"


def _safe_deployment(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(_UUID, value) is not None


def _sage_payload(event: dict[str, Any]) -> dict[str, Any] | None:
    kind = event.get("event_type")
    event_id = event.get("event_id")
    release = event.get("release_id")
    if (event.get("service") != "RAMS" or not isinstance(event_id, str)
            or not isinstance(release, str) or not re.fullmatch(_SHA, release)):
        return None
    run = os.getenv("GITHUB_RUN_ID", "")
    attempt = os.getenv("GITHUB_RUN_ATTEMPT", "")
    if not re.fullmatch(_RUN, run) or not re.fullmatch(_ATTEMPT, attempt):
        return None
    source = event.get("source")
    info = kind == "ops_delivery_probe"
    details = event.get("details")
    details = details if isinstance(details, dict) else {}
    projection: dict[str, Any] = {"repository": _SAGE_REPO, "runId": run, "runAttempt": attempt}
    if source == "github_actions" and kind == "ci_failed":
        pattern = rf"github:{re.escape(_SAGE_REPO)}:{run}:{attempt}"
        title = "RAMS GitHub Actions failed"
    elif source == "github_actions" and info:
        pattern = rf"ops-delivery-probe:RAMS:{release}:{run}:{attempt}"
        title = "RAMS operational alert delivery probe"
        if event.get("severity") != "info":
            return None
    elif source == "koyeb_deployment_watcher" and isinstance(kind, str) and kind in _DEPLOYMENT_TYPES:
        title = _DEPLOYMENT_TYPES[kind]
        if kind == "deployment_attestation_refused":
            pattern = rf"koyeb:RAMS:attestation-refused:(?:{_UUID}|unknown):{run}"
            deployment = event_id.split(":")[-2]
            if deployment != "unknown" and not _safe_deployment(deployment):
                return None
            projection["deploymentId"] = deployment
            for field in ("expectedCommitMatched", "immutableImageDigestPresent",
                          "deploymentIdPresent", "serviceIdentityConflict"):
                if not isinstance(details.get(field), bool):
                    return None
                projection[field] = details[field]
            status = details.get("providerStatus")
            projection["providerStatus"] = status if isinstance(status, str) and status in _PROVIDER_STATUS else "unknown"
        elif kind == "deployment_watch_timeout":
            pattern = rf"koyeb:RAMS:{release}:timeout:{run}"
        else:
            pattern = rf"koyeb:RAMS:{release}:{_UUID}:{run}"
        if kind != "deployment_attestation_refused":
            deployment = details.get("deploymentId")
            if _safe_deployment(deployment) or deployment == "not-found":
                projection["deploymentId"] = deployment
            status = details.get("status")
            projection["status"] = status if isinstance(status, str) and status in _PROVIDER_STATUS else "unknown"
    else:
        return None
    if re.fullmatch(pattern, event_id, re.IGNORECASE) is None:
        return None
    if not info and event.get("severity") not in ("critical", "warning"):
        return None
    return {
        "environment": "production", "occurred_at": datetime.now(UTC).isoformat(),
        "event_id": event_id, "source": source, "service": "RAMS", "event_type": kind,
        "severity": event["severity"], "status": "open" if info else "failed",
        "title": title,
        "summary": ("Synthetic informational acceptance check; not a production failure or repair request."
                    if info else title + ". Review the exact workflow evidence; no repair is authorized."),
        "release_id": release.lower(),
        "url": f"https://github.com/{_SAGE_REPO}/actions/runs/{run}",
        "details": projection,
    }


def _unique_json_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _sage_receipt(response, event_id: str) -> bool:
    if response.status != 202 or response.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
        return False
    if response.headers.get("Content-Encoding"):
        return False
    raw = response.read(4097)
    if not isinstance(raw, bytes) or len(raw) > 4096:
        return False
    try:
        data = json.loads(raw, object_pairs_hook=_unique_json_pairs)
    except (ValueError, TypeError):
        return False
    return (isinstance(data, dict) and data.get("ok") is True and data.get("accepted") is True
            and data.get("persisted") is True and isinstance(data.get("event"), dict)
            and data["event"].get("event_id") == event_id)


def _send_sage_event(event: dict[str, Any]) -> bool:
    token = _clean("OPS_EVENT_GITHUB_TOKEN")
    payload = _sage_payload(event)
    if not _TOKEN.fullmatch(token) or payload is None:
        print("SAGE RAMS GitHub event configuration or identity invalid; held.", file=sys.stderr)
        return False
    try:
        timeout = float(os.getenv("OPS_ALERT_TIMEOUT_SECONDS", "8"))
        if not 0 < timeout <= 8:
            raise ValueError("invalid timeout")
        request = urllib.request.Request(
            _SAGE_URL, data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
            method="POST", headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                                    "User-Agent": "RAMS-github-sage-event/1.0"},
        )
        with _open(request, timeout) as response:
            accepted = _sage_receipt(response, payload["event_id"])
            print("SAGE RAMS GitHub operational event accepted." if accepted else "SAGE RAMS GitHub receipt unverified; held.")
            return accepted
    except (ValueError, urllib.error.URLError, OSError, http.client.HTTPException):
        print("SAGE RAMS GitHub delivery not confirmed; held.", file=sys.stderr)
        return False


def send_event(event: dict[str, Any]) -> bool:
    if _sage_enabled():
        return _send_sage_event(event)  # Selected mode has no legacy fallback or automatic replay.
    url = _clean("OPS_ALERT_WEBHOOK_URL")
    token = _clean("OPS_ALERT_WEBHOOK_TOKEN")
    if not url or not token:
        print("Operational alert webhook is not configured; skipping.")
        return False
    try:
        target = urllib.parse.urlsplit(url)
        if target.scheme != "https" or not target.hostname or target.username or target.password:
            raise ValueError("Invalid webhook configuration")
        timeout = float(os.getenv("OPS_ALERT_TIMEOUT_SECONDS", "8"))
        if not 0 < timeout <= 8:
            raise ValueError("Invalid timeout")
    except ValueError:
        print("Operational alert webhook configuration is invalid.", file=sys.stderr)
        return False
    event_id = event.get("event_id")
    if not isinstance(event_id, str) or not event_id or len(event_id) > 160 or event_id != " ".join(event_id.split()):
        print("Operational event requires a stable event ID.", file=sys.stderr)
        return False
    payload = {
        "environment": "production",
        "occurred_at": datetime.now(UTC).isoformat(),
        **event,
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "HIVE-ecosystem-deployment-watcher/1.0",
        },
    )
    failure = "unverified durable receipt"
    for attempt in range(3):
        try:
            with _open(request, timeout) as response:
                if _persisted_receipt(response, event_id):
                    print(f"Operational event durably persisted: {event_id}")
                    return True
                failure = "unverified durable receipt"
        except urllib.error.HTTPError as exc:
            failure = f"HTTP {exc.code}"
            if exc.code not in (408, 429) and not 500 <= exc.code < 600:
                break
        except (OSError, http.client.HTTPException) as exc:
            failure = exc.__class__.__name__
        if attempt < 2:
            time.sleep(attempt + 1)
    print(f"Operational event delivery failed: {failure}", file=sys.stderr)
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--service", required=True)
    parser.add_argument("--source", default="github_actions")
    parser.add_argument("--event-type", required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument("--summary", required=True)
    parser.add_argument("--severity", default="critical", choices=["info", "warning", "critical"])
    parser.add_argument("--event-id", default="")
    parser.add_argument("--release-id", default="")
    parser.add_argument("--url", default="")
    args = parser.parse_args()
    event_id = args.event_id or f"{args.source}:{args.service}:{os.getenv('GITHUB_RUN_ID', datetime.now(UTC).isoformat())}"
    if _sage_enabled() and args.event_type == "ops_delivery_probe":
        # Preserve the legacy SHA-only probe ID while disabled. Each SAGE
        # probe run has a distinct immutable identity, not a replay of an old run.
        event_id += ":" + os.getenv("GITHUB_RUN_ID", "") + ":" + os.getenv("GITHUB_RUN_ATTEMPT", "")
    delivered = send_event(
        {
            "event_id": event_id,
            "source": args.source,
            "service": args.service,
            "severity": args.severity,
            "event_type": args.event_type,
            "title": args.title,
            "summary": args.summary,
            "release_id": args.release_id or os.getenv("GITHUB_SHA") or None,
            "url": args.url or None,
            "details": {
                "repository": os.getenv("GITHUB_REPOSITORY"),
                "workflow": os.getenv("GITHUB_WORKFLOW"),
                "runId": os.getenv("GITHUB_RUN_ID"),
                "runAttempt": os.getenv("GITHUB_RUN_ATTEMPT"),
            },
        }
    )
    return 0 if delivered else 1


if __name__ == "__main__":
    raise SystemExit(main())
