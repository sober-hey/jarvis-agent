"""中-2（复审 L-N2）：内部单 / 内部池崩溃告警不许推到 Sir。

修法：``TaskPool._note_worker_crash`` 按 ``channel_policy.audience_of_task`` 分流——
Sir 单保持原告警（``model_alerts.note_failure`` → Bark + system_alerts 面板）；
内部单只经 ``presenter.notify_sir`` 记一条内部 digest（source=internal_pool，
dedupe_key=worker-crash:<task_id>）。内部池的「资源不足暂停」同理改 digest。

负控：把 ``_note_worker_crash`` / ``_alert_admission_zero`` 的 audience 分支去掉（恢复直调）
→ 本文件变红（内部池真的打到 model_alerts / Bark / system_alerts）。
"""
from __future__ import annotations

import json
import sqlite3
import time

import pytest

import mode_flags
import task_workers as tw


class _Allowed:
    day = "2026-11-24"

    def allows(self, purpose, priority="normal"):
        return True


class _NoServer:
    def complete_dialogue(self, refs, text):
        raise AssertionError("server 不可用：内部单不该走 Sir socket 出口")


@pytest.fixture()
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


def _spies(monkeypatch):
    """把所有 Sir 设备告警出口与 presenter 全换成记录器。"""
    calls = {"model_alerts": [], "bark": [], "system_alerts": [], "presenter": []}
    import model_alerts
    import presenter
    import spend_notify
    import system_alerts
    monkeypatch.setattr(model_alerts, "note_failure",
                        lambda *a, **k: calls["model_alerts"].append((a, k)) or False)
    monkeypatch.setattr(spend_notify, "send_text",
                        lambda *a, **k: calls["bark"].append((a, k)) or None)
    monkeypatch.setattr(system_alerts, "record",
                        lambda *a, **k: calls["system_alerts"].append((a, k)) or None)
    monkeypatch.setattr(presenter, "notify_sir",
                        lambda *a, **k: calls["presenter"].append((a, k)) or "internal")
    return calls


def _crash_executor(task, prompt, job, decision):
    raise RuntimeError("worker exploded")


def _pump_until_crash(pool, ledger, tid, *, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pool.pump()
        for thread in list(pool.children.values()):
            thread.join(10)
        row = ledger.get(tid)
        err = str(getattr(row, "error", "") or "")
        if "worker_crash" in err or float(getattr(row, "retry_after", 0) or 0) > 0:
            return row
        time.sleep(0.02)
    raise AssertionError("崩溃路径没被触发")


def test_internal_crash_never_touches_sir_alert_channels(env, monkeypatch):
    """内部单崩溃重试：model_alerts / Bark / system_alerts 零调用，presenter digest 1 条。"""
    calls = _spies(monkeypatch)
    internal = tw.open_internal_ledger(str(env))
    pool = tw.TaskPool(str(env), internal, server=_NoServer(), executor=_crash_executor,
                       gate=lambda _: _Allowed(), resources=lambda: 3, poll_seconds=0.01,
                       audience="internal")
    tid = tw.submit_internal(str(env), "feature_guard", "fg:crash", "修复开关")
    _pump_until_crash(pool, internal, tid)
    pool.stop(2)

    assert calls["model_alerts"] == [], "内部单崩溃不该调 model_alerts"
    assert calls["bark"] == [], "内部单崩溃不该推 Bark"
    assert calls["system_alerts"] == [], "内部单崩溃不该写 Sir 系统面板"
    assert len(calls["presenter"]) == 1, f"应恰好 1 条内部 digest，实际 {calls['presenter']}"
    kwargs = calls["presenter"][0][1]
    assert kwargs.get("source") == "internal_pool"
    assert kwargs.get("dedupe_key") == f"worker-crash:{tid}"
    assert kwargs.get("task_id") == tid


def test_sir_task_crash_still_raises_original_alert(env, monkeypatch):
    """Sir 单崩溃：原告警仍触发（model_alerts 被调用），且不走 presenter digest。"""
    calls = _spies(monkeypatch)
    sir = tw.open_ledger(str(env))
    pool = tw.TaskPool(str(env), sir, server=_NoServer(), executor=_crash_executor,
                       gate=lambda _: _Allowed(), resources=lambda: 3, poll_seconds=0.01)
    tid = tw.submit(sir, "web:crash", "Sir 的活", "web")
    _pump_until_crash(pool, sir, tid)
    pool.stop(2)

    assert calls["model_alerts"], "Sir 单崩溃必须保持原告警"
    args, kwargs = calls["model_alerts"][0]
    assert args[1] == "worker-step"
    assert str(args[2]).startswith("worker_crash:RuntimeError")
    assert calls["presenter"] == [], "Sir 单崩溃不该走内部 digest"


def test_internal_pool_admission_zero_only_digest(env, monkeypatch):
    """内部池资源不足暂停：只写内部 digest，不写 Sir 系统面板。"""
    calls = _spies(monkeypatch)
    internal = tw.open_internal_ledger(str(env))
    pool = tw.TaskPool(str(env), internal, server=_NoServer(), executor=_crash_executor,
                       gate=lambda _: _Allowed(), resources=lambda: 3, poll_seconds=0.01,
                       audience="internal")
    tw.submit_internal(str(env), "spine", "spine:q", "排队中的内部单")
    pool._alert_admission_zero()
    pool.stop(2)

    assert calls["system_alerts"] == [], "内部池暂停不该写 Sir 面板"
    assert calls["bark"] == []
    assert len(calls["presenter"]) == 1
    assert calls["presenter"][0][1].get("source") == "internal_pool"


def test_sir_pool_admission_zero_still_alerts(env, monkeypatch):
    """Sir 池资源不足暂停：原告警保留（system_alerts 面板）。"""
    calls = _spies(monkeypatch)
    sir = tw.open_ledger(str(env))
    pool = tw.TaskPool(str(env), sir, server=_NoServer(), executor=_crash_executor,
                       gate=lambda _: _Allowed(), resources=lambda: 3, poll_seconds=0.01)
    tw.submit(sir, "web:q", "Sir 排队的活", "web")
    pool._alert_admission_zero()
    pool.stop(2)

    assert calls["system_alerts"], "Sir 池暂停必须保持原告警"
    assert calls["presenter"] == []


def test_internal_crash_digest_dedupes_same_task(env, monkeypatch):
    """同一张内部单多次崩溃重试：presenter 侧 dedupe_key 一致（由 presenter 负责去重）。"""
    calls = _spies(monkeypatch)
    internal = tw.open_internal_ledger(str(env))
    pool = tw.TaskPool(str(env), internal, server=_NoServer(), executor=_crash_executor,
                       gate=lambda _: _Allowed(), resources=lambda: 3, poll_seconds=0.01,
                       audience="internal")
    tid = tw.submit_internal(str(env), "feature_guard", "fg:crash2", "修复开关")
    task = internal.get(tid)
    pool._note_worker_crash(task, tid, 1, "RuntimeError")
    pool._note_worker_crash(task, tid, 2, "RuntimeError")
    pool.stop(2)
    keys = {c[1].get("dedupe_key") for c in calls["presenter"]}
    assert keys == {f"worker-crash:{tid}"}
    assert calls["model_alerts"] == []
