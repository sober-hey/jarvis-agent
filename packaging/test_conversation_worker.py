"""Dialogue-lane tests: Sir's message must not queue behind a think round.

Each test below is a red→green control: against the pre-change tree (no
conversation_worker module, no claim_dialogue_batch, no think gate) it fails
with ImportError / AttributeError / a 30 s socket timeout, and it passes only
with the dialogue lane in place. Raw output lives in
docs/reports/SELFDEV_chat_concurrency.md.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from conversation_worker import ConversationWorker, worker_from_env
from jarvis_socket import JarvisSocketServer


class StopRequested(BaseException):
    """Stands in for the daemon's StopRequested; matched by class, not type tree."""


def make_server(root: Path, handler, *, notify=None) -> JarvisSocketServer:
    server = JarvisSocketServer(
        db_path=root / "mind.db",
        inbox_path=root / "daemon.db",
        socket_path=root / "jarvis.sock",
        chat_handler=handler,
        notify=notify,
    )
    server.start()
    return server


def make_worker(server: JarvisSocketServer, **kwargs) -> ConversationWorker:
    kwargs.setdefault("merge_seconds", 0.30)
    kwargs.setdefault("quiet_seconds", 0.10)
    return ConversationWorker(server, **kwargs)


def chat_over_socket(sock_path: Path, text: str, timeout: float) -> tuple[dict, float]:
    """Send one chat frame through the real unix socket; return (reply, seconds)."""
    started = time.monotonic()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(str(sock_path))
        stream = client.makefile("rwb")
        stream.write(json.dumps({"type": "chat", "text": text}).encode("utf-8") + b"\n")
        stream.flush()
        line = stream.readline()
    elapsed = time.monotonic() - started
    return json.loads(line.decode("utf-8") or "{}"), elapsed


def wait_until(predicate, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


class DialogueDoesNotQueueBehindThinkTest(unittest.TestCase):
    def test_reply_within_5s_while_a_60s_think_round_holds_the_scheduler(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)

            def handler(text: str, identity: str) -> str:
                return "回复：" + text

            server = make_server(root, handler)
            worker = make_worker(server)
            worker.start()
            try:
                # The daemon scheduler holds _processing for a whole streaming
                # turn; before this change plain chat waited on that same lock.
                server._processing.acquire()
                think_seconds = 60.0
                stop_think = threading.Event()

                def think_round() -> None:
                    stop_think.wait(think_seconds)

                thinker = threading.Thread(target=think_round, daemon=True)
                thinker.start()
                try:
                    reply, elapsed = chat_over_socket(root / "jarvis.sock", "在吗", 30.0)
                finally:
                    stop_think.set()
                    server._processing.release()

                self.assertTrue(reply.get("reply"), reply)
                self.assertEqual(reply.get("reply"), "回复：在吗")
                self.assertLess(elapsed, 5.0, f"dialogue took {elapsed:.2f}s")
            finally:
                worker.stop()
                server.stop()

    def test_think_defers_next_round_while_a_dialogue_turn_is_busy(self):
        from daemon_wiring import Wiring

        class Busy:
            def busy(self) -> bool:
                return True

        class Gate:
            socket_server = None
            conversation = Busy()

        # Old tree falls through the gate into compact_pending() -> AttributeError.
        self.assertIs(Wiring.think(Gate()), True)


class BurstMergeTest(unittest.TestCase):
    def test_three_messages_merge_into_one_model_call(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            calls: list[str] = []

            def handler(text: str, identity: str) -> str:
                calls.append(text)
                return f"第{len(calls)}次"

            server = make_server(root, handler)
            worker = make_worker(server)
            try:
                ids = [server._enqueue_chat(f"第{i}条") for i in range(1, 4)]
                self.assertTrue(worker._pump_once())
                self.assertEqual(len(calls), 1, calls)
                for part in ("第1条", "第2条", "第3条"):
                    self.assertIn(part, calls[0])
                self.assertEqual(calls[0].index("第1条") < calls[0].index("第3条"), True)
                with server._inbox() as db:
                    states = {
                        row[0]: row[1]
                        for row in db.execute(
                            "SELECT request_id, state FROM socket_replies"
                        )
                    }
                self.assertEqual(states, {rid: "completed" for rid in ids})
            finally:
                server.stop()


class LongTaskTest(unittest.TestCase):
    def test_long_task_does_not_block_dialogue(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            release = threading.Event()
            reports: list[tuple[str, bool, str]] = []

            def handler(text: str, identity: str) -> str:
                return "收到：" + text

            def is_long_task(text: str) -> bool:
                return "长任务" in text

            def long_task(text: str) -> str:
                release.wait(10.0)
                return "长任务产物已生成"

            def task_report(label: str, ok: bool, result: str) -> None:
                reports.append((label, ok, result))

            server = make_server(root, handler)
            worker = make_worker(
                server,
                is_long_task=is_long_task,
                long_task=long_task,
                task_report=task_report,
            )
            try:
                worker.start()
                ack, ack_elapsed = chat_over_socket(root / "jarvis.sock", "跑个长任务", 10.0)
                self.assertTrue(ack.get("reply"), ack)
                self.assertIn("后台", ack["reply"])
                self.assertLess(ack_elapsed, 3.0, f"ack took {ack_elapsed:.2f}s")

                # Dialogue stays answerable while the long task is still blocked.
                reply, elapsed = chat_over_socket(root / "jarvis.sock", "还在吗", 5.0)
                self.assertTrue(reply.get("reply"), reply)
                self.assertIn("收到：还在吗", reply["reply"])
                self.assertLess(elapsed, 5.0, f"dialogue took {elapsed:.2f}s")
                self.assertEqual(reports, [])  # long task still running

                release.set()
                self.assertTrue(wait_until(lambda: len(reports) == 1, 10.0), reports)
                label, ok, result = reports[0]
                self.assertTrue(ok)
                self.assertIn("长任务产物已生成", result)
            finally:
                release.set()
                worker.stop()
                server.stop()

    def test_no_long_task_lane_without_a_key_file(self):
        from daemon_wiring import Wiring

        saved = {k: os.environ.pop(k, None) for k in ("JARVIS_TASK_KEY_FILE", "JARVIS_DIALOGUE_KEY_FILE")}
        try:
            # No key file configured -> long tasks stay inline, never dropped.
            self.assertIsNone(Wiring._dialogue_long_task_runner(object()))
        finally:
            for key, value in saved.items():
                if value is not None:
                    os.environ[key] = value


    def test_long_task_lane_is_off_by_default_even_with_a_key_file(self):
        # 正控：有 key 文件、没开开关 -> 不启用（日常话里的“一句话”“比较”不能被丢进后台）。
        # 负控：开关打开 -> 走原有路径（证明不是在开关处提前返回）。
        from types import SimpleNamespace

        from daemon_wiring import Wiring

        keys = ("JARVIS_TASK_KEY_FILE", "JARVIS_DIALOGUE_KEY_FILE", "JARVIS_DIALOGUE_LONG_TASKS")
        saved = {k: os.environ.pop(k, None) for k in keys}
        try:
            os.environ["JARVIS_DIALOGUE_KEY_FILE"] = "/nonexistent/key"
            fake = SimpleNamespace(raw_model=SimpleNamespace(config={"model": "m"}), root=Path("/tmp"))
            self.assertIsNone(Wiring._dialogue_long_task_runner(fake))
            os.environ["JARVIS_DIALOGUE_LONG_TASKS"] = "on"
            self.assertIsNotNone(Wiring._dialogue_long_task_runner(fake))
        finally:
            for key in keys:
                os.environ.pop(key, None)
                if saved[key] is not None:
                    os.environ[key] = saved[key]

class StopIsNeutralTest(unittest.TestCase):
    def test_stop_requested_leaves_the_claim_uncertain_but_does_not_crash(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            calls: list[str] = []

            def handler(text: str, identity: str) -> str:
                calls.append(text)
                raise StopRequested("stop")

            server = make_server(root, handler)
            worker = make_worker(server)
            try:
                rid = server._enqueue_chat("停一下")
                self.assertTrue(worker._pump_once())  # must not raise
                with server._inbox() as db:
                    delivered, = db.execute(
                        "SELECT delivered FROM inbox WHERE id=?", (rid,)
                    ).fetchone()
                    state, = db.execute(
                        "SELECT state FROM socket_replies WHERE request_id=?", (rid,)
                    ).fetchone()
                self.assertEqual(delivered, 2)  # dispatched, never replayed
                self.assertEqual(state, "dispatched_unknown")

                # Lane keeps working afterwards.
                worker.handler = lambda text, identity: "好的"
                server._enqueue_chat("再说一句")
                self.assertTrue(worker._pump_once())
                with server._inbox() as db:
                    state2, reply2 = db.execute(
                        "SELECT state, reply FROM socket_replies WHERE state='completed'"
                    ).fetchone()
                self.assertEqual((state2, reply2), ("completed", "好的"))
                self.assertEqual(calls, ["停一下"])
            finally:
                server.stop()


class ClaimIsExclusiveTest(unittest.TestCase):
    def test_concurrent_claims_never_hand_out_the_same_row(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            server = make_server(root, lambda text, identity: "ok")
            try:
                ids = [server._enqueue_chat(f"m{i}") for i in range(5)]
                claimed: list[str] = []
                lock = threading.Lock()

                def claim() -> None:
                    got = server.claim_dialogue_batch(merge_seconds=0.0, max_items=8)
                    with lock:
                        claimed.extend(request_id for request_id, _ in got)

                threads = [threading.Thread(target=claim) for _ in range(3)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()
                self.assertEqual(sorted(claimed), sorted(ids))
            finally:
                server.stop()


class SchedulerSkipsPlainChatTest(unittest.TestCase):
    def test_process_pending_skips_plain_chat_once_the_dialogue_lane_is_live(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            server = make_server(root, lambda text, identity: "ok")
            try:
                rid = server._enqueue_chat("普通对话")
                server.dialogue_lane_active = True
                self.assertEqual(server.process_pending(), 0)
                with server._inbox() as db:
                    delivered, = db.execute(
                        "SELECT delivered FROM inbox WHERE id=?", (rid,)
                    ).fetchone()
                self.assertEqual(delivered, 0)
                batch = server.claim_dialogue_batch(merge_seconds=0.0)
                self.assertEqual([rid], [request_id for request_id, _ in batch])
            finally:
                server.stop()


class EnvironmentTest(unittest.TestCase):
    def test_limits_are_configurable(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            server = make_server(root, lambda text, identity: "ok")
            try:
                import os

                previous = dict(os.environ)
                try:
                    os.environ["JARVIS_DIALOGUE_MERGE_SECONDS"] = "2.5"
                    os.environ["JARVIS_DIALOGUE_MAX_INFLIGHT"] = "2"
                    os.environ["JARVIS_DIALOGUE_TASK_WORKERS"] = "3"
                    worker = worker_from_env(server)
                    self.assertEqual(worker.merge_seconds, 2.5)
                    self.assertEqual(worker.max_inflight, 2)
                    self.assertEqual(worker.task_workers, 3)
                finally:
                    os.environ.clear()
                    os.environ.update(previous)
            finally:
                server.stop()


class LaneSwitchTest(unittest.TestCase):
    def test_lane_defaults_are_the_documented_values(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            server = make_server(root, lambda text, identity: "ok")
            try:
                import os

                previous = dict(os.environ)
                try:
                    for key in (
                        "JARVIS_DIALOGUE_MERGE_SECONDS",
                        "JARVIS_DIALOGUE_QUIET_SECONDS",
                        "JARVIS_DIALOGUE_MAX_INFLIGHT",
                        "JARVIS_THINK_MAX_INFLIGHT",
                        "JARVIS_DIALOGUE_TASK_WORKERS",
                    ):
                        os.environ.pop(key, None)
                    worker = worker_from_env(server)
                    self.assertEqual(worker.merge_seconds, 4.0)
                    self.assertEqual(worker.quiet_seconds, 0.5)
                    self.assertEqual(worker.max_inflight, 1)
                    self.assertEqual(worker.task_workers, 1)
                finally:
                    os.environ.clear()
                    os.environ.update(previous)
            finally:
                server.stop()

    def test_switch_off_keeps_the_dialogue_lane_down(self):
        from daemon_wiring import Wiring

        wiring = object.__new__(Wiring)
        wiring.socket_server = object()  # any non-None placeholder
        events: list[str] = []
        wiring.log = lambda event, **fields: events.append(event)  # type: ignore[method-assign]

        import os

        previous = dict(os.environ)
        try:
            os.environ["JARVIS_DIALOGUE_LANE"] = "off"
            self.assertIsNone(wiring._start_conversation_worker())
            self.assertEqual(events, ["conversation_worker_disabled"])
            self.assertFalse(Wiring._dialogue_lane_enabled())

            os.environ["JARVIS_DIALOGUE_LANE"] = "on"
            self.assertTrue(Wiring._dialogue_lane_enabled())
            os.environ.pop("JARVIS_DIALOGUE_LANE")
            self.assertTrue(Wiring._dialogue_lane_enabled())
        finally:
            os.environ.clear()
            os.environ.update(previous)


if __name__ == "__main__":
    unittest.main()
