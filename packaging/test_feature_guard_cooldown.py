"""中-1（复审 L-N1）：feature_guard 修复单连续失败冷却。

修法：同一 flag 的修复单以非成功终态（cancelled/failed）结束后进入冷却——第 1 次失败 6h、
第 2 次 24h、第 3 次起不再自动建单（直到该 flag 巡检转为健康或 CEO/人工显式重开）。
冷却期内每小时巡检只留一条 presenter digest（dedupe_key=fg-cooldown:<flag>）。
冷却状态从账本推导（不新建库），reset 断点存 health.json。

负控：删掉 ``_register_fix_task`` 里的冷却判断 → ``test_48h_hourly_reviews_create_at_most_three``
变红（48 次巡检建 48 张单）。
"""
from __future__ import annotations

import json

import pytest

FLAG = "JARVIS_SESSION_ROUTER_MODE"
FLAG2 = "JARVIS_COORD_MODE"
H = 3600.0
T0 = 1_700_000_000.0


@pytest.fixture()
def env(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    monkeypatch.delenv("JARVIS_INTERNAL_SPLIT_MODE", raising=False)
    import mode_flags
    mode_flags._OVERRIDES_CACHE.clear()
    return base


def _finish(ledger, tid, state, ts, reason="retry_exhausted:3"):
    """把修复单落到某个终态，并锁死 updated_at（冷却按它计时）。"""
    with ledger.connection() as db:
        db.execute("UPDATE tasks SET state=?, error=?, updated_at=? WHERE task_id=?",
                   (state, reason, ts, tid))


def _fg_count(ledger):
    with ledger.connection() as db:
        return db.execute(
            "SELECT COUNT(*) FROM tasks WHERE origin_channel='internal:feature_guard'"
        ).fetchone()[0]


def _digest_lines(root, kind="feature_guard_cooldown"):
    import escalation_gate
    path = escalation_gate.account_dir(root) / "internal.jsonl"
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("kind") == kind:
            out.append(rec)
    return out


def test_48h_hourly_reviews_create_at_most_three(env):
    """flag 持续失败、修复单每次 cancelled：模拟 48 小时每小时巡检，建单数 ≤ 3。"""
    import feature_guard as fg
    import task_workers as tw

    ledger = tw.open_internal_ledger(str(env))
    created = []
    pending = None
    for h in range(48):
        ts = T0 + h * H
        if pending is not None:
            _finish(ledger, pending, "cancelled", ts)   # 上一张在当小时内失败
            pending = None
        tid = fg._register_fix_task(str(env), FLAG, {"reason": "归属退化", "fix_task": "修路由"},
                                    now=ts)
        if tid:
            created.append(tid)
            pending = tid
    assert len(created) == 3, f"48h 只该建 3 张（6h/24h/停止），实际 {len(created)}"
    assert _fg_count(ledger) == 3

    lines = _digest_lines(str(env))
    assert lines, "冷却期内应留 presenter digest 记录"
    assert all(l.get("dedupe_key") == f"fg-cooldown:{FLAG}" for l in lines)
    assert any("已停止自动重试" in str(l.get("text")) for l in lines)
    assert len(lines) <= 3, "同一 dedupe_key 每个自然日最多一条"


def test_cooldown_windows_are_six_then_24_then_stop(env):
    """第 1 次失败 6h、第 2 次 24h、第 3 次起停建：逐点验证边界。"""
    import feature_guard as fg
    import task_workers as tw

    ledger = tw.open_internal_ledger(str(env))
    t1 = fg._register_fix_task(str(env), FLAG, {"reason": "r", "fix_task": "f"}, now=T0)
    assert t1
    _finish(ledger, t1, "cancelled", T0 + 1.0)
    assert fg._register_fix_task(str(env), FLAG, {"reason": "r", "fix_task": "f"},
                                 now=T0 + 6 * H - 1) is None          # 6h 内挡住
    t2 = fg._register_fix_task(str(env), FLAG, {"reason": "r", "fix_task": "f"},
                               now=T0 + 6 * H + 1)
    assert t2 and t2 != t1                                        # 6h 后可再建
    _finish(ledger, t2, "failed", T0 + 6 * H + 2)
    assert fg._register_fix_task(str(env), FLAG, {"reason": "r", "fix_task": "f"},
                                 now=T0 + 6 * H + 24 * H - 1) is None   # 第 2 次 24h
    t3 = fg._register_fix_task(str(env), FLAG, {"reason": "r", "fix_task": "f"},
                               now=T0 + 6 * H + 24 * H + 2)
    assert t3 and t3 not in (t1, t2)
    _finish(ledger, t3, "cancelled", T0 + 6 * H + 24 * H + 3)
    # 第 3 次起：无论过多久都不再自动建单
    assert fg._register_fix_task(str(env), FLAG, {"reason": "r", "fix_task": "f"},
                                 now=T0 + 10_000 * H) is None


def _fail_once(fg, root, ledger, flag, now):
    """建一张修复单并让它当次失败；返回失败时刻（冷却从它起算）。"""
    tid = fg._register_fix_task(str(root), flag, {"reason": "r", "fix_task": "f"}, now=now)
    assert tid, "此处不该被冷却挡住"
    _finish(ledger, tid, "cancelled", now + 1.0)
    return now + 1.0


def test_healthy_review_reopens_registration(env):
    """巡检转为健康（CEO 该 flag 不再要修复）后，冷却清零、可重新建单。"""
    import feature_guard as fg
    import task_workers as tw

    ledger = tw.open_internal_ledger(str(env))
    last = _fail_once(fg, env, ledger, FLAG, T0)              # 第 1 次失败
    last = _fail_once(fg, env, ledger, FLAG, last + 6 * H)    # 第 2 次失败
    last = _fail_once(fg, env, ledger, FLAG, last + 24 * H)   # 第 3 次失败 → 停建
    assert fg._register_fix_task(str(env), FLAG, {"reason": "r", "fix_task": "f"},
                                 now=last + 5) is None            # 已停建

    def judge(_task, _system, _payload, *, schema_keys=None, root=None):
        return {"decisions": [{"flag": FLAG, "mode": "on", "reason": "指标恢复", "fix_task": ""}]}

    fg.review(env, now=last + 10, judge=judge)                    # 巡检转健康
    reopened = fg._register_fix_task(str(env), FLAG, {"reason": "r", "fix_task": "f"},
                                     now=last + 20)
    assert reopened, "巡检转健康后应可重新建单"


def test_reopen_fix_tasks_explicit(env):
    """CEO/人工显式重开：reopen_fix_tasks 同样清零冷却。"""
    import feature_guard as fg
    import task_workers as tw

    ledger = tw.open_internal_ledger(str(env))
    tid = fg._register_fix_task(str(env), FLAG, {"reason": "r", "fix_task": "f"}, now=T0)
    _finish(ledger, tid, "cancelled", T0 + 1)
    assert fg._register_fix_task(str(env), FLAG, {"reason": "r", "fix_task": "f"},
                                 now=T0 + 2) is None
    fg.reopen_fix_tasks(str(env), FLAG, now=T0 + 3)
    assert fg._register_fix_task(str(env), FLAG, {"reason": "r", "fix_task": "f"},
                                 now=T0 + 4)


def test_different_flags_do_not_share_cooldown(env):
    """不同 flag 互不影响：一个停药，另一个照常建单。"""
    import feature_guard as fg
    import task_workers as tw

    ledger = tw.open_internal_ledger(str(env))
    last = _fail_once(fg, env, ledger, FLAG, T0)
    last = _fail_once(fg, env, ledger, FLAG, last + 6 * H)
    last = _fail_once(fg, env, ledger, FLAG, last + 24 * H)
    assert fg._register_fix_task(str(env), FLAG, {"reason": "r", "fix_task": "f"},
                                 now=last + 5) is None
    other = fg._register_fix_task(str(env), FLAG2, {"reason": "r", "fix_task": "f"},
                                  now=last + 6)
    assert other, "另一个 flag 的冷却不受影响"


def test_done_then_failure_restarts_count(env):
    """done（成功终态）后再失败不进冷却：成功打断计数，下一次失败从 1 重新算。"""
    import feature_guard as fg
    import task_workers as tw

    ledger = tw.open_internal_ledger(str(env))
    t1 = fg._register_fix_task(str(env), FLAG, {"reason": "r", "fix_task": "f"}, now=T0)
    _finish(ledger, t1, "done", T0 + 1)
    assert fg.fix_cooldown_state(str(env), ledger, FLAG, now=T0 + 2)[0] == 0
    t2 = fg._register_fix_task(str(env), FLAG, {"reason": "r", "fix_task": "f"}, now=T0 + 2)
    assert t2 and t2 != t1, "done 之后不该被冷却挡住"
    _finish(ledger, t2, "cancelled", T0 + 3)
    failures, _until, blocked = fg.fix_cooldown_state(str(env), ledger, FLAG, now=T0 + 4)
    assert failures == 1 and blocked, "done 之后的失败按第 1 次计（6h），不是第 2 次"


def test_superseded_does_not_count_as_failure(env):
    """被同话题兼并的 superseded 不是失败，不进冷却。"""
    import feature_guard as fg
    import task_workers as tw

    ledger = tw.open_internal_ledger(str(env))
    tid = fg._register_fix_task(str(env), FLAG, {"reason": "r", "fix_task": "f"}, now=T0)
    _finish(ledger, tid, "superseded", T0 + 1, reason="superseded_by:t-other")
    assert fg.fix_cooldown_state(str(env), ledger, FLAG, now=T0 + 2)[0] == 0
    assert fg._register_fix_task(str(env), FLAG, {"reason": "r", "fix_task": "f"}, now=T0 + 3)


# ---- 复审 L8-1：真实产品路径（internal_hold.review）制造的兼并取消不得计入失败 ----


def _fg_waiting(ledger, flag, msg, updated):
    """建一张 feature_guard 修复单并置 waiting_ceo（与 ``_register_fix_task`` 同一 API）。"""
    import channel_policy

    tid = ledger.create_task(
        msg, f"修复 {flag}", channel_policy.internal_channel("feature_guard"),
        lane="background", metadata={"feature_guard": True, "flag": flag},
        ready=False, initial_state="waiting_ceo")
    with ledger.transaction() as db:
        db.execute("UPDATE tasks SET updated_at=? WHERE task_id=?", (float(updated), tid))
    return tid


def test_real_review_supersede_counts_as_one_failure_not_stop(env):
    """同 flag 3 张 waiting_ceo → review 兼并 2 张 + 剩 1 张执行失败 → 计 1 次、冷却 6h。

    负控：去掉 ``_consecutive_fix_failures`` 里的终态原因过滤 → 本用例变红
    （2 张兼并 + 1 张真失败 = 3 次 → 永久停建）。
    """
    import feature_guard as fg
    import internal_hold
    import task_workers as tw

    ledger = tw.open_internal_ledger(str(env))
    tids = [_fg_waiting(ledger, FLAG, f"fg:{i}", T0 + i) for i in range(3)]
    survivor = tids[-1]

    asked = []

    def judge(task, system, payload, **k):
        asked.append(payload["task_id"])
        return {"decision": "retry", "reason": "再试"}

    internal_hold.review(str(env), ledger=ledger, judge=judge, now=T0 + 10)
    # 真实兼并：CEO 只被问最新一张，其余两张 cancelled（reason=superseded_by:...）
    assert asked == [survivor]
    assert ledger.get(survivor).state == "queued"
    for t in tids[:-1]:
        assert ledger.get(t).state == "cancelled"
        reasons = [e.payload.get("reason") for e in ledger.events(t) if e.event == "internal_hold"]
        assert any(str(r).startswith("superseded_by:") for r in reasons)

    # 被兼并的 2 张不是失败
    failures, _until, blocked = fg.fix_cooldown_state(str(env), ledger, FLAG, now=T0 + 20)
    assert failures == 0 and not blocked

    # 幸存单随后真实执行失败（worker 崩溃耗尽 → cancelled）一次
    ledger.transition(survivor, "cancelled", "worker_crash_exhausted")
    with ledger.transaction() as db:
        db.execute("UPDATE tasks SET error='worker_crash_exhausted', updated_at=? WHERE task_id=?",
                   (T0 + 100.0, survivor))

    failures, until, blocked = fg.fix_cooldown_state(str(env), ledger, FLAG, now=T0 + 200.0)
    assert failures == 1, f"只该算 1 次真实失败，实际 {failures}"
    assert blocked and until == T0 + 100.0 + 6 * H, "第 1 次失败是 6h 冷却，不是永久停建"
    assert fg._register_fix_task(str(env), FLAG, {"reason": "r", "fix_task": "f"},
                                 now=T0 + 100.0 + 6 * H - 1) is None        # 6h 内挡住
    assert fg._register_fix_task(str(env), FLAG, {"reason": "r", "fix_task": "f"},
                                 now=T0 + 100.0 + 6 * H + 1), "6h 后应能重新建单（未停建）"


def test_manual_dup_cancel_not_counted_as_failure(env):
    """主控手工去掉重复修复单的取消（dup_fix_task_same_flag_hermes）不是失败。"""
    import feature_guard as fg
    import task_workers as tw

    ledger = tw.open_internal_ledger(str(env))
    tid = fg._register_fix_task(str(env), FLAG, {"reason": "r", "fix_task": "f"}, now=T0)
    ledger.transition(tid, "cancelled", "dup_fix_task_same_flag_hermes")
    assert fg.fix_cooldown_state(str(env), ledger, FLAG, now=T0 + 1)[0] == 0
    assert fg._register_fix_task(str(env), FLAG, {"reason": "r", "fix_task": "f"}, now=T0 + 2)
