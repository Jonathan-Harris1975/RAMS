import unittest
from unittest.mock import patch

import native_auto_merge as native


class NativeAfterApprovalTests(unittest.TestCase):
    sha = "a" * 40

    def setUp(self):
        self.pr = {
            "state": "open", "draft": False, "base": {"ref": "main"},
            "head": {"sha": self.sha}, "mergeable": True,
            "mergeable_state": "clean", "labels": [{"name": "autonomy:admitted"}],
        }
        self.rules = [
            {"type": "pull_request"},
            {"type": "required_status_checks", "parameters": {"required_status_checks": [
                {"context": "Trusted autonomy admission", "integration_id": 15368},
            ]}},
        ]
        self.clean = RuntimeError(
            "GitHub GraphQL error: [{'type': 'UNPROCESSABLE', 'path': "
            "['enablePullRequestAutoMerge'], 'message': 'Pull request Pull request is in clean status'}]"
        )

    def test_native_enablement_bound_to_exact_head(self):
        response = {"enablePullRequestAutoMerge": {"pullRequest": {"number": 7}}}
        with (patch.object(native, "merge_method", return_value="SQUASH"),
              patch.object(native, "graphql", return_value=response) as gql):
            self.assertEqual(native.enable("node", 7, self.sha), "armed")
        self.assertIn("expectedHeadOid: $sha", gql.call_args.args[0])
        self.assertEqual(gql.call_args.args[1]["sha"], self.sha)

    def test_clean_merges_through_ordinary_protection_on_refreshed_evidence(self):
        with (patch.object(native, "REPO", "owner/repo"),
              patch.object(native, "merge_method", return_value="SQUASH"),
              patch.object(native, "graphql", side_effect=self.clean),
              patch.object(native, "admission_check", return_value=(True, True)) as check,
              patch.object(native, "request", side_effect=[self.pr, self.rules, {"merged": True}]) as req):
            self.assertEqual(native.enable("node", 7, self.sha), "merged")
            check.assert_called_once_with(7, self.sha)
            self.assertEqual(req.call_args.args,
                             ("PUT", "/repos/owner/repo/pulls/7/merge", {"sha": self.sha, "merge_method": "squash"}))

    def test_clean_defers_on_head_change_holds_no_admission_or_missing_branch_protection(self):
        for fresh, admitted, rules in (
            ({**self.pr, "head": {"sha": "b" * 40}}, True, self.rules),
            ({**self.pr, "mergeable_state": "unstable"}, True, self.rules),
            ({**self.pr, "labels": self.pr["labels"] + [{"name": "autonomy:human-hold"}]}, True, self.rules),
            (self.pr, False, self.rules),
            (self.pr, True, self.rules[:1]),
            (self.pr, True, self.rules[1:]),
        ):
            with (patch.object(native, "merge_method", return_value="MERGE"),
                  patch.object(native, "graphql", side_effect=self.clean),
                  patch.object(native, "admission_check", return_value=(admitted, True)),
                  patch.object(native, "request", side_effect=[fresh, rules]) as req):
                self.assertEqual(native.enable("node", 7, self.sha), "deferred")
                self.assertTrue(all(c.args[0] == "GET" for c in req.call_args_list))

    def test_unstable_or_wrong_graphql_error_cannot_trigger_direct_merge(self):
        with (patch.object(native, "merge_method", return_value="MERGE"),
              patch.object(native, "graphql") as gql,
              patch.object(native, "request") as req):
            gql.side_effect = RuntimeError("GitHub API HTTP 422: Pull request is in unstable status")
            self.assertEqual(native.enable("node", 7, self.sha), "deferred")
            gql.side_effect = RuntimeError("GitHub GraphQL error: [{'type': 'FORBIDDEN', 'message': 'Pull request is in clean status'}]")
            with self.assertRaises(RuntimeError):
                native.enable("node", 7, self.sha)
            req.assert_not_called()

    def test_declined_merge_and_wrong_native_receipt_are_not_success(self):
        with (patch.object(native, "merge_method", return_value="SQUASH"),
              patch.object(native, "graphql", side_effect=self.clean) as gql,
              patch.object(native, "admission_check", return_value=(True, True)),
              patch.object(native, "request", side_effect=[self.pr, self.rules, {"merged": False}])):
            with self.assertRaisesRegex(RuntimeError, "declined"):
                native.enable("node", 7, self.sha)
            gql.side_effect = None
            gql.return_value = {"enablePullRequestAutoMerge": {"pullRequest": {"number": 99}}}
            with self.assertRaisesRegex(RuntimeError, "did not confirm"):
                native.enable("node", 7, self.sha)

    def test_same_run_recovers_unstable_then_clean_without_bypassing_protection(self):
        summary = {"number": 7, "node_id": "node", "labels": self.pr["labels"]}
        stale = {**self.pr, "mergeable_state": "unstable"}
        unstable = RuntimeError("GitHub API HTTP 422: Pull request is in unstable status")
        with (patch.object(native, "REPO", "owner/repo"), patch.object(native, "TOKEN", "test"),
              patch.object(native, "pages", return_value=[summary]),
              patch.object(native, "merge_request", return_value=None),
              patch.object(native, "merge_method", return_value="SQUASH"),
              patch.object(native, "graphql", side_effect=[unstable, self.clean]) as gql,
              patch.object(native, "admission_check", return_value=(True, True)) as check,
              patch.object(native.time, "sleep") as sleep,
              patch.object(native, "request", side_effect=[
                  stale, self.pr, self.rules, self.pr, self.rules, {"merged": True},
              ]) as req):
            self.assertEqual(native.main(), 0)
        sleep.assert_called_once_with(native.DEFERRED_RETRY_DELAYS[0])
        self.assertEqual([c.args for c in check.call_args_list], [(7, self.sha)] * 3)
        self.assertEqual([c.args[1]["sha"] for c in gql.call_args_list], [self.sha] * 2)
        self.assertEqual([c.args for c in req.call_args_list if c.args[0] == "PUT"], [
            ("PUT", "/repos/owner/repo/pulls/7/merge", {"sha": self.sha, "merge_method": "squash"}),
        ])

    def test_deferred_head_refuses_new_head_or_hold_or_lost_admission(self):
        summary = {"number": 7, "node_id": "node", "labels": self.pr["labels"]}
        cases = [
            ({**self.pr, "head": {"sha": "b" * 40}}, None, True),
            ({**self.pr, "labels": self.pr["labels"] + [{"name": "autonomy:human-hold"}]}, None, True),
            (self.pr, {"enabledAt": "another-controller"}, True),
            (self.pr, None, False),
            ({**self.pr, "state": "closed"}, None, True),
        ]
        for fresh, active, admission in cases:
            with (self.subTest(fresh=fresh, active=active, admission=admission),
                  patch.object(native, "merge_request", return_value=active),
                  patch.object(native, "request", return_value=fresh) as req,
                  patch.object(native, "admission_check", return_value=(admission, True)),
                  patch.object(native, "enable") as enable,
                  patch.object(native, "disable") as disable,
                  patch.object(native.time, "sleep") as sleep):
                native.retry_deferred([(summary, self.sha)])
                sleep.assert_called_once()
                req.assert_called_once()
                enable.assert_not_called()
                disable.assert_not_called()

    def test_null_mergeability_rechecks_boundedly_and_stops_without_admission_rule(self):
        summary = {"number": 7, "node_id": "node", "labels": self.pr["labels"]}
        calculating = {**self.pr, "mergeable": None}
        with (patch.object(native, "merge_request", return_value=None),
              patch.object(native, "request", return_value=calculating) as req,
              patch.object(native, "admission_check", return_value=(True, True)),
              patch.object(native, "enable") as enable,
              patch.object(native.time, "sleep") as sleep):
            self.assertEqual(native.reconcile(summary), self.sha)
            native.retry_deferred([(summary, self.sha)])
            self.assertEqual(req.call_count, 1 + len(native.DEFERRED_RETRY_DELAYS))
            self.assertEqual([c.args[0] for c in sleep.call_args_list], list(native.DEFERRED_RETRY_DELAYS))
            enable.assert_not_called()
        with (patch.object(native, "merge_request", return_value=None),
              patch.object(native, "request", side_effect=[self.pr, self.rules[:1]]),
              patch.object(native, "admission_check", return_value=(True, True)),
              patch.object(native, "enable") as enable,
              patch.object(native.time, "sleep") as sleep):
            native.retry_deferred([(summary, self.sha)])
            sleep.assert_called_once()
            enable.assert_not_called()

    def test_uncertain_write_is_never_enqueued_or_retried(self):
        summary = {"number": 7, "node_id": "node", "labels": self.pr["labels"]}
        with (patch.object(native, "REPO", "owner/repo"), patch.object(native, "TOKEN", "test"),
              patch.object(native, "pages", return_value=[summary]),
              patch.object(native, "merge_request", return_value=None),
              patch.object(native, "admission_check", return_value=(True, True)),
              patch.object(native, "request", return_value=self.pr),
              patch.object(native, "enable", side_effect=TimeoutError("indeterminate merge response")) as enable,
              patch.object(native.time, "sleep") as sleep):
            with self.assertRaises(TimeoutError):
                native.main()
            enable.assert_called_once()
            sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
