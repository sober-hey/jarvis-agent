"""Tests for priority pure scoring (P4 S4.3.1)."""

from __future__ import annotations

import priority as p


def _score(**over):
    base = dict(sir_class=None, urgency=2, importance=2, risk="低",
                downstream_blocked=0, blocks_sir_decision=False,
                deadline_in_s=None, waited_s=0.0, class_key="default")
    base.update(over)
    return p.score(**base)


def test_urgent_beats_old():
    urgent_new = _score(urgency=4, importance=4, waited_s=0.0)[0]
    low_old = _score(urgency=0, importance=0, waited_s=60.0)[0]
    assert urgent_new > low_old


def test_aging_prevents_starvation():
    # 高优新任务分数
    high = _score(urgency=4, importance=4, waited_s=0.0)[0]
    # 最低优任务在 STARVATION_MAX 等待后应追平/超过高优新任务
    low_at_starve = _score(urgency=0, importance=0, waited_s=p.AGING_HORIZON_S)[0]
    assert low_at_starve >= high
    # 等待远小于地平线时仍低于高优
    low_early = _score(urgency=0, importance=0, waited_s=60.0)[0]
    assert low_early < high


def test_blocks_sir_and_downstream_raise_score():
    base = _score(urgency=2, importance=2)[0]
    with_sir = _score(urgency=2, importance=2, blocks_sir_decision=True)[0]
    with_down = _score(urgency=2, importance=2, downstream_blocked=3)[0]
    assert with_sir > base
    assert with_down > base


def test_reason_sums_to_score():
    value, reason = _score(urgency=3, importance=4, risk="高", downstream_blocked=2,
                           blocks_sir_decision=True, deadline_in_s=3600.0, waited_s=7200.0)
    assert abs(sum(reason.values()) - value) < 1e-6


def test_deadline_and_clamp():
    far = _score(deadline_in_s=10 * p.DEADLINE_WINDOW_S)[0]
    near = _score(deadline_in_s=1.0)[0]
    overdue = _score(deadline_in_s=-5.0)[0]
    assert overdue >= near > far
    # 越界输入钳到 0..4
    big = _score(urgency=99, importance=99)[0]
    four = _score(urgency=4, importance=4)[0]
    assert abs(big - four) < 1e-9


def test_self_evaluate_static():
    data = p.self_evaluate()
    assert data["module"] == "priority"
    assert set(data) == {"module", "domain", "current_version", "known_limitations"}
