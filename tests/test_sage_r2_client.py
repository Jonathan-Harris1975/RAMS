"""Runtime selected SAGE transport, no direct fallback and exact precondition."""
from unittest.mock import patch

import httpx
import pytest

from repo_mgmt.config import Settings
from repo_mgmt.r2_client import R2Client, R2Error
from repo_mgmt.sage_r2_client import sage_r2_configured

KEY = "qa-suite/reports/lifecycle/power-gate-v1.json"
TAG = '"' + "a" * 32 + '"'


def cfg(**params):
    return Settings(**{"rams_r2_egress_mode": "sage", "rams_r2_egress_caller_token": "a" * 43, "openrouter_api_key": "fixture", **params})


def test_selected_sage_native_etag_and_no_boto():
    calls = []

    def handle(req):
        calls.append(req)
        op = req.url.params["op"]
        assert req.url.host == "sage.jonathan-harris.online"
        assert req.headers["authorization"] == "Bearer " + "a" * 43
        if op == "get":
            return httpx.Response(200, content=b"{}", headers={"X-Sage-R2-Result": "ok", "ETag": TAG,
                                                          "Content-Type": "application/octet-stream"})
        if op == "cas":
            assert req.headers["if-match"] == TAG
            return httpx.Response(412, headers={"X-Sage-R2-Result": "precondition"})
        return httpx.Response(200, headers={"X-Sage-R2-Result": "ok"})

    real = httpx.Client
    with patch("repo_mgmt.r2_client.boto3.client") as boto, patch(
        "repo_mgmt.sage_r2_client.httpx.Client",
        side_effect=lambda **kwargs: real(transport=httpx.MockTransport(handle), **kwargs),
    ):
        r2 = R2Client(cfg())
        assert r2.verify_bucket()
        assert r2.read_power_gate("audits", KEY) == (b"{}", TAG)
        assert r2.write_power_gate("audits", KEY, b"{}", TAG) is False
        assert r2.put_object_if_absent("audits", KEY, b"{}") is True
        boto.assert_not_called()
    assert [r.url.params["op"] for r in calls] == ["verify", "get", "cas", "create"]


def test_uncertain_failed_write_never_replays_and_foreign_bucket_denied():
    real = httpx.Client
    calls = []

    def handle(req):
        calls.append(req)
        return httpx.Response(412, headers={"X-Sage-R2-Result": "unavailable"})

    with patch("repo_mgmt.r2_client.boto3.client") as boto, patch(
        "repo_mgmt.sage_r2_client.httpx.Client",
        side_effect=lambda **kwargs: real(transport=httpx.MockTransport(handle), **kwargs),
    ):
        r2 = R2Client(cfg())
        with pytest.raises(R2Error):
            r2.put_object_if_absent("audits", KEY, b"{}")
        assert not r2.verify_bucket("other")
        boto.assert_not_called()
        assert len(calls) == 1


def test_wrong_scope_or_shared_identity_denied_without_provider_client():
    assert not sage_r2_configured(cfg(r2_bucket_audits="other"))
    assert not sage_r2_configured(cfg(openrouter_api_key="a" * 43))
    with patch("repo_mgmt.r2_client.boto3.client") as boto:
        with pytest.raises(Exception):
            R2Client(cfg(rms_report_prefix="elsewhere"))
        boto.assert_not_called()
