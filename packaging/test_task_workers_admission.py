"""D4: the worker pool must warn when slots exist but resources block admission."""

from __future__ import annotations

import pytest

import task_workers as tw


class _Ledger:
    def __init__(self, queued=()):
        self.queued = list(queued)
        self.lock = __import__("threading").RLock()
        self.children = {}

    def recoverable(self, lane):
        return list(self.queued)


def _pool(ledger, resources):
    root = __import__("pathlib").Path("/tmp")
    pool = tw.TaskPool.__new__(tw.TaskPool)
    pool.root = root
    pool.ledger = ledger
    pool.resources = resources
    return pool


def test_alert_when_zero_and_queue_nonempty(monkeypatch):
    calls = []
    import system_alerts

    monkeypatch.setattr(system_alerts, "record", lambda root, **kw: calls.append(kw))
    pool = _pool(_Ledger(["t1"]), lambda: 0)
    pool._alert_admission_zero()
    assert len(calls) == 1
    assert calls[0]["source"] == "task_workers"
    assert calls[0]["level"] == "warning"


def test_no_alert_when_queue_empty(monkeypatch):
    calls = []
    import system_alerts

    monkeypatch.setattr(system_alerts, "record", lambda root, **kw: calls.append(kw))
    pool = _pool(_Ledger([]), lambda: 0)
    pool._alert_admission_zero()
    assert calls == []


def test_alert_dedup_within_hour(monkeypatch):
    calls = []
    import system_alerts

    monkeypatch.setattr(system_alerts, "record", lambda root, **kw: calls.append(kw))
    pool = _pool(_Ledger(["t1"]), lambda: 0)
    pool._alert_admission_zero()
    pool._alert_admission_zero()
    assert len(calls) == 2
    assert calls[0]["alert_id"] == calls[1]["alert_id"]


def test_alert_failure_does_not_raise(monkeypatch):
    import system_alerts

    def boom(root, **kw):
        raise RuntimeError("disk full")

    monkeypatch.setattr(system_alerts, "record", boom)
    pool = _pool(_Ledger(["t1"]), lambda: 0)
    pool._alert_admission_zero()  # must not raise


def test_pump_calls_alert_only_when_capacity_drops(monkeypatch):
    """base_capacity > 0 and resources()==0 triggers exactly one alert call."""
    seen = []
    pool = _pool(_Ledger(["t1"]), lambda: 0)
    monkeypatch.setattr(tw, "workers_count", lambda: 2)
    monkeypatch.setattr(pool, "_alert_admission_zero", lambda: seen.append(1))
    pool.children = {}
    pool.reviewing = set()
    pool.stop_event = __import__("threading").Event()
    pool.ledger.notify_paused_tasks = lambda: None
    pool.ledger.connection = lambda: __import__("contextlib").nullcontext(_FakeDb())
    pool.ledger.get = lambda tid: pytest.fail("should not dispatch")
    pool.pump()
    assert seen == [1]


class _FakeDb:
    def execute(self, *a, **k):
        return self

    def fetchall(self):
        return []
