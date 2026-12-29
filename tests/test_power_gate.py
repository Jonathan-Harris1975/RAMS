"""Synthetic, thread-safe CAS tests; no live storage or provider calls."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from threading import Lock
from types import SimpleNamespace

import pytest

from repo_mgmt.power_gate import IdleTransitionChanged, PowerGate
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


def test_expected_transition_exact_drain_readback_and_legacy_compatibility():
    storage = FakeGateStorage()
    original = gate(storage)
    with pytest.raises(IdleTransitionChanged):
        original.acquire("drain", "drain", "boot", "a" * 32)
    assert storage.record is None
    assert original.acquire("work", "completed", "boot")
    assert original.release("work", "completed", "boot")
    predecessor = original.read()[0]["transitionId"]
    with pytest.raises(IdleTransitionChanged):
        original.acquire("drain", "drain", "different-boot", predecessor)
    with pytest.raises(ValueError):
        original.acquire("work", "work", "boot", predecessor)
    assert original.acquire("drain", "drain", "boot", predecessor)
    held, etag = original.read()
    assert held["expectedIdleTransitionId"] == predecessor
    assert held["transitionId"] != predecessor
    assert gate(storage).acquire("drain", "drain", "boot", predecessor)
    assert gate(storage).read()[1] == etag
    assert not gate(storage).acquire("drain", "drain", "boot", "f" * 32)
    assert not gate(storage).acquire("drain", "drain", "boot")  # no predecessor proof
    assert not gate(storage).acquire("work", "next", "boot")
    assert gate(storage).release("drain", "drain", "next-boot")
    assert "expectedIdleTransitionId" not in gate(storage).read()[0]
    assert gate(storage).acquire("drain", "legacy", "next-boot")
    assert gate(storage).acquire("drain", "legacy", "next-boot")  # ordinary compatibility


def test_completed_work_between_observation_and_cas_cannot_acquire_drain():
    class InterveningWriter(FakeGateStorage):
        race = False

        def write_power_gate(self, bucket, key, body, etag):
            if self.race and json.loads(body)["state"] == "drain":
                self.race = False
                writer = gate(self)
                assert writer.acquire("work", "intervening", "boot")
                assert writer.release("work", "intervening", "boot")
            return super().write_power_gate(bucket, key, body, etag)
    storage = InterveningWriter()
    original = gate(storage)
    assert original.acquire("work", "first", "boot")
    assert original.release("work", "first", "boot")
    observed, _ = original.read()
    storage.race = True
    with pytest.raises(IdleTransitionChanged):
        original.acquire("drain", "idle-drain", "boot", observed["transitionId"])
    current, _ = original.read()
    assert current["state"] == "idle"
    assert current["transitionId"] != observed["transitionId"]
    assert current["token"] == "intervening"
    with pytest.raises(IdleTransitionChanged):
        original.acquire("drain", "idle-drain", "boot", observed["transitionId"])


def test_expected_transition_lost_write_response_only_exact_drain_readback_certifies():
    storage = FakeGateStorage()
    original = gate(storage)
    assert original.acquire("work", "first", "boot")
    assert original.release("work", "first", "boot")
    transition = original.read()[0]["transitionId"]
    storage.uncertain = True
    with pytest.raises(R2Error):
        original.acquire("drain", "idle-drain", "boot", transition)
    storage.uncertain = False
    storage.fail_read = False
    exact, tag = gate(storage).read()
    assert exact["expectedIdleTransitionId"] == transition
    assert gate(storage).acquire("drain", "idle-drain", "boot", transition)
    assert not gate(storage).acquire("drain", "idle-drain", "boot", "f" * 32)
    assert gate(storage).read()[1] == tag


def test_malformed_expected_transition_record_fail_closed():
    storage = FakeGateStorage()
    original = gate(storage)
    assert original.acquire("work", "first", "boot")
    record, _ = original.read()
    record["expectedIdleTransitionId"] = "f" * 32
    storage.record = (json.dumps(record).encode(), '"invalid"')
    with pytest.raises(R2Error):
        original.read()


def test_reconcile_stale_idle_boot_single_transition_and_no_replay():
    storage = FakeGateStorage()
    g = gate(storage)
    assert g.acquire("work", "old", "a"*32)
    assert g.release("work", "old", "a"*32)
    stale, _ = g.read()
    assert stale["bootId"] == "a"*32
    storage.active = ["unresolved"]
    assert g.reconcile_idle("x"*32, "b"*32, stale["transitionId"]) is None
    assert g.read()[0] == stale
    storage.active = []
    actual = g.reconcile_idle("x"*32, "b"*32, stale["transitionId"])
    assert actual and actual["bootId"] == "b"*32 and actual["state"] == "idle"
    assert actual["transitionId"] != stale["transitionId"]
    assert actual["recordedAt"] >= stale["recordedAt"]
    for prior in (stale["transitionId"], actual["transitionId"]):
        with pytest.raises(IdleTransitionChanged):
            g.reconcile_idle("x"*32, "b"*32, prior)
    assert g.read()[0] == actual


def test_reconcile_aba_work_or_drain_refuses_stale_etag():
    class Intervening(FakeGateStorage):
        race = False

        def write_power_gate(self, bucket, key, body, etag):
            if self.race and json.loads(body)["state"] == "idle":
                self.race = False
                other = gate(self)
                assert other.acquire("work", "concurrent", "b"*32)
                assert other.release("work", "concurrent", "b"*32)
            return super().write_power_gate(bucket, key, body, etag)

    storage = Intervening()
    g = gate(storage)
    with pytest.raises(IdleTransitionChanged):
        g.reconcile_idle("x"*32, "b"*32, "a"*32)
    assert g.acquire("drain", "drain", "a"*32)
    current, _ = g.read()
    with pytest.raises(IdleTransitionChanged):
        g.reconcile_idle("x"*32, "b"*32, current["transitionId"])
    assert g.release("drain", "drain", "a"*32)
    current, _ = g.read()
    storage.race = True
    with pytest.raises(IdleTransitionChanged):
        g.reconcile_idle("x"*32, "b"*32, current["transitionId"])
    assert g.read()[0]["token"] == "concurrent"
