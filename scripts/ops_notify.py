#!/usr/bin/env python3
"""Send a bounded operational event to the HIVE event inbox."""

from __future__ import annotations

import argparse
import json
import http.client
import os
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


def send_event(event: dict[str, Any]) -> bool:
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
