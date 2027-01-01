from __future__ import annotations

import httpx
import pytest
from pydantic import ValidationError

from repo_mgmt.audit_remediation import AuditRemediation
from repo_mgmt.config import Settings
from repo_mgmt.sage_website_egress import website_release_sha

_TOKEN = "w" * 43
_SHA = "a" * 40
_URL = "https://sage.jonathan-harris.online/v1/egress/rams/website/release"


def settings(**overrides):
    data = {"rams_website_egress_mode": "sage", "rams_website_egress_caller_token": _TOKEN,
            "r2_access_key_id": "test-r2", "r2_secret_access_key": "test-secret",
            "openrouter_api_key": "test-openrouter"}
    data.update(overrides)
    return Settings(_env_file=None, **data)


def client_fixture(monkeypatch, response):
    calls = []
    real_client = httpx.Client

    def handle(request):
        calls.append(request)
        return response

    def client(*args, **kwargs):
        assert kwargs["follow_redirects"] is False
        assert kwargs.get("trust_env") is False
        return real_client(*args, transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    return calls


def test_exact_route_and_receipt_integrate_with_live_revision(monkeypatch):
    calls = client_fixture(monkeypatch, httpx.Response(200, json={"commit_sha": _SHA}))
    cfg = settings()
    rem = AuditRemediation(cfg, None, github=lambda *_: pytest.fail("same SHA requires no GitHub request"))
    assert rem._live_revision("Jonathan-Harris1975/jonathan-harris-website", "website", _SHA, {"a.js"}) == _SHA
    assert len(calls) == 1
    request = calls[0]
    assert str(request.url) == _URL
    assert request.method == "GET" and request.content == b""
    assert request.headers["Authorization"] == "Bearer " + _TOKEN
    assert request.headers["Accept"] == "application/json"
    assert request.headers["Accept-Encoding"] == "identity"
    assert request.headers.get("Cookie") is None
    assert request.headers.get("Proxy-Authorization") is None


@pytest.mark.parametrize("response", [
    httpx.Response(301, headers={"Location": "https://outside.invalid/"}),
    httpx.Response(503, json={"commit_sha": _SHA}),
    httpx.Response(200, json={"commit_sha": "A" * 40}),
    httpx.Response(200, json={"commit_sha": _SHA, "extra": "unexpected"}),
    httpx.Response(200, content=('{"commit_sha":"' + _SHA + '","commit_sha":"' + _SHA + '"}').encode(),
                   headers={"Content-Type": "application/json"}),
    httpx.Response(200, text="x" * 513, headers={"Content-Type": "application/json"}),
    httpx.Response(200, text='{"commit_sha":"' + _SHA + '"}', headers={"Content-Type": "text/plain"}),
    httpx.Response(200, content=b"invalid", headers={"Content-Type": "application/json", "Content-Encoding": "br"}),
])
def test_ambiguous_or_invalid_receipt_never_uses_direct_fallback(monkeypatch, response):
    calls = client_fixture(monkeypatch, response)
    assert website_release_sha(settings()) is None
    assert [str(call.url) for call in calls] == [_URL]


@pytest.mark.parametrize("overrides", [
    {"rams_website_egress_caller_token": ""},
    {"rams_website_egress_caller_token": "{{ secret.RAMS_WEBSITE_EGRESS_CALLER_TOKEN }}"},
    {"rms_api_key": _TOKEN},
    {"ops_alert_sage_token": _TOKEN},
    {"r2_secret_access_key": _TOKEN},
])
def test_missing_or_reused_credential_never_contacts_provider(monkeypatch, overrides):
    monkeypatch.setattr(httpx, "Client", lambda **_: pytest.fail("unexpected provider call"))
    if "rams_website_egress_caller_token" in overrides:
        cfg = settings().model_copy(update=overrides)
    else:
        cfg = settings(**overrides)
    assert website_release_sha(cfg) is None


def test_transport_timeout_does_not_replay_or_fall_back(monkeypatch):
    real_client = httpx.Client
    calls = []

    def handle(request):
        calls.append(str(request.url))
        raise httpx.ReadTimeout("synthetic timeout")

    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))
    assert website_release_sha(settings()) is None
    assert calls == [_URL]


def test_invalid_mode_refuses_and_legacy_selection_is_explicit(monkeypatch):
    with pytest.raises(ValidationError):
        settings(rams_website_egress_mode="malformed")
    real_client = httpx.Client
    calls = []

    def handle(request):
        calls.append(str(request.url))
        assert "Authorization" not in request.headers
        return httpx.Response(200, json={"commit_sha": _SHA, "ignored_legacy_field": 1})

    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw))
    cfg = settings(rams_website_egress_mode="legacy")
    assert website_release_sha(cfg) == _SHA
    assert calls == ["https://jonathan-harris.online/release.json"]


def test_streaming_receipt_budget_without_advertised_length(monkeypatch):
    class Chunked(httpx.SyncByteStream):
        def __iter__(self):
            yield b"x" * 300
            yield b"x" * 300
            pytest.fail("read should stop once byte budget exceeded")

    calls = client_fixture(monkeypatch, httpx.Response(
        200, stream=Chunked(), headers={"Content-Type": "application/json"}
    ))
    assert website_release_sha(settings()) is None
    assert [str(call.url) for call in calls] == [_URL]


@pytest.mark.parametrize("payload", [
    [],
    "commit_sha",
    123,
    None,
    {"other": _SHA},
    {"commit_sha": "A" * 40},
    {"commit_sha": 123},
])
def test_legacy_receipt_rejects_ambiguous_or_invalid_shapes(monkeypatch, payload):
    calls = client_fixture(monkeypatch, httpx.Response(
        200, json=payload, headers={"Content-Type": "application/json"}
    ))
    assert website_release_sha(settings(rams_website_egress_mode="legacy")) is None
    assert [str(call.url) for call in calls] == ["https://jonathan-harris.online/release.json"]


def test_legacy_malformed_json_returns_none(monkeypatch):
    calls = client_fixture(monkeypatch, httpx.Response(
        200, text="not json", headers={"Content-Type": "application/json"}
    ))
    assert website_release_sha(settings(rams_website_egress_mode="legacy")) is None
    assert [str(call.url) for call in calls] == ["https://jonathan-harris.online/release.json"]


def test_legacy_redirect_is_not_followed(monkeypatch):
    calls = client_fixture(monkeypatch, httpx.Response(
        301, headers={"Location": "https://outside.invalid/"}
    ))
    assert website_release_sha(settings(rams_website_egress_mode="legacy")) is None
    assert [str(call.url) for call in calls] == ["https://jonathan-harris.online/release.json"]


def test_legacy_valid_receipt_accepts_additional_fields_and_disconnects_client(monkeypatch):
    calls = client_fixture(monkeypatch, httpx.Response(
        200, json={"commit_sha": _SHA, "ignored_legacy_field": 1}
    ))
    assert website_release_sha(settings(rams_website_egress_mode="legacy")) == _SHA
    assert [str(call.url) for call in calls] == ["https://jonathan-harris.online/release.json"]
