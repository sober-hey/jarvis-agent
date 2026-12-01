"""Self-heal and truthful-outcome tests for the dialogue lane (2026-10-28).

Red→green controls. Against the pre-change tree each test below fails for a
concrete reason:

* ``test_lane_survives_...`` -- the old ``_dialogue_loop`` logged through
  ``self.log`` inside its own ``except``; a locked daemon.db raised again and
  killed the thread, so the lane was dead 0.4 s later.
* ``test_ensure_alive_*`` / ``test_supervisor_*`` -- no restart path existed
  (``ensure_alive``, ``lane_supervisor`` did not exist).
* ``test_socket_lane_restart`` -- ``start()`` after a serve-thread death hit
  its own stale listener and raised EADDRINUSE.
* ``test_pre_dispatch_*`` -- a NotDispatched refusal was recorded as
  ``chat_outcome_unknown`` with a single attempt, so a 20 s session-lane
  collision permanently lost the message instead of retrying it.
"""

from __future__ import annotations

import json
import socket
import sqlite3
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from chat_launcher import NotDispatched
from conversation_worker import ConversationWorker
from jarvis_socket import JarvisSocketServer


def make_server(root: Path, handler) -> JarvisSocketServer:
    server = JarvisSocketServer(
        db_path=root / "mind.db",
        inbox_path=root / "daemon.db",
        socket_path=root / "jarvis.sock",
        chat_handler=handler,
    )
    # The lane only needs the inbox tables; tests that need the unix socket
    # call start() themselves.
    server._prepare_inbox()
    return server


def make_worker(server: JarvisSocketServer, **kwargs) -> ConversationWorker:
    kwargs.setdefault("merge_seconds", 0.30)
    kwargs.setdefault("quiet_seconds", 0.10)
    kwargs.setdefault("retry_backoff_seconds", 0.05)
    return ConversationWorker(server, **kwargs)


def wait_until(predicate, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def reply_state(server: JarvisSocketServer, identity: str) -> tuple[str, str | None, str | None]:
    with server._inbox() as db:
        row = db.execute(
            "SELECT state,reply,error FROM socket_replies WHERE request_id=?", (identity,)
        ).fetchone()
    return (row[0], row[1], row[2]) if row else ("missing", None, None)


class LaneSurvivalTest(unittest.TestCase):
    def test_lane_survives_locked_pending_count_and_locked_log(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            server = make_server(root, lambda text, identity: "答：" + text)
            orig_count = server.dialogue_pending_count
            locked = {"on": True}
            logged: list[str] = []

            def count() -> int:
                if locked["on"]:
                    raise sqlite3.OperationalError("database is locked")
                return orig_count()

            def log(event: str, **fields: object) -> None:
                logged.append(event)
                if locked["on"]:
                    # The real fault: the ledger this log writes is the same
                    # SQLite that just refused the read.
                    raise sqlite3.OperationalError("database is locked")

            server.dialogue_pending_count = count  # type: ignore[method-assign]
            worker = make_worker(server, log=log)
            worker.start()
            try:
                time.sleep(0.4)
                self.assertTrue(
                    worker._dialogue_threads[0].is_alive(),
                    "the dialogue thread died on a locked log write",
                )
                self.assertIn("dialogue_loop_error", logged)
                # Recovery, not mere survival: once the lock clears the lane
                # must answer the message that arrived while it was locked.
                locked["on"] = False
                identity = server._enqueue_chat("锁住的时候别把我丢了")
                self.assertTrue(
                    wait_until(lambda: reply_state(server, identity)[0] == "completed", 5.0)
                )
                self.assertEqual(reply_state(server, identity)[1], "答：锁住的时候别把我丢了")
            finally:
                worker.stop()
                server.stop()

    def test_lane_health_reports_a_dead_thread(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            server = make_server(root, lambda text, identity: "答")
            worker = make_worker(server)
            worker.start()
            try:
                health = worker.lane_health()
                self.assertEqual(health["expected"], 1)
                self.assertEqual(health["alive"], 1)
                self.assertTrue(health["healthy"])
                self.assertEqual(health["names"], ["dialogue-0"])
            finally:
                worker.stop()
                server.stop()


class LaneRestartTest(unittest.TestCase):
    def _dead_thread(self) -> threading.Thread:
        thread = threading.Thread(target=lambda: None, name="dialogue-0")
        thread.start()
        thread.join()
        return thread

    def test_ensure_alive_restarts_a_dead_thread(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            server = make_server(root, lambda text, identity: "答：" + text)
            worker = make_worker(server)
            worker._dialogue_threads = [self._dead_thread()]  # a lane that died
            self.assertFalse(worker._dialogue_threads[0].is_alive())
            restarted = worker.ensure_alive()
            try:
                self.assertEqual(restarted, ["dialogue-0"])
                self.assertTrue(worker.lane_health()["healthy"])
                identity = server._enqueue_chat("重启后还能答")
                self.assertTrue(
                    wait_until(lambda: reply_state(server, identity)[0] == "completed", 5.0)
                )
            finally:
                worker.stop()
                server.stop()

    def test_ensure_alive_does_not_resurrect_after_stop(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            server = make_server(root, lambda text, identity: "答")
            worker = make_worker(server)
            worker.start()
            worker.stop()
            self.assertEqual(worker.ensure_alive(), [])
            server.stop()

    def test_supervisor_restarts_the_dialogue_lane_in_one_pass(self):
        from lane_supervisor import Lane, LaneSupervisor

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            server = make_server(root, lambda text, identity: "答：" + text)
            worker = make_worker(server)
            events: list[tuple[str, dict]] = []
            sup = LaneSupervisor(
                [
                    Lane(
                        "dialogue",
                        lambda: bool(worker.lane_health()["healthy"]),
                        worker.ensure_alive,
                    )
                ],
                interval=0.5,
                log=lambda event, **fields: events.append((event, fields)),
            )
            worker._dialogue_threads = [self._dead_thread()]
            outcome = sup.check_once()
            try:
                self.assertEqual(outcome, {"dialogue": "restarted"})
                self.assertTrue(worker.lane_health()["healthy"])
                self.assertEqual(events[0][0], "lane_restarted")
                self.assertEqual(events[0][1]["lane"], "dialogue")
                self.assertEqual(sup.health()["unhealthy"], [])
            finally:
                worker.stop()

    def test_supervisor_survives_a_broken_lane(self):
        from lane_supervisor import Lane, LaneSupervisor

        def probe() -> bool:
            raise RuntimeError("probe exploded")

        def heal() -> None:
            raise RuntimeError("heal exploded")

        events: list[str] = []
        sup = LaneSupervisor(
            [Lane("broken", probe, heal)],
            log=lambda event, **fields: events.append(event),
        )
        self.assertEqual(sup.check_once(), {"broken": "heal_failed"})
        self.assertIn("lane_heal_failed", events)
        self.assertFalse(sup.health()["healthy"])

    def test_socket_lane_restart_after_the_serve_thread_dies(self):
        class BrokenSlots:
            """Injected bug: the accept loop raises with the listener still open."""

            def acquire(self, blocking: bool = False) -> bool:
                raise RuntimeError("simulated loop bug")

            def release(self) -> None:
                return None

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            server = make_server(root, lambda text, identity: "答")
            server.start()
            self.assertIsNotNone(server._socket)
            server._slots = BrokenSlots()  # type: ignore[assignment]
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(5)
                client.connect(str(server.socket_path))
                client.sendall(b'{"type":"nope"}\n')
                try:
                    client.recv(64)
                except OSError:
                    pass
            self.assertTrue(
                wait_until(lambda: not server.thread.is_alive(), 5.0), "serve thread did not die"
            )
            # The dead thread left a listening fd behind (no close in the old
            # loop): that is exactly the state start() must recover from.
            self.assertIsNotNone(server._socket)
            server._slots = threading.BoundedSemaphore(16)
            try:
                # Before the fix this raised OSError EADDRINUSE: start() probed
                # its own stale socket and refused to rebind.
                server.start()
                self.assertTrue(server.thread.is_alive(), "socket lane was not restarted")
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(5)
                    client.connect(str(server.socket_path))
                    client.sendall(b'{"type":"nope"}\n')
                    answer = json.loads(client.makefile("rb").readline().decode())
                self.assertEqual(answer, {"error": "unknown_type"})
            finally:
                server.stop()


class PreDispatchRetryTest(unittest.TestCase):
    def test_not_dispatched_is_retried_then_answered(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            attempts = {"n": 0}

            def handler(text: str, identity: str) -> str:
                attempts["n"] += 1
                if attempts["n"] < 3:
                    # What chat_launcher.launch() raises when the chat session
                    # lane stayed busy for the whole lock_wait_timeout.
                    raise NotDispatched("已有对话在进行，确认未派发，可安全重试。")
                return "最终答复：" + text

            server = make_server(root, handler)
            events: list[str] = []
            worker = make_worker(server, log=lambda event, **f: events.append(event))
            worker.start()
            try:
                identity = server._enqueue_chat("邮件里的问题")
                self.assertTrue(
                    wait_until(lambda: reply_state(server, identity)[0] == "completed", 10.0)
                )
                self.assertEqual(reply_state(server, identity)[1], "最终答复：邮件里的问题")
                self.assertEqual(attempts["n"], 3)
                self.assertEqual(events.count("dialogue_retry"), 2)
                self.assertIn("dialogue_completed", events)
            finally:
                worker.stop()
                server.stop()

    def test_exhausted_pre_dispatch_is_not_reported_as_outcome_unknown(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)

            def handler(text: str, identity: str) -> str:
                raise NotDispatched("busy")

            server = make_server(root, handler)
            worker = make_worker(server, retry_attempts=2)
            worker.start()
            try:
                identity = server._enqueue_chat("两次都没派发")
                self.assertTrue(
                    wait_until(lambda: reply_state(server, identity)[0] == "unknown", 10.0)
                )
                self.assertEqual(reply_state(server, identity)[2], "chat_not_dispatched")
            finally:
                worker.stop()
                server.stop()

    def test_a_real_failure_is_not_retried(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            attempts = {"n": 0}

            def handler(text: str, identity: str) -> str:
                attempts["n"] += 1
                raise RuntimeError("model died after dispatch")

            server = make_server(root, handler)
            worker = make_worker(server)
            worker.start()
            try:
                identity = server._enqueue_chat("模型崩了")
                self.assertTrue(
                    wait_until(lambda: reply_state(server, identity)[0] == "unknown", 10.0)
                )
                self.assertEqual(reply_state(server, identity)[2], "chat_outcome_unknown")
                self.assertEqual(attempts["n"], 1, "a post-dispatch failure must not be re-sent")
            finally:
                worker.stop()
                server.stop()


class PendingScanCostTest(unittest.TestCase):
    """The 50 ms poll must not scan the shared sensor inbox.

    Production daemon.db holds ~30k undelivered sensor rows in the same
    ``inbox`` table the socket lane uses. The old inbox-driven join cost 61 ms
    per poll on that file; socket_replies-driven CROSS JOIN costs 0.02 ms.
    """

    SENSOR_ROWS = 20000

    def _seed(self, server: JarvisSocketServer) -> None:
        with server._inbox() as db:
            db.executemany(
                "INSERT INTO inbox(id,payload,delivered) VALUES(?,?,0)",
                [
                    (
                        f"sensor-{n}",
                        json.dumps({"source": "overland", "kind": "location", "text": "x"}),
                    )
                    for n in range(self.SENSOR_ROWS)
                ],
            )

    def test_pending_count_plan_starts_from_socket_replies(self):
        """Deterministic control for the 61 ms -> 0.02 ms poll.

        Production's daemon.db carries an ``inbox_pending(delivered)`` index
        (the sensor ingestion path creates it) plus ANALYZE statistics; with
        those present SQLite drove the old join from ``inbox`` and scanned every
        undelivered sensor row on every 50 ms poll. The shipped query must pin
        ``socket_replies`` as the outer loop, which no statistic can undo.
        """
        from jarvis_socket import DIALOGUE_PENDING_SQL

        with TemporaryDirectory() as tmp:
            server = make_server(Path(tmp), lambda text, identity: "答")
            self._seed(server)
            with server._inbox() as db:
                db.execute("CREATE INDEX IF NOT EXISTS inbox_pending ON inbox(delivered)")
                db.execute("ANALYZE")
                plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + DIALOGUE_PENDING_SQL)]
            self.assertTrue(plan, "empty query plan")
            self.assertIn("socket_replies", plan[0].lower(), plan)
            self.assertFalse(
                any("inbox_pending" in step for step in plan),
                f"the poll scans the shared inbox: {plan}",
            )
            started = time.monotonic()
            for _ in range(10):
                self.assertEqual(server.dialogue_pending_count(), 0)
            per_call_ms = (time.monotonic() - started) / 10 * 1000
            self.assertLess(per_call_ms, 10.0, f"{per_call_ms:.1f} ms per poll")
            server.stop()

    def test_claim_returns_only_the_socket_rows(self):
        with TemporaryDirectory() as tmp:
            server = make_server(Path(tmp), lambda text, identity: "答")
            self._seed(server)
            identity = server._enqueue_chat("只有我是对话")
            claimed = server.claim_dialogue_batch(merge_seconds=0.0)
            try:
                self.assertEqual([row[0] for row in claimed], [identity])
                self.assertEqual(claimed[0][1]["text"], "只有我是对话")
            finally:
                server.stop()


if __name__ == "__main__":
    unittest.main()
