"""Explicit runtime verification of the retained Website #222 -> #226 repair.

This is a fixed operation, not an administrative API client. The deployment
watch resolves the instance from authenticated Koyeb metadata before exec; this
module independently checks the provider's runtime identity and uses only the
resident credential against the existing loopback API. It never dispatches a
source audit or a repair provider, and never prints response bodies or secrets.
"""
from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import httpx

from repo_mgmt.audit_remediation import digest

RUN_ID = "2026-12-07T21-33-37Z-4cfdf97a151ad75485df2c01c8cf25d5ba401711c152199bc7de13c1516a5c38"
REPOSITORY = "Jonathan-Harris1975/jonathan-harris-website"
ORIGINAL_HEAD = "dcbfa6edc98be3cdd96e77c8f07431c4b0147e75"
MERGE_SHA = "82efb451dd6f0a528847d597b5da3cfb6f8f2b47"
PROPOSAL = {
    "repository": REPOSITORY,
    "batchId": "3d045b1cc384e23c0fa8dc1ffc48e2902dd141aee94b7572ce4f61ad47be9b07",
    "planDigest": "4b98f5e6a1f3cce71820447b21e8474fb916ae9a0a7d11ad427ad458286529bc",
    "providerReservationDigest": "114edc5f53a99ea31c14259d744899dc05622fc71de32029de3bfd48ff7d9114",
    "sourceFindingIds": ["MUX-001"],
    "replacementPr": 226,
    "replacementHeadSha": "e9855796b191d7922730945ffb7263723abaa57a",
}
_SHA = re.compile(r"[0-9a-f]{40}")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_PATH = f"/remediation/website/{RUN_ID}"
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class OperationHeld(ValueError):
    """A fixed public reason, never an upstream exception or response body."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _runtime_binding(expected_sha: str, instance_id: str, regional_id: str,
                     service_id: str, env: Mapping[str, str]) -> None:
    if not _SHA.fullmatch(expected_sha) or any(not _UUID.fullmatch(value) for value in (instance_id, regional_id, service_id)):
        raise OperationHeld("invalid-runtime-binding")
    for name, expected in (("KOYEB_GIT_SHA", expected_sha), ("KOYEB_INSTANCE_ID", instance_id),
                           ("KOYEB_REGIONAL_DEPLOYMENT_ID", regional_id), ("KOYEB_SERVICE_ID", service_id)):
        if env.get(name) != expected:
            raise OperationHeld("runtime-binding-mismatch")


def _state(value: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    if (not isinstance(value, dict) or value.get("schemaVersion") != "audit-remediation-run/v1"
            or value.get("pipeline") != "website" or value.get("runId") != RUN_ID
            or value.get("repository") != REPOSITORY or value.get("status") != "attention_required"
            or not isinstance(value.get("manualReview"), list) or len(value["manualReview"]) != 152
            or not isinstance(value.get("batches"), list) or len(value["batches"]) != 1):
        raise OperationHeld("retained-audit-identity-or-disposition-changed")
    batch = value["batches"][0]
    if (not isinstance(batch, dict) or batch.get("id") != PROPOSAL["batchId"]
            or batch.get("pullRequest", {}).get("number") != 222
            or batch.get("pullRequest", {}).get("headSha") != ORIGINAL_HEAD):
        raise OperationHeld("original-batch-identity-changed")
    return value, batch


def _summary(value: Any) -> dict[str, Any]:
    state, batch = _state(value)
    receipt = batch.get("replacementReceipt")
    result: dict[str, Any] = {
        "runId": RUN_ID, "repository": REPOSITORY, "originalPullRequest": 222,
        "replacementPullRequest": 226, "findingIds": ["MUX-001"],
        "auditStatus": state["status"], "auditComplete": False, "unresolvedManualReview": 152,
        "replacementVerified": False,
    }
    if not receipt:
        if batch.get("status") not in {"awaiting_merge", "attention_required"}:
            raise OperationHeld("original-batch-disposition-changed")
        result["outcome"] = "replacement-not-recorded"
        return result
    if not isinstance(receipt, dict):
        raise OperationHeld("replacement-receipt-invalid")
    original, replacement = receipt.get("originalPullRequest", {}), receipt.get("replacementPullRequest", {})
    verification = receipt.get("verification", {})
    if (receipt.get("schemaVersion") != "audit-remediation-replacement/v1"
            or any(receipt.get(key) != val for key, val in PROPOSAL.items())
            or original.get("number") != 222 or original.get("headSha") != ORIGINAL_HEAD
            or original.get("state") != "closed" or original.get("merged") is not False
            or replacement.get("number") != 226 or replacement.get("headSha") != PROPOSAL["replacementHeadSha"]
            or replacement.get("mergeSha") != MERGE_SHA or batch.get("mergeSha") != MERGE_SHA
            or batch.get("status") != "verified" or batch.get("resolutionBasis") != "verified_replacement"
            or not _SHA.fullmatch(str(receipt.get("deployedSha") or ""))
            or verification.get("deployedSha") != receipt["deployedSha"]
            or verification.get("productionCheck") != "Website deployed integration"
            or not verification.get("regressionTestPath")):
        raise OperationHeld("replacement-receipt-invalid")
    result.update({"outcome": "replacement-verified-audit-still-held", "replacementVerified": True,
                   "originalMerged": False, "mergeSha": MERGE_SHA, "deployedSha": receipt["deployedSha"]})
    return result


def _read_response(response: httpx.Response) -> Any:
    if response.status_code != 200 or len(response.content) > _MAX_RESPONSE_BYTES:
        raise OperationHeld("authenticated-api-evidence-unavailable")
    try:
        return response.json()
    except ValueError:
        raise OperationHeld("authenticated-api-evidence-unavailable") from None


def run_operation(action: str, expected_sha: str = "", instance_id: str = "", regional_id: str = "",
                  service_id: str = "", *, env: Mapping[str, str] | None = None,
                  transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
    """Return bounded evidence; a lost POST response is followed by one GET only."""
    if action not in {"none", "inspect", "verify"}:
        raise OperationHeld("unsupported-operation")
    if action == "none":
        return {"ok": True, "outcome": "not-requested"}
    runtime = os.environ if env is None else env
    _runtime_binding(expected_sha, instance_id, regional_id, service_id, runtime)
    key = runtime.get("RMS_API_KEY", "").strip()
    port = runtime.get("RMS_PORT") or runtime.get("PORT") or "8000"
    if not key or not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise OperationHeld("loopback-authentication-unavailable")
    binding = {"runtimeSha": expected_sha, "instanceId": instance_id, "regionalDeploymentId": regional_id,
               "serviceId": service_id}
    # Proxy and redirect destinations cannot receive the resident bearer key.
    with httpx.Client(base_url=f"http://127.0.0.1:{int(port)}", timeout=httpx.Timeout(300, connect=5),
                      headers={"Authorization": f"Bearer {key}"}, follow_redirects=False,
                      trust_env=False, transport=transport) as client:
        before = _read_response(client.get(_PATH))
        summary = _summary(before)
        if action == "inspect" or summary["replacementVerified"]:
            return {"ok": True, **binding, **summary}
        manual_digest = digest(before["manualReview"])
        guidance_digest = digest(before.get("futureGuidance", []))
        acknowledged = False
        try:
            response = client.post(_PATH + "/replacement", json=PROPOSAL)
            after = _read_response(response)
            acknowledged = True
        except (httpx.HTTPError, OperationHeld):
            # The create-once receipt may already exist after a transport error.
            # Never replay a write within this invocation or infer failure.
            try:
                after = _read_response(client.get(_PATH))
            except (httpx.HTTPError, OperationHeld):
                return {"ok": False, **binding, **summary, "outcome": "verification-uncertain-inspect-only"}
        result = _summary(after)
        if digest(after["manualReview"]) != manual_digest or digest(after.get("futureGuidance", [])) != guidance_digest:
            raise OperationHeld("unrelated-audit-dispositions-changed")
        if not result["replacementVerified"]:
            return {"ok": False, **binding, **result,
                    "outcome": "verification-not-recorded" if acknowledged else "verification-uncertain-inspect-only"}
        return {"ok": True, **binding, **result, "recoveredAfterUncertainResponse": not acknowledged}


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    try:
        if arguments == ["none"]:
            result = run_operation("none")
        elif len(arguments) == 5:
            result = run_operation(*arguments)
        else:
            raise OperationHeld("invalid-operation-arguments")
    except OperationHeld as error:
        # Emit only the local refusal vocabulary, even if a future adapter
        # accidentally wraps an external message in OperationHeld.
        allowed = {"invalid-runtime-binding", "runtime-binding-mismatch", "retained-audit-identity-or-disposition-changed",
                   "original-batch-identity-changed", "original-batch-disposition-changed", "replacement-receipt-invalid",
                   "authenticated-api-evidence-unavailable", "unsupported-operation", "loopback-authentication-unavailable",
                   "unrelated-audit-dispositions-changed", "invalid-operation-arguments"}
        reason = next((value for value in allowed if value == error.reason), "operation-evidence-unavailable")
        result = {"ok": False, "outcome": "held", "reason": reason}
    except Exception:
        # Provider and transport exceptions can include headers, private URLs or
        # raw upstream payloads. Only fixed output belongs in workflow artefacts.
        result = {"ok": False, "outcome": "held", "reason": "operation-evidence-unavailable"}
    print(json.dumps({"event": "website-replacement-operation", "observedAt": datetime.now(UTC).isoformat(),
                      **result}, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
