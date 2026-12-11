"""Regression tests for PR-only branch automation.

The branch controller may create/reuse PRs and recover missed branch signals,
but it must never review, approve, queue, auto-merge or merge them. GitHub native auto-merge is the merge authority after trusted admission.
"""
from __future__ import annotations

import http.client
import inspect
import io
import os
import urllib.error
import unittest
from email.utils import formatdate
from unittest.mock import patch

os.environ.setdefault("GH_TOKEN", "unit-test")
os.environ.setdefault("GITHUB_REPOSITORY", "owner/repo")

import branch_pr_automation as m  # noqa: E402


class JsonResponse:
    status = 200

    def __init__(self, read_error=None):
        self.read_error = read_error

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        if self.read_error:
            raise self.read_error
        return b'{"ahead_by": 1}'


class BranchPrAutomationTests(unittest.TestCase):
    def setUp(self):
        for name, value in {
            "REPO": "owner/repo",
            "DEFAULT_BRANCH": "main",
            "REPAIR_APP_LOGIN": "repair[bot]",
        }.items():
            self.enterContext(patch.object(m, name, value))
        self.enterContext(patch.object(m, "log"))

    def pr(self, number=7, branch="codex/change", author="repair[bot]", repo="owner/repo"):
        return {
            "number": number,
            "user": {"login": author},
            "head": {"ref": branch, "sha": "a" * 40, "repo": {"full_name": repo}},
            "base": {"ref": "main"},
            "merged": False,
            "merged_at": None,
        }

    def test_approved_branch_namespaces_include_codex(self):
        for branch in [
            "fix/bug",
            "feat/change",
            "chore/cleanup",
            "ci/check",
            "work/task",
            "codex/implementation",
        ]:
            self.assertTrue(m.allowed_branch(branch), branch)

    def test_unmanaged_and_unsafe_branches_are_rejected(self):
        for branch in [
            "main",
            "autonomy/repair-1",
            "renovate/pkg",
            "dependabot/npm_and_yarn/x",
            "merge-queue",
            "codex/",
            "codex/a..b",
            "codex/a//b",
            "random/change",
        ]:
            self.assertFalse(m.allowed_branch(branch), branch)

    def test_exact_open_pr_requires_same_repo_source_and_target(self):
        wanted = self.pr()
        others = [
            self.pr(number=8, repo="fork/repo"),
            {**self.pr(number=9), "base": {"ref": "other"}},
            self.pr(number=10, branch="fix/other"),
        ]
        self.assertEqual(m.exact_open_pr([*others, wanted], "codex/change"), wanted)

    def test_duplicate_open_prs_fail_closed(self):
        with self.assertRaises(RuntimeError):
            m.exact_open_pr([self.pr(7), self.pr(8)], "codex/change")

    def test_existing_human_pr_is_reused_without_adoption(self):
        existing = self.pr(author="human")
        with (
            patch.object(m, "list_open_prs", return_value=[existing]),
            patch.object(m, "add_label") as add_label,
            patch.object(m, "post") as post,
        ):
            m.create_or_reuse_pr(("codex/change", "a" * 40))
        add_label.assert_not_called()
        post.assert_not_called()

    def test_existing_repair_app_pr_gets_management_label(self):
        existing = self.pr()
        with (
            patch.object(m, "list_open_prs", return_value=[existing]),
            patch.object(m, "add_label") as add_label,
            patch.object(m, "post") as post,
        ):
            m.create_or_reuse_pr(("codex/change", "a" * 40))
        add_label.assert_called_once_with(7)
        post.assert_not_called()

    def test_new_candidate_creates_pr_and_labels_it(self):
        with (
            patch.object(m, "list_open_prs", return_value=[]),
            patch.object(m, "nonempty_pr_base", return_value="b" * 40),
            patch.object(m, "pr_refs_still_current", return_value=True),
            patch.object(m, "pr_metadata", return_value=("Title", "Body")),
            patch.object(m, "post", return_value={"number": 12}) as post,
            patch.object(m, "add_label") as add_label,
        ):
            m.create_or_reuse_pr(("codex/change", "a" * 40))
        post.assert_called_once()
        payload = post.call_args.args[1]
        self.assertEqual(payload["head"], "codex/change")
        self.assertEqual(payload["base"], "main")
        add_label.assert_called_once_with(12)

    def test_validation_race_reuses_existing_pr(self):
        existing = self.pr()
        with (
            patch.object(m, "list_open_prs", side_effect=[[], [existing]]),
            patch.object(m, "nonempty_pr_base", return_value="b" * 40),
            patch.object(m, "pr_refs_still_current", return_value=True),
            patch.object(m, "pr_metadata", return_value=("Title", "Body")),
            patch.object(m, "post", side_effect=m.ApiError(422, "already exists")),
            patch.object(m, "add_label") as add_label,
        ):
            m.create_or_reuse_pr(("codex/change", "a" * 40))
        add_label.assert_called_once_with(7)

    def test_recovery_does_not_recreate_deliberately_closed_pr(self):
        branch = {"name": "codex/change", "commit": {"sha": "a" * 40}}
        closed = self.pr()
        with (
            patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule"}),
            patch.object(m, "get", side_effect=[[branch], [closed]]) as get,
            patch.object(m, "list_open_prs", return_value=[]),
            patch.object(m, "create_or_reuse_pr") as create,
        ):
            m.recover_branch_signals()
        create.assert_not_called()
        self.assertEqual(get.call_count, 2)

    def test_transient_compare_http_500_retries_then_succeeds(self):
        error = urllib.error.HTTPError(
            "https://api.github.com/test", 500, "Server Error", {},
            io.BytesIO(b"comparison temporarily unavailable"),
        )
        with (
            patch.object(m.urllib.request, "urlopen", side_effect=[error, JsonResponse()]) as urlopen,
            patch.object(m.time, "sleep") as sleep,
        ):
            response = m.get("/repos/owner/repo/compare/main...fix/change")
        self.assertEqual(response["ahead_by"], 1)
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_transient_rate_limit_honors_bounded_retry_after(self):
        error = urllib.error.HTTPError(
            "https://api.github.com/test", 429, "Too Many Requests",
            {"Retry-After": "90", "X-RateLimit-Remaining": "1"},
            io.BytesIO(b"rate limited"),
        )
        with (
            patch.object(m.urllib.request, "urlopen", side_effect=[error, JsonResponse()]) as urlopen,
            patch.object(m.time, "sleep") as sleep,
        ):
            response = m.get("/repos/owner/repo/compare/main...fix/change")
        self.assertEqual(response["ahead_by"], 1)
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once_with(60)

    def test_http_date_retry_after_is_honored(self):
        retry_at = 1_700_000_120
        error = urllib.error.HTTPError(
            "https://api.github.com/test", 503, "Unavailable",
            {"Retry-After": formatdate(retry_at, usegmt=True)}, io.BytesIO(b"temporary"),
        )
        with (
            patch.object(m.urllib.request, "urlopen", side_effect=[error, JsonResponse()]) as urlopen,
            patch.object(m.time, "time", return_value=retry_at - 10),
            patch.object(m.time, "sleep") as sleep,
        ):
            response = m.get("/repos/owner/repo/compare/main...fix/change")
        self.assertEqual(response["ahead_by"], 1)
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once_with(10)

    def test_read_phase_disconnect_retries_then_succeeds(self):
        with (
            patch.object(
                m.urllib.request,
                "urlopen",
                side_effect=[
                    JsonResponse(http.client.RemoteDisconnected("connection closed")),
                    JsonResponse(),
                ],
            ) as urlopen,
            patch.object(m.time, "sleep") as sleep,
        ):
            result = m.get("/repos/owner/repo/compare/main...fix/change")
        self.assertEqual(result["ahead_by"], 1)
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_truncated_read_retries_then_succeeds(self):
        with (
            patch.object(
                m.urllib.request,
                "urlopen",
                side_effect=[
                    JsonResponse(http.client.IncompleteRead(b"partial")),
                    JsonResponse(),
                ],
            ) as urlopen,
            patch.object(m.time, "sleep") as sleep,
        ):
            result = m.get("/repos/owner/repo/compare/main...fix/change")
        self.assertEqual(result["ahead_by"], 1)
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_read_phase_timeout_retries_then_succeeds(self):
        with (
            patch.object(
                m.urllib.request,
                "urlopen",
                side_effect=[JsonResponse(TimeoutError("read timed out")), JsonResponse()],
            ) as urlopen,
            patch.object(m.time, "sleep") as sleep,
        ):
            result = m.get("/repos/owner/repo/compare/main...fix/change")
        self.assertEqual(result["ahead_by"], 1)
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_primary_rate_limit_does_not_spin(self):
        err = urllib.error.HTTPError(
            "https://api.github.com/test", 429, "Too Many Requests",
            {"X-RateLimit-Remaining": "0"}, io.BytesIO(b"rate limited"),
        )
        with patch.object(m.urllib.request, "urlopen", side_effect=err) as opened, patch.object(m.time, "sleep") as sleep:
            with self.assertRaises(m.ApiError) as caught:
                m.get("/repos/owner/repo/compare/main...fix/change")
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(opened.call_count, 1)
        sleep.assert_not_called()

    def test_exhausted_transport_errors_use_api_error_contract(self):
        errors = [TimeoutError() for _ in range(4)]
        with patch.object(m.urllib.request, "urlopen", side_effect=errors) as opened, patch.object(m.time, "sleep") as sleep:
            with self.assertRaises(m.ApiError) as caught:
                m.get("/repos/owner/repo/compare/main...fix/change")
        self.assertEqual(caught.exception.status, m.TRANSPORT_ERROR_STATUS)
        self.assertEqual(caught.exception.body, "TimeoutError: ")
        self.assertEqual(opened.call_count, 4)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2, 4])

    def test_bad_get_response_not_retried(self):
        error = urllib.error.HTTPError(
            "https://api.github.com/test", 404, "Not Found", {}, io.BytesIO(b"not found")
        )
        with (
            patch.object(m.urllib.request, "urlopen", side_effect=error) as urlopen,
            patch.object(m.time, "sleep") as sleep,
        ):
            with self.assertRaises(m.ApiError) as raised:
                m.get("/repos/owner/repo/branches/absent")
        self.assertEqual(raised.exception.status, 404)
        self.assertEqual(urlopen.call_count, 1)
        sleep.assert_not_called()

    def test_mutating_post_is_never_retried(self):
        error = urllib.error.HTTPError(
            "https://api.github.com/test", 500, "Server Error", {}, io.BytesIO(b"failed")
        )
        with (
            patch.object(m.urllib.request, "urlopen", side_effect=error) as urlopen,
            patch.object(m.time, "sleep") as sleep,
        ):
            with self.assertRaises(m.ApiError):
                m.post("/repos/owner/repo/pulls", {"title": "test"})
        self.assertEqual(urlopen.call_count, 1)
        sleep.assert_not_called()

    def test_repeated_transient_errors_are_bounded(self):
        def error():
            return urllib.error.HTTPError(
                "https://api.github.com/test", 503, "Unavailable", {},
                io.BytesIO(b"temporary"),
            )
        with (
            patch.object(m.urllib.request, "urlopen", side_effect=[error() for _ in range(4)]) as urlopen,
            patch.object(m.time, "sleep") as sleep,
        ):
            with self.assertRaises(m.ApiError) as raised:
                m.get("/repos/owner/repo/compare/main...fix/branch")
        self.assertEqual(raised.exception.status, 503)
        self.assertEqual(urlopen.call_count, 4)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2, 4])

    def test_controller_contains_no_review_or_merge_authority(self):
        source = inspect.getsource(m)
        for forbidden in [
            "enablePullRequestAutoMerge",
            "disablePullRequestAutoMerge",
            "gh\", \"pr\", \"merge",
            "submitPullRequestReview",
            "/reviews",
        ]:
            self.assertNotIn(forbidden, source)


BASE = "a" * 40
HEAD = "b" * 40
BASE_TREE = "c" * 40
HEAD_TREE = "d" * 40
SAME_TREE = (BASE_TREE, BASE_TREE)
CHANGE = {"files": [{"filename": "src/example.py", "status": "modified"}]}


class NoopPrTests(unittest.TestCase):
    def run_controller(self, trees=(BASE_TREE, HEAD_TREE), diff=CHANGE, current_head=HEAD, current_base=BASE):
        with (
            patch.object(m, "branch_signal_candidate", return_value=("fix/example", HEAD)),
            patch.object(m, "list_open_prs", return_value=[]),
            patch.object(m, "ref_commit", side_effect=[(BASE, trees[0]), (HEAD, trees[1]),
                                                       (current_head, trees[1]), (current_base, trees[0])]),
            patch.object(m, "get", return_value=diff) as get,
            patch.object(m, "pr_metadata", return_value=("title", "body")),
            patch.object(m, "post", return_value={"number": 7}) as post,
            patch.object(m, "add_label"),
        ):
            m.create_or_reuse_pr()
        return get, post

    def test_diverged_branch_with_identical_tree_never_opens_a_pr(self):
        get, post = self.run_controller(trees=SAME_TREE, diff={"ahead_by": 18, "behind_by": 2, "files": []})
        get.assert_not_called()
        post.assert_not_called()

    def test_behind_only_or_missing_comparison_is_not_positive_evidence(self):
        for diff in ({"files": []}, {"ahead_by": 18}, None):
            with self.subTest(diff=diff):
                _, post = self.run_controller(diff=diff)
                post.assert_not_called()

    def test_nonempty_immutable_diff_opens_one_pr(self):
        get, post = self.run_controller()
        self.assertTrue(get.call_args.args[0].endswith(f"/compare/{BASE}...{HEAD}"))
        post.assert_called_once()

    def test_head_or_base_moving_after_comparison_blocks_creation(self):
        for kwargs in ({"current_head": "1" * 40}, {"current_base": "2" * 40}):
            with self.subTest(**kwargs):
                _, post = self.run_controller(**kwargs)
                post.assert_not_called()

    def test_incomplete_commit_identity_fails_closed(self):
        with patch.object(m, "get", return_value={"sha": BASE, "commit": {}}):
            self.assertIsNone(m.ref_commit("main"))


if __name__ == "__main__":
    unittest.main()
