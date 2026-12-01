"""rsec4 fixes: in-flight cap held by running calls, execution intent verbs,
status claims backed by rows, empty progress is not ok, look-alike ledgers."""
from __future__ import annotations

import json
import sqlite3
import threading
import time

import pytest

import secretary
import secretary_reads


def test_inflight_slot_held_until_timed_out_call_really_ends(monkeypatch):
    monkeypatch.setattr(secretary, "_IN_FLIGHT", threading.BoundedSemaphore(1))
    release = threading.Event()
    def slow():
        release.wait(5)
        return "late"
    with pytest.raises(TimeoutError):
        secretary._call_with_deadline(slow, timeout=0.05)
    # The first call is still running: a second must not get a slot.
    with pytest.raises(TimeoutError, match="secretary_capacity"):
        secretary._call_with_deadline(lambda: "x", timeout=0.05)
    release.set()
    time.sleep(0.1)
    assert secretary._call_with_deadline(lambda: "ok", timeout=1) == "ok"


@pytest.mark.parametrize("text", ["帮忙删除这个文件", "运行一下测试", "你去清理日志", "restart the gateway"])
def test_execution_intent_is_recognised(text):
    assert secretary.requires_execution(text)


@pytest.mark.parametrize("text", ["服务器现在怎么样", "任务 t-abc 进度如何", "几点了"])
def test_questions_are_not_execution(text):
    assert not secretary.requires_execution(text)


def _progress(rows):
    return [{"query": "task_progress", "data": {"ok": True, "items": rows}}]


def test_done_claim_needs_done_row():
    assert not secretary._grounded_reply("任务进度", "Sir，任务已完成。", "status",
                                         _progress([{"task_id": "t-1", "state": "running"}]))
    assert secretary._grounded_reply("任务进度", "Sir，任务已完成。", "status",
                                     _progress([{"task_id": "t-1", "state": "done"}]))


def test_empty_progress_never_backs_completion():
    assert not secretary._grounded_reply("任务进度", "Sir，任务已完成。", "status", _progress([]))


def test_empty_task_progress_is_not_ok(tmp_path):
    root = tmp_path
    root.chmod(0o700)
    db = sqlite3.connect(root / "task-ledger.db")
    db.execute("CREATE TABLE tasks(task_id TEXT, state TEXT, title TEXT, updated_at REAL)")
    db.commit(); db.close()
    out = secretary_reads.read_task_progress(root)
    data = out.get("data", out)
    assert data.get("ok") is False and data.get("items") == []


def test_lookalike_ledger_outside_data_root_is_not_evidence(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path / "data"))
    (tmp_path / "data").mkdir()
    fake = [{"query": "sqlite_query", "data": {"ok": True, "source": str(tmp_path / "x" / "task-ledger.db"),
                                               "columns": ["task_id", "state"], "rows": [["t-1", "done"]]}}]
    assert not secretary._grounded_reply("任务进度", "Sir，t-1 已完成。", "status", fake)
    real = [{"query": "sqlite_query", "data": {"ok": True, "source": str(tmp_path / "data" / "task-ledger.db"),
                                               "columns": ["task_id", "state"], "rows": [["t-1", "done"]]}}]
    assert secretary._grounded_reply("任务进度", "Sir，t-1 已完成。", "status", real)


def test_expired_deadline_never_starts_a_call():
    called = []
    with pytest.raises(TimeoutError, match="secretary_deadline"):
        secretary._call_with_deadline(lambda: called.append(1), timeout=0)
    with pytest.raises(TimeoutError, match="secretary_deadline"):
        secretary._call_with_deadline(lambda: called.append(1), timeout=-1)
    assert called == []


@pytest.mark.parametrize("text", ["把日志清除掉", "重置一下配置", "编辑这个文件"])
def test_more_execution_verbs(text):
    assert secretary.requires_execution(text)


def test_status_binds_to_the_named_task_row_and_chinese_states():
    rows = [{"task_id": "t-a", "state": "done"}, {"task_id": "t-b", "state": "running"}]
    assert not secretary._grounded_reply("任务 t-b 进度", "Sir，t-b 已完成。", "status", _progress(rows))
    assert secretary._grounded_reply("任务 t-a 进度", "Sir，t-a 已完成。", "status", _progress(rows))
    assert secretary._grounded_reply("任务进度", "Sir，任务已完成。", "status",
                                     _progress([{"task_id": "t-c", "state": "已完成"}]))


def test_system_status_reads_no_system_logs():
    import inspect, secretary_reads
    assert "/var/log" not in inspect.getsource(secretary_reads.system_status)


def test_web_taskless_answer_is_written_to_the_timeline_once():
    import inspect, web_server
    src = inspect.getsource(web_server)
    i = src.index('handled = task_workers.route_message(ledger, "web:" + identity')
    block = src[i:i + 1200]
    assert 'handled.get("task_id") or not task_workers._env_on("JARVIS_SECRETARY_ANSWER")' in block


def test_numbers_must_match_whole_result_numbers():
    rows = [{"task_id": "t-a", "state": "running", "count": 10}]
    assert not secretary._grounded_reply("磁盘还剩多少", "Sir，还剩 1 个。", "other",
                                         [{"query": "read_file", "data": {"ok": True, "items": rows}}])


def test_model_reason_never_reaches_the_handoff():
    import inspect
    src = inspect.getsource(secretary)
    assert '"秘书判定转 CEO：" +' not in src


def test_structured_query_argument_is_bounded(tmp_path):
    name = next(iter(secretary.READ_QUERIES))
    with pytest.raises(ValueError, match="query_argument"):
        secretary.run_tool(name, {"argument": "x" * 513}, tmp_path)


def test_system_status_without_base_never_falls_back(monkeypatch):
    import secretary_reads
    monkeypatch.delenv("JARVIS_BASE", raising=False)
    out = secretary_reads.system_status()
    assert out["ok"] is False and out["error"] == "jarvis_base_unset"


def test_credential_path_words_cover_auth_and_keys():
    import secretary_reads
    for name in ("auth.json", "api_key.txt", "keys.conf", "db.pwd"):
        assert secretary_reads._CREDENTIAL_WORD.search(name), name


@pytest.mark.parametrize("text", ["把那个进程杀掉", "终止这个任务的进程", "停掉 web 服务"])
def test_kill_verbs_go_to_ceo(text):
    assert secretary.requires_execution(text)


def test_profile_memories_are_filtered_like_rows():
    import secretary_reads
    items = [{"content": "生日 8 月"}, {"content": "api key sk-" + "a" * 40}]
    assert secretary_reads._drop_credential_like(items) == [{"content": "生日 8 月"}]


def test_long_line_ending_in_newline_is_marked_truncated(tmp_path, monkeypatch):
    import secretary_reads
    monkeypatch.setenv("JARVIS_BASE", str(tmp_path))
    path = tmp_path / "data" / "loop-data" / "long.txt"
    path.parent.mkdir(parents=True)
    path.write_text("x" * (secretary_reads.MAX_LINE_BYTES + 50) + "\n", encoding="utf-8")
    import inspect
    src = inspect.getsource(secretary_reads.read_file)
    assert 'long_line = len(raw.rstrip(b"\\r\\n")) > MAX_LINE_BYTES' in src


def test_self_status_timeout_is_a_controlled_result():
    import inspect, secretary_reads
    src = inspect.getsource(secretary_reads.read_self_status)
    assert "except (OSError, ValueError, RecursionError, TimeoutError)" in src


def test_find_files_returns_regular_files_only():
    import inspect, secretary_reads
    assert 'if kind != "file" or not fnmatch' in inspect.getsource(secretary_reads.find_files)


def test_system_status_error_lines_are_sanitized():
    import inspect, secretary_reads
    assert '"text": _sanitize_text(line[:512])' in inspect.getsource(secretary_reads.system_status)


def test_rsec4g_guards(tmp_path):
    import inspect, secretary_reads, os
    a = tmp_path / "a.txt"; a.write_text("hello\n"); os.link(a, tmp_path / "b.txt")
    assert secretary_reads._hardlink_safe(str(a), os.stat(a)) is False
    assert secretary_reads._credential_path("/secret/file.txt")
    src = inspect.getsource(secretary_reads._small_text)
    assert src.index("_content_credential_like(scanned)") < src.index("if tail:")
    assert '"ok": bool(rows)' in inspect.getsource(secretary_reads.read_recent_timeline)
    anth = inspect.getsource(secretary)
    assert "timeout=max(0.001, call_timeout)," in anth and "lambda: anthropic_relay.anthropic_messages_call(" in anth


@pytest.mark.parametrize("text", ["stop the server", "shutdown the daemon", "please reboot it"])
def test_english_stop_verbs_go_to_ceo(text):
    assert secretary.requires_execution(text)


def test_handoff_has_no_top_level_query_list():
    out = secretary._handoff("x", [{"query": "read_file", "data": {"secret": 1}}], [], ["read_file"])
    assert "results" not in out and out["queries"] == ["read_file"]
    assert "secret" not in str({k: v for k, v in out.items() if k != "untrusted_read_summary"})
    assert out["untrusted_read_summary"]["queries"] == ["read_file"]


def test_memory_search_finds_older_matching_fact(tmp_path):
    import sqlite3, secretary_reads
    root = tmp_path
    db = sqlite3.connect(root / "memory.db")
    db.execute("CREATE TABLE facts(id INTEGER PRIMARY KEY, content TEXT, normalized TEXT, status TEXT,"
               " source_session TEXT, source_message TEXT, created_at TEXT)")
    db.execute("INSERT INTO facts(content,normalized,status,created_at) VALUES('Sir 生日在八月','sir生日在八月','active','2020-01-01')")
    for i in range(10):
        db.execute("INSERT INTO facts(content,normalized,status,created_at) VALUES(?,?,'active',?)",
                   (f"新事实{i}", f"新事实{i}", f"2026-01-{i+10:02d}"))
    db.commit(); db.close()
    out = secretary_reads.read_memory(root, "生日")
    assert any("生日" in str(item.get("content")) for item in out.get("items", []))


def test_search_text_marks_long_lines():
    import inspect, secretary_reads
    assert '"truncated": len(text) > MAX_CELL_CHARS' in inspect.getsource(secretary_reads.search_text)


def test_rsec4i_guards():
    import inspect, secretary_reads
    src = inspect.getsource(secretary_reads.read_self_status)
    assert src.index("_content_credential_like(raw, include_short=True)") < src.index("_sr_json.loads(raw)")
    assert 'errors="replace"' in inspect.getsource(secretary_reads._service_status)
    assert "(rows + profile_items)[:_SR_ROWS]" in inspect.getsource(secretary_reads.read_memory)


def test_rsec4j_guards(monkeypatch):
    import inspect, secretary_reads
    monkeypatch.delenv("JARVIS_BASE", raising=False)
    assert secretary_reads._credential_path("仓库根/开发/etc/jarvis/keys.conf.bak")
    assert secretary_reads._credential_path("/etc/jarvis/x.json")
    assert 'result["error"] = _sanitize_text(str(error))' in inspect.getsource(secretary_reads._result)
    assert "except TypeError" not in inspect.getsource(secretary_reads._scan_file_content)
    assert inspect.getsource(secretary_reads._hardlink_safe).strip().endswith("return info.st_nlink <= 1")



def test_files_beyond_scan_limit_are_refused(tmp_path, monkeypatch):
    import secretary_reads
    path = tmp_path / "big.txt"
    path.write_bytes(b"a\n" * (secretary_reads._MAX_SECRET_SCAN_BYTES // 2 + 10))
    out = secretary_reads.read_file(str(path))
    assert out["ok"] is False


def test_socket_only_wraps_explicit_secretary_direct():
    import inspect, jarvis_socket
    assert 'ack.get("secretary_direct") is True' in inspect.getsource(jarvis_socket)


def test_rsec4l_grounding_and_paths():
    import secretary_reads
    assert not secretary._grounded_reply("在吗", "Sir，任务 t-1 已完成。", "chat", [])
    assert not secretary._grounded_reply("在吗", "Sir，有 3 件事。", "chat", [])
    assert secretary._grounded_reply("在吗", "Sir，在。", "chat", [])
    ok = [{"query": "read_file", "data": {"ok": True, "text": "hello"}}]
    assert not secretary._grounded_reply("文件里写了啥", "Sir，9f3a2b1c4d 这个号。", "other", ok)
    assert not secretary._grounded_reply("文件里写了啥", "Sir，那单已完成。", "other",
                                         [{"query": "task_progress", "data": {"ok": True, "items": [{"task_id": "t-1", "state": "running"}]}}])
    assert secretary_reads._credential_path("/etc/jarvis")
    assert secretary_reads._YAML_SECRET_BLOCK.search("private_key: |")


def test_rsec4n_guards():
    import inspect, secretary_reads, jarvis_socket
    # 2026-11-15 起裸词 private 不再算凭据（macOS 的 /private/var 会被误判）；
    # 真正该拦的是带 token/凭据词的那一段。
    assert not secretary_reads._credential_path("/tmp/private-data/report.txt")
    assert secretary_reads._credential_path("/tmp/token/report.txt")
    assert secretary_reads._looks_short_secret("qwertyuiopasdfghjklzxcvbnm")
    assert "secretary.answer_enabled()" in inspect.getsource(jarvis_socket)
    assert "the marker itself must also fit the budget" in inspect.getsource(secretary)


def test_rsec4o_execution_with_control_word_goes_to_ceo():
    import json
    seen = []
    def completer(messages):
        seen.append(1)
        return json.dumps({"action": "reply", "kind": "chat", "difficulty": 0, "confidence": .99, "reply": "Sir，好的。"})
    out = secretary._answer_triage("请停止 web 服务", {}, completer=completer, root=None)
    assert out["route"] == "ceo"


def test_rsec4o_round_call_cap_and_socket_timeout():
    import inspect
    src = inspect.getsource(secretary)
    assert "len(calls) > MAX_CALLS_PER_ROUND" in src


def test_rsec4p_guards(tmp_path):
    import inspect, task_workers
    assert "never start the network call late" in inspect.getsource(secretary._call_with_deadline)
    with pytest.raises(ValueError, match="query_argument"):
        secretary.run_read_queries([{"name": next(iter(secretary.READ_QUERIES)), "argument": "x" * 513}], tmp_path)
    assert "secretary_reads._sanitize_text(str(request.get(\"text\")" in inspect.getsource(task_workers.route_message)


def test_rsec4q_guards():
    import inspect, secretary_reads, jarvis_socket
    assert secretary_reads._content_credential_like(b"db_password: correcthorse12\n")
    assert not secretary_reads._content_credential_like(b'api_key=os.environ.get("X")\n')
    assert 'raise ValueError("oversize_source")  # never parse a partially scanned file' in inspect.getsource(secretary_reads.search_text)
    js = inspect.getsource(jarvis_socket)
    assert "a timeline write failure must not drop the answer" in js
    assert not secretary._grounded_reply("在吗", "Sir，那个活已经办好了。", "chat",
        [{"query": "current_time", "data": {"ok": True, "iso8601": "x"}}])


def test_rsec4r_guards(tmp_path):
    import inspect, secretary_reads
    assert secretary_reads._sanitize_text("see config/password.txt now") == "see [REDACTED] now"
    with pytest.raises(ValueError, match="too_many_queries"):
        secretary.run_read_queries([{"name": "current_time", "argument": ""}] * 9, tmp_path)
    assert 'partial = not raw.endswith((b"\\n", b"\\r"))' in inspect.getsource(secretary_reads.search_text)


def test_rsec4s_guards():
    import inspect, secretary_reads, task_workers
    out = secretary_reads._sr_result({"ok": True, "items": [{"content": "hi"}, {"content": "api key sk-" + "a" * 40}]})
    assert out["items"] == [{"content": "hi"}]
    assert '"mount": _sanitize_text(path)' in inspect.getsource(secretary_reads)
    assert 'not more and not state["skipped"]' in inspect.getsource(secretary_reads.search_text)
    src = inspect.getsource(secretary)
    assert "Ground exactly what will be sent" in src
    assert 'decision_route == "direct" and isinstance(verdict.get("reply"), str)' in inspect.getsource(task_workers)


def test_rsec4t_guards(monkeypatch):
    import inspect, secretary_reads, jarvis_socket
    assert "_open_file(str(path))" in inspect.getsource(secretary_reads.read_self_status)
    monkeypatch.delenv("JARVIS_BASE", raising=False); monkeypatch.delenv("JARVIS_DATA_ROOT", raising=False)
    out = secretary._answer_triage("在吗", {}, completer=lambda m: "{}", root=None)
    assert out["route"] == "ceo"
    assert "secretary timeline write failed" in inspect.getsource(jarvis_socket)


def test_rsec4u_guards(monkeypatch):
    import inspect, secretary_reads
    monkeypatch.delenv("JARVIS_BASE", raising=False); monkeypatch.delenv("JARVIS_DATA_ROOT", raising=False)
    assert secretary._under_data_root("/var/lib/jarvis/loop-data/task-ledger.db") is False
    assert 'if action != "ceo" and requires_execution(text):' in inspect.getsource(secretary)
    assert '"scan_complete": not more and not state["skipped"]' in inspect.getsource(secretary_reads.list_dir)


def test_rsec4v_web_direct_prompt_sanitized():
    import inspect, web_server
    assert 'stored_prompt = secretary_reads._sanitize_text(prompt)' in inspect.getsource(web_server)


def test_rsec4w_guards(tmp_path, monkeypatch):
    import inspect, secretary_reads, task_workers
    assert inspect.getsource(secretary_reads._walk).count('state["skipped"] += 1') >= 2
    assert 'secretary_reads._sanitize_text(decision["reply"])' in inspect.getsource(task_workers)


def test_rsec4x_guards():
    import secretary_reads
    out = secretary_reads._sanitize_text("see /tmp/Ab3dEf9hIj2kLm5nOp7qRs1tUv4w/file")
    assert "Ab3dEf9hIj2kLm5nOp7qRs1tUv4w" not in out
    assert secretary_reads._sanitize_text("/Volumes/data/loop-data/task-ledger.db") == "/Volumes/data/loop-data/task-ledger.db" or "task-ledger" in secretary_reads._sanitize_text("/Volumes/data/loop-data/task-ledger.db")
    assert secretary.requires_execution("把这份报告外发给客户")
    assert secretary.requires_execution("转发一下这封邮件")


def test_rsec4y_guards():
    import inspect, secretary_reads, web_server
    out = secretary._answer_triage("请停止服务", {"active_task": True}, completer=lambda m: "{}", root="/nonexistent")
    assert out["route"] == "ceo"
    assert '"scan_complete": not more and not state["skipped"], "order": "filesystem"' in inspect.getsource(secretary_reads.find_files)
    assert "stored_text = secretary_reads._sanitize_text(stored_text)" in inspect.getsource(web_server)
    assert "IndexError, TimeoutError" in inspect.getsource(secretary_reads._proc_status)


def test_rsec4z_six_fixes(monkeypatch):
    import inspect, threading, secretary_reads
    # 1/2: socket deadline per read; per-thread usage
    src = inspect.getsource(secretary)
    assert "_sock.settimeout(max(0.001, remaining - time.monotonic()))" in src
    assert isinstance(secretary._LAST_USAGE, type(threading.local()))
    assert "complete.last_usage = " not in src
    # 3: running tests is execution
    assert secretary.requires_execution("帮我跑一下测试")
    assert secretary.requires_execution("运行单测看看")
    assert secretary.requires_execution("run the tests")
    assert not secretary.requires_execution("测试结果怎么样")
    # 4: bare credential names masked
    out = secretary_reads._sanitize_text("见 .env 和 password.txt，还有 id_rsa")
    assert ".env" not in out and "password.txt" not in out and "id_rsa" not in out
    assert "报告.md" in secretary_reads._sanitize_text("看 报告.md")
    # 5: timeouts contained
    assert inspect.getsource(secretary_reads.system_status).count("TimeoutError") >= 3
    # 6: controller identity checked
    assert "jarvisctl_untrusted" in inspect.getsource(secretary_reads._service_status)
