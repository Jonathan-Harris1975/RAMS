"""Fixed RAMS website release evidence lookup via its dedicated SAGE identity."""
from __future__ import annotations

import json
import re
from typing import Any

import httpx

from repo_mgmt.config import Settings

_SAGE_URL = "https://sage.jonathan-harris.online/v1/egress/rams/website/release"
_LEGACY_URL = "https://jonathan-harris.online/release.json"
_SHA = re.compile(r"[0-9a-f]{40}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")
_MAX_RECEIPT = 512


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate SAGE receipt key")
        result[key] = value
    return result


def website_release_sha(cfg: Settings) -> str | None:
    if cfg.rams_website_egress_mode == "legacy":
        # Existing direct provider remains available only during the unselected
        # migration phase; selected SAGE failures never enter this branch.
        try:
            with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as client:
                response = client.get(_LEGACY_URL)
                response.raise_for_status()
                if len(response.content) > 65536:
                    return None
                data = response.json()
                if not isinstance(data, dict) or set(data) != {"commit_sha"}:
                    return None
                sha = data.get("commit_sha")
                return sha if isinstance(sha, str) and _SHA.fullmatch(sha) else None
        except (httpx.HTTPError, ValueError):
            return None
    if cfg.rams_website_egress_mode != "sage":
        return None
    token = cfg.rams_website_egress_caller_token
    other_secrets = (cfg.ops_alert_webhook_token, cfg.ops_alert_sage_token, cfg.rms_api_key,
                     cfg.rms_power_api_key, cfg.github_token_value, getattr(cfg, "rams_git_read_caller_token", ""), getattr(cfg, "rams_git_write_caller_token", ""), getattr(cfg, "rams_github_egress_caller_token", ""), cfg.openrouter_api_key, getattr(cfg, "rams_model_egress_caller_token", ""),
                     cfg.r2_access_key_id, cfg.r2_secret_access_key, getattr(cfg, "rams_r2_egress_caller_token", ""), cfg.rms_leanctx_api_key,
                     cfg.rms_context_gateway_api_key)
    if not _TOKEN.fullmatch(token) or any(token == (other or "").strip() for other in other_secrets):
        return None
    try:
        with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as client:
            with client.stream("GET", _SAGE_URL, headers={"Authorization": f"Bearer {token}",
                                                         "Accept": "application/json",
                                                         "Accept-Encoding": "identity"}) as response:
                if (response.status_code != 200
                        or response.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json"
                        or response.headers.get("content-encoding", "identity").lower() != "identity"):
                    return None
                advertised = response.headers.get("content-length")
                if advertised is not None and (
                    not advertised.isascii() or not advertised.isdecimal() or int(advertised) > _MAX_RECEIPT
                ):
                    return None
                raw = bytearray()
                for chunk in response.iter_bytes(chunk_size=_MAX_RECEIPT + 1):
                    if len(raw) + len(chunk) > _MAX_RECEIPT:
                        return None
                    raw.extend(chunk)
        receipt = json.loads(raw, object_pairs_hook=_unique_pairs)
        if not isinstance(receipt, dict) or set(receipt) != {"commit_sha"}:
            return None
        sha = receipt["commit_sha"]
        return sha if isinstance(sha, str) and _SHA.fullmatch(sha) else None
    except (httpx.HTTPError, ValueError):
        return None
