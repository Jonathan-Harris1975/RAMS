from __future__ import annotations

import re
from pathlib import Path


WORKFLOW_PATH = Path(__file__).parents[1] / ".github/workflows/koyeb-deployment-watch.yml"


def _workflow() -> str:
    return WORKFLOW_PATH.read_text(encoding="utf-8")


def _step(text: str, name: str) -> str:
    match = re.search(
        rf"      - name: {re.escape(name)}\n(?P<body>[\s\S]*?)(?=\n      - (?:name:|uses:|if:)|\n\n  [a-zA-Z_]|\Z)",
        text,
    )
    assert match is not None, f"workflow step not found: {name}"
    return match.group("body")


def test_automatic_production_watcher_fails_closed_without_koyeb_configuration() -> None:
    config = _step(_workflow(), "Check Koyeb deployment-watch configuration")

    assert "for name in KOYEB_TOKEN KOYEB_SERVICE" in config
    assert "exit 1" in config
    assert "::error::RAMS production deployment verification cannot run" in config
    assert "::warning::" not in config
    assert "configured=false" not in config
    assert "skipped" not in config.lower()


def test_stale_source_sha_is_rejected_before_provider_access() -> None:
    text = _workflow()
    stale_check = text.index("- name: Reject stale source revision before release verification")
    provider_config = text.index("- name: Check Koyeb deployment-watch configuration")
    body = _step(text, "Reject stale source revision before release verification")

    assert stale_check < provider_config
    assert "commits/${DEFAULT_BRANCH}" in body
    assert '"$EXPECTED_SOURCE_SHA" != "$current_sha"' in body
    assert "exit 1" in body


def test_exact_sha_watch_gates_attestation_and_retained_evidence() -> None:
    text = _workflow()
    watch = text.index("- name: Watch production deployment")
    evidence = text.index("- name: Retain production deployment evidence")

    assert watch < evidence
    watch_body = _step(text, "Watch production deployment")
    assert "EXPECTED_DEPLOYMENT_SHA: ${{ github.event.workflow_run.head_sha || github.sha }}" in watch_body
    assert "DEPLOYMENT_ATTESTATION_PATH: deployment-attestation.json" in watch_body
    assert "Record exact-SHA production deployment attestation" not in text
    for name in ("Watch production deployment", "Retain production deployment evidence"):
        body = _step(text, name)
        assert "continue-on-error" not in body
        assert "deployment_config.outputs.configured" not in body


def test_failed_deployment_watch_retains_exact_sha_outcome_and_logs() -> None:
    text = _workflow()
    watch = _step(text, "Watch production deployment")
    outcome = _step(text, "Record deployment-watch outcome")
    evidence = _step(text, "Retain production deployment evidence")

    assert "id: watch_deployment" in watch
    assert "tee deployment-watch.log" in watch
    assert "if: ${{ always() }}" in outcome
    assert "steps.deployment_config.outcome" in outcome
    assert "steps.watch_deployment.outcome" in outcome
    assert "attestation_written" in outcome
    assert 'json.dumps(evidence, sort_keys=True) + "\\n"' in outcome
    assert 'json.dumps(evidence, sort_keys=True) + "\\\\n"' not in outcome
    assert "if: ${{ always() }}" in evidence
    assert "deployment-watch-outcome.json" in evidence
    assert "deployment-watch.log" in evidence
    assert "deployment-attestation.json" in evidence
    assert "if-no-files-found: warn" in evidence


def test_deployment_attestation_does_not_trigger_obsolete_ecosystem_smoke() -> None:
    text = _workflow()
    evidence = _step(text, "Retain production deployment evidence")

    assert "deployment-attestation.json" in evidence
    assert "ecosystem-smoke.yml" not in text
    assert "ECOSYSTEM_SMOKE_DISPATCH_TOKEN" not in text
    assert "Trigger central ecosystem smoke" not in text


def test_alert_delivery_cannot_turn_verification_steps_non_blocking() -> None:
    text = _workflow()
    config = _step(text, "Check Koyeb deployment-watch configuration")
    watch = _step(text, "Watch production deployment")

    assert "continue-on-error" not in config
    assert "continue-on-error" not in watch
    assert "OPS_ALERT_WEBHOOK_URL" in watch
    assert "OPS_ALERT_WEBHOOK_TOKEN" in watch


def test_workflow_actions_are_immutably_pinned() -> None:
    uses = re.findall(r"^\s*- uses:\s*([^\s#]+)", _workflow(), flags=re.MULTILINE)
    assert uses
    for action in uses:
        assert re.search(r"@[0-9a-f]{40}$", action), action


def test_deployment_watch_is_not_cancelled_by_a_newer_run() -> None:
    assert "cancel-in-progress: false" in _workflow()


def test_deployment_watch_completion_routes_into_autonomous_repair() -> None:
    repair = (WORKFLOW_PATH.parent / "autonomous-repair.yml").read_text(encoding="utf-8")
    assert '"Koyeb production deployment watch"' in repair
    assert "github.event.workflow_run.head_repository.full_name == github.repository" in repair


def test_manual_production_watch_is_restricted_to_main_branch() -> None:
    text = _workflow()
    assert "github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'" in text
    assert "github.event.workflow_run.conclusion == 'success'" in text
    assert "github.event.workflow_run.head_repository.full_name == github.repository" in text


def test_ci_and_deployment_alerts_use_existing_central_configuration() -> None:
    ci = (WORKFLOW_PATH.parent / "ci.yml").read_text(encoding="utf-8")
    for body in (_step(ci, "Send redacted HIVE operational event"),
                 _step(_workflow(), "Watch production deployment")):
        assert "secrets.OPS_ALERT_WEBHOOK_URL || vars.OPS_ALERT_WEBHOOK_URL || 'https://hive.jonathan-harris.online/v1/ops/events'" in body
        assert "secrets.OPS_ALERT_WEBHOOK_TOKEN || secrets.OPS_EVENT_INGEST_TOKEN" in body
