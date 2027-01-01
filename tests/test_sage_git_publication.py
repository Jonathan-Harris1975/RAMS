from copy import deepcopy
from pathlib import Path
import json
import subprocess
from unittest.mock import MagicMock, patch

import pytest
from repo_mgmt.config import Settings
from repo_mgmt.git_manager import GitManager, BranchSafetyError
from repo_mgmt.sage_git_transport import sage_git_profile
from repo_mgmt.sage_git_publication import publish_validated_branch, reconcile_existing_publication

BASE = "a"*40
ONE = "b"*40
TWO = "c"*40
RUN = "2027-01-01T00-00-00Z"
BRANCH = f"rms-qa/on-brand/{RUN}"


class Storage:
    def __init__(self):
        self.data = {}
        self.claim_error = False
        self.result_error = False

    def put_object_if_absent(self, bucket, key, value):
        assert bucket == "audits"
        if key in self.data:
            return False
        if self.result_error and key.endswith("/result.json"):
            raise TimeoutError("lost result write")
        self.data[key] = value
        if self.claim_error and key.endswith("/claim.json"):
            raise TimeoutError("lost claim write response")
        return True

    def get_object_limited(self, bucket, key, max_bytes):
        return self.data[key]


def config(**extra):
    return Settings(**{
        "openrouter_api_key": "fixture", "rams_git_egress_mode": "sage", "rams_git_creation_enabled": True,
        "rams_git_read_caller_token": "d"*43, "rams_git_write_caller_token": "e"*43,
        "rams_github_egress_mode": "sage", "rams_github_egress_caller_token": "f"*43,
        "rams_r2_egress_mode": "sage", "rams_r2_egress_caller_token": "g"*43,
        "rms_push_enabled": True, "rms_website_repo_url": "https://github.com/Jonathan-Harris1975/jonathan-harris-website",
        "rms_aims_repo_url": "https://github.com/Jonathan-Harris1975/AIMS", **extra})


def task(task_id, sha):
    return {"taskId": task_id, "classification": "code_fix", "status": "committed", "commitCreated": True,
            "patchApplied": True, "validation_passed": True, "reverted": False, "pushed": False,
            "publicationOutcome": "local_validated", "publicationCommitSha": sha, "commit_sha": sha[:8],
            "phase4cGate": {"ok": True, "phase": "4C"}, "validation": {"passed": True}}


def fixture():
    cfg = config()
    storage = Storage()
    git = MagicMock(spec=GitManager)
    git.sage_profile = sage_git_profile(cfg, "on-brand")
    git.validated_commit_sequence.return_value = [ONE, TWO]
    git.current_branch.return_value = BRANCH
    git.push_branch.return_value = True
    tasks = [task("one", ONE), task("two", TWO)]
    return cfg, storage, git, tasks


def call(cfg, storage, git, tasks):
    return publish_validated_branch(cfg=cfg, r2=storage, git=git, pipeline="on-brand", run_id=RUN,
                                    branch=BRANCH, base_sha=BASE, tasks=tasks)


def test_two_validated_tasks_one_final_push_and_exact_readback_receipt():
    cfg, storage, git, tasks = fixture()
    untouched = deepcopy(tasks)
    with patch("repo_mgmt.sage_git_publication._read_main", return_value=BASE), patch("repo_mgmt.sage_git_publication._read_ref", return_value=TWO):
        assert call(cfg, storage, git, tasks) is None
        assert call(cfg, storage, git, untouched) is None
    git.push_branch.assert_called_once_with(BRANCH)
    assert all(t["pushed"] and t["publicationOutcome"] == "published_exact_ref" for t in tasks)
    assert tasks[0]["publicationReceiptKey"] == tasks[1]["publicationReceiptKey"]
    claim = next(json.loads(v) for k,v in storage.data.items() if k.endswith("/claim.json"))
    assert claim["replayAllowed"] is False and [row["sha"] for row in claim["tasks"]] == [ONE,TWO]


def test_uncertain_response_readback_exact_proves_publish_no_replay():
    cfg, storage, git, tasks = fixture()
    git.push_branch.side_effect = TimeoutError()
    with patch("repo_mgmt.sage_git_publication._read_main", return_value=BASE), patch("repo_mgmt.sage_git_publication._read_ref", return_value=TWO):
        assert call(cfg, storage, git, tasks) is None
    git.push_branch.assert_called_once()
    assert all(t["pushed"] for t in tasks)


def test_uncertain_claim_or_push_never_replayed_even_if_readback_missing():
    cfg, storage, git, tasks = fixture()
    copy = deepcopy(tasks)
    git.push_branch.side_effect = TimeoutError()
    with patch("repo_mgmt.sage_git_publication._read_main", return_value=BASE), patch("repo_mgmt.sage_git_publication._read_ref", return_value=None):
        assert "forbids replay" in call(cfg, storage, git, tasks)
        assert "forbids replay" in call(cfg, storage, git, copy)
    git.push_branch.assert_called_once()
    assert not any(t["pushed"] for t in tasks)
    cfg, storage, git, tasks = fixture()
    storage.claim_error = True
    with patch("repo_mgmt.sage_git_publication._read_main", return_value=BASE), patch("repo_mgmt.sage_git_publication._read_ref", return_value=None):
        assert "forbids replay" in call(cfg, storage, git, tasks)
    git.push_branch.assert_not_called()


def test_unverified_aggregate_chain_or_stale_main_no_mutation():
    cfg, storage, git, tasks = fixture()
    git.validated_commit_sequence.return_value = [ONE, "d"*40, TWO]
    assert "local commit chain" in call(cfg, storage, git, tasks)
    git.push_branch.assert_not_called()
    cfg, storage, git, tasks = fixture()
    with patch("repo_mgmt.sage_git_publication._read_main", return_value=ONE):
        assert "baseline" in call(cfg, storage, git, tasks)
    assert not storage.data
    git.push_branch.assert_not_called()


def test_receipt_unconfirmed_holds_pr_and_scope_cannot_replay():
    cfg, storage, git, tasks = fixture()
    copy = deepcopy(tasks)
    storage.result_error = True
    with patch("repo_mgmt.sage_git_publication._read_main", return_value=BASE), patch("repo_mgmt.sage_git_publication._read_ref", return_value=TWO):
        assert "receipt unavailable" in call(cfg, storage, git, tasks)
        assert all(t["publicationOutcome"] == "remote_head_verified_receipt_unavailable" and not t["pushed"] for t in tasks)
        storage.result_error = False
        assert call(cfg, storage, git, copy) is None
    git.push_branch.assert_called_once()
    assert all(t["pushed"] for t in copy)


def test_native_linear_commits_and_existing_branch_refused(tmp_path: Path):
    cfg = config()
    profile = sage_git_profile(cfg, "on-brand")
    assert profile is not None
    def gitcmd(*args):
        return subprocess.run(["git", *args], cwd=tmp_path, check=True, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()
    gitcmd("init", "-b", "main")
    gitcmd("config", "user.name", "Fixture")
    gitcmd("config", "user.email", "fixture@example.invalid")
    gitcmd("remote", "add", "origin", profile.url)
    (tmp_path/"fixture").write_text("0")
    gitcmd("add","fixture")
    gitcmd("commit","-m","base")
    mgr = GitManager(tmp_path, sage_profile=profile)
    base = mgr.current_head()
    mgr.create_branch(BRANCH)
    shas = []
    for i in (1,2):
        (tmp_path/"fixture").write_text(str(i))
        mgr.stage_task_files(["fixture"])
        mgr.commit(f"task{i}")
        shas.append(mgr.current_head())
    assert mgr.validated_commit_sequence(base) == shas
    with pytest.raises(BranchSafetyError):
        mgr.create_branch(BRANCH)


def test_later_ref_reconciliation_without_checkout_or_replay():
    cfg, storage, git, tasks = fixture()
    git.push_branch.side_effect = TimeoutError()
    with patch("repo_mgmt.sage_git_publication._read_main", return_value=BASE), patch(
        "repo_mgmt.sage_git_publication._read_ref", return_value=None
    ):
        assert "forbids replay" in call(cfg, storage, git, tasks)
    with patch("repo_mgmt.sage_git_publication._read_ref", return_value=TWO):
        assert reconcile_existing_publication(cfg, storage, "on-brand", RUN, ONE) is None
        evidence = reconcile_existing_publication(cfg, storage, "on-brand", RUN, BASE)
    assert evidence and evidence["status"] == "published_exact_ref"
    assert evidence["pipelineCompletionProven"] is False
    assert evidence["replayAllowed"] is False
    git.push_branch.assert_called_once()



def test_pipeline_orders_all_task_commits_then_single_push_then_pr():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from repo_mgmt import pipeline as module
    from repo_mgmt.report_publisher import ValidationSummary
    cfg, storage, git, tasks = fixture()
    cfg.rms_create_pr = True
    git.current_head.return_value = BASE
    issues = [{"classification": "code_fix", "taskId": "one"}, {"classification": "code_fix", "taskId": "two"}]
    order = []
    async def execute(issue, *_args):
        order.append("commit-"+issue["taskId"])
        return tasks[0] if issue["taskId"] == "one" else tasks[1]
    def push(branch):
        assert branch == BRANCH
        assert order == ["commit-one", "commit-two"]
        order.append("push")
        return True
    git.push_branch.side_effect = push
    def create_pr(**kw):
        assert all(t["pushed"] for t in kw["tasks"])
        order.append("pr")
    with (
        patch("repo_mgmt.pipeline.ModelRouter", return_value=MagicMock()),
        patch("repo_mgmt.pipeline.audit_reader.read_latest", return_value={"fixture": True}),
        patch("repo_mgmt.pipeline._run_optimisation_cycle"),
        patch("repo_mgmt.pipeline.issue_normaliser.normalise", return_value=issues),
        patch("repo_mgmt.pipeline.task_ranker.rank", return_value=SimpleNamespace(code_fix=issues, manual_review=[], future_guidance=[])),
        patch("repo_mgmt.pipeline._preflight_live_repo"),
        patch("repo_mgmt.pipeline._run_baseline_validation", return_value=ValidationSummary([], True, "ok")),
        patch("repo_mgmt.pipeline.GitManager", return_value=git),
        patch("repo_mgmt.pipeline.update_executor.run_task", new=AsyncMock(side_effect=execute)),
        patch("repo_mgmt.sage_git_publication._read_main", return_value=BASE),
        patch("repo_mgmt.sage_git_publication._read_ref", return_value=TWO),
        patch("repo_mgmt.pipeline._create_automatic_pr", side_effect=create_pr),
        patch("repo_mgmt.pipeline.publish", return_value="fixture")
    ):
        report = module.run("on-brand", cfg, storage, dry_run=False, run_id=RUN)
    assert report.error is None
    assert report.summary["commitsPushed"] == 2
    assert order == ["commit-one", "commit-two", "push", "pr"]
