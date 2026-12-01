"""test_p6_negative_controls —— P6 负控（开关关断后各功能确不生效，证明开关是承重的）。

这些是「关断态断言」：把对应开关置 off 后，功能必须不生效。若有人删掉模块里的
``if is_on(...)`` 守卫，这些用例会变红——即负控成立（见 HANDOFF 负控结果）。
"""

from __future__ import annotations


def _count(root, table):
    import resource_monitor

    return resource_monitor.open_ledger(root).read(f"SELECT count(*) AS n FROM {table}")[0]["n"]


def test_nc_resource_tick_does_nothing_when_off(tmp_path, monkeypatch):
    import resource_monitor as rm

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "off")
    up = rm.ResourceUpkeep(tmp_path)
    spawns = {"n": 0}
    monkeypatch.setattr(up, "_spawn", lambda: spawns.__setitem__("n", spawns["n"] + 1))
    up.tick()
    assert spawns["n"] == 0


def test_nc_quota_bypassed_when_off(tmp_path, monkeypatch):
    import agent_quota
    import resource_monitor as rm

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "off")
    monkeypatch.setenv("JARVIS_TASK_WORKERS", "2")
    # quota_state 说上限 5，但 off 时 cap 回退 workers_count=2
    led = rm.open_ledger(tmp_path)
    with led.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT OR REPLACE INTO quota_state(singleton,updated_at,machine_cap,vendor_cap,"
                   "budget_cap,effective_cap,aimd_factor,pressure,policy_version) "
                   "VALUES(1,0,5,5,5,5,1.0,'normal',1)")
        db.execute("COMMIT")
    assert agent_quota.cap(tmp_path) == 2
    # off 时 acquire 放行（返回空占位），不写租约、不抛
    assert agent_quota.acquire(tmp_path, lane="taskpool") == ""
    assert _count(tmp_path, "agent_leases") == 0


def test_nc_router_static_when_off(tmp_path, monkeypatch):
    import agent_quota  # noqa: F401  (ensure coord schema available)
    import model_router as mr

    monkeypatch.setenv("JARVIS_ROUTER_MODEL_MODE", "off")
    out = mr.decide_and_record(tmp_path, "hello")
    assert out["reason_code"] == "off_static"
    assert _count(tmp_path, "model_route_decisions") == 0


def test_nc_budget_never_pauses_when_off(tmp_path, monkeypatch):
    import model_router as mr

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "off")
    monkeypatch.setattr(mr, "_day_cost", lambda root: mr.BUDGET_DAY * 100)
    gate = mr.budget_gate(tmp_path, autonomous=True)
    assert gate["level"] == "normal" and gate["allow"] is True


def test_nc_tool_no_record_no_substitute_when_off(tmp_path, monkeypatch):
    import tool_health

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "off")
    for _ in range(5):
        tool_health.record(tmp_path, "web_fetch", "failed")
    assert tool_health.health(tmp_path, "web_fetch") is None
    assert tool_health.substitute_for(tmp_path, "web_fetch") is None


def test_nc_cascade_no_escalation_when_off(tmp_path, monkeypatch):
    import model_router as mr

    monkeypatch.setenv("JARVIS_ROUTER_MODEL_MODE", "off")
    calls = {"n": 0}

    def attempt(tier):
        calls["n"] += 1
        return {"assert_pass": False}

    out = mr.run_cascade(tmp_path, {"attempt": attempt})
    assert out["escalations"] == []
    assert calls["n"] == 1
