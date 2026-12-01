"""test_agent_quota —— F6.2/F6.3 全局代理上限的单元测试（逐步追加）。"""

from __future__ import annotations

import time


def _set_cap(root, cap, pressure="normal"):
    import resource_monitor as rm

    led = rm.open_ledger(root)
    with led.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "INSERT OR REPLACE INTO quota_state(singleton,updated_at,machine_cap,vendor_cap,"
            "budget_cap,effective_cap,aimd_factor,pressure,policy_version) "
            "VALUES(1,?,?,?,?,?,1.0,?,1)",
            (time.time(), cap, cap, cap, cap, pressure),
        )
        db.execute("COMMIT")


def _lease_count(root):
    import resource_monitor as rm

    rows = rm.open_ledger(root).read("SELECT count(*) AS n FROM agent_leases")
    return rows[0]["n"]


def _ins_dead_lease(root, lease_id="l-dead"):
    import os

    import resource_monitor as rm

    led = rm.open_ledger(root)
    with led.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "INSERT INTO agent_leases(lease_id,lane,ref,session_id,priority,owner_pid,"
            "owner_start,acquired_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (lease_id, "taskpool", "", "", "mid", 999999, "dead-ident",
             time.time(), time.time() + 99999),
        )
        db.execute("COMMIT")


def _worker_acquire(root):
    import agent_quota

    try:
        agent_quota.acquire(root, lane="taskpool")
        return 1
    except Exception:
        return 0


# --------------------------------------------------------------- S6.2.1

def test_acquire_up_to_cap_then_denied(tmp_path, monkeypatch):
    import agent_quota

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    _set_cap(tmp_path, 2)
    a = agent_quota.acquire(tmp_path, lane="taskpool")
    b = agent_quota.acquire(tmp_path, lane="taskpool")
    assert a and b and a != b
    import pytest

    with pytest.raises(agent_quota.QuotaDenied) as exc:
        agent_quota.acquire(tmp_path, lane="taskpool")
    assert exc.value.reason == "at_cap"
    assert _lease_count(tmp_path) == 2


def test_dead_owner_lease_is_reclaimed(tmp_path, monkeypatch):
    import agent_quota

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    _set_cap(tmp_path, 5)
    _ins_dead_lease(tmp_path)
    assert _lease_count(tmp_path) == 1
    lease = agent_quota.acquire(tmp_path, lane="taskpool")
    assert lease
    # 死租约被回收，只剩新租约
    rows = __import__("resource_monitor").open_ledger(tmp_path).read(
        "SELECT lease_id FROM agent_leases"
    )
    ids = {r["lease_id"] for r in rows}
    assert "l-dead" not in ids
    assert lease in ids


def test_release_is_idempotent(tmp_path, monkeypatch):
    import agent_quota

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    _set_cap(tmp_path, 5)
    lease = agent_quota.acquire(tmp_path, lane="taskpool")
    agent_quota.release(tmp_path, lease)
    agent_quota.release(tmp_path, lease)  # 第二次静默
    assert _lease_count(tmp_path) == 0


def test_concurrent_acquire_respects_cap(tmp_path, monkeypatch):
    import multiprocessing as mp

    import agent_quota

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    _set_cap(tmp_path, 2)
    ctx = mp.get_context("spawn")
    with ctx.Pool(5) as pool:
        pool.map(_worker_acquire, [str(tmp_path)] * 5)
    assert _lease_count(tmp_path) <= 2


# --------------------------------------------------------------- S6.2.2

def _set_base(root, caps=5, factor=1.0, pressure="normal"):
    import agent_quota

    agent_quota._write_quota(root, machine=caps, vendor=caps, budget=caps,
                             effective=caps, aimd_factor=factor, pressure=pressure)


def _eff(root):
    return __import__("agent_quota")._read_quota(root)["effective_cap"]


def test_compute_limits_takes_min_of_three(tmp_path, monkeypatch):
    import agent_quota

    monkeypatch.setattr(agent_quota, "_machine_cap", lambda root: 5)
    monkeypatch.setattr(agent_quota, "_vendor_cap", lambda root: 3)
    monkeypatch.setattr(agent_quota, "_budget_cap", lambda root: 9)
    limits = agent_quota.compute_limits(tmp_path)
    assert limits["effective_cap"] == 3
    assert agent_quota._read_quota(tmp_path)["effective_cap"] == 3


def test_aimd_decreases_on_pressure_and_recovers(tmp_path):
    import agent_quota

    _set_base(tmp_path, 5)
    e1 = agent_quota.aimd_adjust(tmp_path, window_ok=False, pressure="tense",
                                 latency_rose=False, saw_429=False)
    assert e1 < 5
    e2 = agent_quota.aimd_adjust(tmp_path, window_ok=False, pressure="tense",
                                 latency_rose=False, saw_429=False)
    assert e2 <= e1
    # 压力解除后回升，但不超过 min(三上限)=5、不低于 GLOBAL_FLOOR
    for _ in range(10):
        e = agent_quota.aimd_adjust(tmp_path, window_ok=True, pressure="normal",
                                    latency_rose=False, saw_429=False)
        assert agent_quota.GLOBAL_FLOOR <= e <= 5
    assert _eff(tmp_path) == 5


def test_429_drives_down_and_stops_at_floor(tmp_path):
    import agent_quota

    _set_base(tmp_path, 5)
    last = None
    for _ in range(20):
        last = agent_quota.aimd_adjust(tmp_path, window_ok=False, pressure="normal",
                                       latency_rose=False, saw_429=True)
    assert last == agent_quota.GLOBAL_FLOOR
    assert _eff(tmp_path) == agent_quota.GLOBAL_FLOOR


# --------------------------------------------------------------- S6.2.3

def test_admission_capped_by_agent_quota(tmp_path, monkeypatch):
    import agent_quota
    import task_workers

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    monkeypatch.setenv("JARVIS_TASK_WORKERS", "3")
    monkeypatch.setattr(agent_quota, "cap", lambda root, **_k: 1)
    got = task_workers.admission(tmp_path, mem_available_mb=100000, disk_free_mb=100000)
    assert got == 1


def test_off_mode_falls_back_to_constants(tmp_path, monkeypatch):
    import agent_quota
    import task_workers

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "off")
    monkeypatch.setenv("JARVIS_TASK_WORKERS", "3")
    monkeypatch.setattr(agent_quota, "cap", lambda root, **_k: 0)
    got = task_workers.admission(tmp_path, mem_available_mb=100000, disk_free_mb=100000)
    assert got >= 1  # 仅受 workers_count/mem/disk 夹取，cap 不生效


def test_dispatch_detached_denied_when_quota_full(tmp_path, monkeypatch):
    import agent_quota
    import delegation_lane

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(agent_quota, "cap", lambda root, **_k: 0)
    settings = delegation_lane.Settings(mode="on", delegation_root=tmp_path)
    out = delegation_lane.dispatch_detached("do something", settings=settings)
    assert out["dispatched"] is False
    assert "quota_denied" in out["reason"]


# --------------------------------------------------------------- S6.2.4

def _reconcile_decisions(root):
    import resource_monitor as rm

    return rm.open_ledger(root).read(
        "SELECT * FROM resource_decisions WHERE reason_code='reconcile'"
    )


def test_reconcile_reports_zero_when_matched(tmp_path, monkeypatch):
    import agent_quota

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    _set_cap(tmp_path, 5)
    agent_quota.acquire(tmp_path, lane="taskpool")
    diffs = agent_quota.reconcile(tmp_path, observed={"taskpool": 1})
    assert diffs.get("taskpool") == 0
    assert _reconcile_decisions(tmp_path) == []


def test_reconcile_alerts_on_mismatch(tmp_path, monkeypatch):
    import agent_quota

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    _set_cap(tmp_path, 5)
    diffs = agent_quota.reconcile(tmp_path, observed={"taskpool": 2})
    assert diffs.get("taskpool") == 2
    assert len(_reconcile_decisions(tmp_path)) >= 1


def test_self_evaluate_has_contract():
    import agent_quota

    meta = agent_quota.self_evaluate()
    for key in ("module", "domain", "current_version", "known_limitations"):
        assert key in meta


# --------------------------------------------------------------- S6.3.1/2

def _fill(root, *, priority, n, lane="taskpool"):
    import os
    import uuid

    import host_platform
    import resource_monitor as rm

    ident = host_platform.process_start_identity(os.getpid()) or ""
    led = rm.open_ledger(root)
    with led.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        for _ in range(n):
            db.execute(
                "INSERT INTO agent_leases(lease_id,lane,ref,session_id,priority,owner_pid,"
                "owner_start,acquired_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?)",
                ("l-" + uuid.uuid4().hex[:12], lane, "", "", priority, os.getpid(), ident,
                 time.time(), time.time() + 9999),
            )
        db.execute("COMMIT")


def _decisions(root, reason):
    import resource_monitor as rm

    return rm.open_ledger(root).read(
        "SELECT * FROM resource_decisions WHERE reason_code=?", (reason,)
    )


def test_high_can_borrow_mid_when_high_backlog(tmp_path, monkeypatch):
    import agent_quota

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    _set_cap(tmp_path, 4)
    _fill(tmp_path, priority="mid", n=2)
    _fill(tmp_path, priority="low", n=2)
    lease = agent_quota.acquire(tmp_path, lane="taskpool", priority="high")
    assert lease
    assert len(_decisions(tmp_path, "share_borrow")) >= 1


def test_low_not_starved_keeps_at_least_one(tmp_path, monkeypatch):
    import agent_quota

    assert agent_quota._shares(10)["low"] >= 1
    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    _set_cap(tmp_path, 5)
    _fill(tmp_path, priority="high", n=1)
    lease = agent_quota.acquire(tmp_path, lane="taskpool", priority="low")
    assert lease  # 全局还有余量时低档能进


def test_borrow_returns_within_one_step(tmp_path, monkeypatch):
    import agent_quota

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    _set_cap(tmp_path, 4)
    _fill(tmp_path, priority="mid", n=2)
    _fill(tmp_path, priority="low", n=2)
    lease = agent_quota.acquire(tmp_path, lane="taskpool", priority="high")
    assert lease
    agent_quota.release(tmp_path, lease)  # 完成当前步骤后归还
    assert len(_decisions(tmp_path, "share_return")) >= 1


def test_session_hard_cap_queues_not_errors(tmp_path, monkeypatch):
    import pytest

    import agent_quota

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    monkeypatch.setattr(agent_quota, "SESSION_HARD_CAP", 1)
    _set_cap(tmp_path, 8)
    first = agent_quota.acquire(tmp_path, lane="taskpool", session_id="s-1")
    assert first
    with pytest.raises(agent_quota.QuotaDenied) as exc:
        agent_quota.acquire(tmp_path, lane="taskpool", session_id="s-1")
    assert exc.value.reason == "session_cap"


def test_chat_lane_bypasses_quota(tmp_path, monkeypatch):
    import agent_quota

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    _set_cap(tmp_path, 1)
    _fill(tmp_path, priority="mid", n=1)  # 已满
    chat = agent_quota.acquire(tmp_path, lane="chat", priority="high")
    assert chat  # 对话车道不占后台配额，始终可进


# --------------------------------------------------------------- S6.8.1/2

def _decision_row(root, did):
    import resource_monitor as rm

    rows = rm.open_ledger(root).read(
        "SELECT * FROM resource_decisions WHERE decision_id=?", (did,))
    return rows[0] if rows else None


def test_record_decision_writes_with_due_at(tmp_path):
    import agent_quota

    did = agent_quota.record_decision(tmp_path, kind="limit_change", subject="global",
                                      before={"c": 3}, after={"c": 2}, reason_code="test")
    row = _decision_row(tmp_path, did)
    assert row is not None
    assert abs(row["effect_due_at"] - (row["at"] + 86400)) < 1e-3


def test_backfill_effects_fills_metrics_once(tmp_path):
    import time

    import agent_quota

    did = agent_quota.record_decision(tmp_path, kind="pause", subject="x",
                                      before={}, after={}, reason_code="test")
    # 未到期：不回填
    assert agent_quota.backfill_effects(tmp_path, now=time.time()) == 0
    assert _decision_row(tmp_path, did)["effect_json"] == "{}"
    # 到期后：回填一次
    assert agent_quota.backfill_effects(tmp_path, now=time.time() + 90000) == 1
    eff = __import__("json").loads(_decision_row(tmp_path, did)["effect_json"])
    for k in ("completion_rate", "latency_p95_ms", "cost_cny", "sample_n"):
        assert k in eff
    # 已回填，不再重复
    assert agent_quota.backfill_effects(tmp_path, now=time.time() + 90000) == 0


def test_all_decision_kinds_persist(tmp_path):
    import agent_quota

    for kind in agent_quota.DECISION_KINDS:
        agent_quota.record_decision(tmp_path, kind=kind, subject="s", before={}, after={},
                                    reason_code="t")
    import resource_monitor as rm

    rows = rm.open_ledger(tmp_path).read("SELECT count(*) AS n FROM resource_decisions")
    assert rows[0]["n"] == len(agent_quota.DECISION_KINDS)


def test_low_pass_rate_downs_weight_and_proposes(tmp_path):
    import agent_quota

    records = [{"model_id": "m1", "role": "worker", "task_domain": "write",
                "verdict": "failed"} for _ in range(10)]
    agent_quota.update_agent_performance(tmp_path, records=records)
    assert agent_quota.agent_weight(tmp_path, "m1", "worker", "write") < 1.0
    assert len(_reconcile_decisions(tmp_path)) >= 0  # sanity
    import resource_monitor as rm

    downs = rm.open_ledger(tmp_path).read(
        "SELECT * FROM resource_decisions WHERE kind='weight_down'")
    assert len(downs) >= 1


def test_healthy_combo_keeps_weight(tmp_path):
    import agent_quota

    records = [{"model_id": "m2", "role": "worker", "task_domain": "write",
                "verdict": "passed"} for _ in range(10)]
    agent_quota.update_agent_performance(tmp_path, records=records)
    assert agent_quota.agent_weight(tmp_path, "m2", "worker", "write") == 1.0
    import resource_monitor as rm

    downs = rm.open_ledger(tmp_path).read(
        "SELECT * FROM resource_decisions WHERE kind='weight_down'")
    assert downs == []


# --------------------------------------------------------------- MoA 专用 lane
def test_moa_lane_gets_all_reference_slots_despite_tight_global_cap(tmp_path, monkeypatch):
    """RESOURCE=on 时 MoA 走独立 ``moa`` lane：即使全局 effective_cap 只给 2（task 层上限
    TASK_HARD_CAP=2），MoA 一次要的 MAX_PARALLEL_CALLS 个参考槽位也必须全部拿到，不能被 task
    层压到少于 moa_ceo 自身的 limit（岗位固定三参考机制，模型配置不可改）。

    负控：把 moa_ceo._reserve_slot 里的 ``lane="moa"`` 改回 ``lane="task"``，本用例会在第 3 个
    参考槽位处收到 at_cap → 变红（见提交正文的负控记录）。
    """
    import pytest

    import agent_quota
    import moa_ceo

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    # 全局 effective_cap 压到 2：task lane 到 2 就拒，正是之前把 CEO 三参考 MoA 压降的成因。
    _set_cap(tmp_path, 2)

    # 先确认这 2 的上限确实会卡 task lane（否则下面的“独立 lane”论证不成立）。
    a = agent_quota.acquire(tmp_path, lane="task")
    b = agent_quota.acquire(tmp_path, lane="task")
    with pytest.raises(agent_quota.QuotaDenied):
        agent_quota.acquire(tmp_path, lane="task")
    agent_quota.release(tmp_path, a)
    agent_quota.release(tmp_path, b)

    # 关键断言：MoA 的全部参考槽位必须同时拿到（走 moa lane，不参与全局 effective_cap 竞争）。
    slots = [moa_ceo._reserve_slot(tmp_path) for _ in range(moa_ceo.MAX_PARALLEL_CALLS)]
    assert len(slots) == moa_ceo.MAX_PARALLEL_CALLS

    # 上限仍生效：再要一个必须被拒（不是无限放行）。
    with pytest.raises(moa_ceo.MoaFailed, match="moa_global_parallel_limit"):
        moa_ceo._reserve_slot(tmp_path)

    for slot in slots:
        moa_ceo._release_slot(tmp_path, slot)
