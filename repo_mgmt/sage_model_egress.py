"""RAMS server-only SAGE model transport selection and exact allowed models."""
from __future__ import annotations

import re
from repo_mgmt.config import Settings

SAGE_MODEL_BASE = "https://sage.jonathan-harris.online/v1/egress/rams/openrouter"
MODEL_CAPS = {"openai/gpt-5.6-luna": 6144, "openai/gpt-6.1-terra": 4096}
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")


def sage_model_configured(cfg: Settings) -> bool:
    token = cfg.rams_model_egress_caller_token
    models = (
        cfg.openrouter_primary_model, cfg.openrouter_secondary_model, cfg.openrouter_triage_model,
        cfg.rms_engineering_council_architect_model, cfg.rms_engineering_council_specialist_model,
        cfg.rms_engineering_council_chair_model,
    )
    return bool(_TOKEN.fullmatch(token)
                and cfg.rms_openrouter_data_collection == "deny"
                and not any((cfg.openrouter_api_key.strip(), cfg.rms_leanctx_api_key.strip(),
                             cfg.rms_context_gateway_api_key.strip()))
                and all(model in MODEL_CAPS for model in models)
                and all(token != str(getattr(cfg, name, "") or "").strip()
                        for name in type(cfg).model_fields
                        if name != "rams_model_egress_caller_token"
                        and any(s in name for s in ("token", "secret", "api_key", "access_key"))))
