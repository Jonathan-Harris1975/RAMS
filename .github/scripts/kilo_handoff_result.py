#!/usr/bin/env python3
"""Classify a Kilo webhook result without exposing the webhook credential."""

from __future__ import annotations

import json
import re
import sys


def classify_status(value: str) -> dict[str, str]:
    """Return a persisted, bounded-retry state and safe next action."""
    status = value.strip()
    if not re.fullmatch(r"\d{3}", status):
        status = "000"
    code = int(status)
    if 200 <= code < 300:
        return {"state": "accepted", "guidance": "Kilo accepted the handoff."}
    if 400 <= code < 500 and code not in (408, 409):
        return {
            "state": f"rejected-http-{status}",
            "guidance": (
                "Owner action required: verify this repository's KILO_REPAIR_TRIGGER_URL "
                "and Kilo trigger access, then inspect this run before one bounded retry. "
                "Do not expose or copy the secret URL."
            ),
        }
    return {
        "state": f"uncertain-http-{status}",
        "guidance": (
            "Delivery may already have been accepted; owner must inspect the original request. "
            "No automatic redispatch is permitted without affirmative terminal evidence."
        ),
    }


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: kilo_handoff_result.py HTTP_STATUS")
    print(json.dumps(classify_status(sys.argv[1]), sort_keys=True))
