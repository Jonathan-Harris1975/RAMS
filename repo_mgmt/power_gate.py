"""Durable exclusive admission fence for demand-managed RAMS.

All mutating entry points take the same R2 CAS gate before doing work.
A drain and a writer therefore cannot both win even across processes.
No expiry: an uncertain or crashed writer is never silently replayed.
"""
from __future__ import annotations

import json
import re
from time import sleep
from datetime import datetime, timezone
from uuid import uuid4
from typing import Any

from repo_mgmt.config import Settings
from repo_mgmt.r2_client import R2Client, R2Error


class IdleTransitionChanged(ValueError):
    """The exact expected idle transition is no longer current."""


class PowerGate:
    def __init__(self, cfg: Settings, r2: R2Client) -> None:
        self.r2 = r2
        self.bucket = cfg.r2_bucket_audits
        self.key = f"{cfg.rms_report_prefix}/lifecycle/power-gate-v1.json"
        self.active_prefix = f"{cfg.rms_report_prefix}/remediation/active/"

    def read(self) -> tuple[dict[str, Any], str | None]:
        record = self.r2.read_power_gate(self.bucket, self.key)
        if record is None:
            return {"state": "idle"}, None
        raw, etag = record
        try:
            data = json.loads(raw)
            valid = (isinstance(data, dict) and data.get("schemaVersion") == 1
                     and data.get("state") in {"idle", "work", "drain"}
                     and isinstance(data.get("transitionId"), str)
                     and isinstance(data.get("token"), str)
                     and isinstance(data.get("bootId"), str)
                     and ("expectedIdleTransitionId" not in data or (
                         data["state"] == "drain"
                         and isinstance(data["expectedIdleTransitionId"], str)
                         and re.fullmatch(r"[a-f0-9]{32}", data["expectedIdleTransitionId"]) is not None)))
        except (ValueError, TypeError):
            valid = False
        if not valid:
            raise R2Error("Malformed power gate; refusing admission")
        return data, etag

    def _transition(self, current: dict[str, Any], etag: str | None, state: str, token: str, boot_id: str,
                    expected_transition_id: str | None = None) -> bool:
        # R2 limits rapid writes to one key. A short bounded spacing avoids
        # making a fast sweep/status read leave an otherwise healthy gate held.
        if etag is not None:
            try:
                elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(current["recordedAt"])).total_seconds()
            except (KeyError, ValueError, TypeError):
                raise R2Error("Invalid power gate transition time") from None
            if elapsed < -2:
                raise R2Error("Power gate time cannot be verified")
            if elapsed < 1.1:
                sleep(1.1 - elapsed)
        # A fresh transition ID prevents an ABA even when state returns to idle.
        record = {
            "schemaVersion": 1, "state": state, "token": token, "bootId": boot_id,
            "transitionId": uuid4().hex,
            "recordedAt": datetime.now(timezone.utc).isoformat(),
        }
        if expected_transition_id is not None:
            record["expectedIdleTransitionId"] = expected_transition_id
        try:
            written = self.r2.write_power_gate(self.bucket, self.key,
                                               json.dumps(record, sort_keys=True).encode(), etag)
        except R2Error:
            # Do not replay an uncertain write. Exact unique readback is the
            # only way to prove this transition had actually committed.
            actual, _ = self.read()
            if actual == record:
                return True
            raise
        actual, _ = self.read()
        if actual == record:
            return True
        if written:
            raise R2Error("Power gate write was not confirmed")
        return False

    def acquire(self, kind: str, token: str, boot_id: str, expected_transition_id: str | None = None) -> bool:
        if kind not in {"work", "drain"}:
            raise ValueError("Invalid power gate kind")
        if expected_transition_id is not None and (kind != "drain" or
                                                   not re.fullmatch(r"[a-f0-9]{32}", expected_transition_id)):
            raise ValueError("Invalid expected idle transition")
        current, etag = self.read()
        if current["state"] != "idle":
            # Only the exact same drain token, boot, and predecessor (if
            # present) may be read back. A legacy replay cannot certify a new
            # expected-transition drain without that proof.
            if (kind == "drain" and current["state"] == kind and current["token"] == token
                    and current["bootId"] == boot_id):
                return current.get("expectedIdleTransitionId") == expected_transition_id
            if expected_transition_id is not None and current.get("transitionId") != expected_transition_id:
                raise IdleTransitionChanged("Expected idle transition is no longer current")
            return False
        if expected_transition_id is not None and (etag is None or current.get("transitionId") != expected_transition_id
                                                   or current.get("bootId") != boot_id):
            raise IdleTransitionChanged("Expected idle transition is no longer current")
        # The same ETag read above guards the conditional write. A complete
        # work->idle ABA produces a new unique transition ID and a different
        # ETag, so a stale observation can never acquire a drain.
        acquired = self._transition(current, etag, kind, token, boot_id, expected_transition_id)
        if not acquired and expected_transition_id is not None:
            actual, _ = self.read()
            if actual.get("transitionId") != expected_transition_id:
                raise IdleTransitionChanged("Expected idle transition changed during acquisition")
        return acquired

    def reconcile_idle(self, token: str, boot_id: str, expected_transition_id: str) -> dict[str, Any] | None:
        """Certify a stale boot's persisted idle state, without acquiring a drain."""
        current, etag = self.read()
        if (etag is None or current["state"] != "idle" or current.get("transitionId") != expected_transition_id
                or not re.fullmatch(r"[a-f0-9]{32}", current.get("bootId", ""))
                or current["bootId"] == boot_id):
            raise IdleTransitionChanged("Exact stale idle transition is no longer current")
        # Every writer and remediation repair first acquires the same exclusive
        # gate. The original ETag rejects even completed intervening work.
        if self.r2.list_objects(self.bucket, self.active_prefix, max_keys=1):
            return None
        if not self._transition(current, etag, "idle", token, boot_id):
            raise IdleTransitionChanged("Stale idle transition changed during reconciliation")
        actual, _ = self.read()
        if (actual["state"] != "idle" or actual.get("bootId") != boot_id or actual.get("token") != token
                or actual.get("transitionId") == expected_transition_id):
            raise R2Error("Reconciled idle transition no longer current")
        return actual

    def release(self, kind: str, token: str, boot_id: str) -> bool:
        current, etag = self.read()
        if current["state"] != kind or current.get("token") != token:
            return False
        if kind == "work" and current.get("bootId") != boot_id:
            return False
        return self._transition(current, etag, "idle", token, boot_id)
