"""P0 缺陷修复 2：internal_hold 判 retry 前同话题兼并。

同一轮 review 中，同一话题的多张 waiting_ceo 只送 CEO 最新一张，其余直接 cancel
（reason='superseded_by:<新单id>'），不调 CEO、不计 retry 日上限；若同话题已有
queued/running 单，则新到的 waiting_ceo 也直接 superseded。两本账各自生效。
公司子步骤 cancel 分支不变。

负控：去掉 ``_review_one`` 里的兼并段（不分组、不 supersede）→ 本文件变红。
"""
from __future__ import annotations

import pytest

import channel_policy
import internal_hold
import task_workers as tw
from task_ledger import TaskLedger


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("JARVIS_TASK_LEDGER_DB", str(tmp_path / "task-ledger.db"))
    monkeypatch.setenv("JARVIS_INTERNAL_LEDGER_DB", str(tmp_path / "internal-ledger.db"))
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "on")
    import mode_flags
    mode_flags._OVERRIDES_CACHE.clear()
    return tmp_path


def _fg_waiting(ledger, flag, msg, updated):
    """建一张 feature_guard 修复单并置 waiting_ceo（带 delivery_json.feature_guard+flag）。"""
    tid = ledger.create_task(
        msg, f"修复 {flag}", channel_policy.internal_channel("feature_guard"),
        lane="background", metadata={"feature_guard": True, "flag": flag},
        ready=False, initial_state="waiting_ceo")
    with ledger.transaction() as db:
        db.execute("UPDATE tasks SET updated_at=? WHERE task_id=?", (float(updated), tid))
    return tid


def _reasons(ledger, tid):
    return [e.payload.get("reason") for e in ledger.events(tid) if e.event == "internal_hold"]


def test_same_flag_five_waiting_only_newest_to_ceo(env):
    ledger = TaskLedger(env / "internal-ledger.db")
    tids = [_fg_waiting(ledger, "JARVIS_SESSION_ROUTER_MODE", f"m{i}", 1000 + i) for i in range(5)]
    newest = tids[-1]
    calls = []

    def judge(task, system, payload, **k):
        calls.append(payload["task_id"])
        return {"decision": "retry", "reason": "再试"}

    stats = internal_hold.review(env, ledger=ledger, judge=judge)
    assert calls == [newest]                          # CEO 只被调 1 次、且是给最新那张
    assert stats["retry"] == 1 and stats["cancel"] == 4
    assert ledger.get(newest).state == "queued"
    for t in tids[:-1]:
        assert ledger.get(t).state == "cancelled"
        assert f"superseded_by:{newest}" in _reasons(ledger, t)


def test_existing_running_supersedes_new_waiting(env):
    ledger = TaskLedger(env / "internal-ledger.db")
    run_tid = ledger.create_task(
        "run:1", "修复", channel_policy.internal_channel("feature_guard"), lane="background",
        metadata={"feature_guard": True, "flag": "JARVIS_MEMORY_BUS_MODE"}, ready=True)
    ledger.transition(run_tid, "running", "test")     # 同话题已在办
    wait_tid = _fg_waiting(ledger, "JARVIS_MEMORY_BUS_MODE", "wait:1", 2000)
    calls = []

    def judge(task, system, payload, **k):
        calls.append(payload["task_id"])
        return {"decision": "retry", "reason": "x"}

    stats = internal_hold.review(env, ledger=ledger, judge=judge)
    assert calls == []                                # CEO 0 次
    assert ledger.get(run_tid).state == "running"     # 在办单不受影响
    assert ledger.get(wait_tid).state == "cancelled"
    assert f"superseded_by:{run_tid}" in _reasons(ledger, wait_tid)
    assert stats["cancel"] >= 1


def test_different_flags_both_to_ceo(env):
    ledger = TaskLedger(env / "internal-ledger.db")
    a = _fg_waiting(ledger, "JARVIS_SESSION_MODE", "a", 1000)
    b = _fg_waiting(ledger, "JARVIS_KNOWLEDGE_MODE", "b", 1001)
    calls = []

    def judge(task, system, payload, **k):
        calls.append(payload["task_id"])
        return {"decision": "retry", "reason": "x"}

    internal_hold.review(env, ledger=ledger, judge=judge)
    assert sorted(calls) == sorted([a, b])            # 不同 flag 互不影响，都问 CEO
    assert ledger.get(a).state == "queued" and ledger.get(b).state == "queued"


def test_company_step_cancel_branch_unchanged(env, monkeypatch):
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "on")
    ledger = TaskLedger(env / "internal-ledger.db")
    ctid = tw.submit_company_step(
        ledger, "company:c-x:r1:s0", "写文案", task_id="c-x", index=0, round_=1,
        origin_channel="web",
        step={"model_id": "m", "provider": "p", "pure_text": True, "side_effect": False})
    assert tw.company_delivery_kind(ledger.get(ctid)) != "external"
    ledger.start_attempt(ctid, f"a-{ctid}")
    ledger.transition(ctid, "waiting_ceo", "seed")
    f1 = _fg_waiting(ledger, "JARVIS_COORD_MODE", "f1", 3000)
    f2 = _fg_waiting(ledger, "JARVIS_COORD_MODE", "f2", 3001)
    calls = []

    def judge(task, system, payload, **k):
        calls.append(payload["task_id"])
        return {"decision": "retry", "reason": "x"}

    internal_hold.review(env, ledger=ledger, judge=judge)
    # 公司子步骤仍只 cancel（不参与兼并，不问 CEO）
    assert ledger.get(ctid).state == "cancelled"
    assert "company_runner_owns_step" in _reasons(ledger, ctid)
    # feature_guard 同 flag 只留最新一张
    assert calls == [f2]
    assert ledger.get(f1).state == "cancelled"
    assert ledger.get(f2).state == "queued"


def test_both_ledgers_each_dedupe(env):
    internal = TaskLedger(env / "internal-ledger.db")
    old = TaskLedger(env / "task-ledger.db")
    i_tids = [_fg_waiting(internal, "JARVIS_AUTONOMY_MODE", f"i{k}", 1000 + k) for k in range(3)]
    o_tids = [_fg_waiting(old, "JARVIS_AUTONOMY_MODE", f"o{k}", 2000 + k) for k in range(2)]
    calls = []

    def judge(task, system, payload, **k):
        calls.append(payload["task_id"])
        return {"decision": "retry", "reason": "x"}

    internal_hold.review(env, judge=judge)            # 两本账一起扫
    assert sorted(calls) == sorted([i_tids[-1], o_tids[-1]])   # 每本账各留一张给 CEO
    assert internal.get(i_tids[-1]).state == "queued"
    assert old.get(o_tids[-1]).state == "queued"
    for t in i_tids[:-1]:
        assert internal.get(t).state == "cancelled"
    for t in o_tids[:-1]:
        assert old.get(t).state == "cancelled"
