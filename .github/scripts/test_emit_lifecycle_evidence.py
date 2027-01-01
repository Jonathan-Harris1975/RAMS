import runpy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("emit_lifecycle_evidence.py")


class EvidenceTests(unittest.TestCase):
    def test_private_coverage_requires_both_checks_and_a_run_id(self):
        helpers = runpy.run_path(str(SCRIPT))
        passed = helpers["private_api_security_status"]("pass", "pass", 53125020189)
        self.assertEqual(helpers["security_coverage_status"]("not_applicable", passed), "pass")
        untraceable = helpers["private_api_security_status"]("pass", "pass")
        self.assertEqual(helpers["security_coverage_status"]("not_applicable", untraceable), "unknown")
        boundary_only = helpers["private_api_security_status"]("pass", "unknown", 53124678343)
        self.assertEqual(helpers["security_coverage_status"]("not_applicable", boundary_only), "unknown")
        failed = helpers["private_api_security_status"]("pass", "fail", 53125020190)
        self.assertEqual(helpers["security_coverage_status"]("not_applicable", failed), "fail")
        self.assertEqual(helpers["security_coverage_status"]("pass", untraceable), "pass")

        fields = ("ci_gate", "socket_status", "codeql_status", "gitleaks_status",
                  "trivy_status", "codecov_status", "security_coverage_status",
                  "dast_status", "deployment_status")
        record = {field: "pass" for field in fields}
        record["dast_status"] = "not_applicable"
        record["security_coverage_status"] = "pass"
        record["final_state"] = "UNKNOWN"
        self.assertEqual(helpers["lifecycle_final_state"](record, fields), "GREEN")
        self.assertTrue(helpers["lifecycle_complete"](record))
        missing = {**record, "security_coverage_status": "unknown", "final_state": "UNKNOWN"}
        self.assertEqual(helpers["lifecycle_final_state"](missing, fields), "UNKNOWN")
        self.assertFalse(helpers["lifecycle_complete"](missing))
        failed_scan = {**record, "security_coverage_status": "fail", "final_state": "UNKNOWN"}
        self.assertEqual(helpers["lifecycle_final_state"](failed_scan, fields), "SERVICE_BLOCKED")

    def test_private_evidence_does_not_fall_back_past_newer_scan_failure(self):
        helpers = runpy.run_path(str(SCRIPT))
        sha = "a" * 40
        def run(run_id, number):
            return {"id": run_id, "head_sha": sha, "head_branch": "main",
                    "head_repository": {"full_name": "Jonathan-Harris1975/RAMS"},
                    "path": ".github/workflows/ci.yml", "name": "CI",
                    "event": "workflow_dispatch", "status": "completed",
                    "conclusion": "success", "run_number": number}
        def job(scan):
            return {"jobs": [{"id": 9, "head_sha": sha,
                "name": "Docker runtime and API smoke", "status": "completed", "conclusion": "success",
                "steps": [
                    {"name": "Boot API and verify isolated private security boundary",
                     "status": "completed", "conclusion": "success"},
                    {"name": "Run isolated ZAP full scan", "status": "completed", "conclusion": scan},
                ]}]}
        evidence = helpers["private_api_evidence_from_runs"](
            sha, "Jonathan-Harris1975/RAMS", "main",
            [run(53125020189, 1), run(53125020190, 2)],
            lambda item: job("success" if item["id"] == 53125020189 else "failure"),
        )
        self.assertEqual(evidence["isolatedFullScan"], "fail")
        self.assertEqual(evidence["evidenceRunId"], "53125020190")
        skipped_then_pass = helpers["private_api_evidence_from_runs"](
            sha, "Jonathan-Harris1975/RAMS", "main",
            [run(53125020189, 1), run(53125020190, 2)],
            lambda item: job("success" if item["id"] == 53125020189 else "skipped"),
        )
        self.assertEqual(skipped_then_pass["isolatedFullScan"], "pass")
        self.assertEqual(skipped_then_pass["evidenceRunId"], "53125020189")
        with self.assertRaises(helpers["EvidenceUnavailable"]):
            helpers["private_api_evidence_from_runs"](
                sha, "Jonathan-Harris1975/RAMS", "main", [run(53125020190, 2)],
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
            self.assertEqual(
                helpers["security_coverage_status"](
                    "not_applicable",
                    {"boundary": "pass", "isolatedFullScan": "pass", "evidenceRunId": "53125020189"},
                ),
                "pass",
            )
            self.assertEqual(
                helpers["security_coverage_status"](
                    "not_applicable",
                    {"boundary": "pass", "isolatedFullScan": "unknown"},
                ),
                "unknown",
            )
            self.assertEqual(
                helpers["security_coverage_status"](
                    "not_applicable",
                    {"boundary": "pass", "isolatedFullScan": "fail"},
                ),
                "fail",
            )
            self.assertEqual(
                helpers["security_coverage_status"]("pass", {"boundary": "unknown"}),
                "pass",
            )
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
