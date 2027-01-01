import runpy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("emit_lifecycle_evidence.py")


class EvidenceTests(unittest.TestCase):
    def test_private_scan_requires_boundary_and_full_scan(self):
        helpers = runpy.run_path(str(SCRIPT))
        private = helpers["private_api_security_status"]("pass", "unknown", 53124678343)
        self.assertEqual(
            helpers["security_coverage_status"]("RAMS", False, "unknown", private), "unknown"
        )
        complete = helpers["private_api_security_status"]("pass", "pass", 53125020189)
        self.assertEqual(
            helpers["security_coverage_status"]("RAMS", False, "unknown", complete), "pass"
        )
        self.assertEqual(complete["evidence_run_id"], "53125020189")
        self.assertEqual(complete["scope"], "isolated fixture; not live ingress evidence")
        untraceable = helpers["private_api_security_status"]("pass", "pass")
        self.assertEqual(
            helpers["security_coverage_status"]("RAMS", False, "unknown", untraceable), "unknown"
        )
        self.assertEqual(
            helpers["security_coverage_status"]("RAMS", False, "unknown",
                helpers["private_api_security_status"]("fail", "pass")), "fail"
        )
        self.assertEqual(
            helpers["security_coverage_status"]("HIVE-UI", False, "unknown", complete), "unknown"
        )
        self.assertEqual(
            helpers["security_coverage_status"]("RAMS", True, "unknown", complete), "unknown"
        )
        self.assertEqual(
            helpers["security_coverage_status"]("RAMS", True, "pass", complete), "pass"
        )

    def test_private_evidence_is_exact_sha_and_excludes_pull_requests(self):
        helpers = runpy.run_path(str(SCRIPT))
        sha = "a" * 40
        def run(run_id, head_sha=sha, event="workflow_dispatch", number=1):
            return {"id": run_id, "head_sha": head_sha, "head_branch": "main",
                    "head_repository": {"full_name": "Jonathan-Harris1975/RAMS"},
                    "path": ".github/workflows/ci.yml", "event": event,
                    "status": "completed", "conclusion": "success", "run_number": number}
        def job(scan):
            return {"jobs": [{"id": 9, "head_sha": sha,
                "name": "Docker runtime and API smoke", "status": "completed", "conclusion": "success",
                "steps": [
                    {"name": "Boot API and verify isolated private security boundary",
                     "status": "completed", "conclusion": "success"},
                    {"name": "Run isolated ZAP full scan", "status": "completed", "conclusion": scan},
                ]}]}
        selected = helpers["private_api_evidence_from_runs"](
            sha, "Jonathan-Harris1975/RAMS", "main",
            [run(53124678343, number=1), run(53125020189, number=2),
             run(53199999999, head_sha="b" * 40, number=3),
             run(53199999998, event="pull_request", number=4)],
            lambda item: job("skipped" if item["id"] == 53124678343 else "success"),
        )
        self.assertEqual(selected["boundary"], "pass")
        self.assertEqual(selected["isolated_full_scan"], "pass")
        self.assertEqual(selected["evidence_run_id"], "53125020189")
        boundary_only = helpers["private_api_evidence_from_runs"](
            sha, "Jonathan-Harris1975/RAMS", "main", [run(53124678343)], lambda _item: job("skipped")
        )
        self.assertEqual(boundary_only["boundary"], "pass")
        self.assertEqual(boundary_only["isolated_full_scan"], "unknown")
        self.assertEqual(boundary_only["evidence_run_id"], "53124678343")
        # A newer boundary-pass/full-scan-fail observation must not be
        # overwritten by an older passing run.
        newest_failure = helpers["private_api_evidence_from_runs"](
            sha, "Jonathan-Harris1975/RAMS", "main",
            [run(53125020189, number=2), run(53125020190, number=3)],
            lambda item: job("failure" if item["id"] == 53125020190 else "success"),
        )
        self.assertEqual(newest_failure["boundary"], "pass")
        self.assertEqual(newest_failure["isolated_full_scan"], "fail")
        self.assertEqual(newest_failure["evidence_run_id"], "53125020190")
        with self.assertRaises(helpers["EvidenceUnavailable"]):
            helpers["private_api_evidence_from_runs"](
                sha, "Jonathan-Harris1975/RAMS", "main", [run(53125020191)],
                lambda _item: {"jobs": [None]},
            )

    def test_unknowns_are_not_green_and_no_secret_values_are_emitted(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "evidence.json"
            subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--repository",
                    "Example",
                    "--head-sha",
                    "a" * 40,
                    "--trigger-actor",
                    "bot",
                    "--output",
                    str(out),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            row = json.loads(out.read_text())
            self.assertEqual(row["final_state"], "UNKNOWN")
            self.assertEqual(row["ci_gate"], "unknown")
            helpers = runpy.run_path(str(SCRIPT))
            self.assertEqual(
                helpers["result_status"]({"status": "completed", "conclusion": "skipped"}),
                "unknown",
            )
            self.assertEqual(
                helpers["result_status"]({"status": "completed", "conclusion": "failure"}), "fail"
            )
            self.assertEqual(helpers["result_status"]({"status": "requested"}), "running")
            self.assertEqual(helpers["combine_statuses"](["pass", "unknown"]), "unknown")
            self.assertEqual(helpers["combine_statuses"](["pass", "fail"]), "fail")
            self.assertEqual(row["repair_attempts"], 0)
            self.assertNotIn("token", json.dumps(row).lower())
            schema = json.loads(
                (SCRIPT.parent.parent / "schemas" / "lifecycle-evidence.schema.json").read_text()
            )
            self.assertTrue(set(schema["required"]).issubset(row))
            self.assertTrue(set(row).issubset(schema["properties"]))
            self.assertEqual(row["schema_version"], 2)
            self.assertEqual(row["maintenance_events"], [])
            self.assertFalse(row["maintenance_collection"]["complete"])

    def test_invalid_sha_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            result = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--repository",
                    "Example",
                    "--head-sha",
                    "bad",
                    "--output",
                    str(Path(d) / "e.json"),
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
