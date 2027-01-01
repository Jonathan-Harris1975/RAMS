"""Bounded OpenRouter client for RAMS.

The router reuses a tiny HTTP connection pool, applies task-specific token caps,
records response usage, and performs at most one configured retry plus one
secondary-model fallback.  No model request is made by :meth:`warmup`.
"""

from __future__ import annotations

import asyncio
import logging
import random
import threading
import time
from repo_mgmt.task_budget import claim_recovery
from repo_mgmt.sage_model_egress import MODEL_CAPS, SAGE_MODEL_BASE, sage_model_configured

from collections.abc import Mapping
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any

import httpx

from repo_mgmt.context_resilience import (
    add_openrouter_context_compression,
    deterministic_compact_payload,
    provider_order,
)
from repo_mgmt.headroom_optimizer import HeadroomOptimizer, HeadroomOutcome
from repo_mgmt.model_policy import (
    clean_justification_id,
    is_premium_model,
    premium_approval_is_active,
)

if TYPE_CHECKING:
    from repo_mgmt.config import Settings

logger = logging.getLogger(__name__)

_RETRY_STATUSES = {408, 409, 425, 429, 500, 502, 503, 504}
_JSON_MODE_UNSUPPORTED_STATUSES = {400, 422}


class ModelError(Exception):
    """Raised when an OpenRouter model call fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool = False,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds


def _json_mode_unsupported(exc: ModelError) -> bool:
    """Return True when a provider appears to reject ``response_format``."""
    if exc.status_code not in _JSON_MODE_UNSUPPORTED_STATUSES:
        return False
    message = str(exc).lower()
    return "response_format" in message or "json" in message


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """Parse Retry-After as seconds or an HTTP date, returning a safe bound."""
    raw = response.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(0.0, min(float(raw), 60.0))
    except ValueError:
        try:
            when = parsedate_to_datetime(raw)
            return max(0.0, min(when.timestamp() - time.time(), 60.0))
        except (TypeError, ValueError, OverflowError):
            return None


class ModelRouter:
    """Route RAMS requests through a small, reusable OpenRouter client pool."""

    def __init__(self, cfg: Settings) -> None:
        self._cfg = cfg
        self._sage = getattr(cfg, "rams_model_egress_mode", "legacy") == "sage"
        if self._sage and not sage_model_configured(cfg):
            raise ModelError("SAGE model egress configuration denied")
        self._api_base = SAGE_MODEL_BASE if self._sage else cfg.openrouter_api_base.rstrip("/")
        self._api_key = cfg.rams_model_egress_caller_token if self._sage else cfg.openrouter_api_key
        self._primary = cfg.openrouter_primary_model
        self._secondary = cfg.openrouter_secondary_model
        self._triage_model = cfg.openrouter_triage_model
        self._timeout = httpx.Timeout(
            connect=cfg.rms_openrouter_connect_timeout_seconds,
            read=cfg.rms_openrouter_read_timeout_seconds,
            write=cfg.rms_openrouter_write_timeout_seconds,
            pool=cfg.rms_openrouter_pool_timeout_seconds,
        )
        self._limits = httpx.Limits(
            max_connections=cfg.rms_openrouter_max_connections,
            max_keepalive_connections=cfg.rms_openrouter_max_keepalive_connections,
            keepalive_expiry=cfg.rms_openrouter_keepalive_expiry_seconds,
        )
        self._sync_client: httpx.Client | None = None
        self._async_client: httpx.AsyncClient | None = None
        self._client_lock = threading.Lock()
        self._usage_lock = threading.Lock()
        self._run_id: str | None = None
        self._usage: dict[str, Any] = self._empty_usage()
        self._usage["contextRouting"]["primary"] = cfg.rms_context_primary_provider
        self._headroom = HeadroomOptimizer(cfg)

    @staticmethod
    def _empty_usage() -> dict[str, Any]:
        return {
            "requests": 0,
            "fallbacks": 0,
            "jsonModeRecoveries": 0,
            "promptTokens": 0,
            "completionTokens": 0,
            "reasoningTokens": 0,
            "cachedTokens": 0,
            "cost": 0.0,
            "premiumRequests": 0,
            "models": {},
            "providers": {},
            "contextRouting": {
                "primary": "",
                "attempts": 0,
                "fallbacks": 0,
                "routes": {},
            },
            "headroom": {
                "attempts": 0,
                "compressedRequests": 0,
                "tokensBefore": 0,
                "tokensAfter": 0,
                "tokensSaved": 0,
                "failures": 0,
                "skippedExactContext": 0,
                "skippedOversize": 0,
                "rejectedRetrievalMarkers": 0,
                "transforms": {},
                "byModel": {},
                "byContextProvider": {},
            },
        }

    def warmup(self) -> dict[str, object]:
        """Initialise local clients only; never contact OpenRouter."""
        self._get_sync_client()
        self._get_async_client()
        return {
            "ready": True,
            "maxConnections": self._cfg.rms_openrouter_max_connections,
            "maxKeepaliveConnections": self._cfg.rms_openrouter_max_keepalive_connections,
        }

    @property
    def client_ready(self) -> bool:
        return self._sync_client is not None and self._async_client is not None

    def start_run(self, run_id: str) -> None:
        """Reset usage accounting for a newly admitted RAMS run."""
        with self._usage_lock:
            self._run_id = run_id
            self._usage = self._empty_usage()
            self._usage["contextRouting"]["primary"] = self._cfg.rms_context_primary_provider

    def usage_summary(self) -> dict[str, Any]:
        """Return a JSON-safe copy of aggregate OpenRouter usage."""
        with self._usage_lock:
            data = dict(self._usage)
            models = self._usage.get("models", {})
            data["models"] = (
                {str(name): dict(value) for name, value in models.items()}
                if isinstance(models, Mapping)
                else {}
            )
            data["providers"] = dict(self._usage.get("providers", {}))
            context_routing = self._usage.get("contextRouting", {})
            data["contextRouting"] = (
                dict(context_routing) if isinstance(context_routing, Mapping) else {}
            )
            if isinstance(data["contextRouting"].get("routes"), Mapping):
                data["contextRouting"]["routes"] = dict(data["contextRouting"]["routes"])
            headroom = self._usage.get("headroom", {})
            data["headroom"] = dict(headroom) if isinstance(headroom, Mapping) else {}
            if isinstance(data["headroom"].get("transforms"), Mapping):
                data["headroom"]["transforms"] = dict(data["headroom"]["transforms"])
            for breakdown in ("byModel", "byContextProvider"):
                values = data["headroom"].get(breakdown)
                if isinstance(values, Mapping):
                    data["headroom"][breakdown] = {
                        str(name): dict(value)
                        for name, value in values.items()
                        if isinstance(value, Mapping)
                    }
            data["runId"] = self._run_id
            return data

    def complete(
        self,
        prompt: str,
        system: str = "",
        max_tokens: int = 4096,
        json_mode: bool = False,
    ) -> str:
        """Synchronously call primary, then secondary only on retryable failure."""
        primary_tokens = min(max_tokens, self._cfg.rms_primary_max_tokens)
        self._require_premium_approval(self._primary, "OPENROUTER_PRIMARY_MODEL")
        try:
            return self._complete_model_sync(
                self._primary,
                prompt,
                system,
                primary_tokens,
                json_mode,
                self._cfg.rms_primary_temperature,
            )
        except ModelError as first_err:
            if not first_err.retryable:
                raise
            claim_recovery()
            self._mark_fallback()
            logger.warning("model_router: primary failed retryably; using secondary")
        secondary_tokens = min(max_tokens, self._cfg.rms_secondary_max_tokens)
        self._require_premium_approval(self._secondary, "OPENROUTER_SECONDARY_MODEL")
        try:
            return self._complete_model_sync(
                self._secondary,
                prompt,
                system,
                secondary_tokens,
                json_mode,
                self._cfg.rms_primary_temperature,
            )
        except ModelError as second_err:
            raise ModelError(
                f"Both primary and secondary models failed. Last error: {second_err}",
                status_code=second_err.status_code,
                retryable=second_err.retryable,
                retry_after_seconds=second_err.retry_after_seconds,
            ) from second_err

    async def complete_async(
        self,
        prompt: str,
        system: str = "",
        max_tokens: int = 4096,
        json_mode: bool = False,
    ) -> str:
        """Asynchronously call primary, then secondary only on retryable failure."""
        primary_tokens = min(max_tokens, self._cfg.rms_primary_max_tokens)
        self._require_premium_approval(self._primary, "OPENROUTER_PRIMARY_MODEL")
        try:
            return await self._complete_model_async(
                self._primary,
                prompt,
                system,
                primary_tokens,
                json_mode,
                self._cfg.rms_primary_temperature,
            )
        except ModelError as first_err:
            if not first_err.retryable:
                raise
            claim_recovery()
            self._mark_fallback()
            logger.warning("model_router: primary failed retryably; using secondary")
        secondary_tokens = min(max_tokens, self._cfg.rms_secondary_max_tokens)
        self._require_premium_approval(self._secondary, "OPENROUTER_SECONDARY_MODEL")
        try:
            return await self._complete_model_async(
                self._secondary,
                prompt,
                system,
                secondary_tokens,
                json_mode,
                self._cfg.rms_primary_temperature,
            )
        except ModelError as second_err:
            raise ModelError(
                f"Both primary and secondary models failed. Last error: {second_err}",
                status_code=second_err.status_code,
                retryable=second_err.retryable,
                retry_after_seconds=second_err.retry_after_seconds,
            ) from second_err

    def triage(self, prompt: str, max_tokens: int = 256) -> str:
        tokens = min(max_tokens, self._cfg.rms_triage_max_tokens)
        self._require_premium_approval(self._triage_model, "OPENROUTER_TRIAGE_MODEL")
        return self._complete_model_sync(
            self._triage_model,
            prompt,
            "",
            tokens,
            False,
            self._cfg.rms_triage_temperature,
        )

    def complete_with_model(
        self, model: str, prompt: str, system: str = "", max_tokens: int = 4096,
        json_mode: bool = False, governance_role: str | None = None,
    ) -> str:
        self._require_premium_approval(model, governance_role or "")
        return self._complete_model_sync(model, prompt, system, min(max_tokens, 4096), json_mode, 0.0)

    async def complete_with_model_async(
        self,
        model: str,
        prompt: str,
        system: str = "",
        max_tokens: int = 2048,
        json_mode: bool = False,
        temperature: float = 0.0,
        governance_role: str | None = None,
        justification_id: str | None = None,
    ) -> str:
        """Call one explicitly selected council model with the normal bounded transport."""
        if not str(model or "").strip():
            raise ModelError("Explicit council model is empty")
        self._require_premium_approval(
            str(model).strip(),
            str(governance_role or "").strip(),
            explicit_justification_id=justification_id,
        )
        return await self._complete_model_async(
            str(model).strip(), prompt, system, min(max_tokens, 4096), json_mode, temperature
        )

    async def triage_async(self, prompt: str, max_tokens: int = 256) -> str:
        tokens = min(max_tokens, self._cfg.rms_triage_max_tokens)
        self._require_premium_approval(self._triage_model, "OPENROUTER_TRIAGE_MODEL")
        return await self._complete_model_async(
            self._triage_model,
            prompt,
            "",
            tokens,
            False,
            self._cfg.rms_triage_temperature,
        )

    def _require_premium_approval(
        self,
        model: str,
        governance_role: str,
        *,
        explicit_justification_id: str | None = None,
    ) -> None:
        """Refuse an unapproved premium route without imposing spend ceilings."""
        governed_premium = (
            governance_role in self._cfg.rms_model_governance_premium_roles
            or model in self._cfg.rms_model_governance_premium_models
        )
        if not is_premium_model(model) and not governed_premium:
            return
        approvals = self._cfg.rms_model_governance_premium_approvals
        configured_approval_id = (
            clean_justification_id(approvals.get(governance_role))
            if governance_role
            else ""
        )
        supplied_approval_id = clean_justification_id(explicit_justification_id)
        if supplied_approval_id and supplied_approval_id != configured_approval_id:
            raise ModelError(
                f"Premium model {model!r} received an invalid governance justification"
            )
        if not configured_approval_id:
            raise ModelError(
                f"Premium model {model!r} requires an active governance justification"
            )
        expiry = self._cfg.rms_model_governance_premium_approval_expiries.get(
            governance_role
        )
        if not premium_approval_is_active(expiry):
            raise ModelError(
                f"Premium model {model!r} governance justification is expired"
            )

    def _complete_model_sync(
        self,
        model: str,
        prompt: str,
        system: str,
        max_tokens: int,
        json_mode: bool,
        temperature: float,
    ) -> str:
        try:
            return self._request_with_retries_sync(
                model, prompt, system, max_tokens, json_mode, temperature
            )
        except ModelError as exc:
            if json_mode and _json_mode_unsupported(exc):
                claim_recovery()
                self._mark_json_recovery()
                logger.warning(
                    "model_router: JSON mode rejected; retrying same model without it"
                )
                return self._request_with_retries_sync(
                    model, prompt, system, max_tokens, False, temperature
                )
            raise

    async def _complete_model_async(
        self,
        model: str,
        prompt: str,
        system: str,
        max_tokens: int,
        json_mode: bool,
        temperature: float,
    ) -> str:
        try:
            return await self._request_with_retries_async(
                model, prompt, system, max_tokens, json_mode, temperature
            )
        except ModelError as exc:
            if json_mode and _json_mode_unsupported(exc):
                claim_recovery()
                self._mark_json_recovery()
                logger.warning(
                    "model_router: JSON mode rejected; retrying same model without it"
                )
                return await self._request_with_retries_async(
                    model, prompt, system, max_tokens, False, temperature
                )
            raise

    def _request_with_retries_sync(
        self,
        model: str,
        prompt: str,
        system: str,
        max_tokens: int,
        json_mode: bool,
        temperature: float,
    ) -> str:
        attempts = self._cfg.rms_openrouter_max_retries + 1
        last_error: ModelError | None = None
        for attempt in range(attempts):
            if attempt:
                claim_recovery()
            try:
                return self._call_sync(
                    model, prompt, system, max_tokens, json_mode, temperature
                )
            except ModelError as exc:
                last_error = exc
                if not exc.retryable or attempt + 1 >= attempts:
                    raise
                time.sleep(self._retry_delay(attempt, exc.retry_after_seconds))
        raise last_error or ModelError("OpenRouter request failed")

    async def _request_with_retries_async(
        self,
        model: str,
        prompt: str,
        system: str,
        max_tokens: int,
        json_mode: bool,
        temperature: float,
    ) -> str:
        attempts = self._cfg.rms_openrouter_max_retries + 1
        last_error: ModelError | None = None
        for attempt in range(attempts):
            if attempt:
                claim_recovery()
            try:
                return await self._call_async(
                    model, prompt, system, max_tokens, json_mode, temperature
                )
            except ModelError as exc:
                last_error = exc
                if not exc.retryable or attempt + 1 >= attempts:
                    raise
                await asyncio.sleep(self._retry_delay(attempt, exc.retry_after_seconds))
        raise last_error or ModelError("OpenRouter request failed")

    def _retry_delay(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return float(min(retry_after, self._cfg.rms_openrouter_retry_max_seconds))
        base = self._cfg.rms_openrouter_retry_base_seconds * (2**attempt)
        jitter = random.uniform(0.0, min(base * 0.2, 1.0))
        return float(min(base + jitter, self._cfg.rms_openrouter_retry_max_seconds))

    # Base Flex-eligible model families. Dated variants with 8-digit suffixes are also accepted.
    _FLEX_FAMILIES = {
        "openai/gpt-5.6-luna",
        "openai/gpt-6.1-terra",
        "openai/gpt-6.1-sol",
    }

    def _flex_enabled(self, model: str) -> bool:
        # RAMS is asynchronous maintenance/audit work. Only endpoint IDs whose
        # Flex availability has been verified on OpenRouter enter this tier.
        if not self._cfg.rms_openrouter_scheduled_flex_enabled:
            return False
        if model in ModelRouter._FLEX_FAMILIES:
            return True
        # Allow dated variants like openai/gpt-6.1-terra-20261115 (8-digit suffix).
        prefix, _, suffix = model.rpartition("-")
        return suffix.isdigit() and len(suffix) == 8 and prefix in ModelRouter._FLEX_FAMILIES

    def _flex_timeout(self) -> httpx.Timeout:
        return httpx.Timeout(
            connect=self._cfg.rms_openrouter_connect_timeout_seconds,
            read=max(self._cfg.rms_openrouter_read_timeout_seconds, self._cfg.rms_openrouter_flex_timeout_seconds),
            write=self._cfg.rms_openrouter_write_timeout_seconds,
            pool=self._cfg.rms_openrouter_pool_timeout_seconds,
        )

    @staticmethod
    def _flex_unavailable(exc: ModelError) -> bool:
        return exc.status_code in {404, 408, 429, 502, 503, 504} or (
            exc.status_code is None and exc.retryable
        )

    def _call_sync(
        self,
        model: str,
        prompt: str,
        system: str,
        max_tokens: int,
        json_mode: bool,
        temperature: float,
    ) -> str:
        args = (model, prompt, system, max_tokens, json_mode, temperature)
        if not self._flex_enabled(model):
            return self._call_sync_once(*args)
        try:
            return self._call_sync_once(*args, service_tier="flex")
        except ModelError as exc:
            if not self._flex_unavailable(exc) or (self._sage and not exc.retryable):
                raise
            claim_recovery()
            logger.info("model_router: Flex unavailable model=%s status=%s; retrying same model on standard tier", model, exc.status_code or "unknown")
            # Omit the optional tier on the standard retry. OpenRouter's standard route is
            # the documented default when no tier is sent; sending a literal fallback
            # value can turn recovery into a second parameter-rejection failure.
            return self._call_sync_once(*args)

    def _call_sync_once(
        self,
        model: str,
        prompt: str,
        system: str,
        max_tokens: int,
        json_mode: bool,
        temperature: float,
        *, service_tier: str | None = None,
    ) -> str:
        headers, payload = self._request_parts(
            model, prompt, system, max_tokens, json_mode, temperature
        )
        if service_tier is not None:
            payload["service_tier"] = service_tier
            if service_tier == "flex":
                # Flex tier requires strict parameter validation; json_mode also sets
                # require_parameters in _request_parts. Both paths converge on the same
                # provider flag for different OpenRouter requirements.
                payload["provider"]["require_parameters"] = True
        exact_context = self._requires_exact_context(system)
        last_error: ModelError | None = None
        for route_name, url, route_headers, route_payload in self._context_attempts(
            headers, payload, model=model, exact_context=exact_context
        ):
            self._record_context_route(route_name, attempted=True)
            started = time.monotonic()
            try:
                if service_tier == "flex":
                    response = self._get_sync_client().post(
                        url, headers=route_headers, json=route_payload, timeout=self._flex_timeout()
                    )
                else:
                    response = self._get_sync_client().post(
                        url, headers=route_headers, json=route_payload
                    )
                result = self._parse_response(
                    response, model, time.monotonic() - started, route_name=route_name
                )
                self._record_context_route(route_name, success=True)
                return result
            except (httpx.TimeoutException, httpx.RequestError) as exc:
                last_error = ModelError(
                    "SAGE model request outcome uncertain" if self._sage else f"Context route {route_name} request failed: {exc}",
                    retryable=not self._sage
                )
                self._record_context_route(route_name, failed=True)
                if route_name in {"leanctx", "context_gateway"}:
                    logger.warning(
                        "model_router: proxy context route %s unavailable; trying fallback",
                        route_name,
                    )
                    continue
                raise last_error from exc
            except ModelError as exc:
                last_error = exc
                self._record_context_route(route_name, failed=True)
                if route_name in {"leanctx", "context_gateway"}:
                    logger.warning(
                        "model_router: proxy context route %s failed; trying fallback",
                        route_name,
                    )
                    continue
                if route_name in {"openrouter", "deterministic"} and self._is_context_limit_error(exc):
                    logger.warning(
                        "model_router: context route %s could not fit the prompt; trying fallback",
                        route_name,
                    )
                    continue
                raise
        raise last_error or ModelError("All context routes failed", retryable=True)

    async def _call_async(
        self,
        model: str,
        prompt: str,
        system: str,
        max_tokens: int,
        json_mode: bool,
        temperature: float,
    ) -> str:
        args = (model, prompt, system, max_tokens, json_mode, temperature)
        if not self._flex_enabled(model):
            return await self._call_async_once(*args)
        try:
            return await self._call_async_once(*args, service_tier="flex")
        except ModelError as exc:
            if not self._flex_unavailable(exc) or (self._sage and not exc.retryable):
                raise
            claim_recovery()
            logger.info("model_router: Flex unavailable model=%s status=%s; retrying same model on standard tier", model, exc.status_code or "unknown")
            # Keep the standard retry on the provider's normal route by omitting the
            # optional tier parameter (see sync path above).
            return await self._call_async_once(*args)

    async def _call_async_once(
        self,
        model: str,
        prompt: str,
        system: str,
        max_tokens: int,
        json_mode: bool,
        temperature: float,
        *, service_tier: str | None = None,
    ) -> str:
        headers, payload = self._request_parts(
            model, prompt, system, max_tokens, json_mode, temperature
        )
        if service_tier is not None:
            payload["service_tier"] = service_tier
            if service_tier == "flex":
                # Flex tier requires strict parameter validation; json_mode also sets
                # require_parameters in _request_parts. Both paths converge on the same
                # provider flag for different OpenRouter requirements.
                payload["provider"]["require_parameters"] = True
        exact_context = self._requires_exact_context(system)
        last_error: ModelError | None = None
        for route_name, url, route_headers, route_payload in self._context_attempts(
            headers, payload, model=model, exact_context=exact_context
        ):
            self._record_context_route(route_name, attempted=True)
            started = time.monotonic()
            try:
                if service_tier == "flex":
                    response = await self._get_async_client().post(
                        url, headers=route_headers, json=route_payload, timeout=self._flex_timeout()
                    )
                else:
                    response = await self._get_async_client().post(
                        url, headers=route_headers, json=route_payload
                    )
                result = self._parse_response(response, model, time.monotonic() - started, route_name=route_name)
                self._record_context_route(route_name, success=True)
                return result
            except (httpx.TimeoutException, httpx.RequestError) as exc:
                last_error = ModelError(
                    "SAGE model request outcome uncertain" if self._sage else f"Context route {route_name} request failed: {exc}",
                    retryable=not self._sage
                )
                self._record_context_route(route_name, failed=True)
                if route_name in {"leanctx", "context_gateway"}:
                    logger.warning(
                        "model_router: proxy context route %s unavailable; trying fallback",
                        route_name,
                    )
                    continue
                raise last_error from exc
            except ModelError as exc:
                last_error = exc
                self._record_context_route(route_name, failed=True)
                if route_name in {"leanctx", "context_gateway"}:
                    logger.warning(
                        "model_router: proxy context route %s failed; trying fallback",
                        route_name,
                    )
                    continue
                if route_name in {"openrouter", "deterministic"} and self._is_context_limit_error(exc):
                    logger.warning(
                        "model_router: context route %s could not fit the prompt; trying fallback",
                        route_name,
                    )
                    continue
                raise
        raise last_error or ModelError("All context routes failed", retryable=True)

    def _request_parts(
        self,
        model: str,
        prompt: str,
        system: str,
        max_tokens: int,
        json_mode: bool,
        temperature: float,
    ) -> tuple[dict[str, str], dict[str, Any]]:
        if self._sage and (model not in MODEL_CAPS or max_tokens < 1 or max_tokens > MODEL_CAPS[model]):
            raise ModelError("SAGE model or token cap denied")
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "top_p": self._cfg.rms_top_p,
            "provider": {
                "sort": self._cfg.rms_openrouter_provider_sort,
                "allow_fallbacks": self._cfg.rms_openrouter_allow_fallbacks,
                "data_collection": self._cfg.rms_openrouter_data_collection,
            },
        }
        if self._sage:
            payload["provider"]["zdr"] = True
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
            provider = payload["provider"]
            if isinstance(provider, dict):
                provider["require_parameters"] = True
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "X-Title": self._cfg.openrouter_app_name,
        }
        if not self._sage and self._cfg.openrouter_http_referer.strip():
            headers["HTTP-Referer"] = self._cfg.openrouter_http_referer.strip()
        if self._cfg.rms_openrouter_log_prompts:
            logger.debug("model_router: prompt logging enabled length=%d", len(prompt))
        return headers, payload

    def _context_attempts(
        self,
        openrouter_headers: dict[str, str],
        payload: dict[str, Any],
        *,
        model: str,
        exact_context: bool,
    ):
        order = provider_order(
            self._cfg.rms_context_primary_provider,
            self._cfg.rms_context_fallback_providers,
        )
        for route_name in order:
            if self._sage and getattr(self._cfg, "rams_sage_only_required", False) and route_name == "headroom":
                # The pinned Headroom dependency has unproven offline
                # tokenizer loading; strict activation never imports it.
                # The existing deterministic local route remains available.
                continue
            if self._sage and route_name in {"leanctx", "context_gateway", "openrouter"}:
                continue  # No external proxy or remote compression plugin in SAGE mode.
            if route_name == "leanctx":
                base = self._cfg.rms_leanctx_base_url.strip().rstrip("/")
                if not base:
                    continue
                yield (
                    route_name,
                    f"{base}/chat/completions",
                    self._proxy_headers(
                        self._cfg.rms_leanctx_api_key, openrouter_headers
                    ),
                    dict(payload),
                )
                continue
            if route_name == "context_gateway":
                base = self._cfg.rms_context_gateway_base_url.strip().rstrip("/")
                if not base:
                    continue
                yield (
                    route_name,
                    f"{base}/chat/completions",
                    self._proxy_headers(
                        self._cfg.rms_context_gateway_api_key, openrouter_headers
                    ),
                    dict(payload),
                )
                continue
            if route_name == "headroom":
                raw_messages = payload.get("messages")
                messages = (
                    [dict(message) for message in raw_messages]
                    if isinstance(raw_messages, list)
                    else []
                )
                outcome = self._headroom.optimise(
                    messages, model=model, exact_context=exact_context
                )
                self._record_headroom(outcome, model=model, route_name=route_name)
                if outcome.failed or (
                    outcome.skipped_reason and outcome.skipped_reason != "exact_context"
                ):
                    logger.warning(
                        "model_router: Headroom did not produce a usable context result reason=%s; trying next route",
                        outcome.skipped_reason or "failed",
                    )
                    continue
                candidate = {**payload, "messages": outcome.messages}
                yield (
                    route_name,
                    f"{self._api_base}/chat/completions",
                    openrouter_headers,
                    candidate,
                )
                continue
            if route_name == "openrouter":
                if exact_context:
                    continue
                yield (
                    route_name,
                    f"{self._api_base}/chat/completions",
                    openrouter_headers,
                    add_openrouter_context_compression(payload),
                )
                continue
            if route_name == "deterministic":
                if exact_context:
                    continue
                yield (
                    route_name,
                    f"{self._api_base}/chat/completions",
                    openrouter_headers,
                    deterministic_compact_payload(
                        payload,
                        max_chars=self._cfg.rms_context_local_max_chars,
                        exact_context=False,
                    ),
                )
                continue
            if route_name == "direct":
                yield (
                    route_name,
                    f"{self._api_base}/chat/completions",
                    openrouter_headers,
                    dict(payload),
                )

    def _proxy_headers(
        self, proxy_api_key: str, openrouter_headers: Mapping[str, str]
    ) -> dict[str, str]:
        headers = dict(openrouter_headers)
        key = str(proxy_api_key or "").strip()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _record_context_route(
        self, route_name: str, *, attempted: bool = False, success: bool = False, failed: bool = False
    ) -> None:
        with self._usage_lock:
            routing = self._usage.get("contextRouting")
            if not isinstance(routing, dict):
                return
            if attempted:
                routing["attempts"] = int(routing.get("attempts", 0)) + 1
            routes = routing.get("routes")
            if not isinstance(routes, dict):
                return
            stats = routes.setdefault(route_name, {"attempts": 0, "successes": 0, "failures": 0})
            if attempted:
                stats["attempts"] += 1
            if success:
                stats["successes"] += 1
            if failed:
                stats["failures"] += 1
                routing["fallbacks"] = int(routing.get("fallbacks", 0)) + 1

    @staticmethod
    def _is_context_limit_error(exc: ModelError) -> bool:
        if exc.status_code not in {400, 413, 422}:
            return False
        message = str(exc).lower()
        markers = (
            "context length",
            "context_length",
            "maximum context",
            "too many messages",
            "prompt is too long",
            "input is too long",
            "token limit",
        )
        return any(marker in message for marker in markers)

    @staticmethod
    def _requires_exact_context(system: str) -> bool:
        """Protect AnchorPatch planning/repair prompts from any lossy transform."""
        return "AnchorPatch/v1" in system

    def _record_headroom(
        self, outcome: HeadroomOutcome, *, model: str, route_name: str
    ) -> None:
        """Add Headroom savings/skips to the per-run OpenRouter usage summary."""
        with self._usage_lock:
            headroom = self._usage.get("headroom")
            if not isinstance(headroom, dict):
                return
            if outcome.attempted:
                headroom["attempts"] = int(headroom.get("attempts", 0)) + 1
            if outcome.compressed:
                headroom["compressedRequests"] = (
                    int(headroom.get("compressedRequests", 0)) + 1
                )
            headroom["tokensBefore"] = (
                int(headroom.get("tokensBefore", 0)) + outcome.tokens_before
            )
            headroom["tokensAfter"] = (
                int(headroom.get("tokensAfter", 0)) + outcome.tokens_after
            )
            headroom["tokensSaved"] = (
                int(headroom.get("tokensSaved", 0)) + outcome.tokens_saved
            )
            if outcome.failed:
                headroom["failures"] = int(headroom.get("failures", 0)) + 1
            if outcome.skipped_reason == "exact_context":
                headroom["skippedExactContext"] = (
                    int(headroom.get("skippedExactContext", 0)) + 1
                )
            if outcome.skipped_reason == "oversize":
                headroom["skippedOversize"] = (
                    int(headroom.get("skippedOversize", 0)) + 1
                )
            if outcome.skipped_reason == "retrieval_marker":
                headroom["rejectedRetrievalMarkers"] = (
                    int(headroom.get("rejectedRetrievalMarkers", 0)) + 1
                )
            transforms = headroom.get("transforms")
            if isinstance(transforms, dict):
                for transform in outcome.transforms:
                    transforms[transform] = int(transforms.get(transform, 0)) + 1
            for breakdown_name, key in (
                ("byModel", model),
                ("byContextProvider", route_name),
            ):
                breakdown = headroom.get(breakdown_name)
                if not isinstance(breakdown, dict):
                    continue
                bucket = breakdown.setdefault(
                    str(key),
                    {"attempts": 0, "compressedRequests": 0, "tokensSaved": 0, "failures": 0},
                )
                if outcome.attempted:
                    bucket["attempts"] = int(bucket.get("attempts", 0)) + 1
                if outcome.compressed:
                    bucket["compressedRequests"] = int(bucket.get("compressedRequests", 0)) + 1
                bucket["tokensSaved"] = int(bucket.get("tokensSaved", 0)) + outcome.tokens_saved
                if outcome.failed:
                    bucket["failures"] = int(bucket.get("failures", 0)) + 1
        if self._cfg.rms_headroom_log_savings and outcome.tokens_saved > 0:
            logger.info(
                "model_router: headroom savings route=%s model=%s saved=%d before=%d after=%d transforms=%s",
                route_name,
                model,
                outcome.tokens_saved,
                outcome.tokens_before,
                outcome.tokens_after,
                ",".join(outcome.transforms) or "unknown",
            )

    def _parse_response(
        self,
        response: httpx.Response,
        requested_model: str,
        duration: float,
        *,
        route_name: str = "openrouter",
    ) -> str:
        if self._sage:
            marker = response.headers.get("x-sage-model-result")
            if response.status_code == 429 and marker == "retryable_rejection":
                raise ModelError("SAGE provider rate-limit rejection", status_code=429,
                                 retryable=True, retry_after_seconds=_retry_after_seconds(response))
            if response.status_code != 200 or marker != "ok" or len(response.content) > 262144:
                raise ModelError("SAGE model outcome uncertain or denied", retryable=False)
        if response.status_code in _RETRY_STATUSES:
            raise ModelError(
                f"Retryable HTTP {response.status_code} from {requested_model}: {response.text[:200]}",
                status_code=response.status_code,
                retryable=True,
                retry_after_seconds=_retry_after_seconds(response),
            )
        if response.status_code >= 400:
            raise ModelError(
                f"HTTP {response.status_code} from {requested_model}: {response.text[:200]}",
                status_code=response.status_code,
                retryable=False,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise ModelError(
                f"OpenRouter returned invalid JSON for {requested_model}"
            ) from exc
        if isinstance(data, dict):
            logger.info(
                "model_router: actual service tier=%s response_id=%s",
                data.get("service_tier") or "unconfirmed",
                data.get("id"),
            )
        try:
            content = str(data["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError) as exc:
            raise ModelError(
                f"Unexpected response shape from {requested_model}: {exc}"
            ) from exc
        route_credentials = {
            "leanctx": ("RMS_LEANCTX_API_KEY", self._cfg.rms_leanctx_api_key),
            "context_gateway": (
                "RMS_CONTEXT_GATEWAY_API_KEY",
                self._cfg.rms_context_gateway_api_key,
            ),
        }
        configured = route_credentials.get(route_name)
        key_env = (
            configured[0]
            if configured and configured[1]
            else "OPENROUTER_API_KEY"
        )
        if self._sage:
            key_env = "RAMS_MODEL_EGRESS_CALLER_TOKEN"
        credential_source = f"{route_name}:{key_env}"
        logged_sources: set[str] = getattr(self, "_logged_credential_sources", set())
        if credential_source not in logged_sources:
            logged_sources.add(credential_source)
            self._logged_credential_sources = logged_sources
            logger.info(
                "ai.credential.verified repo=RAMS route=%s key_env=%s status=used-successfully",
                route_name,
                key_env,
            )
        self._record_usage(data, requested_model, duration)
        return content

    def _record_usage(
        self, data: Mapping[str, Any], requested_model: str, duration: float
    ) -> None:
        usage = data.get("usage")
        usage_map = usage if isinstance(usage, Mapping) else {}
        actual_model = str(data.get("model") or requested_model)
        prompt_details = usage_map.get("prompt_tokens_details")
        prompt_details_map = (
            prompt_details if isinstance(prompt_details, Mapping) else {}
        )
        completion_details = usage_map.get("completion_tokens_details")
        completion_details_map = (
            completion_details if isinstance(completion_details, Mapping) else {}
        )
        prompt_tokens = self._safe_int(usage_map.get("prompt_tokens"))
        completion_tokens = self._safe_int(usage_map.get("completion_tokens"))
        reasoning_tokens = self._safe_int(
            usage_map.get("reasoning_tokens")
            or completion_details_map.get("reasoning_tokens")
        )
        cached_tokens = self._safe_int(
            usage_map.get("cached_tokens") or prompt_details_map.get("cached_tokens")
        )
        provider = str(data.get("provider") or "").strip()
        cost_raw = usage_map.get("cost", data.get("cost", 0.0))
        try:
            cost = float(cost_raw or 0.0)
        except (TypeError, ValueError):
            cost = 0.0
        with self._usage_lock:
            self._usage["requests"] += 1
            self._usage["promptTokens"] += prompt_tokens
            self._usage["completionTokens"] += completion_tokens
            self._usage["reasoningTokens"] += reasoning_tokens
            self._usage["cachedTokens"] += cached_tokens
            self._usage["cost"] = round(float(self._usage["cost"]) + cost, 10)
            premium = (
                is_premium_model(requested_model)
                or requested_model in self._cfg.rms_model_governance_premium_models
            )
            if premium:
                self._usage["premiumRequests"] += 1
            models = self._usage["models"]
            if isinstance(models, dict):
                item = models.setdefault(
                    actual_model,
                    {
                        "requests": 0,
                        "promptTokens": 0,
                        "completionTokens": 0,
                        "reasoningTokens": 0,
                        "cachedTokens": 0,
                        "cost": 0.0,
                        "durationSeconds": 0.0,
                        "premiumRequests": 0,
                    },
                )
                item["requests"] += 1
                item["promptTokens"] += prompt_tokens
                item["completionTokens"] += completion_tokens
                item["reasoningTokens"] += reasoning_tokens
                item["cachedTokens"] += cached_tokens
                item["cost"] = round(float(item["cost"]) + cost, 10)
                item["durationSeconds"] = round(
                    float(item["durationSeconds"]) + duration, 4
                )
                if premium:
                    item["premiumRequests"] += 1
            providers = self._usage["providers"]
            if provider and isinstance(providers, dict):
                providers[provider] = int(providers.get(provider, 0)) + 1
        if self._cfg.rms_openrouter_log_usage:
            cost_text = f" cost={cost:.8f}" if self._cfg.rms_openrouter_log_cost else ""
            logger.info(
                "model_router: model=%s prompt_tokens=%d completion_tokens=%d duration=%.3fs%s",
                actual_model,
                prompt_tokens,
                completion_tokens,
                duration,
                cost_text,
            )

    @staticmethod
    def _safe_int(value: object) -> int:
        """Coerce optional OpenRouter usage values without breaking a run report."""
        if not isinstance(value, (str, bytes, bytearray, int, float)):
            return 0
        try:
            return int(value or 0)
        except (TypeError, ValueError, OverflowError):
            return 0

    def _mark_fallback(self) -> None:
        with self._usage_lock:
            self._usage["fallbacks"] += 1

    def _mark_json_recovery(self) -> None:
        with self._usage_lock:
            self._usage["jsonModeRecoveries"] += 1

    def _get_sync_client(self) -> httpx.Client:
        if self._sync_client is None:
            with self._client_lock:
                if self._sync_client is None:
                    self._sync_client = (httpx.Client(timeout=self._timeout, limits=self._limits,
                                      trust_env=False, follow_redirects=False)
                                         if self._sage else httpx.Client(timeout=self._timeout, limits=self._limits))
        return self._sync_client

    def _get_async_client(self) -> httpx.AsyncClient:
        if self._async_client is None:
            with self._client_lock:
                if self._async_client is None:
                    self._async_client = (httpx.AsyncClient(timeout=self._timeout, limits=self._limits,
                                      trust_env=False, follow_redirects=False)
                                         if self._sage else httpx.AsyncClient(timeout=self._timeout, limits=self._limits))
        return self._async_client

    def close(self) -> None:
        client = self._sync_client
        self._sync_client = None
        if client is not None:
            client.close()

    async def aclose(self) -> None:
        async_client = self._async_client
        self._async_client = None
        if async_client is not None:
            await async_client.aclose()
        self.close()
