from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / ".github/scripts/kilo_handoff_result.py"
SPEC = importlib.util.spec_from_file_location("kilo_handoff_result", MODULE_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def test_kilo_403_is_persistable_and_escalates_owner_action_without_secret() -> None:
    result = MODULE.classify_status("403")

    assert result["state"] == "rejected-http-403"
    assert "Owner action required" in result["guidance"]
    assert "KILO_REPAIR_TRIGGER_URL" in result["guidance"]
    assert "Do not expose or copy the secret URL" in result["guidance"]


def test_kilo_transport_and_server_failures_are_uncertain_and_fenced() -> None:
    assert MODULE.classify_status("000")["state"] == "uncertain-http-000"
    assert MODULE.classify_status("408")["state"] == "uncertain-http-408"
    assert MODULE.classify_status("409")["state"] == "uncertain-http-409"
    assert MODULE.classify_status("503")["state"] == "uncertain-http-503"


def test_kilo_success_and_unexpected_redirect_are_classified_safely() -> None:
    assert MODULE.classify_status("204")["state"] == "accepted"
    assert MODULE.classify_status("302")["state"] == "uncertain-http-302"
    assert "owner must inspect" in MODULE.classify_status("302")["guidance"]


def test_repair_workflow_persists_correlated_failure_and_limits_retries() -> None:
    workflow = (ROOT / ".github/workflows/autonomous-repair.yml").read_text()

    assert "dispatch-state: rejected-http-" in workflow
    assert "Historic retryable-http markers are NOT proof of rejection" in workflow
    assert "kilo-main-repair:[0-9]+ -->" in workflow
    assert "rejected-http-(408|409)" in workflow
    assert "unresolved or accepted handoff for this repair carrier" in workflow
    assert '"$failed_attempts" -ge 2' in workflow
    assert '"$KILO_REPAIR_TRIGGER_URL" || true)' in workflow
    assert 'source SHA $HEAD_SHA' in workflow
    assert 'Incident details are retained on carrier PR #$repair_pr' in workflow


def test_actual_carrier_inventory_fences_all_prior_run_ids() -> None:
    if shutil.which("jq") is None:
        pytest.skip("jq is required to execute the workflow's actual filter")
    workflow = (ROOT / ".github/workflows/autonomous-repair.yml").read_text()
    line = next(line for line in workflow.splitlines()
                if '--jq ".[] | select(.user.login' in line and 'kilo-main-repair:[0-9]+' in line)
    query = line.split('--jq "', 1)[1].removesuffix('")"').replace('\\"', '"').replace(
        "${REPAIR_APP_LOGIN}", "repair[bot]")
    states = ("rejected-http-403", "rejected-http-408", "rejected-http-409",
              "retryable-http-503", "pending", "accepted", "uncertain-http-000")
    rows = [{"id": i + 1, "user": {"login": "repair[bot]"},
             "body": f"<!-- kilo-main-repair:{100 + i} --> dispatch-state: {state} retained"}
            for i, state in enumerate(states)]
    result = subprocess.check_output(["jq", "-r", query], input=json.dumps(rows), text=True)
    assert result.splitlines() == ["1\tretryable", *[f"{i}\tfenced" for i in range(2, 8)]]
