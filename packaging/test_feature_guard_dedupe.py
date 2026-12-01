"""P0 缺陷修复 1：feature_guard 建修复单去重。

同一 flag 已有非终态（waiting_ceo/queued/running/waiting_sir）内部修复单时，``review`` /
``_register_fix_task`` **不新建**，只把本次 reason 追加为一条事件（event='feature_guard_repeat'）。
不同 flag 各建一张；已终态（done/cancelled/failed）后再登记→新建。

负控：去掉 ``_find_active_fix_task`` 的查重（让它恒返回 None）→ 本文件变红。
"""
from __future__ import annotations

import json

import pytest


@pytest.fixture()
def env(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    monkeypatch.delenv("JARVIS_INTERNAL_SPLIT_MODE", raising=False)
    import mode_flags
    mode_flags._OVERRIDES_CACHE.clear()
    return base


def _fg_tasks(ledger):
    with ledger.connection() as db:
        return db.execute(
            "SELECT task_id FROM tasks WHERE origin_channel='internal:feature_guard'"
        ).fetchall()


def _repeat_events(ledger, tid):
    return [e for e in ledger.events(tid) if e.event == "feature_guard_repeat"]


def test_same_flag_three_registers_one_task_two_repeat_events(env):
    import feature_guard as fg
    import task_workers as tw

    ids = [fg._register_fix_task(str(env), "JARVIS_SESSION_ROUTER_MODE",
                                 {"reason": f"第{i}次巡检越线", "fix_task": "修归属"})
           for i in range(3)]
    assert len({i for i in ids if i}) == 1          # 只建一张单
    ledger = tw.open_internal_ledger(str(env))
    rows = _fg_tasks(ledger)
    assert len(rows) == 1                            # 账里确实只有一张
    evs = _repeat_events(ledger, ids[0])
    assert len(evs) == 2                             # 后两次各一条 repeat 事件
    assert [e.payload["reason"] for e in evs] == ["第1次巡检越线", "第2次巡检越线"]


def test_different_flags_each_get_own_task(env):
    import feature_guard as fg
    import task_workers as tw

    a = fg._register_fix_task(str(env), "JARVIS_SESSION_MODE", {"reason": "r", "fix_task": "f"})
    b = fg._register_fix_task(str(env), "JARVIS_COORD_MODE", {"reason": "r", "fix_task": "f"})
    assert a and b and a != b
    assert len(_fg_tasks(tw.open_internal_ledger(str(env)))) == 2


def test_terminal_state_then_register_creates_new(env):
    """终态（done）后再登记 → 新建；cancelled/failed 走「中-1」失败冷却，这里先清零冷却
    以保留原有“去重只对非终态生效”的语义覆盖（冷却行为见 test_feature_guard_cooldown）。"""
    import feature_guard as fg
    import task_workers as tw

    ledger = tw.open_internal_ledger(str(env))
    prev = None
    for state in ("cancelled", "done", "failed"):
        tid = fg._register_fix_task(str(env), "JARVIS_ITEMS_MODE",
                                    {"reason": "r", "fix_task": "f"})
        assert tid and tid != prev               # 上一张已终态 → 新建一张
        ledger.transition(tid, state, "test")
        fg.clear_fix_cooldown(str(env), "JARVIS_ITEMS_MODE")  # 冷却另有测试（中-1）
        prev = tid


def test_dedupe_also_works_in_off_mode_task_ledger(env, monkeypatch):
    """off 档查重落在 task-ledger（当前档位对应的账本）。"""
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "off")
    import feature_guard as fg
    import task_workers as tw

    ids = [fg._register_fix_task(str(env), "JARVIS_REMINDER_MODE",
                                 {"reason": f"r{i}", "fix_task": "f"}) for i in range(2)]
    assert len({i for i in ids if i}) == 1
    old = tw.open_ledger(str(env))
    assert len(_fg_tasks(old)) == 1
    assert not (env / "internal-ledger.db").exists()


def test_review_only_registers_once_per_flag(env, monkeypatch):
    """端到端：连做 3 次 review（每次 CEO 都要求修同一 flag）→ 账里只有 1 张修复单。"""
    import feature_guard as fg
    import task_workers as tw

    def judge(task, system, payload, *, schema_keys=None, root=None):
        return {"decisions": [{"flag": "JARVIS_SESSION_ROUTER_MODE", "mode": "on",
                               "reason": "归属退化", "fix_task": "修路由"}]}

    for n in range(3):
        fg.review(env, now=1000.0 + n, judge=judge)
    ledger = tw.open_internal_ledger(str(env))
    assert len(_fg_tasks(ledger)) == 1
    tid = _fg_tasks(ledger)[0]["task_id"]
    assert len(_repeat_events(ledger, tid)) == 2   # 第 2、3 次各一条
