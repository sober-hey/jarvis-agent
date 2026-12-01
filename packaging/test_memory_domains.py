"""分记忆库（scope=domain:<name>）与按领域检索的测试（life-memory-r1 C 包 mem）。

覆盖 §7.3 C4：
1. 写一条 domain:location，不带 include_domains 搜不到，带上能搜到；
2. 未知的 domain:xxx 被拒；
3. 模块级 search 能返回分库条目（修 session_context.py:105 的空转）；
4. 分库条目被 2 个会话访问后上卷到 global；
5. _domains_for 的关键词映射。

全部离线：不联网、不读 key、不碰生产树；数据根用 tmp_path。
"""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import pytest

import memory_bus
import memory_index
from memory_index import MemoryIndex

ENTRY = Path(__file__).with_name("chat_entry.py")


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    return base


def _chat():
    """chat_entry 只作为源码入口加载（同 test_chat_entry.py 的取法）。"""
    spec = importlib.util.spec_from_file_location("jarvis_chat_domains", ENTRY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write(root, content: str, domain: str = "location", ref: str = "life:location:2026-11-23"):
    return memory_bus.remember_simple(
        "fact", content, scope=f"domain:{domain}", source="life_memory",
        source_kind="sense", source_ref=ref, importance=0.5, confidence=0.9,
        idem_key=ref, root=root,
    )


# --------------------------------------------------------------------------- #
# 1) 不带 include_domains 搜不到，带上能搜到
# --------------------------------------------------------------------------- #
def test_domain_item_only_visible_with_include_domains(root):
    row = _write(root, "14:10-16:00 在华阳国际商场附近，可能在逛街")
    assert row is not None
    assert row["payload"]["scope"] == "domain:location"
    assert row["payload"]["session_id"] == ""

    idx = MemoryIndex(root)
    idx.sync()
    plain, _diag = idx.search("华阳国际商场", session_id="s-1")
    assert plain == []
    hits, _diag = idx.search("华阳国际商场", session_id="s-1", include_domains=("location",))
    assert [h.content for h in hits] == ["14:10-16:00 在华阳国际商场附近，可能在逛街"]
    assert hits[0].scope == "domain:location"


def test_domain_item_survives_long_content_but_not_over_limit(root):
    # domain 不套原始对话准入（含 “Sir：” 标记也照写），但长度仍受 MAX_RAW_DIALOGUE_CHARS 约束
    ok = _write(root, "Sir：在家办公。" + "x" * 100, ref="life:location:2026-11-24")
    assert ok is not None
    too_long = _write(root, "在家" + "x" * memory_bus.MAX_RAW_DIALOGUE_CHARS,
                      ref="life:location:2026-11-25")
    assert too_long is None


# --------------------------------------------------------------------------- #
# 2) 未知 domain 被拒
# --------------------------------------------------------------------------- #
def test_unknown_domain_rejected(root):
    row = memory_bus.remember_simple(
        "fact", "x", scope="domain:finance", source="life_memory",
        source_kind="sense", source_ref="life:finance:2026-11-23", root=root,
    )
    assert row is None
    assert memory_bus.resolve_scope("domain:finance") is None
    assert memory_bus.resolve_scope("domain:location") == {
        "scope": "domain:location", "session_id": "", "scope_downgraded": False}
    assert set(memory_bus.DOMAINS) == {"location", "health", "recording"}
    assert {"sense", "recording"} <= set(memory_bus.SOURCES)


# --------------------------------------------------------------------------- #
# 3) 模块级 search 能返回分库条目
# --------------------------------------------------------------------------- #
def test_module_level_search_returns_domain_items(root):
    _write(root, "昨晚只睡了 4.2 小时", domain="health", ref="life:health:2026-11-23")
    MemoryIndex(root).sync()
    hits = memory_index.search(root, query="睡了 4.2 小时", limit=5)
    assert [h["content"] for h in hits] == ["昨晚只睡了 4.2 小时"]
    assert hits[0]["scope"] == "domain:health"
    assert set(hits[0]) == {"content", "source_session", "text", "item_id", "scope"}
    assert hits[0]["text"] == hits[0]["content"]
    # 空数据根/坏路径不抛，返回空表
    assert memory_index.search(root / "nope", query="睡了", limit=5) == []


# --------------------------------------------------------------------------- #
# 4) 分库条目被 2 个会话命中后上卷到 global
# --------------------------------------------------------------------------- #
def test_domain_item_promoted_after_two_sessions(root):
    _write(root, "公司的位置在天水秦州区")
    idx = MemoryIndex(root)
    idx.sync()
    for session in ("s-1", "s-2"):
        hits, _diag = idx.search("公司", session_id=session, include_domains=("location",))
        assert hits, session
        idx.record_access(hits, session_id=session)

    assert idx.maybe_promote(root=root, scope_prefix="domain:") == 1
    idx.sync()
    hits, _diag = idx.search("公司", session_id="s-3")  # global 副本不用带 include_domains
    assert any(h.scope == "global" and h.content == "公司的位置在天水秦州区" for h in hits)
    # 幂等：再跑一次不再上卷
    assert idx.maybe_promote(root=root, scope_prefix="domain:") == 0


def test_upkeep_promotes_domains_too(root, monkeypatch):
    # MemoryUpkeep 一轮里除 session: 之外还要再跑一遍 domain:（分库上卷）
    calls: list[str] = []

    def spy(self, *, root=None, scope_prefix="session:"):
        calls.append(scope_prefix)
        return 0

    monkeypatch.setattr(MemoryIndex, "maybe_promote", spy)
    memory_index.MemoryUpkeep(root).run_once()
    assert calls == ["session:", "domain:"]


def test_domain_item_single_session_not_promoted(root):
    _write(root, "在秦州区某小区附近")
    idx = MemoryIndex(root)
    idx.sync()
    hits, _diag = idx.search("秦州区", session_id="s-1", include_domains=("location",))
    idx.record_access(hits, session_id="s-1")
    idx.record_access(hits, session_id="s-1")
    assert idx.maybe_promote(root=root, scope_prefix="domain:") == 0


# --------------------------------------------------------------------------- #
# 5) _domains_for 关键词映射 + chat_entry 接线
# --------------------------------------------------------------------------- #
def test_domains_for_keywords():
    chat = _chat()
    assert chat._domains_for("我昨天去哪了") == ("location",)
    assert chat._domains_for("你好") == ()
    assert chat._domains_for("最近睡得怎么样，昨天去哪了") == ("location", "health")
    assert chat._domains_for("那段录音说了什么") == ("recording",)
    assert chat._domains_for(None) == ()


def test_chat_entry_search_passes_domains():
    src = ENTRY.read_text(encoding="utf-8")
    assert "_domains = _domains_for(prompt)" in src
    assert "k=6 + 2 * len(_domains)" in src
    assert "include_domains=_domains" in src


def test_memory_items_scope_column_keeps_domain(root):
    _write(root, "在朋友家吃饭")
    MemoryIndex(root).sync()
    db = sqlite3.connect(str(root / "state" / "memory" / "memory_index.db"))
    try:
        scopes = [r[0] for r in db.execute("SELECT scope FROM memory_items").fetchall()]
    finally:
        db.close()
    assert scopes == ["domain:location"]
