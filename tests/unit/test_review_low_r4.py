# ruff: noqa: F811  -- 测试函数的参数名 `pair` 故意与 import 进来的同名 fixture 一致
"""R4 low1/low4 fault injection; real SQLite, no models or network.

``pair`` 是 ``test_k0_dedup_race_r3`` 里的 ``@pytest.fixture``：必须 import 进本模块
命名空间，pytest 才认得出下面对 ``pair`` 的参数注入。代码里从不直接引用它，所以
lint 会把它当未使用导入删掉——删掉后本文件 12 条用例全部 "fixture 'pair' not found"。
"""

import json
import logging

import pytest
from test_k0_dedup_race_r3 import pair, payload  # noqa: F401 - pair is a fixture re-export

from jarvis.k0.tasks.errors import TaskRejected


@pytest.mark.parametrize("terminal", [None, "committed", "failed", "unknown"])
def test_register_conflict_closes_only_owned_planned_review(pair, monkeypatch, terminal):
    loser, winner, calls = pair
    real_consider = loser.approval_gate.consider
    owned, winning = [], []

    def interleave(**kwargs):
        different = payload()
        different["params"] = dict(different["params"], dest="winner.txt")
        assert winner.submit(different)["state"] == "PENDING"
        winning.append(
            winner.approval_gate.store.self_reviews(job_id="same-id-race")[0]["review_id"]
        )
        callback = kwargs["on_review"]

        def capture(review_id):
            owned.append(review_id)
            callback(review_id)

        kwargs["on_review"] = capture
        decision = real_consider(**kwargs)
        if terminal:
            assert winner.approval_gate.store.finish_planned_self_review(
                owned[0], outcome=terminal, event="fixture.terminal", payload={}
            )
        return decision

    monkeypatch.setattr(loser.approval_gate, "consider", interleave)
    with pytest.raises(TaskRejected) as raised:
        loser.submit(payload())
    assert raised.value.code == "request_conflict"
    store = winner.approval_gate.store
    rows = {row["review_id"]: row for row in store.self_reviews(job_id="same-id-race")}
    assert len(rows) == 2
    assert rows[winning[0]]["outcome"] == "planned"
    assert rows[owned[0]]["outcome"] == (terminal or "rejected"), rows
    receipts = [e for e in store.events(owned[0]) if e["event"] == "self_review.rejected"]
    assert len(receipts) == (0 if terminal else 1)
    if receipts:
        assert json.loads(receipts[0]["payload_json"])["error_code"] == "request_conflict"
    assert winner.run("same-id-race")["state"] == "SUCCEEDED"
    rows = {row["review_id"]: row for row in store.self_reviews(job_id="same-id-race")}
    assert rows[winning[0]]["outcome"] == "committed"
    assert rows[owned[0]]["outcome"] == (terminal or "rejected")
    assert calls == ["https://example.com/test"]


@pytest.mark.parametrize("entrypoint", ["harvest", "deliver_only"])
@pytest.mark.parametrize("fault", ["scan", "snapshot", "status_sink", "scan_and_snapshot"])
def test_review_inspection_failure_does_not_starve_completed_results(
    pair, monkeypatch, caplog, entrypoint, fault
):
    from k0_tasks_runtime import K0TaskService
    from test_review_bounds_r4 import Store

    from jarvis.k0.tasks.self_dispatch import RESULT_CURSOR

    runner, _, calls = pair
    assert runner.submit(payload())["state"] == "PENDING"
    assert runner.run("same-id-race")["state"] == "SUCCEEDED"
    pending = dict(payload(), job_id="unreviewed")
    pending["params"] = dict(pending["params"], dest="pending.txt")
    assert runner.submit(pending)["state"] == "PENDING"
    assert runner.journal.transition(
        "unreviewed", "REVIEWING", expect=("PENDING",), effect_applied=1
    )
    # Keep this checkpoint pending deterministically: exercise the real scan,
    # but do not let its background fixture reviewer finish during delivery.
    monkeypatch.setattr(runner, "_start_review", lambda *a, **k: False)
    service = K0TaskService(runner, session_id="low4")
    store = Store()

    def unavailable(*args, **kwargs):
        raise OSError("injected review inspection unavailable")

    if fault in {"scan", "scan_and_snapshot"}:
        real_jobs = runner.journal.jobs

        def failing_scan(*args, **kwargs):
            if kwargs.get("state") == "REVIEWING":
                unavailable()
            return real_jobs(*args, **kwargs)

        monkeypatch.setattr(runner.journal, "jobs", failing_scan)
    if fault in {"snapshot", "scan_and_snapshot"}:
        monkeypatch.setattr(runner.journal, "review_snapshot", unavailable)
    if fault == "status_sink":
        real_append = store.append

        def failing_status(category, *args, **kwargs):
            if category == "k0_review_pending":
                unavailable()
            return real_append(category, *args, **kwargs)

        monkeypatch.setattr(store, "append", failing_status)
    caplog.set_level(logging.WARNING, logger="k0_tasks_runtime")
    kwargs = {"max_jobs": 0} if entrypoint == "harvest" else {}
    result = getattr(service, entrypoint)(store, **kwargs)
    assert result == ({"ran": 0, "delivered": 1} if entrypoint == "harvest" else 1)
    assert [r["payload"]["job_id"] for r in store.entries("k0_result", 20)] == ["same-id-race"]
    assert runner.journal.cursor(RESULT_CURSOR)[1] == "same-id-race"
    assert runner.journal.get("unreviewed")["state"] == "REVIEWING"
    stages = (
        ["harvest_reviews", "report_reviewing"]
        if fault == "scan_and_snapshot"
        else ["harvest_reviews" if fault == "scan" else "report_reviewing"]
    )
    for stage in stages:
        assert any(stage in record.getMessage() and record.exc_info for record in caplog.records)
    assert getattr(service, entrypoint)(store, **kwargs) == (
        {"ran": 0, "delivered": 0} if entrypoint == "harvest" else 0
    )
    assert len(store.entries("k0_result", 20)) == 1
    assert calls == ["https://example.com/test"]
