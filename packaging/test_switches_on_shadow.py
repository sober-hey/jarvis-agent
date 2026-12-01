"""开关上线（影子语义）：shadow 档只写影子记录，不产生真实副作用（不发消息/不拦截/不 park）。"""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    return base


# --------------------------------------------------------------------------- REMINDER
def test_reminder_shadow_does_not_send(root, monkeypatch):
    import reminder_engine as re
    from item_ledger import ItemLedger

    monkeypatch.setenv("JARVIS_REMINDER_MODE", "shadow")
    sent = {"n": 0}

    class _Q:
        def enqueue_intent(self, *a, **k):
            sent["n"] += 1

        def enqueue(self, *a, **k):
            sent["n"] += 1

    eng = re.ReminderEngine(root, ItemLedger(root), clock=lambda: 1_700_000_000.0)
    monkeypatch.setattr(eng, "_outreach_queue", lambda: _Q())

    # 紧急推送：shadow 不发
    assert eng.dispatch_urgent({"item_id": "i1"}, now=1_700_000_000.0) is None
    assert sent["n"] == 0
    # 汇报事件：shadow 不发
    assert eng.report_event("needs_decision", {"ref": "r1"}) is None
    assert sent["n"] == 0
    # 日报投递：shadow 不发
    assert eng.deliver_digest("x", {}, now=1_700_000_000.0) is None
    assert sent["n"] == 0
    # 影子目录留痕
    shadow_root = Path(root) / "state" / "shadow"
    assert shadow_root.exists()


# --------------------------------------------------------------------------- CONFIRM_POLICY
def test_confirm_shadow_does_not_block_or_card(root, monkeypatch):
    import tool_policy
    import sqlite3

    monkeypatch.setenv("JARVIS_CONFIRM_POLICY_MODE", "shadow")
    state = root / "approvals"
    policy = tool_policy.ToolPolicy.for_data_root(
        state.parent,
        config=tool_policy.PolicyConfig.from_mapping({"always_allow_tools": ["sql_exec"]}),
    )
    verdict = policy.check("sql_exec", {"sql": "DROP TABLE t"}, risk="exec")
    # shadow 不拦截：判定不被强制 ask（仍由 always_allow 放行）
    assert verdict.decision == "allow", verdict
    assert "sir_confirm_floor" not in verdict.reasons
    # 不开卡
    db = root / "state" / "session" / "session.db"
    cards = 0
    if db.exists():
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            cards = conn.execute("SELECT count(*) FROM inbox").fetchone()[0]
        finally:
            conn.close()
    assert cards == 0


# --------------------------------------------------------------------------- COORD parked
def test_coord_shadow_does_not_park(root, monkeypatch):
    import coord_ledger
    import conflict_check
    import ceo_judge

    monkeypatch.setenv("JARVIS_COORD_MODE", "shadow")
    monkeypatch.setattr(ceo_judge, "judge", lambda *a, **k: {"decision": "wait", "reason": "冲突"})
    ledger = coord_ledger.open_ledger(root)
    conflicts = [{"kind": "target", "with": "s2", "detail": {}}]
    candidate = {"session_id": "s1", "task_id": "t1", "title": "任务", "ref": "t1"}
    assert conflict_check.handle(root, conflicts, candidate=candidate, ledger=ledger) == "proceed"
    # 影子期绝不写 coord.db 冲突行（不 parked）
    rows = ledger.read("SELECT * FROM conflict_log")
    assert rows == []
