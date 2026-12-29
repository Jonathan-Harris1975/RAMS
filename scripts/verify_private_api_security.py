"""Verify exact production API boundary on a disposable loopback-only RAMS fixture.

This is deliberately not a live probe or a replacement for origin-denial evidence.
It accepts no target URL and sends no authorised writer requests.
"""
from __future__ import annotations

import http.client
import json
import os
from typing import Any

PORT = 8000
PIPELINES = ("website", "seo-aeo-geo", "mobile-ux", "on-brand", "content")
HEADERS = {
    "cache-control": "no-store",
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "content-security-policy": "default-src 'none'; frame-ancestors 'none'",
    "x-robots-tag": "noindex, nofollow, noarchive",
}
READ_PATHS = (
    "/readyz", "/readiness", "/ops/warmup", "/ops/excellence", "/admin/lifecycle",
    "/reports/dry-run", "/reports/dry-run/website", "/reports/dry-run/website/latest",
    "/reports/dry-run/website/synthetic", "/reports/website", "/reports/website/latest",
    "/reports/website/synthetic", "/remediation/website/synthetic",
    "/operations/" + "a" * 64,
)
REPLACEMENT = {
    "repository": "synthetic/fixture", "batchId": "a" * 64, "planDigest": "b" * 64,
    "providerReservationDigest": "c" * 64, "sourceFindingIds": ["synthetic"],
    "replacementPr": 1, "replacementHeadSha": "d" * 40,
}
DRAIN = {"action": "acquire", "token": "a" * 32, "bootId": "b" * 32}


def request(method: str, path: str, bearer: str | None = None,
            payload: dict[str, Any] | None = None, *, spoof: bool = False) -> tuple[int, dict[str, Any]]:
    headers = {"Accept": "application/json"}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    if spoof:
        headers["X-Forwarded-For"] = "127.0.0.1"
        headers["X-Forwarded-Proto"] = "https"
    encoded = None
    if payload is not None:
        encoded = json.dumps(payload)
        headers["Content-Type"] = "application/json"
    # http.client does not follow redirects. The destination is intentionally fixed.
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=5)
    try:
        conn.request(method, path, body=encoded, headers=headers)
        response = conn.getresponse()
        raw = response.read(128 * 1024)
        for key, expected in HEADERS.items():
            if response.getheader(key) != expected:
                raise AssertionError(f"{method} {path} missing security header {key}")
        if response.status == 401 and path != "/admin/lifecycle/power-gate" and response.getheader("www-authenticate") != "Bearer":
            raise AssertionError(f"{method} {path} invalid authentication challenge")
        return response.status, json.loads(raw)
    finally:
        conn.close()


def verify(api_token: str, power_token: str) -> int:
    if min(len(api_token), len(power_token)) < 32 or api_token == power_token:
        raise ValueError("Distinct ephemeral fixture credentials are required")
    probes = 0

    def check(method: str, path: str, expected: int, bearer: str | None = None,
              payload: dict[str, Any] | None = None, *, spoof: bool = False) -> dict[str, Any]:
        nonlocal probes
        status, result = request(method, path, bearer, payload, spoof=spoof)
        if status != expected:
            raise AssertionError(f"{method} {path}: expected HTTP {expected}, observed {status}")
        if expected == 401 and result != {"error": "unauthorized"}:
            raise AssertionError(f"{method} {path}: unauthorised result exposes extra details")
        probes += 1
        return result

    for path in ("/", "/health", "/livez"):
        health = check("GET", path, 200)
        if "dependencies" in health or health.get("status") != "ok":
            raise AssertionError("Liveness leaks protected dependency details")
    for path in ("/docs", "/redoc", "/openapi.json"):
        check("GET", path, 404)

    for path in READ_PATHS:
        check("GET", path, 401)
        check("GET", path, 401, "invalid-synthetic-bearer", spoof=True)

    # These are valid-shaped unauthorised requests to the disposable fixture, never
    # a live system, and never use the correct credential. Dry-run-only config and
    # unavailable local fixture dependencies provide a second independent boundary.
    writers = [("POST", f"/rebuild/{pipeline}/run", {"dry_run": True}) for pipeline in PIPELINES]
    writers.extend((
        ("POST", "/admin/lifecycle/maintenance", {"on": True, "reason": "synthetic"}),
        ("POST", "/remediation/website/synthetic/replacement", REPLACEMENT),
        ("POST", "/remediation/content/synthetic/replacement", REPLACEMENT),
    ))
    for method, path, payload in writers:
        check(method, path, 401, payload=payload)
        check(method, path, 401, "invalid-synthetic-bearer", payload, spoof=True)

    check("GET", "/admin/lifecycle/power-gate", 401)
    check("GET", "/admin/lifecycle/power-gate", 401, api_token)
    check("POST", "/admin/lifecycle/power-gate", 401, api_token, DRAIN)
    check("GET", "/admin/lifecycle", 401, power_token)
    check("GET", "/admin/lifecycle/power-gate", 409, power_token)
    # Successful ordinary credential readbacks; no authenticated POST.
    lifecycle = check("GET", "/admin/lifecycle", 200, api_token)
    if lifecycle.get("maintenance", {}).get("on") is not False:
        raise AssertionError("Unauthorised write probes altered fixture maintenance state")
    readiness = check("GET", "/readyz", 503, api_token)
    if readiness.get("status") != "degraded" or readiness.get("dependencies", {}).get("r2_verified"):
        raise AssertionError("The isolated fixture must never report provider readiness")
    health = check("GET", "/livez", 200)
    if set(health.get("pipelines", {}).values()) != {"idle"}:
        raise AssertionError("Unauthorised probes must not admit work")
    return probes


if __name__ == "__main__":
    count = verify(os.environ["RAMS_CI_SYNTHETIC_API_TOKEN"], os.environ["RAMS_CI_SYNTHETIC_POWER_TOKEN"])
    print(json.dumps({"privateApiBoundary": "passed", "probes": count, "target": "isolated-loopback"}))
