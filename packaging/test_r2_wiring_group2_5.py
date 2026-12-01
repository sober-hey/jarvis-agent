"""端到端接线测试（R2 主脑验收 §4 第 2 组与第 5 组）。

每组都从入口函数进、在新账本/SQL 里查到行：
- 第 2 组：tool_policy.evaluate（花钱 / 不可逆删除）与 session_lifecycle 方向变化入口，
  命中即在 session.db 的 inbox 表开对应 source_kind 的 open 卡。
- 第 5 组：memory_index 检索召回 status='verified' 的知识条目；P3 抽取产出经
  item_ledger.on_extracted 落进 items 账本/事件表。

开关为 off（默认）时逐字不变：不多开一张卡、不多写一行账。断言只读真实产物，
不为让测试变绿而放宽。
"""

from __future__ import annotations

import sqlite3
import sys
import types
from pathlib import Path

import pytest

import light_judge
import memory_bus
import memory_distiller
import memory_index
import session_registry
import tool_policy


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


def _make_session(root: Path, title: str = "项目", kind: str = "project") -> str:
    return session_registry.open_registry(root).create(title=title, kind=kind)


# --------------------------------------------------------------------------- group 2: tool_policy
def test_e2e_tool_policy_spend_opens_inbox(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    monkeypatch.setenv("JARVIS_CONFIRM_POLICY_MODE", "on")

    cfg = tool_policy.PolicyConfig.from_mapping({})
    args = {"amount_cents": 4999, "payee": "ACME"}
    assessment = tool_policy.assess("pay_invoice", args, risk=None)
    result = tool_policy.evaluate(cfg, assessment, args, tainted=False, root=root)

    # 判定本身仍按原六步走（钱最少 ask），额外开了 spend 卡。
    assert result.decision == "ask"
    rows = _inbox_rows(root, "spend")
    assert len(rows) == 1
    assert rows[0]["sir_class"] == "spend"


def test_e2e_tool_policy_irreversible_delete_opens_inbox(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    monkeypatch.setenv("JARVIS_CONFIRM_POLICY_MODE", "on")

    cfg = tool_policy.PolicyConfig.from_mapping({})
    args = {"sql": "DROP TABLE users"}
    assessment = tool_policy.assess("db_exec", args, risk="exec")
    tool_policy.evaluate(cfg, assessment, args, tainted=False, root=root)

    rows = _inbox_rows(root, "irreversible_delete")
    assert len(rows) == 1
    assert rows[0]["sir_class"] == "irreversible_delete"


def test_e2e_tool_policy_off_opens_no_inbox(tmp_path, monkeypatch):
    """JARVIS_CONFIRM_POLICY_MODE=off（默认）：判定照旧，但不多开一张卡。"""
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    monkeypatch.setenv("JARVIS_CONFIRM_POLICY_MODE", "off")

    cfg = tool_policy.PolicyConfig.from_mapping({})
    spend_args = {"amount_cents": 4999, "payee": "ACME"}
    spend = tool_policy.evaluate(cfg, tool_policy.assess("pay_invoice", spend_args, risk=None),
                                 spend_args, tainted=False, root=root)
    del_args = {"sql": "DROP TABLE users"}
    tool_policy.evaluate(cfg, tool_policy.assess("db_exec", del_args, risk="exec"),
                         del_args, tainted=False, root=root)

    assert spend.decision == "ask"  # 六步判定逐字不变
    assert _inbox_rows(root, "spend") == []
    assert _inbox_rows(root, "irreversible_delete") == []


# --------------------------------------------------------------------------- group 2: session_lifecycle
def test_e2e_session_lifecycle_direction_change_forks_no_card(tmp_path, monkeypatch):
    import company_runner
    import session_lifecycle

    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    monkeypatch.setenv("JARVIS_CONFIRM_POLICY_MODE", "on")
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: None)

    sid = _make_session(root, "漫剧", kind="project")
    # 该 Session 名下有一个仍在办的任务：换方向会停掉它。
    monkeypatch.setattr(company_runner, "_active_company_task_for_session",
                        lambda r, s: "c-live" if s == sid else None)

    res = session_lifecycle.apply_direction(
        root, session_id=sid,
        assessment={"continuity": {"目标": False, "交付物": False, "架构": True, "依赖": True},
                    "changed": 2})

    # direction_change 一律不问 Sir：直接分叉，不开卡
    assert res["decision"] == "fork" and res["confirm_needed"] is False
    assert _inbox_rows(root, "direction_change") == []


# --------------------------------------------------------------------------- group 5: knowledge -> memory_index
def test_e2e_memory_index_recalls_verified_knowledge(tmp_path, monkeypatch):
    import knowledge_base

    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    monkeypatch.setenv("JARVIS_MEMORY_BUS_MODE", "on")
    monkeypatch.setenv("JARVIS_KNOWLEDGE_MODE", "on")

    knowledge_base.ensure_categories(root)
    row = knowledge_base.propose(
        title="SQLite WAL 跨进程锁", body="两进程同开同一库会在 executescript 时 database is locked",
        category="工程经验与踩坑", subcategory="数据库",
        source_uri="reflection.db:lesson:x", evidence=["reflection:x"], root=root)
    assert row is not None
    kb_id = memory_index.open_index(root).execute(
        "SELECT kb_id FROM knowledge_items WHERE title=?", ("SQLite WAL 跨进程锁",)).fetchone()[0]
    knowledge_base.verify(kb_id, kind="sir_confirmation", evidence=["sir:ok"],
                          verified_by="sir", root=root)

    # 索引库里 status 已翻到 verified
    status = memory_index.open_index(root).execute(
        "SELECT status FROM knowledge_items WHERE kb_id=?", (kb_id,)).fetchone()[0]
    assert status == "verified"

    # 从 memory_index 检索入口进，能召回该知识
    hits, diag = memory_index.MemoryIndex(root).search("SQLite WAL 锁", session_id=None)
    assert any(h.item_id == kb_id and h.kind == "knowledge" for h in hits)
    assert diag["channels"]["kb"] >= 1


# --------------------------------------------------------------------------- group 5: P3 extraction -> item_ledger
def test_e2e_hot_path_extraction_writes_item(tmp_path, monkeypatch):
    import item_ledger

    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    monkeypatch.setenv("JARVIS_ITEMS_MODE", "on")

    draft = memory_bus.Draft(kind="commitment", content="我明天把月报给你",
                             scope="session:s1", source_kind="daemon", source_ref="tl:s1:1")
    monkeypatch.setattr(memory_bus, "extract_rules", lambda *a, **k: [draft])
    monkeypatch.setattr(light_judge, "judge",
                        lambda *a, **k: {"type": "commitment", "confidence": 0.9, "title": "交付月报"})
    monkeypatch.setattr(memory_distiller, "assess_support",
                        lambda *a, **k: {"supported": False})

    upkeep = memory_index.MemoryUpkeep(root)
    upkeep._extract_and_write("我明天把月报给你", "s1", "tl:s1:1")

    led = item_ledger.ItemLedger(root)
    items = led.read("SELECT item_id,type,title,session_id FROM items")
    assert len(items) == 1
    assert items[0]["type"] == "commitment" and items[0]["session_id"] == "s1"
    events = led.read("SELECT type,body FROM item_events WHERE type='item.created'")
    assert len(events) >= 1
    # 事件行里能查到该事项（items 投影与 item_events 事件账本同时落地）
    assert items[0]["item_id"] in events[0]["body"]


def test_e2e_hot_path_extraction_off_writes_no_item(tmp_path, monkeypatch):
    """JARVIS_ITEMS_MODE=off（默认）：抽取照跑，但不往 items 账本写一行。"""
    import item_ledger

    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    monkeypatch.setenv("JARVIS_ITEMS_MODE", "off")

    draft = memory_bus.Draft(kind="commitment", content="我明天把月报给你",
                             scope="session:s1", source_kind="daemon", source_ref="tl:s1:1")
    monkeypatch.setattr(memory_bus, "extract_rules", lambda *a, **k: [draft])
    monkeypatch.setattr(light_judge, "judge",
                        lambda *a, **k: {"type": "commitment", "confidence": 0.9, "title": "交付月报"})
    monkeypatch.setattr(memory_distiller, "assess_support",
                        lambda *a, **k: {"supported": False})

    memory_index.MemoryUpkeep(root)._extract_and_write("我明天把月报给你", "s1", "tl:s1:1")

    led = item_ledger.ItemLedger(root)
    assert led.read("SELECT item_id FROM items") == []
