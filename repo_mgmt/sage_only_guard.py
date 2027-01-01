"""Opt-in, fail-closed application-level RAMS SAGE-only activation guard.

This checks configuration and isolates credentials from governed local
validation subprocesses. It does not assert host firewall/network enforcement.
"""
from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from repo_mgmt.config import Settings

_MODES = (
    "rams_r2_egress_mode", "rams_model_egress_mode", "rams_github_egress_mode",
    "rams_git_egress_mode", "rams_website_egress_mode",
)
_CALLERS = (
    "rams_r2_egress_caller_token", "rams_model_egress_caller_token",
    "rams_github_egress_caller_token", "rams_git_read_caller_token",
    "rams_website_egress_caller_token", "ops_alert_sage_token",
)
_DIRECT = (
    "r2_access_key_id", "r2_secret_access_key", "openrouter_api_key",
    "github_token", "rms_github_token", "rms_leanctx_base_url", "rms_leanctx_api_key",
    "rms_context_gateway_base_url", "rms_context_gateway_api_key",
    "ops_alert_webhook_token", "ops_alert_webhook_url",
)
# Explicitly known provider aliases that Settings would otherwise ignore.
# Provider-side complete environment/binding inventory is still an acceptance gate.
_RETIRED_ENV = {name.upper() for name in _DIRECT} | {
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
    "GH_TOKEN", "GITHUB_PAT", "CLOUDFLARE_API_TOKEN", "CF_API_TOKEN",
    "CLOUDFLARE_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "TAVILY_API_KEY",
    "SERPAPI_API_KEY", "OPENROUTER_MANAGEMENT_KEY", "RAMS_RECOVERY_D1_TOKEN",
    "HEADROOM_API_KEY", "HEADROOM_KOMPRESS_ENDPOINT", "HF_TOKEN", "HUGGINGFACE_HUB_TOKEN",
}
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")
_MODELS = {"openai/gpt-5.6-luna": 6144, "openai/gpt-6.1-terra": 4096}
_WEBSITE = "https://github.com/Jonathan-Harris1975/jonathan-harris-website"
_AIMS = "https://github.com/Jonathan-Harris1975/AIMS"
_WEB_VALIDATION = ("python3 scripts/inject_partials.py --validate", "python3 scripts/sync_redirects.py --check",
                   "python3 scripts/check_crawlers.py")
_AIMS_VALIDATION = ("npm test", "npm run build")


def sage_only_errors(cfg: Settings) -> list[str]:
    """Return non-secret reason codes; do not mutate modes or contact a provider."""
    if not getattr(cfg, "rams_sage_only_required", False):
        return []
    errors: list[str] = []
    if any(getattr(cfg, mode, None) != "sage" for mode in _MODES) or not cfg.ops_alert_sage_enabled:
        errors.append("MIXED_EGRESS_MODE")
    if any(str(getattr(cfg, name, "") or "").strip() for name in _DIRECT) or any(
        key.upper() in _RETIRED_ENV and value.strip() for key, value in os.environ.items()
    ):
        errors.append("DIRECT_PROVIDER_CREDENTIAL_OR_PROXY_PRESENT")
    callers = [getattr(cfg, name, "") for name in _CALLERS]
    write = cfg.rams_git_write_caller_token
    if cfg.rms_push_enabled and not cfg.rams_git_creation_enabled:
        errors.append("REQUIRED_GIT_CREATION_DISABLED")
    if not cfg.rms_push_enabled and (cfg.rams_git_creation_enabled or write):
        errors.append("UNNEEDED_GIT_WRITE_IDENTITY")
    if cfg.rams_git_creation_enabled or write:
        callers.append(write)
    inbound = [str(key or "").strip() for key in (cfg.rms_api_key, cfg.rms_power_api_key)]
    if (not all(isinstance(token, str) and _TOKEN.fullmatch(token) for token in callers)
            or len(set(callers)) != len(callers)
            or any(token in inbound for token in callers)
            or not inbound[0] or inbound[0].startswith("{{")
            or (cfg.rms_power_drain_enabled and (not inbound[1] or inbound[1].startswith("{{")))):
        errors.append("MISSING_OR_SHARED_CALLER_IDENTITY")
    if (cfg.r2_bucket_audits != "audits" or cfg.rms_report_prefix != "qa-suite/reports"
            or cfg.rms_website_repo_url not in {_WEBSITE, _WEBSITE + ".git"}
            or cfg.rms_aims_repo_url not in {_AIMS, _AIMS + ".git"}
            or cfg.rms_website_repo_branch != "main" or cfg.rms_aims_repo_branch != "main"
            or cfg.rms_qa_branch_prefix != "rms-qa/" or cfg.rms_github_api_base != "https://api.github.com"
            or not cfg.rms_repo_bootstrap_enabled):
        errors.append("REPOSITORY_OR_STORAGE_SCOPE_DENIED")
    models = (cfg.openrouter_primary_model, cfg.openrouter_secondary_model, cfg.openrouter_triage_model,
              cfg.rms_engineering_council_architect_model, cfg.rms_engineering_council_specialist_model,
              cfg.rms_engineering_council_chair_model)
    role_caps = ((cfg.openrouter_primary_model, cfg.rms_primary_max_tokens),
                 (cfg.openrouter_secondary_model, cfg.rms_secondary_max_tokens),
                 (cfg.openrouter_triage_model, cfg.rms_triage_max_tokens))
    if (cfg.rms_openrouter_data_collection != "deny" or cfg.rms_openrouter_log_prompts
            or any(model not in _MODELS for model in models)
            or any(tokens > _MODELS.get(model, 0) for model, tokens in role_caps)
            or cfg.rms_headroom_kompress_model != "disabled"):
        errors.append("MODEL_OR_PRIVACY_SCOPE_DENIED")
    if (not cfg.rms_single_worker_mode or cfg.rms_deployment_instance_count != 1
            or not cfg.rms_validate_after_each_task or not cfg.rms_revert_on_validation_failure
            or tuple(cfg.validation_commands_for("website")) != _WEB_VALIDATION
            or tuple(cfg.validation_commands_for("content")) != _AIMS_VALIDATION):
        errors.append("VALIDATION_OR_EXECUTION_SCOPE_DENIED")
    return errors


def sage_only_subprocess_env() -> dict[str, str]:
    """Local validation gets no caller/provider/inbound credentials or proxy.

    Offline tool preferences are defense in depth, not a sandbox or firewall.
    A governed program can still initiate a socket unless the host enforces it.
    """
    env = {name: value for name, value in os.environ.items()
           if name in {"PATH", "LANG", "LC_ALL", "TZ", "TMPDIR", "SYSTEMROOT"}}
    env.update({
        "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false", "GIT_NO_LAZY_FETCH": "1",
        "PIP_NO_INDEX": "1", "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
        "npm_config_offline": "true", "npm_config_audit": "false", "npm_config_fund": "false",
    })
    pairs = (("protocol.allow", "never"), ("credential.helper", ""), ("core.hooksPath", "/dev/null"),
             ("core.fsmonitor", "false"), ("http.proxy", ""), ("submodule.recurse", "false"))
    env["GIT_CONFIG_COUNT"] = str(len(pairs))
    for index, (key, value) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env
