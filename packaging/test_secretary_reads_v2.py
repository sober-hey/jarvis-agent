"""Offline secretary read adapters. Run only through the server relgate.

No model, credential or production data access. All stores are minimal subsets
of the actual task_ledger/company_ledger/product_memory/engine schemas.
"""
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import secretary_reads as secretary


READERS = (
    "read_task_progress", "read_recent_timeline", "read_memory",
    "read_self_status", "read_current_time",
)


def _bounded(value):
    assert isinstance(value, dict)
    assert len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")) <= 4096
    # Also cover transports retaining json.dumps' default ASCII escaping.
    assert len(json.dumps(value, allow_nan=False).encode("utf-8")) <= 4096
    return value


def _snapshot(root):
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*") if path.is_file() and not path.is_symlink()
    }


@pytest.fixture
def stores(tmp_path):
    with sqlite3.connect(tmp_path / "task-ledger.db") as db:
        db.execute("CREATE TABLE tasks (task_id TEXT PRIMARY KEY, state TEXT, title TEXT, updated_at REAL)")
        db.executemany("INSERT INTO tasks VALUES (?,?,?,?)", [
            ("t-first", "running", "first task", 1.0),
            ("t-last", "done", "last task", 2.0),
        ])
    with sqlite3.connect(tmp_path / "company.db") as db:
        db.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, summary TEXT, "
                   "result_summary TEXT, created_at REAL)")
        db.execute("INSERT INTO tasks VALUES ('c-one','review','company task','pending review',3)")
    (tmp_path / "engine-home").mkdir()
    with sqlite3.connect(tmp_path / "engine-home" / "state.db") as db:
        db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, "
                   "role TEXT, content TEXT, timestamp TEXT)")
        db.executemany("INSERT INTO messages VALUES (?,?,?,?,?)", [
            (1, "jarvis-timeline-one", "user", "public question", "2026-01-01T00:00:01"),
            (2, "jarvis-timeline-one", "assistant", "public answer", "2026-01-01T00:00:02"),
            (3, "task-one", "assistant", "task private", "2026-01-01T00:00:03"),
            (4, "inner-one", "assistant", "inner private", "2026-01-01T00:00:04"),
            (5, "selftest-one", "assistant", "selftest private", "2026-01-01T00:00:05"),
            (6, "jarvis-timeline-one", "system", "system private", "2026-01-01T00:00:06"),
            (7, "TASK-uppercase", "assistant", "case private", "2026-01-01T00:00:07"),
        ])
    with sqlite3.connect(tmp_path / "memory.db") as db:
        db.execute("CREATE TABLE facts (id TEXT PRIMARY KEY, content TEXT NOT NULL, "
                   "normalized TEXT NOT NULL, source_session TEXT NOT NULL, "
                   "source_message TEXT NOT NULL, created_at TEXT NOT NULL, "
                   "version INTEGER NOT NULL, status TEXT NOT NULL, supersedes TEXT)")
        db.executemany("INSERT INTO facts VALUES (?,?,?,?,?,?,?,?,?)", [
            ("f-live", "我住在天水", "我住在天水", "source-session", "source-msg", "2026-01-03", 1, "active", None),
            ("f-old", "我住在兰州", "我住在兰州", "old-session", "old-msg", "2026-01-02", 1, "corrected", None),
            ("f-gone", "deleted fact", "deletedfact", "gone", "gone", "2026-01-04", 1, "deleted", None),
        ])
    (tmp_path / "daemon.heartbeat").write_text(json.dumps({
        "status": "degraded", "phase": "thinking", "pid": 123,
        "wall_time": 1.0, "logical_time": 2.0, "ticks": 3,
        "timeline_id": "jarvis-timeline-one", "unknown_secret": "not exported",
    }))
    return tmp_path


def test_progress_uses_both_real_ledgers_and_exact_opaque_id(stores):
    result = _bounded(secretary.read_task_progress(stores))
    assert result["ok"]
    assert {item["source"] for item in result["items"]} == {"task-ledger.db", "company.db"}
    exact = secretary.read_task_progress(stores, "t-last")
    assert [item["task_id"] for item in exact["items"]] == ["t-last"]
    assert exact["items"][0]["state"] == "done"


def test_timeline_excludes_background_sessions_and_preserves_order(stores):
    result = _bounded(secretary.read_recent_timeline(stores, "inner-one"))
    assert result["ok"]
    assert [item["content"] for item in result["items"]] == ["public question", "public answer"]
    assert result["source"] == "engine-home/state.db"


def test_memory_active_only_with_original_attribution(stores):
    result = _bounded(secretary.read_memory(stores, "天水"))
    assert result["ok"] and result["vector"] is False
    assert result["retrieval"] == "normalized_literal_substring+profile_context_memory"
    assert len(result["items"]) == 1
    fact = result["items"][0]
    assert fact["id"] == "f-live"
    assert fact["source_session"] == "source-session"
    assert fact["source_message"] == "source-msg"
    assert not secretary.read_memory(stores, "兰州")["items"]
    assert {item["id"] for item in secretary.read_memory(stores)["items"]} == {"f-live"}


def test_status_is_heartbeat_evidence_not_liveness(stores):
    result = _bounded(secretary.read_self_status(stores))
    assert result["ok"] and result["liveness_verified"] is False
    assert result["items"][0]["status"] == "degraded"
    assert result["items"][0]["phase"] == "thinking"
    assert "unknown_secret" not in json.dumps(result)


def test_time_uses_shanghai_without_touching_root(tmp_path):
    absent = tmp_path / "never-created"
    result = _bounded(secretary.read_current_time(absent, "../../somewhere"))
    assert result["timezone"] == "Asia/Shanghai"
    assert datetime.fromisoformat(result["iso8601"]).utcoffset().total_seconds() == 28800
    assert not absent.exists()


@pytest.mark.parametrize("name", READERS)
def test_every_public_read_preserves_all_fixture_bytes_and_names(stores, name):
    before = _snapshot(stores)
    _bounded(getattr(secretary, name)(stores, "'; DROP TABLE tasks; --"))
    assert _snapshot(stores) == before


@pytest.mark.parametrize("name", READERS[:-1])
def test_missing_root_not_created(tmp_path, name):
    absent = tmp_path / "missing"
    result = _bounded(getattr(secretary, name)(absent, "/etc/passwd"))
    assert result["ok"] is False
    assert not absent.exists()


@pytest.mark.parametrize("argument", ["../../outside.db", "' OR 1=1 --", "x'; DROP TABLE facts; --", "file:/etc/passwd?mode=rw"])
def test_arguments_are_data_never_sql_or_path(stores, argument):
    before = _snapshot(stores)
    assert not _bounded(secretary.read_task_progress(stores, argument))["items"]
    assert not _bounded(secretary.read_memory(stores, argument))["items"]
    assert secretary.read_recent_timeline(stores, argument)["items"]
    _bounded(secretary.read_self_status(stores, argument))
    assert _snapshot(stores) == before


def test_nonstring_arguments_never_call_custom_string(stores):
    class Hostile:
        def __str__(self):
            raise AssertionError("untrusted object stringification")
    for name in READERS:
        _bounded(getattr(secretary, name)(stores, Hostile()))


def test_sql_connection_mode_timeout_authorizer_and_progress(stores, monkeypatch):
    original = sqlite3.connect
    observed = {}

    def connect(database, **kwargs):
        observed.update(uri=database, kwargs=kwargs)
        connection = original(database, **kwargs)
        observed["connection"] = connection
        return connection

    monkeypatch.setattr(secretary._sr_sqlite, "connect", connect)
    with pytest.raises(sqlite3.OperationalError, match="not authorized"):
        secretary._sr_select(stores, "memory.db", "SELECT substr(content,1,20) AS content FROM facts LIMIT 1")
    assert "immutable" not in observed["uri"]
    assert observed["kwargs"]["uri"] is True
    assert observed["kwargs"]["timeout"] == 0.05
    with pytest.raises(sqlite3.ProgrammingError):
        observed["connection"].execute("SELECT 1")  # must already be closed
    allowed = (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ)
    for action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
                   sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_CREATE_TEMP_TABLE, sqlite3.SQLITE_PRAGMA):
        assert action not in allowed
        assert secretary._sr_authorize(action, "x", None, "main", None) == sqlite3.SQLITE_DENY
    assert secretary._sr_authorize(sqlite3.SQLITE_FUNCTION, None, "load_extension", None, None) == sqlite3.SQLITE_DENY


@pytest.mark.parametrize("sql", ["DELETE FROM facts", "ATTACH ':memory:' AS injected", "PRAGMA journal_mode=WAL",
                                  "CREATE TEMP TABLE injected(x)", "SELECT load_extension('missing')",
                                  "SELECT 1; DELETE FROM facts"])
def test_private_sql_defense_denies_mutation_and_extension(stores, sql):
    before = _snapshot(stores)
    with pytest.raises((ValueError, sqlite3.Error)):
        secretary._sr_select(stores, "memory.db", sql)
    assert _snapshot(stores) == before


def test_expensive_select_is_interrupted_and_does_not_write(stores):
    before = _snapshot(stores)
    started = time.monotonic()
    with pytest.raises((sqlite3.OperationalError, TimeoutError)):
        secretary._sr_select(stores, "memory.db",
            "SELECT a.id FROM facts a, facts b, facts c, facts d, facts e, facts f, "
            "facts g, facts h, facts i, facts j, facts k, facts l, facts m, facts n, "
            "facts o, facts p, facts q, facts r, facts s, facts t "
            "ORDER BY a.content || b.content || c.content LIMIT 6")
    assert time.monotonic() - started < 1.0
    assert _snapshot(stores) == before


def test_expired_shared_deadline_prevents_second_query(stores):
    with pytest.raises(TimeoutError):
        secretary._sr_select(stores, "memory.db", "SELECT id FROM facts LIMIT 1",
                             deadline=time.monotonic() - 1)


def test_row_text_and_unicode_envelope_limits(stores):
    giant = "汉😀\\\"" * 10000
    with sqlite3.connect(stores / "engine-home" / "state.db") as db:
        db.executemany("INSERT INTO messages VALUES (?,?,?,?,?)", [
            (100 + index, "jarvis-timeline-one", "assistant", giant, "2026-02-01")
            for index in range(30)
        ])
    result = _bounded(secretary.read_recent_timeline(stores))
    assert len(result["items"]) <= 6
    assert result["truncated"] is True
    assert all(len(item["content"]) <= 240 for item in result["items"])
    with sqlite3.connect(stores / "memory.db") as db:
        db.execute("UPDATE facts SET content=? WHERE id='f-live'", (giant,))
    assert len(_bounded(secretary.read_memory(stores))["items"][0]["content"]) <= 240


@pytest.mark.parametrize("payload", [b"[]", b"not json", b"{", b"\xff", b"x" * 8193])
def test_bad_or_oversize_heartbeat_is_bounded_failure(stores, payload):
    (stores / "daemon.heartbeat").write_bytes(payload)
    before = _snapshot(stores)
    assert not _bounded(secretary.read_self_status(stores))["ok"]
    assert _snapshot(stores) == before


@pytest.mark.parametrize("name,relative", [
    ("read_self_status", "daemon.heartbeat"),
    ("read_memory", "memory.db"),
    ("read_recent_timeline", "engine-home/state.db"),
    ("read_task_progress", "task-ledger.db"),
])
def test_fifo_rejected_without_open_or_block(stores, monkeypatch, name, relative):
    target = stores / relative
    target.unlink()
    os.mkfifo(target)
    original_open = Path.open

    def reject_fifo_open(path, *args, **kwargs):
        assert path != target, "FIFO must be rejected before opening"
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", reject_fifo_open)
    started = time.monotonic()
    result = _bounded(getattr(secretary, name)(stores))
    assert time.monotonic() - started < 0.5
    assert "unsafe_source" in json.dumps(result)


def test_symlink_and_parent_symlink_are_rejected(stores, tmp_path):
    original = stores / "memory.db"
    moved = stores / "moved.db"
    original.rename(moved)
    original.symlink_to(moved)
    assert secretary.read_memory(stores)["error"] == "unsafe_source"
    directory = stores / "engine-home"
    actual = stores / "actual-engine"
    directory.rename(actual)
    directory.symlink_to(actual, target_is_directory=True)
    assert secretary.read_recent_timeline(stores)["error"] == "unsafe_source"


def test_live_wal_reads_fresh_commits_without_immutable(stores):
    writer = sqlite3.connect(stores / "memory.db")
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("UPDATE facts SET content='wal-new' WHERE id='f-live'")
        writer.commit()
        assert (stores / "memory.db-wal").stat().st_size > 0
        before = _snapshot(stores)
        result = _bounded(secretary.read_memory(stores))
        assert result["ok"] is True
        assert result["items"][0]["content"] == "wal-new"
        after = _snapshot(stores)
        assert {k: v for k, v in after.items() if not k.endswith("-shm")} == {k: v for k, v in before.items() if not k.endswith("-shm")}
    finally:
        writer.close()


def test_heartbeat_sanitizes_unpaired_surrogates_and_nonfinite_values(stores):
    (stores / "daemon.heartbeat").write_text(
        '{"status":"\\ud800","phase":"idle","wall_time":NaN,"pid":123}')
    result = _bounded(secretary.read_self_status(stores))
    assert result["ok"]
    assert "wall_time" not in result["items"][0]


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_database_sidecar_fifo_is_rejected_before_sqlite_open(stores, monkeypatch, suffix):
    os.mkfifo(stores / ("memory.db" + suffix))

    def forbidden_connect(*args, **kwargs):
        raise AssertionError("SQLite cannot open unsafe sidecars")

    monkeypatch.setattr(secretary._sr_sqlite, "connect", forbidden_connect)
    result = _bounded(secretary.read_memory(stores))
    assert result["error"] == "unsafe_source"

def test_corrupt_database_reports_error_without_repair(stores):
    (stores / "memory.db").write_bytes(b"not a sqlite database")
    before = _snapshot(stores)
    assert not _bounded(secretary.read_memory(stores))["ok"]
    assert _snapshot(stores) == before


def test_h1_sql_cells_are_redacted_and_slice_functions_denied(stores):
    with sqlite3.connect(stores / "memory.db") as db:
        db.execute("ALTER TABLE facts ADD COLUMN live_value TEXT")
        db.execute("UPDATE facts SET live_value=? WHERE id='f-live'", ("«redacted:sk-…»",))
    result = secretary.sqlite_query(stores / "memory.db", "SELECT live_value FROM facts")
    assert result["ok"] is False
    assert result["error"] == "credential_source"
    denied = secretary.sqlite_query(stores / "memory.db", "SELECT substr(value,1,8) FROM facts")
    assert denied["ok"] is False


def test_h2_hardlink_and_short_password_content_are_denied(tmp_path):
    source = tmp_path / "ordinary.txt"
    source.write_text("Ab3dEf9xGh1jKl7m")
    alias = tmp_path / "alias.txt"
    alias.hardlink_to(source)
    assert source.stat().st_nlink > 1
    assert secretary.read_file(str(alias))["error"] == "credential_like_content"


def test_h3_secret_after_64k_and_pem_cross_page_are_denied(tmp_path):
    # pytest names this dir after the test ("…secret…"), which the path rule now
    # refuses by itself; use a neutral subdirectory to exercise the content scan.
    tmp_path = tmp_path.parent / "plain-content-case"
    tmp_path.mkdir(exist_ok=True)
    source = tmp_path / "plain.txt"
    source.write_text("x" * 70000 + "\napi_key: |\n  hidden-value\n")
    assert secretary.read_file(str(source), offset=1)["error"] == "credential_like_content"
    log = tmp_path / "daemon.log"
    log.write_bytes(b"x" * 70000 + b"\n-----BEGIN PRIVATE KEY-----\nsecret\n-----END PRIVATE KEY-----\n")
    with pytest.raises(ValueError, match="credential_like_content"):
        secretary._small_text(str(log), 4096, tail=True)
