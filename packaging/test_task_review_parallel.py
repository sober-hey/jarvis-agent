"""Task review lane: fake models, durable checkpoints, no execution replay."""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest
import redteam_pin
import task_workers as tw
from task_ledger import TaskLedger


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_TASK_WORKERS", "1")
    monkeypatch.setenv("JARVIS_REDTEAM_MODE", "shadow")
    monkeypatch.setenv("JARVIS_TASK_REPLY", "on")
    monkeypatch.setenv("JARVIS_DELEGATION_MODE", "off")
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    ledger = TaskLedger(tmp_path / "tasks.db")
    deliveries = []

    def _deliver(ledger, root, task, aid, result, server=None, release=False):
        # deliver() 的契约是"返回实际走到哪一步"，调用方按返回值判定是否真的送出；
        # 返回 None 会被当成未送达（delivery_not_sent → waiting_sir）。
        deliveries.append((task.task_id, result["text"]))
        return "delivered"

    monkeypatch.setattr(tw, "deliver", _deliver)
    return tmp_path, ledger, deliveries


def make_pool(env, execute, gate):
    root, ledger, _ = env
    decision = SimpleNamespace(allows=lambda *a: True)
    return tw.TaskPool(
        root, ledger, executor=execute, redteam=gate, gate=lambda _: decision, resources=lambda: 10
    )


def join(pool):
    for thread in list(pool.children.values()):
        thread.join(5)
        assert not thread.is_alive()


def test_review_has_independent_daemon_thread_and_releases_execution_slot(env):
    root, ledger, deliveries = env
    entered, release = threading.Event(), threading.Event()
    execution_threads, review_threads = [], []

    def execute(task, *_):
        execution_threads.append(threading.current_thread())
        return {"text": task.title}

    def check(**kwargs):
        review_threads.append(threading.current_thread())
        entered.set()
        assert release.wait(5)
        return {"report": {"verdict": "pass", "severity": "low"}}

    pool = make_pool(env, execute, SimpleNamespace(mode="shadow", check=check))
    first = tw.submit(ledger, "first", "first", "web")
    pool.pump()
    try:
        assert entered.wait(5)
        assert review_threads[0] is not execution_threads[0]
        assert review_threads[0].daemon
        assert ledger.get(first).state == "running"
        assert ledger.attempts(first)[0].state == "completed"
        assert any(e.event == "review_pending" for e in ledger.events(first))
        assert deliveries == []
        second = tw.submit(ledger, "second", "second", "web")
        pool.pump()
        deadline = time.monotonic() + 5
        while len(review_threads) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(execution_threads) == len(review_threads) == 2
        assert ledger.get(second).state == "running"
    finally:
        release.set()
        join(pool)
    assert len(deliveries) == 2
    assert ledger.get(first).state == ledger.get(second).state == "done"


def checkpoint(ledger, tid, aid="finished", *, event=True):
    ledger.start_attempt(tid, aid)
    ledger.finish_attempt(aid, "completed", text="saved output")
    result = {"text": "saved output", "files": [], "attempt_id": aid, "revision": 1}
    if event:
        ledger.event(
            tid,
            1,
            "review_pending",
            {
                "attempt_id": aid,
                "result": result,
                "executor_model": ["saved-executor"],
            },
        )
    return result


def test_restart_reopens_only_review_and_delivery(env):
    root, ledger, deliveries = env
    tid = tw.submit(ledger, "restart", "original brief", "web")
    checkpoint(ledger, tid)
    reviewed = []

    def check(**kwargs):
        reviewed.append(kwargs)
        return {"report": {"verdict": "pass", "severity": "low"}}

    pool = make_pool(
        env,
        lambda *_: pytest.fail("execution replayed"),
        SimpleNamespace(mode="shadow", check=check),
    )
    stats = tw.recover_tasks(ledger)
    assert ledger.get(tid).state == "running"
    assert stats["reviewing"] == 1
    pool.pump()
    join(pool)
    assert len(reviewed) == 1
    assert reviewed[0]["executor_model"] == ["saved-executor"]
    assert "original brief" in reviewed[0]["task_brief"]
    assert deliveries == [(tid, "saved output")]
    assert ledger.get(tid).state == "done"
    assert len(ledger.attempts(tid)) == 1
    assert any(e.event == "review_recovered" for e in ledger.events(tid))
    tw.recover_tasks(ledger)
    pool.pump()
    assert len(reviewed) == len(deliveries) == 1


def test_none_delivery_status_does_not_mark_task_done(env, monkeypatch):
    _, ledger, deliveries = env
    tid = tw.submit(ledger, "unknown delivery", "brief", "web")
    checkpoint(ledger, tid)
    monkeypatch.setattr(tw, "deliver", lambda *args: None)
    pool = make_pool(
        env,
        lambda *_: pytest.fail("execution replay"),
        SimpleNamespace(
            mode="shadow", check=lambda **_: {"report": {"verdict": "pass", "severity": "low"}}
        ),
    )
    pool.pump()
    join(pool)
    assert deliveries == []
    assert ledger.get(tid).state == "waiting_sir"
    assert any(e.event == "delivery_not_sent" for e in ledger.events(tid))


def test_delivery_exception_does_not_mark_task_done(env, monkeypatch):
    _, ledger, deliveries = env
    tid = tw.submit(ledger, "exceptional delivery", "brief", "web")
    checkpoint(ledger, tid)

    def broken(*args):
        raise RuntimeError("send uncertain")

    monkeypatch.setattr(tw, "deliver", broken)
    pool = make_pool(
        env,
        lambda *_: pytest.fail("execution replay"),
        SimpleNamespace(
            mode="shadow", check=lambda **_: {"report": {"verdict": "pass", "severity": "low"}}
        ),
    )
    pool.pump()
    join(pool)
    assert deliveries == []
    assert ledger.get(tid).state == "waiting_sir"
    assert any(e.event == "delivery_unknown" for e in ledger.events(tid))


def test_pre_checkpoint_completion_is_not_automatically_replayed(env):
    _, ledger, deliveries = env
    tid = tw.submit(ledger, "legacy", "old work", "web")
    checkpoint(ledger, tid, event=False)
    tw.recover_tasks(ledger)
    pool = make_pool(
        env,
        lambda *_: pytest.fail("execution replayed"),
        SimpleNamespace(mode="shadow", check=lambda **_: pytest.fail("no checkpoint")),
    )
    pool.pump()
    assert ledger.get(tid).state == "waiting_sir"
    assert deliveries == []


@pytest.mark.parametrize("change", ["cancel", "revision"])
def test_change_during_review_is_rechecked_before_delivery(env, change):
    _, ledger, deliveries = env
    entered, release = threading.Event(), threading.Event()
    tid = tw.submit(ledger, "fence", "old output", "web")

    def check(**kwargs):
        entered.set()
        assert release.wait(5)
        return {"report": {"verdict": "pass", "severity": "low"}}

    pool = make_pool(
        env, lambda *_: {"text": "old output"}, SimpleNamespace(mode="shadow", check=check)
    )
    pool.pump()
    try:
        assert entered.wait(5)
        if change == "cancel":
            tw.cancel(ledger, tid)
        else:
            ledger.bump_revision(tid, "correction", "new instruction")
    finally:
        release.set()
        join(pool)
    assert deliveries == []
    assert ledger.get(tid).state == ("cancelled" if change == "cancel" else "queued")
    assert ledger.get(tid).result_json is None
    assert any(e.event == "stale_result_suppressed" for e in ledger.events(tid))


@pytest.mark.parametrize("mode,expected", [("shadow", "done"), ("on", "waiting_sir")])
def test_both_review_models_unavailable_keep_execution_fact(env, monkeypatch, mode, expected):
    import redteam_gate as rg

    root, ledger, deliveries = env
    monkeypatch.setenv("JARVIS_REDTEAM_MODE", mode)
    monkeypatch.setenv("JARVIS_REDTEAM_RECEIPT_KEY", str(root / "receipt.key"))
    calls, reports = [], []

    def unavailable(**kwargs):
        calls.append(kwargs["model"])
        raise rg.ReviewUnavailable("fake_outage")

    gate = rg.RedteamGate(mode=mode, reviewer=unavailable, recorder=reports.append)
    pool = make_pool(env, lambda *_: {"text": "finished"}, gate)
    tid = tw.submit(ledger, "outage", "ordinary work", "web")
    pool.pump()
    join(pool)
    assert calls == [redteam_pin.MODEL, redteam_pin.FALLBACK_MODEL]
    assert len(reports) == 1
    assert ledger.get(tid).state == expected
    assert ledger.attempts(tid)[0].state == "completed"
    assert json.loads(ledger.get(tid).result_json)["redteam"]["verdict"] == "error"
    assert deliveries == ([(tid, "finished")] if mode == "shadow" else [])


@pytest.mark.parametrize("mode,expected", [("shadow", "done"), ("on", "waiting_sir")])
def test_lane_deadline_uses_error_mode_policy(env, monkeypatch, mode, expected):
    import review_lane

    monkeypatch.setenv("JARVIS_REDTEAM_MODE", mode)
    monkeypatch.setattr(review_lane, "TOTAL_TIMEOUT_S", 0.05)
    _, ledger, deliveries = env
    entered, release = threading.Event(), threading.Event()

    def check(**kwargs):
        entered.set()
        release.wait(5)
        return {"report": {"verdict": "pass", "severity": "low"}}

    pool = make_pool(env, lambda *_: {"text": "finished"}, SimpleNamespace(mode=mode, check=check))
    tid = tw.submit(ledger, "deadline", "ordinary work", "web")
    pool.pump()
    try:
        assert entered.wait(5)
        join(pool)
        assert ledger.get(tid).state == expected
        report = json.loads(ledger.get(tid).result_json)["redteam"]
        assert report["verdict"] == "error"
        assert "ReviewDeadlineExceeded" in report["reason"]
        assert deliveries == ([(tid, "finished")] if mode == "shadow" else [])
    finally:
        release.set()


@pytest.mark.parametrize("terminal", ["cancelled", "revised"])
def test_recovery_never_revives_stale_review_checkpoint(env, terminal):
    _, ledger, deliveries = env
    tid = tw.submit(ledger, "stale-recovery", "original", "web")
    checkpoint(ledger, tid)
    if terminal == "cancelled":
        tw.cancel(ledger, tid)
    else:
        ledger.bump_revision(tid, "correction", "new instruction")
        # Model a crash during execution of the new revision, not a saved output.
        ledger.start_attempt(tid, "new-unknown")
    tw.recover_tasks(ledger)
    pool = make_pool(
        env,
        lambda *_: pytest.fail("execution replayed"),
        SimpleNamespace(mode="shadow", check=lambda **_: pytest.fail("stale review replayed")),
    )
    pool.pump()
    assert deliveries == []
    assert ledger.get(tid).state == ("cancelled" if terminal == "cancelled" else "waiting_sir")


def test_run_review_is_called_from_dedicated_daemon_not_execution_thread(env, monkeypatch):
    import review_lane

    observed = {}

    def run_review(call, **kwargs):
        observed["review"] = threading.current_thread()
        return call()

    def execute(*_):
        observed["execution"] = threading.current_thread()
        return {"text": "result"}

    monkeypatch.setattr(review_lane, "run_review", run_review)
    _, ledger, deliveries = env
    pool = make_pool(env, execute, SimpleNamespace(mode="shadow", check=lambda **_: None))
    tid = tw.submit(ledger, "own-thread", "ordinary", "web")
    pool.pump()
    join(pool)
    assert observed["review"] is not observed["execution"]
    assert observed["review"].daemon
    assert observed["review"].name.startswith("task-review-")
    assert deliveries == [(tid, "result")]


@pytest.mark.parametrize(
    "control", ["inline_review", "no_recovery", "no_cancel_fence", "no_revision_fence"]
)
def test_negative_controls_catch_missing_contracts(env, monkeypatch, control):
    """Restore one bad behavior in memory; never mutate tracked source."""
    if control == "inline_review":

        def inline(self, task, aid, result, **kwargs):
            self._redteam_check(task, result, **kwargs)

        monkeypatch.setattr(tw.TaskPool, "_review_and_deliver", inline)
        contract = lambda: test_review_has_independent_daemon_thread_and_releases_execution_slot(
            env
        )
    elif control == "no_recovery":
        monkeypatch.setattr(tw, "_review_checkpoint", lambda *a: None)
        contract = lambda: test_restart_reopens_only_review_and_delivery(env)
    else:
        monkeypatch.setattr(env[1], "can_deliver", lambda *a: (True, "bad_control"))
        change = "cancel" if control == "no_cancel_fence" else "revision"
        contract = lambda: test_change_during_review_is_rechecked_before_delivery(env, change)
    with pytest.raises(AssertionError) as caught:
        contract()
    print(f"NEGATIVE CONTROL {control}: caught {caught.value!r}")
