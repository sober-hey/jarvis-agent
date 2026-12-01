"""P1 内部账本（internal-ledger.db）的契约测试。

覆盖 internal-split 三档（off / shadow / on）：内部单只写 ``internal-ledger.db``、
Sir 单只写 ``task-ledger.db``；shadow 双写但镜像不派发；公司子步骤新旧两种形态的
``company_delivery_kind`` 三态；``internal_hold`` 双账本扫描。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

import mode_flags
import task_workers as tw


def _load_local(name: str):
    """按文件路径加载本检出的 packaging/<name>.py，绕开 sys.path / sys.modules 污染。

    全量同会话里，``test_golive_r16`` 会 in-process exec 生产树的
    ``bin/redteam-review.py``；该脚本把自己的 ``PACKAGING``（本机是
    ``<BASE>/work/mac-local/packaging``）插到 ``sys.path`` 最前并且不弹出。
    此后任何还没进 ``sys.modules`` 的 ``import spine_*`` 都会命中生产旧版模块，
    使本文件的断言读到旧行为。这里显式按本树文件加载，断言含义不变。
    """

    module_name = f"_internal_ledger_test_{name}"
    cached = sys.modules.get(module_name)
    if cached is not None:
        return cached
    path = Path(__file__).with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    # dataclasses 需要按 __module__ 能找回模块，先登记再 exec。
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def env(tmp_path, monkeypatch):
    # 全量同会话里，别的测试会把生产树的 <BASE>/work/mac-local/packaging 永久插到
    # sys.path 最前（test_golive_r16 in-process exec 生产 bin/redteam-review.py，
    # 该脚本把 PACKAGING 插进 sys.path 且不弹出）。本文件测试体里还会在函数内
    # import feature_guard / internal_hold / internal_intake 等兄弟模块；若它们
    # 尚未进 sys.modules，就会命中生产旧版。把本检出的 packaging 顶回最前，
    # 让这些 import 一律解析到本树（断言含义不变；退出时自动还原）。
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent))
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("JARVIS_TASK_LEDGER_DB", str(tmp_path / "task-ledger.db"))
    monkeypatch.setenv("JARVIS_INTERNAL_LEDGER_DB", str(tmp_path / "internal-ledger.db"))
    monkeypatch.delenv("JARVIS_INTERNAL_SPLIT_MODE", raising=False)
    mode_flags._OVERRIDES_CACHE.clear()
    return tmp_path


class _Allowed:
    day = "2026-10-29"

    def allows(self, purpose, priority="normal"):
        return True


# --------------------------------------------------------------- S1.1 split_mode


def test_split_mode_reads_switch_and_defaults_on(env, monkeypatch):
    # P2 S2.7 起默认档位是 on（已申报的语义变化）；off 是刹车
    assert tw.split_mode() == "on"
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "off")
    assert tw.split_mode() == "off"
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "shadow")
    assert tw.split_mode() == "shadow"
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "on")
    assert tw.split_mode() == "on"
    # 非法值按刹车处理，绝不抛
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "bogus")
    assert tw.split_mode() == "off"


# ------------------------------------------------------- S1.2 open_internal_ledger


def test_open_internal_ledger_uses_own_file(env):
    led = tw.open_internal_ledger(str(env))
    assert led.path.name == "internal-ledger.db"
    with led.connection() as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE name='tasks'").fetchone() is not None
    assert led.path.exists()


def test_open_internal_ledger_readonly_requires_file(env):
    assert not (env / "internal-ledger.db").exists()
    with pytest.raises(FileNotFoundError):
        tw.open_internal_ledger(str(env), readonly=True)
    led = tw.open_internal_ledger(str(env))
    tid = led.create_task("i:1", "内部活儿", "internal:spine")
    ro = tw.open_internal_ledger(str(env), readonly=True)
    assert ro.readonly is True
    assert ro.get(tid) is not None


# ------------------------------------------------------------ S1.3 submit_internal


def test_submit_internal_off_writes_only_task_ledger(env, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "off")
    tid = tw.submit_internal(str(env), "feature_guard", "fg:1", "修复")
    old = tw.open_ledger(str(env))
    assert old.get(tid).origin_channel == "internal:feature_guard"
    assert not (env / "internal-ledger.db").exists()


def test_submit_internal_on_writes_only_internal_ledger(env, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "on")
    tid = tw.submit_internal(str(env), "feature_guard", "fg:1", "修复")
    row = tw.open_internal_ledger(str(env)).get(tid)
    assert row.origin_channel == "internal:feature_guard"
    assert row.lane == "background"
    assert row.state == "queued"
    assert int(row.dispatch_ready) == 1
    assert not (env / "task-ledger.db").exists()


def test_submit_internal_shadow_dual_writes_but_mirror_not_dispatched(env, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "shadow")
    monkeypatch.setenv("JARVIS_TASK_WORKERS", "1")
    tid = tw.submit_internal(str(env), "spine", "spine:7", "跑规则")
    old = tw.open_ledger(str(env))
    assert old.get(tid) is not None
    internal = tw.open_internal_ledger(str(env))
    with internal.connection() as db:
        rows = db.execute("SELECT * FROM tasks WHERE lane='background'").fetchall()
    assert len(rows) == 1
    mirror = rows[0]
    assert mirror["task_id"] != tid
    assert int(mirror["dispatch_ready"]) == 0
    # 语义变化（REVIEW_11 P1）：镜像建成即终态 cancelled + error='shadow_mirror'，
    # 不再以 queued 挂着（否则 recover_tasks 切 on 后会重派、且污染去重/兼并）。
    assert mirror["state"] == "cancelled"
    assert mirror["error"] == "shadow_mirror"
    assert json.loads(mirror["delivery_json"])["mirror_of"] == tid
    # 真正的「不派发」：池跑一轮也不会给它建 attempt
    pool = tw.TaskPool(str(env), internal, executor=lambda *a, **k: {"text": "never"},
                       resources=lambda: 3, gate=_Allowed(), poll_seconds=0.01)
    pool.pump()
    assert internal.get(mirror["task_id"]).state == "cancelled"
    assert internal.attempts(mirror["task_id"]) == []


def test_internal_task_never_in_task_ledger_and_sir_task_never_in_internal(env, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "on")
    tid_i = tw.submit_internal(str(env), "feature_guard", "fg:2", "内部")
    tid_s = tw.submit(tw.open_ledger(str(env)), "web:req-1", "Sir 的活", "web")
    assert tw.open_ledger(str(env)).get(tid_i) is None
    assert tw.open_internal_ledger(str(env)).get(tid_s) is None


# ------------------------------------------------- S1.4 feature_guard 修复单


def test_feature_guard_fix_task_goes_internal_when_on(env, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "on")
    import feature_guard as fg

    tid = fg._register_fix_task(str(env), "JARVIS_COORD_MODE", {"reason": "r", "fix_task": "f"})
    assert tid
    row = tw.open_internal_ledger(str(env)).get(tid)
    assert row.origin_channel == "internal:feature_guard"
    assert json.loads(row.delivery_json)["flag"] == "JARVIS_COORD_MODE"
    # E-2：修复单建单即 waiting_ceo，dispatch_ready=0（不许被直接派发花钱）
    assert row.state == "waiting_ceo"
    assert int(row.dispatch_ready) == 0
    assert not (env / "task-ledger.db").exists()


def test_feature_guard_fix_task_off_keeps_old_ledger(env, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "off")
    import feature_guard as fg

    tid = fg._register_fix_task(str(env), "x", {"reason": "r", "fix_task": "f"})
    assert tid
    row = tw.open_ledger(str(env)).get(tid)
    assert row is not None
    assert row.state == "waiting_ceo"
    assert not (env / "internal-ledger.db").exists()


# ---------------------------------------------------- S1.5 spine 规则任务


def test_spine_task_backend_uses_internal_ledger_on(env, monkeypatch):
    from types import SimpleNamespace

    TaskPoolBackend = _load_local("spine_task_backend").TaskPoolBackend

    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "on")
    b = TaskPoolBackend(root=env)
    tid = b.enqueue({"id": 7}, SimpleNamespace(name="watch-repo", prompt="检查"))
    row = tw.open_internal_ledger(str(env)).get(tid)
    assert row.origin_channel == "internal:spine"
    assert json.loads(row.delivery_json)["spine_run"] == 7
    assert not (env / "task-ledger.db").exists()
    assert b.poll(tid).state in {"queued", "running", "waiting_input", "done", "failed",
                                 "cancelled", "unknown"}


def test_spine_task_backend_off_writes_old_ledger(env, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "off")
    from types import SimpleNamespace

    TaskPoolBackend = _load_local("spine_task_backend").TaskPoolBackend

    b = TaskPoolBackend(root=env)
    tid = b.enqueue({"id": 8}, SimpleNamespace(name="watch-repo", prompt="检查"))
    row = tw.open_ledger(str(env)).get(tid)
    assert row.origin_channel == "internal:spine"
    assert not (env / "internal-ledger.db").exists()
    assert b.poll(tid).state == "queued"


# ------------------------------------- S1.6 spine 公司单 source_channel


def _fake_service(root):
    import threading

    import company_ledger as cl

    class S:
        pass

    s = S()
    s.ledger = cl.CompanyLedger(root / "company.db")
    s._lock = threading.Lock()
    s.requests, s.routes = {}, {}
    s.owner, s.root = "test-owner", root
    s.process = lambda tid: None
    s.start = lambda: None
    return s


def test_spine_company_backend_source_channel_internal_spine(env):
    from types import SimpleNamespace

    CompanyBackend = _load_local("spine_company_backend").CompanyBackend

    b = CompanyBackend(_fake_service(env))
    bid = b.enqueue({"id": 3}, SimpleNamespace(name="r", prompt="p"))
    with b.ledger.connection() as db:
        row = db.execute("SELECT source_channel FROM tasks WHERE id=?", (bid,)).fetchone()
    assert row[0] == "internal:spine"


# ---------------------------------- S1.7 公司子步骤：三态表 / 内部账本 / 无出口


def _row(channel, *, step=None, origin=None, meta=None):
    from types import SimpleNamespace

    payload = dict(meta or {})
    if step is not None:
        payload["company_step"] = step
    return SimpleNamespace(task_id="t-deadbeef0001", revision=1, state="running",
                           origin_channel=channel, origin_ref=origin,
                           delivery_json=json.dumps(payload))


def _step(task_id="c1", index=0, round_=1, channel="web"):
    return {"task_id": task_id, "index": index, "round": round_,
            "role": "执行部", "model_id": "m", "side_effect": False,
            "origin_channel": channel}


def test_company_delivery_kind_three_states_table():
    # 1. 普通 Sir 任务
    assert tw.company_delivery_kind(_row("web", origin="web:abc")) == "external"
    # 2. 内部单（非公司步骤，如 feature_guard）
    assert tw.company_delivery_kind(_row("internal:feature_guard", origin="fg:1")) == "external"
    # 3. 旧形态-合法（任务渠道 = Sir 渠道）
    assert tw.company_delivery_kind(
        _row("web", step=_step(), origin="company:c1:r1:s0")) == "valid"
    # 4. 旧形态-渠道不一致
    assert tw.company_delivery_kind(
        _row("email", step=_step(channel="web"), origin="company:c1:r1:s0")) == "invalid"
    # 5. 旧形态-标记不是 dict
    assert tw.company_delivery_kind(
        _row("web", meta={"company_step": "boom"}, origin="company:c1:r1:s0")) == "invalid"
    # 6. 新形态-合法（Sir 渠道只作审计）
    assert tw.company_delivery_kind(
        _row("internal:company", step=_step(channel="email"), origin="company:c1:r1:s0")) == "valid"
    # 7. 新形态-Sir 渠道非法
    assert tw.company_delivery_kind(
        _row("internal:company", step=_step(channel="system"),
             origin="company:c1:r1:s0")) == "invalid"
    # 8. 新形态-缺 company_step（fail-closed）
    assert tw.company_delivery_kind(
        _row("internal:company", origin="company:c1:r1:s0")) == "invalid"
    # 9. 任意-bind 对不上
    assert tw.company_delivery_kind(
        _row("internal:company", step=_step(index=1), origin="company:c1:r1:s0")) == "invalid"


def test_submit_company_step_on_writes_internal_company(env, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "on")
    internal = tw.open_internal_ledger(str(env))
    tid = tw.submit_company_step(internal, "company:c1:r1:s0", "brief", task_id="c1", index=0,
                                 round_=1, step={"role": "执行部", "model_id": "m"},
                                 origin_channel="email", read_only=True, internal_step=True)
    row = internal.get(tid)
    assert row.origin_channel == "internal:company"
    assert json.loads(row.delivery_json)["company_step"]["origin_channel"] == "email"
    assert tw.company_delivery_kind(row) == "valid"
    assert not (env / "task-ledger.db").exists()


def test_submit_company_step_off_keeps_sir_channel(env):
    old = tw.open_ledger(str(env))
    tid = tw.submit_company_step(old, "company:c1:r1:s0", "b", task_id="c1", index=0,
                                 round_=1, step={"role": "x"}, origin_channel="email",
                                 read_only=False, internal_step=False)
    row = old.get(tid)
    assert row.origin_channel == "email"
    assert tw.company_delivery_kind(row) == "valid"      # 旧规则：两者必须相等


def test_deliver_company_step_valid_returns_company_step_no_egress(env, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "on")
    monkeypatch.setenv("JARVIS_TASK_REPLY", "on")
    internal = tw.open_internal_ledger(str(env))
    tid = tw.submit_company_step(internal, "company:c1:r1:s0", "brief", task_id="c1", index=0,
                                 round_=1, step={"role": "执行部"}, origin_channel="web",
                                 read_only=True, internal_step=True)
    task = internal.get(tid)
    assert tw.deliver(internal, str(env), task, "a" * 32, {"text": "ok"}) == "company_step"
    # 不写 Sir 时间线、不 reserve 任何 web_post 副作用
    assert not (env / "engine-home/state.db").exists()
    with internal.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM task_effects").fetchone()[0] == 0


def test_reserve_effect_skips_company_step(env, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "on")
    internal = tw.open_internal_ledger(str(env))
    tid = tw.submit_company_step(internal, "company:c1:r1:s0", "brief", task_id="c1", index=0,
                                 round_=1, step={"role": "执行部"}, origin_channel="web",
                                 read_only=True, internal_step=True)
    task = internal.get(tid)
    assert tw.reserve_effect(internal, task, "a" * 32, "web_post") is None


def test_invalid_company_step_is_quarantined(env, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "on")
    internal = tw.open_internal_ledger(str(env))
    # origin_ref 绑不上（s9 vs index 0）→ invalid
    tid = tw.submit_company_step(internal, "company:c1:r1:s9", "brief", task_id="c1", index=0,
                                 round_=1, step={"role": "执行部"}, origin_channel="web",
                                 read_only=True, internal_step=True)
    task = internal.get(tid)
    assert tw.company_delivery_kind(task) == "invalid"
    assert tw.deliver(internal, str(env), task, "b" * 32, {"text": "x"}) == "blocked"
    assert internal.get(tid).state == "waiting_ceo"


def test_make_task_worker_runner_uses_internal_ledger_when_on(env, monkeypatch):
    """make_task_worker_runner 在 on 档把子步骤写进内部账本（负控 c 的靶子）。"""
    import company_runner as cr

    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "on")
    monkeypatch.setenv("JARVIS_TASK_WORKERS", "1")
    monkeypatch.setenv("JARVIS_TURN_JUDGE", "on")
    runner = cr.make_task_worker_runner(str(env), poll_seconds=0.01, timeout=0.05)
    with pytest.raises(cr.StepFailed):
        runner({"role": "执行部", "model_id": "m", "read_only": True},
               {"task_id": "c1", "index": 0, "round": 1, "channel": "web", "read_only": True})
    internal = tw.open_internal_ledger(str(env))
    with internal.connection() as db:
        rows = db.execute("SELECT origin_channel, delivery_json FROM tasks "
                          "WHERE lane='background'").fetchall()
    assert len(rows) == 1
    assert rows[0]["origin_channel"] == "internal:company"
    assert json.loads(rows[0]["delivery_json"])["company_step"]["origin_channel"] == "web"
    assert not (env / "task-ledger.db").exists()


# ------------------------------- S1.8 internal_hold 双账本扫描


def _hold_row(ledger, msg_id, text="内部事务"):
    tid = ledger.create_task(msg_id, text, "internal:feature_guard", lane="background")
    with ledger.transaction() as db:
        db.execute("UPDATE tasks SET state='waiting_ceo' WHERE task_id=?", (tid,))
    return tid


def test_internal_hold_scans_both_ledgers(env):
    import internal_hold

    internal = tw.open_internal_ledger(str(env))
    old = tw.open_ledger(str(env))
    tid_i = _hold_row(internal, "fg:i1")
    tid_s = _hold_row(old, "fg:s1")
    calls = []

    def judge(kind, prompt, payload, **kwargs):
        calls.append(payload["task_id"])
        return {"decision": "cancel", "reason": "x"}

    stats = internal_hold.review(root=str(env), judge=judge)
    assert stats["reviewed"] >= 2
    assert internal.get(tid_i).state == "cancelled"
    assert old.get(tid_s).state == "cancelled"
    assert len(calls) == 2


def test_internal_hold_single_ledger_param_unchanged(env):
    import internal_hold

    internal = tw.open_internal_ledger(str(env))
    old = tw.open_ledger(str(env))
    tid_i = _hold_row(internal, "fg:i2")
    tid_s = _hold_row(old, "fg:s2")

    stats = internal_hold.review(root=str(env), ledger=internal,
                                 judge=lambda *a, **k: {"decision": "cancel", "reason": "x"})
    assert stats["cancel"] == 1
    assert internal.get(tid_i).state == "cancelled"
    assert old.get(tid_s).state == "waiting_ceo"


# ------------------------- S1.10 internal_intake（E-3）走内部账本


def test_internal_intake_creates_task_in_internal_ledger_when_on(env, monkeypatch):
    import internal_intake

    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "on")
    monkeypatch.setenv("JARVIS_TASK_WORKERS", "1")
    monkeypatch.setenv("JARVIS_TURN_JUDGE", "on")
    out = internal_intake.route({"reason": "磁盘查询卡在复核通道"},
                                root=str(env), source="mind")
    assert out["task"]
    row = tw.open_internal_ledger(str(env)).get(out["task"])
    assert row is not None
    assert row.origin_channel == "internal:mind"
    assert row.state == "waiting_ceo"
    assert int(row.dispatch_ready) == 0
    assert not (env / "task-ledger.db").exists()


def test_internal_intake_off_keeps_old_ledger(env, monkeypatch):
    import internal_intake

    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "off")
    monkeypatch.setenv("JARVIS_TASK_WORKERS", "1")
    monkeypatch.setenv("JARVIS_TURN_JUDGE", "on")
    out = internal_intake.route({"reason": "磁盘查询卡在复核通道"},
                                root=str(env), source="mind")
    assert out["task"]
    assert tw.open_ledger(str(env)).get(out["task"]) is not None
    assert not (env / "internal-ledger.db").exists()


# -------------------------------------------- S1.9 三档总闸断言组


def test_split_mode_matrix_off_shadow_on(env, monkeypatch):
    """总闸三档的核心不变式（一屏可核对）：

    off   → 内部单只进 task-ledger.db，不建内部库；
    shadow→ 双写，镜像 dispatch_ready=0（旧账本那单照常可执行）；
    on    → 内部单只进 internal-ledger.db，Sir 单只进 task-ledger.db。
    """
    # off（P2 S2.7 起默认是 on，所以这里显式设 off）
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "off")
    tid_off = tw.submit_internal(str(env), "spine", "spine:off:1", "跑规则")
    assert tw.open_ledger(str(env)).get(tid_off) is not None
    assert not (env / "internal-ledger.db").exists()

    # shadow
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "shadow")
    tid_shadow = tw.submit_internal(str(env), "spine", "spine:shadow:1", "跑规则")
    assert tw.open_ledger(str(env)).get(tid_shadow) is not None
    with tw.open_internal_ledger(str(env)).connection() as db:
        mirror = db.execute("SELECT * FROM tasks WHERE lane='background'").fetchall()
    assert len(mirror) == 1
    assert int(mirror[0]["dispatch_ready"]) == 0
    assert json.loads(mirror[0]["delivery_json"])["mirror_of"] == tid_shadow

    # on
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "on")
    tid_on = tw.submit_internal(str(env), "spine", "spine:on:1", "跑规则")
    internal = tw.open_internal_ledger(str(env))
    assert internal.get(tid_on) is not None
    assert tw.open_ledger(str(env)).get(tid_on) is None
