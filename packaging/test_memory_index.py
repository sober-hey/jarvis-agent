"""Tests for memory_index.db projection, search helpers, upkeep and promotion (P3).

Covers S3.1.1 (schema/migration), S3.2.1 (projection rebuildable + supersede),
S3.2.3 (as_of), S3.3.3 (memory upkeep), S3.6.1 (promotion).
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import time
from pathlib import Path

import pytest

import light_judge
import memory_bus
import memory_index
from memory_bus import Draft
from memory_index import MemoryHit, MemoryIndex


# --------------------------------------------------------------------------- #
# fixtures / helpers
# --------------------------------------------------------------------------- #
@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    return base


def make_session_db(root: Path, rows):
    """rows: list of (session_id, title, state)."""
    d = root / "state" / "session"
    d.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(root / "state", 0o700)
    os.chmod(d, 0o700)
    db = sqlite3.connect(d / "session.db")
    db.execute("CREATE TABLE IF NOT EXISTS sessions(session_id TEXT PRIMARY KEY, title TEXT,"
               " state TEXT, kind TEXT)")
    for sid, title, state in rows:
        db.execute("INSERT OR REPLACE INTO sessions VALUES(?,?,?,?)", (sid, title, state, "project"))
    db.commit()
    db.close()


def make_state_db(root: Path, messages):
    """messages: list of (id, session_id, role, content)."""
    d = root / "engine-home"
    d.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(d / "state.db")
    db.execute("CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT,"
               " session_id TEXT, role TEXT, content TEXT, timestamp REAL)")
    for mid, sid, role, content in messages:
        db.execute("INSERT INTO messages(id,session_id,role,content,timestamp) VALUES(?,?,?,?,?)",
                   (mid, sid, role, content, time.time()))
    db.commit()
    db.close()


def write_decision(root: Path, session: str, content: str, *, msg: int = 1,
                   valid_from: float | None = None, supersedes: str | None = None,
                   intent: str = "supersede"):
    if supersedes is None:
        return memory_bus.remember_simple(
            "decision", content, scope=f"session:{session}", source="chat",
            source_kind="chat", source_ref=f"tl:{session}:{msg}", valid_from=valid_from)
    draft = Draft(kind="decision", content=content, scope=f"session:{session}",
                  source_kind="chat", source_ref=f"tl:{session}:{msg}", supersedes=supersedes,
                  supersede_intent=intent, valid_from=valid_from)
    return memory_bus.remember(draft, source="chat")


def item_id(entry) -> str:
    return "m-" + entry["id"][:12]


# --------------------------------------------------------------------------- #
# S3.1.1 schema / permissions / self_evaluate
# --------------------------------------------------------------------------- #
def test_open_index_creates_schema(root):
    db = memory_index.open_index(root)
    try:
        names = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
    finally:
        db.close()
    for table in ("memory_items", "knowledge_items", "index_cursor",
                  "memory_items_fts", "knowledge_items_fts"):
        assert table in names


def test_index_file_permissions(root):
    memory_index.open_index(root).close()
    path = root / "state" / "memory" / "memory_index.db"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE((root / "state" / "memory").stat().st_mode) == 0o700


def test_symlinked_index_refused(root, tmp_path):
    idx_dir = root / "state" / "memory"
    idx_dir.mkdir(parents=True, mode=0o700)
    real = tmp_path / "elsewhere.db"
    real.write_text("x")
    (idx_dir / "memory_index.db").symlink_to(real)
    with pytest.raises(ValueError):
        memory_index.open_index(root)


def test_self_evaluate_is_static(tmp_path, monkeypatch):
    base = tmp_path / "never"
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    info = memory_index.self_evaluate()
    assert set(("module", "domain", "current_version", "known_limitations",
                "global_raw_dialogue_items")) <= set(info)
    assert not base.exists()


# --------------------------------------------------------------------------- #
# S3.1.4 migration
# --------------------------------------------------------------------------- #
def _seed_memory_db(root: Path, active: int = 5, corrected: int = 1):
    import product_memory

    store = product_memory.MemoryStore(root / "memory.db")
    db = sqlite3.connect(str(root / "memory.db"))
    try:
        db.execute("BEGIN IMMEDIATE")
        for i in range(active):
            db.execute(
                "INSERT INTO facts(id,content,normalized,source_session,source_message,created_at,"
                "version,status,supersedes) VALUES(?,?,?,?,?,?,?,?,?)",
                (f"act{i}", f"事实内容{i}", f"事实内容{i}", "s1", "m1",
                 "2026-11-01T00:00:00+00:00", 1, "active", None))
        for i in range(corrected):
            db.execute(
                "INSERT INTO facts(id,content,normalized,source_session,source_message,created_at,"
                "version,status,supersedes) VALUES(?,?,?,?,?,?,?,?,?)",
                (f"cor{i}", f"旧事实{i}", f"旧事实{i}", "s1", "m1",
                 "2026-11-01T00:00:00+00:00", 1, "corrected", None))
        db.execute("COMMIT")
    finally:
        db.close()


def test_migrate_counts_and_hash_match(root):
    _seed_memory_db(root, active=5, corrected=1)
    result = memory_index.migrate_product_facts(root)
    assert result["before_active"] == 5
    assert result["after_active"] == 5
    assert result["skipped"] == 1
    assert result["hash_match"] is True


def test_migrate_idempotent(root):
    _seed_memory_db(root, active=5, corrected=0)
    memory_index.migrate_product_facts(root)
    db = sqlite3.connect(str(root / "mind.db"))
    try:
        first = db.execute("SELECT count(*) FROM entries WHERE category='memory.fact'").fetchone()[0]
    finally:
        db.close()
    memory_index.migrate_product_facts(root)
    db = sqlite3.connect(str(root / "mind.db"))
    try:
        second = db.execute("SELECT count(*) FROM entries WHERE category='memory.fact'").fetchone()[0]
    finally:
        db.close()
    assert first == second == 5


def test_migrate_leaves_memory_db_untouched(root):
    _seed_memory_db(root, active=3, corrected=0)
    before = hashlib.sha256((root / "memory.db").read_bytes()).hexdigest()
    memory_index.migrate_product_facts(root)
    after = hashlib.sha256((root / "memory.db").read_bytes()).hexdigest()
    assert before == after


def test_migrate_writes_backup(root):
    _seed_memory_db(root, active=3, corrected=0)
    result = memory_index.migrate_product_facts(root)
    backup = Path(result["backup"])
    assert backup.exists()
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600


# --------------------------------------------------------------------------- #
# S3.2.1 projection
# --------------------------------------------------------------------------- #
def test_sync_projects_memory_entry(root):
    make_session_db(root, [("s-1", "会话一", "active")])
    entry = write_decision(root, "s-1", "这个方案定了，用 A")
    MemoryIndex(root).sync()
    row = MemoryIndex(root).item(item_id(entry))
    assert row is not None
    assert row["kind"] == "decision"
    assert row["content"] == "这个方案定了，用 A"
    assert row["scope"] == "session:s-1"
    assert row["source_ref"] == "tl:s-1:1"


def test_projection_is_rebuildable(root):
    make_session_db(root, [("s-1", "会话一", "active")])
    write_decision(root, "s-1", "决定一")
    write_decision(root, "s-1", "决定二", msg=2)
    idx = MemoryIndex(root)
    idx.sync()
    before = idx.digest()
    idx.rebuild()
    assert idx.digest() == before


def test_supersede_chain_sets_status_and_valid_to(root):
    make_session_db(root, [("s-1", "会话一", "active")])
    a = write_decision(root, "s-1", "旧决定", valid_from=1000.0)
    b = write_decision(root, "s-1", "新决定", msg=2, valid_from=2000.0, supersedes=item_id(a))
    MemoryIndex(root).sync()
    old = MemoryIndex(root).item(item_id(a))
    assert old["status"] == "superseded"
    assert old["superseded_by"] == item_id(b)
    assert old["valid_to"] == 2000.0


def test_expire_intent_sets_expired(root):
    make_session_db(root, [("s-1", "会话一", "active")])
    a = write_decision(root, "s-1", "旧决定", valid_from=1000.0)
    write_decision(root, "s-1", "新决定", msg=2, valid_from=2000.0, supersedes=item_id(a),
                   intent="expire")
    MemoryIndex(root).sync()
    assert MemoryIndex(root).item(item_id(a))["status"] == "expired"


def test_sync_respects_cursor_incrementally(root):
    make_session_db(root, [("s-1", "会话一", "active")])
    write_decision(root, "s-1", "决定一")
    idx = MemoryIndex(root)
    idx.sync()
    assert idx.sync().scanned == 0


def test_no_physical_delete_in_mind_db(root):
    make_session_db(root, [("s-1", "会话一", "active")])
    write_decision(root, "s-1", "决定一")
    db = sqlite3.connect(str(root / "mind.db"))
    try:
        before = db.execute("SELECT count(*) FROM entries").fetchone()[0]
    finally:
        db.close()
    MemoryIndex(root).sync()
    db = sqlite3.connect(str(root / "mind.db"))
    try:
        after = db.execute("SELECT count(*) FROM entries").fetchone()[0]
    finally:
        db.close()
    assert before == after


def test_entry_missing_source_ref_is_archived_and_counted(root):
    # write directly a memory.decision payload without source_ref
    payload = {"schema": "mem-v1", "kind": "decision", "content": "无来源",
               "content_hash": memory_bus.content_hash("无来源"), "scope": "session:s-1",
               "session_id": "s-1", "source_kind": "chat", "source_ref": "",
               "evidence_ids": [], "confidence": 0.6, "importance": 0.5,
               "valid_from": 1000.0, "supersedes": None, "supersede_intent": "supersede",
               "idem_key": "no-ref-1"}
    memory_bus.append_entry("memory.decision", payload, source="chat", root=root)
    MemoryIndex(root).sync()
    db = memory_index.open_index(root)
    try:
        row = db.execute("SELECT status FROM memory_items WHERE idem_key='no-ref-1'").fetchone()
    finally:
        db.close()
    assert row is not None and row["status"] == "archived"


# --------------------------------------------------------------------------- #
# S3.2.3 as_of
# --------------------------------------------------------------------------- #
def test_as_of_returns_then_valid_version(root):
    make_session_db(root, [("s-1", "会话一", "active")])
    a = write_decision(root, "s-1", "方案甲", valid_from=1000.0)
    write_decision(root, "s-1", "方案乙", msg=2, valid_from=2000.0, supersedes=item_id(a))
    idx = MemoryIndex(root)
    idx.sync()
    hits, _ = idx.search("方案", session_id="s-1", as_of=1500.0)
    assert [h.content for h in hits] == ["方案甲"]
    hits_now, _ = idx.search("方案", session_id="s-1")
    assert [h.content for h in hits_now] == ["方案乙"]


def test_as_of_before_valid_from_returns_empty(root):
    make_session_db(root, [("s-1", "会话一", "active")])
    write_decision(root, "s-1", "方案甲", valid_from=5000.0)
    idx = MemoryIndex(root)
    idx.sync()
    hits, _ = idx.search("方案", session_id="s-1", as_of=1000.0)
    assert hits == []


def test_as_of_filter_before_limit(root):
    make_session_db(root, [("s-1", "会话一", "active")])
    for i in range(20):
        a = write_decision(root, "s-1", f"方案旧{i}", msg=i + 1, valid_from=1000.0 + i)
        write_decision(root, "s-1", f"方案新{i}", msg=100 + i, valid_from=3000.0 + i,
                       supersedes=item_id(a))
    idx = MemoryIndex(root)
    idx.sync()
    hits, _ = idx.search("方案", session_id="s-1", k=5)
    assert len(hits) == 5
    assert all(h.status == "active" for h in hits)


# --------------------------------------------------------------------------- #
# S3.3.3 memory upkeep
# --------------------------------------------------------------------------- #
def _make_hit(item_id_str, session, content, source_ref):
    return MemoryHit(item_id=item_id_str, kind="decision", content=content,
                     scope=f"session:{session}", session_id=session, session_label="",
                     source_kind="chat", source_ref=source_ref, evidence_ids=(),
                     confidence=0.6, importance=0.5, status="active", score=1.0,
                     channels=("fts",), as_of=None)


def test_pending_is_consumed_and_marked(root):
    make_state_db(root, [(1, "s-1", "user", "这个方案定了，用 A")])
    payload = {"schema": "mem-v1", "session_id": "s-1", "source_ref": "tl:s-1:1",
               "prompt_sha256": "x", "reason": "budget", "idem_key": "pend:s-1:1"}
    memory_bus.append_entry("memory.pending", payload, source="chat", root=root)
    upkeep = memory_index.MemoryUpkeep(root)
    upkeep.run_once()
    db = sqlite3.connect(str(root / "mind.db"))
    try:
        n1 = db.execute("SELECT count(*) FROM entries WHERE category='memory.decision'").fetchone()[0]
    finally:
        db.close()
    assert n1 >= 1
    # second round must not add duplicate decisions
    upkeep.run_once()
    db = sqlite3.connect(str(root / "mind.db"))
    try:
        n2 = db.execute("SELECT count(*) FROM entries WHERE category='memory.decision'").fetchone()[0]
    finally:
        db.close()
    assert n1 == n2


def test_pending_unsupported_claim_dropped(root, monkeypatch):
    make_state_db(root, [(1, "s-1", "user", "今天天气不错")])
    payload = {"schema": "mem-v1", "session_id": "s-1", "source_ref": "tl:s-1:1",
               "prompt_sha256": "x", "reason": "budget", "idem_key": "pend:s-1:1"}
    memory_bus.append_entry("memory.pending", payload, source="chat", root=root)
    monkeypatch.setattr(light_judge, "judge",
                        lambda *a, **k: {"items": [{"kind": "fact", "content": "服务器有 999 台"}]})
    memory_index.MemoryUpkeep(root).run_once()
    db = sqlite3.connect(str(root / "mind.db"))
    try:
        n = db.execute("SELECT count(*) FROM entries WHERE category LIKE 'memory.%' "
                       "AND category != 'memory.pending'").fetchone()[0]
    finally:
        db.close()
    assert n == 0


def test_judge_none_keeps_pending_for_next_round(root, monkeypatch):
    make_state_db(root, [(1, "s-1", "user", "今天天气不错")])
    payload = {"schema": "mem-v1", "session_id": "s-1", "source_ref": "tl:s-1:1",
               "prompt_sha256": "x", "reason": "budget", "idem_key": "pend:s-1:1"}
    memory_bus.append_entry("memory.pending", payload, source="chat", root=root)
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: None)
    memory_index.MemoryUpkeep(root).run_once()
    db = sqlite3.connect(str(root / "mind.db"))
    try:
        pending = db.execute("SELECT count(*) FROM entries WHERE category='memory.pending'").fetchone()[0]
        written = db.execute("SELECT count(*) FROM entries WHERE category LIKE 'memory.%' "
                             "AND category != 'memory.pending'").fetchone()[0]
    finally:
        db.close()
    assert pending == 1 and written == 0


def test_turn_watermark_scans_uncovered_messages(root):
    make_state_db(root, [
        (1, "s-1", "user", "这个方案定了，用 A"),
        (2, "s-1", "user", "以后都按这个来"),
        (3, "s-1", "user", "风险是进度"),
    ])
    memory_index.MemoryUpkeep(root).run_once()
    db = sqlite3.connect(str(root / "state" / "memory" / "memory_index.db"))
    try:
        row = db.execute("SELECT last_seq FROM index_cursor WHERE stream='turn_watermark'").fetchone()
    finally:
        db.close()
    assert row is not None and row[0] == 3


def test_upkeep_tick_is_fast(root):
    upkeep = memory_index.MemoryUpkeep(root)
    t0 = time.monotonic()
    upkeep.tick()
    assert (time.monotonic() - t0) < 1.0


def test_no_model_call_in_restricted_child():
    # memory_bus must not import light_judge at all (only daemon upkeep may).
    assert "light_judge" not in dir(memory_bus)


# --------------------------------------------------------------------------- #
# S3.6.1 promotion
# --------------------------------------------------------------------------- #
def test_two_cross_session_hits_promote(root):
    make_session_db(root, [("s-origin", "来源", "active"), ("s-a", "A", "active"),
                           ("s-b", "B", "active")])
    entry = write_decision(root, "s-origin", "重要决定内容")
    idx = MemoryIndex(root)
    idx.sync()
    hit = _make_hit(item_id(entry), "s-origin", "重要决定内容", "tl:s-origin:1")
    idx.record_access([hit], session_id="s-a")
    idx.record_access([hit], session_id="s-b")
    promoted = idx.maybe_promote()
    assert promoted == 1
    db = memory_index.open_index(root)
    try:
        global_rows = db.execute(
            "SELECT promoted_from FROM memory_items WHERE scope='global' AND promoted_from IS NOT NULL"
        ).fetchall()
    finally:
        db.close()
    assert global_rows and global_rows[0]["promoted_from"] == item_id(entry)


def test_same_session_hits_do_not_promote(root):
    make_session_db(root, [("s-origin", "来源", "active")])
    entry = write_decision(root, "s-origin", "单会话内容")
    idx = MemoryIndex(root)
    idx.sync()
    hit = _make_hit(item_id(entry), "s-origin", "单会话内容", "tl:s-origin:1")
    for _ in range(5):
        # same session as origin: access_sessions never records it
        idx.record_access([hit], session_id="s-origin")
    assert idx.maybe_promote() == 0


def test_promotion_is_idempotent(root):
    make_session_db(root, [("s-origin", "来源", "active"), ("s-a", "A", "active"),
                           ("s-b", "B", "active")])
    entry = write_decision(root, "s-origin", "幂等内容")
    idx = MemoryIndex(root)
    idx.sync()
    hit = _make_hit(item_id(entry), "s-origin", "幂等内容", "tl:s-origin:1")
    idx.record_access([hit], session_id="s-a")
    idx.record_access([hit], session_id="s-b")
    idx.maybe_promote()
    idx.maybe_promote()
    db = memory_index.open_index(root)
    try:
        n = db.execute("SELECT count(*) FROM memory_items WHERE promoted_from=?",
                       (item_id(entry),)).fetchone()[0]
    finally:
        db.close()
    assert n == 1


def test_original_item_untouched(root):
    make_session_db(root, [("s-origin", "来源", "active"), ("s-a", "A", "active"),
                           ("s-b", "B", "active")])
    entry = write_decision(root, "s-origin", "原样内容")
    idx = MemoryIndex(root)
    idx.sync()
    hit = _make_hit(item_id(entry), "s-origin", "原样内容", "tl:s-origin:1")
    idx.record_access([hit], session_id="s-a")
    idx.record_access([hit], session_id="s-b")
    idx.maybe_promote()
    row = idx.item(item_id(entry))
    assert row["scope"] == "session:s-origin"
    assert row["content"] == "原样内容"
    assert row["status"] == "active"
