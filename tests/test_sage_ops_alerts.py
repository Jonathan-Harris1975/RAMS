from __future__ import annotations

import httpx
import pytest

from repo_mgmt.config import Settings
from repo_mgmt.ops_alerts import send_operational_event

EVENT_ID = "rams:r2-verification:2026-12-30T00:10:00+00:00"
TOKEN = "r" * 43
EVENT = {"event_id": EVENT_ID, "event_type": "audit_bucket_verification_failed",
         "severity": "critical", "title": "RAMS audit-bucket verification failed",
         "summary": "RAMS could not verify the governed audits bucket.",
         "details": {"bucket": "audits", "checkCount": 1}}
RECEIPT = {"ok": True, "accepted": True, "persisted": True, "event": {"event_id": EVENT_ID}}


def settings(**overrides):
    values = {"ops_alert_sage_enabled": True, "ops_alert_sage_token": TOKEN,
              "r2_access_key_id": "synthetic-r2-key", "r2_secret_access_key": "synthetic-r2-secret",
              "openrouter_api_key": "synthetic-or-key"}
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_default_off_and_wrong_tokens_never_contact_sage(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: pytest.fail("unexpected request"))
    valid = settings()
    configs = [
        settings(ops_alert_sage_enabled=False),
        settings(ops_alert_sage_enabled="malformed"),
        valid.model_copy(update={"ops_alert_sage_token": "{{ secret.RAMS_SAGE_OPS_EVENT_TOKEN }}"}),
        valid.model_copy(update={"ops_alert_sage_token": "too-short"}),
        settings(rms_github_token=TOKEN),
        settings(ops_alert_webhook_token=TOKEN),
        settings(rms_api_key=TOKEN),
        settings(rams_website_egress_caller_token=TOKEN),
    ]
    for cfg in configs:
        assert send_operational_event(cfg, EVENT) is False
    assert not send_operational_event(settings(), {**EVENT, "event_type": "other"})
    assert not send_operational_event(settings(), {**EVENT, "event_id": "github:other:1"})


def test_sage_receipt_exact_identity_does_not_reuse_legacy_target(monkeypatch):
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return httpx.Response(202, json=RECEIPT)

    monkeypatch.setattr(httpx, "post", post)
    assert send_operational_event(settings(ops_alert_webhook_url="https://hive-api.example/v1/ops/events",
                                 ops_alert_webhook_token="legacy"),
                                 {**EVENT, "source": "forged", "service": "AIMS"}) is True
    assert len(calls) == 1
    url, request = calls[0]
    assert url == "https://sage.jonathan-harris.online/v1/ops/events"
    assert request["headers"] == {"Authorization": "Bearer " + TOKEN}
    assert request["follow_redirects"] is False
    assert request["trust_env"] is False
    assert request["json"]["source"] == "rams_runtime"
    assert request["json"]["service"] == "RAMS"
    assert request["json"]["event_id"] == EVENT_ID
    assert request["json"]["details"] == EVENT["details"]


@pytest.mark.parametrize("status,body", [(200, RECEIPT), (301, RECEIPT), (503, RECEIPT),
    (202, {**RECEIPT, "persisted": False}), (202, {**RECEIPT, "event": {"event_id": "other"}}),
    (202, {**RECEIPT, "accepted": "true"}), (202, {**RECEIPT, "extra": True})])
def test_failed_or_ambiguous_receipt_never_retries_or_falls_back(monkeypatch, status, body):
    calls = []
    def post(url, **kwargs):
        calls.append(url)
        return httpx.Response(status, json=body)
    monkeypatch.setattr(httpx, "post", post)
    assert not send_operational_event(settings(ops_alert_webhook_url="https://hive-api.example/v1/ops/events",
                                             ops_alert_webhook_token="legacy"), EVENT)
    assert calls == ["https://sage.jonathan-harris.online/v1/ops/events"]


def test_unknown_transport_uses_one_attempt_only(monkeypatch):
    calls = []
    def post(url, **kwargs):
        calls.append(url)
        raise httpx.ReadTimeout("synthetic")
    monkeypatch.setattr(httpx, "post", post)
    assert not send_operational_event(settings(), EVENT)
    assert len(calls) == 1


@pytest.mark.parametrize("body,content_type", [
    ('{"ok":false,"ok":true,"accepted":true,"persisted":true,"event":{"event_id":"' + EVENT_ID + '"}}', "application/json"),
    ('{"ok":true,"accepted":true,"persisted":true,"event":{"event_id":"' + EVENT_ID + '"}}', "text/plain"),
    (' ' * 5000, "application/json"),
    ('{}', "application/json"),
])
def test_malformed_receipt_rejected(monkeypatch, body, content_type):
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: httpx.Response(202, content=body,
                                                                          headers={"Content-Type": content_type}))
    assert not send_operational_event(settings(), EVENT)
