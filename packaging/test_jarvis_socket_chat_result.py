"""chat_result: a slow chat answer stays collectable after the 30 s window."""
import tempfile
import unittest
from pathlib import Path

from jarvis_socket import JarvisSocketServer


class ChatResultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.server = JarvisSocketServer(
            None,
            db_path=root / "mind.db",
            inbox_path=root / "daemon.db",
            socket_path=root / "j.sock",
            chat_handler=lambda text, identity: "答：" + text,
        )
        self.server._prepare_inbox()

    def tearDown(self):
        self.tmp.cleanup()

    def _enqueue(self, text):
        return self.server._enqueue_chat(text)

    def test_pending_then_completed(self):
        identity = self._enqueue("你好")
        pending = self.server.handle_request({"type": "chat_result", "request_id": identity})
        self.assertTrue(pending.get("pending"))
        self.assertEqual(self.server.process_pending(limit=1), 1)
        done = self.server.handle_request({"type": "chat_result", "request_id": identity})
        self.assertEqual(done["reply"], "答：你好")
        self.assertEqual(done["state"], "completed")

    def test_unknown_and_invalid_ids(self):
        self.assertEqual(
            self.server.handle_request({"type": "chat_result", "request_id": "socket:nope"})["error"],
            "unknown_request_id",
        )
        self.assertEqual(
            self.server.handle_request({"type": "chat_result", "request_id": "../etc"})["error"],
            "invalid_request_id",
        )

    def test_failed_chat_reports_unknown(self):
        self.server.chat_handler = lambda text, identity: (_ for _ in ()).throw(RuntimeError("x"))
        identity = self._enqueue("坏")
        self.server.process_pending(limit=1)
        out = self.server.handle_request({"type": "chat_result", "request_id": identity})
        self.assertEqual(out["error"], "chat_outcome_unknown")


if __name__ == "__main__":
    unittest.main()
