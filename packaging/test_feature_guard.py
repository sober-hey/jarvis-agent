"""feature_guard：指标采集 + 上线卡 + CEO 巡检（上线/降级/恢复由 CEO 决定）+ 急刹。

对应主脑改令（Sir 新要求）：
- CEO 判 shadow → overrides 生效；CEO 判 on 并附 fix_task → 登记任务；
- 指标越线 → 立即触发巡检；急刹只置 off 不自动恢复；CEO 失败档位不变。
全部用桩替换 ceo_judge.judge 与时钟，不联网、不碰生产库。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    # 清空 mode_flags 的覆盖缓存，避免跨用例污染
    import mode_flags
    mode_flags._OVERRIDES_CACHE.clear()
    return base


def _cards(root: Path) -> dict:
    p = root / "state" / "feature_guard" / "cards.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def _overrides(root: Path) -> dict:
    p = root / "state" / "feature_guard" / "overrides.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def _mode(flag: str) -> str:
    import mode_flags
    return mode_flags.mode(flag)


def test_collect_metrics_writes_file_and_flags(root):
    import feature_guard as fg

    m = fg.collect_metrics(root, now=1000.0)
    assert (root / "state" / "feature_guard" / "metrics.json").is_file()
    assert set(m["flags"]) == set(fg.FEATURE_FLAGS)
    # 无异常时无越线
    assert all(not v["breach"] for v in m["flags"].values())
    # 触发一次明确越线
    for _ in range(5):
        fg.note_feature_error(root, "JARVIS_REMINDER_MODE")
    m2 = fg.collect_metrics(root, now=1001.0)
    assert m2["flags"]["JARVIS_REMINDER_MODE"]["breach"] is True


def test_cards_have_human_conditions(root):
    import feature_guard as fg

    cards = fg.load_cards(root)
    assert set(cards) == set(fg.FEATURE_FLAGS)
    for flag, card in cards.items():
        assert card["on_conditions"] and card["rollback_conditions"]
        assert card["flag"] == flag


def test_ceo_shadow_decision_writes_override_effective(root):
    import feature_guard as fg

    def judge(task, system, payload, *, schema_keys=None, root=None):
        assert task == "feature_guard"
        return {"decisions": [{"flag": "JARVIS_MEMORY_BUS_MODE", "mode": "shadow",
                               "reason": "先灰度", "fix_task": ""}]}

    assert _mode("JARVIS_MEMORY_BUS_MODE") == "on"
    res = fg.review(root, now=2000.0, judge=judge)
    assert res["ok"] is True
    assert _overrides(root)["JARVIS_MEMORY_BUS_MODE"] == "shadow"
    # mode_flags 读取覆盖：生效
    assert _mode("JARVIS_MEMORY_BUS_MODE") == "shadow"
    # 上线卡记录最近 CEO 决定
    cards = _cards(root)
    assert cards["JARVIS_MEMORY_BUS_MODE"]["last_decision"]["mode"] == "shadow"


def test_ceo_on_with_fix_task_registers_task(root, monkeypatch):
    # internal-split P2 S2.7：总闸默认已翻 on，修复单会落 internal-ledger.db。本用例断的是
    # 「旧路径（task-ledger.db）上报了一条 waiting_ceo 修复单」，故显式设 off；
    # on 档（内部账本）由 packaging/test_internal_ledger.py 覆盖。
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", "off")
    import feature_guard as fg

    def judge(task, system, payload, *, schema_keys=None, root=None):
        return {"decisions": [{"flag": "JARVIS_COORD_MODE", "mode": "on",
                               "reason": "已修", "fix_task": "修 parked 解除"}]}

    res = fg.review(root, now=3000.0, judge=judge)
    assert res["ok"] is True
    assert res["fix_tasks"], res
    db = sqlite3.connect(root / "task-ledger.db")
    db.row_factory = sqlite3.Row
    rows = db.execute("SELECT task_id,origin_channel,brief FROM tasks WHERE origin_channel='internal:feature_guard'").fetchall()
    db.close()
    assert len(rows) == 1
    assert "JARVIS_COORD_MODE" in rows[0]["brief"]


def test_ceo_failure_keeps_mode_unchanged(root):
    import feature_guard as fg

    def judge(*a, **k):
        return None

    res = fg.review(root, now=4000.0, judge=judge)
    assert res["ok"] is False and res["changed"] == {}
    # 没有任何覆盖被写入 → 仍是默认 on
    assert _mode("JARVIS_SESSION_MODE") == "on"
    assert _overrides(root) == {}


def test_metric_breach_triggers_immediate_tick(root, monkeypatch):
    import feature_guard as fg

    started = {"n": 0}

    def fake_trigger(r, *, now=None, judge=None):
        started["n"] += 1

    monkeypatch.setattr(fg, "_trigger_review", fake_trigger)
    # 把最后一次巡检设成“刚做过”，排除到点触发
    h = fg._load_health(root)
    h["last_review_at"] = 5000.0
    fg._write_json(fg.health_path(root), h)
    # 未越线：不到点、不越线 → 不触发
    assert fg.tick(root, now=5001.0) is False
    # 制造越线：某开关连续 3 次 StepTimeout 达阈值
    hh = fg._load_health(root)
    fg._flag_health(hh, "JARVIS_COORD_MODE")["consecutive_step_timeouts"] = 3
    fg._write_json(fg.health_path(root), hh)
    assert fg.tick(root, now=5002.0) is True
    assert started["n"] == 1


def test_emergency_brake_only_off_no_auto_restore(root):
    import feature_guard as fg

    # CEO 不可用 → 急刹置 off 后不会被自动恢复
    import ceo_judge
    orig = ceo_judge.judge
    ceo_judge.judge = lambda *a, **k: None
    try:
        fg.emergency_brake(root, "JARVIS_ITEMS_MODE", reason="test", now=6000.0)
    finally:
        ceo_judge.judge = orig
    assert _overrides(root)["JARVIS_ITEMS_MODE"] == "off"
    assert _mode("JARVIS_ITEMS_MODE") == "off"


def test_note_background_timeout_x3_brakes(root, monkeypatch):
    import feature_guard as fg

    triggered = {"n": 0}
    monkeypatch.setattr(fg, "_trigger_review", lambda r, **k: triggered.__setitem__("n", triggered["n"] + 1))
    assert fg.note_background_timeout(root, "JARVIS_MEMORY_BUS_MODE", now=7000.0) is False
    assert fg.note_background_timeout(root, "JARVIS_MEMORY_BUS_MODE", now=7001.0) is False
    assert fg.note_background_timeout(root, "JARVIS_MEMORY_BUS_MODE", now=7002.0) is True
    assert _overrides(root)["JARVIS_MEMORY_BUS_MODE"] == "off"
    assert triggered["n"] >= 1


def test_protected_flag_cannot_be_turned_off_by_ceo(root):
    import feature_guard as fg

    def judge(*a, **k):
        return {"decisions": [{"flag": "JARVIS_CONFIRM_POLICY_MODE", "mode": "off",
                               "reason": "想关", "fix_task": ""}]}

    fg.review(root, now=8000.0, judge=judge)
    # 受保护：不得被关闭
    assert _overrides(root).get("JARVIS_CONFIRM_POLICY_MODE") != "off"
    assert _mode("JARVIS_CONFIRM_POLICY_MODE") == "on"


def test_digest_reports_today_decision(root):
    import feature_guard as fg
    from reminder_engine import ReminderEngine, cst_date
    from item_ledger import ItemLedger

    now = 1_700_000_000.0

    def judge(*a, **k):
        return {"decisions": [{"flag": "JARVIS_KNOWLEDGE_MODE", "mode": "shadow",
                               "reason": "观察", "fix_task": ""}]}

    fg.review(root, now=now, judge=judge)
    led = ItemLedger(root)
    eng = ReminderEngine(root, led, clock=lambda: now)
    text, numbers = eng.compose_digest(now)
    assert "功能开关调整" in text
    assert "JARVIS_KNOWLEDGE_MODE→shadow" in text


def test_self_evaluate_static():
    import feature_guard as fg

    data = fg.self_evaluate()
    assert data["module"] == "feature_guard"
    assert set(fg.FEATURE_FLAGS) == set(data["feature_flags"])
