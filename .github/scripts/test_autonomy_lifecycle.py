"""Regression checks for repair retirement; all GitHub writes are mocked."""
import copy
import inspect
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import unittest
import native_auto_merge
from unittest.mock import patch

os.environ.setdefault("GH_TOKEN", "unit-test")
os.environ.setdefault("GITHUB_REPOSITORY", "owner/repo")

import branch_pr_automation as branch_controller  # noqa: E402
import trusted_automation as automation  # noqa: E402
import autonomy_admission_check as admission_check  # noqa: E402


class RoutineUnitTestRiskClassificationTests(unittest.TestCase):
    def test_regular_unit_tests_are_low_risk_but_security_tests_stay_high_risk(self):
        with patch.object(automation, "REPO", "Jonathan-Harris1975/AIMS"):
            self.assertFalse(automation.sensitive_file("tests/unit/test_routes.py"))
            self.assertFalse(automation.sensitive_file("test/widgets/widget.test.ts"))
            self.assertTrue(automation.sensitive_file("tests/security/test_policy.py"))
            self.assertTrue(automation.sensitive_file("tests/test_auth.py"))


class RepairRetirementTests(unittest.TestCase):
    def setUp(self):
        self.current = "a" * 40
        self.pr = {
            "number": 1,
            "state": "open",
            "title": "[autonomy] Repair CI failure (123)",
            "user": {"login": "repair[bot]"},
            "head": {"ref": "autonomy/repair-123", "repo": {"full_name": "owner/repo"}},
            "base": {"ref": "main"},
            "labels": [{"name": "autonomy:repair"}],
            "body": f"Failed commit: `{self.current}`",
        }
        for name, value in {"REPO": "owner/repo", "REPAIR_APP_LOGIN": "repair[bot]", "DEFAULT_BRANCH": "main"}.items():
            self.enterContext(patch.object(automation, name, value))
        self.enterContext(patch.object(automation, "get", return_value={"commit": {"sha": self.current}}))
        self.write = self.enterContext(patch.object(automation, "request"))
        self.labels = self.enterContext(patch.object(automation, "add_labels"))
        self.delete = self.enterContext(patch.object(automation, "delete"))
        self.enterContext(patch.object(automation, "log"))

    def retire(self):
        automation.reconcile_stale_carriers([copy.deepcopy(self.pr)])

    def test_current_unresolved_carrier_remains_open(self):
        self.retire()
        self.write.assert_not_called()

    def test_current_human_hold_remains_open(self):
        self.pr["labels"].append({"name": "autonomy:human-hold"})
        self.retire()
        self.write.assert_not_called()
        self.delete.assert_not_called()

    def test_obsolete_carrier_closes_even_at_current_sha(self):
        self.pr["labels"].append({"name": "autonomy:obsolete"})
        self.retire()
        self.write.assert_called_once_with("PATCH", "/repos/owner/repo/pulls/1", {"state": "closed"})
        self.delete.assert_called_once_with("/repos/owner/repo/issues/1/labels/autonomy%3Arepair", expected=(200, 204))

    def test_retirement_retries_after_active_label_was_removed(self):
        self.pr["labels"] = [{"name": "autonomy:superseded"}]
        self.retire()
        self.write.assert_called_once()

    def test_stale_carrier_is_labelled_and_closed(self):
        self.pr["body"] = f"Failed commit: `{'b' * 40}`"
        self.retire()
        self.labels.assert_called_once_with(1, ["autonomy:obsolete"])
        self.write.assert_called_once()

    def test_impostor_and_implementation_are_never_retired(self):
        self.pr["labels"].append({"name": "autonomy:obsolete"})
        self.pr["user"]["login"] = "another-user"
        self.retire()
        self.pr["user"]["login"] = "repair[bot]"
        self.pr["head"]["ref"] = "implementation/fix"
        self.retire()
        self.write.assert_not_called()

    def test_fork_carrier_is_never_retired(self):
        self.pr["labels"].append({"name": "autonomy:obsolete"})
        self.pr["head"]["repo"]["full_name"] = "fork/repo"
        self.retire()
        self.write.assert_not_called()

    def test_failed_close_keeps_active_labels_for_retry(self):
        self.pr["labels"].append({"name": "autonomy:obsolete"})
        self.write.side_effect = RuntimeError("simulated unavailable API")
        with self.assertRaises(RuntimeError):
            self.retire()
        self.delete.assert_not_called()


class ManagedBranchOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.sha = "c" * 40
        self.pr = {
            "number": 22,
            "state": "open",
            "draft": False,
            "title": "Implement requested change",
            "user": {"login": "repair[bot]"},
            "head": {
                "ref": "codex/requested-change",
                "sha": self.sha,
                "repo": {"full_name": "Jonathan-Harris1975/RAMS"},
            },
            "base": {"ref": "main"},
            "labels": [{"name": "automation:branch-pr"}],
            "body": "",
        }
        for name, value in {
            "REPO": "Jonathan-Harris1975/RAMS",
            "REPAIR_APP_LOGIN": "repair[bot]",
            "DEFAULT_BRANCH": "main",
        }.items():
            self.enterContext(patch.object(automation, name, value))
        self.enterContext(patch.object(automation, "log"))
        self.enterContext(patch.object(automation, "has_operator_risk_approval", return_value=False))

    def test_branch_controller_has_no_merge_authority(self):
        source = inspect.getsource(branch_controller)
        self.assertNotIn("enablePullRequestAutoMerge", source)
        self.assertNotIn("disablePullRequestAutoMerge", source)
        self.assertNotIn('gh", "pr", "merge', source)

    def test_managed_branch_pr_is_admitted_to_github_native_auto_merge_after_green_checks(self):
        admit = self.enterContext(patch.object(automation, "admit_to_github_native_auto_merge"))
        approve = self.enterContext(patch.object(automation, "approve_pr"))
        self.enterContext(
            patch.object(automation, "pr_files", return_value=["docs/example.md"])
        )
        self.enterContext(
            patch.object(
                automation,
                "all_required_checks_green",
                return_value=(True, "green"),
            )
        )
        self.enterContext(
            patch.object(automation, "current_head_unchanged", return_value=self.pr)
        )

        automation.reconcile_pr(copy.deepcopy(self.pr))

        admit.assert_called_once_with(22, self.sha)
        approve.assert_not_called()

    def test_managed_branch_pr_touching_governance_gets_human_hold(self):
        risk_label = self.enterContext(patch.object(automation, "add_labels"))
        self.enterContext(patch.object(automation, "comment"))
        hold = self.enterContext(patch.object(automation, "place_human_hold"))
        admit = self.enterContext(patch.object(automation, "admit_to_github_native_auto_merge"))
        self.enterContext(
            patch.object(automation, "pr_files", return_value=[".github/workflows/security.yml"])
        )
        self.enterContext(patch.object(automation, "has_operator_risk_approval", return_value=False))

        automation.reconcile_pr(copy.deepcopy(self.pr))

        hold.assert_not_called()
        admit.assert_not_called()
        risk_label.assert_called_once_with(self.pr["number"], [automation.RISK_APPROVAL_LABEL])

    def test_managed_branch_pr_cannot_rewrite_admission_controller(self):
        risk_label = self.enterContext(patch.object(automation, "add_labels"))
        self.enterContext(patch.object(automation, "comment"))
        hold = self.enterContext(patch.object(automation, "place_human_hold"))
        admit = self.enterContext(patch.object(automation, "admit_to_github_native_auto_merge"))
        self.enterContext(
            patch.object(automation, "pr_files", return_value=[".github/scripts/trusted_automation.py"])
        )
        self.enterContext(patch.object(automation, "has_operator_risk_approval", return_value=False))

        automation.reconcile_pr(copy.deepcopy(self.pr))

        hold.assert_not_called()
        admit.assert_not_called()
        risk_label.assert_called_once_with(self.pr["number"], [automation.RISK_APPROVAL_LABEL])

    def test_exact_head_approval_clears_risk_hold_and_admits(self):
        pr = copy.deepcopy(self.pr)
        pr["labels"].append({"name": automation.RISK_APPROVAL_LABEL})
        remove = self.enterContext(patch.object(automation, "remove_label"))
        admit = self.enterContext(patch.object(automation, "admit_to_github_native_auto_merge"))
        approve = self.enterContext(patch.object(automation, "approve_pr"))
        self.enterContext(
            patch.object(
                automation,
                "pr_files",
                return_value=[".github/workflows/security.yml"],
            )
        )
        self.enterContext(patch.object(automation, "has_operator_risk_approval", return_value=True))
        self.enterContext(patch.object(automation, "has_current_approval", return_value=True))
        self.enterContext(
            patch.object(
                automation,
                "all_required_checks_green",
                return_value=(True, "green"),
            )
        )
        self.enterContext(
            patch.object(automation, "current_head_unchanged", return_value=pr)
        )

        automation.reconcile_pr(pr)

        remove.assert_called_once_with(22, automation.RISK_APPROVAL_LABEL)
        admit.assert_called_once_with(22, self.sha)
        approve.assert_not_called()

    def test_human_hold_label_withdraws_existing_github_native_auto_merge_admission(self):
        pr = copy.deepcopy(self.pr)
        pr["labels"].extend([{"name": "hold"}, {"name": "autonomy:admitted"}])
        self.enterContext(patch.object(automation, "pr_files", return_value=["docs/runbook.md"]))
        remove = self.enterContext(patch.object(automation, "remove_label"))
        admit = self.enterContext(patch.object(automation, "admit_to_github_native_auto_merge"))

        automation.reconcile_pr(pr)

        remove.assert_any_call(22, "autonomy:admitted")
        admit.assert_not_called()

    def test_admit_to_github_native_auto_merge_refuses_human_hold_label(self):
        pr = copy.deepcopy(self.pr)
        pr["labels"].append({"name": "do-not-merge"})
        self.enterContext(patch.object(automation, "get", return_value=pr))
        add = self.enterContext(patch.object(automation, "add_labels"))

        automation.admit_to_github_native_auto_merge(22, self.sha)

        add.assert_not_called()


class KiloPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[2]
        cls.policy = json.loads((root / "kilo.jsonc").read_text(encoding="utf-8"))

    def test_non_interactive_repairs_cannot_self_amend_governance(self):
        permission = self.policy["permission"]
        self.assertEqual(permission["question"], "deny")
        self.assertEqual(permission["external_directory"], "deny")
        for tool in ("edit", "write", "apply_patch"):
            self.assertEqual(permission[tool]["*"], "allow")
            for path in ("kilo.jsonc", ".github/workflows/*", ".github/scripts/*", ".github/production-governance.json", "renovate.json"):
                self.assertEqual(permission[tool][path], "deny")

    def test_shell_is_deny_by_default_and_cannot_merge_deploy_or_force_push(self):
        bash = self.policy["permission"]["bash"]
        self.assertEqual(bash["*"], "deny")
        for command in ("git push origin HEAD", "git push --set-upstream origin HEAD", "git push -u origin HEAD"):
            self.assertEqual(bash[command], "allow")
        for command in ("git push *:*", "git push +*", "git push --force", "git push -f",
                        "git push --force-with-lease", "git push --mirror", "git push --delete",
                        "gh pr merge *", "koyeb *"):
            self.assertEqual(bash[command], "deny")


class RenovateGovernanceTests(unittest.TestCase):
    def test_auto_eligible_renovate_governance_change_gets_hold(self):
        risk_label = self.enterContext(patch.object(automation, "add_labels"))
        self.enterContext(patch.object(automation, "comment"))
        self.enterContext(patch.object(automation, "has_operator_risk_approval", return_value=False))
        pr = {
            "number": 77, "state": "open", "draft": False,
            "title": "Update action", "user": {"login": "renovate[bot]"},
            "head": {"ref": "renovate/action", "sha": "d" * 40, "repo": {"full_name": "owner/repo"}},
            "base": {"ref": "main"}, "labels": [{"name": "dependency:auto-eligible"}],
            "body": "This PR was generated by [Mend Renovate]\n<!--renovate-debug:test-->",
        }
        with (
            patch.object(automation, "REPO", "owner/repo"),
            patch.object(automation, "DEFAULT_BRANCH", "main"),
            patch.object(automation, "pr_files", return_value=[".github/workflows/security.yml"]),
            patch.object(automation, "has_current_approval", return_value=False),
            patch.object(automation, "place_human_hold") as hold,
            patch.object(automation, "admit_to_github_native_auto_merge") as admit,
        ):
            automation.reconcile_pr(pr)
        hold.assert_not_called()
        admit.assert_not_called()
        risk_label.assert_called_once_with(pr["number"], [automation.RISK_APPROVAL_LABEL])


class ProductionGovernanceProtectionTests(unittest.TestCase):
    def test_contract_is_sensitive_and_kilo_cannot_mutate_it(self):
        path = ".github/production-governance.json"
        self.assertTrue(automation.sensitive_file(path))
        root = Path(__file__).resolve().parents[2]
        policy = json.loads((root / "kilo.jsonc").read_text(encoding="utf-8"))
        for tool in ("edit", "write", "apply_patch"):
            self.assertEqual(policy["permission"][tool][path], "deny")



    def test_main_repair_reserves_marker_before_kilo_and_acknowledges_after(self):
        root = Path(__file__).resolve().parents[1]
        workflow = (root / "workflows/autonomous-repair.yml").read_text(encoding="utf-8")
        self.assertIn(chr(10) + '            reservation_id="$(gh api --method POST', workflow)
        self.assertIn(chr(10) + '            status="$(curl', workflow)
        dispatch = workflow.split("dispatch_kilo() {", 1)[1].split("\n          }", 1)[0]
        reservation = dispatch.index("gh api --method POST")
        request = dispatch.index('status="$(curl')
        acknowledgement = dispatch.index("gh api --method PATCH")
        self.assertLess(reservation, request)
        self.assertLess(request, acknowledgement)
        self.assertIn('--field body="$marker', dispatch)
        self.assertIn("--jq '.id'", dispatch)
        self.assertIn("if ! gh api --method PATCH", dispatch)
        self.assertIn("dispatch-state: pending", dispatch)
        self.assertIn("dispatch-state: accepted", dispatch)
        self.assertIn('outcome="$(python3 .github/scripts/kilo_handoff_result.py "$status")"', dispatch)
        self.assertIn("dispatch-state: $handoff_state", dispatch)
        self.assertIn('failed_attempts" -ge 2', dispatch)



class TrustedAdmissionProofTests(unittest.TestCase):
    @patch.dict(os.environ, {"ADMISSION_TOKEN": "unit-test", "REPO": "owner/repo"})
    @patch("autonomy_admission_check._request")
    def test_success_proof_is_created_for_exact_head(self, request):
        request.side_effect = [{"check_runs": []}, {"id": 1}, [], {}]
        sha = "a" * 40
        self.assertTrue(
            admission_check.set_admission_check(17, sha, "success", "verified")
        )
        method, path, payload = request.call_args_list[1].args
        self.assertEqual(method, "POST")
        self.assertEqual(path, "/repos/owner/repo/check-runs")
        self.assertEqual(payload["head_sha"], sha)
        self.assertEqual(payload["name"], "Trusted autonomy admission")
        self.assertEqual(payload["conclusion"], "success")
        status_get_method, status_get_path = request.call_args_list[2].args
        self.assertEqual(status_get_method, "GET")
        self.assertEqual(status_get_path, f"/repos/owner/repo/commits/{sha}/statuses?per_page=100")
        status_method, status_path, status_payload = request.call_args_list[3].args
        self.assertEqual(status_method, "POST")
        self.assertEqual(status_path, f"/repos/owner/repo/statuses/{sha}")
        self.assertEqual(status_payload["context"], "Trusted autonomy admission")
        self.assertEqual(status_payload["state"], "success")

    @patch.dict(os.environ, {"ADMISSION_TOKEN": "unit-test", "REPO": "owner/repo"})
    @patch("autonomy_admission_check._request")
    def test_uppercase_head_sha_is_normalized_before_publication(self, request):
        request.side_effect = [{"check_runs": []}, {"id": 1}, [], {}]
        sha = "A" * 40
        self.assertTrue(
            admission_check.set_admission_check(20, sha, "success", "verified")
        )
        payload = request.call_args_list[1].args[2]
        self.assertEqual(payload["head_sha"], sha.lower())
        self.assertEqual(
            payload["external_id"],
            f"trusted-autonomy-admission:20:{sha.lower()}",
        )

    @patch.dict(os.environ, {"ADMISSION_TOKEN": "unit-test", "REPO": "owner/repo"})
    @patch("autonomy_admission_check._request")
    def test_existing_check_is_updated_only_when_owned_by_actions(self, request):
        request.side_effect = [
            {"check_runs": [
                {"id": 11, "app": {"slug": "other-app"}, "started_at": "2026-01-01T00:00:00Z"},
                {
                    "id": 12,
                    "app": {"slug": "github-actions"},
                    "name": "Trusted autonomy admission",
                    "head_sha": "b" * 40,
                    "external_id": "trusted-autonomy-admission:18:" + "b" * 40,
                    "started_at": "2026-01-02T00:00:00Z",
                },
            ]},
            {},
            [],
            {},
        ]
        sha = "b" * 40
        self.assertTrue(
            admission_check.set_admission_check(18, sha, "failure", "withheld")
        )
        method, path, payload = request.call_args_list[1].args
        self.assertEqual(method, "PATCH")
        self.assertEqual(path, "/repos/owner/repo/check-runs/12")
        self.assertEqual(payload["head_sha"], sha)
        self.assertEqual(payload["conclusion"], "failure")
        status_get_method, status_get_path = request.call_args_list[2].args
        self.assertEqual(status_get_method, "GET")
        self.assertEqual(status_get_path, f"/repos/owner/repo/commits/{sha}/statuses?per_page=100")
        status_method, status_path, status_payload = request.call_args_list[3].args
        self.assertEqual(status_method, "POST")
        self.assertEqual(status_path, f"/repos/owner/repo/statuses/{sha}")
        self.assertEqual(status_payload["context"], "Trusted autonomy admission")
        self.assertEqual(status_payload["state"], "failure")

    @patch.dict(os.environ, {"ADMISSION_TOKEN": "unit-test", "REPO": "owner/repo"})
    @patch("autonomy_admission_check._request")
    def test_same_exact_pr_status_is_not_republished(self, request):
        request.side_effect = [
            {"check_runs": []},
            {"id": 1},
            [{
                "context": "Trusted autonomy admission",
                "target_url": "https://github.com/owner/repo/pull/17",
                "state": "success",
                "created_at": "2026-10-25T21:00:00Z",
                "creator": {"login": "github-actions[bot]"},
            }],
        ]
        self.assertTrue(admission_check.set_admission_check(17, "a" * 40, "success", "verified"))
        self.assertEqual(request.call_count, 3)

    @patch.dict(os.environ, {"ADMISSION_TOKEN": "unit-test", "REPO": "owner/repo"})
    @patch("autonomy_admission_check._request")
    def test_unverified_pr_does_not_create_a_failure_check_unless_label_was_forged(self, request):
        request.return_value = {"check_runs": []}
        self.assertFalse(
            admission_check.set_admission_check(
                19, "c" * 40, "failure", "not eligible", create_if_missing=False
            )
        )
        self.assertEqual(request.call_count, 1)
        self.assertEqual(request.call_args.args[0], "GET")


class AdmissionLifecycleProofTests(unittest.TestCase):
    def test_label_alone_is_withdrawn_when_trusted_validation_did_not_admit(self):
        number = 201
        sha = "d" * 40
        pr = {"number": number, "head": {"sha": sha, "repo": {"full_name": "owner/repo"}}, "labels": [{"name": "autonomy:admitted"}]}
        with (
            patch.dict(os.environ, {"ADMISSION_TOKEN": "unit-test", "REPO": "owner/repo"}),
            patch.object(automation, "REPO", "owner/repo"),
            patch.object(automation, "_reconcile_pr_candidate"),
            patch.object(automation, "set_admission_check") as set_check,
            patch.object(automation, "remove_label") as remove_label,
        ):
            automation.reconcile_pr(pr)
        set_check.assert_called_once()
        args, kwargs = set_check.call_args
        self.assertEqual(args[:3], (number, sha, "failure"))
        self.assertTrue(kwargs["create_if_missing"])
        remove_label.assert_called_once_with(number, "autonomy:admitted")

    def test_only_successful_trusted_validation_keeps_admission(self):
        number = 202
        sha = "e" * 40
        pr = {"number": number, "head": {"sha": sha, "repo": {"full_name": "owner/repo"}}, "labels": [{"name": "autonomy:admitted"}]}
        def verified(candidate):
            automation.VERIFIED_ADMISSION_HEADS.add((number, sha))
            automation.set_admission_check(number, sha, "success", "current trusted evidence passed")
        with (
            patch.dict(os.environ, {"ADMISSION_TOKEN": "unit-test", "REPO": "owner/repo"}),
            patch.object(automation, "REPO", "owner/repo"),
            patch.object(automation, "_reconcile_pr_candidate", side_effect=verified),
            patch.object(automation, "set_admission_check") as set_check,
            patch.object(automation, "remove_label") as remove_label,
        ):
            automation.reconcile_pr(pr)
        self.assertEqual(set_check.call_count, 2)
        self.assertEqual(set_check.call_args_list[0].args[:3], (number, sha, "failure"))
        self.assertEqual(set_check.call_args_list[1].args[:3], (number, sha, "success"))
        remove_label.assert_not_called()


class OwnerCodexAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.sha = "f" * 40
        self.pr = {
            "number": 301,
            "state": "open",
            "draft": False,
            "user": {"login": "owner"},
            "head": {
                "ref": "codex/fix-low-risk",
                "sha": self.sha,
                "repo": {"full_name": "owner/repo"},
            },
            "base": {"ref": "main"},
            "labels": [],
            "body": "Verified routine task",
        }
        self.enterContext(patch.object(automation, "REPO", "owner/repo"))
        self.enterContext(patch.object(automation, "DEFAULT_BRANCH", "main"))
        self.enterContext(patch.object(automation, "REPAIR_APP_LOGIN", "repair[bot]"))

    def test_owner_authored_same_repo_codex_branch_is_recognized(self):
        self.assertTrue(automation.is_owner_codex_pr(self.pr))
        self.assertEqual(automation.automation_kind(self.pr), "codex")

    def test_fork_author_draft_and_non_codex_branches_are_not_eligible(self):
        for change in (
            {"head": {"ref": "codex/fix-low-risk", "sha": self.sha, "repo": {"full_name": "fork/repo"}}},
            {"user": {"login": "someone-else"}},
            {"head": {"ref": "feature/fix-low-risk", "sha": self.sha, "repo": {"full_name": "owner/repo"}}},
            {"draft": True},
        ):
            candidate = copy.deepcopy(self.pr)
            candidate.update(change)
            self.assertFalse(automation.is_owner_codex_pr(candidate))

    def test_stale_risk_hold_is_cleared_when_diff_becomes_low_risk(self):
        pr = copy.deepcopy(self.pr)
        pr["labels"] = [{"name": automation.RISK_APPROVAL_LABEL}]
        remove = self.enterContext(patch.object(automation, "remove_label"))

        held = automation.require_operator_risk_approval(pr, ["docs/runbook.md"], "codex")

        self.assertFalse(held)
        remove.assert_called_once_with(pr["number"], automation.RISK_APPROVAL_LABEL)

    def test_owner_exact_head_risk_approval(self):
        owner_review = {
            "state": "APPROVED",
            "commit_id": self.sha,
            "submitted_at": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
            "user": {"login": "owner"},
        }
        with patch.object(
            automation,
            "get",
            side_effect=lambda endpoint: [owner_review] if "/reviews?" in endpoint else [],
        ):
            self.assertTrue(automation.has_operator_risk_approval(int(self.pr['number']), self.sha))

        later_other_head_review = dict(owner_review, commit_id="b" * 40, state="CHANGES_REQUESTED")
        owner_comment = {
            "body": f"/risk-approve  {self.sha} ",
            "created_at": (datetime.now(timezone.utc) - timedelta(minutes=4)).isoformat(),
            "user": {"login": "owner"},
        }
        with patch.object(
            automation,
            "get",
            side_effect=lambda endpoint: (
                [later_other_head_review] if "/reviews?" in endpoint
                else [owner_comment] if "/comments?" in endpoint
                else []
            ),
        ):
            self.assertTrue(automation.has_operator_risk_approval(int(self.pr['number']), self.sha))
            self.assertFalse(automation.has_operator_risk_approval(int(self.pr["number"]), "b" * 40))

        rejected_review = dict(owner_review, state="CHANGES_REQUESTED")
        owner_comment = {
            "body": f"/risk-approve {self.sha}",
            "created_at": (datetime.now(timezone.utc) - timedelta(minutes=4)).isoformat(),
            "user": {"login": "owner"},
        }
        with patch.object(
            automation,
            "get",
            side_effect=lambda endpoint: (
                [rejected_review] if "/reviews?" in endpoint
                else [owner_comment] if "/comments?" in endpoint
                else []
            ),
        ):
            self.assertTrue(automation.has_operator_risk_approval(int(self.pr['number']), self.sha))

    def test_sensitive_owner_codex_changes_require_operator_risk_approval(self):
        with (
            patch.dict(os.environ, {"ADMISSION_TOKEN": "unit-test", "REPO": "owner/repo"}),
            patch.object(automation, "pr_files", return_value=[".github/workflows/ci.yml"]),
            patch.object(automation, "has_operator_risk_approval", return_value=False),
            patch.object(automation, "add_labels") as add_risk_label,
            patch.object(automation, "comment") as risk_comment,
            patch.object(automation, "admit_to_github_native_auto_merge") as admit,
            patch.object(automation, "set_admission_check"),
            patch.object(automation, "remove_label"),
        ):
            automation.reconcile_pr(self.pr)
        add_risk_label.assert_called_once_with(
            int(self.pr["number"]), [automation.RISK_APPROVAL_LABEL]
        )
        risk_comment.assert_called_once()
        admit.assert_not_called()




class AdmissionRetryDelayTests(unittest.TestCase):
    @patch("autonomy_admission_check.time.time", return_value=30)
    def test_retry_after_http_date_is_parsed(self, _now):
        self.assertEqual(
            admission_check._retry_delay(
                "Thu, 01 Jan 1970 00:00:45 GMT", None, None, 0
            ),
            15.0,
        )

    def test_delta_seconds_and_invalid_headers(self):
        self.assertEqual(admission_check._retry_delay("5", None, None, 0), 5.0)
        self.assertEqual(admission_check._retry_delay("invalid", None, None, 2), 4.0)

    @patch("autonomy_admission_check.time.time", return_value=30)
    def test_rate_limit_reset_is_bounded(self, _now):
        self.assertEqual(admission_check._retry_delay(None, "100", "0", 1), 30.0)



class NativeAutoMergeCurrentLabelTests(unittest.TestCase):
    def test_fresh_hold_label_blocks_auto_merge_enable(self):
        summary = {
            "number": 7,
            "labels": [{"name": "autonomy:admitted"}],
            "node_id": "PR_node_7",
        }
        detail = {
            "state": "open",
            "draft": False,
            "base": {"ref": "main"},
            "head": {"sha": "a" * 40},
            "mergeable": True,
            "labels": [
                {"name": "autonomy:admitted"},
                {"name": "autonomy:human-hold"},
            ],
        }
        with (
            patch.object(native_auto_merge, "merge_request", return_value=None),
            patch.object(native_auto_merge, "request", return_value=detail),
            patch.object(native_auto_merge, "admission_check", return_value=(True, True)),
            patch.object(native_auto_merge, "enable") as enable,
        ):
            native_auto_merge.reconcile(summary)
        enable.assert_not_called()

    def test_removed_admission_label_preserves_user_auto_merge_request(self):
        summary = {
            "number": 7,
            "labels": [{"name": "autonomy:admitted"}],
            "node_id": "PR_node_7",
        }
        detail = {
            "state": "open",
            "draft": False,
            "base": {"ref": "main"},
            "head": {"sha": "a" * 40},
            "mergeable": True,
            "labels": [],
        }
        active = {"enabledAt": "2026-01-01T00:00:00Z", "mergeMethod": "SQUASH"}
        with (
            patch.object(native_auto_merge, "merge_request", return_value=active),
            patch.object(native_auto_merge, "request", return_value=detail),
            patch.object(native_auto_merge, "admission_check", return_value=(False, True)),
            patch.object(native_auto_merge, "disable") as disable,
        ):
            native_auto_merge.reconcile(summary)
        disable.assert_not_called()

    def test_uncomputed_mergeability_preserves_existing_auto_merge(self):
        summary = {
            "number": 7,
            "labels": [{"name": "autonomy:admitted"}],
            "node_id": "PR_node_7",
        }
        detail = {
            "state": "open",
            "draft": False,
            "base": {"ref": "main"},
            "head": {"sha": "a" * 40},
            "mergeable": None,
            "labels": [{"name": "autonomy:admitted"}],
        }
        active = {"enabledAt": "2026-01-01T00:00:00Z", "mergeMethod": "SQUASH"}
        with (
            patch.object(native_auto_merge, "merge_request", return_value=active),
            patch.object(native_auto_merge, "request", return_value=detail),
            patch.object(native_auto_merge, "admission_check", return_value=(True, True)),
            patch.object(native_auto_merge, "enable") as enable,
            patch.object(native_auto_merge, "disable") as disable,
        ):
            native_auto_merge.reconcile(summary)
        enable.assert_not_called()
        disable.assert_not_called()

    def test_admission_evidence_from_another_pr_does_not_count(self):
        sha = "a" * 40
        statuses = [{
            "context": native_auto_merge.ADMISSION_CHECK,
            "target_url": "https://github.com/owner/repo/pull/99",
            "state": "success",
            "created_at": "2026-10-25T21:00:00Z",
            "creator": {"login": "github-actions[bot]"},
        }]
        with (
            patch.object(native_auto_merge, "REPO", "owner/repo"),
            patch.object(native_auto_merge, "request", return_value=statuses),
        ):
            self.assertEqual(native_auto_merge.admission_check(7, sha), (False, False))

    def test_exact_pr_successful_status_counts_for_admission(self):
        sha = "a" * 40
        statuses = [{
            "context": native_auto_merge.ADMISSION_CHECK,
            "target_url": "https://github.com/owner/repo/pull/7",
            "state": "success",
            "created_at": "2026-10-25T21:00:00Z",
            "creator": {"login": "github-actions[bot]"},
        }]
        with (
            patch.object(native_auto_merge, "REPO", "owner/repo"),
            patch.object(native_auto_merge, "request", return_value=statuses),
        ):
            self.assertEqual(native_auto_merge.admission_check(7, sha), (True, True))
    def test_open_pr_listing_fails_closed_at_safety_limit(self):
        page = [{"number": number} for number in range(100)]
        with patch.object(native_auto_merge, "request", side_effect=[page] * 10) as request:
            with self.assertRaisesRegex(RuntimeError, "1,000-item safety limit"):
                native_auto_merge.pages("/repos/owner/repo/pulls?state=open")
        self.assertEqual(request.call_count, 10)


    def test_native_merge_method_uses_a_strategy_enabled_by_repo(self):
        with patch.object(
            native_auto_merge,
            "request",
            return_value={"allow_squash_merge": False, "allow_merge_commit": True, "allow_rebase_merge": True},
        ):
            self.assertEqual(native_auto_merge.merge_method(), "MERGE")




class RiskApprovalExpiryTests(unittest.TestCase):
    def setUp(self):
        self.sha = "a" * 40

    def test_approval_ttl_is_explicitly_bounded(self):
        self.assertEqual(automation.RISK_APPROVAL_TTL.days, 7)

    def test_recent_exact_head_owner_review_is_accepted(self):
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        with patch.object(automation, "REPO", "owner/repo"), patch.object(
            automation, "get",
            side_effect=[
                [{"user": {"login": "owner"}, "state": "APPROVED", "commit_id": self.sha, "submitted_at": now}],
                [],
            ],
        ):
            self.assertTrue(automation.has_operator_risk_approval(42, self.sha))

    def test_expired_or_wrong_head_review_is_rejected(self):
        from datetime import datetime, timedelta, timezone
        old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
        cases = [
            (self.sha, old),
            ("b" * 40, datetime.now(timezone.utc).isoformat()),
        ]
        for commit_id, submitted_at in cases:
            with self.subTest(commit_id=commit_id, submitted_at=submitted_at), patch.object(
                automation, "REPO", "owner/repo"
            ), patch.object(
                automation, "get",
                side_effect=[
                    [{"user": {"login": "owner"}, "state": "APPROVED", "commit_id": commit_id, "submitted_at": submitted_at}],
                    [],
                ],
            ):
                self.assertFalse(automation.has_operator_risk_approval(42, self.sha))

    def test_exact_head_approval_comment_is_accepted_only_while_fresh(self):
        from datetime import datetime, timedelta, timezone
        fresh = datetime.now(timezone.utc).isoformat()
        stale = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
        for timestamp, expected in ((fresh, True), (stale, False)):
            with self.subTest(timestamp=timestamp), patch.object(
                automation, "REPO", "owner/repo"
            ), patch.object(
                automation, "get",
                side_effect=[
                    [],
                    [{"user": {"login": "owner"}, "body": f"/risk-approve {self.sha}", "created_at": timestamp}],
                ],
            ):
                self.assertEqual(
                    automation.has_operator_risk_approval(42, self.sha), expected
                )



class DeterministicFailureRoutingTests(unittest.TestCase):
    def test_repository_defects_and_operational_failures_are_distinct(self):
        from kilo_failure_classifier import repairable_failed_steps
        code = ["Run ruff lint", "Run eslint lint", "Verify pinned Node/npm toolchain",
                "Run pytest", "Build Cloudflare worker bundle", "Run CodeQL security analysis",
                "Run actionlint", "Validate Renovate dependency config",
                "Run Cloudflare worker smoke tests", "Run background worker tests",
                "Run Cloudflare health check tests"]
        operations = ["Set up Python", "Install dependencies", "Upload test artifact",
                      "Runner lost communication", "Check account quota", "Mint deployment token",
                      "autofix", "Wait for deployment", "External service unavailable",
                      "Set-up Python", "Run deployment smoke test", "Run Cloudflare live tests"]
        self.assertEqual(repairable_failed_steps(code + operations), code)

    def test_job_context_does_not_suppress_or_create_repair(self):
        import importlib
        with patch.dict(os.environ, {"GITHUB_EVENT_NAME": "workflow_run",
                                     "DEFAULT_BRANCH": "main", "GITHUB_REPOSITORY": "owner/repo",
                                     "GH_TOKEN": "unit-test"}):
            router = importlib.import_module("pr_repair_router")
        jobs = [{"name": "Lint, type and security checks", "conclusion": "failure",
                 "steps": [{"name": "Run ruff", "conclusion": "failure"},
                           {"name": "Set up Python", "conclusion": "failure"}]},
                {"name": "Setup and build", "conclusion": "failure",
                 "steps": [{"name": "Run pytest", "conclusion": "failure"}]},
                {"name": "Unit tests", "conclusion": "success",
                 "steps": [{"name": "Run pytest", "conclusion": "failure"}]}]
        with patch.object(router, "api", return_value={"jobs": jobs}):
            self.assertEqual(router.failed_run_steps(17), [
                "Lint, type and security checks: Run ruff", "Setup and build: Run pytest"])


class RoutineActionAdmissionTests(unittest.TestCase):
    def test_action_pin_only_update_boundary(self):
        from routine_action_admission import action_pin_updates
        old = "      - uses: actions/setup-node@" + "a" * 40 + " # v7.0.0\n"
        new = "      - uses: actions/setup-node@" + "b" * 40 + " # v7.1.0\n"
        self.assertEqual(action_pin_updates(old, new), {("actions/setup-node", "v7.1.0", "b" * 40)})
        for changed in (
            new.replace("v7.1.0", "v8.0.0"),
            new.replace("v7.1.0", "v6.9.0"),
            new.replace("actions/setup-node", "other/setup-node"),
            new.replace("b" * 40, "main"),
            new + "      permissions: write-all\n",
            new.replace("      - ", "        - "),
        ):
            self.assertIsNone(action_pin_updates(old, changed))

    def test_wrong_or_unverified_upstream_tag_is_rejected(self):
        from routine_action_admission import tag_matches
        self.assertFalse(tag_matches(lambda _: {"object": {"type": "commit", "sha": "a" * 40}}, "actions/setup-node", "v7.1.0", "b" * 40))
        self.assertTrue(tag_matches(lambda _: {"object": {"type": "commit", "sha": "b" * 40}}, "actions/setup-node", "v7.1.0", "b" * 40))

    def test_non_renovate_or_non_workflow_never_fetches_evidence(self):
        from routine_action_admission import verified_routine_action_update
        repo = "owner/repo"
        pr = {"number": 1, "state": "open", "user": {"login": "renovate[bot]"},
              "labels": [{"name": "dependency:auto-eligible"}],
              "head": {"sha": "b" * 40, "ref": "renovate/action", "repo": {"full_name": repo}},
              "base": {"sha": "a" * 40, "ref": "main"}}
        def no_api(_):
            self.fail("Untrusted changes must not enter the routine lane")
        self.assertFalse(verified_routine_action_update(pr, ["package.json"], no_api, repo, "main"))
        pr["user"]["login"] = "untrusted-bot"
        self.assertFalse(verified_routine_action_update(pr, [".github/workflows/ci.yml"], no_api, repo, "main"))


class RoutineActionEvidenceTests(unittest.TestCase):
    def test_complete_evidence_and_fail_closed_cases(self):
        import base64
        from routine_action_admission import verified_routine_action_update
        repo = "owner/repo"
        base, head = "a" * 40, "b" * 40
        old_pin, new_pin = "c" * 40, "d" * 40
        path = ".github/workflows/ci.yml"
        pr = {"number": 1, "state": "open", "user": {"login": "renovate[bot]"},
              "labels": [{"name": "dependency:auto-eligible"}],
              "head": {"sha": head, "ref": "renovate/actions-setup-node-7.x",
                       "repo": {"full_name": repo}},
              "base": {"sha": base, "ref": "main"}}

        def fixture():
            prefix = f"/repos/{repo}"
            result = {
                f"{prefix}/compare/{base}...{head}": {
                    "merge_base_commit": {"sha": base},
                    "files": [{"filename": path, "status": "modified"}],
                },
                f"{prefix}/pulls/1": copy.deepcopy(pr),
                "/repos/actions/setup-node/git/ref/tags/v7.1.0": {
                    "object": {"type": "commit", "sha": new_pin},
                },
            }
            for commit, name, pin, tag in ((base, "before", old_pin, "v7.0.0"),
                                           (head, "after", new_pin, "v7.1.0")):
                result[f"{prefix}/git/commits/{commit}"] = {"tree": {"sha": name + "-root"}}
                result[f"{prefix}/git/trees/{name}-root"] = {
                    "tree": [{"path": ".github", "type": "tree", "mode": "040000", "sha": name + "-gh"}]}
                result[f"{prefix}/git/trees/{name}-gh"] = {
                    "tree": [{"path": "workflows", "type": "tree", "mode": "040000", "sha": name + "-wf"}]}
                result[f"{prefix}/git/trees/{name}-wf"] = {
                    "tree": [{"path": "ci.yml", "type": "blob", "mode": "100644", "sha": name + "-blob"}]}
                content = f"      - uses: actions/setup-node@{pin} # {tag}\n"
                result[f"{prefix}/git/blobs/{name}-blob"] = {
                    "encoding": "base64", "size": len(content),
                    "content": base64.b64encode(content.encode()).decode()}
            return result

        evidence = fixture()
        self.assertTrue(verified_routine_action_update(pr, [path], evidence.__getitem__, repo, "main"))
        for reason in ("base moved", "extra file", "new tag mismatch", "hold", "symlink"):
            evidence = fixture()
            prefix = f"/repos/{repo}"
            if reason == "base moved":
                evidence[f"{prefix}/pulls/1"]["base"]["sha"] = "e" * 40
            elif reason == "extra file":
                evidence[f"{prefix}/compare/{base}...{head}"]["files"].append(
                    {"filename": "package.json", "status": "modified"})
            elif reason == "new tag mismatch":
                evidence["/repos/actions/setup-node/git/ref/tags/v7.1.0"]["object"]["sha"] = old_pin
            elif reason == "hold":
                evidence[f"{prefix}/pulls/1"]["labels"].append({"name": "autonomy:human-hold"})
            else:
                evidence[f"{prefix}/git/trees/after-wf"]["tree"][0]["mode"] = "120000"
            with self.subTest(reason=reason):
                if reason == "symlink":
                    with self.assertRaises(ValueError):
                        verified_routine_action_update(pr, [path], evidence.__getitem__, repo, "main")
                else:
                    self.assertFalse(verified_routine_action_update(pr, [path], evidence.__getitem__, repo, "main"))


class RoutineDependencyAdmissionTests(unittest.TestCase):
    def test_manifest_version_only_boundary(self):
        from routine_dependency_admission import manifest_update
        old = {"dependencies": {"example": "^1.2.3"}, "engines": {"node": "24.21.0"},
               "scripts": {"test": "node --test"}}
        new = copy.deepcopy(old)
        new["dependencies"]["example"] = "^1.3.0"
        new["engines"]["node"] = "24.22.3"
        self.assertTrue(manifest_update(old, new))
        major = copy.deepcopy(old)
        major["dependencies"]["example"] = "^2.0.0"
        major["engines"]["node"] = "25.0.0"
        self.assertTrue(manifest_update(old, major))
        for k, value in (
            ("dependencies", {"example": "https://example.com/package.tgz"}),
            ("dependencies", {"example": "^1.3.0", "new": "1.0.0"}),
            ("scripts", {"test": "true"}),
        ):
            altered = copy.deepcopy(new)
            altered[k] = value
            self.assertFalse(manifest_update(old, altered))

    def test_python_pin_and_hash_boundaries(self):
        from routine_dependency_admission import requirements_update
        a, b = "a" * 64, "b" * 64
        old = f"example==1.2.3 \\\n    --hash=sha256:{a}\n"
        new = f"example==1.3.0 \\\n    --hash=sha256:{b}\n"
        self.assertTrue(requirements_update(old, new))
        self.assertTrue(requirements_update(old, new.replace("1.3.0", "2.0.0")))
        self.assertFalse(requirements_update(old, new.replace("1.3.0", "1.2.3")))
        self.assertFalse(requirements_update(old, "example==1.3.0\n"))
        self.assertTrue(requirements_update("litellm==1.103.2\n", "litellm==1.104.0\n"))
        self.assertFalse(requirements_update(old, new + "extra==1.0.0\n"))
        with self.assertRaises(ValueError):
            requirements_update(old, new + "--index-url https://example.com\n")
        for bogus in ("latest", "banana"):
            with self.assertRaises(ValueError):
                requirements_update(old, new.replace("1.3.0", bogus))
        self.assertTrue(requirements_update(
            "example==2.9.0.post0\nother==1.2.3\n",
            "example==2.9.0.post0\nother==1.3.0\n"))

    def test_python_direct_inputs_must_match_resulting_locks(self):
        from routine_dependency_admission import requirements_match_lock
        direct = "requests==2.1.0\nuvicorn[standard]==1.4.0\n"
        matching = "requests==2.1.0\nuvicorn[standard]==1.4.0\nurllib3==2.1.0\n"
        stale_direct = matching.replace("requests==2.1.0", "requests==2.0.0")
        self.assertTrue(requirements_match_lock([direct], matching))
        self.assertFalse(requirements_match_lock([direct], stale_direct))
        self.assertFalse(requirements_match_lock(["requests==2.0.0\n"], matching))
        self.assertTrue(requirements_match_lock(
            ["requests==2.1.0\n", "pytest==9.0.0\n"],
            matching + "pytest==9.0.0\n"))

    def test_npm_lock_registry_and_lifecycle_boundaries(self):
        import base64
        from routine_dependency_admission import npm_lock_update
        def entry(v, byte):
            return {"version": v, "resolved": f"https://registry.npmjs.org/example/-/example-{v}.tgz",
                    "integrity": "sha512-" + base64.b64encode(bytes([byte]) * 64).decode()}
        old = {"lockfileVersion": 3, "packages": {"": {"dependencies": {"example": "^1.2.3"}},
                                                "node_modules/example": entry("1.2.3", 1)}}
        new = copy.deepcopy(old)
        new["packages"][""]["dependencies"]["example"] = "^1.3.0"
        new["packages"]["node_modules/example"] = entry("1.3.0", 2)
        manifest = {"dependencies": {"example": "^1.3.0"}}
        self.assertTrue(npm_lock_update(old, new, manifest))
        for field, val in (("resolved", "https://example.com/package.tgz"), ("hasInstallScript", True),
                           ("integrity", old["packages"]["node_modules/example"]["integrity"]),
                           ("bin", {"example": "malicious.js"})):
            altered = copy.deepcopy(new)
            altered["packages"]["node_modules/example"][field] = val
            self.assertFalse(npm_lock_update(old, altered, manifest))
        altered = copy.deepcopy(new)
        altered["packages"]["node_modules/new"] = entry("1.0.0", 3)
        self.assertFalse(npm_lock_update(old, altered, manifest))

    def test_exact_head_and_complete_tree_required(self):
        import base64
        from routine_dependency_admission import verified_routine_dependency_update
        repo, b, h = "owner/HIVE", "a" * 40, "b" * 40
        pr = {"number": 1, "state": "open", "user": {"login": "renovate[bot]"},
              "labels": [{"name": "dependency:auto-eligible"}],
              "head": {"sha": h, "ref": "renovate/example", "repo": {"full_name": repo}},
              "base": {"sha": b, "ref": "main"}}
        paths = ["requirements.in", "requirements.txt"]
        prefix = f"/repos/{repo}"
        def fixture():
            result = {f"{prefix}/compare/{b}...{h}": {
                "merge_base_commit": {"sha": b}, "files": [{"filename": p, "status": "modified"} for p in paths]},
                f"{prefix}/pulls/1": copy.deepcopy(pr), f"{prefix}/commits/main": {"sha": b}}
            for sha, label, version in ((b, "old", "1.2.3"), (h, "new", "1.3.0")):
                root = label + "-root"
                result[f"{prefix}/git/commits/{sha}"] = {"tree": {"sha": root}}
                entries = []
                for i, p in enumerate(paths):
                    blob = f"{label}-{i}"
                    value = f"example=={version}\n".encode()
                    entries.append({"path": p, "sha": blob, "type": "blob", "mode": "100644"})
                    result[f"{prefix}/git/blobs/{blob}"] = {"encoding": "base64", "size": len(value),
                                                           "content": base64.b64encode(value).decode()}
                result[f"{prefix}/git/trees/{root}?recursive=1"] = {"tree": entries}
            return result
        evidence = fixture()
        self.assertTrue(verified_routine_dependency_update(pr, paths, evidence.__getitem__, repo, "main"))
        evidence[f"{prefix}/commits/main"]["sha"] = "c" * 40
        self.assertFalse(verified_routine_dependency_update(pr, paths, evidence.__getitem__, repo, "main"))
        evidence = fixture()
        evidence[f"{prefix}/git/trees/new-root?recursive=1"]["tree"].append(
            {"path": "scripts/unsafe.py", "sha": "x", "mode": "100644", "type": "blob"})
        self.assertFalse(verified_routine_dependency_update(pr, paths, evidence.__getitem__, repo, "main"))
        evidence = fixture()
        evidence[f"{prefix}/pulls/1"]["labels"].append({"name": "autonomy:human-hold"})
        self.assertFalse(verified_routine_dependency_update(pr, paths, evidence.__getitem__, repo, "main"))

    def test_resulting_python_lock_must_cover_direct_input_for_rams_hive_and_website(self):
        import base64
        import hashlib
        from routine_dependency_admission import verified_routine_dependency_update

        def scenario(repository, stale_lock=False):
            repo = f"owner/{repository}"
            base, head = "a" * 40, "b" * 40
            paths = (["requirements.in", "requirements-runtime.lock", "requirements-dev.txt"]
                     if repository == "RAMS" else ["requirements.in", "requirements.txt"])
            source_pairs = {"requirements.in": ("requests==2.0.0\n", "requests==2.1.0\n")}
            if repository == "RAMS":
                source_pairs.update({
                    "requirements-runtime.lock": (
                        "requests==2.0.0\nurllib3==2.0.0\n",
                        f"requests=={'2.0.0' if stale_lock else '2.1.0'}\nurllib3==2.1.0\n"),
                    "requirements-dev.in": (
                        "-r requirements.in\npytest==9.0.0\n",
                        "-r requirements.in\npytest==9.0.0\n"),
                    "requirements-dev.txt": (
                        "requests==2.0.0\npytest==9.0.0\nurllib3==2.0.0\n",
                        f"requests=={'2.0.0' if stale_lock else '2.1.0'}\npytest==9.0.0\nurllib3==2.1.0\n"),
                })
            else:
                source_pairs["requirements.txt"] = (
                    "requests==2.0.0\nurllib3==2.0.0\n",
                    f"requests=={'2.0.0' if stale_lock else '2.1.0'}\nurllib3==2.1.0\n")
            evidence = {
                f"/repos/{repo}/compare/{base}...{head}": {
                    "merge_base_commit": {"sha": base},
                    "files": [{"filename": p, "status": "modified"} for p in paths]},
                f"/repos/{repo}/pulls/4": {
                    "number": 4, "state": "open", "draft": False,
                    "user": {"login": "renovate[bot]"},
                    "labels": [{"name": "dependency:auto-eligible"}],
                    "head": {"sha": head, "ref": "renovate/requests", "repo": {"full_name": repo}},
                    "base": {"sha": base, "ref": "main"}},
                f"/repos/{repo}/commits/main": {"sha": base},
            }
            for commit, label, side in ((base, "old", 0), (head, "new", 1)):
                root = label + "-root"
                evidence[f"/repos/{repo}/git/commits/{commit}"] = {"tree": {"sha": root}}
                entries = []
                for index, path in enumerate(source_pairs):
                    content = source_pairs[path][side]
                    blob = hashlib.sha1(content.encode()).hexdigest()
                    entries.append({"path": path, "sha": blob, "type": "blob", "mode": "100644"})
                    encoded = base64.b64encode(content.encode()).decode()
                    evidence[f"/repos/{repo}/git/blobs/{blob}"] = {
                        "encoding": "base64", "size": len(content.encode()), "content": encoded}
                evidence[f"/repos/{repo}/git/trees/{root}?recursive=1"] = {"tree": entries}
            return repo, paths, evidence

        for repository in ("RAMS", "HIVE", "jonathan-harris-website"):
            repo, paths, evidence = scenario(repository)
            self.assertTrue(verified_routine_dependency_update(
                evidence[f"/repos/{repo}/pulls/4"], paths, evidence.__getitem__, repo, "main"))
            repo, paths, evidence = scenario(repository, stale_lock=True)
            self.assertFalse(verified_routine_dependency_update(
                evidence[f"/repos/{repo}/pulls/4"], paths, evidence.__getitem__, repo, "main"))


class PythonInputLockConsistencyTests(unittest.TestCase):
    def verify(self, repository, before, after, mutate=None):
        import base64
        import hashlib
        from routine_dependency_admission import verified_routine_dependency_update
        repo, base, head = "owner/" + repository, "a" * 40, "b" * 40
        pr = {"number": 1, "state": "open", "user": {"login": "renovate[bot]"},
              "labels": [{"name": "dependency:auto-eligible"}],
              "head": {"sha": head, "ref": "renovate/requests", "repo": {"full_name": repo}},
              "base": {"sha": base, "ref": "main"}}
        paths = sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))
        prefix = "/repos/" + repo
        responses = {f"{prefix}/compare/{base}...{head}": {
            "merge_base_commit": {"sha": base},
            "files": [{"filename": p, "status": "modified"} for p in paths]},
            f"{prefix}/pulls/1": copy.deepcopy(pr), f"{prefix}/commits/main": {"sha": base}}
        for revision, files in ((base, before), (head, after)):
            responses[f"{prefix}/git/commits/{revision}"] = {"tree": {"sha": revision}}
            entries = []
            for path, value in files.items():
                raw = value.encode()
                blob = hashlib.sha256(raw).hexdigest()
                entries.append({"path": path, "sha": blob, "type": "blob", "mode": "100644"})
                responses[f"{prefix}/git/blobs/{blob}"] = {"encoding": "base64", "size": len(raw),
                                                          "content": base64.b64encode(raw).decode()}
            responses[f"{prefix}/git/trees/{revision}?recursive=1"] = {"tree": entries}
        if mutate:
            mutate(responses, prefix, base, head)
        return verified_routine_dependency_update(pr, paths, responses.__getitem__, repo, "main")

    def test_exact_recorded_mismatch_is_rejected_for_both_repositories(self):
        for repo, lock in (("RAMS", "requirements-runtime.lock"),
                           ("jonathan-harris-website", "requirements.txt")):
            before = {"requirements.in": "requests==2.0.0\n",
                      lock: "requests==2.0.0\nurllib3==2.0.0\n"}
            invalid = {**before, "requirements.in": "requests==2.1.0\n",
                       lock: "requests==2.0.0\nurllib3==2.1.0\n"}
            valid = {**invalid, lock: "requests==2.1.0\nurllib3==2.1.0\n"}
            if repo == "RAMS":
                before.update({
                    "requirements-dev.in": "-r requirements.in\npytest==9.0.0\n",
                    "requirements-dev.txt": "requests==2.0.0\npytest==9.0.0\nurllib3==2.0.0\n",
                })
                invalid["requirements-dev.in"] = before["requirements-dev.in"]
                valid["requirements-dev.in"] = before["requirements-dev.in"]
                invalid["requirements-dev.txt"] = "requests==2.0.0\npytest==9.0.0\nurllib3==2.1.0\n"
                valid["requirements-dev.txt"] = "requests==2.1.0\npytest==9.0.0\nurllib3==2.1.0\n"
            with self.subTest(repo=repo):
                self.assertFalse(self.verify(repo, before, invalid))
                self.assertFalse(self.verify(repo, before, {**before, "requirements.in": invalid["requirements.in"]}))
                self.assertTrue(self.verify(repo, before, valid))
                self.assertTrue(self.verify(repo, before, {**before, lock: invalid[lock]}))
                self.assertFalse(self.verify(repo, before, {**before, lock: "requests==2.1.0\nurllib3==2.1.0\n"}))
                self.assertFalse(self.verify(repo, before, {**before, lock: "urllib3==2.1.0\n"}))

    def test_all_rams_pairs_and_included_runtime_inputs(self):
        from routine_dependency_admission import PYTHON_INPUTS
        for source, lock in PYTHON_INPUTS["RAMS"].items():
            before = {source: "requests==2.0.0\n", lock: "requests==2.0.0\nurllib3==2.0.0\n"}
            after = {source: "requests==2.1.0\n", lock: "requests==2.0.0\nurllib3==2.1.0\n"}
            with self.subTest(source=source):
                self.assertFalse(self.verify("RAMS", before, after))
        before = {"requirements.in": "requests==2.0.0\n", "requirements-runtime.lock": "requests==2.0.0\n",
                  "requirements-dev.in": "-r requirements.in\npytest==9.0.0\n",
                  "requirements-dev.txt": "requests==2.0.0\npytest==9.0.0\n"}
        after = {**before, "requirements.in": "requests==2.1.0\n", "requirements-runtime.lock": "requests==2.1.0\n"}
        self.assertFalse(self.verify("RAMS", before, after))
        self.assertTrue(self.verify("RAMS", before, {**after, "requirements-dev.txt": "requests==2.1.0\npytest==9.0.0\n"}))

    def test_normalised_packages_extras_and_hash_continuations(self):
        from routine_dependency_admission import requirements, lock_consistent_with_input
        pins = requirements("Example_Package[fast_mode]==1.2.3\n")[0]
        locked = requirements("example-package[fast-mode,other]==1.2.3 \\\n    --hash=sha256:" + "a" * 64 + "\n")[0]
        self.assertTrue(lock_consistent_with_input(pins, locked, preserve_extras=True))
        stripped = requirements("example-package==1.2.3\n")[0]
        self.assertTrue(lock_consistent_with_input(pins, stripped))
        self.assertFalse(lock_consistent_with_input(pins, stripped, preserve_extras=True))

    def test_constraints_are_checked_without_installing_absent_packages(self):
        from routine_dependency_admission import resolved_requirements
        files = {"requirements-dev.in": "-r requirements.in\n-c requirements-build.in\n",
                 "requirements.in": "requests==2.0.0\n", "requirements-build.in": "unused==1.0.0\n"}
        pins, constraints, _ = resolved_requirements("requirements-dev.in", files.__getitem__, set(files))
        self.assertEqual(set(pins), {"requests"})
        self.assertEqual(set(constraints), {"unused"})
        files["requirements-build.in"] = "requests==2.1.0\n"
        with self.assertRaises(ValueError):
            resolved_requirements("requirements-dev.in", files.__getitem__, set(files))

    def test_website_audit_profile_uses_the_existing_production_include(self):
        before = {"requirements.in": "requests==2.0.0\n", "requirements.txt": "requests==2.0.0\n",
                  "requirements-audit.txt": "-r requirements.in\nplaywright==1.0.0\n"}
        after = {**before, "requirements-audit.txt": "-r requirements.in\nplaywright==1.1.0\n"}
        self.assertTrue(self.verify("jonathan-harris-website", before, after))

    def test_malformed_duplicate_cyclic_and_missing_sources_fail_closed(self):
        from routine_dependency_admission import requirements, resolved_requirements
        for text in ("requests>=2.0.0\n", "requests==2.0.0\nRequests==2.0.0\n",
                     "requests==2.0.0 \\\n", "--index-url https://example.com\n"):
            with self.assertRaises(ValueError):
                requirements(text)
        files = {"requirements.in": "-r requirements-dev.in\n", "requirements-dev.in": "-r requirements.in\n"}
        with self.assertRaises(ValueError):
            resolved_requirements("requirements.in", files.__getitem__, set(files))
        before = {"requirements.in": "requests==2.0.0\n"}
        self.assertFalse(self.verify("RAMS", before, {"requirements.in": "requests==2.1.0\n"}))

    def test_immutable_tree_regular_files_and_moving_heads_remain_required(self):
        before = {"requirements.in": "requests==2.0.0\n", "requirements-runtime.lock": "requests==2.0.0\n"}
        before.update({"requirements-dev.in": "-r requirements.in\npytest==9.0.0\n",
                       "requirements-dev.txt": "requests==2.0.0\npytest==9.0.0\n"})
        after = {p: "requests==2.1.0\n" for p in before}
        after["requirements-dev.in"] = "-r requirements.in\npytest==9.0.0\n"
        after["requirements-dev.txt"] = "requests==2.1.0\npytest==9.0.0\n"
        def moved(responses, prefix, base, head):
            responses[f"{prefix}/pulls/1"]["head"]["sha"] = "c" * 40
        self.assertFalse(self.verify("RAMS", before, after, moved))
        def truncated(responses, prefix, base, head):
            responses[f"{prefix}/git/trees/{head}?recursive=1"]["truncated"] = True
        with self.assertRaises(ValueError):
            self.verify("RAMS", before, after, truncated)
        def symlink(responses, prefix, base, head):
            responses[f"{prefix}/git/trees/{head}?recursive=1"]["tree"][0]["mode"] = "120000"
        with self.assertRaises(ValueError):
            self.verify("RAMS", before, after, symlink)


if __name__ == "__main__":
    unittest.main()


class KiloControlPlaneProtectionTests(unittest.TestCase):
    def test_kilo_cannot_change_project_overrides_or_its_repair_contract(self):
        root = Path(__file__).resolve().parents[2]
        policy = json.loads((root / "kilo.jsonc").read_text(encoding="utf-8"))
        protected = (
            ".kilo/**",
            ".kilocode/**",
            ".github/kilo-machine-repair-contract.md",
        )
        for tool in ("edit", "write", "apply_patch"):
            rules = policy["permission"][tool]
            for pattern in protected:
                self.assertEqual(rules[pattern], "deny")
                self.assertLess(list(rules).index("*"), list(rules).index(pattern))
