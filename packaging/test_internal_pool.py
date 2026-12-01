"""P2 内部任务池的契约测试。

覆盖：内部池容量口径（internal_workers_count）、TaskPool(audience="internal") 的
账本/锁/线程/容量四分支、内部单交付不出 Sir 出口、agent_quota internal lane、
ConversationWorker 起停第二个池、recover_tasks 对内部账本、默认档位翻 on、
以及「两池并存 / 内部池执行 / 零 Sir 出口 / 抗崩 / 公司子步骤端到端」五组核心。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time

import pytest

import mode_flags
import task_workers as tw


class _Allowed:
    day = "2026-10-29"

    def allows(self, purpose, priority="normal"):
        return True


class _NoServer:
    """Sir 出口都 mock 掉之后根本不该走到；走到就是 bug。"""

    def complete_dialogue(self, refs, text):
        raise AssertionError("server 不可用：内部单不该走 Sir socket 出口")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_TASK_WORKERS", "2")
    monkeypatch.setenv("JARVIS_TURN_JUDGE", "on")
    monkeypatch.setenv("JARVIS_TASK_REPLY", "on")
    monkeypatch.setenv("JARVIS_TASK_LEDGER_DB", str(tmp_path / "task-ledger.db"))
    monkeypatch.setenv("JARVIS_INTERNAL_LEDGER_DB", str(tmp_path / "internal-ledger.db"))
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("JARVIS_MEDIA_MODE", "off")
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "on")
    mode_flags._OVERRIDES_CACHE.clear()
    (tmp_path / "engine-home").mkdir(mode=0o700)
    with sqlite3.connect(tmp_path / "engine-home/state.db") as db:
        db.executescript(
            "CREATE TABLE sessions(id TEXT PRIMARY KEY,source TEXT,started_at REAL,"
            "message_count INTEGER DEFAULT 0);CREATE TABLE messages(id INTEGER PRIMARY KEY,"
            "session_id TEXT,role TEXT,content TEXT,timestamp REAL,display_metadata TEXT);")
    return tmp_path


def _timeline_rows(env):
    path = env / "engine-home/state.db"
    if not path.exists():
        return 0
    with sqlite3.connect(path) as db:
        try:
            return int(db.execute("SELECT count(*) FROM messages").fetchone()[0])
        except sqlite3.DatabaseError:
            return 0


# ---------------------------------------------------------- S2.1 internal_workers_count


def test_internal_workers_count_env_and_cap(env, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_WORKERS", "2")
    monkeypatch.delenv("JARVIS_INTERNAL_WORKERS_HARD_CAP", raising=False)
    assert tw.internal_workers_count() == 2
    monkeypatch.setenv("JARVIS_INTERNAL_WORKERS", "5")
    monkeypatch.setenv("JARVIS_INTERNAL_WORKERS_HARD_CAP", "3")
    assert tw.internal_workers_count() == 3                      # hard cap 夹住
    monkeypatch.setenv("JARVIS_INTERNAL_WORKERS", "0")
    assert tw.internal_workers_count() == 0                      # 0 = 禁用
    monkeypatch.setenv("JARVIS_INTERNAL_WORKERS", "abc")
    assert tw.internal_workers_count() == 0                      # 非法 fail-closed
    monkeypatch.setenv("JARVIS_INTERNAL_WORKERS", "-5")
    assert tw.internal_workers_count() == 0


def test_internal_workers_count_independent_of_sir_pool(env, monkeypatch):
    monkeypatch.setenv("JARVIS_TASK_WORKERS", "1")
    monkeypatch.setenv("JARVIS_INTERNAL_WORKERS", "4")
    monkeypatch.setenv("JARVIS_INTERNAL_WORKERS_HARD_CAP", "2")
    assert tw.internal_workers_count() == 2
    assert tw.workers_count() == 1                                # 互不污染


# ------------------------------------------------------- S2.2 TaskPool audience


def _ok_executor(task, prompt, job, decision):
    return {"text": "ok"}


def _allow(_root):
    return _Allowed()


def test_internal_pool_defaults(env, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_WORKERS", "2")
    p = tw.TaskPool(str(env), audience="internal")
    assert p.audience == "internal"
    assert p.ledger.path == env / "internal-ledger.db"
    assert not (env / "task-workers.lock").exists()        # start 前不建锁


def test_sir_pool_defaults_unchanged(env):
    p = tw.TaskPool(str(env))
    assert p.audience == "user"
    assert p.ledger.path == env / "task-ledger.db"


def test_two_pools_same_process_no_lock_conflict(env, monkeypatch):
    p_sir = tw.TaskPool(str(env), ledger=tw.open_ledger(str(env)), server=_NoServer(),
                        executor=_ok_executor, gate=_allow, resources=lambda: 3,
                        poll_seconds=0.01)
    p_int = tw.TaskPool(str(env), ledger=tw.open_internal_ledger(str(env)), server=_NoServer(),
                        executor=_ok_executor, gate=_allow, resources=lambda: 3,
                        poll_seconds=0.01, audience="internal")
    p_sir.start()
    p_int.start()
    try:
        assert p_sir.thread is not None and p_sir.thread.is_alive()
        assert p_int.thread is not None and p_int.thread.is_alive()
        names = {t.name for t in threading.enumerate()}
        assert "task-pool" in names and "task-pool-internal" in names
        assert (env / "task-workers.lock").exists()
        assert (env / "internal-workers.lock").exists()
    finally:
        p_sir.stop(2)
        p_int.stop(2)


def test_internal_pool_capacity_uses_internal_workers_count(env, monkeypatch):
    monkeypatch.setenv("JARVIS_TASK_WORKERS", "1")
    monkeypatch.setenv("JARVIS_INTERNAL_WORKERS", "2")
    internal = tw.open_internal_ledger(str(env))
    ran = []

    def execute(task, prompt, job, decision):
        ran.append(task.task_id)
        return {"text": "ok"}

    p = tw.TaskPool(str(env), internal, server=_NoServer(), executor=execute,
                    gate=_allow, resources=lambda: 9, poll_seconds=0.01,
                    audience="internal")
    tids = [tw.submit_internal(str(env), "spine", f"spine:cap:{i}", "规则") for i in range(3)]
    assert tw.internal_workers_count() == 2
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and len(ran) < 3:
        p.pump()
        for thread in list(p.children.values()):
            thread.join(5)
    assert set(ran) == set(tids)                     # 3 条内部单都被派发
    assert all(internal.attempts(tid) for tid in tids)


def test_internal_pool_disabled_when_zero_workers(env, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_WORKERS", "0")
    p = tw.TaskPool(str(env), audience="internal")
    p.start()
    assert p.thread is None
    assert not (env / "internal-workers.lock").exists()


def test_pool_invalid_audience_raises(env):
    with pytest.raises(ValueError):
        tw.TaskPool(str(env), audience="bogus")


# --------------------------------------------- S2.3 内部单交付不出 Sir 出口


def _internal_task(env, msg_id="fg:1", text="修复", source="feature_guard"):
    internal = tw.open_internal_ledger(str(env))
    tid = tw.submit_internal(str(env), source, msg_id, text)
    internal.start_attempt(tid, "a1")
    internal.finish_attempt("a1", "completed", text="ok")
    return internal, tid


def test_deliver_internal_task_short_circuits(env, monkeypatch):
    internal, tid = _internal_task(env)
    task = internal.get(tid)
    ret = tw.deliver(internal, str(env), task, "a1", {"text": "内部产出"})
    assert ret == "internal_done"
    row = internal.get(tid)
    assert json.loads(row.result_json)["text"] == "内部产出"
    assert any(e.event == "internal_done" for e in internal.events(tid))
    assert _timeline_rows(env) == 0


def test_deliver_company_step_internal_returns_company_step(env, monkeypatch):
    internal = tw.open_internal_ledger(str(env))
    tid = tw.submit_company_step(internal, "company:c1:r1:s0", "brief", task_id="c1", index=0,
                                 round_=1, step={"role": "执行部"}, origin_channel="web",
                                 read_only=True, internal_step=True)
    internal.start_attempt(tid, "a1")
    internal.finish_attempt("a1", "completed", text="ok")
    ret = tw.deliver(internal, str(env), internal.get(tid), "a1", {"text": "步骤产出"})
    assert ret == "company_step"
    assert not any(e.event == "internal_done" for e in internal.events(tid))
    assert _timeline_rows(env) == 0


def test_budget_notice_internal_returns_early(env, monkeypatch):
    internal, tid = _internal_task(env, msg_id="fg:budget")
    seen = []
    monkeypatch.setattr(tw, "append_timeline", lambda *a, **k: seen.append(a))
    tw.budget_notice(internal, str(env), internal.get(tid), "2026-10-29")
    assert seen == []
    with internal.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM task_effects").fetchone()[0] == 0


def test_on_internal_done_is_noop_and_never_raises():
    assert tw._on_internal_done(None, {}) is None


# ------------------------------------------------------ S2.4 agent_quota internal lane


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


def test_internal_lane_independent_cap(tmp_path, monkeypatch):
    """internal lane 的上限来自 internal_workers_count()，与全局 effective_cap 无关。"""
    import agent_quota

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    monkeypatch.setenv("JARVIS_INTERNAL_WORKERS", "2")
    monkeypatch.setenv("JARVIS_INTERNAL_WORKERS_HARD_CAP", "3")
    _set_cap(tmp_path, 10)                      # 全局 effective_cap=10
    a = agent_quota.acquire(tmp_path, lane="internal", ref="i-1")
    b = agent_quota.acquire(tmp_path, lane="internal", ref="i-2")
    assert a and b
    with pytest.raises(agent_quota.QuotaDenied):
        # 本 lane 上限 2：全局还有 8 个空位也不放行（这就是独立车道）
        agent_quota.acquire(tmp_path, lane="internal", ref="i-3")
    # 不与 task lane 互相抢：internal 满了，task lane 照样能拿
    assert agent_quota.acquire(tmp_path, lane="task", ref="t-0")
    assert agent_quota.acquire(tmp_path, lane="task", ref="t-1")
    # internal 释放一个后又能拿
    agent_quota.release(tmp_path, a)
    assert agent_quota.acquire(tmp_path, lane="internal", ref="i-3")


def test_internal_lane_frozen_on_critical_pressure(tmp_path, monkeypatch):
    import agent_quota

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    _set_cap(tmp_path, 5, pressure="critical")
    with pytest.raises(agent_quota.QuotaDenied):
        agent_quota.acquire(tmp_path, lane="internal")
    with pytest.raises(agent_quota.QuotaDenied):
        agent_quota.acquire(tmp_path, lane="task")


def test_internal_lane_off_bypass(tmp_path, monkeypatch):
    import agent_quota

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "off")
    mode_flags._OVERRIDES_CACHE.clear()
    assert agent_quota.acquire(tmp_path, lane="internal") == ""


# -------------------------------------- S2.5 ConversationWorker 第二个池


class _ChatServer:
    def chat_handler(self, *args):
        return "ok"


def _worker(env):
    from conversation_worker import ConversationWorker

    return ConversationWorker(_ChatServer(), background_pool=None, task_workers=1,
                              poll_seconds=0.05)


def test_conversation_worker_starts_internal_pool_when_on(env, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_WORKERS", "2")
    cw = _worker(env)
    cw.start()
    try:
        assert cw.background_pool is not None and cw.background_pool.thread.is_alive()
        assert cw.internal_pool is not None
        assert cw.internal_pool.audience == "internal"
        assert cw.internal_pool.ledger.path == env / "internal-ledger.db"
        names = {t.name for t in threading.enumerate()}
        assert "task-pool-internal" in names and "task-pool" in names
    finally:
        cw.stop(2)
    assert cw.internal_pool is not None


def test_conversation_worker_no_internal_pool_when_off(env, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "off")
    mode_flags._OVERRIDES_CACHE.clear()
    cw = _worker(env)
    cw.start()
    try:
        assert cw.internal_pool is None
        assert cw.background_pool is not None and cw.background_pool.thread.is_alive()
    finally:
        cw.stop(2)


def test_internal_pool_start_failure_does_not_kill_sir_pool(env, monkeypatch):
    def boom(root=None, **kwargs):
        raise OSError("disk gone")

    monkeypatch.setattr(tw, "open_internal_ledger", boom)
    cw = _worker(env)
    cw.start()                                   # 不许抛
    try:
        assert cw.background_pool is not None and cw.background_pool.thread.is_alive()
        assert cw.internal_pool is None
    finally:
        cw.stop(2)


def test_internal_pool_lock_conflict_does_not_kill_sir_pool(env, monkeypatch):
    """内部池 start 抢不到锁（同 root 已有内部池）→ 吞掉、internal_pool=None，Sir 池照活。"""
    other = tw.TaskPool(str(env), audience="internal")
    other.start()
    assert other.thread is not None and other.thread.is_alive()
    cw = _worker(env)
    cw.start()                                   # 不许抛
    try:
        assert cw.background_pool is not None and cw.background_pool.thread.is_alive()
        assert cw.internal_pool is None
    finally:
        cw.stop(2)
        other.stop(2)


def test_conversation_worker_stop_stops_both(env, monkeypatch):
    cw = _worker(env)
    cw.start()
    p_sir, p_int = cw.background_pool, cw.internal_pool
    assert p_sir is not None and p_int is not None
    cw.stop(2)
    assert p_sir.thread is None or not p_sir.thread.is_alive()
    assert p_int.thread is None or not p_int.thread.is_alive()


# ------------------------------- S2.6 recover_tasks 对内部账本（零产品改动，测试守护）


def test_recover_tasks_internal_orphans_to_waiting_ceo(env, monkeypatch):
    internal = tw.open_internal_ledger(str(env))
    tid = tw.submit_internal(str(env), "feature_guard", "fg:rec", "修复")
    internal.start_attempt(tid, "a1")            # 崩溃残留：running + dispatched
    stats = tw.recover_tasks(internal)
    row = internal.get(tid)
    assert row.state == "waiting_ceo"            # 内部孤儿 → waiting_ceo（pause_state 分流）
    assert row.error == "orphaned_attempt_unknown"
    events = [e.event for e in internal.events(tid)]
    assert "recovered_orphan" in events
    assert "internal_hold" in events
    assert stats["kept_waiting"] >= 1
    # 无 attempt 的 queued 内部单：重派，不转 hold
    tid2 = tw.submit_internal(str(env), "spine", "spine:rec", "规则")
    stats2 = tw.recover_tasks(internal)
    assert internal.get(tid2).state == "queued"
    assert int(internal.get(tid2).dispatch_ready) == 1
    assert stats2["requeued"] >= 1


def test_internal_pool_start_runs_recover(env, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_WORKERS", "2")
    internal = tw.open_internal_ledger(str(env))
    tid = tw.submit_internal(str(env), "feature_guard", "fg:rec2", "修复")
    internal.start_attempt(tid, "a1")
    p = tw.TaskPool(str(env), audience="internal")
    p.start()
    p.stop(2)
    assert internal.get(tid).state == "waiting_ceo"


# ------------------------------------------------ S2.7 默认档位翻 on


def test_split_mode_default_on_without_env(monkeypatch):
    monkeypatch.delenv("JARVIS_INTERNAL_SPLIT_MODE", raising=False)
    mode_flags._OVERRIDES_CACHE.clear()
    assert tw.split_mode() == "on"


# ============================================================ S2.8 五组核心测试


def _sir_egress_recorders(monkeypatch):
    """把总则 §5.5 的 Sir 出口全部替换为记录器，返回计数字典。"""
    calls = {"enqueue_intent": [], "enqueue": [], "append_timeline": [],
             "queue_waiting_notice": [], "write_outbox_draft": [],
             "queue_sir_confirmation_mail": []}

    import outreach
    import task_api
    monkeypatch.setattr(outreach.Outreach, "enqueue_intent",
                        lambda self, intent, **kw: calls["enqueue_intent"].append(intent) or "m-x")
    monkeypatch.setattr(outreach.Outreach, "enqueue",
                        lambda self, *a, **kw: calls["enqueue"].append(a) or "m-x")
    monkeypatch.setattr(tw, "append_timeline",
                        lambda *a, **kw: calls["append_timeline"].append(a))
    monkeypatch.setattr(tw, "queue_waiting_notice",
                        lambda *a, **kw: calls["queue_waiting_notice"].append(a) or None)
    monkeypatch.setattr(task_api, "write_outbox_draft",
                        lambda *a, **kw: calls["write_outbox_draft"].append(a))
    monkeypatch.setattr(task_api, "queue_sir_confirmation_mail",
                        lambda *a, **kw: calls["queue_sir_confirmation_mail"].append(a) or None)
    return calls


def _assert_no_egress(calls):
    for name, seen in calls.items():
        assert seen == [], f"Sir 出口 {name} 被调用: {seen}"


def test_two_pools_dispatch_isolated(env, monkeypatch):
    """组 1：两本账天然隔离——Sir 单只在 Sir 池跑，内部单只在内部池跑。"""
    internal = tw.open_internal_ledger(str(env))
    sir = tw.open_ledger(str(env))
    sir_ran, int_ran = [], []

    def sir_exec(task, prompt, job, decision):
        sir_ran.append(task.task_id)
        return {"text": "sir ok"}

    def int_exec(task, prompt, job, decision):
        int_ran.append(task.task_id)
        return {"text": "内部 ok"}

    p_sir = tw.TaskPool(str(env), sir, server=_NoServer(), executor=sir_exec,
                        gate=_allow, resources=lambda: 3, poll_seconds=0.01)
    p_int = tw.TaskPool(str(env), internal, server=_NoServer(), executor=int_exec,
                        gate=_allow, resources=lambda: 3, poll_seconds=0.01,
                        audience="internal")
    t_sir = tw.submit(sir, "web:iso", "Sir 的活", "web")
    t_int = tw.submit_internal(str(env), "feature_guard", "fg:iso", "内部活")
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and not (sir_ran and int_ran):
        p_sir.pump()
        p_int.pump()
        for thread in list(p_sir.children.values()) + list(p_int.children.values()):
            thread.join(5)
    assert sir_ran == [t_sir]
    assert int_ran == [t_int]


def test_internal_pool_executes_internal_task_with_fake_executor(env, monkeypatch):
    """组 2：内部池真的执行内部单；结果落 result_json + internal_done，且零 Sir 出口。"""
    calls = _sir_egress_recorders(monkeypatch)
    internal = tw.open_internal_ledger(str(env))
    sir = tw.open_ledger(str(env))
    ran = []

    def execute(task, prompt, job, decision):
        ran.append(task.task_id)
        return {"text": "内部产出：" + task.title}

    p = tw.TaskPool(str(env), internal, server=_NoServer(), executor=execute,
                    gate=_allow, resources=lambda: 3, poll_seconds=0.01,
                    audience="internal")
    tid = tw.submit_internal(str(env), "feature_guard", "fg:run", "修复开关")
    for _ in range(20):
        p.pump()
        if tid in p.children:
            p.children[tid].join(10)
            break
    row = internal.get(tid)
    assert row.state == "done"
    assert json.loads(row.result_json)["text"].startswith("内部产出")
    assert any(e.event == "internal_done" for e in internal.events(tid))
    assert sir.get(tid) is None                        # 双向隔离
    assert ran == [tid]
    _assert_no_egress(calls)
    assert _timeline_rows(env) == 0
    p.stop(2)


def test_internal_pool_no_sir_egress_on_done_or_fail_or_orphan(env, monkeypatch):
    """组 3：完成 / 失败 / 孤儿三条路径都不产生任何 Sir 出口。"""
    calls = _sir_egress_recorders(monkeypatch)
    internal = tw.open_internal_ledger(str(env))

    def execute_ok(task, prompt, job, decision):
        return {"text": "ok"}

    def execute_crash(task, prompt, job, decision):
        raise RuntimeError("worker exploded")

    p = tw.TaskPool(str(env), internal, server=_NoServer(), executor=execute_ok,
                    gate=_allow, resources=lambda: 3, poll_seconds=0.01,
                    audience="internal")
    t_done = tw.submit_internal(str(env), "spine", "spine:1", "规则")
    # 路径 3 孤儿：running + dispatched 残留，然后直接跑 recover_tasks
    t_orph = tw.submit_internal(str(env), "internal_hold", "ih:1", "内部")
    internal.start_attempt(t_orph, "a-orph")
    tw.recover_tasks(internal)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and internal.get(t_done).state != "done":
        p.pump()
        for thread in list(p.children.values()):
            thread.join(5)
    assert internal.get(t_done).state == "done"
    # 路径 2 失败：换崩溃执行器
    p.executor = execute_crash
    t_fail = tw.submit_internal(str(env), "feature_guard", "fg:2", "修")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        p.pump()
        for thread in list(p.children.values()):
            thread.join(10)
        if internal.get(t_fail).state in ("waiting_ceo", "waiting_sir", "failed", "cancelled"):
            break
        time.sleep(0.02)
    row_fail = internal.get(t_fail)
    # 内部失败终态首选 waiting_ceo；崩溃重试在退避窗口里时状态仍是 queued/running。
    # 状态断言按手册放宽到集合，**出口断言是硬的**（下面 _assert_no_egress）。
    assert row_fail.state in ("waiting_ceo", "waiting_sir", "queued", "running")
    assert "worker_crash" in str(row_fail.error or "") or float(row_fail.retry_after or 0) > 0
    assert internal.get(t_orph).state == "waiting_ceo"        # 孤儿转 waiting_ceo（S2.6）
    _assert_no_egress(calls)
    assert _timeline_rows(env) == 0
    p.stop(2)


def test_sir_pool_never_touches_internal_tasks(env, monkeypatch):
    """组 1（后半）：Sir 池不在内部账本里派单。"""
    internal = tw.open_internal_ledger(str(env))
    sir = tw.open_ledger(str(env))
    p_sir = tw.TaskPool(str(env), sir, server=_NoServer(), executor=_ok_executor,
                        gate=_allow, resources=lambda: 3, poll_seconds=0.01)
    tid = tw.submit_internal(str(env), "feature_guard", "fg:sir-pool", "内部")
    for _ in range(5):
        p_sir.pump()
    assert internal.get(tid).state == "queued"
    assert internal.attempts(tid) == []


def test_internal_pool_crash_does_not_stop_sir_pool(env, monkeypatch):
    """组 4：内部池 pump 每轮都炸，Sir 池照常派发执行。"""
    internal = tw.open_internal_ledger(str(env))
    sir = tw.open_ledger(str(env))
    sir_ran = []

    def sir_exec(task, prompt, job, decision):
        sir_ran.append(task.task_id)
        return {"text": "sir ok"}

    p_sir = tw.TaskPool(str(env), sir, server=_NoServer(), executor=sir_exec,
                        gate=_allow, resources=lambda: 3, poll_seconds=0.01)
    p_int = tw.TaskPool(str(env), internal, server=_NoServer(),
                        executor=lambda *a: (_ for _ in ()).throw(RuntimeError()),
                        gate=_allow, resources=lambda: 3, poll_seconds=0.01,
                        audience="internal")
    p_sir.start()
    p_int.start()

    def bad_pump():
        raise RuntimeError("internal pool exploded")

    monkeypatch.setattr(p_int, "pump", bad_pump)
    tw.submit(sir, "web:crash", "Sir 的活", "web")
    deadline = time.monotonic() + 15
    while not sir_ran and time.monotonic() < deadline:
        time.sleep(0.05)
    p_sir.stop(2)
    p_int.stop(2)
    assert sir_ran
    assert p_sir.thread is None or not p_sir.thread.is_alive()


def test_internal_pool_thread_survives_pump_exception(env, monkeypatch):
    """组 4（后半）：pump 持续异常也不会弄死内部池线程（_loop 的兜底）。"""
    p_int = tw.TaskPool(str(env), tw.open_internal_ledger(str(env)), server=_NoServer(),
                        executor=_ok_executor, gate=_allow, resources=lambda: 3,
                        poll_seconds=0.01, audience="internal")

    def bad_pump():
        raise RuntimeError("boom")

    monkeypatch.setattr(p_int, "pump", bad_pump)
    p_int.start()
    time.sleep(0.1)
    try:
        assert p_int.thread is not None and p_int.thread.is_alive()
    finally:
        p_int.stop(2)


def test_company_step_end_to_end_internal_pool(env, monkeypatch):
    """组 5：公司子步骤端到端——内部账本 + 内部池执行，结果回 runner，零 Sir 出口。"""
    calls = _sir_egress_recorders(monkeypatch)
    import company_runner as cr

    internal = tw.open_internal_ledger(str(env))

    def step_exec(task, prompt, job, decision):
        return {"text": "步骤产出：核对完成"}

    p_int = tw.TaskPool(str(env), internal, server=_NoServer(), executor=step_exec,
                        gate=_allow, resources=lambda: 3, poll_seconds=0.01,
                        audience="internal")
    p_int.start()
    try:
        runner = cr.make_task_worker_runner(str(env), poll_seconds=0.02, timeout=30,
                                            ledger=internal)
        out = runner({"role": "执行部", "goal": "核对日期", "model_id": "m"},
                     {"task_id": "c-e2e", "index": 0, "round": 1,
                      "request": "整理公告", "channel": "web", "read_only": True})
        assert "步骤产出" in out["output"]
        step_task = out["step_task_id"]
        row = internal.get(step_task)
        assert row.origin_channel == "internal:company"
        assert row.state == "done"
        # 子步骤收尾走 company_step 分支：无 internal_done（公司子步骤不打）
        assert not any(e.event == "internal_done" for e in internal.events(step_task))
        _assert_no_egress(calls)
        assert _timeline_rows(env) == 0
    finally:
        p_int.stop(2)
