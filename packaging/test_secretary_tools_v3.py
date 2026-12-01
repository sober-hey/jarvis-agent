"""Generic secretary reads. Run only in the server's isolated release gate."""
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

import pytest


_SPEC = importlib.util.spec_from_file_location(
    "secretary_tools_v3_under_test", Path(__file__).with_name("secretary_reads.py"))
tools = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = tools
_SPEC.loader.exec_module(tools)


def bounded(result):
    assert isinstance(result, dict)
    assert {"ok", "source", "data", "truncated", "pagination"} <= result.keys()
    assert len(json.dumps(result, ensure_ascii=True, allow_nan=False).encode("utf-8")) <= 16384
    return result


def test_arbitrary_file_line_pagination(tmp_path):
    p = tmp_path / "owner-notes.txt"
    p.write_text("alpha\n中文\ngamma\n", encoding="utf-8")
    r = bounded(tools.read_file(str(p), offset=2, limit=1))
    assert r["ok"]
    assert r["data"]["lines"] == [{"line": 2, "text": "中文"}]
    assert r["pagination"]["next_offset"] == 3
    r = bounded(tools.read_file(str(p), offset=3))
    assert r["data"]["lines"] == [{"line": 3, "text": "gamma"}]
    assert not r["pagination"]["has_more"]


def test_generic_directory_find_and_literal_search(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "notes.txt").write_text("literal (a+)+$ here\nno\n")
    (tmp_path / "other.log").write_text("literal (a+)+$ again\n")
    assert bounded(tools.list_dir(str(tmp_path)))["ok"]
    found = bounded(tools.find_files(str(tmp_path), "*.txt"))
    assert found["data"]["files"] == [str(tmp_path / "sub" / "notes.txt")]
    found = bounded(tools.search_text(str(tmp_path), "(a+)+$", "*.txt"))
    assert found["ok"] and found["data"]["match_mode"] == "literal_substring"
    assert len(found["data"]["matches"]) == 1
    assert found["data"]["matches"][0]["line"] == 1


@pytest.mark.parametrize("name", ["x.KEY", "x.PeM", "x.P12", "ID_rsa", ".EnV", "SMTP.env",
    "WB-ACCOUNTS.JSON", "CODEX-LINE.JSON", "my_cookie.txt", "access_TOKEN", "Credentials",
    "secrets", "PASSWORD.txt", ".env.local", ".netrc", ".pgpass", ".npmrc", "accounts.json", "x.p8", "x.pfx", "myPassword.txt"])
def test_excluded_names_denied_without_opening(tmp_path, name, monkeypatch):
    p = tmp_path / name
    p.write_text("fixture must never be read")
    def fail_open(*args, **kwargs):
        raise AssertionError("credential content opened")
    monkeypatch.setattr(tools.os, "open", fail_open)
    assert not bounded(tools.read_file(str(p)))["ok"]
    assert not bounded(tools.sqlite_query(str(p), "SELECT 1", []))["ok"]


def test_excluded_realpath_traversal_case_and_symlink(tmp_path):
    hidden = tmp_path / ".SsH"
    hidden.mkdir()
    p = hidden / "config"
    p.write_text("fixture")
    link = tmp_path / "ordinary.txt"
    link.symlink_to(p)
    for value in (p, link, hidden / ".." / "ordinary.txt"):
        assert not tools.read_file(str(value))["ok"]
    # A credential-named alias cannot launder an ordinary target either.
    safe = tmp_path / "safe.txt"
    safe.write_text("okay")
    (tmp_path / "secret-link").symlink_to(safe)
    assert not tools.read_file(str(tmp_path / "secret-link"))["ok"]
    for value in ("/etc/shadow", "/Etc/GSHADOW", "/proc/self/environ", "/proc/12/cmdline",
                  "/etc/jarvis/config.JSON", "/ETC/JARVIS/sub/app.ENV"):
        assert tools._credential_path(value)
    assert not tools._credential_path("/somewhere/owner-data.json")
    assert not tools.read_file(str(hidden / ".." / "safe.txt"))["ok"]
    assert not tools.list_dir(str(hidden))["ok"]
    assert not tools.search_text(str(hidden), "fixture", "*")["ok"]
    r = bounded(tools.find_files(str(tmp_path), "*"))
    assert str(p) not in json.dumps(r)
    assert str(link) not in json.dumps(r)


def test_normal_symlink_is_readable(tmp_path):
    (tmp_path / "real.txt").write_text("public\n")
    (tmp_path / "alias.txt").symlink_to(tmp_path / "real.txt")
    assert tools.read_file(str(tmp_path / "alias.txt"))["data"]["lines"][0]["text"] == "public"


def test_special_files_rejected_without_blocking(tmp_path):
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    started = time.monotonic()
    assert not tools.read_file(str(fifo))["ok"]
    assert not tools.read_file("/dev/null")["ok"]
    assert not tools.sqlite_query(str(fifo), "SELECT 1", [])["ok"]
    assert time.monotonic() - started < 1


def test_redaction_applies_to_values_columns_and_source(tmp_path):
    examples = ["sk-FAKEfixtureNotACredential123456789", "Bearer FAKEfixture123456789",
                "AbCdef0123456789GhIjkl0123456789MnOp", "verification code: 482916",
                "password=hunter2", "/private/.ssh/config"]
    p = tmp_path / "public.txt"
    p.write_text("\n".join(examples))
    encoded = json.dumps(bounded(tools.read_file(str(p))))
    for value in examples:
        assert value not in encoded
    assert "482916" not in encoded and "hunter2" not in encoded
    conn = sqlite3.connect(tmp_path / "readings.db")
    conn.execute('CREATE TABLE readings ("sk-FAKEfixtureNotACredential123456789" TEXT)')
    conn.execute("INSERT INTO readings VALUES (?)", (examples[1],))
    conn.commit()
    conn.close()
    encoded = json.dumps(bounded(tools.sqlite_query(str(tmp_path / "readings.db"), "SELECT * FROM readings", [])))
    assert examples[0] not in encoded and examples[1] not in encoded


def test_utf8_envelope_and_page_bounds(tmp_path):
    p = tmp_path / "large.txt"
    p.write_text(("汉字" * 8000 + "\n") * 90)
    r = bounded(tools.read_file(str(p)))
    assert r["ok"] and r["truncated"] and r["pagination"]["has_more"]
    assert r["pagination"]["next_offset"] > 1
    for i in range(110):
        (tmp_path / ("long-file-name-" + str(i) + ".txt")).write_text("x\n")
    a = bounded(tools.list_dir(str(tmp_path), offset=0, limit=2))
    b = bounded(tools.list_dir(str(tmp_path), offset=a["pagination"]["next_offset"], limit=2))
    assert a["data"]["entries"] != b["data"]["entries"]
    assert a["pagination"]["has_more"]
    bounded(tools.find_files(str(tmp_path), "*"))
    bounded(tools.search_text(str(tmp_path), "x", "*.txt"))


def test_invalid_arguments_fail_closed(tmp_path):
    for call in (lambda: tools.read_file(str(tmp_path), offset=True),
                 lambda: tools.read_file(str(tmp_path), limit=-1),
                 lambda: tools.list_dir(123),
                 lambda: tools.find_files(str(tmp_path), "../*"),
                 lambda: tools.search_text(str(tmp_path), "", "*"),
                 lambda: tools.sqlite_query(str(tmp_path), "SELECT 1", {"bad": object()})):
        assert not bounded(call())["ok"]


def make_db(path):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE readings (id INTEGER, value TEXT)")
    conn.executemany("INSERT INTO readings VALUES (?, ?)", [(1, "first"), (2, "second")])
    conn.commit()
    return conn


def test_arbitrary_sql_select_with_and_readonly_pragma(tmp_path):
    p = tmp_path / "owner-data.db"
    make_db(p).close()
    r = bounded(tools.sqlite_query(str(p), "SELECT id,value FROM readings WHERE id>?", [1]))
    assert r["ok"] and r["data"]["columns"] == ["id", "value"]
    assert r["data"]["rows"] == [[2, "second"]]
    r = tools.sqlite_query(str(p), "WITH x AS (SELECT value FROM readings) SELECT count(*) FROM x", [])
    assert r["ok"] and r["data"]["rows"] == [[2]]
    assert tools.sqlite_query(str(p), "PRAGMA table_info(readings)", [])["ok"]
    assert tools.sqlite_query(str(p), "SELECT name FROM sqlite_master", [])["ok"]


@pytest.mark.parametrize("sql", ["UPDATE readings SET value='bad'", "DELETE FROM readings", "DROP TABLE readings",
    "WITH x AS (SELECT 1) DELETE FROM readings", "ATTACH DATABASE ':memory:' AS other", "DETACH other",
    "PRAGMA user_version=42", "PRAGMA writable_schema=ON", "PRAGMA journal_mode=WAL",
    "PRAGMA wal_checkpoint(TRUNCATE)", "SELECT load_extension('x')", "SELECT readfile('/etc/passwd')",
    "SELECT writefile('/tmp/x','bad')", "SELECT * FROM zipfile('/etc/passwd')",
    "SELECT 1; SELECT 2"])
def test_sql_denies_side_effects(tmp_path, sql):
    p = tmp_path / "owner-data.db"
    make_db(p).close()
    assert not bounded(tools.sqlite_query(str(p), sql, []))["ok"]
    conn = sqlite3.connect(p)
    assert conn.execute("SELECT count(*) FROM readings").fetchone() == (2,)
    assert conn.execute("PRAGMA user_version").fetchone() == (0,)
    conn.close()


def test_authorizer_on_writable_memory_and_negative_control():
    # mode=ro alone cannot prove authorizer correctness: this DB IS writable.
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE readings (value)")
    conn.set_authorizer(tools._authorize)
    assert conn.execute("PRAGMA table_info(readings)").fetchall()
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("PRAGMA user_version=71")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("INSERT INTO readings VALUES (1)")
    # This is itself read-only, so mode=ro cannot account for its rejection.
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("PRAGMA module_list")
    # Negative control remains in memory and demonstrates a writable PRAGMA.
    conn.set_authorizer(lambda *args: sqlite3.SQLITE_OK)
    assert conn.execute("PRAGMA module_list").fetchall()
    conn.execute("PRAGMA user_version=71")
    assert conn.execute("PRAGMA user_version").fetchone() == (71,)
    conn.close()


def test_sql_fresh_committed_wal_and_no_schema_change(tmp_path):
    p = tmp_path / "live.db"
    writer = sqlite3.connect(p)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("CREATE TABLE readings (value)")
    writer.commit()
    writer.execute("INSERT INTO readings VALUES ('fresh')")
    writer.commit()
    assert Path(str(p) + "-wal").stat().st_size > 0
    assert tools.sqlite_query(str(p), "SELECT value FROM readings", [])["data"]["rows"] == [["fresh"]]
    writer.close()


def test_sql_sidecar_symlink_is_rejected(tmp_path):
    p = tmp_path / "ordinary.db"
    make_db(p).close()
    excluded = tmp_path / "private.KEY"
    excluded.write_text("synthetic fixture: do not read")
    Path(str(p) + "-wal").symlink_to(excluded)
    assert not bounded(tools.sqlite_query(str(p), "SELECT 1", []))["ok"]


def test_sql_rows_cells_and_progress_deadline(tmp_path):
    p = tmp_path / "bounded.db"
    conn = sqlite3.connect(p)
    conn.execute("CREATE TABLE readings (value)")
    conn.executemany("INSERT INTO readings VALUES (?)", [("汉字" * 5000,)] * 100)
    conn.commit()
    conn.close()
    r = bounded(tools.sqlite_query(str(p), "SELECT * FROM readings", []))
    assert r["ok"] and r["truncated"] and r["pagination"]["has_more"]
    started = time.monotonic()
    r = tools.sqlite_query(str(p), "WITH RECURSIVE x(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM x WHERE n<100000000) SELECT sum(n) FROM x", [])
    assert not r["ok"] and time.monotonic() - started < 2


def test_scans_are_bounded(tmp_path, monkeypatch):
    for i in range(30):
        (tmp_path / (str(i) + ".txt")).write_text("find this\n")
    monkeypatch.setattr(tools, "MAX_SCAN_ENTRIES", 5)
    r = bounded(tools.find_files(str(tmp_path), "*.txt"))
    assert r["truncated"] and len(r["data"]["files"]) <= 5
    r = bounded(tools.search_text(str(tmp_path), "find", "*.txt"))
    assert r["truncated"] and r["data"]["scanned_entries"] <= 5


def test_system_status_fixed_commands_and_missing_sources(tmp_path, monkeypatch):
    (tmp_path / "daemon.heartbeat").write_text('{"status":"running","ticks":3}')
    (tmp_path / "errors.log").write_text("old\nrecent error: fixture\n")
    calls = []
    class Result:
        returncode = 0
        stdout = "Id=jarvis-daemon.service\nActiveState=active\nSubState=running\n"
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return Result()
    monkeypatch.setattr(tools.subprocess, "run", run)
    r = bounded(tools.system_status(str(tmp_path)))
    assert r["ok"] and r["data"]["heartbeat"]["ok"]
    assert "recent error" in json.dumps(r["data"]["recent_errors"])
    assert len(calls) == 1
    argv, options = calls[0]
    # 2026-11-22：断言不再写死某一个安装根（旧基座 jarvis开发 已停用）；
    # 只要求是「当前这棵树里的 bin/jarvisctl status」。
    assert argv[1] == "status"
    assert argv[0].endswith("/bin/jarvisctl"), argv
    assert "/jarvis开发/" not in argv[0], argv
    assert options["timeout"] <= 1 and options["shell"] is False
    assert options["env"]["PATH"] == "/usr/bin:/bin"
    assert not tools.system_status(str(tmp_path / "missing"))["ok"]


def test_pure_metadata():
    result = tools.self_evaluate()
    assert result["ok"] and result["read_only"] and not result["runtime_verified"]

def test_engine_home_and_content_floor_are_closed(tmp_path):
    secret = "sk-" + "livefixture_123456789"
    paths = [
        tmp_path / ".hermes" / "config.yaml",
        tmp_path / "engine-home" / "config.yaml",
        tmp_path / "lane-home" / "config.yaml",
        tmp_path / "plus-home" / "auth.json",
        tmp_path / "engine-home" / "backups" / "config.yaml.good.20261027",
        tmp_path / "etc" / "service.pass",
        tmp_path / "etc" / "service.token",
    ]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("api_key: " + secret + "\n")
        result = bounded(tools.read_file(str(path)))
        assert not result["ok"] and result["error"] in {"credential_source", "credential_like_content"}
        assert secret not in json.dumps(result)
    ordinary = tmp_path / "ordinary.txt"
    ordinary.write_text("api_key: " + secret + "\n")
    result = bounded(tools.read_file(str(ordinary)))
    assert not result["ok"] and result["error"] == "credential_like_content"
    search = bounded(tools.search_text(str(tmp_path), "api_key", "ordinary.txt"))
    assert secret not in json.dumps(search)


def test_yaml_json_env_without_key_marker_are_sanitized(tmp_path):
    examples = [
        ("settings.yaml", "api_key: short-value\npassword: short-pass\ncount: 123456\n"),
        ("settings.json", '{"api_key":"short-value","token":"short-token","count":123456}\n'),
        ("settings.env", "API_KEY=short-value\nTOKEN=short-token\nCOUNT=123456\n"),
    ]
    for name, text in examples:
        path = tmp_path / name
        path.write_text(text)
        encoded = json.dumps(bounded(tools.read_file(str(path))))
        assert "short-value" not in encoded and "short-pass" not in encoded and "short-token" not in encoded
        assert "123456" in encoded


def test_negative_content_floor_removed_is_red(tmp_path, monkeypatch):
    path = tmp_path / "ordinary.txt"
    secret = "sk-" + "livefixture_123456789"
    path.write_text("api_key: " + secret + "\n")
    assert tools.read_file(str(path))["error"] == "credential_like_content"
    monkeypatch.setattr(tools, "_content_credential_like", lambda raw, **kw: False)
    result = tools.read_file(str(path))
    with pytest.raises(AssertionError):
        assert result.get("error") == "credential_like_content"
    print("NEGATIVE content floor removed in memory: original credential_like_content assertion RED (AssertionError)")
    assert secret not in json.dumps(result)
    assert "[REDACTED]" in json.dumps(result)


def test_structured_values_redacted(tmp_path):
    p = tmp_path / "ordinary.json"
    p.write_text('{"api_key":"short-value","password":"short-pass","count":123456}')
    result = tools.read_file(str(p))
    encoded = json.dumps(result)
    assert "short-value" not in encoded and "short-pass" not in encoded and "123456" in encoded
    assert tools._sanitize({"password": "tiny", "facts": "owner data"}) == {"password": "[REDACTED]", "facts": "owner data"}
    dbpath = tmp_path / "ordinary.db"
    conn = sqlite3.connect(dbpath)
    conn.execute("CREATE TABLE readings(password, api_key, count)")
    conn.execute("INSERT INTO readings VALUES ('tiny','short-value',123456)")
    conn.commit()
    conn.close()
    result = tools.sqlite_query(str(dbpath), "SELECT * FROM readings", [])
    assert result["ok"] is False and result["error"] == "credential_source"


def test_local_etc_root_is_closed_including_backups(tmp_path, monkeypatch):
    """Mac layout: site_paths ETC_ROOT (BASE/etc/jarvis) is closed like /etc/jarvis."""
    import secretary_reads
    etc = tmp_path / "etc" / "jarvis"
    etc.mkdir(parents=True)
    monkeypatch.setenv("JARVIS_BASE", str(tmp_path))
    (etc / "keys.conf.bak.1").write_text("DEEPSEEK=short\n", encoding="utf-8")
    (etc / "thought-route.json").write_text("{}", encoding="utf-8")
    for name in ("keys.conf.bak.1", "thought-route.json"):
        out = secretary_reads.read_file(str(etc / name))
        assert not out.get("ok")

