"""Appended v3 red-team contracts; offline, isolated-root release-gate tests.

No real endpoint, credential file, worker thread, or email delivery is used.
The parent release gate runs this module on the isolated server checkout.
"""
import ast
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import company_ledger
import company_runner
import secretary
import task_workers
from task_ledger import TaskLedger


@pytest.fixture(autouse=True)
def isolated_root(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("JARVIS_TASK_LEDGER_DB", str(tmp_path / "task-ledger.db"))
    monkeypatch.setenv("JARVIS_SECRETARY_ANSWER", "on")
    monkeypatch.setenv("JARVIS_SECRETARY_CLASSIFY", "off")
    monkeypatch.setenv("JARVIS_COMPANY_MODE", "off")
    monkeypatch.setenv("JARVIS_TASK_WORKERS", "1")
    monkeypatch.setenv("JARVIS_TURN_JUDGE", "on")
    # Any test accidentally resolving a real line fails closed, without reading it.
    monkeypatch.setattr(company_ledger, "secretary_endpoint", lambda *a, **kw: None)
    monkeypatch.setattr(secretary, "secretary_endpoint", lambda *a, **kw: None, raising=False)
    monkeypatch.setattr(secretary.urllib.request, "urlopen",
                        Mock(side_effect=AssertionError("network forbidden in redteam tests")))
    monkeypatch.setattr(task_workers, "enabled", lambda: True)


def model(*responses, usages=None):
    values = iter(responses)
    tokens = iter(usages) if usages is not None else None

    def complete(messages):
        payload = json.dumps(next(values), ensure_ascii=False)
        if tokens is not None:
            return {"content": payload, "usage": next(tokens)}
        return payload

    complete.selected_model = "offline-secretary"
    return complete


def tool(name, params=None, kind="query"):
    return {"action": "tools", "kind": kind, "difficulty": 0, "confidence": .99,
            "tools": [{"name": name, "params": params or {}}]}


def reply(text="Sir，在。", kind="chat"):
    return {"action": "reply", "kind": kind, "difficulty": 0,
            "confidence": .99, "reply": text}


def control(kind, shape):
    payload = {"kind": kind, "difficulty": 0, "confidence": .99}
    return {"action": "control", **payload} if shape == "action" else payload


def service_for(root):
    ledger = company_ledger.CompanyLedger(root=root)
    service = company_runner.CompanyService(
        root=root, ledger=ledger, autostart=False, redteam=lambda *a: None,
        policy=company_ledger.default_policy())
    return service, ledger


@pytest.mark.parametrize("shape", ["action", "legacy"])
@pytest.mark.parametrize("kind,expected", [("cancel", "direct"), ("amend", "steer")])
def test_h1_control_action_and_legacy_preserve_routes(tmp_path, kind, expected, shape):
    text = "取消这项任务" if kind == "cancel" else "把要求改成新版"
    result = secretary.triage(text, {"active_task": True},
                              completer=model(control(kind, shape)), root=tmp_path)
    assert result["kind"] == kind
    assert result["route"] == expected
    assert not result.get("reply")
    assert len(result["usage"]) == 1


@pytest.mark.parametrize("shape", ["action", "legacy"])
@pytest.mark.parametrize("kind", ["cancel", "amend"])
def test_h1_task_control_reuses_active_task_without_new_task(tmp_path, monkeypatch, kind, shape):
    ledger = TaskLedger(tmp_path / "task-ledger.db")
    tid = task_workers.submit(ledger, "original", "原要求", ready=False)
    text = "取消这项任务" if kind == "cancel" else "把要求改成新版"
    endpoint = {"base_url": "https://offline.invalid", "api_key": "fixture-only"}
    monkeypatch.setattr(company_ledger, "secretary_endpoint", lambda *a, **kw: endpoint)
    monkeypatch.setattr(secretary, "completer_for", lambda *a, **kw: model(control(kind, shape)))
    result = task_workers.route_message(ledger, "control-one", {"text": text}, root=tmp_path)
    assert result["task_id"] == tid
    with ledger.connection() as db:
        assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1
    task = ledger.get(tid)
    assert task.state == ("cancelled" if kind == "cancel" else "queued")
    assert task.revision == (1 if kind == "cancel" else 2)
    if kind == "amend":
        assert task.brief == text


@pytest.mark.parametrize("shape", ["action", "legacy"])
@pytest.mark.parametrize("kind", ["cancel", "amend"])
def test_h1_company_control_calls_existing_steer_with_identity(tmp_path, monkeypatch, kind, shape):
    service, ledger = service_for(tmp_path)
    tid = ledger.create_task("web", "原要求", origin="web:original")
    text = "取消这项任务" if kind == "cancel" else "把要求改成新版"
    monkeypatch.setattr(service, "secretary_completer", lambda *a: model(control(kind, shape)))
    expected = {"task_id": tid, "text": "existing steer receipt"}
    steer = Mock(return_value=expected)
    monkeypatch.setattr(service, "steer", steer, raising=False)
    assert service.admit(text, identity="web:control") == expected
    steer.assert_called_once_with(tid, text, "web:control")
    assert [row["id"] for row in ledger.list_tasks()] == [tid]


@pytest.fixture
def pinned_route(tmp_path):
    """Execute the actual pinned function, not a hand-written expected-behavior clone."""
    repo = Path(task_workers.__file__).resolve().parents[1]
    source = subprocess.run(
        ["git", "show", "5fdc27ce:packaging/task_workers.py"], cwd=repo,
        check=True, capture_output=True, text=True).stdout
    path = tmp_path / "task_workers_5fdc27ce.py"
    path.write_text(source)
    loaded = path.read_text()
    assert loaded == source
    tree = ast.parse(loaded, filename=str(path))
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "route_message")
    scope = dict(vars(task_workers))
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), scope)
    original = scope["route_message"]
    assert original.__code__.co_filename == str(path)
    assert "decision.get(\"reply\")" not in ast.get_source_segment(loaded, node)
    return original


@pytest.fixture
def minimal_route_ledger(tmp_path):
    """Two independent small real ledgers, with deterministic task IDs for comparison."""
    def make(label):
        ledger = TaskLedger(tmp_path / label / "task-ledger.db")
        return ledger
    return make


@pytest.mark.parametrize("kind", ["chat", "query", "status", "cancel", "amend", "new_task"])
def test_h2_off_route_matches_executed_5fdc27ce_including_reply(
        tmp_path, monkeypatch, pinned_route, minimal_route_ledger, kind):
    monkeypatch.setenv("JARVIS_SECRETARY_ANSWER", "off")
    outputs, states, entered = [], [], []
    for label, route in [("pinned", pinned_route), ("candidate", task_workers.route_message)]:
        ledger = minimal_route_ledger(label)
        with monkeypatch.context() as patcher:
            uuids = iter(["a" * 32, "b" * 32])
            patcher.setattr(task_workers.uuid, "uuid4", lambda: SimpleNamespace(hex=next(uuids)))
            tid = task_workers.submit(ledger, "initial", "原任务", ready=False)
            judge = Mock(return_value={"kind": kind, "reply": "MUST BE IGNORED WHEN OFF"})
            previous_profile = sys.getprofile()

            def profile(frame, event, arg):
                if event == "call" and frame.f_code is pinned_route.__code__:
                    entered.append(frame.f_code.co_filename)

            sys.setprofile(profile)
            try:
                outputs.append(route(ledger, "incoming", {"text": "新的消息", "task_id": tid},
                                     judge=judge, root=tmp_path / label))
            finally:
                sys.setprofile(previous_profile)
            judge.assert_called_once_with("新的消息", None)
            with ledger.connection() as db:
                states.append([tuple(row) for row in db.execute(
                    "SELECT task_id,state,revision,title,brief,lane,dispatch_ready FROM tasks ORDER BY task_id")])
        assert not (tmp_path / label / "engine-home" / "state.db").exists()
    assert len(entered) == 1, "the git-show-loaded original source function must actually execute"
    assert outputs[0] == outputs[1]
    assert states[0] == states[1]
    assert len(states[1]) == (2 if kind == "new_task" else 1)
    if kind in {"chat", "query"}:
        assert outputs == [None, None]
    assert all(not item or "MUST BE IGNORED" not in item["text"] for item in outputs)


def read_timeline(root):
    with sqlite3.connect(root / "engine-home" / "state.db") as db:
        rows = db.execute("SELECT role,content,display_metadata,session_id FROM messages ORDER BY id").fetchall()
        sessions = db.execute("SELECT id,message_count FROM sessions").fetchall()
    return [(role, text, json.loads(meta), sid) for role, text, meta, sid in rows], sessions


def test_h3_task_direct_reply_appends_actual_timeline_database(tmp_path, monkeypatch):
    ledger = TaskLedger(tmp_path / "task-ledger.db")
    result = task_workers.route_message(ledger, "turn-one", {"text": "在吗"}, root=tmp_path,
                                        judge=lambda *a: {"kind": "chat", "reply": "Sir，在。"})
    assert result == {"text": "Sir，在。"}
    rows, sessions = read_timeline(tmp_path)
    assert [(row[0], row[1]) for row in rows] == [("user", "在吗"), ("assistant", "Sir，在。")]
    assert [row[2]["task_delivery_key"] for row in rows] == ["user-turn-one", "secretary-turn-one"]
    assert all(row[2]["task_id"] is None for row in rows)
    assert len(sessions) == 1 and sessions[0][1] == 2
    assert all(row[3] == sessions[0][0] for row in rows)
    with ledger.connection() as db:
        assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


def test_h3_email_helper_taskless_caller_shape_and_actual_timeline(tmp_path, monkeypatch):
    import jarvis_socket
    intercept = Mock(return_value={"text": "Sir，在。", "channel": "email", "secretary_direct": True})
    monkeypatch.setattr(company_runner, "enabled", lambda: True)
    monkeypatch.setattr(company_runner, "intercept", intercept)
    monkeypatch.setattr(jarvis_socket, "company_sender_whitelist", lambda: {"sir@example.test"})
    result = jarvis_socket.company_email_admit(
        {"channel": "email", "from": "sir@example.test", "text": "在吗",
         "message_id": "mail-one", "subject": "fixture", "references": "previous"},
        k1_checked=True, peer_uid_value=os.geteuid())
    assert result == {"text": "Sir，在。", "secretary_reply": True, "task_id": None, "existing": False}
    intercept.assert_called_once_with(
        tmp_path, "email", "在吗", identity="email:mail-one",
        delivery={"subject": "fixture", "message_id": "mail-one", "references": "previous"},
        sender="sir@example.test", service=company_runner.SERVICE_DAEMON)
    rows, sessions = read_timeline(tmp_path)
    assert [(r[0], r[1]) for r in rows] == [("user", "在吗"), ("assistant", "Sir，在。")]
    assert [r[2]["task_delivery_key"] for r in rows] == ["user-mail-one", "secretary-mail-one"]
    assert all(r[2]["task_id"] is None for r in rows)
    assert len(sessions) == 1 and sessions[0][1] == 2


@pytest.mark.parametrize("known", [False, True], ids=["unknown-usage", "known-usage"])
def test_h3_company_persists_both_model_usage_decisions(tmp_path, monkeypatch, known):
    service, ledger = service_for(tmp_path)
    usages = [{"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14},
              {"prompt_tokens": 19, "completion_tokens": 5, "total_tokens": 24}] if known else None
    complete = model(tool("current_time"), reply("Sir，当前时间见系统时钟。", "query"), usages=usages)
    monkeypatch.setattr(service, "secretary_completer", lambda *a: complete)
    assert service.admit("现在几点", identity="web:usage") == {
        "text": "Sir，当前时间见系统时钟。", "channel": "web", "secretary_direct": True}
    with ledger.connection() as db:
        decisions = db.execute(
            "SELECT actor,detail_json FROM decisions WHERE kind='model_usage' ORDER BY at,rowid").fetchall()
    assert len(decisions) == 2
    assert all(row["actor"] == "secretary" for row in decisions)
    records = [json.loads(row["detail_json"]) for row in decisions]
    assert [r["round"] for r in records] == [1, 2]
    assert all(r["model"] == "offline-secretary" for r in records)
    assert [r["usage_status"] for r in records] == ["known" if known else "unknown"] * 2
    assert [r["usage"] for r in records] == (usages if known else [None, None])
    assert all(r["cost_status"] == "unknown" and r["cost_cny"] is None for r in records)
    assert ledger.list_tasks() == []


@pytest.mark.parametrize("kind", ["query", "chat", "status"])
@pytest.mark.parametrize("text,answer", [
    ("任务进度怎么样", "Sir，任务已完成。"),
    ("服务器状态怎么样", "Sir，服务器正常。"),
    ("可用内存有多少", "Sir，可用内存123456 KiB。"),
])
def test_h4_zero_query_factual_replies_escalate(tmp_path, kind, text, answer):
    result = secretary.triage(text, completer=model(reply(answer, kind)), root=tmp_path)
    assert result["route"] == "ceo"
    assert not result.get("reply")


def test_h4_unrelated_clock_read_cannot_ground_task_progress(tmp_path):
    result = secretary.triage("任务进度怎么样", root=tmp_path, completer=model(
        tool("current_time", kind="status"), reply("Sir，任务已完成80%。", "status")))
    assert result["route"] == "ceo"
    assert result["queries"] == ["current_time"]
    assert not result.get("reply")


def test_h4_actual_task_progress_read_can_reply_direct(tmp_path):
    ledger = TaskLedger(tmp_path / "task-ledger.db")
    tid = task_workers.submit(ledger, "task-one", "样例任务", ready=False)
    seen = []

    def complete(messages):
        seen.append(messages)
        if len(seen) == 1:
            return json.dumps(tool("task_progress", {"argument": tid}, kind="status"))
        assert tid in messages[1]["content"] and "queued" in messages[1]["content"]
        return json.dumps(reply("Sir，样例任务仍在排队。", "status"), ensure_ascii=False)

    result = secretary.triage("任务进度怎么样", root=tmp_path, completer=complete)
    assert result["route"] == "direct"
    assert result["reply"] == "Sir，样例任务仍在排队。"
    assert result["queries"] == ["task_progress"] and len(seen) == 2


def test_m_missing_secretary_key_falls_back_to_turn_judge(tmp_path, monkeypatch):
    import turn_judge
    monkeypatch.setenv("JARVIS_SECRETARY_CLASSIFY", "on")
    resolver = Mock(return_value=None)
    fallback = Mock(return_value={"kind": "chat", "source": "model"})
    forbidden = Mock(side_effect=AssertionError("no configured secretary endpoint"))
    monkeypatch.setattr(company_ledger, "secretary_endpoint", resolver)
    monkeypatch.setattr(turn_judge, "judge_for_trace", fallback)
    monkeypatch.setattr(secretary, "triage", forbidden)
    route = {"fixture_route": True}
    assert task_workers.classify("在吗", route, root=tmp_path) == {"kind": "chat", "source": "model"}
    resolver.assert_called_once_with(route, allow_fallback=False)
    fallback.assert_called_once_with("在吗", route)
    forbidden.assert_not_called()


def test_m_classify_on_supplies_active_and_last_reply_context(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_SECRETARY_CLASSIFY", "on")
    monkeypatch.setenv("JARVIS_SECRETARY_ANSWER", "off")
    ledger = TaskLedger(tmp_path / "task-ledger.db")
    task_workers.submit(ledger, "active", "原任务", ready=False)
    endpoint = {"base_url": "https://offline.invalid", "api_key": "fixture-only"}
    resolver = Mock(return_value=endpoint)
    complete = Mock()
    completer_for = Mock(return_value=complete)
    triage = Mock(return_value={"route": "direct", "kind": "chat", "difficulty": 0,
                               "confidence": .99, "reason": "fixture", "source": "model"})
    monkeypatch.setattr(company_ledger, "secretary_endpoint", resolver)
    monkeypatch.setattr(secretary, "completer_for", completer_for)
    monkeypatch.setattr(secretary, "triage", triage)
    assert task_workers.route_message(ledger, "context-one", {
        "text": "继续", "last_reply": "上一句明确上下文"}, root=tmp_path) is None
    assert triage.call_args.args == ("继续", {"active_task": True, "last_reply": "上一句明确上下文"})
    assert triage.call_args.kwargs["completer"] is complete
    resolver.assert_called_once_with(None, allow_fallback=False)
    completer_for.assert_called_once_with(None, endpoint=endpoint, allow_fallback=False)


def test_m_company_official_secretary_endpoint_disables_fallback(tmp_path, monkeypatch):
    service, _ = service_for(tmp_path)
    captured = Mock(return_value=None)
    monkeypatch.setattr(company_ledger, "secretary_endpoint", captured)
    route = {"caller_only": "not-the-official-secretary"}
    assert service.secretary_completer(route) is None
    captured.assert_called_once_with(route, allow_fallback=False)
