"""Regression checks for the held RAMS private migration security contract."""
from pathlib import Path

import pytest
import yaml

from scripts import verify_private_api_security as private_security

ROOT = Path(__file__).resolve().parents[1]


def test_public_dast_schedule_retired_with_private_ci_replacement():
    workflows = ROOT / ".github/workflows"
    launcher_path = workflows / "weekend-phase-launcher.yml"
    launcher = yaml.safe_load(launcher_path.read_text())
    triggers = launcher.get("on", launcher.get(True))
    assert {item["cron"] for item in triggers["schedule"]} == {"0 14 * * 6", "0 15 * * 6"}
    assert triggers["workflow_dispatch"]["inputs"]["phase"]["options"] == ["ci", "council"]
    assert 'workflow="ci.yml"' in launcher_path.read_text()
    assert "dast.yml" not in launcher_path.read_text()
    assert "-f private_security_scan=true" in launcher_path.read_text()
    for name in ("pr-issue-repair.yml", "trusted-automation.yml"):
        config = yaml.safe_load((workflows / name).read_text())
        assert config.get("on", config.get(True))["schedule"]
    # The historical manually dispatched workflow remains explicit fail-closed.
    assert "DAST_ENABLED_SETTING" in (workflows / "dast.yml").read_text()


@pytest.mark.parametrize(("event", "manual", "cron", "offset", "expected"), (
    ("schedule", "", "0 15 * * 6", "+0000", "ci"),
    ("schedule", "", "0 14 * * 6", "+0100", "ci"),
    ("schedule", "", "0 15 * * 6", "+0100", "none"),
    ("schedule", "", "0 14 * * 6", "+0000", "none"),
    ("schedule", "", "0 18 1 * *", "+0000", "none"),
    ("schedule", "", "0 17 1 * *", "+0100", "none"),
    ("workflow_dispatch", "ci", "", "+0000", "ci"),
    ("workflow_dispatch", "council", "", "+0000", "council"),
    ("workflow_dispatch", "dast", "", "+0000", "error"),
))
def test_launcher_real_shell_dispatches_only_private_ci_or_council(tmp_path, event, manual, cron, offset, expected):
    import os
    import subprocess

    launcher = yaml.safe_load((ROOT / ".github/workflows/weekend-phase-launcher.yml").read_text())
    steps = launcher["jobs"]["dispatch"]["steps"]
    resolve = next(step["run"] for step in steps if step.get("id") == "slot")
    dispatch = next(step["run"] for step in steps if step["name"] == "Dispatch phase workflow")
    date = tmp_path / "date"
    date.write_text(f"#!/bin/sh\nprintf '%s\\n' '{offset}'\n")
    date.chmod(0o700)
    gh = tmp_path / "gh"
    gh.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$COMMAND_LOG\"\n")
    gh.chmod(0o700)
    output = tmp_path / "output"
    log = tmp_path / "commands"
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "EVENT_NAME": event,
           "MANUAL_PHASE": manual, "SCHEDULE_EXPR": cron, "GITHUB_OUTPUT": str(output),
           "GITHUB_REPOSITORY": "owner/fixture", "DEFAULT_BRANCH": "main", "COMMAND_LOG": str(log)}
    result = subprocess.run(["bash", "-c", resolve], env=env, capture_output=True, text=True)
    if expected == "error":
        assert result.returncode != 0
        assert not log.exists()
        return
    assert result.returncode == 0, result.stdout + result.stderr
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    if expected == "none":
        assert outputs == {"run": "false"}
        assert not log.exists()
        return
    assert outputs == {"run": "true", "phase": expected, "workflow": f"{expected}.yml"}
    env.update(PHASE=outputs["phase"], WORKFLOW=outputs["workflow"])
    result = subprocess.run(["bash", "-c", dispatch], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    commands = log.read_text().splitlines()
    base_args = "--repo owner/fixture --ref main"
    assert commands == ([f"workflow run ci.yml {base_args} -f private_security_scan=true",
                         f"workflow run codeql.yml {base_args}", f"workflow run security.yml {base_args}"]
                        if expected == "ci" else [f"workflow run council.yml {base_args}"])


def test_private_security_never_targets_live_origin():
    scanner = (ROOT / "scripts/verify_isolated_zap.sh").read_text()
    assert "--network none" in scanner
    assert '--network "container:$fixture"' in scanner
    assert "ghcr.io/zaproxy/zaproxy@sha256:" in scanner
    assert "zap-full-scan.py -t http://127.0.0.1:8000" in scanner
    assert "/var/run/docker.sock" not in scanner
    assert "-p 8000" not in scanner
    assert "RMS_LIVE_WRITE_ENABLED='false'" in scanner
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    assert "-p 127.0.0.1:8000:8000" in ci
    assert "private_security_scan" in ci
    assert "scripts/verify_private_api_security.py" in ci


def test_private_security_fails_before_network_if_credentials_not_distinct(monkeypatch):
    monkeypatch.setattr(
        private_security, "request",
        lambda *a, **k: pytest.fail("no request should occur"),
    )
    with pytest.raises(ValueError, match="Distinct ephemeral"):
        private_security.verify("a" * 32, "a" * 32)


def test_private_security_fails_when_unauthorised_read_accepted(monkeypatch):
    def fake_request(method, path, bearer=None, payload=None, **kwargs):
        return (404 if path in ("/docs", "/redoc", "/openapi.json") else 200), {"status": "ok"}

    monkeypatch.setattr(private_security, "request", fake_request)
    with pytest.raises(AssertionError, match="expected HTTP 401"):
        private_security.verify("a" * 32, "b" * 32)


def test_council_requires_exact_main_private_replacement_evidence():
    council = (ROOT / ".github/workflows/council.yml").read_text()
    assert '.head_sha == $target' in council
    assert 'select(.name == "Docker runtime and API smoke")' in council
    assert 'if [ "$contract" = "success" ] && [ "$scan" = "failure" ]' in council
    assert 'Boot API and verify isolated private security boundary' in council
    assert 'Run isolated ZAP full scan' in council
    assert 'Exact-main private application/API security evidence missing' in council
    assert 'isolated fixture; not live ingress evidence' in council


@pytest.mark.parametrize(("scan", "scan_sha", "expected"), (
    ("success", "a" * 40, "READY_FOR_COUNCIL_ACCEPTANCE"),
    ("skipped", "a" * 40, "NOT_READY"),
    ("failure", "a" * 40, "NOT_READY"),
    ("success", "b" * 40, "NOT_READY"),
    ("failure", "b" * 40, "NOT_READY"),
))
def test_council_execution_rejects_missing_or_stale_scan(tmp_path, scan, scan_sha, expected):
    import json
    import os
    import shutil
    import subprocess
    import sys

    target = "a" * 40
    scripts = tmp_path / ".github/scripts"
    scripts.mkdir(parents=True)
    for name in ("native_auto_merge.py", "trusted_automation.py"):
        shutil.copy(ROOT / ".github/scripts" / name, scripts / name)

    runs = [
        {"name": name, "event": "push", "status": "completed", "conclusion": "success",
         "head_sha": target, "run_number": 10, "run_attempt": 1, "id": index}
        for index, name in enumerate(("CI", "CodeQL", "Security and repository quality", "Item 6 hardening"), 1)
    ]
    runs.append({"name": "CI", "event": "workflow_dispatch", "status": "completed", "conclusion": "success",
                 "head_sha": scan_sha, "run_number": 9, "run_attempt": 1, "id": 123})
    cases = {"runs": runs, "scan": scan}
    (tmp_path / "fixtures.json").write_text(json.dumps(cases))
    gh = tmp_path / "gh"
    gh.write_text(f"""#!{sys.executable}
import json, sys
from pathlib import Path
f = json.loads(Path("fixtures.json").read_text())
args = " ".join(sys.argv)
if "actions/runs?head_sha=" in args:
    print(json.dumps({{"workflow_runs": f["runs"]}}))
elif "/actions/runs/" in args and "/jobs?" in args:
    scan = f["scan"] if "/123/jobs?" in args else "skipped"
    print(json.dumps({{"jobs": [{{"name":"Docker runtime and API smoke","conclusion":"success","steps":[
      {{"name":"Boot API and verify isolated private security boundary","conclusion":"success"}},
      {{"name":"Run isolated ZAP full scan","conclusion":scan}}]}}]}}))
elif "pr list" in args:
    print("[]")
elif "/status" in args:
    print("success")
else:
    sys.exit(9)
""")
    gh.chmod(0o700)
    workflow = yaml.safe_load((ROOT / ".github/workflows/council.yml").read_text())
    certify = next(step["run"] for step in workflow["jobs"]["council"]["steps"] if step.get("id") == "certify")
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "REPO": "owner/fixture", "TARGET_SHA": target,
           "GITHUB_RUN_ID": "7", "GITHUB_RUN_ATTEMPT": "1", "RUNNER_TEMP": str(tmp_path),
           "GITHUB_OUTPUT": str(tmp_path / "output.txt"), "DAST_ENABLED": "false"}
    result = subprocess.run(["bash", "-c", certify], cwd=tmp_path, env=env, capture_output=True, text=True)
    report = json.loads((tmp_path / "council-report.json").read_text())
    assert report["disposition"] == expected, result.stdout + result.stderr
    assert report["evidence"]["dast"] == "DAST_DISABLED"
    assert report["evidence"]["privateApiSecurity"]["boundary"] == "success"
    expected_scan = (
        "success" if expected == "READY_FOR_COUNCIL_ACCEPTANCE"
        else "failure" if scan == "failure" and scan_sha == target
        else "missing"
    )
    assert report["evidence"]["privateApiSecurity"]["isolatedFullScan"] == expected_scan
    assert result.returncode == (0 if expected == "READY_FOR_COUNCIL_ACCEPTANCE" else 1)
