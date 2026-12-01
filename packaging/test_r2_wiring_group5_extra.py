"""A-R2 §4 补充接线：knowledge_base 进检索、requirement_check 进热路径（端到端）。"""

from __future__ import annotations

import json

import item_ledger
import knowledge_base
import memory_index


def _root(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    monkeypatch.setenv("JARVIS_MEMORY_BUS_MODE", "on")
    monkeypatch.setenv("JARVIS_KNOWLEDGE_MODE", "on")
    monkeypatch.setenv("JARVIS_ITEMS_MODE", "on")
    return root


def _verified_kb(root) -> str:
    knowledge_base.ensure_categories(root)
    knowledge_base.propose(
        title="exactly once 投递幂等键",
        body="投递前先落 effect_key，重放时按同一键查预约表，避免重复发送",
        category="工程经验与踩坑", subcategory="数据库",
        source_uri="reflection.db:lesson:y", evidence=["reflection:y"], root=root)
    kb_id = memory_index.open_index(root).execute(
        "SELECT kb_id FROM knowledge_items WHERE title=?", ("exactly once 投递幂等键",)).fetchone()[0]
    knowledge_base.verify(kb_id, kind="sir_confirmation", evidence=["sir:ok"],
                          verified_by="sir", root=root)
    return kb_id


def test_e2e_knowledge_base_is_the_retrieval_source(tmp_path, monkeypatch):
    """从 memory_index 检索入口进：知识命中必须是经 knowledge_base.verified_items 取的。"""
    root = _root(tmp_path, monkeypatch)
    kb_id = _verified_kb(root)

    assert [row["kb_id"] for row in knowledge_base.verified_items(root)] == [kb_id]

    hits, diag = memory_index.MemoryIndex(root).search("投递幂等键", session_id=None)
    assert any(hit.item_id == kb_id and hit.kind == "knowledge" for hit in hits)
    assert diag["channels"]["kb"] >= 1

    # 负控：把公开读包装改成空表，同一个检索就召回不到知识 → 证明走的是它这条路径。
    monkeypatch.setattr(knowledge_base, "verified_items", lambda *a, **k: [])
    hits2, diag2 = memory_index.MemoryIndex(root).search("投递幂等键", session_id=None)
    assert not any(hit.kind == "knowledge" for hit in hits2)
    assert diag2["channels"]["kb"] == 0


def test_e2e_requirement_extraction_writes_checklist(tmp_path, monkeypatch):
    """从热路径 on_extracted 进：带需求的事项在 items 账本里留下必要/建议/可不做清单。"""
    root = _root(tmp_path, monkeypatch)
    ledger = item_ledger.ItemLedger(root)

    created = item_ledger.on_extracted(
        ledger,
        [{
            "kind": "requirement",
            "title": "换办公桌",
            "source_ref": "tl:s9:1",
            "requirement": {
                "goal": "换一张实木桌",
                # acceptance/dependencies/risk 故意缺失 → 必须判成「必要」
                "optional": ["顺便换把椅子"],
            },
        }],
        root=root,
        session_id="s9",
    )
    assert created, "hot path must create the item"

    rows = ledger.read("SELECT item_id, type, attrs_json FROM items WHERE session_id='s9'")
    # 主事项一条 + 「必要」项各落一条 plan 子项（requirement_check 既有语义）
    main = [row for row in rows if row["type"] != "plan"]
    assert len(main) == 1, rows
    assert len(rows) > 1
    attrs = json.loads(main[0]["attrs_json"])
    checklist = attrs.get("checklist") or []
    assert checklist, attrs
    levels = {entry["aspect"]: entry["level"] for entry in checklist}
    assert levels["goal"] == "建议"
    assert levels["acceptance"] == "必要" and levels["risk"] == "必要"
    assert levels["顺便换把椅子"] == "可不做"


def test_e2e_requirement_checklist_failure_never_blocks_ingest(tmp_path, monkeypatch):
    """负控：清单生成抛错时事项照样落地，只留 checklist_error 标记。"""
    root = _root(tmp_path, monkeypatch)
    ledger = item_ledger.ItemLedger(root)

    import requirement_check

    class _Boom:
        def __init__(self, *a, **k):
            raise RuntimeError("checklist unavailable")

    monkeypatch.setattr(requirement_check, "RequirementCheck", _Boom)
    created = item_ledger.on_extracted(
        ledger,
        [{"kind": "requirement", "title": "换办公桌", "requirement": {"goal": "换桌"}}],
        root=root, session_id="s10",
    )
    assert created
    rows = ledger.read("SELECT type, attrs_json FROM items WHERE session_id='s10'")
    main = [row for row in rows if row["type"] != "plan"]
    assert len(main) == 1, rows
    assert json.loads(main[0]["attrs_json"]).get("checklist_error") == "unavailable"
