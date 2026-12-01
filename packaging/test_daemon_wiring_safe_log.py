"""Error paths must never depend on the ledger that just failed."""

from __future__ import annotations

import importlib
import threading
import time
import unittest


class LockedLedgerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.wiring = importlib.import_module("daemon_wiring")

    def test_safe_log_survives_a_broken_ledger(self) -> None:
        def broken_log(event: str, **fields: object) -> None:
            raise RuntimeError("database is locked")

        with self.assertLogs("daemon_wiring", level="ERROR") as logs:
            self.wiring._safe_event_log(broken_log, "k0_run_error", error_type="OperationalError")
        self.assertIn("k0_run_error", "\n".join(logs.output))

    def test_k0_loop_thread_survives_a_failing_service_and_ledger(self) -> None:
        calls: list[int] = []
        stop = threading.Event()

        class Service:
            def run(self) -> None:
                calls.append(1)
                if len(calls) >= 2:
                    stop.set()
                raise RuntimeError("database is locked")

        fake = type("FakeWiring", (), {})()
        fake.log = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("database is locked"))
        fake.safe_log = lambda *args, **kwargs: self.wiring._safe_event_log(fake.log, *args, **kwargs)
        fake.k0_service = Service()
        fake._k0_stop = stop

        with self.assertLogs("daemon_wiring", level="ERROR"):
            thread = threading.Thread(target=self.wiring.Wiring._k0_loop, args=(fake,), daemon=True)
            thread.start()
            time.sleep(2.6)  # the first tick fires at ~2.0s, then fails and backs off
            alive = thread.is_alive()
            stop.set()
            thread.join(8)
        self.assertEqual(len(calls), 1, "the failing tick must have run once")
        self.assertTrue(alive, "the k0 thread must not die when the ledger is locked")


if __name__ == "__main__":
    unittest.main()
