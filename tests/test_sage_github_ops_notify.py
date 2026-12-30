"""No-network acceptance for the dedicated RAMS GitHub SAGE identity."""
import importlib.util
import json
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("ram_sage_ops_notify", ROOT / "scripts/ops_notify.py")
notify = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(notify)
SHA = "a" * 40
DEPLOYMENT = "00000000-0000-4000-8000-000000000000"
TOKEN = "X" * 43
RUN = "123"
ATTEMPT = "2"
REPO = "Jonathan-Harris1975/RAMS"


@pytest.fixture(autouse=True)
def selected(monkeypatch):
    monkeypatch.setenv("OPS_EVENT_GITHUB_SAGE_ENABLED", "true")
    monkeypatch.setenv("OPS_EVENT_GITHUB_TOKEN", TOKEN)
    monkeypatch.setenv("OPS_ALERT_WEBHOOK_URL", "https://legacy.example.invalid/events")
    monkeypatch.setenv("OPS_ALERT_WEBHOOK_TOKEN", "legacy-fixture-only")
    monkeypatch.setenv("GITHUB_RUN_ID", RUN)
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", ATTEMPT)
    monkeypatch.setenv("GITHUB_SHA", SHA)


def event(kind):
    ids = {
        "ci_failed": f"github:{REPO}:{RUN}:{ATTEMPT}",
        "ops_delivery_probe": f"ops-delivery-probe:RAMS:{SHA}:{RUN}:{ATTEMPT}",
        "deployment_failed": f"koyeb:RAMS:{SHA}:{DEPLOYMENT}:{RUN}",
        "deployment_sustained_degradation": f"koyeb:RAMS:{SHA}:{DEPLOYMENT}:{RUN}",
        "deployment_watch_timeout": f"koyeb:RAMS:{SHA}:timeout:{RUN}",
        "deployment_attestation_refused": f"koyeb:RAMS:attestation-refused:{DEPLOYMENT}:{RUN}",
    }
    return {
        "source": "github_actions" if kind in ("ci_failed", "ops_delivery_probe") else "koyeb_deployment_watcher",
        "service": "RAMS", "event_type": kind, "event_id": ids[kind], "release_id": SHA,
        "severity": "info" if kind == "ops_delivery_probe" else "critical",
        "title": "fixture-private-title", "summary": "fixture-private-summary",
        "url": "https://private.example.invalid",
        "details": {"deploymentId": DEPLOYMENT, "status": "failed", "providerStatus": "healthy",
                    "expectedCommitMatched": False, "immutableImageDigestPresent": True,
                    "deploymentIdPresent": True, "serviceIdentityConflict": False,
                    "serviceReference": "fixture-private-reference", "arbitrary": "fixture-private-extra"},
    }


def response(receipt_id, status=202, content_type="application/json", raw=None):
    result = MagicMock()
    entered = result.__enter__.return_value
    entered.status = status
    entered.headers = {"Content-Type": content_type}
    entered.read.return_value = raw or json.dumps({
        "ok": True, "accepted": True, "persisted": True, "event": {"event_id": receipt_id},
    }).encode()
    return result


@pytest.mark.parametrize("kind", ["ci_failed", "ops_delivery_probe", "deployment_failed",
                                  "deployment_sustained_degradation", "deployment_watch_timeout",
                                  "deployment_attestation_refused"])
def test_selected_producers_exact_contract_and_minimal_payload(monkeypatch, kind):
    item = event(kind)
    sender = MagicMock(return_value=response(item["event_id"]))
    monkeypatch.setattr(notify, "_open", sender)
    assert notify.send_event(item)
    sender.assert_called_once()
    req = sender.call_args.args[0]
    assert req.full_url == notify._SAGE_URL
    assert req.headers["Authorization"] == f"Bearer {TOKEN}"
    data = json.loads(req.data)
    assert data["event_id"] == item["event_id"]
    assert data["release_id"] == SHA
    assert data["service"] == "RAMS"
    assert data["source"] == item["source"]
    assert data["status"] == ("open" if kind == "ops_delivery_probe" else "failed")
    assert data["severity"] == item["severity"]
    assert data["details"]["repository"] == REPO
    assert "fixture-private" not in req.data.decode()
    assert TOKEN not in req.data.decode()
    if kind == "deployment_attestation_refused":
        assert data["details"]["expectedCommitMatched"] is False
        assert data["details"]["immutableImageDigestPresent"] is True
        assert data["details"]["deploymentIdPresent"] is True
        assert data["details"]["serviceIdentityConflict"] is False


@pytest.mark.parametrize("mutation", [
    {"service": "MAST"}, {"source": "rams_runtime"}, {"event_id": "arbitrary"},
    {"release_id": "b"*40}, {"severity": "info"}, {"event_type": "other"},
])
def test_wrong_scope_identity_or_release_denied_without_network(monkeypatch, mutation):
    sender = MagicMock()
    monkeypatch.setattr(notify, "_open", sender)
    item = event("deployment_failed")
    item.update(mutation)
    assert not notify.send_event(item)
    sender.assert_not_called()


@pytest.mark.parametrize("case", ["wrong_id", "status", "type", "oversized", "duplicate", "transport"])
def test_unconfirmed_receipt_never_falls_back_or_replays(monkeypatch, case):
    item = event("ci_failed")
    nonce = item["event_id"]
    result = response(nonce)
    if case == "wrong_id":
        result = response("wrong")
    elif case == "status":
        result = response(nonce, status=200)
    elif case == "type":
        result = response(nonce, content_type="text/plain")
    elif case == "oversized":
        result = response(nonce, raw=b"x"*4097)
    elif case == "duplicate":
        result = response(nonce, raw=b'{"ok":true,"accepted":true,"persisted":true,"persisted":false}')
    sender = MagicMock(return_value=result, side_effect=OSError("fixture-private-error") if case == "transport" else None)
    monkeypatch.setattr(notify, "_open", sender)
    assert not notify.send_event(item)
    sender.assert_called_once()
    assert sender.call_args.args[0].full_url == notify._SAGE_URL


def test_missing_dedicated_key_does_not_use_legacy_key(monkeypatch):
    monkeypatch.delenv("OPS_EVENT_GITHUB_TOKEN")
    sender = MagicMock()
    monkeypatch.setattr(notify, "_open", sender)
    assert not notify.send_event(event("ci_failed"))
    sender.assert_not_called()


def test_probe_cli_adds_run_attempt_only_in_selected_mode(monkeypatch):
    legacy = f"ops-delivery-probe:RAMS:{SHA}"
    argv = ["ops_notify", "--service", "RAMS", "--event-type", "ops_delivery_probe",
            "--severity", "info", "--event-id", legacy, "--release-id", SHA, "--title", "probe", "--summary", "probe"]
    monkeypatch.setattr(notify.sys, "argv", argv)
    send = MagicMock(return_value=True)
    monkeypatch.setattr(notify, "send_event", send)
    assert notify.main() == 0
    assert send.call_args.args[0]["event_id"] == f"{legacy}:{RUN}:{ATTEMPT}"
    monkeypatch.setenv("OPS_EVENT_GITHUB_SAGE_ENABLED", "false")
    assert notify.main() == 0
    assert send.call_args.args[0]["event_id"] == legacy


def test_refused_attestation_uses_safe_ram_identity(monkeypatch):
    source = ROOT / "scripts"
    monkeypatch.syspath_prepend(str(source))
    spec = importlib.util.spec_from_file_location("fixture_rams_watch", source / "watch_koyeb_deployment.py")
    watcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(watcher)
    sender = MagicMock(return_value=True)
    monkeypatch.setattr(watcher, "send_event", sender)
    monkeypatch.setenv("SERVICE_DISPLAY_NAME", "RAMS")
    for raw, projected in ((DEPLOYMENT, DEPLOYMENT), ("arbitrary-provider-field", "unknown")):
        assert not watcher._attestation_refused({"id": raw}, SHA, "fixture-service-reference", "fixture-private-reason",
             status="healthy", expected_commit_matched=False, immutable_image_digest_present=True,
             deployment_id_present=True, service_identity_conflict=False)
        item = sender.call_args.args[0]
        assert item["event_id"] == f"koyeb:RAMS:attestation-refused:{projected}:{RUN}"
        payload = notify._sage_payload(item)
        assert payload["details"]["deploymentId"] == projected
        assert "fixture-private" not in json.dumps(payload)
