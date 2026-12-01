"""开关上线（RESOURCE）：成本护栏接到调度处，超预算只暂停新任务派发、缺省不拦，并进日报。"""

from __future__ import annotations

import time
from pathlib import Path

import pytest


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    return base


def _pool(root):
    import task_workers
    pool = task_workers.TaskPool.__new__(task_workers.TaskPool)
    pool.root = Path(root)
    return pool


def test_budget_unset_does_not_block_even_when_cost_high(root, monkeypatch):
    import model_router
    monkeypatch.setattr(model_router, "_day_cost", lambda r: 10 ** 9)
    for k in ("JARVIS_BUDGET_DAY", "JARVIS_BUDGET_SESSION", "JARVIS_BUDGET_RUN"):
        monkeypatch.delenv(k, raising=False)
    assert _pool(root)._budget_allows_dispatch() is True


def test_over_budget_pauses_dispatch_when_configured(root, monkeypatch):
    import model_router
    monkeypatch.setenv("JARVIS_BUDGET_DAY", "1")
    monkeypatch.setattr(model_router, "_day_cost", lambda r: 10 ** 9)
    assert _pool(root)._budget_allows_dispatch() is False


def test_cost_anomaly_pauses_dispatch(root, monkeypatch):
    import model_router
    monkeypatch.delenv("JARVIS_BUDGET_DAY", raising=False)
    monkeypatch.setattr(model_router, "detect_cost_anomaly",
                        lambda r, **k: {"subject": "r1:p", "reason": "repeated_calls"})
    assert _pool(root)._budget_allows_dispatch() is False


def test_dispatch_guard_wired_before_dispatch_loop():
    # 静态接线：pump() 在进入派活循环前必须过 _budget_allows_dispatch()
    src = (Path(__file__).parent / "task_workers.py").read_text(encoding="utf-8")
    idx = src.index("def pump(self):")
    loop = src.index("for tid in self._priority_order", idx)
    guard = src.index("self._budget_allows_dispatch()", idx)
    assert guard < loop, "成本护栏必须在取任务派发前调用"


def test_budget_pause_shows_in_digest(root, monkeypatch):
    import model_router
    from reminder_engine import ReminderEngine, cst_date
    from item_ledger import ItemLedger

    monkeypatch.setenv("JARVIS_BUDGET_DAY", "1")
    monkeypatch.setattr(model_router, "_day_cost", lambda r: 10 ** 9)
    now = time.time()
    gate = model_router.budget_gate(root, autonomous=True)
    assert gate["allow"] is False  # 已暂停
    led = ItemLedger(root)
    eng = ReminderEngine(root, led, clock=lambda: now)
    text, numbers = eng.compose_digest(now)
    assert "资源预算暂停派发" in text
    assert cst_date(now) in text
