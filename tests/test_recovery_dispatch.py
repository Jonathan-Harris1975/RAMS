"""Exact-head recovery dispatch coordination tests."""
import importlib.util
import json
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import pytest

from repo_mgmt.recovery_dispatch import repair_identity, reserve_repair


def test_repair_identity_is_stable_across_findings_order():
    args = ("owner/RAMS", 435, "a" * 40, "check")
    first = repair_identity(*args, ["failed lint", "failed tests"])
    second = repair_identity(*args, ["failed tests", "failed lint"])
    assert first.incident_key == second.incident_key
    assert first.attempt_key == second.attempt_key
    moved = repair_identity("owner/RAMS", 435, "b" * 40, "check",
                            ["failed lint", "failed tests"])
    assert moved.incident_key == first.incident_key
    assert moved.attempt_key != first.attempt_key


def test_claim_uses_durable_orchestrator_and_preserves_diagnosis():
    orchestrator = Mock()
    orchestrator.claim.return_value = True
    identity, acquired = reserve_repair(
        orchestrator, repository="owner/RAMS", pr_number=435,
        head_sha="a" * 40, kind="check", findings=["CI failure"],
        owner="workflow-123",
    )
    assert acquired is True
    assert identity.repository == "owner/RAMS"
    assert orchestrator.claim.call_args.kwargs["diagnosis"]["source_head_sha"] == "a" * 40


@pytest.mark.parametrize("findings", [[], [""] , ["x" * 3501], ["   "], ["x"] * 13])
def test_invalid_findings_never_claim(findings):
    orchestrator = Mock()
    with pytest.raises(ValueError):
        reserve_repair(orchestrator, repository="owner/RAMS", pr_number=1,
                       head_sha="a" * 40, kind="check", findings=findings,
                       owner="worker-1")
    orchestrator.claim.assert_not_called()


def test_changed_findings_do_not_reset_incident_retry_budget():
    first = repair_identity("owner/RAMS", 435, "a" * 40, "check", ["lint failed"])
    changed = repair_identity("owner/RAMS", 435, "a" * 40, "check", ["tests failed"])
    assert first.incident_key == changed.incident_key
    assert first.attempt_key == changed.attempt_key
    different_pr = repair_identity("owner/RAMS", 436, "a" * 40, "check", ["lint failed"])
    assert first.incident_key != different_pr.incident_key


@pytest.mark.parametrize("finding", ["bad" + chr(0) + "payload", "bad" + chr(27) + "escape", "bad" + chr(13) + "return"])
def test_control_character_findings_are_rejected(finding):
    orchestrator = Mock()
    with pytest.raises(ValueError, match="empty canonical finding"):
        reserve_repair(orchestrator, repository="owner/RAMS", pr_number=435,
                       head_sha="a" * 40, kind="check", findings=[finding],
                       owner="worker-1")
    orchestrator.claim.assert_not_called()


def test_multiline_findings_remain_accepted():
    identity = repair_identity("owner/RAMS", 435, "a" * 40, "check",
                               ["failed test:\\n\\tassert expected"])
    assert identity.head_sha == "a" * 40


@pytest.mark.parametrize("failure", [None, "before_dispatch", "acceptance_receipt", "lost_provider_response"])
def test_router_retains_bound_dispatch_context_and_fences_uncertain_outcome(monkeypatch, failure):
    """The real router is exercised; no invented provider identity is accepted."""
    for key, value in {
        "GITHUB_REPOSITORY": "owner/RAMS", "GH_TOKEN": "test-token", "GITHUB_EVENT_NAME": "schedule",
        "DEFAULT_BRANCH": "main", "RAMS_RECOVERY_COORDINATION_ENABLED": "true",
        "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "2", "CLOUDFLARE_ACCOUNT_ID": "a" * 32,
        "RAMS_RECOVERY_D1_DATABASE_ID": "test-database", "RAMS_RECOVERY_D1_TOKEN": "private-d1-token",
        "KILO_REPAIR_TRIGGER_URL": "https://hooks.kilosessions.ai/private-trigger",
    }.items():
        monkeypatch.setenv(key, value)
    directory = Path(__file__).resolve().parents[1] / ".github/scripts"
    monkeypatch.syspath_prepend(str(directory))
    spec = importlib.util.spec_from_file_location("router_dispatch_context_test", directory / "pr_repair_router.py")
    assert spec is not None and spec.loader is not None
    router = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(router)
    pr = {"number": 7, "html_url": "https://github.com/owner/RAMS/pull/7", "labels": [],
          "head": {"sha": "a" * 40, "ref": "fix/existing", "repo": {"full_name": "owner/RAMS"}},
          "base": {"sha": "b" * 40, "ref": "main"}}
    identity = repair_identity("owner/RAMS", 7, "a" * 40, "review", ["finding"])
    events, records, comments = [], [], []
    def write(*args, **kwargs):
        events.append(kwargs["record"]["outcome"])
        records.append(kwargs["record"])
        if ((failure == "before_dispatch" and len(records) == 1)
                or (failure == "acceptance_receipt" and len(records) == 2)):
            raise RuntimeError("private storage failed")
        return "durable-evidence-key"
    def github(method, path, payload=None):
        if method == "POST":
            comments.append({"body": payload["body"], "user": {"login": "github-actions[bot]"}})
            events.append("reservation")
            return {"id": 9}
        if method == "PATCH":
            comments[0]["body"] = payload["body"]
            events.append("acknowledgement")
            return {"id": 9}
        raise AssertionError(path)
    accepted = MagicMock()
    accepted.__enter__.return_value.status = 202
    request_id = "12345678-1234-4abc-8abc-123456789abc"
    accepted.__enter__.return_value.read.return_value = json.dumps(
        {"success": True, "data": {"requestId": request_id}}).encode()
    assert router._capture_provider_request_id(accepted.__enter__.return_value) == request_id
    for invalid in (b"", b"{", b"x" * 16385, b'{"success":true,"data":{"requestId":"not-a-uuid"}}',
                    b'{"success":false,"data":{"requestId":"12345678-1234-4abc-8abc-123456789abc"}}'):
        assert router._capture_provider_request_id(Mock(read=Mock(return_value=invalid))) is None
    assert router._capture_provider_request_id(Mock(read=Mock(side_effect=OSError("failed")))) is None
    def provider(*args, **kwargs):
        events.append("provider")
        if failure == "lost_provider_response":
            raise router.urllib.error.URLError("private response loss")
        return accepted
    with (
        patch.object(router, "all_pages", side_effect=lambda path: list(comments)),
        patch.object(router, "active_implementation", return_value=None),
        patch.object(router, "pr_details", return_value=pr),
        patch.object(router, "api", side_effect=github),
        patch.object(router.urllib.request, "urlopen", side_effect=provider) as trigger,
        patch("repo_mgmt.d1_coordinator.D1Coordinator"),
        patch("repo_mgmt.r2_client.R2Client"),
        patch("repo_mgmt.config.Settings"),
        patch("repo_mgmt.recovery_orchestrator.RecoveryOrchestrator") as orchestrator,
        patch("repo_mgmt.recovery_dispatch.reserve_repair", return_value=(identity, True)),
        patch("repo_mgmt.recovery_evidence.write_evidence", side_effect=write),
    ):
        if failure:
            with pytest.raises(RuntimeError):
                router.dispatch(pr, "review", ["finding"])
        else:
            assert router.dispatch(pr, "review", ["finding"]) == "requested"
        if failure != "before_dispatch":
            assert router.dispatch(pr, "review", ["finding"]) == "already-requested"
            assert trigger.call_count == 1
        else:
            assert trigger.call_count == 0 and comments == []
        orchestrator.return_value.finish.assert_not_called()
    context = records[0]["dispatch"]
    assert context["repository"] == "owner/RAMS"
    assert context["operation_id"] == "github:owner/RAMS:pr:7"
    assert context["target_branch"] == "fix/existing"
    assert context["target_base_sha"] == "b" * 40
    assert context["source_sha"] == identity.head_sha
    assert context["owner"] == "gh-123-2"
    assert context["attempt_key"] == identity.attempt_key
    assert context["provider_task_identity"] is None and context["provider_account"] is None
    assert context["identity_state"] == "unavailable_from_trigger_contract"
    assert context["maintenance_origin"].startswith("<!-- maintenance-origin-v1:")
    assert "private-trigger" not in json.dumps(records) and "private-d1-token" not in json.dumps(records)
    assert events[:1] == ["reserved_before_dispatch"]
    if failure is None:
        assert events == ["reserved_before_dispatch", "reservation", "provider", "accepted", "acknowledgement"]
        assert records[1]["dispatch"] == context
        assert records[1]["reservation_comment_id"] == 9
        assert records[1]["provider_capture_request_id"] == request_id
        assert records[1]["provider_capture_state"] == "captured_request_identity_only"
    if comments:
        assert context["maintenance_origin"] in comments[0]["body"]
