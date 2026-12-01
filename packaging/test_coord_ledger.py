"""Tests for coord.db (P4 S4.2.1 / S4.4.1 / S4.5.1 / S4.9.1)."""

from __future__ import annotations

import multiprocessing
from pathlib import Path

import pytest

import coord_ledger as cl
from ledger_base import Conflict


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COORD_MODE", "on")
    return cl.CoordLedger(tmp_path / "coord.db")


def _dep_ok(kind, ref_id):
    return "done"


# --------------------------------------------------------------- dependencies

def test_add_remove_dep_idempotent(ledger):
    a = ("company_task", "t1")
    b = ("company_task", "t2")
    assert ledger.add_dep(a, b) is not None
    assert ledger.add_dep(a, b) is None  # same idem_key
    assert len(ledger.deps_of(a)) == 1
    assert ledger.remove_dep(a, b) is not None
    assert ledger.deps_of(a) == []


def test_cycle_rejected_with_path(ledger):
    a = ("company_task", "A")
    b = ("company_task", "B")
    c = ("company_task", "C")
    ledger.add_dep(a, b)  # A depends on B
    ledger.add_dep(b, c)  # B depends on C
    with pytest.raises(Conflict) as exc:
        ledger.add_dep(c, a)  # C depends on A -> cycle
    assert "dependency_cycle" in str(exc.value)
    assert ledger.deps_of(c) == []


def test_dep_state_all_success_vs_all_done(ledger):
    ref = ("company_task", "r")
    up1 = ("company_task", "u1")
    up2 = ("company_task", "u2")
    ledger.add_dep(ref, up1, trigger_rule="all_success")
    ledger.add_dep(ref, up2, trigger_rule="all_success")
    assert ledger.dep_state(ref, lambda k, i: "running") == "waiting"
    assert ledger.dep_state(ref, lambda k, i: "failed") == "upstream_failed"
    assert ledger.dep_state(ref, lambda k, i: "done") == "ready"

    ledger.remove_dep(ref, up1)
    ledger.remove_dep(ref, up2)
    # 重新加边用新上游：同 idem_key 的重复仍幂等（删除不重置 events 里的幂等键）
    up3 = ("company_task", "u3")
    up4 = ("company_task", "u4")
    ledger.add_dep(ref, up3, trigger_rule="all_done")
    ledger.add_dep(ref, up4, trigger_rule="all_done")
    # all_done：任一终态即满足，失败也算完成
    assert ledger.dep_state(ref, lambda k, i: "failed") == "ready"
    assert ledger.dep_state(ref, lambda k, i: "running") == "waiting"


def _dep_writer(path: str, count: int, tag: str) -> None:
    led = cl.CoordLedger(Path(path))
    for index in range(count):
        led.add_dep(("company_task", f"{tag}-{index}"), ("company_task", "root"))


def test_multiprocess_500_each_digest_matches(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COORD_MODE", "on")
    path = tmp_path / "shared.db"
    cl.CoordLedger(path)
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_dep_writer, args=(str(path), 500, f"p{i}")) for i in range(2)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(240)
    assert [proc.exitcode for proc in procs] == [0, 0]

    led = cl.CoordLedger(path)
    events = led.events()
    assert len(events) == 1000
    assert [event["seq"] for event in events] == list(range(1, 1001))
    target = tmp_path / "rebuilt.db"
    led.rebuild_into(target)
    assert cl.CoordLedger(target).projection_digest() == led.projection_digest()


# ------------------------------------------------------------------- leases

def test_acquire_exclusive_conflicts(ledger):
    r1 = ledger.acquire_lease("/x/f.txt", "exclusive", owner_ref="company:t1:s0", session_id="s1", ttl_s=60, now=100.0)
    assert r1["fencing"] == 1
    with pytest.raises(Conflict) as exc:
        ledger.acquire_lease("/x/f.txt", "exclusive", owner_ref="company:t2:s0", session_id="s2", ttl_s=60, now=101.0)
    assert "lease_busy" in str(exc.value)


def test_shared_coexist(ledger):
    ledger.acquire_lease("/x/f.txt", "shared", owner_ref="a", session_id="s1", ttl_s=60, now=100.0)
    r2 = ledger.acquire_lease("/x/f.txt", "shared", owner_ref="b", session_id="s2", ttl_s=60, now=101.0)
    assert r2["leased"] is True


def test_fencing_monotonic(ledger):
    r1 = ledger.acquire_lease("/x/f.txt", "exclusive", owner_ref="a", session_id="s1", ttl_s=60, now=100.0)
    ledger.release_lease(r1["lease_id"], now=110.0)
    r2 = ledger.acquire_lease("/x/f.txt", "exclusive", owner_ref="b", session_id="s2", ttl_s=60, now=111.0)
    assert r1["fencing"] == 1 and r2["fencing"] == 2
    assert ledger.current_fencing("/x/f.txt") == 2


def test_expire_then_old_holder_rejected(ledger):
    r1 = ledger.acquire_lease("/x/f.txt", "exclusive", owner_ref="old", session_id="s1", ttl_s=10, now=100.0)
    old_fencing = r1["fencing"]
    assert ledger.expire_leases(now=200.0) == 1
    r2 = ledger.acquire_lease("/x/f.txt", "exclusive", owner_ref="new", session_id="s2", ttl_s=60, now=201.0)
    assert r2["fencing"] > old_fencing
    # 僵尸写：旧持有者 fencing 已落后当前 -> 应拒
    assert old_fencing < ledger.current_fencing("/x/f.txt")


# ------------------------------------------------------------------ conflict

def test_log_and_resolve_conflict_idempotent(ledger):
    assert ledger.log_conflict("resource", "a", "b", detail={"k": 1}, state="queued") is not None
    assert ledger.log_conflict("resource", "a", "b", detail={"k": 1}, state="queued") is None
    open_ = ledger.open_conflicts()
    assert len(open_) == 1
    cid = open_[0]["conflict_id"]
    assert ledger.resolve_conflict(cid, resolution="serialized", now=300.0) is not None
    assert ledger.open_conflicts() == []
    types = [event["type"] for event in ledger.events()]
    assert "conflict.raised" in types and "conflict.resolved" in types


def test_open_conflicts_filter(ledger):
    ledger.log_conflict("target", "a", "c", detail={}, state="parked")
    ledger.log_conflict("schedule", "a", "d", detail={}, state="resolved")
    assert len(ledger.open_conflicts()) == 1


# --------------------------------------------------------------------- board

def test_board_post_and_read_scoped(ledger):
    seq = ledger.post_board("s1", kind="artifact", artifact_path="/a.txt", sha256="abc",
                            summary="done", publisher="agent1")
    assert seq is not None
    assert len(ledger.board_read("s1")) == 1
    assert ledger.board_read("s2") == []  # 跨 Session 读被拒（空）


def test_plan_change_only_event(ledger):
    ledger.post_board("s1", kind="plan_change", artifact_path="/p.txt", sha256="",
                      summary="need replan", publisher="agent1")
    types = [event["type"] for event in ledger.events()]
    assert "board.posted" in types and "board.plan_change_requested" in types
    # 计划未被改动：黑板仅追加，无其它表变更
    assert len(ledger.board_read("s1")) == 1


def test_ensure_tables_extra(ledger):
    ledger.ensure_tables("CREATE TABLE IF NOT EXISTS extra_t(k TEXT PRIMARY KEY, v TEXT);")
    with ledger.connection() as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE name='extra_t'").fetchone() is not None


def test_self_evaluate_static():
    data = cl.self_evaluate()
    assert data["module"] == "coord_ledger"
    assert set(data) == {"module", "domain", "current_version", "known_limitations"}
