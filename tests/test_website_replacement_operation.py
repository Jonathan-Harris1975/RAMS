"""Fixed runtime operation boundaries and uncertain-response reconciliation."""
from __future__ import annotations

import copy
import json

import httpx
import pytest

from repo_mgmt import website_replacement_operation as operation

RUNTIME_SHA = "a" * 40
INSTANCE = "11111111-1111-1111-1111-111111111111"
REGIONAL = "22222222-2222-2222-2222-222222222222"
SERVICE = "33333333-3333-3333-3333-333333333333"
ARGS = (RUNTIME_SHA, INSTANCE, REGIONAL, SERVICE)
ENV = {"KOYEB_GIT_SHA": RUNTIME_SHA, "KOYEB_INSTANCE_ID": INSTANCE,
       "KOYEB_REGIONAL_DEPLOYMENT_ID": REGIONAL, "KOYEB_SERVICE_ID": SERVICE,
       "RMS_API_KEY": "resident-test-key", "RMS_PORT": "8000"}


def original_state():
    return {"schemaVersion": "audit-remediation-run/v1", "runId": operation.RUN_ID,
            "pipeline": "website", "repository": operation.REPOSITORY, "status": "attention_required",
            "manualReview": [{"id": f"unresolved-{index}"} for index in range(152)], "futureGuidance": [{"id": "future"}],
            "batches": [{"id": operation.PROPOSAL["batchId"], "status": "awaiting_merge",
                         "pullRequest": {"number": 222, "headSha": operation.ORIGINAL_HEAD}}]}


def verified_state():
    state = original_state()
    state["batches"][0].update({"status": "verified", "resolutionBasis": "verified_replacement", "mergeSha": operation.MERGE_SHA,
        "replacementReceipt": {**copy.deepcopy(operation.PROPOSAL), "schemaVersion": "audit-remediation-replacement/v1",
            "originalPullRequest": {"number": 222, "headSha": operation.ORIGINAL_HEAD, "state": "closed", "merged": False},
            "replacementPullRequest": {"number": 226, "headSha": operation.PROPOSAL["replacementHeadSha"], "mergeSha": operation.MERGE_SHA},
            "deployedSha": "b" * 40, "verification": {"deployedSha": "b" * 40, "productionCheck": "Website deployed integration",
                                                     "regressionTestPath": "tests/original-finding.spec.js"}}})
    return state


def test_default_none_does_not_read_credentials_or_send_requests():
    def forbidden(_):
        raise AssertionError("no runtime request is authorised")
    assert operation.run_operation("none", env={}, transport=httpx.MockTransport(forbidden)) == {
        "ok": True, "outcome": "not-requested"}


@pytest.mark.parametrize("name", ["KOYEB_GIT_SHA", "KOYEB_INSTANCE_ID", "KOYEB_REGIONAL_DEPLOYMENT_ID", "KOYEB_SERVICE_ID"])
@pytest.mark.parametrize("value", ["", "unexpected"])
def test_runtime_identity_must_match_before_any_api_request(name, value):
    def forbidden(_):
        raise AssertionError("mismatched runtime must not call the API")
    with pytest.raises(operation.OperationHeld, match="runtime-binding-mismatch"):
        operation.run_operation("verify", *ARGS, env={**ENV, name: value}, transport=httpx.MockTransport(forbidden))


def test_verify_sends_only_fixed_loopback_proposal_and_preserves_152_holds():
    requests = []
    def respond(request):
        requests.append(request)
        assert request.url.host == "127.0.0.1" and request.url.port == 8000
        assert request.headers["Authorization"] == "Bearer resident-test-key"
        if request.method == "POST":
            assert request.url.path == f"/remediation/website/{operation.RUN_ID}/replacement"
            assert json.loads(request.content) == operation.PROPOSAL
            return httpx.Response(200, json=verified_state())
        return httpx.Response(200, json=original_state())
    result = operation.run_operation("verify", *ARGS, env=ENV, transport=httpx.MockTransport(respond))
    assert [request.method for request in requests] == ["GET", "POST"]
    assert result["ok"] and result["replacementVerified"] and result["originalMerged"] is False
    assert result["unresolvedManualReview"] == 152 and result["auditComplete"] is False
    assert result["auditStatus"] == "attention_required" and "resident-test-key" not in json.dumps(result)


@pytest.mark.parametrize("action", ["inspect", "verify"])
def test_recorded_receipt_is_inspected_without_another_post(action):
    methods = []
    def respond(request):
        methods.append(request.method)
        return httpx.Response(200, json=verified_state())
    result = operation.run_operation(action, *ARGS, env=ENV, transport=httpx.MockTransport(respond))
    assert methods == ["GET"] and result["replacementVerified"] is True


@pytest.mark.parametrize("receipt_exists", [True, False])
def test_lost_write_response_is_read_once_without_duplicate_post(receipt_exists):
    methods = []
    def respond(request):
        methods.append(request.method)
        if request.method == "POST":
            raise httpx.ReadTimeout("private token/upstream must not appear", request=request)
        return httpx.Response(200, json=verified_state() if len(methods) == 3 and receipt_exists else original_state())
    result = operation.run_operation("verify", *ARGS, env=ENV, transport=httpx.MockTransport(respond))
    assert methods == ["GET", "POST", "GET"]
    assert result["ok"] is receipt_exists
    assert result["outcome"] == ("replacement-verified-audit-still-held" if receipt_exists else "verification-uncertain-inspect-only")


def test_redirect_never_receives_resident_bearer_key():
    requests = []
    def redirect(request):
        requests.append(request)
        return httpx.Response(302, headers={"Location": "https://unrelated.example/private"})
    with pytest.raises(operation.OperationHeld, match="authenticated-api-evidence-unavailable"):
        operation.run_operation("verify", *ARGS, env=ENV, transport=httpx.MockTransport(redirect))
    assert len(requests) == 1 and requests[0].url.host == "127.0.0.1"


@pytest.mark.parametrize("mutation", ["original", "replacement", "complete", "manual-row", "future-guidance"])
def test_response_cannot_relabel_history_or_silently_resolve_other_rows(mutation):
    result = verified_state()
    if mutation == "original":
        result["batches"][0]["replacementReceipt"]["originalPullRequest"]["merged"] = True
    if mutation == "replacement":
        result["batches"][0]["replacementReceipt"]["replacementPr"] = 227
    if mutation == "complete":
        result["status"] = "completed"
    if mutation == "manual-row":
        result["manualReview"][0] = {"id": "silently-replaced"}
    if mutation == "future-guidance":
        result["futureGuidance"] = []
    def respond(request):
        return httpx.Response(200, json=result if request.method == "POST" else original_state())
    with pytest.raises(operation.OperationHeld):
        operation.run_operation("verify", *ARGS, env=ENV, transport=httpx.MockTransport(respond))


@pytest.mark.parametrize("error_type", [RuntimeError, operation.OperationHeld])
def test_cli_never_logs_raw_external_exception(monkeypatch, capsys, error_type):
    def unavailable(*_):
        raise error_type("private upstream url; Bearer resident-test-key")
    monkeypatch.setattr(operation, "run_operation", unavailable)
    assert operation.main(["verify", *ARGS]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["reason"] == "operation-evidence-unavailable"
    assert "resident-test-key" not in json.dumps(result)
