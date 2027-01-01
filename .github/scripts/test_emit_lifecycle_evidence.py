import runpy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import jsonschema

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
        self.assertEqual(helpers["lifecycle_final_state"](record), "GREEN")
        self.assertTrue(helpers["lifecycle_complete"](record))
        missing = {**record, "security_coverage_status": "unknown", "final_state": "UNKNOWN"}
        self.assertEqual(helpers["lifecycle_final_state"](missing), "UNKNOWN")
        self.assertFalse(helpers["lifecycle_complete"](missing))
        failed_scan = {**record, "security_coverage_status": "fail", "final_state": "UNKNOWN"}
        self.assertEqual(helpers["lifecycle_final_state"](failed_scan), "SERVICE_BLOCKED")

    def test_lifecycle_complete_matches_persisted_final_state(self):
        helpers = runpy.run_path(str(SCRIPT))
        base = {field: "pass" for field in helpers["STATUS_FIELDS"]}
        base.update({"dast_status": "not_applicable", "final_state": "UNKNOWN"})
        cases = [
            (base, "unknown"),
            ({**base, "dast_status": "pass"}, "unknown"),
            ({**base, "socket_status": "fail"}, "unknown"),
            ({**base, "deployment_status": "fail"}, "unknown"),
            ({**base, "deployment_status": "running"}, "unknown"),
            ({**base, "codecov_status": "unknown"}, "unknown"),
            ({**base, "security_coverage_status": "unknown"}, "unknown"),
            ({**base, "security_coverage_status": "running"}, "unknown"),
            ({**base, "dast_status": "fail", "security_coverage_status": "fail"}, "unknown"),
            ({**base, "codecov_status": "running"}, "unknown"),
            ({**base, "trivy_status": "unknown", "gitleaks_status": "unknown"}, "fail"),
        ]
        for record, security_status in cases:
            helpers["lifecycle_final_state"](record, security_status=security_status)
            self.assertEqual(
                helpers["lifecycle_complete"](record),
                record["final_state"] == "GREEN",
                record,
            )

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
            jsonschema.validate(row, schema)

            passing_private = {
                "boundary": "pass",
                "isolatedFullScan": "pass",
                "evidenceRunId": "53125020189",
                "scope": "isolated fixture; not live ingress evidence",
            }
            jsonschema.validate({**row, "private_api_security": passing_private}, schema)

            invalid_private = {
                "passing_scan_without_run_id": {
                    "boundary": "pass",
                    "isolatedFullScan": "pass",
                    "evidenceRunId": None,
                    "scope": "isolated fixture; not live ingress evidence",
                },
                "not_collected_with_run_id": {
                    "boundary": "unknown",
                    "isolatedFullScan": "unknown",
                    "evidenceRunId": "53125020189",
                    "scope": "not collected",
                },
                "isolated_with_non_numeric_run_id": {
                    "boundary": "unknown",
                    "isolatedFullScan": "unknown",
                    "evidenceRunId": "not-a-run-id",
                    "scope": "isolated fixture; not live ingress evidence",
                },
            }
            for name, private in invalid_private.items():
                with self.subTest(case=name):
                    with self.assertRaises(jsonschema.ValidationError):
                        jsonschema.validate({**row, "private_api_security": private}, schema)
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
