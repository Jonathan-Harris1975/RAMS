"""Behavioural blocker-recovery tests; all network calls are mocked."""

from io import StringIO
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("GITHUB_REPOSITORY", "owner/repo")
os.environ.setdefault("GH_TOKEN", "test-token")
os.environ.setdefault("GITHUB_EVENT_NAME", "schedule")
os.environ.setdefault("DEFAULT_BRANCH", "main")
os.environ.setdefault("KILO_DEBUG_TRIGGER_URL", "https://hooks.kilosessions.ai/test")
sys.path.insert(0, str(Path(__file__).parent))
import pr_blocker_recovery as m


class Recovery(unittest.TestCase):
    def test_old_same_head_handoffs_require_proven_rejection(self):
        marker = "<!-- kilo-auto-repair:" + "a" * 40 + ":review -->"
        rejected = {
            "user": {"login": "github-actions[bot]"},
            "body": marker + r"\n" + "dispatch-state: rejected-http-429",
            "created_at": "2020-01-01T00:30:00Z",
        }
        for state, created_at in (
            ("pending", "2020-01-01T00:00:00Z"),
            ("accepted", "2020-01-01T00:00:00Z"),
            ("accepted", None),
            ("accepted", "not-a-timestamp"),
            ("accepted-ack-failed", "2020-01-01T00:00:00Z"),
            ("uncertain-http-503", "2020-01-01T00:00:00Z"),
            ("rejected-http-408", "2020-01-01T00:00:00Z"),
            ("rejected-http-409", "2020-01-01T00:00:00Z"),
            ("unknown\nNot equivalent to dispatch-state: rejected-http-429", "2020-01-01T00:00:00Z"),
        ):
            for legacy_separator in ("\n", r"\n"):
                with self.subTest(state=state, created_at=created_at, separator=legacy_separator):
                    comment = {
                        "user": {"login": "github-actions[bot]"},
                        "body": marker + legacy_separator + "dispatch-state: " + state,
                        "created_at": created_at,
                    }
                    with (
                        patch.object(m.router, "all_pages", return_value=[rejected, comment]),
                        patch.object(m.router, "api") as api,
                        patch.object(m.router.urllib.request, "urlopen") as trigger,
                        patch("builtins.print") as log,
                    ):
                        self.assertEqual(m.router.dispatch(self.pr, "review", ["finding"]), "already-requested")
                    api.assert_not_called()
                    trigger.assert_not_called()
                    self.assertIn("confirm its outcome with Kilo", str(log.call_args))

    def test_two_recorded_rejections_exhaust_dispatch_budget(self):
        marker = "<!-- kilo-auto-repair:" + "a" * 40 + ":review -->"
        rejected = {
            "user": {"login": "github-actions[bot]"},
            "body": marker + r"\n" + "dispatch-state: rejected-http-429",
        }
        with (
            patch.object(m.router, "all_pages", return_value=[rejected, rejected.copy()]),
            patch.object(m.router, "api") as api,
            patch.object(m.router.urllib.request, "urlopen") as trigger,
        ):
            self.assertEqual(m.router.dispatch(self.pr, "review", ["finding"]), "attempt-limit")
        api.assert_not_called()
        trigger.assert_not_called()

    def test_unresolved_handoff_escalates_once_without_dispatch_on_restart(self):
        marker = "<!-- kilo-auto-repair:" + "a" * 40 + ":review -->"
        comment = {"id": 9, "user": {"login": "github-actions[bot]"},
                   "body": marker + "\ndispatch-state: accepted\nOriginal acceptance retained.",
                   "created_at": "2020-01-01T00:00:00Z"}
        original = comment["body"]
        patches = []
        def api(method, path, payload=None):
            self.assertEqual(path, "/repos/owner/repo/issues/comments/9")
            if method == "PATCH":
                patches.append(payload)
                comment["body"] = payload["body"]
            return copy.deepcopy(comment)
        with (patch.object(m.router, "all_pages", side_effect=lambda path: [copy.deepcopy(comment)]),
              patch.object(m.router, "api", side_effect=api),
              patch.object(m.router.urllib.request, "urlopen") as provider):
            for _ in range(3):
                self.assertEqual(m.router.dispatch(self.pr, "review", ["finding"]), "already-requested")
        self.assertEqual(len(patches), 1)
        self.assertTrue(comment["body"].startswith(original))
        self.assertIn("kilo-repair-escalation:", comment["body"])
        self.assertIn("authenticated terminal outcome", comment["body"])
        provider.assert_not_called()

    def test_escalation_recovers_lost_acknowledgement_without_duplicate(self):
        marker = "<!-- kilo-auto-repair:" + "a" * 40 + ":review -->"
        comment = {"id": 9, "user": {"login": "github-actions[bot]"},
                   "body": marker + "\ndispatch-state: pending"}
        def api(method, path, payload=None):
            if method == "PATCH":
                comment["body"] = payload["body"]
                raise RuntimeError("response lost after persistence")
            return copy.deepcopy(comment)
        with patch.object(m.router, "api", side_effect=api) as github:
            with self.assertRaisesRegex(RuntimeError, "response lost"):
                m.router.escalate_handoff([copy.deepcopy(comment)], marker, "unresolved")
            self.assertTrue(m.router.escalate_handoff([copy.deepcopy(comment)], marker, "unresolved"))
        self.assertEqual(github.call_count, 2)

    def test_escalation_rechecks_trusted_reservation_before_mutation(self):
        marker = "<!-- kilo-auto-repair:" + "a" * 40 + ":review -->"
        original = {"id": 9, "user": {"login": "github-actions[bot]"}, "body": marker + "\ndispatch-state: pending"}
        for changed in ({**original, "body": "unrelated comment"},
                        {**original, "user": {"login": "untrusted"}}):
            with self.subTest(changed=changed), patch.object(m.router, "api", return_value=changed) as github:
                self.assertFalse(m.router.escalate_handoff([original], marker, "unresolved"))
                github.assert_called_once_with("GET", "/repos/owner/repo/issues/comments/9")

    def test_exhaustion_escalation_preserves_rejection_and_budget(self):
        marker = "<!-- kilo-auto-repair:" + "a" * 40 + ":review -->"
        comments = [{"id": n, "user": {"login": "github-actions[bot]"},
                     "body": marker + "\ndispatch-state: rejected-http-429"} for n in (1, 2)]
        def api(method, path, payload=None):
            self.assertEqual(path, "/repos/owner/repo/issues/comments/2")
            if method == "PATCH":
                comments[1]["body"] = payload["body"]
            return copy.deepcopy(comments[1])
        with (patch.object(m.router, "all_pages", side_effect=lambda path: copy.deepcopy(comments)),
              patch.object(m.router, "api", side_effect=api) as github,
              patch.object(m.router.urllib.request, "urlopen") as provider):
            for _ in range(2):
                self.assertEqual(m.router.dispatch(self.pr, "review", ["finding"]), "attempt-limit")
        self.assertEqual(github.call_count, 2)
        self.assertTrue(m.router.explicit_rejection_status(comments[1]["body"], marker))
        provider.assert_not_called()

    def setUp(self):
        self.pr = {
            "number": 7,
            "html_url": "https://github.com/owner/repo/pull/7",
            "state": "open",
            "draft": False,
            "labels": [],
            "user": {"login": "owner"},
            "head": {"sha": "a" * 40, "ref": "ci/test", "repo": {"full_name": "owner/repo"}},
            "base": {"ref": "main", "sha": "b" * 40},
            "mergeable": True,
            "mergeable_state": "clean",
        }
        self.thread = {
            "id": "PRRT_test",
            "isResolved": False,
            "isOutdated": True,
            "path": ".github/workflows/security.yml",
            "line": None,
            "comments": {
                "nodes": [
                    {
                        "body": "Fix the missing independent validation in the current security workflow.",
                        "author": {"login": "kilo-code-bot"},
                    }
                ]
            },
        }
        self.config = patch.multiple(
            m.router,
            REPO="owner/repo",
            DEFAULT="main",
            KILO_IMPLEMENTER="kilo-code-bot[bot]",
            REPAIR_APP_LOGIN="repair[bot]",
        )
        self.config.start()
        self.addCleanup(self.config.stop)

    @patch.dict(os.environ, {"KILO_REPAIR_TRIGGER_URL": "https://hooks.kilosessions.ai/test"}, clear=False)
    def test_ordinary_repair_updates_only_the_existing_pr(self):
        with (
            patch.object(m.router, "all_pages", return_value=[]),
            patch.object(m.router, "active_implementation", return_value=None),
            patch.object(m.router, "pr_details", return_value=self.pr),
            patch.object(m.router, "valid_kilo_webhook_url", return_value=True),
            patch.object(m.router, "api", return_value={"id": 99}),
            patch.object(m.router.urllib.request, "urlopen") as send,
        ):
            send.return_value.__enter__.return_value.status = 202
            self.assertEqual(m.router.dispatch(self.pr, "review", ["verified finding"]), "requested")
        data = json.loads(send.call_args.args[0].data)
        self.assertEqual(data["repair_mode"], "existing-pr-only")
        self.assertEqual(data["target_branch"], self.pr["head"]["ref"])
        self.assertEqual(data["source_sha"], self.pr["head"]["sha"])
        self.assertEqual(data["target_base_sha"], self.pr["base"]["sha"])
        self.assertIs(data["allow_new_pull_request"], False)
        self.assertNotIn("create one implementation PR", data["task"])

    def test_ordinary_repair_does_not_dispatch_after_target_moves(self):
        for key, changed_value in (("sha", "c" * 40), ("ref", "fix/moved")):
            with self.subTest(key=key):
                changed = copy.deepcopy(self.pr)
                changed["head"][key] = changed_value
                with (
                    patch.object(m.router, "all_pages", return_value=[]),
                    patch.object(m.router, "active_implementation", return_value=None),
                    patch.object(m.router, "pr_details", return_value=changed),
                    patch.object(m.router, "valid_kilo_webhook_url", return_value=True),
                    patch.object(m.router, "api") as api,
                    patch.object(m.router.urllib.request, "urlopen") as send,
                ):
                    self.assertEqual(m.router.dispatch(self.pr, "review", ["finding"]), "changed-before-dispatch")
                self.assertFalse(any(call.args[0] == "POST" for call in api.call_args_list))
                send.assert_not_called()

    def receipt(self, author="repair[bot]", sha=None, base=None):
        return {
            "user": {"login": author},
            "body": "<!-- pr-blocker-resolution:"
            + json.dumps(
                {
                    "sha": sha or "a" * 40,
                    "base_sha": base or "b" * 40,
                    "threads": [
                        {
                            "id": "PRRT_test",
                            "evidence": "Implemented independent validation at workflow line 35; regression tests passed.",
                        }
                    ],
                }
            )
            + " -->",
        }

    def api(self, method, path, payload=None):
        if path.endswith("/commits/main"):
            return {"sha": "b" * 40}
        if path == "/graphql":
            return {"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}}
        raise AssertionError((method, path))

    def test_conflict_routes_even_without_failed_ci(self):
        self.pr.update(mergeable=False, mergeable_state="dirty")
        with (
            patch.object(m.router, "pr_details", return_value=self.pr),
            patch.object(m.router, "api", side_effect=self.api),
            patch.object(m.router, "dispatch", return_value="requested") as dispatch,
            patch.object(m, "review_threads") as threads,
        ):
            result = m.recover(7)
        self.assertEqual(result["state"], "conflict-requested")
        self.assertEqual(dispatch.call_args.args[1], "merge-conflict-" + "b" * 40)
        threads.assert_not_called()

    def test_behind_branch_routes_existing_source_update(self):
        self.pr["mergeable_state"] = "behind"
        with (
            patch.object(m.router, "pr_details", return_value=self.pr),
            patch.object(m.router, "api", side_effect=self.api),
            patch.object(m.router, "dispatch", return_value="requested") as dispatch,
        ):
            self.assertEqual(m.recover(7)["state"], "behind-requested")
        self.assertEqual(dispatch.call_args.args[1], "branch-behind-" + "b" * 40)

    def test_exhausted_attempts_are_visible_not_reported_as_requested(self):
        self.pr["mergeable"] = False
        with (
            patch.object(m.router, "pr_details", return_value=self.pr),
            patch.object(m.router, "api", side_effect=self.api),
            patch.object(m.router, "dispatch", return_value="attempt-limit"),
        ):
            self.assertEqual(m.recover(7)["state"], "conflict-attempt-limit")

    def test_unknown_mergeability_does_not_guess(self):
        self.pr["mergeable"] = None
        with (
            patch.object(m.router, "pr_details", return_value=self.pr),
            patch.object(m.router, "api", side_effect=self.api),
            patch.object(m.router, "dispatch") as dispatch,
        ):
            self.assertEqual(m.recover(7)["state"], "mergeability-pending")
        dispatch.assert_not_called()

    def test_every_owner_hold_is_respected(self):
        self.assertIn("autonomy:human-hold", m.HOLD_LABELS)
        for label in m.HOLD_LABELS:
            self.pr["labels"] = [{"name": label}]
            with (
                patch.object(m.router, "pr_details", return_value=self.pr),
                patch.object(m.router, "api") as api,
            ):
                self.assertEqual(m.recover(7)["state"], "excluded")
                api.assert_not_called()

    def test_ineligible_pr_is_excluded(self):
        with patch.object(m.router, "pr_details", return_value=None):
            self.assertEqual(m.recover(7)["state"], "excluded")

    def test_receipt_rejects_untrusted_author_and_stale_tips(self):
        for receipt in [
            self.receipt(author="owner"),
            self.receipt(sha="c" * 40),
            self.receipt(base="c" * 40),
        ]:
            self.assertEqual(m.verified_receipts([receipt], "a" * 40, "b" * 40), {})
        self.assertIn("PRRT_test", m.verified_receipts([self.receipt()], "a" * 40, "b" * 40))
        self.assertEqual(
            m.verified_receipts([self.receipt(author="kilo-code-bot[bot]")], "a" * 40, "b" * 40), {}
        )

    def test_receipt_accepts_configured_app_identity(self):
        self.assertIn(
            "PRRT_test",
            m.verified_receipts([self.receipt(author="repair[bot]")], "a" * 40, "b" * 40),
        )

    def test_receipt_rejects_missing_implementation_evidence(self):
        receipt = self.receipt()
        receipt["body"] = receipt["body"].replace(
            "Implemented independent validation at workflow line 35; regression tests passed.",
            "fixed",
        )
        self.assertEqual(m.verified_receipts([receipt], "a" * 40, "b" * 40), {})

    def test_outdated_thread_is_routed_not_blindly_resolved(self):
        with (
            patch.object(m.router, "pr_details", return_value=self.pr),
            patch.object(m.router, "api", side_effect=self.api) as api,
            patch.object(m, "review_threads", return_value=[self.thread]),
            patch.object(m.router, "all_pages", return_value=[]),
            patch.object(m.router, "dispatch") as dispatch,
        ):
            self.assertEqual(m.recover(7)["bot_threads_remaining"], 1)
        self.assertFalse(any(c.args[1] == "/graphql" for c in api.call_args_list))
        dispatch.assert_called_once()

    def test_verified_receipt_and_required_checks_resolve_thread(self):
        with (
            patch.object(m.router, "pr_details", return_value=self.pr),
            patch.object(m.router, "api", side_effect=self.api),
            patch.object(m, "review_threads", return_value=[self.thread]),
            patch.object(m.router, "all_pages", return_value=[self.receipt()]),
            patch.object(m, "required_checks_pass", return_value=True),
            patch.object(m.router, "dispatch") as dispatch,
        ):
            self.assertEqual(m.recover(7)["resolved"], ["PRRT_test"])
        dispatch.assert_not_called()

    def test_failed_required_checks_preserve_review(self):
        with (
            patch.object(m.router, "pr_details", return_value=self.pr),
            patch.object(m.router, "api", side_effect=self.api) as api,
            patch.object(m, "review_threads", return_value=[self.thread]),
            patch.object(m.router, "all_pages", return_value=[self.receipt()]),
            patch.object(m, "required_checks_pass", return_value=False),
            patch.object(m.router, "dispatch") as dispatch,
        ):
            result = m.recover(7)
            self.assertEqual(result["resolved"], [])
            self.assertEqual(result["bot_threads_remaining"], 0)
        dispatch.assert_not_called()
        self.assertFalse(any(c.args[1] == "/graphql" for c in api.call_args_list))

    def test_head_movement_before_resolution_defers(self):
        changed = copy.deepcopy(self.pr)
        changed["head"]["sha"] = "c" * 40
        with (
            patch.object(m.router, "pr_details", side_effect=[self.pr, changed]),
            patch.object(m.router, "api", side_effect=self.api) as api,
            patch.object(m, "review_threads", return_value=[self.thread]),
            patch.object(m.router, "all_pages", return_value=[self.receipt()]),
            patch.object(m, "required_checks_pass", return_value=True),
        ):
            self.assertEqual(m.recover(7)["state"], "changed-during-recovery")
        self.assertFalse(any(c.args[1] == "/graphql" for c in api.call_args_list))

    def test_human_review_threads_are_never_resolved_or_routed(self):
        self.thread["comments"]["nodes"][0]["author"]["login"] = "human"
        with (
            patch.object(m.router, "pr_details", return_value=self.pr),
            patch.object(m.router, "api", side_effect=self.api) as api,
            patch.object(m, "review_threads", return_value=[self.thread]),
            patch.object(m.router, "all_pages", return_value=[self.receipt()]),
            patch.object(m, "required_checks_pass", return_value=True),
            patch.object(m.router, "dispatch") as dispatch,
        ):
            self.assertEqual(m.recover(7)["human_threads_remaining"], 1)
        dispatch.assert_not_called()
        self.assertFalse(any(c.args[1] == "/graphql" for c in api.call_args_list))

    def test_graphql_errors_are_not_a_clean_review(self):
        with patch.object(m.router, "api", return_value={"errors": [{}]}):
            with self.assertRaises(RuntimeError):
                m.review_threads(7)

    def test_no_native_required_checks_never_authorises_resolution(self):
        with patch.object(m.router, "api", return_value=[]):
            self.assertFalse(m.required_checks_pass(self.pr))

    def test_check_requires_success_from_expected_app(self):
        requirement = [
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [{"context": "security", "integration_id": 1}]
                },
            }
        ]
        for conclusion, app, expected in [
            ("success", 1, True),
            ("failure", 1, False),
            ("skipped", 1, False),
            ("success", 2, False),
        ]:
            checks = {
                "check_runs": [
                    {
                        "name": "security",
                        "app": {"id": app},
                        "status": "completed",
                        "conclusion": conclusion,
                    }
                ]
            }
            rulesets = [{"id": 1, "enforcement": "active", "target": "branch"}]
            detail = {
                "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"]}},
                "rules": requirement,
            }
            with patch.object(
                m.router, "api", side_effect=[rulesets, detail, checks, {"statuses": []}]
            ):
                self.assertEqual(m.required_checks_pass(self.pr), expected)

    def test_manual_pr_selection_and_invalid_number(self):
        self.assertEqual(m.candidate_numbers({"inputs": {"pr_number": "7"}}), [7])
        with self.assertRaises(ValueError):
            m.candidate_numbers({"inputs": {"pr_number": "7;bad"}})

    def test_untrusted_comment_does_not_start_recovery(self):
        event = {
            "issue": {"number": 7, "pull_request": {}},
            "comment": {"user": {"login": "outsider"}, "author_association": "NONE"},
        }
        event["issue"]["pull_request"] = {"url": "https://example.invalid/pr/7"}
        self.assertEqual(m.candidate_numbers(event), [])
        event["comment"]["author_association"] = "COLLABORATOR"
        self.assertEqual(m.candidate_numbers(event), [7])
        event["comment"] = {"user": {"login": "kilo-code-bot[bot]"}}
        self.assertEqual(m.candidate_numbers(event), [7])

    def test_required_check_on_second_rule_page_cannot_be_omitted(self):
        first = [
            {
                "type": "required_status_checks",
                "parameters": {"required_status_checks": [{"context": "green"}]},
            }
        ] + [{"type": "dummy"}] * 99
        second = [
            {
                "type": "required_status_checks",
                "parameters": {"required_status_checks": [{"context": "red"}]},
            }
        ]
        checks = {
            "check_runs": [
                {"name": name, "status": "completed", "conclusion": result}
                for name, result in [("green", "success"), ("red", "failure")]
            ]
        }
        with patch.object(
            m.router, "api", side_effect=[first, second, checks, {"statuses": []}]
        ) as api:
            self.assertFalse(m.required_checks_pass(self.pr))
        self.assertIn("page=2", api.call_args_list[1].args[1])

    def test_reviews_and_inline_comments_require_trusted_actor(self):
        for key in ["review", "comment"]:
            event = {
                "pull_request": {"number": 7},
                key: {"user": {"login": "outsider"}, "author_association": "NONE"},
            }
            self.assertEqual(m.candidate_numbers(event), [])
            event[key]["user"]["login"] = "repair[bot]"
            self.assertEqual(m.candidate_numbers(event), [7])

    def test_workflow_authentication_precedes_write_scoped_job(self):
        workflow = (Path(__file__).parents[1] / "workflows/pr-issue-repair.yml").read_text()
        actor_code = workflow.split("        python3 - <<'PYCODE'\n", 1)[1].split(
            "        PYCODE", 1
        )[0]
        actor_code = "\n".join(line[8:] for line in actor_code.splitlines())
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            for event in ["issue_comment", "pull_request_review", "pull_request_review_comment"]:
                for who, expected in [
                    ("outsider", "false"),
                    ("chatgpt-codex-connector", "false"),
                    ("repair[bot]", "true"),
                ]:
                    output.write_text("")
                    with patch.dict(
                        os.environ,
                        {
                            "EVENT_NAME": event,
                            "ACTOR_LOGIN": who,
                            "ACTOR_ASSOCIATION": "NONE",
                            "KILO_LOGIN": "",
                            "REPAIR_LOGIN": "repair[bot]",
                            "GITHUB_OUTPUT": str(output),
                        },
                    ):
                        exec(actor_code, {})
                    self.assertEqual(output.read_text(), "trusted=" + expected + "\n")
        self.assertIn("needs: authenticate_actor", workflow)
        self.assertIn("needs.authenticate_actor.outputs.trusted == 'true'", workflow)
        self.assertIn(
            "REPAIR_APP_LOGIN: ${{ needs.authenticate_actor.outputs.repair_app_login }}", workflow
        )

    def test_rule_page_limit_does_not_authorise_resolution(self):
        with patch.object(m.router, "api", return_value=[{"type": "dummy"}] * 100):
            with self.assertRaises(ValueError):
                m.required_checks_pass(self.pr)

    @patch.dict(os.environ, {"KILO_REPAIR_TRIGGER_URL": "https://example.invalid/repair"})
    def test_behind_recovery_uses_real_dispatcher_return_and_existing_branch(self):
        self.pr["mergeable_state"] = "behind"
        with (
            patch.object(m.router, "all_pages", return_value=[]),
            patch.object(m.router, "valid_kilo_webhook_url", return_value=True),
            patch.object(m.router, "pr_details", return_value=self.pr),
            patch.object(
                m.router,
                "api",
                side_effect=lambda method, path, payload=None: (
                    {"sha": "b" * 40} if method == "GET" else
                    {"id": 99} if method == "POST" else {}
                ),
            ),
            patch.object(m.router.urllib.request, "urlopen") as openurl,
        ):
            openurl.return_value.__enter__.return_value.status = 202
            self.assertEqual(m.recover(7)["state"], "behind-requested")
            task = json.loads(openurl.call_args.args[0].data)["task"]
            self.assertIn("existing source PR branch", task)
            self.assertNotIn("create one implementation PR", task)

    def test_one_pr_error_does_not_stop_others_and_fails_visibly(self):
        with tempfile.TemporaryDirectory() as directory:
            event = Path(directory) / "event.json"
            event.write_text("{}")
            summary = Path(directory) / "summary.md"
            previous = Path.cwd()
            os.chdir(directory)
            try:
                with (
                    patch.dict(
                        os.environ,
                        {"GITHUB_EVENT_PATH": str(event), "GITHUB_STEP_SUMMARY": str(summary)},
                    ),
                    patch.object(m, "candidate_numbers", return_value=[7, 8]),
                    patch("builtins.print"),
                    patch.object(
                        m,
                        "recover",
                        side_effect=[
                            RuntimeError("hidden detail"),
                            {"pr": 8, "state": "no-conflict-or-review-blocker"},
                        ],
                    ),
                ):
                    with self.assertRaises(SystemExit):
                        m.main()
                report = json.loads(Path("pr-blocker-recovery.json").read_text())
                self.assertEqual(len(report["results"]), 2)
                self.assertNotIn("hidden detail", summary.read_text())
            finally:
                os.chdir(previous)

    def test_operational_errors_are_actionable_without_exposing_secrets(self):
        cases = [
            (
                RuntimeError(
                    "Configure KILO_REPAIR_TRIGGER_URL with this repository's Kilo Cloud Agent webhook trigger"
                ),
                "repair-webhook-configuration",
            ),
            (RuntimeError("Kilo trigger returned HTTP 401"), "repair-webhook-http"),
            (RuntimeError("Kilo trigger could not be reached"), "repair-webhook-unreachable"),
            (
                m.router.urllib.error.HTTPError(
                    "https://api.github.com/private?token=secret-value",
                    403,
                    "secret-value",
                    {},
                    None,
                ),
                "github-api-http",
            ),
            (
                RuntimeError("https://private.invalid?token=secret-value"),
                "unexpected-recovery-error",
            ),
        ]
        for error, code in cases:
            result = m.describe_error(error)
            self.assertEqual(result["error_code"], code)
            self.assertNotIn("secret-value", json.dumps(result))
        self.assertEqual(m.describe_error(cases[1][0])["http_status"], 401)
        self.assertEqual(m.describe_error(cases[3][0])["http_status"], 403)

    def test_conflict_dispatch_requests_existing_branch_and_no_force_push(self):
        with (
            patch.object(m.router, "all_pages", return_value=[]),
            patch.object(m.router, "valid_kilo_webhook_url", return_value=True),
            patch.object(m.router, "pr_details", return_value=self.pr),
            patch.object(m.router, "api", side_effect=self.api),
            patch.object(m.router.urllib.request, "urlopen") as openurl,
            patch.dict(os.environ, {"KILO_REPAIR_TRIGGER_URL": "https://example.invalid/repair"}),
        ):
            openurl.return_value.__enter__.return_value.status = 202

            # The acknowledgement write is mocked separately from base reads.
            def api(method, path, payload=None):
                if method == "GET":
                    return {"sha": "b" * 40}
                if method == "POST":
                    return {"id": 99}
                return {}

            with patch.object(m.router, "api", side_effect=api):
                m.router.dispatch(self.pr, "merge-conflict-" + "b" * 40, ["conflict"])
            task = json.loads(openurl.call_args.args[0].data)["task"]
            self.assertIn("existing source PR branch", task)
            self.assertIn("Never force-push", task)
            self.assertIn("Do not merge pull requests or deploy", task)

    def test_dispatch_head_race_makes_no_webhook_call(self):
        changed = copy.deepcopy(self.pr)
        changed["head"]["sha"] = "c" * 40
        with (
            patch.object(m.router, "all_pages", return_value=[]),
            patch.object(m.router, "valid_kilo_webhook_url", return_value=True),
            patch.object(m.router, "pr_details", return_value=changed),
            patch.object(m.router, "api", side_effect=self.api),
            patch.object(m.router.urllib.request, "urlopen") as openurl,
        ):
            m.router.dispatch(self.pr, "merge-conflict-" + "b" * 40, ["conflict"])
            openurl.assert_not_called()

    def test_duplicate_exact_head_base_is_not_dispatched(self):
        marker = "<!-- kilo-auto-repair:" + "a" * 40 + ":merge-conflict-" + "b" * 40 + " -->"
        with (
            patch.object(
                m.router,
                "all_pages",
                return_value=[{"user": {"login": "github-actions[bot]"}, "body": marker}],
            ),
            patch.object(m.router.urllib.request, "urlopen") as openurl,
        ):
            m.router.dispatch(self.pr, "merge-conflict-" + "b" * 40, ["conflict"])
            openurl.assert_not_called()


    def test_router_failure_exits_nonzero_and_redacts_secrets(self):
        error = RuntimeError(
            "Configure KILO_REPAIR_TRIGGER_URL with "
            "https://hooks.kilosessions.ai/repair?token=sentinel-secret"
        )
        with patch("sys.stderr", new_callable=StringIO) as error_log:
            with self.assertRaises(SystemExit) as raised:
                m.router.fail_routing(error)
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("::error::PR repair routing failed:", error_log.getvalue())
        self.assertNotIn("sentinel-secret", error_log.getvalue())



    def test_stale_head_never_reserves_or_calls_kilo(self):
        with (
            patch.object(m.router, "all_pages", return_value=[]),
            patch.object(m.router, "pr_details", return_value={
                "head": {"sha": "b" * 40},
                "number": self.pr["number"],
            }),
            patch.object(m.router, "api") as github,
            patch.object(m.router.urllib.request, "urlopen") as kilo,
        ):
            self.assertEqual(
                m.router.dispatch(self.pr, "review", ["finding"]),
                "changed-before-dispatch",
            )
            github.assert_not_called()
            kilo.assert_not_called()

    def test_persisted_marker_precedes_dispatch_and_survives_ack_failure(self):
        events = []
        saved = []
        def api(method, path, payload=None):
            if method == "POST" and path.endswith("/comments"):
                saved.append(payload["body"])
                events.append("reservation")
                return {"id": 99}
            if method == "PATCH" and path.endswith("/comments/99"):
                events.append("acknowledgement")
                raise RuntimeError("transient GitHub failure")
            raise AssertionError((method, path, payload))

        response = MagicMock()
        response.__enter__.return_value.status = 202
        def send(*args, **kwargs):
            events.append("webhook")
            return response

        with (
            patch.object(m.router, "pr_details", return_value=self.pr),
            patch.object(m.router, "all_pages", return_value=[]),
            patch.object(m.router, "valid_kilo_webhook_url", return_value=True),
            patch.object(m.router, "machine_contract", return_value="machine contract"),
            patch.object(m.router, "api", side_effect=api),
            patch.object(m.router.urllib.request, "urlopen", side_effect=send),
            patch.dict(os.environ, {"KILO_REPAIR_TRIGGER_URL": "https://example.invalid/repair"}),
            patch("builtins.print"),
        ):
            self.assertEqual(m.router.dispatch(self.pr, "review", ["finding"]), "requested")
        self.assertEqual(events, ["reservation", "webhook", "acknowledgement"])
        self.assertIn("<!-- kilo-auto-repair:" + "a" * 40 + ":review -->", saved[0])

        with (
            patch.object(
                m.router,
                "all_pages",
                return_value=[{"user": {"login": "github-actions[bot]"}, "body": saved[0]}],
            ),
            patch.object(m.router.urllib.request, "urlopen") as retry,
        ):
            self.assertEqual(m.router.dispatch(self.pr, "review", ["finding"]), "already-requested")
            retry.assert_not_called()



    def test_blocker_recovery_runs_after_router_failure_unless_cancelled(self):
        workflow = (Path(__file__).parents[1] / "workflows/pr-issue-repair.yml").read_text()
        step = workflow.split(
            "    - name: Recover merge conflicts and verified review blockers", 1
        )[1].split("\n    - name:", 1)[0]
        self.assertIn("!cancelled()", step)



    def test_explicit_http_rejection_allows_only_bounded_retry(self):
        comments = []
        events = []
        def api(method, path, payload=None):
            if method == "POST" and path.endswith("/comments"):
                comments.append({"user": {"login": "github-actions[bot]"}, "body": payload["body"]})
                events.append("reserve")
                return {"id": len(comments)}
            if method == "PATCH" and path.endswith("/issues/comments/1"):
                comments[0]["body"] = payload["body"]
                events.append("mark-rejected")
                return {}
            if method == "PATCH" and path.endswith("/issues/comments/2"):
                comments[1]["body"] = payload["body"]
                events.append("ack")
                return {}
            raise AssertionError((method, path, payload))

        accepted = MagicMock()
        accepted.__enter__.return_value.status = 202
        rejected = m.router.urllib.error.HTTPError(
            "https://example.invalid/repair", 429, "rate limited", {}, None
        )
        with (
            patch.object(m.router, "pr_details", return_value=self.pr),
            patch.object(m.router, "all_pages", side_effect=lambda path: list(comments) if "/comments" in path else []),
            patch.object(m.router, "api", side_effect=api),
            patch.object(m.router, "valid_kilo_webhook_url", return_value=True),
            patch.object(m.router, "machine_contract", return_value="machine contract"),
            patch.object(m.router.urllib.request, "urlopen", side_effect=[rejected, accepted]),
            patch.dict(os.environ, {"KILO_REPAIR_TRIGGER_URL": "https://example.invalid/repair"}),
            patch("builtins.print"),
        ):
            with self.assertRaises(RuntimeError):
                m.router.dispatch(self.pr, "review", ["finding"])
            self.assertIn("dispatch-state: rejected-http-429", comments[0]["body"])
            self.assertEqual(m.router.dispatch(self.pr, "review", ["finding"]), "requested")

        self.assertEqual(events, ["reserve", "mark-rejected", "reserve", "ack"])
        self.assertIn("dispatch-state: accepted", comments[1]["body"])
        self.assertEqual(len(comments), 2)
    def test_scans_failed_checks_when_only_human_threads_remain(self):
        self.assertTrue(m.should_scan_current_head_failures(
            {"state": "review-recovery", "request_status": None}
        ))
        self.assertFalse(m.should_scan_current_head_failures(
            {"state": "review-recovery", "request_status": "requested"}
        ))
        self.assertTrue(m.should_scan_current_head_failures(
            {"state": "no-conflict-or-review-blocker"}
        ))




class CurrentHeadFailureCoverage(unittest.TestCase):
    def setUp(self):
        self.pr = {
            "number": 17,
            "html_url": "https://github.com/owner/repo/pull/17",
            "head": {"sha": "a" * 40},
            "labels": [],
            "mergeable": True,
            "mergeable_state": "clean",
        }
        self.config = patch.multiple(m.router, REPO="owner/repo", DEFAULT="main")
        self.config.start()
        self.addCleanup(self.config.stop)

    def test_collects_failures_from_checks_and_commit_statuses_on_exact_head(self):
        def api(method, path, payload=None):
            if "check-runs" in path:
                return {"check_runs": [
                    {"head_sha": "a" * 40, "status": "completed", "conclusion": "failure",
                     "name": "Build", "app": {"slug": "github-actions"}},
                    {"head_sha": "b" * 40, "status": "completed", "conclusion": "failure",
                     "name": "Stale", "app": {"slug": "github-actions"}},
                    {"head_sha": "a" * 40, "status": "completed", "conclusion": "success",
                     "name": "Green", "app": {"slug": "github-actions"}},
                    {"head_sha": "a" * 40, "status": "completed", "conclusion": "failure",
                     "name": "Kilo Code Review", "app": {"slug": "kilo"}},
                ]}
            if path.endswith("/status") or "/status?" in path:
                return {"statuses": [
                    {"state": "failure", "context": "Cloudflare Pages"},
                    {"state": "success", "context": "passing"},
                ]}
            raise AssertionError(path)

        with patch.object(m.router, "api", side_effect=api):
            findings = m.current_head_failure_findings(self.pr)
        self.assertEqual(len(findings), 2)
        self.assertTrue(any("github-actions/Build" in item for item in findings))
        self.assertTrue(any("Cloudflare Pages" in item for item in findings))
        self.assertFalse(any("Stale" in item or "Kilo" in item or "Green" in item for item in findings))

    def test_check_failure_dispatch_revalidates_exact_pr_head(self):
        with (
            patch.object(m.router, "pr_details", side_effect=[self.pr, {**self.pr, "head": {"sha": "b" * 40}}]),
            patch.object(m, "current_head_failure_findings", return_value=["failed check"]),
            patch.object(m.router, "dispatch") as dispatch,
        ):
            result = m.route_current_head_failures(17)
        self.assertEqual(result["state"], "changed-before-check-dispatch")
        dispatch.assert_not_called()

    def test_check_failure_dispatch_uses_debug_repair_kind(self):
        with (
            patch.object(m.router, "pr_details", return_value=self.pr),
            patch.object(m, "current_head_failure_findings", return_value=["failed check"]),
            patch.object(m.router, "dispatch", return_value="requested") as dispatch,
        ):
            result = m.route_current_head_failures(17)
        self.assertEqual(result["state"], "check-requested")
        self.assertEqual(dispatch.call_args.args[1], "check")



    def test_does_not_dispatch_when_hold_label_is_added_during_scan(self):
        held = {**self.pr, "labels": [{"name": "autonomy:human-hold"}]}
        with (
            patch.object(m.router, "pr_details", side_effect=[self.pr, held]),
            patch.object(m, "current_head_failure_findings", return_value=["failed check"]),
            patch.object(m.router, "dispatch") as dispatch,
        ):
            result = m.route_current_head_failures(17)
        self.assertEqual(result["state"], "changed-before-check-dispatch")
        dispatch.assert_not_called()

    def test_ignores_kilo_authored_commit_status_failures(self):
        def api(method, path, payload=None):
            if "check-runs" in path:
                return {"check_runs": []}
            if "/status?" in path:
                return {"statuses": [
                    {"state": "failure", "context": "Kilo Code Review",
                     "creator": {"login": "kilo-code-bot[bot]"}},
                    {"state": "failure", "context": "Build",
                     "creator": {"login": "github-actions[bot]"}},
                ]}
            raise AssertionError(path)

        with patch.object(m.router, "api", side_effect=api):
            findings = m.current_head_failure_findings(self.pr)
        self.assertEqual(len(findings), 1)
        self.assertIn("Build", findings[0])

    def test_untrusted_escalation_marker_does_not_suppress_maintainer_notice(self):
        marker = "<!-- kilo-auto-repair-escalation:" + "a" * 40 + ":check -->"
        with (
            patch.object(m.router, "all_pages", return_value=[
                {"user": {"login": "external-user"}, "body": marker}
            ]),
            patch.object(m.router, "api") as api,
        ):
            self.assertEqual(m.escalate_attempt_limit(17, "check", "a" * 40), "escalated")
        self.assertEqual(api.call_args.args[0], "POST")


    def test_attempt_limit_context_uses_nested_check_sha(self):
        self.assertEqual(
            m.attempt_limit_context({
                "state": "no-conflict-or-review-blocker",
                "check_recovery": {"state": "check-attempt-limit", "head": "a" * 40},
            }),
            ("check", "a" * 40),
        )

class RepairOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.source = {"number": 7, "html_url": "https://github.com/owner/repo/pull/7",
                       "user": {"login": "renovate[bot]"}, "head": {"sha": "a" * 40}}
        self.child = {"number": 8, "body": "Repairs " + self.source["html_url"],
                      "user": {"login": "kilo-code-bot[bot]"},
                      "head": {"sha": "b" * 40, "repo": {"full_name": "owner/repo"}},
                      "base": {"ref": "main", "sha": "b" * 40}}
        p = patch.multiple(m.router, REPO="owner/repo", DEFAULT="main", KILO_IMPLEMENTER="kilo-code-bot[bot]")
        p.start()
        self.addCleanup(p.stop)

    def test_verified_child_suppresses_another_kind_without_webhook(self):
        with patch.object(m.router, "all_pages", side_effect=[[], [self.child]]), \
             patch.object(m.router, "pr_details", return_value=self.source), \
             patch.object(m.router, "api", side_effect=lambda method, path, payload=None: {"behind_by": 0, "status": "ahead"} if method == "GET" else {"id": 99}) as api, \
             patch.object(m.router.urllib.request, "urlopen") as send:
            self.assertEqual(m.router.dispatch(self.source, "check", ["build failure"]), "implementation-active")
        send.assert_not_called()
        self.assertIn("implementation-reuse", api.call_args.args[2]["body"])

    def test_reuse_does_not_repeat_an_existing_exact_head_receipt(self):
        marker = {"user": {"login": "github-actions[bot]"}, "body": "<!-- kilo-auto-repair:" + "a" * 40 + ":review -->"}
        with patch.object(m.router, "all_pages", side_effect=[[marker], [self.child]]), \
             patch.object(m.router, "pr_details", return_value=self.source), \
             patch.object(m.router, "api", return_value={"behind_by": 0, "status": "ahead"}) as api:
            self.assertEqual(m.router.dispatch(self.source, "check", ["build failure"]), "implementation-active")
        self.assertTrue(all(call.args[0] == "GET" for call in api.call_args_list))

    def test_reuse_does_not_certify_a_source_that_moved(self):
        moved = {**self.source, "head": {"sha": "c" * 40}}
        with patch.object(m.router, "all_pages", side_effect=[[], [self.child]]), \
             patch.object(m.router, "pr_details", return_value=moved), \
             patch.object(m.router, "api", return_value={"behind_by": 0, "status": "ahead"}) as api:
            self.assertEqual(m.router.dispatch(self.source, "check", ["build failure"]), "changed-before-dispatch")
        self.assertTrue(all(call.args[0] == "GET" for call in api.call_args_list))

    def test_untrusted_fork_wrong_base_and_prefix_links_do_not_own_source(self):
        for mutate in [lambda p: p["user"].update(login="someone"),
                       lambda p: p["head"]["repo"].update(full_name="other/repo"),
                       lambda p: p["base"].update(ref="other"),
                       lambda p: p.update(labels=[{"name": "autonomy:obsolete"}]),
                       lambda p: p.update(labels=[{"name": "autonomy:superseded"}]),
                       lambda p: p.update(body=self.source["html_url"] + "0")]:
            child = copy.deepcopy(self.child)
            mutate(child)
            with self.subTest(child=child), patch.object(m.router, "all_pages", return_value=[child]), \
                 patch.object(m.router, "api") as compare:
                self.assertIsNone(m.router.active_implementation(self.source))
                compare.assert_not_called()

    def test_stale_ancestry_does_not_suppress_new_source(self):
        with patch.object(m.router, "all_pages", return_value=[self.child]), \
             patch.object(m.router, "api", return_value={"behind_by": 1, "status": "diverged"}):
            self.assertIsNone(m.router.active_implementation(self.source))

    def test_kilo_implementation_can_still_repair_itself(self):
        self.source["user"]["login"] = "kilo-code-bot[bot]"
        with patch.object(m.router, "all_pages") as pages:
            self.assertIsNone(m.router.active_implementation(self.source))
        pages.assert_not_called()

    def test_policy_failure_does_not_hide_real_build_failure(self):
        def api(method, path, payload=None):
            if "check-runs" in path:
                return {"check_runs": [
                    {"head_sha": "a" * 40, "status": "completed", "conclusion": "failure",
                     "name": "Trusted autonomy admission", "app": {"slug": "github-actions"}},
                    {"head_sha": "a" * 40, "status": "completed", "conclusion": "failure",
                     "name": "Build", "app": {"slug": "github-actions"}}]}
            return {"statuses": [{"state": "failure", "context": "Trusted autonomy admission",
                                  "creator": {"login": "github-actions[bot]"}}]}
        with patch.object(m.router, "api", side_effect=api):
            findings = m.current_head_failure_findings(self.source)
        self.assertEqual(len(findings), 1)
        self.assertIn("Build", findings[0])
        self.assertNotIn("admission", findings[0])


if __name__ == "__main__":
    unittest.main()
