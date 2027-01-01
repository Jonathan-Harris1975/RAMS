"""
Configuration module for the Repo Management Suite.

Loads all settings from environment variables (or a .env file) via
pydantic-settings. Required operational values are validated with a structured
ConfigurationError rather than raw KeyError-style failures. Boolean safety gates
are deliberately fail-closed: absent, empty, or malformed values resolve to the
safe value and keep metadata showing that live mode was not explicitly enabled.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import Field, PrivateAttr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


PipelineId = Literal["website", "seo-aeo-geo", "mobile-ux", "on-brand", "content"]


class ConfigurationError(Exception):
    """Raised when one or more required configuration fields are missing or invalid."""


_TRUE_VALUES = frozenset({"true", "1", "yes", "y", "on"})
_FALSE_VALUES = frozenset({"false", "0", "no", "n", "off"})
_DEFAULT_REPO_BASE_DIR = str(Path(tempfile.gettempdir()) / "rams-repos")
_DEFAULT_REPORT_DIR = str(Path(tempfile.gettempdir()) / "rams-reports")



def _is_unresolved_secret_reference(value: object) -> bool:
    """Return True when a runtime value is still a Koyeb secret placeholder."""
    if not isinstance(value, str):
        return False
    return re.fullmatch(
        r"\{\{\s*secret\.[^}]+\}\}", value.strip(), flags=re.IGNORECASE
    ) is not None


def _configured_value(value: object) -> str:
    """Return a stripped config value, hiding unresolved secret placeholders."""
    if _is_unresolved_secret_reference(value):
        return ""
    return str(value or "").strip()

def _env_get_case_insensitive(name: str) -> str | None:
    """Return an environment value using case-insensitive lookup."""
    if name in os.environ:
        return os.environ[name]
    lowered = name.lower()
    for key, value in os.environ.items():
        if key.lower() == lowered:
            return value
    return None


def _parse_bool(value: object, *, safe_default: bool) -> tuple[bool, bool]:
    """Parse a boolean-ish value and report whether parsing was explicit."""
    if isinstance(value, bool):
        return value, True
    if isinstance(value, str):
        stripped = value.strip().lower()
        if stripped in _TRUE_VALUES:
            return True, True
        if stripped in _FALSE_VALUES:
            return False, True
    return safe_default, False


class Settings(BaseSettings):
    """All RMS runtime settings loaded from environment / .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── Cloudflare R2 ──────────────────────────────────────────────────────
    r2_endpoint: str = "https://3fb60a7136e950a7ec74959b45e4635e.r2.cloudflarestorage.com"
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    rams_sage_only_required: bool = False
    rams_r2_egress_mode: Literal["legacy", "sage"] = "legacy"
    rams_r2_egress_caller_token: str = Field(default="", repr=False)
    r2_region: str = "auto"
    r2_bucket_audits: str = "audits"
    r2_public_base_url_audits: str = "https://pub-f6b6cfd7d07e46f695d08e4a8dc3bd6b.r2.dev"
    # ── OpenRouter ─────────────────────────────────────────────────────────
    openrouter_api_base: str = "https://openrouter.ai/api/v1"
    openrouter_api_key: str = ""
    rams_model_egress_mode: Literal["legacy", "sage"] = "legacy"
    rams_model_egress_caller_token: str = Field(default="", repr=False)
    openrouter_primary_model: str = "openai/gpt-5.6-luna"
    openrouter_secondary_model: str = "openai/gpt-6.1-terra"
    openrouter_triage_model: str = "openai/gpt-5.6-luna"
    openrouter_http_referer: str = "https://jonathan-harris.online"
    openrouter_app_name: str = "RAMS"
    openrouter_model_migration_enabled: bool = True
    openrouter_secondary_model_test_override: str = ""
    rms_engineering_council_architect_model_test_override: str = ""
    rms_engineering_council_specialist_model_test_override: str = ""
    rms_engineering_council_chair_model_test_override: str = ""
    rms_openrouter_scheduled_flex_enabled: bool = True
    rms_openrouter_flex_timeout_seconds: float = Field(default=240.0, ge=30.0, le=600.0)

    # eMicro-safe OpenRouter transport and generation controls.
    rms_openrouter_connect_timeout_seconds: float = Field(default=5.0, ge=1.0, le=30.0)
    rms_openrouter_read_timeout_seconds: float = Field(default=90.0, ge=10.0, le=300.0)
    rms_openrouter_write_timeout_seconds: float = Field(default=30.0, ge=5.0, le=120.0)
    rms_openrouter_pool_timeout_seconds: float = Field(default=5.0, ge=1.0, le=30.0)
    rms_openrouter_max_connections: int = Field(default=2, ge=1, le=4)
    rms_openrouter_max_keepalive_connections: int = Field(default=1, ge=0, le=2)
    rms_openrouter_keepalive_expiry_seconds: float = Field(
        default=30.0, ge=5.0, le=120.0
    )
    rms_openrouter_max_retries: int = Field(default=0, ge=0, le=2)
    rms_openrouter_retry_base_seconds: float = Field(default=1.0, ge=0.1, le=10.0)
    rms_openrouter_retry_max_seconds: float = Field(default=8.0, ge=1.0, le=60.0)
    rms_openrouter_provider_sort: Literal["price", "throughput", "latency"] = "price"
    rms_openrouter_allow_fallbacks: bool = True
    rms_openrouter_data_collection: Literal["allow", "deny"] = "deny"
    rms_primary_max_tokens: int = Field(default=6144, ge=512, le=8192)
    rms_secondary_max_tokens: int = Field(default=3072, ge=512, le=8192)
    rms_triage_max_tokens: int = Field(default=128, ge=32, le=512)
    rms_primary_temperature: float = Field(default=0.0, ge=0.0, le=1.0)
    rms_triage_temperature: float = Field(default=0.0, ge=0.0, le=1.0)
    rms_top_p: float = Field(default=0.9, ge=0.1, le=1.0)
    rms_openrouter_log_usage: bool = True
    rms_openrouter_log_cost: bool = True
    rms_openrouter_log_prompts: bool = False
    # Populated from the persisted HIVE governance decision. Keys are RAMS model
    # role environment names and values are the corresponding approval IDs.
    rms_model_governance_premium_approvals: dict[str, str] = Field(
        default_factory=dict
    )
    rms_model_governance_premium_approval_expiries: dict[str, str] = Field(
        default_factory=dict
    )
    rms_model_governance_premium_roles: set[str] = Field(default_factory=set)
    rms_model_governance_premium_models: set[str] = Field(default_factory=set)

    # Headroom inline context optimisation.  RAMS intentionally uses the core
    # library instead of a second proxy process so the Koyeb eMicro footprint
    # stays bounded.  The ML Kompress model is disabled by default; structured
    # JSON compression remains available without a runtime model download.
    rms_headroom_enabled: bool = True
    rms_headroom_target_ratio: float = Field(default=0.7, ge=0.5, le=0.95)
    rms_headroom_protect_recent: int = Field(default=1, ge=0, le=20)
    rms_headroom_min_tokens_to_compress: int = Field(default=250, ge=64, le=4096)
    rms_headroom_max_input_chars: int = Field(default=262_144, ge=16_384, le=1_048_576)
    rms_headroom_kompress_model: str = "disabled"
    rms_headroom_log_savings: bool = True

    # ── Context resilience / compression routing ──────────────────────────
    # RAMS is a coding-focused service, so LeanCTX is the preferred route when
    # configured. External proxy URLs are intentionally blank by default; an
    # unavailable/unconfigured proxy is skipped without blocking OpenRouter.
    rms_context_primary_provider: Literal[
        "leanctx", "context_gateway", "headroom", "openrouter", "deterministic", "direct"
    ] = "leanctx"
    rms_context_fallback_providers: str = (
        "context_gateway,headroom,openrouter,deterministic,direct"
    )
    rms_leanctx_base_url: str = ""
    rms_leanctx_api_key: str = ""
    rms_context_gateway_base_url: str = ""
    rms_context_gateway_api_key: str = ""
    rms_context_local_max_chars: int = Field(default=120_000, ge=8_192, le=1_048_576)

    # ── Target repo paths ──────────────────────────────────────────────────
    # Current architecture:
    #   website     -> website repo (unified Digital Growth + SEO/AEO/GEO + Mobile UX report)
    #   seo-aeo-geo -> website repo (legacy compatibility)
    #   mobile-ux   -> website repo (legacy compatibility)
    #   on-brand    -> AIMS / AI-management-suite repo
    rms_website_repo_path: str = str(Path(_DEFAULT_REPO_BASE_DIR) / "website")
    rms_aims_repo_path: str = str(Path(_DEFAULT_REPO_BASE_DIR) / "aims")
    rms_seo_repo_path: str = ""  # legacy alias; no longer used for SEO routing

    # ── Optimisation Subsystem (deterministic self-adjusting QA for AIMS) ──
    # Thresholds, tiers, and category ceilings are NEVER hard-coded here;
    # they live in the externally configured policy file loaded by
    # repo_mgmt.optimisation.policy.load_policy(). This flag is a global,
    # fail-closed kill switch: even if a category is enabled in the policy
    # file, the optimisation engine's auto_configure/patch_candidate
    # routing does nothing unless this is explicitly true.
    rms_optimisation_enabled: bool = False
    rms_optimisation_policy_path: str = ""
    rms_optimisation_state_dir: str = "data/optimisation_history"
    rms_optimisation_rollback_dir: str = "data/optimisation_rollback"

    # ── Optional Koyeb/runtime repo bootstrap ──────────────────────────────
    rms_repo_bootstrap_enabled: bool = False
    rms_repo_base_dir: str = _DEFAULT_REPO_BASE_DIR
    rms_website_repo_url: str = ""
    rms_website_repo_branch: str = "main"
    rms_aims_repo_url: str = ""
    rms_aims_repo_branch: str = "main"
    github_token: str | None = None
    rms_github_token: str | None = None
    rams_git_egress_mode: Literal["legacy", "sage"] = "legacy"
    rams_git_read_caller_token: str = Field(default="", repr=False)
    rams_git_write_caller_token: str = Field(default="", repr=False)
    rams_git_creation_enabled: bool = False
    rms_github_api_base: str = "https://api.github.com"
    rams_github_egress_mode: Literal["legacy", "sage"] = "legacy"
    rams_github_egress_caller_token: str = Field(default="", repr=False)
    rms_github_api_timeout_seconds: float = Field(default=20.0, ge=3.0, le=60.0)
    rms_github_api_max_retries: int = Field(default=2, ge=0, le=4)

    # ── Per-target validation commands (split on " && ") ──────────────────
    rms_aims_validation_commands: str = "npm test && npm run build"
    rms_seo_validation_commands: str = "npm test && npm run build"  # legacy alias
    rms_website_validation_commands: str = (
        "python3 scripts/inject_partials.py --validate"
        " && python3 scripts/sync_redirects.py --check"
        " && python3 scripts/check_crawlers.py"
    )

    # ── API authentication ────────────────────────────────────────────────
    # Environment defaults to production so authentication/documentation fail closed.
    rms_environment: Literal["production", "development", "test"] = "production"
    # Rebuild/write endpoints require RMS_API_KEY unless a loopback development
    # request explicitly opts out with RMS_ALLOW_UNAUTHENTICATED_DEV=true.
    rms_api_key: str | None = Field(default=None)
    rms_allow_unauthenticated_dev: bool = False

    # ── Behaviour defaults ─────────────────────────────────────────────────
    rms_dry_run: bool = True  # SAFE DEFAULT — never omit
    rms_live_write_enabled: bool = False
    rms_max_issues_per_run: int = Field(default=1, ge=1, le=5)
    # Unified website pipeline: 0 means process every eligible confirmed code_fix
    # in the final council ledger. Other lanes retain the bounded global cap.
    rms_website_max_issues_per_run: int = Field(default=5, ge=1, le=5)
    rms_max_concurrent_pipelines: int = Field(default=1, ge=1, le=1)

    # Progressive patch self-improvement runs before any engineering council.
    # The role ladder is fixed in code as triage -> secondary -> primary -> architect;
    # model IDs remain governed by the existing HIVE role assignments.
    rms_self_improvement_enabled: bool = True
    rms_self_improvement_max_loops: int = Field(default=3, ge=1, le=4)
    rms_self_improvement_confidence: int = Field(default=85, ge=0, le=100)

    # Autonomous engineering council / micro-surgery guardrails.
    rms_engineering_council_enabled: bool = True
    rms_engineering_council_architect_model: str = "openai/gpt-6.1-terra"
    rms_engineering_council_specialist_model: str = "openai/gpt-5.6-luna"
    rms_engineering_council_chair_model: str = "openai/gpt-6.1-terra"
    rms_engineering_council_expert_enabled: bool = False
    rms_engineering_council_expert_justification_id: str = ""
    rms_engineering_council_review_confidence: int = Field(default=85, ge=0, le=100)
    rms_engineering_council_chair_confidence: int = Field(default=85, ge=0, le=100)
    rms_engineering_council_near_threshold_tolerance_percent: int = Field(default=5, ge=0, le=5)
    rms_engineering_council_max_runs: int = Field(default=2, ge=1, le=2)
    rms_autonomous_max_files: int = Field(default=3, ge=1, le=5)
    rms_autonomous_max_changes: int = Field(default=6, ge=1, le=10)
    rms_autonomous_max_replace_chars: int = Field(default=8000, ge=1000, le=18000)
    rms_autonomous_allow_dependency_changes: bool = False
    rms_autonomous_allow_config_changes: bool = False

    # eMicro resource ceilings. These bound RAM, disk, subprocess output and
    # evidence sent to model providers without weakening live-write gates.
    rms_max_audit_artefacts: int = Field(default=8, ge=1, le=20)
    rms_max_audit_object_bytes: int = Field(default=1_048_576, ge=65_536, le=8_388_608)
    rms_max_audit_total_bytes: int = Field(default=4_194_304, ge=262_144, le=33_554_432)
    rms_max_context_files: int = Field(default=8, ge=1, le=40)
    rms_max_context_file_bytes: int = Field(default=131_072, ge=8_192, le=1_048_576)
    rms_max_context_total_bytes: int = Field(default=524_288, ge=65_536, le=4_194_304)
    rms_max_indexed_files: int = Field(default=20_000, ge=100, le=100_000)
    rms_validation_timeout_seconds: int = Field(default=240, ge=10, le=900)
    rms_validation_output_max_lines: int = Field(default=120, ge=20, le=1000)
    rms_validation_output_max_bytes: int = Field(
        default=131_072, ge=8_192, le=1_048_576
    )
    rms_git_timeout_seconds: int = Field(default=120, ge=10, le=600)
    rms_git_output_max_bytes: int = Field(default=65_536, ge=8_192, le=1_048_576)
    rms_git_clone_depth: int = Field(default=1, ge=1, le=5)
    rms_temp_cleanup_enabled: bool = True
    rms_temp_max_age_hours: int = Field(default=24, ge=1, le=168)
    rms_min_free_disk_mb: int = Field(default=256, ge=64, le=1024)
    rms_shutdown_grace_seconds: int = Field(default=25, ge=5, le=29)
    rms_readiness_cache_seconds: int = Field(default=60, ge=10, le=1800)
    rms_idempotency_cache_size: int = Field(default=128, ge=16, le=1024)
    rms_busy_retry_after_seconds: int = Field(default=60, ge=5, le=900)
    rms_report_max_bytes: int = Field(default=4_194_304, ge=262_144, le=16_777_216)

    # Professional operations: recurring storage verification, retention metadata,
    # release evidence and central HIVE operational alerts.
    rms_r2_verify_interval_seconds: int = Field(default=900, ge=60, le=86_400)
    rms_report_retention_days: int = Field(default=180, ge=7, le=3650)
    rms_release_id: str = ""
    ops_alert_webhook_url: str = ""
    ops_alert_webhook_token: str = ""
    ops_alert_sage_enabled: bool = False
    ops_alert_sage_token: str = Field(default="", repr=False)
    # Selected SAGE egress never falls back to the former direct provider.
    rams_website_egress_mode: Literal["legacy", "sage"] = "legacy"
    rams_website_egress_caller_token: str = Field(default="", repr=False)
    ops_alert_timeout_seconds: float = Field(default=8.0, ge=1.0, le=30.0)

    rms_report_prefix: str = "qa-suite/reports"
    rms_report_dir: str = _DEFAULT_REPORT_DIR
    rms_qa_branch_prefix: str = "rms-qa/"
    rms_push_enabled: bool = False
    rms_create_pr: bool = False
    rms_validate_after_each_task: bool = True
    rms_revert_on_validation_failure: bool = True

    # ── Deployment guard ───────────────────────────────────────────────────
    rms_single_worker_mode: bool = True
    # Activate only alongside the verified MAST power protocol.
    rms_power_drain_enabled: bool = False
    rms_power_api_key: str | None = Field(default=None, repr=False)
    rms_deployment_instance_count: int = Field(default=1, ge=1, le=64)

    # ── API server ─────────────────────────────────────────────────────────
    rms_host: str = "0.0.0.0"  # nosec B104 - container service must bind the pod interface
    rms_port: int = 8000
    log_level: str = "info"

    _rms_dry_run_env_present: bool = PrivateAttr(default=False)
    _rms_dry_run_env_parseable: bool = PrivateAttr(default=False)
    _rms_dry_run_env_raw: str | None = PrivateAttr(default=None)
    _rms_live_write_env_present: bool = PrivateAttr(default=False)
    _rms_live_write_env_parseable: bool = PrivateAttr(default=False)
    _rms_live_write_env_raw: str | None = PrivateAttr(default=None)

    @field_validator(
        "rms_dry_run",
        "rms_live_write_enabled",
        "rms_push_enabled",
        "rms_create_pr",
        "rms_validate_after_each_task",
        "rms_revert_on_validation_failure",
        "rms_single_worker_mode",
        "rms_power_drain_enabled",
        "rms_repo_bootstrap_enabled",
        "rms_optimisation_enabled",
        "rms_allow_unauthenticated_dev",
        "rms_openrouter_allow_fallbacks",
        "rms_openrouter_log_usage",
        "rms_openrouter_log_cost",
        "rms_openrouter_log_prompts",
        "rms_self_improvement_enabled",
        "rms_engineering_council_enabled",
        "rms_engineering_council_expert_enabled",
        "rms_temp_cleanup_enabled",
        "ops_alert_sage_enabled",
        mode="before",
    )
    @classmethod
    def _validate_bool_fields(cls, value: object, info: object) -> bool:
        """Parse boolean environment values with fail-closed defaults."""
        field_name = getattr(info, "field_name", "")
        safe_default = (
            True
            if field_name
            in {
                "rms_dry_run",
                "rms_validate_after_each_task",
                "rms_revert_on_validation_failure",
                "rms_single_worker_mode",
                "rms_openrouter_allow_fallbacks",
                "rms_openrouter_log_usage",
                "rms_openrouter_log_cost",
                "rms_temp_cleanup_enabled",
            }
            else False
        )
        parsed, _ = _parse_bool(value, safe_default=safe_default)
        return parsed

    def apply_model_migration(self) -> None:
        """Apply approved role changes after ENV or persisted-state restoration."""
        roles = {
            "openrouter_secondary_model": {"anthropic/claude-sonnet-5.5": "openai/gpt-6.1-terra"},
            "rms_engineering_council_architect_model": {"anthropic/claude-sonnet-5.5": "openai/gpt-6.1-terra"},
            "rms_engineering_council_specialist_model": {"anthropic/claude-sonnet-5": "openai/gpt-5.6-luna"},
            "rms_engineering_council_chair_model": {
                "openai/gpt-5.6-sol": "openai/gpt-6.1-terra",
                "anthropic/claude-opus-5": "openai/gpt-6.1-terra",
                "anthropic/claude-opus-5.5": "openai/gpt-6.1-sol",
            },
        }
        for field, replacements in roles.items():
            override = getattr(self, f"{field}_test_override").strip()
            if override:
                setattr(self, field, override)
            elif self.openrouter_model_migration_enabled:
                current = getattr(self, field)
                setattr(self, field, replacements.get(current, current))

    @model_validator(mode="after")
    def _check_required(self) -> "Settings":
        """Raise ConfigurationError listing all missing required fields."""
        self.apply_model_migration()
        dry_raw = _env_get_case_insensitive("RMS_DRY_RUN")
        live_raw = _env_get_case_insensitive("RMS_LIVE_WRITE_ENABLED")
        self._rms_dry_run_env_raw = dry_raw
        self._rms_live_write_env_raw = live_raw
        self._rms_dry_run_env_present = dry_raw is not None
        self._rms_dry_run_env_parseable = (
            _parse_bool(dry_raw, safe_default=True)[1] if dry_raw is not None else False
        )
        self._rms_live_write_env_present = live_raw is not None
        self._rms_live_write_env_parseable = (
            _parse_bool(live_raw, safe_default=False)[1]
            if live_raw is not None
            else False
        )

        missing: list[str] = []
        required = {
            "R2_ENDPOINT": self.r2_endpoint,
            "R2_ACCESS_KEY_ID": self.r2_access_key_id,
            "R2_SECRET_ACCESS_KEY": self.r2_secret_access_key,
            "OPENROUTER_API_KEY": self.openrouter_api_key,
            "OPENROUTER_PRIMARY_MODEL": self.openrouter_primary_model,
            "OPENROUTER_SECONDARY_MODEL": self.openrouter_secondary_model,
            "OPENROUTER_TRIAGE_MODEL": self.openrouter_triage_model,
            "RMS_WEBSITE_REPO_PATH": self.rms_website_repo_path,
            "RMS_AIMS_REPO_PATH": self.aims_repo_path_value,
        }
        if self.rams_git_egress_mode == "sage":
            required["RAMS_GIT_READ_CALLER_TOKEN"] = self.rams_git_read_caller_token
            if self.rams_git_creation_enabled or self.rms_push_enabled:
                required["RAMS_GIT_WRITE_CALLER_TOKEN"] = self.rams_git_write_caller_token
                self.rams_git_creation_enabled = True
            if self.rms_push_enabled and (
                self.rams_github_egress_mode != "sage" or self.rams_r2_egress_mode != "sage"
            ):
                raise ConfigurationError(
                    "git/github/r2 egress must all be SAGE when push is enabled"
                )
        if self.rams_github_egress_mode == "sage":
            required["RAMS_GITHUB_EGRESS_CALLER_TOKEN"] = self.rams_github_egress_caller_token
        if self.rams_model_egress_mode == "sage":
            if _configured_value(self.openrouter_api_key):
                raise ConfigurationError("OPENROUTER_API_KEY must not be set when model egress is SAGE")
            required.pop("OPENROUTER_API_KEY", None)
            required["RAMS_MODEL_EGRESS_CALLER_TOKEN"] = self.rams_model_egress_caller_token
        if self.rams_r2_egress_mode == "sage":
            for name in ("R2_ENDPOINT", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
                required.pop(name)
            required["RAMS_R2_EGRESS_CALLER_TOKEN"] = self.rams_r2_egress_caller_token
        if self.rams_website_egress_mode == "sage":
            required["RAMS_WEBSITE_EGRESS_CALLER_TOKEN"] = self.rams_website_egress_caller_token
        if self.ops_alert_sage_enabled:
            required["OPS_ALERT_SAGE_TOKEN"] = self.ops_alert_sage_token
        if self.rams_git_egress_mode == "sage" and self.rams_github_egress_mode == "sage":
            if _configured_value(self.github_token_value) or _configured_value(self.rms_github_token):
                raise ConfigurationError("GitHub token must not be set when git/github egress is SAGE")
        if self.rms_repo_bootstrap_enabled:
            required.update(
                {
                    "RMS_WEBSITE_REPO_URL": self.rms_website_repo_url,
                    "RMS_AIMS_REPO_URL": self.rms_aims_repo_url,
                }
            )
        for name, value in required.items():
            if _is_unresolved_secret_reference(value):
                missing.append(f"{name} (unresolved secret reference)")
            elif not _configured_value(value):
                missing.append(name)
        if self.rms_create_pr and not self.rms_push_enabled:
            missing.append("RMS_PUSH_ENABLED=true (required when RMS_CREATE_PR=true)")
        if self.rms_push_enabled or self.rms_create_pr:
            if self.rams_github_egress_mode != "sage" and not _configured_value(self.github_token_value):
                missing.append("RMS_GITHUB_TOKEN/GITHUB_TOKEN (GitHub write token)")
            for name, value in (
                ("RMS_WEBSITE_REPO_URL", self.rms_website_repo_url),
                ("RMS_AIMS_REPO_URL", self.rms_aims_repo_url),
            ):
                if _is_unresolved_secret_reference(value):
                    if f"{name} (unresolved secret reference)" not in missing:
                        missing.append(f"{name} (unresolved secret reference)")
                elif not _configured_value(value) and name not in missing:
                    missing.append(name)
        if missing:
            raise ConfigurationError(
                f"Missing required configuration fields: {', '.join(missing)}"
            )
        if self.rams_sage_only_required:
            from repo_mgmt.sage_only_guard import sage_only_errors
            errors = sage_only_errors(self)
            if errors:
                raise ConfigurationError("SAGE-only application configuration denied: " + ", ".join(errors))
        return self

    @property
    def dry_run_env_raw(self) -> str | None:
        """Return the raw RMS_DRY_RUN environment value, if present."""
        return self._rms_dry_run_env_raw

    @property
    def dry_run_env_present(self) -> bool:
        """Return True when RMS_DRY_RUN was present in the runtime environment."""
        return self._rms_dry_run_env_present

    @property
    def dry_run_env_parseable(self) -> bool:
        """Return True when RMS_DRY_RUN was parseable as a boolean value."""
        return self._rms_dry_run_env_parseable

    @property
    def live_write_env_raw(self) -> str | None:
        """Return the raw RMS_LIVE_WRITE_ENABLED environment value, if present."""
        return self._rms_live_write_env_raw

    @property
    def live_write_env_present(self) -> bool:
        """Return True when RMS_LIVE_WRITE_ENABLED was present in the runtime environment."""
        return self._rms_live_write_env_present

    @property
    def live_write_env_parseable(self) -> bool:
        """Return True when RMS_LIVE_WRITE_ENABLED was parseable as a boolean value."""
        return self._rms_live_write_env_parseable

    def live_write_gate_diagnostics(
        self, *, requested_dry_run: bool | None, effective_dry_run: bool
    ) -> dict[str, object]:
        """Return non-secret live-write gate diagnostics for API error responses."""
        checks = {
            "requestDryRunIsFalse": effective_dry_run is False,
            "dryRunEnvPresent": self.dry_run_env_present,
            "dryRunEnvParseable": self.dry_run_env_parseable,
            "dryRunEnvValueIsFalse": self.rms_dry_run is False,
            "liveWriteEnvPresent": self.live_write_env_present,
            "liveWriteEnvParseable": self.live_write_env_parseable,
            "liveWriteEnvValueIsTrue": self.rms_live_write_enabled is True,
        }
        return {
            "requestedDryRun": requested_dry_run,
            "effectiveDryRun": effective_dry_run,
            "envDryRunRaw": self.dry_run_env_raw,
            "envDryRunValue": self.rms_dry_run,
            "envDryRunPresent": self.dry_run_env_present,
            "envDryRunParseable": self.dry_run_env_parseable,
            "liveWriteRaw": self.live_write_env_raw,
            "liveWriteValue": self.rms_live_write_enabled,
            "liveWritePresent": self.live_write_env_present,
            "liveWriteParseable": self.live_write_env_parseable,
            "liveWritePermitted": self.live_write_permitted,
            "checks": checks,
            "failedChecks": [name for name, passed in checks.items() if not passed],
        }

    @property
    def dry_run_env_explicit_and_parseable(self) -> bool:
        """Return True only when RMS_DRY_RUN was present and parseable."""
        return self._rms_dry_run_env_present and self._rms_dry_run_env_parseable

    @property
    def live_write_env_explicit_and_parseable(self) -> bool:
        """Return True only when RMS_LIVE_WRITE_ENABLED was present and parseable."""
        return self._rms_live_write_env_present and self._rms_live_write_env_parseable

    @property
    def live_write_permitted(self) -> bool:
        """Return True only when both independent live-write gates are open."""
        return (
            self.dry_run_env_explicit_and_parseable
            and self.rms_dry_run is False
            and self.live_write_env_explicit_and_parseable
            and self.rms_live_write_enabled is True
        )

    @property
    def aims_repo_path_value(self) -> str:
        """Return the AIMS repo path, using the legacy SEO path only as a fallback."""
        return self.rms_aims_repo_path or self.rms_seo_repo_path

    @property
    def github_token_value(self) -> str | None:
        """Return the runtime GitHub token from supported env aliases.

        Koyeb deployments normally use RMS_GITHUB_TOKEN for application-owned
        secrets, while local/GitHub-hosted environments often expose
        GITHUB_TOKEN. Supporting both keeps the bootstrap contract explicit
        without breaking existing deployments.
        """
        for candidate in (self.rms_github_token, self.github_token):
            if _configured_value(candidate):
                return _configured_value(candidate)
        return None


    def repo_url_for(self, pipeline: PipelineId) -> str:
        """Return the configured GitHub repository URL for a pipeline."""
        if pipeline in {"website", "seo-aeo-geo", "mobile-ux"}:
            return self.rms_website_repo_url
        if pipeline in {"on-brand", "content"}:
            return self.rms_aims_repo_url
        raise ConfigurationError(f"Unknown pipeline: {pipeline}")

    def repo_branch_for(self, pipeline: PipelineId) -> str:
        """Return the configured protected base branch for a pipeline."""
        if pipeline in {"website", "seo-aeo-geo", "mobile-ux"}:
            return self.rms_website_repo_branch
        if pipeline in {"on-brand", "content"}:
            return self.rms_aims_repo_branch
        raise ConfigurationError(f"Unknown pipeline: {pipeline}")

    def validation_commands_for(self, pipeline: PipelineId) -> list[str]:
        """Return the ordered validation commands for the given pipeline."""
        if pipeline in {"website", "seo-aeo-geo", "mobile-ux"}:
            raw = self.rms_website_validation_commands
        elif pipeline in {"on-brand", "content"}:
            raw = self.rms_aims_validation_commands or self.rms_seo_validation_commands
        else:
            raise ConfigurationError(f"Unknown pipeline: {pipeline}")
        return [cmd.strip() for cmd in raw.split("&&") if cmd.strip()]

    def repo_path_for(self, pipeline: PipelineId) -> Path:
        """Return the absolute repo path for the given pipeline."""
        if pipeline in {"website", "seo-aeo-geo", "mobile-ux"}:
            return Path(self.rms_website_repo_path)
        if pipeline in {"on-brand", "content"}:
            return Path(self.aims_repo_path_value)
        raise ConfigurationError(f"Unknown pipeline: {pipeline}")

    def report_dir(self) -> Path:
        """Return the configured local report directory."""
        return Path(self.rms_report_dir)


def configured_worker_count() -> int:
    """Return the configured worker count from common runtime environment names."""
    for name in ("WEB_CONCURRENCY", "UVICORN_WORKERS", "GUNICORN_WORKERS"):
        raw = _env_get_case_insensitive(name)
        if raw is None:
            continue
        try:
            parsed = int(raw)
        except ValueError:
            return 2
        return max(parsed, 1)
    return 1


def process_local_idempotency_safe(settings: Settings) -> bool:
    """Return whether process-local admission/idempotency is deployment-safe."""
    return (
        settings.rms_single_worker_mode
        and configured_worker_count() == 1
        and settings.rms_deployment_instance_count == 1
    )


def load_settings() -> Settings:
    """Load and validate settings, raising ConfigurationError on failure."""
    try:
        return Settings()
    except ConfigurationError:
        raise
    except Exception as exc:
        raise ConfigurationError(f"Failed to load configuration: {exc}") from exc
