"""Synthetic final activation guard: application-only, never a firewall claim."""
from unittest.mock import patch
import pytest

from repo_mgmt.config import ConfigurationError, Settings
from repo_mgmt.headroom_optimizer import HeadroomOptimizer
from repo_mgmt.model_router import ModelRouter
from repo_mgmt.sage_only_guard import _RETIRED_ENV, sage_only_errors, sage_only_subprocess_env
from repo_mgmt.validation_runner import run_commands


def strict(monkeypatch, **extra):
    # Production strict mode rejects even stale env aliases ignored by Settings.
    for key in _RETIRED_ENV:
        monkeypatch.delenv(key, raising=False)
    params = {
        "rams_sage_only_required": True,
        "rams_r2_egress_mode": "sage", "rams_r2_egress_caller_token": "a" * 43,
        "rams_model_egress_mode": "sage", "rams_model_egress_caller_token": "b" * 43,
        "rams_github_egress_mode": "sage", "rams_github_egress_caller_token": "c" * 43,
        "rams_git_egress_mode": "sage", "rams_git_read_caller_token": "d" * 43,
        "rams_website_egress_mode": "sage", "rams_website_egress_caller_token": "e" * 43,
        "ops_alert_sage_enabled": True, "ops_alert_sage_token": "f" * 43,
        "rms_api_key": "inbound-fixture", "rms_power_api_key": "power-fixture",
        "rms_repo_bootstrap_enabled": True,
        "rms_website_repo_url": "https://github.com/Jonathan-Harris1975/jonathan-harris-website",
        "rms_aims_repo_url": "https://github.com/Jonathan-Harris1975/AIMS",
        "r2_access_key_id": "", "r2_secret_access_key": "", "openrouter_api_key": "",
        "rms_github_token": None, "github_token": None,
        # CI intentionally exports inexpensive legacy model aliases. Strict
        # fixtures must explicitly select the two approved SAGE models.
        "openrouter_primary_model": "openai/gpt-5.6-luna",
        "openrouter_secondary_model": "openai/gpt-6.1-terra",
        "openrouter_triage_model": "openai/gpt-5.6-luna",
    }
    params.update(extra)
    return Settings(**params)


def test_strict_guard_exact_config_no_push_preserved(monkeypatch):
    cfg = strict(monkeypatch)
    assert sage_only_errors(cfg) == []
    assert cfg.rms_push_enabled is False
    assert cfg.rams_git_creation_enabled is False


@pytest.mark.parametrize(("delta","reason"), [
    ({"rams_website_egress_mode": "legacy"}, "MIXED_EGRESS_MODE"),
    ({"ops_alert_sage_enabled": False}, "MIXED_EGRESS_MODE"),
    ({"r2_access_key_id": "retired"}, "DIRECT_PROVIDER_CREDENTIAL_OR_PROXY_PRESENT"),
    ({"ops_alert_webhook_token": "retired"}, "DIRECT_PROVIDER_CREDENTIAL_OR_PROXY_PRESENT"),
    ({"rms_leanctx_base_url": "https://retired.invalid"}, "DIRECT_PROVIDER_CREDENTIAL_OR_PROXY_PRESENT"),
    ({"rams_git_read_caller_token": "a" * 43}, "MISSING_OR_SHARED_CALLER_IDENTITY"),
    ({"rms_power_drain_enabled": True, "rms_power_api_key": "{{ secret.legacy }}"}, "MISSING_OR_SHARED_CALLER_IDENTITY"),
    ({"rams_git_creation_enabled": True, "rams_git_write_caller_token": "g"*43}, "UNNEEDED_GIT_WRITE_IDENTITY"),
    ({"rms_website_repo_url": "https://github.com/other/website"}, "REPOSITORY_OR_STORAGE_SCOPE_DENIED"),
    ({"rms_primary_max_tokens": 8192}, "MODEL_OR_PRIVACY_SCOPE_DENIED"),
    ({"openrouter_primary_model": "qwen/qwen3.7-plus"}, "MODEL_OR_PRIVACY_SCOPE_DENIED"),
    ({"rms_headroom_kompress_model": "downloadable"}, "MODEL_OR_PRIVACY_SCOPE_DENIED"),
    ({"rms_aims_validation_commands": "curl https://external.invalid"}, "VALIDATION_OR_EXECUTION_SCOPE_DENIED"),
])
def test_strict_guard_denies_partial_or_legacy_configuration(monkeypatch, delta, reason):
    with pytest.raises(ConfigurationError, match=reason):
        strict(monkeypatch, **delta)


def test_guard_rejects_unknown_legacy_provider_alias(monkeypatch):
    cfg = strict(monkeypatch)
    monkeypatch.setenv("RAMS_RECOVERY_D1_TOKEN", "fixture")
    assert "DIRECT_PROVIDER_CREDENTIAL_OR_PROXY_PRESENT" in sage_only_errors(cfg)


def test_push_requires_git_creation_and_write_identity(monkeypatch):
    with pytest.raises(ConfigurationError, match="RAMS_GIT_WRITE_CALLER_TOKEN"):
        strict(monkeypatch, rms_push_enabled=True)
    cfg = strict(monkeypatch, rms_push_enabled=True, rams_git_creation_enabled=True,
                 rams_git_write_caller_token="g" * 43)
    assert cfg.rams_git_creation_enabled is True


def test_strict_guard_still_flags_push_without_git_creation_when_config_bypassed(monkeypatch):
    cfg = strict(monkeypatch).model_copy(update={"rms_push_enabled": True,
                                                "rams_git_creation_enabled": False})
    assert "REQUIRED_GIT_CREATION_DISABLED" in sage_only_errors(cfg)


def test_strict_guard_still_flags_direct_github_token_when_config_bypassed(monkeypatch):
    cfg = strict(monkeypatch).model_copy(update={"rms_github_token": "retired"})
    assert "DIRECT_PROVIDER_CREDENTIAL_OR_PROXY_PRESENT" in sage_only_errors(cfg)


def test_local_validation_child_never_inherits_runtime_secrets(monkeypatch, tmp_path):
    monkeypatch.setenv("RAMS_R2_EGRESS_CALLER_TOKEN", "fixture")
    monkeypatch.setenv("RMS_API_KEY", "fixture")
    monkeypatch.setenv("HTTPS_PROXY", "https://proxy.invalid")
    monkeypatch.setenv("OPENROUTER_API_KEY", "fixture")
    env = sage_only_subprocess_env()
    assert all(key not in env for key in ("RAMS_R2_EGRESS_CALLER_TOKEN", "RMS_API_KEY", "HTTPS_PROXY", "OPENROUTER_API_KEY"))
    assert env["npm_config_offline"] == "true"
    result = run_commands(
        ['python -c "import os; print(any(k in os.environ for k in (\'RAMS_R2_EGRESS_CALLER_TOKEN\', \'RMS_API_KEY\', \'HTTPS_PROXY\', \'OPENROUTER_API_KEY\'))) "'],
        cwd=tmp_path, sage_only=True,
    )
    assert result.passed and "False" in result.output_tail


def test_strict_no_optional_headroom_import_preserves_local_model_routes(monkeypatch):
    cfg = strict(monkeypatch)
    messages = [{"role": "user", "content": "synthetic"}]
    with patch("repo_mgmt.headroom_optimizer.import_module") as import_module:
        result = HeadroomOptimizer(cfg).optimise(messages, model="openai/gpt-5.6-luna")
        assert result.messages == messages
        assert result.skipped_reason == "sage_only_unverified_dependency"
        import_module.assert_not_called()
    router = ModelRouter(cfg)
    headers, payload = router._request_parts("openai/gpt-5.6-luna", "synthetic", "", 128, False, 0)
    attempts = list(router._context_attempts(headers, payload, model="openai/gpt-5.6-luna", exact_context=False))
    assert [name for name, *_ in attempts] == ["deterministic", "direct"]
    assert all(url == "https://sage.jonathan-harris.online/v1/egress/rams/openrouter/chat/completions"
               for _, url, _, _ in attempts)
