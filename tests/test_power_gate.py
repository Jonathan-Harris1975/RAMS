"""Synthetic, thread-safe CAS tests; no live storage or provider calls."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from threading import Lock
from types import SimpleNamespace

import pytest

from repo_mgmt.power_gate import PowerGate
from repo_mgmt.r2_client import R2Error


@pytest.fixture(autouse=True)
def no_wall_clock_wait(monkeypatch):
    monkeypatch.setattr("repo_mgmt.power_gate.sleep", lambda _seconds: None)


class FakeGateStorage:
    def __init__(self):
        self.lock = Lock()
        self.record = None
        self.active = []
        self.fail_read = False
        self.uncertain = False

    def read_power_gate(self, bucket, key):
        with self.lock:
            if self.fail_read:
                raise R2Error("lost read")
            return self.record

    def write_power_gate(self, bucket, key, body, etag):
        with self.lock:
            if (self.record[1] if self.record else None) != etag:
                return False
            self.record = (body, '"' + hashlib.sha256(body).hexdigest() + '"')
            if self.uncertain:
                self.fail_read = True
                raise R2Error("lost response")
            return True

    def list_objects(self, bucket, prefix, *, max_keys):
        return self.active[:max_keys]


def gate(storage):
    return PowerGate(SimpleNamespace(r2_bucket_audits="test", rms_report_prefix="q"), storage)


def test_distributed_race_and_restart_fence():
    storage = FakeGateStorage()
    first, second = gate(storage), gate(storage)
    with ThreadPoolExecutor(2) as pool:
        work = pool.submit(first.acquire, "work", "work-token", "boot-a")
        drain = pool.submit(second.acquire, "drain", "drain-token", "boot-b")
        assert sum([work.result(), drain.result()]) == 1
    held, _ = first.read()
    if held["state"] == "work":
        assert not second.release("work", "work-token", "boot-b")
        assert first.release("work", "work-token", "boot-a")
        assert second.acquire("drain", "drain-token", "boot-b")
    restarted = gate(storage)
    assert restarted.read()[0]["state"] == "drain"
    assert not restarted.acquire("work", "work-next", "boot-c")
    assert not restarted.release("drain", "wrong", "boot-c")
    assert restarted.release("drain", "drain-token", "boot-c")
    assert restarted.acquire("work", "new", "boot-c")


def test_uncertain_write_never_replays_or_releases_foreign_owner():
    storage = FakeGateStorage()
    original = gate(storage)
    storage.uncertain = True
    with pytest.raises(R2Error):
        original.acquire("work", "uncertain", "boot-a")
    storage.uncertain = False
    storage.fail_read = False
    assert not gate(storage).acquire("work", "uncertain", "boot-a")
    assert not gate(storage).acquire("drain", "new-drain", "boot-b")
    assert not gate(storage).release("work", "uncertain", "boot-b")
    assert original.read()[0]["token"] == "uncertain"


def test_exact_transition_readback_can_certify_lost_response():
    class Committed(FakeGateStorage):
        def write_power_gate(self, *args):
            super().write_power_gate(*args)
            raise R2Error("lost response after commit")
    storage = Committed()
    assert gate(storage).acquire("work", "token", "boot")


def test_read_failure_and_malformed_record_fail_closed():
    storage = FakeGateStorage()
    storage.fail_read = True
    with pytest.raises(R2Error):
        gate(storage).acquire("drain", "d", "boot")
    storage.fail_read = False
    storage.record = (b'{"state":"idle"}', '"etag"')
    with pytest.raises(R2Error):
        gate(storage).acquire("work", "w", "boot")
