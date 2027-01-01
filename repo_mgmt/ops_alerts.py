"""Bounded, redacted operational alert delivery to the HIVE event inbox."""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import httpx

from repo_mgmt.config import Settings

logger = logging.getLogger(__name__)
_SAGE_EVENT_ENDPOINT = "https://sage.jonathan-harris.online/v1/ops/events"
_SAGE_TOKEN = re.compile(r"^[A-Za-z0-9_-]{43,128}$")
_SAGE_EVENT_ID = re.compile(r"^rams:r2-verification:[A-Za-z0-9._:/+=-]{1,139}$")



def _configured_runtime_secret(value: str | None) -> str:
    """Return a stripped runtime secret, treating unresolved placeholders as absent."""
    text = (value or "").strip()
    if re.fullmatch(r"\{\{\s*secret\.[^}]+\}\}", text, flags=re.IGNORECASE):
        return ""
    return text


def _unique_receipt(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate SAGE receipt key")
        result[key] = value
    return result


def _send_sage_event(settings: Settings, event: dict[str, Any]) -> bool:
    """Submit only the existing RAMS bucket-verification alert to durable SAGE custody."""
    token = _configured_runtime_secret(settings.ops_alert_sage_token)
    other_secrets = (settings.ops_alert_webhook_token, settings.rms_api_key,
                     settings.github_token_value, getattr(settings, "rams_git_read_caller_token", ""), getattr(settings, "rams_git_write_caller_token", ""), getattr(settings, "rams_github_egress_caller_token", ""), settings.openrouter_api_key, getattr(settings, "rams_model_egress_caller_token", ""),
                     settings.rms_power_api_key, settings.r2_access_key_id, settings.r2_secret_access_key, getattr(settings, "rams_r2_egress_caller_token", ""),
                     settings.rams_website_egress_caller_token, settings.rms_leanctx_api_key,
                     settings.rms_context_gateway_api_key)
    event_id = event.get("event_id")
    if (not _SAGE_TOKEN.fullmatch(token)
            or any(token == _configured_runtime_secret(other) for other in other_secrets)
            or not isinstance(event_id, str) or not _SAGE_EVENT_ID.fullmatch(event_id)
            or event.get("event_type") != "audit_bucket_verification_failed"):
        return False
    payload = {
        **event,
        "source": "rams_runtime",
        "service": "RAMS",
        "environment": "production",
        "occurred_at": datetime.now(UTC).isoformat(),
    }
    try:
        response = httpx.post(
            _SAGE_EVENT_ENDPOINT,
            headers={"Authorization": f"Bearer {token}"},
            json=payload, timeout=settings.ops_alert_timeout_seconds, follow_redirects=False,
            trust_env=False,
        )
        if (response.status_code != 202 or len(response.content) > 4096
                or response.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json"):
            return False
        receipt = json.loads(response.content, object_pairs_hook=_unique_receipt)
        return (isinstance(receipt, dict) and set(receipt) == {"ok", "accepted", "persisted", "event"}
                and receipt["ok"] is True and receipt["accepted"] is True and receipt["persisted"] is True
                and receipt["event"] == {"event_id": event_id})
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("RAMS SAGE operational alert delivery failed: %s", exc.__class__.__name__)
        return False


def send_operational_event(settings: Settings, event: dict[str, Any]) -> bool:
    """Deliver one event without raising or logging credentials."""
    if settings.ops_alert_sage_enabled:
        # This is one bounded attempt; never fall back or replay an uncertain write.
        return _send_sage_event(settings, event)
    url = _configured_runtime_secret(settings.ops_alert_webhook_url)
    token = _configured_runtime_secret(settings.ops_alert_webhook_token)
    parsed_url = urlparse(url) if url else None
    if (
        not url
        or not token
        or parsed_url is None
        or parsed_url.scheme.lower() != "https"
        or (parsed_url.hostname or "").lower() != "hive-api.example"
    ):
        return False
    payload = {
        "source": "rams_runtime",
        "service": "RAMS",
        "environment": "production",
        "occurred_at": datetime.now(UTC).isoformat(),
        **event,
    }
    try:
        response = httpx.post(
            url,
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
            timeout=settings.ops_alert_timeout_seconds,
        )
        return 200 <= response.status_code < 300
    except httpx.HTTPError as exc:
        logger.warning("RAMS operational alert delivery failed: %s", exc.__class__.__name__)
        return False
