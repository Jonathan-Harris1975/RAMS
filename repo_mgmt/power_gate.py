"""Durable exclusive admission fence for demand-managed RAMS.

All mutating entry points take the same R2 CAS gate before doing work.
A drain and a writer therefore cannot both win even across processes.
No expiry: an uncertain or crashed writer is never silently replayed.
"""
from __future__ import annotations

import json
from time import sleep
from datetime import datetime, timezone
from uuid import uuid4
from typing import Any

from repo_mgmt.config import Settings
from repo_mgmt.r2_client import R2Client, R2Error


class PowerGate:
    def __init__(self, cfg: Settings, r2: R2Client) -> None:
        self.r2 = r2
        self.bucket = cfg.r2_bucket_audits
        self.key = f"{cfg.rms_report_prefix}/lifecycle/power-gate-v1.json"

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
                     and isinstance(data.get("bootId"), str))
        except (ValueError, TypeError):
            valid = False
        if not valid:
            raise R2Error("Malformed power gate; refusing admission")
        return data, etag

    def _transition(self, current: dict[str, Any], etag: str | None, state: str, token: str, boot_id: str) -> bool:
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

    def acquire(self, kind: str, token: str, boot_id: str) -> bool:
        if kind not in {"work", "drain"}:
            raise ValueError("Invalid power gate kind")
        current, etag = self.read()
        if current["state"] != "idle":
            # Only a drain with the same exact identity may be read back.
            # Work is never replayed on the basis of a held gate.
            return bool(kind == "drain" and current["state"] == kind
                        and current["token"] == token and current["bootId"] == boot_id)
        return self._transition(current, etag, kind, token, boot_id)

    def release(self, kind: str, token: str, boot_id: str) -> bool:
        current, etag = self.read()
        if current["state"] != kind or current.get("token") != token:
            return False
        if kind == "work" and current.get("bootId") != boot_id:
            return False
        return self._transition(current, etag, "idle", token, boot_id)
