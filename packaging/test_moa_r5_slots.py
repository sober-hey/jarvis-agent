"""R5 slot ownership/recovery. Offline callers, isolated coordinator roots only."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest
import moa_ceo as moa
from test_moa_ceo import FakeLedger


pytestmark = pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")


def state_path(root):
    return root / "moa-coordinator" / "state.json"


def seed(root, leases):
    path = state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"leases": leases}))
    return path


def old_lease(**extra):
    return {"kind": "slot", "created_at": 1, "expires_at": 2, **extra}


def call(root, ledger, caller=None, timeout=0.05):
    return moa._run_global_call(root, caller or (lambda **kw: pytest.fail("caller started")),
                                "offline-model", "request", "low", timeout,
                                role="reference", ledger=ledger, task_id="slot-test", index=4)


def test_new_slot_has_pid_and_process_start_identity(tmp_path):
    slot = moa._reserve_slot(tmp_path)
    lease = json.loads(state_path(tmp_path).read_text())["leases"][slot]
    assert lease["owner_pid"] == os.getpid()
    assert lease["owner_start"] == moa._process_start_identity(os.getpid())
    assert lease["owner_start"]
    moa._release_slot(tmp_path, slot)


def test_live_expired_owner_is_not_reclaimed_and_rejects_immediately(tmp_path, monkeypatch):
    slot = moa._reserve_slot(tmp_path, limit=1)
    state = json.loads(state_path(tmp_path).read_text())
    state["leases"][slot]["expires_at"] = 2
    state_path(tmp_path).write_text(json.dumps(state))
    monkeypatch.setattr(moa, "SLOT_WAIT_SECONDS", 30)
    monkeypatch.setattr(moa.time, "sleep", lambda *_: pytest.fail("capacity rejection must not wait"))
    ledger = FakeLedger()
    started = time.monotonic()
    with pytest.raises(moa.MoaFailed, match="moa_global_parallel_limit"):
        moa._reserve_slot(tmp_path, limit=1, ledger=ledger)
    assert time.monotonic() - started < 1
    kept = json.loads(state_path(tmp_path).read_text())["leases"]
    assert list(kept) == [slot]
    assert kept[slot]["timed_out"] is True
    assert ledger.find("moa_degraded")[-1]["reason"] == "moa_global_parallel_limit"
    moa._release_slot(tmp_path, slot)


@pytest.mark.parametrize("owner", [{}, {"owner_pid": os.getpid()},
                                   {"owner_pid": "bad", "owner_start": "bad"}])
def test_legacy_or_unverifiable_owner_is_unknown_not_dead(tmp_path, owner):
    seed(tmp_path, {"legacy": old_lease(**owner)})
    ledger = FakeLedger()
    with pytest.raises(moa.MoaFailed, match="moa_global_parallel_limit"):
        moa._reserve_slot(tmp_path, limit=1, ledger=ledger)
    kept = json.loads(state_path(tmp_path).read_text())["leases"]["legacy"]
    assert kept["result_unknown"] is True
    assert not ledger.find("slot_reclaimed")


def test_pid_reuse_reclaims_old_identity_not_current_process(tmp_path):
    seed(tmp_path, {"reused": old_lease(owner_pid=os.getpid(), owner_start="previous-start")})
    ledger = FakeLedger()
    slot = moa._reserve_slot(tmp_path, limit=1, ledger=ledger)
    assert list(json.loads(state_path(tmp_path).read_text())["leases"]) == [slot]
    event = ledger.find("slot_reclaimed")[0]
    assert event["lease_id"] == "reused"
    assert event["reason"] == "owner_identity_changed"
    assert ledger.find("moa_degraded")[0]["reason"] == "slot_reclaimed"
    moa._release_slot(tmp_path, slot)


def test_real_process_death_reclaims_even_before_ttl(tmp_path):
    code = ("import sys,moa_ceo; "
            "print(moa_ceo._reserve_slot(sys.argv[1], limit=1),flush=True); sys.stdin.read()")
    env = dict(os.environ, PYTHONPATH=str(Path(moa.__file__).parent))
    proc = subprocess.Popen([sys.executable, "-c", code, str(tmp_path)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
    try:
        dead_slot = proc.stdout.readline().strip()
        assert dead_slot
        with pytest.raises(moa.MoaFailed, match="moa_global_parallel_limit"):
            moa._reserve_slot(tmp_path, limit=1)
        proc.kill()
        proc.wait(timeout=5)
        ledger = FakeLedger()
        new_slot = moa._reserve_slot(tmp_path, limit=1, ledger=ledger)
        assert dead_slot not in json.loads(state_path(tmp_path).read_text())["leases"]
        assert ledger.find("slot_reclaimed")[0]["reason"] == "owner_dead"
        moa._release_slot(tmp_path, new_slot)
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=5)


def test_identity_lookup_failure_preserves_slot(tmp_path, monkeypatch):
    slot = moa._reserve_slot(tmp_path, limit=1)
    monkeypatch.setattr(moa, "_process_start_identity", lambda pid: None)
    with pytest.raises(moa.MoaFailed, match="moa_global_parallel_limit"):
        moa._reserve_slot(tmp_path, limit=1)
    assert slot in json.loads(state_path(tmp_path).read_text())["leases"]


@pytest.mark.parametrize("bad", ["{broken", '[]', '{"leases":[]}'])
def test_preinvoke_corrupt_state_returns_original_reason_zero_cost(tmp_path, bad):
    path = seed(tmp_path, {})
    path.write_text(bad)
    ledger = FakeLedger()
    result = call(tmp_path, ledger)
    assert result["ok"] is False
    assert result["why"] == "moa_coordinator_state_invalid"
    assert result["cost_cny"] == 0.0
    assert result["price_unknown"] is False
    assert not result.get("result_unknown")
    assert path.read_text() == bad
    assert ledger.find("moa_degraded")[-1]["reason"] == result["why"]
    assert not ledger.find("moa_call_timeout")


def test_preinvoke_unreadable_state_returns_original_reason_zero_cost(tmp_path):
    path = state_path(tmp_path)
    path.mkdir(parents=True)
    ledger = FakeLedger()
    result = call(tmp_path, ledger)
    assert result["why"] == "moa_coordinator_state_unreadable"
    assert result["ok"] is False
    assert result["cost_cny"] == 0.0
    assert not result.get("result_unknown")
    assert ledger.find("moa_degraded")[-1]["reason"] == result["why"]


def test_slot_reject_never_invents_call_cost(tmp_path, monkeypatch):
    seed(tmp_path, {str(i): old_lease() for i in range(moa.MAX_PARALLEL_CALLS)})
    monkeypatch.setattr(moa.time, "sleep", lambda *_: pytest.fail("must reject immediately"))
    monkeypatch.setattr(moa, "_unknown_cost", lambda *a: pytest.fail("no call, no estimate"))
    ledger = FakeLedger()
    result = call(tmp_path, ledger)
    assert result["why"] == "moa_global_parallel_limit"
    assert result["cost_cny"] == 0.0
    assert result["price_unknown"] is False
    assert not result.get("result_unknown")
    assert ledger.find("moa_global_slot_rejected")[0]["cost_cny"] == 0.0
    assert ledger.find("moa_degraded")


def test_late_worker_release_corruption_is_audited_without_thread_exception(tmp_path):
    entered, release, exited = threading.Event(), threading.Event(), threading.Event()
    ledger = FakeLedger()
    def caller(**kw):
        entered.set()
        assert release.wait(5)
        return {"text": "offline done", "cost_cny": 0.25, "finish_reason": "stop"}
    # Observe actual release completion, including its error handler, not only caller exit.
    original = moa._release_slot
    from unittest.mock import patch
    def observed(*args, **kwargs):
        try:
            return original(*args, **kwargs)
        finally:
            exited.set()
    with patch.object(moa, "_release_slot", observed):
        result = call(tmp_path, ledger, caller, timeout=0.02)
        assert entered.is_set()
        assert result["why"] == "timeout_result_unknown"
        path = state_path(tmp_path)
        path.write_text("{late-corruption")
        try:
            release.set()
            assert exited.wait(3)
            deadline = time.monotonic() + 3
            while not ledger.find("moa_degraded") and time.monotonic() < deadline:
                threading.Event().wait(0.01)
            assert ledger.find("moa_degraded")[-1]["phase"] == "release"
            assert ledger.find("moa_degraded")[-1]["reason"] == "moa_coordinator_state_invalid"
            assert path.read_text() == "{late-corruption"
        finally:
            release.set()
            assert exited.wait(3)


def test_timed_out_live_call_remains_held_past_expiration(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    def caller(**kw):
        entered.set()
        assert release.wait(5)
        return {"text": "done", "cost_cny": 0.1, "finish_reason": "stop"}
    monkeypatch.setattr(moa, "SLOT_LEASE_SECONDS", 0.03)
    monkeypatch.setattr(moa, "SLOT_MAX_LIFETIME_SECONDS", 0.03)
    try:
        result = call(tmp_path, FakeLedger(), caller, timeout=0.01)
        assert entered.is_set() and result["result_unknown"] is True
        threading.Event().wait(0.05)
        with pytest.raises(moa.MoaFailed, match="moa_global_parallel_limit"):
            moa._reserve_slot(tmp_path, limit=1)
    finally:
        release.set()
        deadline = time.monotonic() + 3
        while state_path(tmp_path).exists() and time.monotonic() < deadline:
            if not json.loads(state_path(tmp_path).read_text())["leases"]:
                break
            threading.Event().wait(0.01)
        assert not json.loads(state_path(tmp_path).read_text())["leases"]
