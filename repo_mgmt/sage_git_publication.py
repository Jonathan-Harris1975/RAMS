"""Durable, single-attempt publication of one validated RAMS QA branch.

The existing audits bucket create-once operations namespace supplies the
admission fence. A new namespaced claim/result schema is additive; an existing
claim, uncertain claim, crash, lost push response or absent ref is never a grant
to send a second mutation. Exact ref readback is the only terminal evidence.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any

import httpx

from repo_mgmt.config import PipelineId, Settings
from repo_mgmt.git_manager import GitManager
from repo_mgmt.sage_github_egress import request, sage_github_configured
from repo_mgmt.sage_git_transport import sage_git_profile

_SHA = re.compile(r"[a-f0-9]{40}")


def _encoded(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(value: Any) -> str:
    return hashlib.sha256(_encoded(value)).hexdigest()


def _exact_record(r2: Any, bucket: str, key: str, record: dict[str, Any]) -> bool:
    try:
        return r2.get_object_limited(bucket, key, 65536) == _encoded(record)
    except Exception:
        return False


def _read_json(cfg: Settings, path: str) -> Any:
    """Read a GitHub JSON payload with bounded retries for transient failures.

    An authoritative 404 is returned immediately. Transport errors, 429 and
    5xx responses are retried within the configured bound. A persisted failure
    is also None, but callers treat it as unverified and never as evidence to
    replay an already claimed publication.
    """
    attempts = max(1, int(cfg.rms_github_api_max_retries)) + 1
    for attempt in range(attempts):
        try:
            response = request(cfg.rams_github_egress_caller_token, "GET", path,
                               timeout=cfg.rms_github_api_timeout_seconds)
        except httpx.HTTPError:
            if attempt == attempts - 1:
                return None
            time.sleep(min(0.05 * (2 ** attempt), 1.0))
            continue
        except Exception:
            return None
        if response.status_code == 404:
            return None
        if response.status_code == 200:
            try:
                return response.json()
            except ValueError:
                if attempt == attempts - 1:
                    return None
                time.sleep(min(0.05 * (2 ** attempt), 1.0))
                continue
        if response.status_code < 500 and response.status_code != 429:
            return None
        if attempt == attempts - 1:
            return None
        time.sleep(min(0.05 * (2 ** attempt), 1.0))
    return None


def _read_main(cfg: Settings, repository: str) -> str | None:
    data = _read_json(cfg, f"/repos/{repository}/commits/main")
    if not isinstance(data, dict):
        return None
    sha = data.get("sha")
    return sha if isinstance(sha, str) and _SHA.fullmatch(sha) else None


def _read_ref(cfg: Settings, repository: str, branch: str) -> str | None:
    data = _read_json(cfg, f"/repos/{repository}/git/ref/heads/{branch}")
    if not isinstance(data, dict):
        return None
    if data.get("ref") != "refs/heads/" + branch:
        return None
    obj = data.get("object")
    if not isinstance(obj, dict) or obj.get("type") != "commit":
        return None
    sha = obj.get("sha")
    return sha if isinstance(sha, str) and _SHA.fullmatch(sha) else None


def _keys(cfg: Settings, repository: str, branch: str) -> tuple[str, str, str]:
    identity = {"namespace": "rams-git-publication/v1", "repository": repository, "branch": branch}
    operation_id = _digest(identity)
    prefix = f"{cfg.rms_report_prefix}/operations/v1/{operation_id}"
    return operation_id, prefix + "/claim.json", prefix + "/result.json"


def _receipt(claim: dict[str, Any]) -> dict[str, Any]:
    return {"schemaVersion": "rams-git-publication-result/v1", "operationId": claim["operationId"],
            "claimDigest": _digest(claim), "repository": claim["repository"], "branch": claim["branch"],
            "headSha": claim["headSha"], "result": "published", "basis": "exact_ref_readback", "replayAllowed": False}


def _record_receipt(r2: Any, bucket: str, result_key: str, receipt: dict[str, Any]) -> bool:
    if _exact_record(r2, bucket, result_key, receipt):
        return True
    try:
        r2.put_object_if_absent(bucket, result_key, _encoded(receipt))
    except Exception:
        pass
    return _exact_record(r2, bucket, result_key, receipt)


def reconcile_existing_publication(cfg: Settings, r2: Any, pipeline: PipelineId, run_id: str,
                                   expected_base: str) -> dict[str, Any] | None:
    """Read-only provider reconciliation of an existing immutable claim.

    Can recover proof after a process crash without a checkout, re-running
    tasks, re-sending the Git push, or creating a PR. Never claims terminal
    pipeline success; caller retains the original operation/report state.
    """
    try:
        if (pipeline not in {"on-brand", "mobile-ux", "seo-aeo-geo"}
                or cfg.rams_git_egress_mode != "sage" or cfg.rams_r2_egress_mode != "sage"
                or cfg.rams_github_egress_mode != "sage" or not sage_github_configured(cfg)
                or cfg.r2_bucket_audits != "audits" or cfg.rms_report_prefix != "qa-suite/reports"
                or not _SHA.fullmatch(expected_base)):
            return None
        profile = sage_git_profile(cfg, pipeline)
        branch = f"rms-qa/{pipeline}/{run_id}"
        if profile is None or not profile.creation_enabled or not profile.branch_allowed(branch):
            return None
        operation_id, claim_key, result_key = _keys(cfg, profile.repository, branch)
        raw_claim = r2.get_object_limited(cfg.r2_bucket_audits, claim_key, 65536)
        claim = json.loads(raw_claim)
        if (raw_claim != _encoded(claim) or not isinstance(claim, dict) or set(claim) != {"schemaVersion", "operationId", "repository", "branch", "pipeline", "runId",
                                                           "baseSha", "headSha", "tasks", "replayAllowed"}
                or claim["schemaVersion"] != "rams-git-publication-claim/v1" or claim["operationId"] != operation_id
                or claim["repository"] != profile.repository or claim["branch"] != branch or claim["pipeline"] != pipeline
                or claim["runId"] != run_id or claim["baseSha"] != expected_base or claim["replayAllowed"] is not False
                or not _SHA.fullmatch(claim["headSha"]) or not isinstance(claim["tasks"], list) or not claim["tasks"]):
            return None
        rows = claim["tasks"]
        for row in rows:
            if (not isinstance(row, dict) or set(row) != {"taskId", "sha", "gateDigest", "validationDigest"}
                    or not isinstance(row["taskId"], str) or not row["taskId"] or len(row["taskId"]) > 512
                    or not _SHA.fullmatch(row["sha"])
                    or not re.fullmatch(r"[a-f0-9]{64}", row["gateDigest"])
                    or not re.fullmatch(r"[a-f0-9]{64}", row["validationDigest"])):
                return None
        if (len({row["taskId"] for row in rows}) != len(rows) or len({row["sha"] for row in rows}) != len(rows)
                or rows[-1]["sha"] != claim["headSha"]):
            return None
        found = _read_ref(cfg, profile.repository, branch)
        if found != claim["headSha"]:
            return None
        if not _record_receipt(r2, cfg.r2_bucket_audits, result_key, _receipt(claim)):
            return None
        return {"status": "published_exact_ref", "repository": profile.repository, "branch": branch,
                "headSha": found, "claimKey": claim_key, "receiptKey": result_key, "replayAllowed": False,
                "pipelineCompletionProven": False}
    except Exception:
        return None


def publish_validated_branch(*, cfg: Settings, r2: Any, git: GitManager, pipeline: PipelineId,
                             run_id: str, branch: str, base_sha: str, tasks: list[dict[str, Any]]) -> str | None:
    """Publish only the exact collectively validated chain; return report error or None."""
    candidates = [task for task in tasks if task.get("commit_sha") or task.get("publicationCommitSha")]
    if not candidates or not cfg.rms_push_enabled:
        return None

    def annotate(outcome: str, *, published: bool = False, durable_key: str | None = None) -> None:
        for task in candidates:
            task["pushed"] = published
            task["publicationOutcome"] = outcome
            if durable_key is not None:
                task["publicationReceiptKey"] = durable_key

    profile = git.sage_profile
    if (cfg.rams_git_egress_mode != "sage" or cfg.rams_r2_egress_mode != "sage" or cfg.rams_github_egress_mode != "sage"
            or not sage_github_configured(cfg) or profile is None or not profile.creation_enabled
            or not profile.branch_allowed(branch) or branch != f"rms-qa/{pipeline}/{run_id}"
            or cfg.r2_bucket_audits != "audits" or cfg.rms_report_prefix != "qa-suite/reports"
            or not _SHA.fullmatch(base_sha)):
        annotate("scope_denied")
        return "SAGE Git publication scope or durable custody denied"
    try:
        rows = []
        for task in candidates:
            sha = task.get("publicationCommitSha")
            gate = task.get("phase4cGate")
            task_id = task.get("taskId")
            if (task.get("classification") != "code_fix" or task.get("status") != "committed"
                    or task.get("commitCreated") is not True or task.get("patchApplied") is not True
                    or task.get("validation_passed") is not True or task.get("reverted") is not False
                    or task.get("pushed") is not False or task.get("publicationOutcome") != "local_validated"
                    or not isinstance(sha, str) or not _SHA.fullmatch(sha)
                    or not isinstance(task.get("commit_sha"), str) or not sha.startswith(task["commit_sha"])
                    or not isinstance(gate, dict) or gate.get("ok") is not True
                    or not isinstance(task.get("validation"), dict) or task["validation"].get("passed") is not True
                    or not isinstance(task_id, str) or not task_id or len(task_id) > 512):
                raise ValueError("unqualified local commit")
            rows.append({"taskId": task_id, "sha": sha, "gateDigest": _digest(gate),
                         "validationDigest": _digest(task.get("validation"))})
        chain = git.validated_commit_sequence(base_sha)
        if (chain != [row["sha"] for row in rows] or len(set(chain)) != len(chain)
                or len({row["taskId"] for row in rows}) != len(rows)
                or git.current_branch() != branch):
            raise ValueError("branch history does not match exact task evidence")
        head_sha = chain[-1]
    except Exception:
        annotate("local_evidence_denied")
        return "SAGE Git publication held: local commit chain or QA evidence not exact"

    # A unique deterministic key namespace prevents all attempts for this
    # branch/run from being confused with ordinary live-operation claims.
    operation_id, claim_key, result_key = _keys(cfg, profile.repository, branch)
    claim = {"schemaVersion": "rams-git-publication-claim/v1", "operationId": operation_id,
             "repository": profile.repository, "branch": branch, "pipeline": pipeline, "runId": run_id,
             "baseSha": base_sha, "headSha": head_sha, "tasks": rows, "replayAllowed": False}
    receipt = _receipt(claim)
    bucket = cfg.r2_bucket_audits
    if len(_encoded(claim)) > 65536:
        annotate("scope_denied")
        return "SAGE Git publication claim exceeds custody bound"

    # Do not reserve or publish a stale source branch. Prior claims may
    # still be reconciled by exact QA ref even if main has since advanced.
    prior = _exact_record(r2, bucket, claim_key, claim)
    if not prior and _read_main(cfg, profile.repository) != base_sha:
        annotate("source_stale_or_unverified")
        return "SAGE Git publication held: protected main no longer matches baseline"
    owned = False
    try:
        if not prior:
            created = r2.put_object_if_absent(bucket, claim_key, _encoded(claim))
            owned = created is True
    except Exception:
        owned = False
    # Even explicit true needs exact readback before the single mutation.
    if not _exact_record(r2, bucket, claim_key, claim):
        annotate("claim_uncertain_or_conflicting")
        return "SAGE Git publication custody uncertain; no mutation was admitted"

    # An already recorded claim is reconciliation-only; never replay.
    if owned:
        annotate("attempt_pending_readback")
        try:
            git.push_branch(branch)
        except Exception:
            pass  # uncertain; exact remote-ref readback is the sole proof.
    if _read_ref(cfg, profile.repository, branch) != head_sha:
        annotate("publication_uncertain_no_replay")
        return "SAGE Git branch publication unverified; retained claim forbids replay"
    # Confirm the deterministic immutable result before exposing pushed=true
    # or creating a PR; if a receipt write is lost, exact readback reconciles.
    if not _record_receipt(r2, bucket, result_key, receipt):
        annotate("remote_head_verified_receipt_unavailable")
        return "SAGE Git exact remote head verified but durable receipt unavailable; PR held"
    annotate("published_exact_ref", published=True, durable_key=result_key)
    return None
