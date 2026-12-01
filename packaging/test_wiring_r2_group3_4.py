"""P4 第 3/4 组端到端接线测试（r2w-c）。

覆盖验收报告第 4 节第 3 组（结果未知与验收）与第 4 组（优先级与冲突）：

* 第 3 组 e2e：从 ``task_workers.deliver`` 进，造一个必然 ``unknown`` 的发送失败，
  断言 ``acceptance.db``（acceptance_ledger 建库）与 ``coord.db``（coord_ledger 建库）
  里各自查得到新增行。
* 第 4 组 e2e：从 ``task_workers.pump`` 进，造两个优先级不同的可派任务，断言先取
  高优先级那个（executor 记录顺序），并在 ``coord.db`` 里查得到优先级事件行。

全部测试都在 ``JARVIS_COORD_MODE=on`` 下断言；另有 off 时行为不变的对照断言。
"""

from __future__ import annotations

import sqlite3
import threading
import time

import pytest


class Allowed:
    """最小成本闸门替身：恒放行，带 ``day`` 供预算路径使用。"""

    day = "2026-12-01"

    def allows(self, purpose, priority="normal"):
        return True


def _engine_home(root):
    """最小 chat_entry 所需的 engine-home/state.db（snapshot 会读它）。"""
    (root / "engine-home").mkdir(mode=0o700, exist_ok=True)
    with sqlite3.connect(root / "engine-home/state.db") as db:
        db.executescript(
            "CREATE TABLE sessions(id TEXT PRIMARY KEY,source TEXT,started_at REAL,"
            "message_count INTEGER DEFAULT 0);"
            "CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,"
            "content TEXT,timestamp REAL,display_metadata TEXT);")


def _env(tmp_path, monkeypatch, *, coord="on"):
    monkeypatch.setenv("JARVIS_COORD_MODE", coord)
    monkeypatch.setenv("JARVIS_TASK_REPLY", "on")
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("JARVIS_TASK_LEDGER_DB", str(tmp_path / "task-ledger.db"))
    monkeypatch.setenv("JARVIS_MEDIA_MODE", "off")
    monkeypatch.setenv("JARVIS_DELEGATION_MODE", "off")


def _acceptance_rows(root):
    path = root / "state" / "coord" / "acceptance.db"
    assert path.is_file(), "acceptance.db 未建"
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute("SELECT * FROM acceptance")]


def _reconcile_rows(root):
    path = root / "state" / "coord" / "coord.db"
    assert path.is_file(), "coord.db 未建"
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute("SELECT * FROM reconcile_queue")]


# --------------------------------------------------------------------------- #
# 第 3 组 e2e：deliver 未知 → acceptance.db + coord.db 落行
# --------------------------------------------------------------------------- #

def test_group3_deliver_unknown_writes_acceptance_and_reconcile(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch, coord="on")
    import task_workers as tw
    from task_ledger import TaskLedger

    ledger = TaskLedger(tmp_path / "task-ledger.db")
    tid = tw.submit(ledger, "unknown-send", "写点什么", "web")
    aid = "attempt-g3"
    ledger.start_attempt(tid, aid)
    ledger.finish_attempt(aid, "completed", text="result")
    task = ledger.get(tid)
    result = {"text": "result", "attempt_id": aid, "revision": task.revision, "files": []}

    def boom(*args, **kwargs):
        raise TimeoutError("committed but reply lost")

    # web 通道写时间线时抛错：发送结果未知（可能已提交）。
    monkeypatch.setattr(tw, "append_timeline", boom)

    assert tw.deliver(ledger, tmp_path, task, aid, result) == "unknown"

    acc = _acceptance_rows(tmp_path)
    assert any(r["ref_kind"] == "task" and r["ref_id"] == tid and r["verdict"] == "pending"
               for r in acc), acc
    rec = _reconcile_rows(tmp_path)
    assert any(r["ref_kind"] == "task_attempt" and r["ref_id"] == f"{tid}:{aid}"
               and r["state"] == "pending" for r in rec), rec


def test_group3_deliver_off_writes_nothing(tmp_path, monkeypatch):
    """off 时行为不变：不建库、不写行。"""
    _env(tmp_path, monkeypatch, coord="off")
    import task_workers as tw
    from task_ledger import TaskLedger

    ledger = TaskLedger(tmp_path / "task-ledger.db")
    tid = tw.submit(ledger, "unknown-off", "写点什么", "web")
    aid = "attempt-off"
    ledger.start_attempt(tid, aid)
    ledger.finish_attempt(aid, "completed", text="result")
    task = ledger.get(tid)
    result = {"text": "result", "attempt_id": aid, "revision": task.revision, "files": []}

    def boom(*args, **kwargs):
        raise TimeoutError("lost")

    monkeypatch.setattr(tw, "append_timeline", boom)
    assert tw.deliver(ledger, tmp_path, task, aid, result) == "unknown"
    assert not (tmp_path / "state" / "coord" / "acceptance.db").exists()
    assert not (tmp_path / "state" / "coord" / "coord.db").exists()


# --------------------------------------------------------------------------- #
# 第 4 组 e2e：pump 先取高优先级任务 + coord.db 优先级行
# --------------------------------------------------------------------------- #

def test_group4_pump_takes_high_priority_first(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch, coord="on")
    monkeypatch.setenv("JARVIS_TASK_WORKERS", "1")
    _engine_home(tmp_path)
    import task_workers as tw
    from task_ledger import TaskLedger

    ledger = TaskLedger(tmp_path / "task-ledger.db")
    low = tw.submit(ledger, "low", "低优先任务", "web",
                    metadata={"priority": {"urgency": 0, "importance": 0}})
    high = tw.submit(ledger, "high", "高优先任务", "web",
                     metadata={"priority": {"urgency": 4, "importance": 4}})

    order: list[str] = []

    def execute(task, prompt, job, decision):
        order.append(task.task_id)
        return {"text": "done"}

    p = tw.TaskPool(tmp_path, ledger, executor=execute, gate=lambda _r: Allowed(),
                    resources=lambda: 1, poll_seconds=0.01)
    # 只验证取活顺序：交付/评审不在本测试范围。
    monkeypatch.setattr(tw.TaskPool, "_review_and_deliver", lambda self, *a, **k: None)
    p.pump()
    for thread in list(p.children.values()):
        thread.join(10)
    assert order and order[0] == high, order

    # 两个都参与打分：tasks.priority_score 高者更大
    assert ledger.get(high).priority_score > ledger.get(low).priority_score

    # coord.db 里查到优先级事件行
    cpath = tmp_path / "state" / "coord" / "coord.db"
    assert cpath.is_file()
    with sqlite3.connect(cpath) as db:
        db.row_factory = sqlite3.Row
        rows = [dict(r) for r in db.execute(
            "SELECT type, session_id FROM coord_events WHERE type='priority.scored'")]
    assert len(rows) == 2, rows


def test_group4_pump_off_keeps_created_order(tmp_path, monkeypatch):
    """off 时取活顺序与接线前一致（按 created_at 先后），且不建 coord.db。"""
    _env(tmp_path, monkeypatch, coord="off")
    monkeypatch.setenv("JARVIS_TASK_WORKERS", "1")
    _engine_home(tmp_path)
    import task_workers as tw
    from task_ledger import TaskLedger

    ledger = TaskLedger(tmp_path / "task-ledger.db")
    first = tw.submit(ledger, "first", "先来", "web",
                      metadata={"priority": {"urgency": 0, "importance": 0}})
    tw.submit(ledger, "second", "后来但高优", "web",
              metadata={"priority": {"urgency": 4, "importance": 4}})

    order: list[str] = []

    def execute(task, prompt, job, decision):
        order.append(task.task_id)
        return {"text": "done"}

    p = tw.TaskPool(tmp_path, ledger, executor=execute, gate=lambda _r: Allowed(),
                    resources=lambda: 1, poll_seconds=0.01)
    monkeypatch.setattr(tw.TaskPool, "_review_and_deliver", lambda self, *a, **k: None)
    p.pump()
    for thread in list(p.children.values()):
        thread.join(10)
    assert order and order[0] == first, order
    assert not (tmp_path / "state" / "coord" / "coord.db").exists()


# --------------------------------------------------------------------------- #
# 补充：company_runner 冲突/黑板接线（黑板上行、冲突落 conflict_log）
# --------------------------------------------------------------------------- #

def test_step_blackboard_publish_writes_row(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch, coord="on")
    import company_runner as cr

    cr._step_publish_blackboard(tmp_path, task_id="c-task", index=0,
                                step={"goal": "整理公告"}, output="要点一二三")
    path = tmp_path / "state" / "coord" / "coord.db"
    assert path.is_file()
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        rows = [dict(r) for r in db.execute("SELECT * FROM blackboard")]
    assert len(rows) == 1
    assert rows[0]["session_id"] == "company:c-task"
    assert rows[0]["publisher"] == "company:c-task:s0"


def test_step_guard_detects_resource_conflict(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch, coord="on")
    import company_runner as cr
    import coord_ledger

    led = coord_ledger.open_ledger(tmp_path)
    led.acquire_lease("resource:db:main", "exclusive", owner_ref="other:task",
                      session_id="other-session", ttl_s=3600)
    verdict = cr._step_guard(tmp_path, task_id="c-task", index=2, round_=1,
                             step={"goal": "改库", "resource_keys": ["resource:db:main"]})
    assert verdict in {"queued", "parked"}, verdict
    with sqlite3.connect(tmp_path / "state" / "coord" / "coord.db") as db:
        rows = db.execute("SELECT kind, state FROM conflict_log").fetchall()
    assert rows and rows[0][0] == "resource"


# --------------------------------------------------------------------------- #
# 补充：delegation_lane.harvest 回收结果落 acceptance.db
# --------------------------------------------------------------------------- #

def test_harvest_records_acceptance_row(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch, coord="on")
    import delegation_lane as lane
    from test_delegation_lane import RecordingRunner, RecordingStore, make_settings

    settings = make_settings(tmp_path, mode="on")
    lane.run("查公告", settings=settings, runner=RecordingRunner(), lanes=1,
             require_sandbox=False)
    store = RecordingStore()
    summary = lane.DelegationService(settings).harvest(store)
    assert summary["delivered"] >= 1
    rows = _acceptance_rows(tmp_path)
    assert any(r["ref_kind"] == "delegation" for r in rows), rows

