"""P5 整体验收：一条内部单端到端零 Sir 出口、spend 必须 immediate 到 Sir、
Sir 单行为不变、总闸 off 回到旧路径。"""
from __future__ import annotations

import json
import sqlite3
import types
from types import SimpleNamespace

import pytest

import channel_policy
import internal_bus  # noqa: F401 - 契约存在性
import internal_hold
import mode_flags
import outreach
import task_api
import task_workers as tw
import presenter

SIR_ENV = {"JARVIS_SIR_EMAIL": "sir@example.invalid"}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("JARVIS_TASK_LEDGER_DB", str(tmp_path / "task-ledger.db"))
    monkeypatch.setenv("JARVIS_INTERNAL_LEDGER_DB", str(tmp_path / "internal-ledger.db"))
    monkeypatch.setenv("JARVIS_INTERNAL_BUS_DB", str(tmp_path / "internal-bus.db"))
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "on")
    monkeypatch.setenv("JARVIS_TASK_WORKERS", "2")
    monkeypatch.setenv("JARVIS_TURN_JUDGE", "on")
    monkeypatch.setenv("JARVIS_TASK_REPLY", "on")
    monkeypatch.setenv("JARVIS_DELEGATION_MODE", "off")
    mode_flags._OVERRIDES_CACHE.clear()
    (tmp_path / "engine-home").mkdir(mode=0o700)
    with sqlite3.connect(tmp_path / "engine-home/state.db") as db:
        db.executescript(
            "CREATE TABLE sessions(id TEXT PRIMARY KEY,source TEXT,started_at REAL,"
            "message_count INTEGER DEFAULT 0);"
            "CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,content TEXT,"
            "timestamp REAL,display_metadata TEXT);"
        )
    return tmp_path


class SirExitSpy:
    def __init__(self):
        self.calls = []

    def note(self, name, *a, **k):
        self.calls.append(name)
        return None


def _patch_all(monkeypatch, leaf: str, attr: str, value) -> int:
    """把 sys.modules 里所有名为 <x> 或 <pkg>.<x> 的模块副本的 attr 一起换掉。

    packaging/ 既是顶层模块目录又是 python 包（有 __init__.py），所以同一次 pytest 会话里
    可能同时存在 `outreach` 与 `packaging.outreach` 两个模块对象；只 patch 一个会让
    「内部单零 Sir 出口」的断言在跨文件同跑时失明（实测）。返回命中的模块数。
    """
    import sys
    hits = 0
    for name, mod in list(sys.modules.items()):
        if mod is None or not (name == leaf or name.endswith("." + leaf)):
            continue
        try:
            monkeypatch.setattr(mod, attr, value)
            hits += 1
        except Exception:  # noqa: BLE001 - 某些影子模块不允许 setattr，跳过
            continue
    return hits


@pytest.fixture()
def spy(monkeypatch):
    s = SirExitSpy()

    class _FakeOutreach:
        """整类替换：只看「有没有人调 Sir 出口」，不依赖 Outreach 的真实建库/适配器。"""

        def __init__(self, *a, **k):
            pass

        def enqueue_intent(self, intent, **k):
            return s.note("enqueue_intent", intent)

        def enqueue(self, *a, **k):
            return s.note("enqueue")

        def dispatch_due(self, *a, **k):
            return s.note("dispatch_due")

        def withdraw_intent(self, *a, **k):
            return s.note("withdraw_intent")

        db_path = None

    _patch_all(monkeypatch, "outreach", "Outreach", _FakeOutreach)
    _patch_all(monkeypatch, "task_workers", "append_timeline",
               lambda *a, **k: s.note("append_timeline"))
    _patch_all(monkeypatch, "task_workers", "queue_waiting_notice",
               lambda *a, **k: s.note("queue_waiting_notice"))
    _patch_all(monkeypatch, "task_api", "write_outbox_draft",
               lambda *a, **k: s.note("write_outbox_draft"))
    _patch_all(monkeypatch, "task_api", "queue_sir_confirmation_mail",
               lambda *a, **k: s.note("queue_sir_confirmation_mail"))
    _patch_all(monkeypatch, "daemon_wiring", "Wiring", _FakeSpyWiringFactory(s))
    return s


class _FakeSpyWiringFactory:
    """publish_deliveries 的可替换外壳（第七类出口）。"""

    def __init__(self, spy):
        self._spy = spy

    def __call__(self, *a, **k):
        class _W:
            def publish_deliveries(self_inner):
                return self._spy.note("publish_deliveries")

        return _W()


def db_rows(path, table):
    from pathlib import Path
    path = Path(path)
    if not path.exists():
        return 0
    with sqlite3.connect(path) as db:
        try:
            return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        except sqlite3.Error:
            return 0


def bus_topics(path):
    from pathlib import Path
    path = Path(path)
    if not path.exists():
        return []
    with sqlite3.connect(path) as db:
        try:
            return db.execute("SELECT topic, task_id FROM bus_messages").fetchall()
        except sqlite3.Error:
            return []


def mkpool(root, ledger, execute, *, audience=None):
    kwargs = {}
    if audience is not None:
        kwargs["audience"] = audience
    return tw.TaskPool(
        root, ledger, executor=execute,
        gate=lambda _: types.SimpleNamespace(allows=lambda *a: True),
        resources=lambda: 2, poll_seconds=0.01, **kwargs)


def run_pool(pool):
    pool.pump()
    for th in list(pool.children.values()):
        th.join(10)
        assert not th.is_alive()


def test_internal_task_end_to_end_zero_sir_egress(env, spy, monkeypatch):
    monkeypatch.setattr(tw, "MAX_WORKER_CRASH_RETRIES", 0)
    old_tasks0 = db_rows(env / "task-ledger.db", "tasks")
    msgs0 = db_rows(env / "engine-home/state.db", "messages")

    internal = tw.open_internal_ledger(str(env))
    tid = tw.submit(internal, "acc:1", "内部巡检修复",
                    channel_policy.internal_channel("feature_guard"))

    # 1) 第一次执行崩溃 → 内部单停 waiting_ceo（不是 waiting_sir）
    def crash(*a, **k):
        raise RuntimeError("crash")

    run_pool(mkpool(env, internal, crash, audience="internal"))
    assert internal.get(tid).state == "waiting_ceo"
    assert any(e.event == "internal_hold" for e in internal.events(tid))

    # 2) CEO 判 retry → 回 queued（internal_hold 只扫内部账本时显式传 ledger）
    monkeypatch.setattr(tw, "MAX_WORKER_CRASH_RETRIES", 2)
    internal_hold.review(str(env), ledger=internal,
                         judge=lambda *a, **k: {"decision": "retry", "reason": "再试一次"})
    assert internal.get(tid).state == "queued"

    # 3) 第二次执行成功
    run_pool(mkpool(env, internal, lambda *a, **k: {"text": "修好了"}, audience="internal"))
    assert internal.get(tid).state == "done"

    # 4) 总线有 internal.task.done
    assert any(t == "internal.task.done" and i == tid
               for t, i in bus_topics(env / "internal-bus.db"))

    # 5) 全程零 Sir 出口
    assert spy.calls == []

    # 6) Sir 账本 / 时间线零新增
    assert db_rows(env / "task-ledger.db", "tasks") == old_tasks0
    assert db_rows(env / "engine-home/state.db", "messages") == msgs0
    outbox = env / "outbox"
    assert not outbox.exists() or list(outbox.rglob("*.eml")) == []


def test_spend_escalation_immediate_to_sir(env, spy):
    """三类须 Sir 亲批：spend 一定 immediate，且只经呈现层投递一次。"""
    print("DEBUG Outreach ->", outreach.Outreach)
    verdict = presenter.notify_sir(str(env), kind="spend", text="追加买卡",
                                   source="feature_guard", category="spend", severity="high")
    print("DEBUG verdict", verdict, "calls", spy.calls)
    assert verdict == "immediate"
    assert spy.calls.count("enqueue_intent") == 1     # 恰好一次即时到 Sir
    assert spy.calls.count("append_timeline") == 1    # 镜像 Sir 时间线
    assert db_rows(env / "task-ledger.db", "tasks") == 0    # 不建 Sir 单
    record = json.loads(
        (env / "state/escalation/immediate.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert record["category"] == "spend"


def test_sir_task_unchanged_delivers_to_timeline(env):
    old = tw.open_ledger(str(env))
    tid = tw.submit(old, "sir:acc:1", "整理清单", "web")
    run_pool(mkpool(env, old, lambda *a, **k: {"text": "清单在附件"}))
    assert old.get(tid).state == "done"
    assert db_rows(env / "engine-home/state.db", "messages") >= 1
    assert db_rows(env / "internal-ledger.db", "tasks") == 0


def test_switch_off_restores_legacy(env, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "off")
    mode_flags._OVERRIDES_CACHE.clear()
    assert mode_flags.mode("JARVIS_INTERNAL_SPLIT_MODE") == "off"
    import spine_task_backend
    backend = spine_task_backend.TaskPoolBackend(root=env)
    backend.enqueue({"id": 1}, SimpleNamespace(name="watch-repo", prompt="做点事"))
    assert db_rows(env / "task-ledger.db", "tasks") >= 1     # 旧路径：写 Sir 账本
    assert db_rows(env / "internal-ledger.db", "tasks") == 0  # 内部账本不产生行


# ---- 复审 L8-2：off 档不该因为一次巡检/迁移新建空的 internal-ledger.db ----


def test_off_mode_review_does_not_create_internal_ledger(env, monkeypatch):
    """off 档空 root 跑 internal_hold.review：不许顺带建出空的 internal-ledger.db。

    负控：去掉 ``internal_hold._should_scan_internal`` 判断（无条件扫内部账本）→ 本用例变红。
    """
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "off")
    mode_flags._OVERRIDES_CACHE.clear()
    assert not (env / "internal-ledger.db").exists()

    def judge(*a, **k):
        raise AssertionError("off 档空 root 没有内部单可问 CEO")

    stats = internal_hold.review(str(env), judge=judge)
    assert stats["reviewed"] == 0
    assert not (env / "internal-ledger.db").exists(), "off 档不该新建内部账本"


def test_off_mode_migrate_existing_does_not_create_internal_ledger(env, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "off")
    mode_flags._OVERRIDES_CACHE.clear()
    assert not (env / "internal-ledger.db").exists()
    stats = internal_hold.migrate_existing(str(env))
    assert stats["migrated"] == 0
    assert not (env / "internal-ledger.db").exists(), "off 档迁移不该新建内部账本"


def test_off_mode_still_reviews_existing_internal_ledger(env, monkeypatch):
    """回滚 off 后：已存在的内部账本仍要扫，存量内部单不能被漏掉。

    这是 ``_should_scan_internal`` 的另一半语义（存在就不跳过），与负控互补。
    """
    ledger = tw.open_internal_ledger(str(env))
    tid = ledger.create_task(
        "fg:off:1", "修复 X", channel_policy.internal_channel("feature_guard"),
        lane="background", metadata={"feature_guard": True, "flag": "JARVIS_OFF_MODE_FLAG"},
        ready=False, initial_state="waiting_ceo")
    assert (env / "internal-ledger.db").exists()

    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "off")
    mode_flags._OVERRIDES_CACHE.clear()
    asked = []

    def judge(task, system, payload, **k):
        asked.append(payload["task_id"])
        return {"decision": "done", "reason": "已处理"}

    stats = internal_hold.review(str(env), judge=judge)
    assert asked == [tid], "off 档下已存在的内部账本仍要被 CEO 处理"
    assert stats["done"] == 1
    assert ledger.get(tid).state == "done"
