#!/usr/bin/env python3
"""Emit a redacted lifecycle evidence record; unknown is never interpreted as pass."""
from __future__ import annotations
import argparse
import json
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from datetime import datetime, timezone
from maintenance_operation_evidence import collect_maintenance_operations
STATUSES = {"pass", "fail", "running", "unknown", "not_applicable"}
FINAL = {"GREEN", "RECOVERING", "REVIEW_REQUIRED", "SERVICE_BLOCKED", "UNKNOWN"}
FIELDS = [
    "repository", "pr_number", "head_sha", "merge_sha", "trigger_actor",
    "ci_gate", "autofix_used", "socket_status", "codeql_status",
    "gitleaks_status", "trivy_status", "codecov_status", "dast_status", "security_coverage_status", "private_api_security",
    "kilo_triggered", "kilo_trigger_reason", "repair_provider", "fallback_used",
    "fallback_reason", "repair_attempts",
    "merged", "deployment_status", "deployed_sha", "deployment_verified",
    "human_hold", "failure_class", "final_state", "started_at", "completed_at",
]
# Security coverage is folded into security_coverage_status, so dast_status is
# deliberately excluded from the GREEN/complete tuple. Keeping one tuple here
# prevents lifecycle_complete and lifecycle_final_state from drifting apart.
STATUS_FIELDS = (
    "ci_gate", "socket_status", "codeql_status", "gitleaks_status",
    "trivy_status", "codecov_status", "security_coverage_status", "deployment_status",
)

def iso(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except ValueError:
        return None


class EvidenceUnavailable(Exception):
    """Metadata was absent, ambiguous, or outside the bounded read budget."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args):
        return None


def result_status(item):
    if not isinstance(item, dict):
        return "unknown"
    if item.get("status") != "completed":
        return "running" if item.get("status") in {"requested", "queued", "in_progress", "waiting", "pending"} else "unknown"
    conclusion = item.get("conclusion")
    return "pass" if conclusion == "success" else "fail" if conclusion in {"failure", "timed_out", "action_required", "startup_failure"} else "unknown"


def combine_statuses(values):
    if "fail" in values:
        return "fail"
    if "running" in values:
        return "running"
    return "pass" if values and all(value == "pass" for value in values) else "unknown"


def private_api_security_status(boundary, full_scan, evidence_run_id=None):
    run_id = str(evidence_run_id) if evidence_run_id is not None else None
    return {
        "boundary": boundary if boundary in STATUSES else "unknown",
        "isolatedFullScan": full_scan if full_scan in STATUSES else "unknown",
        "evidenceRunId": run_id,
        "scope": "isolated fixture; not live ingress evidence" if run_id is not None else "not collected",
    }


def empty_private_api_security():
    return private_api_security_status("unknown", "unknown")


def security_coverage_status(dast_status, private_api_security):
    """Require public DAST or both traceable private checks; never conflate their scope."""
    if dast_status in {"pass", "fail", "running"}:
        return dast_status
    if dast_status != "not_applicable" or not isinstance(private_api_security, dict):
        return "unknown"
    boundary = private_api_security.get("boundary", "unknown")
    scan = private_api_security.get("isolatedFullScan", "unknown")
    run_id = private_api_security.get("evidenceRunId")
    if boundary == "pass" and scan == "pass" and not (
        isinstance(run_id, str) and re.fullmatch(r"[0-9]+", run_id)
    ):
        return "unknown"
    return combine_statuses([boundary, scan])


def private_api_evidence_from_runs(target_sha, slug, branch, runs, jobs_for_run):
    """Read same-SHA CI evidence; a newer failed scan overrides older passes."""
    if not isinstance(runs, list) or any(not isinstance(row, dict) for row in runs):
        raise EvidenceUnavailable()
    rows = [row for row in runs if row.get("head_sha") == target_sha
            and row.get("head_branch") == branch
            and isinstance(row.get("head_repository"), dict)
            and row["head_repository"].get("full_name") == slug
            and str(row.get("path", "")).split("@", 1)[0] == ".github/workflows/ci.yml"
            and row.get("name") == "CI"
            and row.get("event") != "pull_request"
            and row.get("status") == "completed"]
    rows = sorted(rows, key=lambda row: (int(row.get("run_number") or 0),
                   int(row.get("run_attempt") or 0), int(row.get("id") or 0)), reverse=True)[:10]
    latest_observation = None
    for run in rows:
        run_id = run.get("id")
        if not (isinstance(run_id, int) or isinstance(run_id, str) and run_id.isdigit()):
            raise EvidenceUnavailable()
        payload = jobs_for_run(run)
        if not isinstance(payload, dict):
            raise EvidenceUnavailable()
        jobs = payload.get("jobs")
        if not isinstance(jobs, list) or len(jobs) >= 100 or any(not isinstance(job, dict) for job in jobs):
            raise EvidenceUnavailable()
        matching = [job for job in jobs if job.get("name") == "Docker runtime and API smoke"
                    and job.get("head_sha") == target_sha]
        job = max(matching, key=lambda item: int(item.get("id") or 0), default=None)
        steps = job.get("steps", []) if job else []
        if not isinstance(steps, list) or any(not isinstance(item, dict) for item in steps):
            raise EvidenceUnavailable()
        boundary = result_status(next((item for item in steps
            if item.get("name") == "Boot API and verify isolated private security boundary"), None))
        scan = result_status(next((item for item in steps
            if item.get("name") == "Run isolated ZAP full scan"), None))
        observation = private_api_security_status(boundary, scan, run_id)
        # Any observed scan failure is a hard failure, even if an older exact-SHA
        # run passed. A skipped/newer normal CI run may still use older exact-SHA
        # positive scan evidence because the target bytes are identical.
        if scan == "fail":
            return observation
        if (result_status(run) == "pass" and result_status(job) == "pass"
                and boundary == "pass" and scan == "pass"):
            return observation
        if latest_observation is None:
            latest_observation = observation
    return latest_observation or empty_private_api_security()


def lifecycle_complete(record):
    return all(record.get(field) == "pass" for field in STATUS_FIELDS)


def lifecycle_final_state(record, fields=None, security_status="unknown"):
    """Keep lifecycle GREEN fail-closed across public or private security coverage.

    ``fields`` is accepted for callers of the previous signature. The canonical
    ``STATUS_FIELDS`` tuple is authoritative for every transition so
    ``lifecycle_complete`` and the persisted ``final_state`` cannot drift;
    ``dast_status`` is folded into ``security_coverage_status``.
    """
    coverage = record.get("security_coverage_status", "unknown")
    failed = [field for field in STATUS_FIELDS if record.get(field) == "fail"]
    if security_status == "fail":
        failed.append("Trivy, Gitleaks and actionlint")
    record["failed_check"] = ", ".join(failed) or None
    if failed:
        record["final_state"] = "SERVICE_BLOCKED"
        record["failure_class"] = "check_failed"
    elif all(record.get(field) == "pass" for field in STATUS_FIELDS) and coverage == "pass":
        record["final_state"] = "GREEN"
        record["failure_class"] = None
    elif coverage == "running" or any(record.get(field) == "running" for field in STATUS_FIELDS):
        record["final_state"] = "RECOVERING"
        record["failure_class"] = "incomplete_evidence"
    return record["final_state"]


def collect_current_evidence(record):
    """Read exact-current-head metadata; unavailable evidence stays unknown."""
    slug = os.environ.get("GITHUB_REPOSITORY", "")
    credential = os.environ.get("GH_TOKEN", "")
    if not credential or not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", slug):
        return
    if slug.rsplit("/", 1)[-1] != record["repository"]:
        return
    deadline = time.monotonic() + 100
    opener = urllib.request.build_opener(NoRedirect())
    base = f"https://api.github.com/repos/{slug}"

    def read(path):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise EvidenceUnavailable()
        request = urllib.request.Request(base + path, headers={
            "Authorization": f"Bearer {credential}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        try:
            with opener.open(request, timeout=min(10, remaining)) as response:
                body = response.read(4_000_001)
            if len(body) > 4_000_000:
                raise EvidenceUnavailable()
            return json.loads(body)
        except (OSError, ValueError) as exc:
            raise EvidenceUnavailable() from exc

    def check(name, app):
        query = urllib.parse.urlencode({"check_name": name, "filter": "latest", "per_page": 100})
        payload = read(f"/commits/{record['head_sha']}/check-runs?{query}")
        rows = payload.get("check_runs")
        if not isinstance(rows, list) or len(rows) >= 100:
            raise EvidenceUnavailable()
        rows = [row for row in rows if row.get("head_sha") == record["head_sha"]
                and row.get("name") == name and row.get("app", {}).get("slug") == app]
        latest = max(rows, key=lambda row: int(row.get("id") or 0), default=None)
        return result_status(latest)

    def coverage():
        payload = read(f"/commits/{record['head_sha']}/status?per_page=100")
        rows = payload.get("statuses")
        if payload.get("sha") != record["head_sha"] or not isinstance(rows, list) or len(rows) >= 100:
            raise EvidenceUnavailable()
        rows = [row for row in rows if row.get("context") == "codecov/project"]
        latest = max(rows, key=lambda row: int(row.get("id") or 0), default=None)
        if latest is None:
            return check("codecov/project", "codecov")
        return {"success": "pass", "failure": "fail", "error": "fail", "pending": "running"}.get(latest.get("state"), "unknown")

    def workflow(filename, branch, names, step=None, artifact=None):
        query = urllib.parse.urlencode({"head_sha": record["head_sha"], "branch": branch, "per_page": 100})
        payload = read(f"/actions/workflows/{filename}/runs?{query}")
        rows = payload.get("workflow_runs")
        if not isinstance(rows, list) or len(rows) >= 100:
            raise EvidenceUnavailable()
        rows = [row for row in rows if row.get("head_sha") == record["head_sha"]
                and row.get("head_branch") == branch
                and row.get("head_repository", {}).get("full_name") == slug
                and str(row.get("path", "")).split("@", 1)[0] == f".github/workflows/{filename}"
                and row.get("event") != "pull_request"]
        latest = max(rows, key=lambda row: (int(row.get("run_number") or 0),
                     int(row.get("run_attempt") or 0), int(row.get("id") or 0)), default=None)
        if latest and artifact:
            # A downstream run's head_sha is its execution revision, not necessarily
            # its verified source. Trusted workflows name their retained evidence
            # with the actual target SHA (including workflow_dispatch overrides).
            payload = read(f"/actions/runs/{latest['id']}/artifacts?per_page=100")
            artifacts = payload.get("artifacts")
            if not isinstance(artifacts, list) or len(artifacts) >= 100:
                raise EvidenceUnavailable()
            if not any(item.get("name") == f"{artifact}-{record['head_sha']}"
                       and item.get("expired") is False for item in artifacts):
                return "unknown"
        status = result_status(latest)
        if status != "pass":
            return status
        payload = read(f"/actions/runs/{latest['id']}/jobs?filter=latest&per_page=100")
        jobs = payload.get("jobs")
        if not isinstance(jobs, list) or len(jobs) >= 100:
            raise EvidenceUnavailable()
        statuses = []
        for name in names:
            matching = [job for job in jobs if job.get("name") == name and job.get("head_sha") == record["head_sha"]]
            job = max(matching, key=lambda row: int(row.get("id") or 0), default=None)
            statuses.append(result_status(job))
            if step and name == "OWASP ZAP full active scan":
                steps = job.get("steps", []) if job else []
                statuses.append(result_status(next((item for item in steps if item.get("name") in step), None)))
        return combine_statuses(statuses)

    def private_api_security():
        query = urllib.parse.urlencode({"head_sha": record["head_sha"], "branch": branch, "per_page": 100})
        payload = read(f"/actions/workflows/ci.yml/runs?{query}")
        rows = payload.get("workflow_runs")
        if not isinstance(rows, list) or len(rows) >= 100:
            raise EvidenceUnavailable()
        return private_api_evidence_from_runs(record["head_sha"], slug, branch, rows,
            lambda run: read(f"/actions/runs/{run['id']}/jobs?filter=latest&per_page=100"))

    fields = ("ci_gate", "socket_status", "codeql_status", "gitleaks_status",
              "trivy_status", "codecov_status", "security_coverage_status", "dast_status", "deployment_status")
    try:
        repository = read("")
        branch = repository.get("default_branch")
        if repository.get("full_name") != slug or not isinstance(branch, str) or not branch:
            raise EvidenceUnavailable()
        head_path = "/commits/" + urllib.parse.quote(branch, safe="")
        if read(head_path).get("sha") != record["head_sha"]:
            record["failure_class"] = "stale_automation_state"
            return
        checks = {
            "ci_gate": ("ci-gate", "github-actions"),
            "codeql_status": ("CodeQL security alert gate", "github-actions"),
            "socket_status": ("Socket Security: Project Report", "socket-security"),
        }
        for field, (name, app) in checks.items():
            try:
                record[field] = check(name, app)
            except EvidenceUnavailable:
                record[field] = "unknown"
        try:
            record["codecov_status"] = coverage()
        except EvidenceUnavailable:
            record["codecov_status"] = "unknown"
        try:
            security_status = check("Trivy, Gitleaks and actionlint", "github-actions")
        except EvidenceUnavailable:
            security_status = "unknown"
        # A successful combined job proves its scanners passed. A failure
        # could be actionlint or either scanner, so do not invent attribution.
        record["trivy_status"] = "pass" if security_status == "pass" else "unknown"
        record["gitleaks_status"] = record["trivy_status"]
        deployment = (
            ("pages-deployment-watch.yml", ["watch"]) if record["repository"] == "IRS"
            else ("deployed-integration.yml", ["integration", "Deployed integration closure (exact SHA)"])
            if record["repository"] == "AIMS-UI"
            else ("deployed-integration.yml", ["integration"])
            if record["repository"] in {"HIVE-UI", "jonathan-harris-website"}
            else ("koyeb-deployment-watch.yml", ["watch"])
        )
        artifact = {
            "AIMS": "aims-deployment-attestation", "HIVE": "hive-deployment-attestation",
            "RAMS": "rams-deployment-evidence", "MAST": "mast-post-deployment-smoke",
            "IRS": "irs-live-target-audit", "AIMS-UI": "deployed-integration-attestation",
            "HIVE-UI": "deployed-integration-attestation", "jonathan-harris-website": "website-deployment-attestation",
        }.get(record["repository"])
        try:
            record["deployment_status"] = workflow(deployment[0], branch, deployment[1], artifact=artifact)
        except EvidenceUnavailable:
            record["deployment_status"] = "unknown"
        if record["repository"] == "RAMS" and os.environ.get("DAST_ENABLED", "false").lower() != "true":
            record["dast_status"] = "not_applicable"
            record["not_applicable_reasons"]["dast_status"] = (
                "Public-origin DAST is retired; exact-main isolated API boundary and ZAP evidence is required."
            )
            try:
                record["private_api_security"] = private_api_security()
            except EvidenceUnavailable:
                record["private_api_security"] = empty_private_api_security()
        else:
            try:
                record["dast_status"] = workflow("dast.yml", branch,
                    ["OWASP ZAP full active scan", "Persist evidence with R2 environment credentials"],
                    step=("Run OWASP ZAP full scan", "Run authorised ZAP full scan"))
            except EvidenceUnavailable:
                record["dast_status"] = "unknown"
        # Recheck after the snapshot so a branch move cannot produce current green evidence.
        if read(head_path).get("sha") != record["head_sha"]:
            for field in fields:
                record[field] = "unknown"
            record["private_api_security"] = empty_private_api_security()
            record["failure_class"] = "stale_automation_state"
            return
    except (EvidenceUnavailable, TypeError, KeyError, AttributeError):
        for field in fields:
            record[field] = "unknown"
        record["private_api_security"] = empty_private_api_security()
        record["failure_class"] = "evidence_unavailable"
        return
    record["completed_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    record["deployed_sha"] = record["head_sha"] if record["deployment_status"] == "pass" else None
    record["deployment_verified"] = record["deployment_status"] == "pass"
    record["security_coverage_status"] = security_coverage_status(record["dast_status"], record["private_api_security"])
    lifecycle_final_state(record, security_status)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository", required=True)
    parser.add_argument("--head-sha", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--pr-number")
    parser.add_argument("--trigger-actor")
    parser.add_argument("--source-workflow")
    parser.add_argument("--source-conclusion")
    parser.add_argument("--started-at")
    parser.add_argument("--completed-at")
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-fA-F]{40}", args.head_sha):
        raise SystemExit("head SHA must be 40 hexadecimal characters")
    conclusion = args.source_conclusion
    allowed = {"success", "failure", "cancelled", "skipped", "timed_out", "action_required"}
    record = {field: None for field in FIELDS}
    record.update(
        repository=args.repository,
        repository_slug=os.environ.get("GITHUB_REPOSITORY") or None,
        pr_number=int(args.pr_number) if args.pr_number and args.pr_number.isdigit() else None,
        head_sha=args.head_sha.lower(),
        trigger_actor=args.trigger_actor,
        source_workflow=args.source_workflow,
        source_workflow_conclusion=conclusion if conclusion in allowed else "unknown",
        ci_gate="unknown",
        autofix_used=None,
        socket_status="unknown",
        codeql_status="unknown",
        gitleaks_status="unknown",
        trivy_status="unknown",
        codecov_status="unknown",
        dast_status="unknown",
        security_coverage_status="unknown",
        private_api_security=empty_private_api_security(),
        kilo_triggered=None,
        kilo_trigger_reason=None,
        repair_provider=None,
        fallback_used=None,
        fallback_reason=None,
        repair_attempts=0,
        merge_authority="github_native_auto_merge",
        github_auto_merge_enabled=None,
        github_auto_merge_queued=None,
        merged=None,
        deployment_status="unknown",
        deployed_sha=None,
        deployment_verified=None,
        deployment_not_applicable_reason=None,
        not_applicable_reasons={},
        human_hold=None,
        failure_class="incomplete_evidence",
        failed_check=None,
        proposed_solution=None,
        repair_prompt=None,
        risk_impact=None,
        final_state="UNKNOWN",
        started_at=iso(args.started_at),
        completed_at=iso(args.completed_at),
    )
    collect_current_evidence(record)
    collect_maintenance_operations(record)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"record": "written", "repository": args.repository,
                      "final_state": record["final_state"],
                      "complete": lifecycle_complete(record)}))


if __name__ == "__main__":
    main()
