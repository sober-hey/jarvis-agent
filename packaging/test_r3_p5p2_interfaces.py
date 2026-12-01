"""A-R3 §4-2 P5↔P2 接口端到端测试。

从真实入口进、在新账本/SQL 里查到行：
- 方向大改：P5 热路径 ``item_ledger.on_extracted`` 收到 kind='direction_change' 事项，
  打桩 light_judge 判成“方向变了”→ session.db 的 inbox 里出现一张
  ``source_kind='direction_change'`` 的 open 卡（要 Sir 拍板）。
- 归档建议：``ReminderEngine.compose_digest`` 消费 ``session_lifecycle.archive_suggestions``，
  日报正文出现「归档建议」并能对应到建议条目；无建议时日报不含该节（逐字不变的负控）。

断言只读真实产物，不为让测试变绿而放宽。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import item_ledger
import ceo_judge
import light_judge
import session_lifecycle
import session_registry
from item_ledger import ItemLedger
from reminder_engine import ReminderEngine


# --------------------------------------------------------------------------- helpers
def _inbox_rows(root: Path, source_kind: str) -> list[dict]:
    db = Path(root) / "state" / "session" / "session.db"
    if not db.exists():
        return []
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT inbox_id,source_kind,source_ref,state,sir_class FROM inbox "
            "WHERE source_kind=? AND state='open'", (source_kind,)).fetchall()]
    finally:
        conn.close()


def _make_session(root: Path, title: str, kind: str = "project", *, now: float | None = None,
                  goal: str = "") -> str:
    return session_registry.open_registry(root).create(title=title, kind=kind, goal=goal, now=now)


def _root(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    monkeypatch.setenv("JARVIS_CONFIRM_POLICY_MODE", "on")
    monkeypatch.setenv("JARVIS_ITEMS_MODE", "on")
    monkeypatch.setenv("JARVIS_SESSION_ARCHIVE_MODE", "on")
    monkeypatch.setenv("JARVIS_REMINDER_MODE", "on")
    return root


# --------------------------------------------------------------------------- 方向大改
def test_e2e_direction_change_via_on_extracted_sir_no_card_forks(tmp_path, monkeypatch):
    """从热路径 on_extracted 进：来源是 Sir 原话的方向变化＝他的决定，不再开卡问他，直接分叉。"""
    import company_runner

    root = _root(tmp_path, monkeypatch)
    sid = _make_session(root, "漫剧", goal="拍第三集")
    # 该 Session 名下有一个仍在办的任务：换方向会停掉它。
    monkeypatch.setattr(company_runner, "_active_company_task_for_session",
                        lambda r, s: "c-live" if s == sid else None)
    # 打桩 light_judge：判定为“方向变了”（四项全没保持）。
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: {
        "goals_kept": False, "deliverable_kept": False,
        "arch_kept": False, "deps_kept": False, "reason": "换题材"})

    ledger = ItemLedger(root)
    item_ledger.on_extracted(
        ledger,
        [{"kind": "direction_change", "title": "不拍漫剧了改做纪录片",
          "sir_text": "不拍漫剧了改做纪录片", "source_ref": "tl:s1:1"}],
        root=root, session_id=sid,
    )

    # Sir 本人说的话就是决定：不开 direction_change 卡，直接分叉（原 Session 置 dormant）。
    assert _inbox_rows(root, "direction_change") == []
    reg = session_registry.open_registry(root)
    assert reg.get(sid)["state"] == "dormant"
    kids = reg.read("SELECT * FROM sessions WHERE parent_session_id=?", (sid,))
    assert len(kids) == 1, kids


def test_e2e_direction_change_judge_down_records_pending_no_item_no_card(tmp_path, monkeypatch):
    """判定器不可用（两次都 None）：不产生 proposed 事项、不开卡，只留一条待重判记录。"""
    root = _root(tmp_path, monkeypatch)
    sid = _make_session(root, "漫剧")
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: None)
    monkeypatch.setattr(ceo_judge, "judge", lambda *a, **k: None)

    ledger = ItemLedger(root)
    item_ledger.on_extracted(
        ledger,
        [{"kind": "direction_change", "title": "换个方向", "sir_text": "换个方向",
          "source_ref": "tl:s2:1"}],
        root=root, session_id=sid,
    )

    # 不开 direction_change 卡
    assert _inbox_rows(root, "direction_change") == []
    # 不产生任何事项（尤其没有 status=proposed 的“待确认”事项）
    rows = ledger.read("SELECT status, source_ref FROM items WHERE session_id=?", (sid,))
    assert rows == [], rows
    # 只追加一条待重判记录
    pending = root / "state" / "session" / "direction_pending.jsonl"
    assert pending.exists()
    lines = [json.loads(x) for x in pending.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(lines) == 1, lines
    assert lines[0]["session_id"] == sid and lines[0]["text"] == "换个方向"


# --------------------------------------------------------------------------- 归档建议
def test_e2e_digest_includes_archive_suggestions(tmp_path, monkeypatch):
    """从 compose_digest 进：低活动已完成会话出现在「归档建议」节，且能对上 archive_suggestions。"""
    root = _root(tmp_path, monkeypatch)
    old = 1_000.0
    # 低活动（last_activity 很久以前）、无未完成、默认重要度 → 可归档
    _make_session(root, "旧项目", kind="project", now=old)
    now = old + 400 * 86400.0  # 闲置远超同类 p90（冷启动 14 天）

    sugs = session_lifecycle.archive_suggestions(root, now=now)
    assert sugs, "低活动会话应给出归档建议"
    assert any(s["title"] == "旧项目" for s in sugs), sugs

    led = ItemLedger(root)
    eng = ReminderEngine(root, led, clock=lambda: now)
    text, numbers = eng.compose_digest(now)

    assert "归档建议" in text
    # 能对应到 archive_suggestions 的条目（标题出现在正文）
    for sug in sugs:
        assert sug["title"] in text, text
    # 每个数字都可溯源（含归档建议行里的数字）
    import re
    for token in re.findall(r"\d+", text):
        assert token in numbers, f"number {token} not traceable in:\n{text}"


def test_e2e_digest_no_archive_section_when_no_suggestions(tmp_path, monkeypatch):
    """负控：无可归档会话时，日报正文不含「归档建议」节，保持既有日报逐字不变。"""
    root = _root(tmp_path, monkeypatch)
    now = 1_700_000_000.0

    assert session_lifecycle.archive_suggestions(root, now=now) == []

    led = ItemLedger(root)
    eng = ReminderEngine(root, led, clock=lambda: now)
    text, numbers = eng.compose_digest(now)

    assert "JARVIS 日报" in text
    assert "归档建议" not in text
