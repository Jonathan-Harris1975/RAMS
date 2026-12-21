import contextlib
import io
import json
import unittest
import urllib.error
from unittest.mock import patch

import ops_notify


class OpsNotifyHTTPErrorTests(unittest.TestCase):
    def test_http_error_logs_status_without_echoing_response_or_token(self):
        test_token = "unit-value"

        for status in (400, 403, 404, 500, 503):
            with self.subTest(status=status):
                error = urllib.error.HTTPError(
                    "https://ops.example/events",
                    status,
                    "private response detail",
                    {},
                    None,
                )
                with (
                    patch(
                        "ops_notify._clean",
                        side_effect=["https://ops.example/events", test_token],
                    ),
                    patch("ops_notify._open", side_effect=error),
                    patch("ops_notify.time.sleep"),
                    contextlib.redirect_stderr(io.StringIO()) as stderr,
                ):
                    self.assertFalse(
                        ops_notify.send_event({"event_id": "test-event"})
                    )

                self.assertEqual(
                    stderr.getvalue().strip(),
                    f"Operational event delivery failed: HTTP {status}",
                )
                self.assertNotIn("private response detail", stderr.getvalue())
                self.assertNotIn(test_token, stderr.getvalue())



class OpsNotifyCliExitTests(unittest.TestCase):
    def _run_main(self, *, delivered=None, error=None, missing=False):
        argv = ["ops_notify", "--service", "test", "--event-type", "test",
                "--title", "test", "--summary", "test", "--event-id", "explicit-test-event"]
        clean = ["", ""] if missing else ["https://ops.example/events", "test-token"]
        with patch.object(ops_notify.sys, "argv", argv), \
                patch("ops_notify._clean", side_effect=clean), \
                patch("ops_notify._open", return_value=delivered, side_effect=error), \
                patch("ops_notify.time.sleep"):
            return ops_notify.main()

    def test_cli_successful_delivery_exits_zero(self):
        class Response:
            status = 202
            def read(self, _limit):
                return json.dumps({"ok": True, "accepted": True, "persisted": True,
                    "event": {"event_id": "explicit-test-event"}}).encode()
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                pass
        self.assertEqual(self._run_main(delivered=Response()), 0)

    def test_cli_http_failure_exits_nonzero(self):
        error = urllib.error.HTTPError(
            "https://ops.example/events", 503, "private response detail", {}, None
        )
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self._run_main(error=error), 1)

    def test_cli_missing_configuration_exits_nonzero(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self._run_main(missing=True), 1)


class OpsNotifyReceiptTests(unittest.TestCase):
    def test_receipt_must_match_exact_persisted_event(self):
        from unittest.mock import MagicMock
        for receipt in (
            {"ok": True, "accepted": True, "persisted": False, "event": {"event_id": "test-event"}},
            {"ok": True, "accepted": True, "persisted": True, "event": {"event_id": "other"}},
            {},
        ):
            response = MagicMock()
            response.status = 202
            response.read.return_value = json.dumps(receipt).encode()
            self.assertFalse(ops_notify._persisted_receipt(response, "test-event"))

    def test_transient_failure_retries_same_request_until_persisted(self):
        from unittest.mock import MagicMock
        response = MagicMock()
        response.__enter__.return_value.status = 202
        response.__enter__.return_value.read.return_value = json.dumps({
            "ok": True, "accepted": True, "persisted": True,
            "event": {"event_id": "stable-event"}}).encode()
        error = urllib.error.HTTPError("https://ops.example/events", 503, "hidden", {}, None)
        with (patch("ops_notify._clean", side_effect=["https://ops.example/events", "unit-value"]),
              patch("ops_notify._open", side_effect=[error, response]) as request,
              patch("ops_notify.time.sleep")):
            self.assertTrue(ops_notify.send_event({"event_id": "stable-event"}))
        self.assertEqual(request.call_count, 2)
        self.assertIs(request.call_args_list[0].args[0], request.call_args_list[1].args[0])


if __name__ == "__main__":
    unittest.main()
