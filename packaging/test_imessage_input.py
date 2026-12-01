"""Read-only owned resource evaluation; never opens the real Messages DB."""

from __future__ import annotations

import importlib
import sys
import unittest
from unittest.mock import Mock, patch

from test_vision import assert_evaluation


class IMessageInputTests(unittest.TestCase):
    def test_owned_hook_reports_external_ingress_without_claiming_wiring(self):
        module = importlib.import_module("imessage_input")
        report = assert_evaluation(self, module.self_evaluate, "imessage_input")
        text = " ".join(report["known_limitations"])
        self.assertIn("daemon_wiring", text)
        self.assertIn("未接入", text)
        self.assertIn("附件", text)
        self.assertIn("KG", text)
        self.assertIn("只读", report["current_version"])

    def test_import_does_not_start_daemon_or_read_messages(self):
        with (
            patch("sqlite3.connect", side_effect=AssertionError("private DB read")),
            patch("subprocess.run", side_effect=AssertionError("external action")),
            patch.dict(sys.modules, {"daemon_wiring": None}),
        ):
            module = importlib.import_module("imessage_input")
            importlib.reload(module)
        self.assertNotIn("daemon_wiring", module.__dict__)
        self.assertEqual(module.self_evaluate()["module"], "imessage_input")


class ExistingIMessageIngressTests(unittest.TestCase):
    """Exercise existing owner against synthetic DBs, without starting Wiring.

    The ingress assertions below only hold where ``daemon_wiring._poll_imessage``
    actually reads a Messages database. That method returns 0 before touching
    any DB when ``sys.platform != "darwin"`` (the chat.db mailbox only exists on
    macOS), so the ingestion expectations are unreachable on Linux by product
    design -- not a portability gap to paper over.
    """

    MACOS_MAILBOX = unittest.skipUnless(
        sys.platform == "darwin",
        "iMessage chat.db is macOS-only; _poll_imessage intentionally returns 0 elsewhere",
    )

    def setUp(self):
        import os
        import sqlite3
        import tempfile
        from contextlib import closing, contextmanager
        from pathlib import Path
        from types import SimpleNamespace

        import daemon_wiring

        self.temp = tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"], prefix="imessage-input-")
        self.addCleanup(self.temp.cleanup)
        self.source = Path(self.temp.name) / "fixture-messages.db"
        self.ledger = Path(self.temp.name) / "fixture-inbox.db"
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("CREATE TABLE handle(id TEXT)")
            db.executemany("INSERT INTO handle VALUES(?)", [("fixture-sender",), ("other-sender",)])
            db.execute(
                "CREATE TABLE message(text TEXT,date INTEGER,handle_id INTEGER,account TEXT,is_from_me INTEGER,service TEXT)"
            )
        with closing(sqlite3.connect(self.ledger)) as db, db:
            db.execute("CREATE TABLE once_keys(key TEXT PRIMARY KEY)")
            db.execute("CREATE TABLE inbox(id TEXT PRIMARY KEY,payload TEXT,delivered INTEGER)")

        @contextmanager
        def connect():
            with closing(sqlite3.connect(self.ledger)) as db, db:
                yield db

        # 轮询状态（一次性日志标记 + 报错限流）现在受一把锁保护，测试替身也要带上这套契约。
        import threading

        self.obj = SimpleNamespace(
            fixture=False,
            connect=connect,
            log=Mock(),
            _imessage_state_lock=threading.Lock(),
            _imessage_unconfigured_logged=False,
            _imessage_non_macos_logged=False,
            _imessage_last_error_log=float("-inf"),
        )
        self.poll = lambda: daemon_wiring.Wiring._poll_imessage(self.obj)
        for name, value in [
            ("IMESSAGE_DB", self.source),
            ("IMESSAGE_ACCOUNT", "fixture-account"),
            ("IMESSAGE_INBOUND_SENDER", "fixture-sender"),
        ]:
            mocked = patch.object(daemon_wiring, name, value)
            mocked.start()
            self.addCleanup(mocked.stop)

    def seed(self, text, *, handle=1, account="fixture-account", mine=0, service="iMessage"):
        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute(
                "INSERT INTO message VALUES(?,?,?,?,?,?)",
                (text, 1000000000, handle, account, mine, service),
            )

    def inbox(self):
        import json
        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(self.ledger)) as db:
            return [
                (row[0], json.loads(row[1]))
                for row in db.execute("SELECT id,payload FROM inbox ORDER BY id")
            ]

    @MACOS_MAILBOX
    def test_first_enable_latest_then_ordered_drain_and_replay_dedupe(self):
        import hashlib

        self.seed("stale instruction")
        self.seed("latest message")
        before = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.assertEqual(self.poll(), 1)
        self.assertEqual(self.inbox()[0][1]["text"], "latest message")
        self.assertEqual(self.poll(), 0)
        self.seed("new A")
        self.seed("new B")
        before = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.assertEqual(self.poll(), 2)
        self.assertEqual(
            [row[1]["text"] for row in self.inbox()], ["latest message", "new A", "new B"]
        )
        self.assertEqual(self.poll(), 0)
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), before)
        from datetime import datetime

        self.assertTrue(
            all(
                datetime.fromisoformat(row[1]["timestamp"]).utcoffset() is not None
                for row in self.inbox()
            )
        )

    @MACOS_MAILBOX
    def test_account_sender_direction_service_and_empty_text_filters(self):
        self.seed("accepted")
        self.seed("wrong sender", handle=2)
        self.seed("wrong account", account="other-account")
        self.seed("outgoing", mine=1)
        self.seed("SMS", service="SMS")
        self.seed(None)
        self.seed("   ")
        self.assertEqual(self.poll(), 1)
        self.assertEqual([r[1]["text"] for r in self.inbox()], ["accepted"])
        self.assertEqual(self.poll(), 0)

    def test_unconfigured_inbound_sender_fails_closed_without_raising(self):
        """Reviewer MINOR: no placeholder default. Unset/empty must match
        zero rows (SQL NULL comparison), never raise and never ingest.
        """
        import daemon_wiring

        for unset in (None, ""):
            with patch.object(daemon_wiring, "IMESSAGE_INBOUND_SENDER", unset):
                self.seed("should never arrive")
                self.assertEqual(self.poll(), 0)
        self.assertEqual(self.inbox(), [])

    def test_unconfigured_inbound_sender_never_opens_messages_db(self):
        """IMESSAGE_INBOUND_SENDER unset means inbound iMessage is not
        enabled: _poll_imessage must not even open the host Messages
        database, must log "not enabled" exactly once per process, and
        must stay silent on subsequent polls.
        """
        import daemon_wiring

        for unset in (None, ""):
            with (
                patch.object(daemon_wiring, "IMESSAGE_INBOUND_SENDER", unset),
                patch(
                    "sqlite3.connect", side_effect=AssertionError("must not open any DB")
                ) as connect,
            ):
                self.assertEqual(self.poll(), 0)
                self.assertEqual(self.poll(), 0)
                connect.assert_not_called()
        self.obj.log.assert_called_once_with(
            "imessage_inbound_disabled", reason="JARVIS_IMESSAGE_SIR not configured"
        )
        self.assertEqual(self.inbox(), [])

    @MACOS_MAILBOX
    def test_fixture_mode_and_schema_failure_do_not_ingest(self):
        import sqlite3
        from contextlib import closing

        self.obj.fixture = True
        with patch(
            "sqlite3.connect", side_effect=AssertionError("fixture must never read mailbox")
        ):
            self.assertEqual(self.poll(), 0)
        self.obj.fixture = False
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("DROP TABLE message")
        self.assertEqual(self.poll(), 0)
        self.obj.log.assert_called_once_with(
            "imessage_poll_error",
            error_type="OperationalError",
            error=self.obj.log.call_args.kwargs["error"],
        )
        self.assertIn("message", self.obj.log.call_args.kwargs["error"])
        self.assertEqual(self.inbox(), [])

    @MACOS_MAILBOX
    def test_poll_error_is_rate_limited_within_window(self):
        """Repeated failures log at most once per IMESSAGE_POLL_ERROR_INTERVAL:
        a 15s tick loop must not flood the ledger with one error line each."""
        import sqlite3
        from contextlib import closing

        import daemon_wiring

        # 限流时钟用单调钟（墙钟回拨会让窗口失效），所以 patch 的是 time.monotonic。
        ticks = iter([1000.0] * 3 + [1000.0 + daemon_wiring.IMESSAGE_POLL_ERROR_INTERVAL])
        with patch.object(daemon_wiring.time, "monotonic", lambda: next(ticks)):
            with closing(sqlite3.connect(self.source)) as db, db:
                db.execute("DROP TABLE message")
            for _ in range(3):
                self.assertEqual(self.poll(), 0)
            self.assertEqual(self.obj.log.call_count, 1)
            self.assertEqual(self.poll(), 0)
        self.assertEqual(self.obj.log.call_count, 2)


class PollStateSafetyTests(unittest.TestCase):
    """红队 imessage-poll 实证的两条：并发下一次日志只记一次、异常原文必须脱敏。"""

    def _obj(self, log, connect=None):
        import threading
        from types import SimpleNamespace

        return SimpleNamespace(
            fixture=False,
            connect=connect,
            log=log,
            _imessage_state_lock=threading.Lock(),
            _imessage_unconfigured_logged=False,
            _imessage_non_macos_logged=False,
            _imessage_last_error_log=float("-inf"),
        )

    def test_unconfigured_log_is_once_under_concurrency(self):
        import threading

        import daemon_wiring

        calls = []
        lock = threading.Lock()

        def log(*args, **kwargs):
            with lock:
                calls.append((args, kwargs))

        obj = self._obj(log)
        barrier = threading.Barrier(8)

        def run():
            barrier.wait()
            daemon_wiring.Wiring._poll_imessage(obj)

        with patch.object(daemon_wiring, "IMESSAGE_INBOUND_SENDER", None):
            threads = [threading.Thread(target=run) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(len(calls), 1)  # 8 线程并发也只落一条

    def test_error_text_is_redacted_before_logging(self):
        """异常原文可能带出 SQL 语句/绑定值（发件人号码等），必须走 redact_util 打码。"""
        import sqlite3
        from contextlib import contextmanager

        import daemon_wiring

        ledger = sqlite3.connect(":memory:")
        ledger.execute("CREATE TABLE once_keys(key TEXT PRIMARY KEY)")
        ledger.commit()

        @contextmanager
        def connect():
            yield ledger

        calls = []

        def log(*args, **kwargs):
            calls.append((args, kwargs))

        obj = self._obj(log, connect=connect)
        leaky = sqlite3.OperationalError("no such table: message; password=hunter2")
        with (
            patch.object(daemon_wiring, "IMESSAGE_INBOUND_SENDER", "someone"),
            patch("sqlite3.connect", side_effect=leaky),
        ):
            self.assertEqual(daemon_wiring.Wiring._poll_imessage(obj), 0)

        self.assertEqual(len(calls), 1)
        detail = str(calls[0][1].get("error", ""))
        self.assertNotIn("hunter2", detail)          # 秘密被打码
        self.assertIn("message", detail)             # 排障信息保留
        ledger.close()


if __name__ == "__main__":
    unittest.main()
