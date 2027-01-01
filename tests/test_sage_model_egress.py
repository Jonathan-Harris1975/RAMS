from unittest.mock import patch
import httpx
import pytest

from repo_mgmt.config import Settings
from repo_mgmt.model_router import ModelError, ModelRouter
from repo_mgmt.sage_model_egress import sage_model_configured


def settings(**extra):
    return Settings(**{"rams_model_egress_mode": "sage", "rams_model_egress_caller_token": "a"*43,
                       "openrouter_api_key": "", "openrouter_primary_model": "openai/gpt-5.6-luna",
                       "openrouter_secondary_model": "openai/gpt-6.1-terra",
                       "openrouter_triage_model": "openai/gpt-5.6-luna",
                       "rams_r2_egress_mode": "sage", "rams_r2_egress_caller_token": "b"*43, "rms_leanctx_base_url": "https://external.invalid",
                       "rms_context_gateway_base_url": "https://other.invalid",
                       "rms_openrouter_scheduled_flex_enabled": False, **extra})


def result(request):
    assert request.url.host == "sage.jonathan-harris.online"
    assert request.headers["authorization"] == "Bearer " + "a"*43
    return httpx.Response(200, headers={"x-sage-model-result": "ok"}, json={
        "model": "openai/gpt-5.6-luna", "choices": [{"message": {"content": "ok"}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "cost": 0.0},
    })


def test_sync_uses_only_sage_no_direct_external_proxy():
    router = ModelRouter(settings())
    real = httpx.Client
    with patch("repo_mgmt.model_router.httpx.Client", side_effect=lambda **kwargs: real(
        transport=httpx.MockTransport(result), **kwargs)):
        assert router.complete("synthetic") == "ok"
    router.close()


@pytest.mark.asyncio
async def test_async_uses_same_route_and_no_retry_on_uncertain():
    router = ModelRouter(settings(rms_openrouter_max_retries=2, rms_openrouter_scheduled_flex_enabled=True))
    real = httpx.AsyncClient
    calls = []
    def uncertain(request):
        calls.append(request)
        assert request.url.host == "sage.jonathan-harris.online"
        return httpx.Response(503, headers={"x-sage-model-result": "denied"})
    with patch("repo_mgmt.model_router.httpx.AsyncClient", side_effect=lambda **kwargs: real(
        transport=httpx.MockTransport(uncertain), **kwargs)):
        with pytest.raises(ModelError):
            await router.complete_async("synthetic")
    assert len(calls) == 1
    await router.aclose()


def test_unapproved_model_and_secret_reuse_denied():
    assert not sage_model_configured(settings(openrouter_primary_model="other/model"))
    base = settings()
    assert not sage_model_configured(base.model_copy(update={"openrouter_api_key": "a" * 43}))
    assert not sage_model_configured(base.model_copy(update={"openrouter_api_key": "different-key"}))
    assert not sage_model_configured(settings(rms_leanctx_api_key="different-key"))
    with pytest.raises(ModelError):
        ModelRouter(settings(openrouter_primary_model="other/model"))
