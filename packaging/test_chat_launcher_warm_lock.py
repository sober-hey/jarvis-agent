"""One warm child serves several sessions: frames must not interleave."""

from __future__ import annotations

import importlib
import threading
import time
import unittest


class WarmChildSerialisationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.launcher = importlib.import_module("chat_launcher")

    def test_exchange_serialises_two_concurrent_callers(self) -> None:
        child = self.launcher._WarmChild.__new__(self.launcher._WarmChild)
        child._exchange_lock = threading.Lock()
        order: list[str] = []

        def fake_locked(payload, timeout, key, on_fragment=None):
            order.append("in")
            time.sleep(0.08)
            order.append("out")
            return {}

        child._exchange_locked = fake_locked  # type: ignore[method-assign]
        threads = [
            threading.Thread(target=child.exchange, args=(b"", 1.0, "k")) for _ in range(2)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertEqual(
            order,
            ["in", "out", "in", "out"],
            "two callers on one child must not read/write the same pipes at once",
        )


if __name__ == "__main__":
    unittest.main()
