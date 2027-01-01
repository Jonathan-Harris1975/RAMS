"""Durable audit work dispatch and exact-commit completion reconciliation.

RAMS does not edit target repositories. A trusted target-repository workflow
owns the provider handoff; native branch/PR automation owns publication/merge.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from datetime import datetime
from typing import Any, Callable
from urllib.parse import quote

import httpx

from repo_mgmt.github_pr import GitHubPullRequestError, parse_github_repo
from repo_mgmt.issue_normaliser import website_rendered_header_scope
from repo_mgmt.sage_website_egress import website_release_sha

_LOCKS = {pipeline: threading.RLock() for pipeline in ("website", "content")}
_SHA = re.compile(r"[0-9a-f]{40}")
_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_REQUIRED = {
    "website": {"Production readiness", "CodeQL", "Security and repository quality", "Item 6 hardening"},
    "content": {"AIMS CI", "CodeQL", "Security and repository quality", "Item 6 hardening"},
}
_DEPLOYMENT = {"website": "Website deployed integration", "content": "Koyeb production deployment watch"}
_WORKFLOW_FILES = {
    "AIMS CI": "ci.yml",
    "Production readiness": "production-readiness.yml",
    "CodeQL": "codeql.yml",
    "Security and repository quality": "security.yml",
    "Item 6 hardening": "item6-hardening.yml",
    "Website deployed integration": "deployed-integration.yml",
    "Koyeb production deployment watch": "koyeb-deployment-watch.yml",
}
_CHECK_EVENTS = {"pull_request", "push", "workflow_run", "workflow_dispatch"}
_DEPLOYMENT_EVENTS = {"workflow_run", "push", "workflow_dispatch"}


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def prefix(cfg: Any, pipeline: str, run_id: str) -> str:
    if pipeline not in _REQUIRED or not _ID.fullmatch(run_id):
        raise ValueError("invalid audit work identity")
    return f"{cfg.rms_report_prefix}/remediation/{pipeline}/{run_id}"


def protected(path: str) -> bool:
    parts = path.lower().split("/")
    basename = parts[-1]
    return (not path or path.startswith("/") or ".." in parts or "\\" in path
            or parts[0] in {".github", ".git", ".circleci", ".buildkite", ".gitlab", ".devcontainer",
                            "infra", "infrastructure", "migrations", "db", "database", "k8s", "kubernetes",
                            "helm", "charts", "deploy", "deployment", "terraform", "ansible"}
            or any(p in {"secrets", "credentials", "authentication"} for p in parts)
            or basename in {"package.json", "package-lock.json", "pyproject.toml", "pipfile", "setup.py", "setup.cfg",
                            "jenkinsfile", ".gitlab-ci.yml", "azure-pipelines.yml", "cloudbuild.yaml", "netlify.toml",
                            "vercel.json", "fly.toml", "wrangler.toml", "wrangler.json", "wrangler.jsonc", "koyeb.yaml", "koyeb.yml"}
            or basename.startswith((".env", "dockerfile", "containerfile", "docker-compose", "requirements"))
            or basename.endswith((".lock", ".env", ".sql", ".tf", ".tfvars")))


class AuditRemediation:
    def __init__(self, cfg: Any, r2: Any, github: Callable[..., Any] | None = None, live_revision: Callable[..., str | None] | None = None):
        self.cfg, self.r2 = cfg, r2
        self.github = github or self._github
        self.live_revision = live_revision or self._live_revision

    def _github(self, method: str, path: str, body: Any = None) -> Any:
        if getattr(self.cfg, "rams_github_egress_mode", "legacy") == "sage":
            from repo_mgmt.sage_github_egress import request, sage_github_configured
            if not sage_github_configured(self.cfg):
                raise GitHubPullRequestError("SAGE GitHub identity denied")
            response = request(self.cfg.rams_github_egress_caller_token, method, path,
                               timeout=self.cfg.rms_github_api_timeout_seconds, body=body)
            response.raise_for_status()
            return response.json() if response.content else None
        # All paths originate in configured repository identities, never audit URLs.
        with httpx.Client(timeout=self.cfg.rms_github_api_timeout_seconds, follow_redirects=False) as client:
            response = client.request(method, f"{self.cfg.rms_github_api_base.rstrip('/')}{path}", json=body,
                                      headers={"Authorization": f"Bearer {self.cfg.github_token_value}",
                                               "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
            response.raise_for_status()
            return response.json() if response.content else None

    def _dispatch(self, state: dict[str, Any], batch: dict[str, Any], root: str, repository: str) -> None:
        body = {"event_type": "rams-audit-remediation",
                "client_payload": {"plan_key": batch["planKey"], "repository": repository}}
        if getattr(self.cfg, "rams_github_egress_mode", "legacy") != "sage":
            self.github("POST", f"/repos/{repository}/dispatches", body)
            return
        # Persist uncertain before the POST. A lost response or process crash
        # cannot silently turn back into a new dispatch on a later sweep.
        batch["sageDispatchOutcome"] = "uncertain"
        self.write(f"{root}/state.json", state)
        self.github("POST", f"/repos/{repository}/dispatches", body)
        batch["sageDispatchOutcome"] = "accepted"
        self.write(f"{root}/state.json", state)

    def read(self, key: str) -> dict[str, Any]:
        value = json.loads(self.r2.get_object_limited(self.cfg.r2_bucket_audits, key, self.cfg.rms_report_max_bytes))
        if not isinstance(value, dict):
            raise ValueError("invalid audit work record")
        return value

    def write(self, key: str, value: dict[str, Any], *, create: bool = False) -> bool:
        body = json.dumps(value, sort_keys=True, allow_nan=False).encode()
        if len(body) > self.cfg.rms_report_max_bytes:
            raise ValueError("audit work record exceeds storage budget")
        if create:
            return self.r2.put_object_if_absent(self.cfg.r2_bucket_audits, key, body)
        self.r2.put_object(self.cfg.r2_bucket_audits, key, body, content_type="application/json")
        return True

    def operation_evidence(self, pipeline: str | None, run_id: str | None, audit_key: str | None) -> dict[str, Any] | None:
        """Recover proof of an admitted audit without dispatching or changing storage."""
        if (not isinstance(pipeline, str) or pipeline not in _REQUIRED
                or not isinstance(run_id, str) or not isinstance(audit_key, str) or not audit_key):
            return None
        try:
            state_key = f"{prefix(self.cfg, pipeline, run_id)}/state.json"
            state = self.read(state_key)
            repository = "/".join(parse_github_repo(self.cfg.repo_url_for(pipeline)))
        except (GitHubPullRequestError, KeyError, OSError, ValueError):
            return None
        if (state.get("schemaVersion") != "audit-remediation-run/v1"
                or state.get("pipeline") != pipeline or state.get("runId") != run_id
                or state.get("auditJsonKey") != audit_key or state.get("repository") != repository
                or not re.fullmatch(r"[0-9a-f]{64}", str(state.get("auditDigest") or ""))
                or state.get("status") not in {"pending", "running", "attention_required", "completed"}):
            return None
        return {"remediationStatusUrl": f"/remediation/{pipeline}/{run_id}",
                "remediationStateKey": state_key, "receiptRecoveredFrom": "durable_remediation_state"}

    def status(self, pipeline: str, run_id: str) -> dict[str, Any]:
        """Read status, repairing only the known pre-v2 deferred-guidance mapping."""
        with _LOCKS[pipeline]:
            root = prefix(self.cfg, pipeline, run_id)
            state = self.read(f"{root}/state.json")
            if self._restore_replacements(state, root):
                self.write(f"{root}/state.json", state)
                self._publish_progress(state, root)
            if state.get("classificationCorrection"):
                # Persisted correction and publication are separate writes. Retry
                # interrupted publication even when no new row needs correction.
                self._publish_progress(state, root)
            if (pipeline != "content" or state.get("status") != "attention_required"
                    or state.get("batches") or not state.get("manualReview")):
                return state
            try:
                source = self.read(state["auditJsonKey"])
            except Exception:
                return state  # Unavailable original evidence cannot clear a blocker.
            if (digest(source) != state.get("auditDigest") or source.get("schemaVersion") != "content-audit-report/v2"
                    or source.get("council", {}).get("synthesisState") != "Complete"
                    or source.get("sourceRefresh", {}).get("freshnessLocked") is not True):
                return state
            original = source["council"].get("masterIssueLedger", [])
            remaining, deferred = [], []
            for row in state["manualReview"]:
                matches = [finding for finding in original if isinstance(finding, dict)
                           and finding.get("classification") == "future_guidance"
                           and finding.get("title") == row.get("title")
                           and finding.get("sourceFindingIds") == row.get("sourceFindingIds")
                           and finding.get("exactRemediation") == row.get("requiredOutcome")
                           and finding.get("affectedPaths") == row.get("affectedPaths")]
                if len(matches) == 1:
                    deferred.append({**row, "classification": "future_guidance", "status": "future_guidance",
                                     "allowedFixClass": ""})
                else:
                    remaining.append(row)
            if not deferred:
                return state
            state.update({"manualReview": remaining, "futureGuidance": state.get("futureGuidance", []) + deferred,
                          "classificationCorrection": {"reason": "preserve original deferred content guidance",
                                                       "auditDigest": state["auditDigest"], "count": len(deferred)},
                          "updatedAt": time.time()})
            if not remaining:
                state.update({"status": "completed", "completionBasis": "no mandatory repair; original future guidance retained"})
            self.write(f"{root}/state.json", state)
            self._publish_progress(state, root)
            return state

    def register(self, pipeline: str, run_id: str, audit: dict[str, Any], tasks: list[dict[str, Any]]) -> dict[str, Any]:
        with _LOCKS[pipeline]:
            root = prefix(self.cfg, pipeline, run_id)
            repository = "/".join(parse_github_repo(self.cfg.repo_url_for(pipeline)))
            eligible, blocked, guidance = [], [], []
            for task in tasks:
                row = dict(task)
                if row.get("status") == "routing_required" and row.get("proposedClassification") == "code_fix":
                    paths = row.get("affectedPaths") or []
                    if pipeline == "website" and website_rendered_header_scope(row)[0]:
                        blocked.append({**row, "remediationBlocker": "generated shared-header page is not a repair source"})
                    elif (paths and row.get("sourceFindingIds") and row.get("requiredOutcome")
                            and row.get("acceptanceCriterion") and row.get("verificationMethod")
                            and all(isinstance(p, str) and not protected(p) for p in paths)):
                        eligible.append(row)
                    else:
                        blocked.append({**row, "remediationBlocker": "exact traceable non-protected scope required"})
                elif row.get("classification") == "future_guidance":
                    guidance.append(row)
                else:
                    blocked.append(row)
            batches = []
            for offset in range(0, len(eligible), 5):
                batch_tasks = eligible[offset:offset + 5]
                batch_id = digest({"repository": repository, "audit": audit.get("sourceAuditKey"), "tasks": batch_tasks})
                batches.append({"id": batch_id, "status": "pending", "tasks": batch_tasks,
                                "branch": f"fix/rams-audit-{batch_id[:24]}"})
            record = {"schemaVersion": "audit-remediation-run/v1", "pipeline": pipeline, "runId": run_id,
                      "repository": repository, "auditJsonKey": audit.get("sourceAuditKey"),
                      "auditDigest": digest({k: v for k, v in audit.items() if k != "sourceAuditKey"}),
                      "createdAt": time.time(), "updatedAt": time.time(), "batches": batches,
                      "manualReview": blocked, "futureGuidance": guidance,
                      "status": "pending" if batches else ("attention_required" if blocked else "completed"),
                      "completionBasis": "no actionable findings" if not batches and not blocked else None}
            key = f"{root}/state.json"
            # Publish recovery intent first: a crash may leave an indexed pending
            # registration, but it must never leave undiscoverable mandatory work.
            # Also recreate the index when replaying an existing registration.
            intent = {"stateKey": key, "pipeline": pipeline, "runId": run_id, "registration": record}
            # Budget validation precedes either write. The recovery index carries
            # the complete registration so a crash before state PUT is recoverable.
            if len(json.dumps(intent, sort_keys=True, allow_nan=False).encode()) > self.cfg.rms_report_max_bytes:
                raise ValueError("audit registration exceeds storage budget")
            self.write(f"{self.cfg.rms_report_prefix}/remediation/active/{pipeline}-{run_id}.json", intent, create=True)
            self.write(key, record, create=True)
            return self.reconcile(pipeline, run_id)

    def reconcile(self, pipeline: str, run_id: str) -> dict[str, Any]:
        with _LOCKS[pipeline]:
            root = prefix(self.cfg, pipeline, run_id)
            state = self.read(f"{root}/state.json")
            if self._restore_replacements(state, root):
                self.write(f"{root}/state.json", state)
            if state.get("status") in {"completed", "attention_required"} and not any(
                    b.get("status") != "verified" for b in state.get("batches", [])):
                self._publish_progress(state, root)
                self.r2.delete_object(self.cfg.r2_bucket_audits,
                                      f"{self.cfg.rms_report_prefix}/remediation/active/{pipeline}-{run_id}.json")
                return state
            for batch in state["batches"]:
                if batch["status"] == "verified":
                    continue
                self._batch(state, batch, root)
                break  # one active audit writer per repository, one batch at a time
            if all(b["status"] == "verified" for b in state["batches"]):
                state["status"] = "attention_required" if state["manualReview"] else "completed"
                state["completionBasis"] = (
                    None if state["manualReview"]
                    else "exact-head tests, scoped regression tests, native merge and production verification"
                )
            state["updatedAt"] = time.time()
            self.write(f"{root}/state.json", state)
            self._publish_progress(state, root)
            return state

    def _replacement_binding(self, state: dict[str, Any], batch: dict[str, Any]) -> dict[str, Any]:
        """Bind reconciliation to immutable original work, never a new dispatch."""
        root = prefix(self.cfg, state["pipeline"], state["runId"])
        expected_key = f"{root}/groups/{batch['id']}.json"
        if batch.get("planKey") != expected_key:
            raise ValueError("original audit plan identity mismatch")
        plan = self.read(expected_key)
        expected = {"repository": state["repository"], "pipeline": state["pipeline"],
                    "runId": state["runId"], "batchId": batch["id"],
                    "auditJsonKey": state["auditJsonKey"], "auditDigest": state["auditDigest"]}
        if (any(plan.get(k) != v for k, v in expected.items())
                or plan.get("tasks") != batch.get("tasks")
                or plan.get("branch") != batch.get("branch")
                or plan.get("sourceSha") != batch.get("sourceSha")
                or plan.get("regressionTestPath") != batch.get("regressionTestPath")
                or plan.get("baseBranch") != self.cfg.repo_branch_for(state["pipeline"])):
            raise ValueError("original audit plan changed")
        if digest(self.read(state["auditJsonKey"])) != state["auditDigest"]:
            raise ValueError("original audit source digest mismatch")
        reservation_key = expected_key.removesuffix(".json") + "/provider-reservation.json"
        if not self.r2.object_exists(self.cfg.r2_bucket_audits, reservation_key):
            raise ValueError("original provider reservation is unavailable")
        reservation = self.read(reservation_key)
        if (reservation.get("planKey") != expected_key or reservation.get("repository") != state["repository"]
                or not str(reservation.get("workflowRun") or "").isdigit()):
            raise ValueError("original provider reservation identity mismatch")
        return {**expected, "planKey": expected_key, "planDigest": digest(plan),
                "providerReservationKey": reservation_key, "providerReservationDigest": digest(reservation),
                "sourceFindingIds": sorted({finding for task in batch["tasks"]
                                             for finding in task.get("sourceFindingIds", [])})}

    def _owner_approved_at_merge(self, repository: str, pr: dict[str, Any]) -> bool:
        """Read existing exact-head approval syntax; preserve validity at merge time."""
        def stamp(value: Any) -> float:
            if not isinstance(value, str):
                raise ValueError("approval timestamp unavailable")
            date = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if date.tzinfo is None:
                raise ValueError("approval timestamp must include offset")
            return date.timestamp()
        merged = stamp(pr.get("merged_at"))
        owner, head = repository.split("/", 1)[0], pr["head"]["sha"]
        reviews: list[dict[str, Any]] = []
        comments: list[dict[str, Any]] = []
        for kind, destination in (("reviews", reviews), ("comments", comments)):
            lane = "pulls" if kind == "reviews" else "issues"
            for page in range(1, 11):
                rows = self.github("GET", f"/repos/{repository}/{lane}/{pr['number']}/{kind}?per_page=100&page={page}")
                if not isinstance(rows, list):
                    return False
                destination.extend(row for row in rows if row.get("user", {}).get("login") == owner)
                if len(rows) < 100:
                    break
            else:
                return False
        dated = [(stamp(row.get("submitted_at")), row) for row in reviews if row.get("state") != "PENDING"]
        dated = [(at, row) for at, row in dated if at <= merged]
        latest = max(dated, key=lambda item: item[0], default=None)
        if (latest and 0 <= merged - latest[0] <= 7 * 86400
                and latest[1].get("state") == "APPROVED" and latest[1].get("commit_id") == head):
            return True
        commands = {f"/risk-approve {head}", f"/risk-approve-and-merge {head}"}
        for row in comments:
            if " ".join(str(row.get("body") or "").split()) not in commands:
                continue
            at = stamp(row.get("created_at"))
            # Edited comments cannot retroactively authorise a past merge.
            edited = stamp(row.get("updated_at") or row.get("created_at"))
            if 0 <= merged - at <= 7 * 86400 and edited <= merged and (latest is None or at > latest[0]):
                return True
        return False

    def replace(self, pipeline: str, run_id: str, request: dict[str, Any]) -> dict[str, Any]:
        """Verify a merged replacement without relabelling the original failed PR.

        The authenticated API can request factual reconciliation. Only original
        scope or the existing governed canonical-source mapping is accepted; any
        protected test infrastructure also requires the repository owner's real
        exact-head approval. Caller claims never substitute for GitHub evidence.
        """
        with _LOCKS[pipeline]:
            root = prefix(self.cfg, pipeline, run_id)
            state = self.read(f"{root}/state.json")
            repository = "/".join(parse_github_repo(self.cfg.repo_url_for(pipeline)))
            if state.get("repository") != repository or request.get("repository") != repository:
                raise ValueError("replacement repository mismatch")
            matches = [b for b in state.get("batches", []) if b.get("id") == request.get("batchId")]
            if len(matches) != 1:
                raise ValueError("original batch not found")
            batch = matches[0]
            binding = self._replacement_binding(state, batch)
            if (request.get("planDigest") != binding["planDigest"]
                    or request.get("providerReservationDigest") != binding["providerReservationDigest"]
                    or sorted(request.get("sourceFindingIds", [])) != binding["sourceFindingIds"]
                    or not binding["sourceFindingIds"]):
                raise ValueError("replacement original plan, reservation or findings mismatch")
            number, head = request.get("replacementPr"), request.get("replacementHeadSha")
            if type(number) is not int or not 0 < number <= 1_000_000 or not isinstance(head, str) or not _SHA.fullmatch(head):
                raise ValueError("invalid replacement PR identity")
            proposal = {**binding, "replacementPr": number, "replacementHeadSha": head}
            proposal_digest = digest(proposal)
            receipt_key = batch["planKey"].removesuffix(".json") + "/replacement.json"
            if self.r2.object_exists(self.cfg.r2_bucket_audits, receipt_key):
                saved = self.read(receipt_key)
                if saved.get("proposalDigest") != proposal_digest:
                    raise ValueError("conflicting replacement already recorded")
                self._restore_replacements(state, root)
                self.write(f"{root}/state.json", state)
                self._publish_progress(state, root)
                return state
            if batch.get("status") == "verified" or batch.get("replacementReceipt"):
                raise ValueError("verified work cannot be replaced again")
            original_number = batch.get("pullRequest", {}).get("number")
            if type(original_number) is not int or number == original_number:
                raise ValueError("replacement must differ from the original implementation")
            original = self.github("GET", f"/repos/{repository}/pulls/{original_number}")
            plan = self.read(batch["planKey"])
            if (original.get("state") != "closed" or original.get("merged") is not False
                    or original.get("head", {}).get("ref") != batch["branch"]
                    or original.get("head", {}).get("repo", {}).get("full_name") != repository
                    or original.get("head", {}).get("sha") != batch["pullRequest"]["headSha"]
                    or original.get("base", {}).get("ref") != plan["baseBranch"]):
                raise ValueError("original PR is not the retained closed-unmerged implementation")
            pr = self.github("GET", f"/repos/{repository}/pulls/{number}")
            merged_sha = pr.get("merge_commit_sha", "")
            if (pr.get("merged") is not True or pr.get("head", {}).get("sha") != head
                    or pr.get("head", {}).get("repo", {}).get("full_name") != repository
                    or pr.get("base", {}).get("repo", {}).get("full_name") != repository
                    or pr.get("base", {}).get("ref") != plan["baseBranch"]
                    or not isinstance(merged_sha, str) or not _SHA.fullmatch(merged_sha)):
                raise ValueError("replacement is not merged on the exact reviewed repository head")
            files = self.github("GET", f"/repos/{repository}/pulls/{number}/files?per_page=100")
            if (not isinstance(files, list) or not 1 <= len(files) < 100
                    or type(pr.get("changed_files")) is not int or pr["changed_files"] != len(files)):
                raise ValueError("replacement diff is unavailable or incomplete")
            actual = {row.get("filename") for row in files}
            if (None in actual or len(actual) != len(files)
                    or any(not isinstance(row.get("patch"), str) or not row["patch"].strip()
                           or row.get("status") not in {"added", "modified"} or row.get("previous_filename")
                           for row in files)):
                raise ValueError("replacement requires complete reviewable source diffs")
            for row in files:
                lines = row["patch"].splitlines()
                if (type(row.get("additions")) is not int or type(row.get("deletions")) is not int
                        or row["additions"] != sum(line.startswith("+") for line in lines)
                        or row["deletions"] != sum(line.startswith("-") for line in lines)):
                    raise ValueError("replacement diff patch is truncated or inconsistent")
            canonical, remapped = set(), False
            for task in batch["tasks"]:
                generated, source = website_rendered_header_scope(task) if pipeline == "website" else (False, "")
                paths = {source} if generated and source else set(task.get("affectedPaths", []))
                if generated and not source or not paths or any(protected(path) for path in paths):
                    raise ValueError("replacement canonical scope is ambiguous or protected")
                if not paths & actual:
                    raise ValueError("replacement does not address every mapped finding")
                canonical.update(paths)
                remapped = remapped or generated
            regression = plan["regressionTestPath"]
            if regression not in actual:
                raise ValueError("original finding regression evidence is missing")
            supported_tests = {p for p in actual if isinstance(p, str) and p.startswith(("test/", "tests/"))
                               and ".." not in p.split("/") and "\\" not in p}
            gate_paths = {f".github/workflows/{_WORKFLOW_FILES[name]}" for name in _REQUIRED[pipeline]}
            if not actual <= canonical | supported_tests | gate_paths | {regression}:
                raise ValueError("replacement contains unrelated scope")
            if (remapped or any(protected(path) for path in actual)) and not self._owner_approved_at_merge(repository, pr):
                raise ValueError("canonical scope or protected test infrastructure lacks exact-head owner approval")
            if not self._checks(repository, head, _REQUIRED[pipeline]):
                raise ValueError("replacement required head checks are not verified")
            deployment_check = _DEPLOYMENT[pipeline]
            if not self._checks(repository, merged_sha, {deployment_check}):
                raise ValueError("replacement merge deployment check is not verified")
            # A later revision must retain the repaired source and regression
            # artefacts. CI workflow edits are reviewed/approved at the PR head;
            # they are not deployed website/content artefacts and do not enlarge
            # the existing affected-path ancestry check to unrelated CI changes.
            verification_paths = canonical | supported_tests | {regression}
            live_sha = self.live_revision(repository, pipeline, merged_sha, verification_paths)
            if not isinstance(live_sha, str) or not _SHA.fullmatch(live_sha):
                raise ValueError("replacement deployment does not contain the verified repair")
            # GitHub re-fetch catches head/scope changes during evidence collection.
            current = self.github("GET", f"/repos/{repository}/pulls/{number}")
            if (current.get("head", {}).get("sha") != head or current.get("merge_commit_sha") != merged_sha
                    or current.get("merged") is not True or current.get("base") != pr.get("base")):
                raise ValueError("replacement changed during verification")
            receipt = {"schemaVersion": "audit-remediation-replacement/v1", **proposal,
                       "proposalDigest": proposal_digest, "originalBatch": json.loads(json.dumps(batch)),
                       "originalPullRequest": {"number": original_number, "headSha": original["head"]["sha"],
                                               "state": "closed", "merged": False},
                       "replacementPullRequest": {"number": number, "headSha": head, "mergeSha": merged_sha,
                                                  "url": pr.get("html_url")},
                       "scopeBasis": "governed_canonical_source" if remapped else "original_plan",
                       "changedPaths": sorted(actual), "verificationPaths": sorted(verification_paths),
                       "deployedSha": live_sha, "verifiedAt": time.time(),
                       "verification": {"sourceHeadChecks": sorted(_REQUIRED[pipeline]),
                                        "productionCheck": deployment_check, "deployedSha": live_sha,
                                        "regressionTestPath": regression}}
            if not self.write(receipt_key, receipt, create=True):
                saved = self.read(receipt_key)
                if saved.get("proposalDigest") != proposal_digest:
                    raise ValueError("conflicting replacement won the durable claim")
            self._restore_replacements(state, root)
            self.write(f"{root}/state.json", state)
            self._publish_progress(state, root)
            return state

    def _restore_replacements(self, state: dict[str, Any], root: str) -> bool:
        """Recover a receipt/state partial write without repeating provider work."""
        changed = False
        for batch in state.get("batches", []):
            if not batch.get("planKey"):
                continue
            key = batch["planKey"].removesuffix(".json") + "/replacement.json"
            if not self.r2.object_exists(self.cfg.r2_bucket_audits, key):
                continue
            receipt = self.read(key)
            binding = self._replacement_binding(state, batch)
            proposal = {**binding, "replacementPr": receipt.get("replacementPr"),
                        "replacementHeadSha": receipt.get("replacementHeadSha")}
            replacement = receipt.get("replacementPullRequest", {})
            if (receipt.get("schemaVersion") != "audit-remediation-replacement/v1"
                    or any(receipt.get(k) != v for k, v in binding.items())
                    or receipt.get("proposalDigest") != digest(proposal)
                    or receipt.get("originalPullRequest", {}).get("merged") is not False
                    or replacement.get("number") != proposal["replacementPr"]
                    or replacement.get("headSha") != proposal["replacementHeadSha"]
                    or not _SHA.fullmatch(str(replacement.get("mergeSha") or ""))
                    or not _SHA.fullmatch(str(receipt.get("deployedSha") or ""))):
                raise ValueError("durable replacement receipt does not match original work")
            if batch.get("replacementReceipt") == receipt:
                continue
            batch.update({"status": "verified", "resolutionBasis": "verified_replacement",
                          "replacementReceiptKey": key, "replacementReceipt": receipt,
                          "mergeSha": receipt["replacementPullRequest"]["mergeSha"],
                          "verifiedAt": receipt["verifiedAt"], "verification": receipt["verification"]})
            batch.pop("blocker", None)
            changed = True
        if changed:
            state["updatedAt"] = time.time()
            state["findingDispositions"] = self._finding_dispositions(state)
            if all(b.get("status") == "verified" for b in state.get("batches", [])):
                state["status"] = "attention_required" if state.get("manualReview") else "completed"
                state["completionBasis"] = (None if state.get("manualReview") else
                    "verified original or replacement repairs; historical failures preserved")
        return changed

    @staticmethod
    def _finding_dispositions(state: dict[str, Any]) -> list[dict[str, Any]]:
        """Expose every retained row's outcome without reclassifying old findings."""
        rows = []
        source = {"auditJsonKey": state["auditJsonKey"], "auditDigest": state["auditDigest"]}
        for batch in state.get("batches", []):
            for task in batch["tasks"]:
                rows.append({**source, "rowDigest": digest(task), "sourceFindingIds": task.get("sourceFindingIds", []),
                             "batchId": batch["id"], "status": batch["status"],
                             "resolutionBasis": batch.get("resolutionBasis", "original_plan"),
                             "evidenceKey": batch.get("replacementReceiptKey") or batch.get("planKey")})
        for lane, status in (("manualReview", "manual_review_required"), ("futureGuidance", "future_guidance")):
            for task in state.get(lane, []):
                rows.append({**source, "rowDigest": digest(task), "sourceFindingIds": task.get("sourceFindingIds", []),
                             "status": status, "resolutionBasis": "original_classification_retained",
                             "reason": task.get("remediationBlocker") or
                             ("Unresolved original review; this replacement does not resolve this row."
                              if lane == "manualReview" else "Original deferred guidance retained.")})
        return rows

    def _batch(self, state: dict[str, Any], batch: dict[str, Any], root: str) -> None:
        repository, pipeline = state["repository"], state["pipeline"]
        if batch["status"] == "pending":
            if pipeline == "website" and any(website_rendered_header_scope(row)[0] for row in batch["tasks"]):
                # Pre-existing registrations may predate source ownership checks.
                # Preserve the original task records; do not replace an immutable plan,
                # alter a provider lease, or silently enlarge a persisted batch scope.
                state["manualReview"].extend({
                    **row, "previousBatchId": batch["id"],
                    "remediationBlocker": "persisted batch contains a generated shared-header target; replan against source",
                } for row in batch["tasks"])
                state["batches"].remove(batch)
                return
            base = self.github("GET", f"/repos/{repository}/commits/{quote(self.cfg.repo_branch_for(pipeline), safe='')}")
            sha = base.get("sha", "")
            if not _SHA.fullmatch(sha):
                raise ValueError("target repository exact source SHA unavailable")
            plan_key = f"{root}/groups/{batch['id']}.json"
            test_path = (f"test/rams-audit-{batch['id'][:24]}.test.js" if pipeline == "content"
                         else f"tests/test_rams_audit_{batch['id'][:24]}.py")
            plan = {"schemaVersion": "audit-remediation-task/v1", "repository": repository,
                    "pipeline": pipeline, "runId": state["runId"], "batchId": batch["id"],
                    "auditJsonKey": state["auditJsonKey"], "auditDigest": state["auditDigest"],
                    "sourceSha": sha, "baseBranch": self.cfg.repo_branch_for(pipeline),
                    "branch": batch["branch"], "regressionTestPath": test_path, "tasks": batch["tasks"],
                    "stateKey": f"{root}/state.json", "planKey": plan_key}
            if not self.write(plan_key, plan, create=True):
                plan = self.read(plan_key)
                if pipeline == "website" and any(website_rendered_header_scope(row)[0] for row in plan["tasks"]):
                    state["status"] = "attention_required"
                    batch["blocker"] = "immutable plan targets a generated shared header; replan against source"
                    return
            batch.update({"planKey": plan_key, "sourceSha": plan["sourceSha"], "regressionTestPath": plan["regressionTestPath"],
                          "status": "dispatch_pending", "dispatchRequestedAt": time.time()})
            # Persist before an external event. Duplicate repository events are
            # fenced by the target worker's create-once provider reservation.
            self.write(f"{root}/state.json", state)
            self._dispatch(state, batch, root, repository)
        plan = self.read(batch["planKey"])
        receipt_key = batch["planKey"].removesuffix(".json") + "/dispatch.json"
        try:
            receipt = self.read(receipt_key)
        except Exception:
            receipt = None
        if receipt and receipt.get("status") == "stale" and batch.get("replanAttempts", 0) < 3:
            # A stale-before-handoff receipt is retryable only when no external
            # provider reservation exists. Accepted/uncertain writes stay fenced.
            reservation_key = batch["planKey"].removesuffix(".json") + "/provider-reservation.json"
            if not self.r2.object_exists(self.cfg.r2_bucket_audits, reservation_key):
                attempts = batch.get("replanAttempts", 0) + 1
                new_id = digest({"previousBatch": batch["id"], "replanAttempt": attempts})
                previous = {"id": batch["id"], "planKey": batch["planKey"], "reason": "stale before provider handoff"}
                history = [*batch.get("previousPlans", []), previous]
                tasks = batch["tasks"]
                batch.clear()
                batch.update({"id": new_id, "status": "pending", "tasks": tasks,
                              "branch": f"fix/rams-audit-{new_id[:24]}", "replanAttempts": attempts, "previousPlans": history})
                state["status"] = "pending"
                return
        if receipt and receipt.get("status") in {"rejected", "blocked", "stale"}:
            batch["status"], state["status"] = "attention_required", "attention_required"
            batch["blocker"] = receipt.get("reason") or "provider dispatch rejected"
            return
        configuration_pending = bool(receipt and receipt.get("status") == "configuration_pending")
        if receipt and configuration_pending:
            batch["blocker"] = receipt.get("reason")
            receipt = None  # no external request was reserved; bounded event retries remain safe
        if receipt:
            batch["status"] = "repairing"
        elif time.time() - batch["dispatchRequestedAt"] > 300:
            if (getattr(self.cfg, "rams_github_egress_mode", "legacy") == "sage"
                    and (batch.get("sageDispatchOutcome") != "accepted" or not configuration_pending
                         or self.r2.object_exists(self.cfg.r2_bucket_audits,
                                                  batch["planKey"].removesuffix(".json") + "/provider-reservation.json"))):
                batch["blocker"] = "SAGE dispatch uncertain or unacknowledged; no automatic replay"
                # Read existing PR evidence below; do not issue another event.
            else:
                if pipeline == "website" and any(website_rendered_header_scope(row)[0] for row in plan["tasks"]):
                    state["status"] = "attention_required"
                    batch["blocker"] = "immutable plan targets a generated shared header; replan against source"
                    return
                attempts = batch.get("eventAttempts", 1)
                if attempts >= 5:
                    state["status"], batch["blocker"] = "attention_required", "target workflow did not acknowledge five bounded dispatch events"
                    return
                batch["eventAttempts"], batch["dispatchRequestedAt"] = attempts + 1, time.time()
                self.write(f"{root}/state.json", state)
                self._dispatch(state, batch, root, repository)
        head = quote(repository.split('/')[0] + ':' + batch['branch'], safe='')
        prs = self.github("GET", f"/repos/{repository}/pulls?state=all&head={head}&per_page=10")
        if not isinstance(prs, list) or len(prs) > 1:
            raise ValueError("ambiguous audit implementation PR")
        if not prs:
            if time.time() - state["createdAt"] > 24 * 3600:
                state["status"] = "attention_required"
                batch["blocker"] = "No verified implementation PR; provider handoff must be reconciled before retry"
            return
        pr = self.github("GET", f"/repos/{repository}/pulls/{prs[0]['number']}")
        if (pr.get("head", {}).get("ref") != batch["branch"] or pr.get("base", {}).get("ref") != plan["baseBranch"]
                or pr.get("head", {}).get("repo", {}).get("full_name") != repository):
            raise ValueError("audit implementation identity mismatch")
        batch["pullRequest"] = {"number": pr["number"], "url": pr.get("html_url"), "headSha": pr["head"]["sha"]}
        if not pr.get("merged"):
            state["status"] = "running"
            batch["status"] = "awaiting_merge"
            if pr.get("state") == "closed":
                state["status"], batch["blocker"] = "attention_required", "implementation PR closed without merge"
            return
        files = self.github("GET", f"/repos/{repository}/pulls/{pr['number']}/files?per_page=100")
        if not isinstance(files, list) or len(files) >= 100:
            raise ValueError("unbounded audit implementation file set")
        paths = {p for t in batch["tasks"] for p in t["affectedPaths"]} | {plan["regressionTestPath"]}
        if plan["regressionTestPath"] not in {f.get("filename") for f in files} or any(f.get("filename") not in paths for f in files):
            state["status"], batch["blocker"] = "attention_required", "implementation scope or regression-test evidence missing"
            return
        if not self._checks(repository, pr["head"]["sha"], _REQUIRED[pipeline]):
            batch["status"] = "awaiting_checks"
            return
        merged_sha = pr.get("merge_commit_sha", "")
        if not _SHA.fullmatch(merged_sha):
            raise ValueError("merged SHA missing")
        deployment_check = _DEPLOYMENT[pipeline]
        live_sha = (self.live_revision(repository, pipeline, merged_sha, paths)
                    if self._checks(repository, merged_sha, {deployment_check}) else None)
        if not isinstance(live_sha, str) or not _SHA.fullmatch(live_sha):
            batch["status"] = "awaiting_production_verification"
            return
        batch.pop("blocker", None)
        batch.update({"status": "verified", "mergeSha": merged_sha, "verifiedAt": time.time(),
                      "verification": {"sourceHeadChecks": sorted(_REQUIRED[pipeline]), "productionCheck": deployment_check,
                                       "deployedSha": live_sha, "regressionTestPath": plan["regressionTestPath"]}})
        self.write(batch["planKey"].removesuffix(".json") + "/verified.json",
                   {"schemaVersion": "audit-remediation-verification/v1", "repository": repository,
                    "batchId": batch["id"], "mergeSha": merged_sha, "deployedSha": live_sha,
                    "verifiedAt": batch["verifiedAt"]}, create=True)

    def _publish_progress(self, state: dict[str, Any], root: str) -> None:
        if state.get("status") == "completed":
            self.write(f"{root}/completion.json", {
                "schemaVersion": "audit-remediation-completion/v1", "pipeline": state["pipeline"],
                "runId": state["runId"], "repository": state["repository"], "auditJsonKey": state["auditJsonKey"],
                "completedAt": time.time(), "batches": state["batches"], "manualReview": [],
                "futureGuidance": state.get("futureGuidance", []), "completionBasis": state.get("completionBasis"),
                "findingDispositions": state.get("findingDispositions", []),
            }, create=True)
        key = f"{self.cfg.rms_report_prefix}/{state['pipeline']}/{state['runId']}/report.json"
        try:
            report = self.read(key)
        except Exception:
            return  # initial registration precedes publication of the processing report
        report["remediation"] = state
        report["reportQuality"] = {
            **report.get("reportQuality", {}), "status": state["status"],
            "manualInterventionRequired": state["status"] == "attention_required",
            "operatorNextStep": "No outstanding mandatory repair work." if state["status"] == "completed"
                else "Follow the durable repair ledger; report processing alone is not completion.",
        }
        self.write(key, report)
        latest_key = f"{self.cfg.rms_report_prefix}/{state['pipeline']}/latest.json"
        try:
            latest = self.read(latest_key)
        except Exception:
            return
        if latest.get("runId") == state["runId"]:
            self.write(latest_key, report)

    def _live_revision(self, repository: str, pipeline: str, sha: str, paths: set[str]) -> str | None:
        if pipeline == "website":
            # Fixed governed origin; an audit/model URL cannot choose this probe.
            current = website_release_sha(self.cfg)
        else:
            environment = "production-zeroth-kara/aims"
            deployments = self.github("GET", f"/repos/{repository}/deployments?environment={quote(environment, safe='')}&per_page=100")
            if not isinstance(deployments, list):
                return None
            production = [d for d in deployments if d.get("environment") == environment
                          and d.get("creator", {}).get("login") == "koyeb[bot]"]
            if not production:
                return None
            latest = max(production, key=lambda d: int(d.get("id", 0)))
            statuses = self.github("GET", f"/repos/{repository}/deployments/{latest['id']}/statuses?per_page=10")
            if not isinstance(statuses, list) or not statuses or statuses[0].get("state") != "success":
                return None
            current = latest.get("sha")
        if not isinstance(current, str) or not _SHA.fullmatch(current):
            return None
        if current == sha:
            return current
        # If another healthy revision arrived before the sweeper, only accept
        # it when immutable comparison proves the repair is still present. Do
        # not accept a divergent, reverted, in-scope modified or truncated diff.
        comparison = self.github("GET", f"/repos/{repository}/compare/{sha}...{current}")
        if not isinstance(comparison, dict) or comparison.get("status") != "ahead":
            return None
        base, ahead = comparison.get("merge_base_commit"), comparison.get("ahead_by")
        if not isinstance(base, dict) or base.get("sha") != sha or type(ahead) is not int or ahead < 1:
            return None
        files = comparison.get("files")
        # The Compare API returns at most 300 files per response and provides no
        # total_count equivalent to confirm completeness, so treat 300 as a
        # fail-closed truncation guardrail rather than a complete diff.
        if not isinstance(files, list) or len(files) >= 300:
            return None
        for row in files:
            if not isinstance(row, dict) or not isinstance(row.get("filename"), str) or row["filename"] in paths:
                return None
            previous = row.get("previous_filename")
            if previous is not None and (not isinstance(previous, str) or previous in paths):
                return None
        return current if self._checks(repository, current, {_DEPLOYMENT[pipeline]}) else None

    def _checks(self, repository: str, sha: str, names: set[str]) -> bool:
        # Noisy workflow_run fan-out can fill the global exact-SHA listing
        # before the relevant run is visible. Query the governed workflow file,
        # not same-name lookalikes, separately for each of the required checks.
        if not _SHA.fullmatch(sha) or not names or not names <= _WORKFLOW_FILES.keys():
            return False
        for name in sorted(names):
            workflow = _WORKFLOW_FILES[name]
            events = _DEPLOYMENT_EVENTS if name in _DEPLOYMENT.values() else _CHECK_EVENTS
            response = self.github("GET", f"/repos/{repository}/actions/workflows/{workflow}/runs?head_sha={sha}&per_page=100")
            runs = response.get("workflow_runs") if isinstance(response, dict) else None
            if not isinstance(runs, list) or len(runs) > 100:
                return False
            # A full page is ambiguous unless GitHub confirms the included count.
            total_count = response.get("total_count", len(runs) if len(runs) < 100 else None)
            if type(total_count) is not int or total_count != len(runs):
                return False
            matching = [run for run in runs if run.get("name") == name and run.get("head_sha") == sha
                        and run.get("event") in events and run.get("conclusion") != "skipped"]
            if not matching:
                return False
            latest = max(matching, key=lambda run: (run.get("id", 0), run.get("run_attempt", 0)))
            if latest.get("status") != "completed" or latest.get("conclusion") != "success":
                return False
        return True

    def sweep(self) -> int:
        active = 0
        index = f"{self.cfg.rms_report_prefix}/remediation/active/"
        keys = self.r2.list_objects(self.cfg.r2_bucket_audits, index, max_keys=1000)
        if len(keys) >= 1000:
            raise ValueError("audit active index exceeds bounded sweep; refusing idle certification")
        for key in keys:
            try:
                item = self.read(key)
                root = prefix(self.cfg, item["pipeline"], item["runId"])
                if not self.r2.object_exists(self.cfg.r2_bucket_audits, f"{root}/state.json"):
                    intent = item.get("registration")
                    if not isinstance(intent, dict) or intent.get("pipeline") != item["pipeline"] or intent.get("runId") != item["runId"]:
                        raise ValueError("pending audit registration recovery intent unavailable")
                    self.write(f"{root}/state.json", intent, create=True)
                state = self.reconcile(item["pipeline"], item["runId"])
                if any(b.get("status") != "verified" for b in state.get("batches", [])):
                    active += 1
            except Exception:
                # Uncertain work stays active and cannot authorise power-down.
                active += 1
                continue
        return active
