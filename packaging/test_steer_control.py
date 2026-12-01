"""P1 dispatch barriers, race table and bounded fake-provider integration."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import threading
import time
import types
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

lm = pytest.importorskip("task_ledger", reason="P0 module absent in unchanged baseline")
sc = pytest.importorskip("steer_control", reason="P1 module absent in unchanged baseline")
import chat_launcher as launcher
from conversation_worker import ConversationWorker
from jarvis_socket import JarvisSocketServer


def wait_for(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(.01)
    assert predicate(), "barrier not reached"


@pytest.fixture
def enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_TASK_LEDGER", "on")
    monkeypatch.setenv("JARVIS_STEER_MODE", "cancel_before_dispatch")
    monkeypatch.setenv("JARVIS_TASK_LEDGER_DB", str(tmp_path / "ledger.db"))
    return lm.TaskLedger(tmp_path / "ledger.db")


def controller(ledger, abort=lambda _: "not_live"):
    ledger.record_inbound("m1", {"text": "A"})
    tid = ledger.create_task("m1", "A")
    ctl = sc.SteerController(ledger, "abort_inflight", abort=abort)
    ctx = ctl.begin(tid, uuid.uuid4().hex)
    ctx.dispatched = True
    return ctl, ctx


def test_race_natural_completion_during_abort(enabled):
    ctl, ctx = controller(enabled)
    ctl.on_correction(ctx.task_id, "m2", "B")
    assert enabled.attempt(ctx.attempt_id).state == "dispatched"
    enabled.finish_attempt(ctx.attempt_id, "completed", "A")
    assert enabled.attempt(ctx.attempt_id).state == "completed"
    assert enabled.get(ctx.task_id).revision == 2


def test_race_worker_delivers_after_abort(enabled):
    ctl, ctx = controller(enabled, abort=lambda _: "aborted")
    ctl.on_correction(ctx.task_id, "m2", "B")
    enabled.finish_attempt(ctx.attempt_id, "completed", "A")
    sent = []
    assert ctl.deliver(ctx, lambda: sent.append("A")) is False
    assert sent == []
    assert any(e.event == "stale_revision" for e in enabled.events(ctx.task_id))


def test_race_two_corrections_bump_twice_abort_once(enabled):
    calls = []
    def abort(aid):
        # Verify commit precedes the irreversible kill action.
        assert enabled.get(ctx.task_id).revision == 2
        assert enabled.revisions(ctx.task_id)[-1]["delta"] == "B"
        calls.append(aid)
        return "aborted"
    ctl, ctx = controller(enabled, abort)
    ctl.on_correction(ctx.task_id, "m2", "B")
    ctl.on_correction(ctx.task_id, "m3", "C")
    assert calls == [ctx.attempt_id]
    assert enabled.get(ctx.task_id).revision == 3
    assert enabled.live_attempt(ctx.task_id) is None
    new = ctl.begin(ctx.task_id, uuid.uuid4().hex)
    assert new.revision == 3


def test_race_correction_after_waiting_sir(enabled):
    ctl, ctx = controller(enabled)
    enabled.finish_attempt(ctx.attempt_id, "completed", "please clarify")
    enabled.transition(ctx.task_id, "waiting_sir")
    assert ctl.on_correction(ctx.task_id, "m2", "B") == "queued"
    assert enabled.get(ctx.task_id).state == "queued"
    assert enabled.get(ctx.task_id).revision == 2


def test_race_restart_between_abort_and_reopen(enabled):
    ctl, ctx = controller(enabled, abort=lambda _: "aborted")
    ctl.on_correction(ctx.task_id, "m2", "B")
    reopened = lm.TaskLedger(enabled.path)
    restarted = sc.SteerController(reopened)
    assert restarted.recover_queued() == [ctx.task_id]
    new = restarted.begin(ctx.task_id, uuid.uuid4().hex)
    assert new.revision == 2
    assert [r["delta"] for r in reopened.revisions(ctx.task_id)] == ["A", "B"]


def test_l3_fragment_is_supplement_not_abort(enabled):
    calls = []
    ctl, ctx = controller(enabled, abort=lambda aid: calls.append(aid))
    ctx.fragment_emitted = True
    assert ctl.on_correction(ctx.task_id, "m2", "B") == "supplement"
    assert calls == []
    enabled.finish_attempt(ctx.attempt_id, "completed", "A")
    sent = []
    assert ctl.deliver(ctx, lambda: sent.append("A") or True)
    assert sent == ["A"]
    assert enabled.get(ctx.task_id).state == "queued"


def make_lane(tmp_path, handler):
    server = JarvisSocketServer(db_path=tmp_path / "mind.db", inbox_path=tmp_path / "inbox.db",
                                socket_path=tmp_path / "sock", chat_handler=handler)
    server._prepare_inbox()
    worker = ConversationWorker(server, merge_seconds=0, quiet_seconds=0, poll_seconds=.01)
    return server, worker


def start_pump(worker):
    errors = []
    def run():
        try:
            worker._pump_once()
        except BaseException as exc:
            errors.append(exc)
    thread = threading.Thread(target=run)
    thread.start()
    return thread, errors


def finish_pump(thread, errors):
    thread.join(45)
    assert not thread.is_alive(), "worker did not finish"
    assert errors == []


@pytest.mark.parametrize("ledger_mode,steer_mode", [("shadow", "abort_inflight"), ("off", "abort_inflight"), ("on", "off")])
def test_shadow_and_off_keep_legacy_behavior(tmp_path, monkeypatch, ledger_mode, steer_mode):
    monkeypatch.setenv("JARVIS_TASK_LEDGER", ledger_mode)
    monkeypatch.setenv("JARVIS_STEER_MODE", steer_mode)
    monkeypatch.setenv("JARVIS_TASK_LEDGER_DB", str(tmp_path / "ledger.db"))
    seen = []
    server, worker = make_lane(tmp_path, lambda text, identity: seen.append((text, identity)) or "OK")
    a = server._enqueue_chat("A")
    b = server._enqueue_chat("B")
    worker._pump_once()
    assert seen == [("A\n\nB", a)]
    assert server._chat_result(a)["reply"] == server._chat_result(b)["reply"] == "OK"
    if ledger_mode == "off":
        assert not (tmp_path / "ledger.db").exists()
    else:
        with lm.TaskLedger(tmp_path / "ledger.db").connection() as db:
            assert {r[0] for r in db.execute("SELECT msg_id FROM inbound_messages")} == {a, b}


@pytest.mark.parametrize("outcome", ["success", "pre_dispatch_retry", "unknown_failure"])
def test_default_shadow_single_message_matches_pre_async_bytes(tmp_path, monkeypatch, outcome):
    """Compare actual pre-P1 worker/socket code, not the candidate's off branch.

    The handler boundary captures prompt/identity bytes; completion/failure and
    polling capture the reply path. This does not assert model determinism.
    """
    monkeypatch.delenv("JARVIS_TASK_LEDGER", raising=False)
    monkeypatch.delenv("JARVIS_STEER_MODE", raising=False)
    ledger_path = tmp_path / "ledger.db"
    monkeypatch.setenv("JARVIS_TASK_LEDGER_DB", str(ledger_path))
    assert lm.ledger_mode() == "shadow"
    assert sc.steer_mode() == "cancel_before_dispatch"
    base = "8f67467b9e61af22aefa772c572ef6875709b3f7"
    repo = Path(__file__).resolve().parents[1]

    def load_baseline(name):
        source = subprocess.check_output(
            ["git", "show", f"{base}:packaging/{name}.py"], cwd=repo,
        )
        module = types.ModuleType("_pre_async_" + name)
        module.__file__ = str(repo / "packaging" / (name + ".py"))
        exec(compile(source, module.__file__, "exec"), module.__dict__)
        return module

    old_worker = load_baseline("conversation_worker").ConversationWorker
    old_server = load_baseline("jarvis_socket").JarvisSocketServer
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=17))
    message = " \tSir：保留内部空白  和 emoji 🐂\r\n第二行 e\u0301\n "
    reply = "  答复：原样保留\r\nB 🐂\t "

    def run(server_class, worker_class, directory):
        directory.mkdir()
        trace = []
        calls = 0

        def wire(value):
            return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        def handler(text, identity):
            nonlocal calls
            calls += 1
            trace.append(("handler", text.encode("utf-8"), identity.encode("utf-8")))
            assert launcher._STEER_CONTEXT.get() is None
            if outcome == "pre_dispatch_retry" and calls == 1:
                raise launcher.NotDispatched("test refusal")
            if outcome == "unknown_failure":
                raise RuntimeError("test unknown")
            return reply

        class ObservedServer(server_class):
            def complete_dialogue(self, identities, text):
                trace.append(("complete", wire(identities), text.encode("utf-8")))
                return super().complete_dialogue(identities, text)

            def fail_dialogue(self, identities, error):
                trace.append(("fail", wire(identities), error.encode("utf-8")))
                return super().fail_dialogue(identities, error)

        server = ObservedServer(db_path=directory / "mind.db", inbox_path=directory / "inbox.db",
                                socket_path=directory / "sock", chat_handler=handler)
        server._prepare_inbox()
        worker = worker_class(server, merge_seconds=0, quiet_seconds=0,
                              retry_backoff_seconds=0,
                              log=lambda event, **fields: trace.append(("log", wire([event, fields]))))
        identity = server._enqueue_chat(message)
        assert worker._pump_once() is True
        trace.append(("poll", wire(server._chat_result(identity))))
        assert worker._pump_once() is False
        assert worker.in_flight() == 0
        return trace, identity

    before, identity = run(old_server, old_worker, tmp_path / "before")
    assert not ledger_path.exists()
    after, same_identity = run(JarvisSocketServer, ConversationWorker, tmp_path / "after")
    assert identity == same_identity
    assert before == after
    assert after[0] == ("handler", message.strip().encode("utf-8"), identity.encode("utf-8"))
    with lm.TaskLedger(ledger_path).connection() as db:
        rows = db.execute("SELECT msg_id,text,task_id,decision FROM inbound_messages").fetchall()
        assert [tuple(row) for row in rows] == [(identity, message, None, None)]
        for table in ("tasks", "task_revisions", "task_attempts", "task_events", "task_effects"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_l0_latest_primary_with_chronological_context(tmp_path, enabled):
    seen = []
    server, worker = make_lane(tmp_path, lambda text, _: seen.append(text) or "B")
    a, b = server._enqueue_chat("A"), server._enqueue_chat("B")
    worker._pump_once()
    assert "同一轮里 Sir 先后说的" in seen[0]
    assert "以最后一句为准" in seen[0]
    assert seen[0].endswith("Sir 最新指令：\nB")
    assert server._chat_result(a)["state"] == "superseded"
    assert server._chat_result(b)["reply"] == "B"
    tid = enabled.task_for_msg(a)
    assert [r["delta"] for r in enabled.revisions(tid)] == ["A", "B"]


def test_l1_new_message_before_actual_dispatch(tmp_path, enabled):
    preparing, proceed = threading.Event(), threading.Event()
    dispatched = []
    def handler(text, identity):
        ctx = launcher._STEER_CONTEXT.get()
        if ctx.revision == 1:
            preparing.set()
            assert proceed.wait(5)
        with ctx.dispatch_guard():
            dispatched.append(text)
        return "B"
    server, worker = make_lane(tmp_path, handler)
    a = server._enqueue_chat("A")
    thread, errors = start_pump(worker)
    assert preparing.wait(5)
    b = server._enqueue_chat("B")
    proceed.set()
    finish_pump(thread, errors)
    assert len(dispatched) == 1 and dispatched[0].endswith("B")
    assert server._chat_result(b)["reply"] == "B"
    assert [att.state for att in enabled.attempts(enabled.task_for_msg(a))] == ["aborted", "completed"]


def test_steer_supersedes_inflight(tmp_path, enabled):
    """Case 1 send fence: B arrives AFTER dispatch; deleting fence must fail."""
    dispatched, finish_old = threading.Event(), threading.Event()
    seen = []
    def handler(text, identity):
        ctx = launcher._STEER_CONTEXT.get()
        with ctx.dispatch_guard():
            seen.append(text)
        if len(seen) == 1:
            dispatched.set()
            assert finish_old.wait(5)
            return "按 A 的旧答案"
        return "B 的答案"
    server, worker = make_lane(tmp_path, handler)
    a = server._enqueue_chat("A")
    thread, errors = start_pump(worker)
    assert dispatched.wait(5)
    b = server._enqueue_chat("B")
    wait_for(lambda: enabled.task_for_msg(b))
    finish_old.set()
    finish_pump(thread, errors)
    assert server._chat_result(b).get("reply") == "B 的答案"
    assert "reply" not in server._chat_result(a)
    assert len(seen) == 2
    tid = enabled.task_for_msg(a)
    assert enabled.get(tid).state == "done"
    assert any(e.event == "stale_revision" for e in enabled.events(tid))


def test_case5_off_negative_control_reproduces_old_answer(tmp_path, enabled, monkeypatch):
    monkeypatch.setenv("JARVIS_STEER_MODE", "off")
    dispatched, release = threading.Event(), threading.Event()
    def handler(text, _):
        if text == "A":
            dispatched.set()
            assert release.wait(5)
        return text + " 的答案"
    server, worker = make_lane(tmp_path, handler)
    a = server._enqueue_chat("A")
    thread, errors = start_pump(worker)
    assert dispatched.wait(5)
    b = server._enqueue_chat("B")
    release.set()
    finish_pump(thread, errors)
    worker._pump_once()
    assert server._chat_result(a)["reply"] == "A 的答案"
    assert server._chat_result(b)["reply"] == "B 的答案"


def test_broken_ledger_and_broken_log_do_not_fail_lane(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_TASK_LEDGER_DB", str(tmp_path))  # directory, not database
    monkeypatch.setenv("JARVIS_TASK_LEDGER", "on")
    server, worker = make_lane(tmp_path, lambda *_: "still alive")
    worker.log = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("log broken"))
    identity = server._enqueue_chat("hello")
    worker._pump_once()
    assert server._chat_result(identity)["reply"] == "still alive"


@pytest.mark.parametrize("kind", ["cold", "warm"])
def test_abort_attempt_real_process_and_idempotence(kind):
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    aid = uuid.uuid4().hex
    handle = proc
    if kind == "warm":
        handle = object.__new__(launcher._WarmChild)
        handle.process = proc
    try:
        launcher._register_live(aid, kind, handle)
        assert launcher.abort_attempt(aid) == "aborted"
        assert proc.poll() is not None
        assert launcher.abort_attempt(aid) == "aborted"
        with pytest.raises(launcher.AttemptAborted):
            launcher._unregister_live(aid)
        assert launcher.abort_attempt(aid) == "not_live"
    finally:
        launcher.kill_group(proc)
        proc.wait(timeout=5)
        launcher._LIVE_ATTEMPTS.pop(aid, None)


def test_fragment_abort_linearization():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    aid = uuid.uuid4().hex
    try:
        launcher._register_live(aid, "cold", proc)
        seen = []
        launcher._fragment_callback(aid, seen.append)("visible")
        assert launcher.abort_attempt(aid) == "fragment_emitted"
        assert proc.poll() is None
        assert seen == ["visible"]
    finally:
        launcher._unregister_live(aid)
        launcher.kill_group(proc)
        proc.wait(timeout=5)


@pytest.mark.parametrize("path_kind", ["cold", "warm"])
def test_l2_fake_http_abort_resolves_and_only_publishes_revision2(tmp_path, enabled, monkeypatch, path_kind):
    """Real launcher + child + local fake HTTP, no provider credentials/network."""
    monkeypatch.setenv("JARVIS_STEER_MODE", "abort_inflight")
    # A fresh real engine can need >25s before its first request on this test host.
    # These are bounded startup watchdogs, not a latency acceptance criterion;
    # the event barriers and abort/history assertions below remain authoritative.
    request_wait = 90
    engine_timeout = 120
    first_request, second_request, release_first = (threading.Event() for _ in range(3))
    calls = []
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(body)
            index = len(calls)
            if index == 1:
                first_request.set()
                release_first.wait(2 * request_wait)
            else:
                second_request.set()
            content = "按 A 的旧答案" if index == 1 else "B 的答案"
            data = json.dumps({"id": "fake", "model": "fake-test-model", "object": "chat.completion", "created": 1,
                               "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}]}).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass
        def log_message(self, *args):
            pass
    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    http_thread = threading.Thread(target=http.serve_forever, daemon=True)
    http_thread.start()
    root = launcher.prepare_root(tmp_path / "engine")
    session = launcher.timeline_identity(root)
    config = {"model": "fake-test-model", "provider": "custom",
              "base_url": f"http://127.0.0.1:{http.server_port}/v1", "api_mode": "chat_completions",
              "context_length": 256000, "reasoning_effort": "high"}
    kwargs = {"bootstrap": launcher.CHILD_BOOTSTRAP + "\n# force isolated cold test\n"} if path_kind == "cold" else {}
    def handler(text, identity):
        return launcher.launch(config, "FAKE-STEER-ONLY", text, root, session,
                               test_port=http.server_port, timeout=engine_timeout, attempt_id=identity, **kwargs)["text"]
    server, worker = make_lane(tmp_path, handler)
    a = server._enqueue_chat("数据是 A，按这个算")
    started = time.monotonic()
    thread, errors = start_pump(worker)
    try:
        assert first_request.wait(request_wait), errors
        first_seconds = time.monotonic() - started
        tid = enabled.task_for_msg(a)
        att = enabled.live_attempt(tid)
        assert att is not None
        with launcher._LIVE_LOCK:
            assert launcher._LIVE_ATTEMPTS[att.attempt_id]["kind"] == path_kind
        b = server._enqueue_chat("不对，是 B")
        corrected = time.monotonic()
        assert second_request.wait(request_wait), errors
        print(f"L2 {path_kind}: first_request={first_seconds:.2f}s "
              f"correction_to_second_request={time.monotonic() - corrected:.2f}s")
        release_first.set()
        finish_pump(thread, errors)
        assert server._chat_result(b).get("reply") == "B 的答案"
        assert "reply" not in server._chat_result(a)
        attempts = enabled.attempts(tid)
        assert [a.state for a in attempts] == ["aborted", "completed"]
        assert [a.revision for a in attempts] == [1, 2]
        record = json.loads(launcher.attempt_path(root, attempts[0].attempt_id).read_text())
        assert record["state"] == "resolved"
        assert "aborted_by_steer" in record["resolution"]["note"]
        assert launcher.unresolved_attempts(root) == []
        assert any(e.event == "abort_requested" for e in enabled.events(tid))
        with sqlite3.connect(root / "engine-home/state.db") as db:
            public = db.execute("SELECT content FROM messages WHERE session_id=? AND role='assistant'", (session,)).fetchall()
        assert public == [("B 的答案",)]
        assert len(calls) == 2
    finally:
        release_first.set()
        thread.join(engine_timeout + 10)
        launcher.close_warm_engines()
        http.shutdown()
        http.server_close()


def test_worker_recovers_idle_queued_revision(tmp_path, enabled):
    enabled.record_inbound("m1", {"text": "A"})
    tid = enabled.create_task("m1", "A")
    enabled.start_attempt(tid, "old")
    enabled.bump_revision(tid, "m2", "B")
    enabled.finish_attempt("old", "aborted")
    seen = []
    server, worker = make_lane(tmp_path, lambda text, _: seen.append(text) or "B")
    worker._pump_once()
    assert len(seen) == 1 and seen[0].endswith("B")
    assert enabled.get(tid).state == "done"


def test_terminal_correction_creates_child(enabled):
    ctl, ctx = controller(enabled)
    enabled.finish_attempt(ctx.attempt_id, "completed", "A")
    enabled.transition(ctx.task_id, "done")
    enabled.record_inbound("m2", {"text": "B"})
    assert ctl.on_correction(ctx.task_id, "m2", "B") == "new_task"
    new_id = enabled.task_for_msg("m2")
    assert enabled.get(new_id).parent_task_id == ctx.task_id
    assert enabled.get(ctx.task_id).revision == 1


def test_timeline_window_bounds(tmp_path):
    import chat_entry
    (tmp_path / "engine-home").mkdir()
    with sqlite3.connect(tmp_path / "engine-home/state.db") as db:
        db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,content TEXT,timestamp REAL)")
        db.executemany("INSERT INTO messages VALUES(?, 'timeline', 'user', ?, ?)",
                       [(i, str(i) + 'x' * 100, i) for i in range(50)])
    rows = chat_entry.timeline_context(tmp_path, limit=20, max_chars=1000)
    assert len(rows) <= 20
    assert sum(len(r["content"]) for r in rows) <= 1000
    assert rows[-1]["content"].startswith("49")
    assert len(chat_entry.timeline_context(tmp_path)) == 50
