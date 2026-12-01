"""Integration tests with disposable product roots and no provider access."""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jarvis_daemon import CST

try:  # pytest-timeout lives in the pytest runtime only, not engine-venv
    import pytest
except ModuleNotFoundError:  # pragma: no cover - unittest-only runtime
    pytest = None  # type: ignore[assignment]


def _slow_test(seconds: int):
    """Override the suite-wide --timeout for one deliberately heavy test.

    ``unittest`` runs have no pytest, so this degrades to a no-op there
    instead of failing at import time.
    """
    if pytest is None:  # pragma: no cover
        return lambda function: function
    return pytest.mark.timeout(seconds)


def offline_daemon_bootstrap() -> None:
    """Child-only dependency injection; default product components remain real."""
    import sys
    from datetime import datetime

    import daemon_wiring
    import jarvis_daemon
    from senses.base import CursorStore, SenseEvent

    root = Path(sys.argv[sys.argv.index("--data-root") + 1])
    original_model = daemon_wiring.FixtureModel
    # 79578f7f made raw ingress opt-in; this lifecycle exercises that path.
    daemon_wiring.SENSES_RAW_TO_MIND = True

    class Source(daemon_wiring.FixtureAdapter):
        def poll(self, store: CursorStore, since: datetime | None = None) -> list[SenseEvent]:
            old = datetime(2026, 10, 14, tzinfo=UTC)
            recent = datetime(2026, 10, 16, 15, 29, tzinfo=UTC)
            # Replay deliberately; the staged cursor and inbox dedupe stay real.
            events = [
                self.event("speech", old, "synthetic historical", {"index": n}, str(n))
                for n in range(20000)
            ]
            if (root / "release-new").exists():
                events.append(self.event("speech", recent, "synthetic new", {"new": True}, "new"))
            return events

    class Model(original_model):
        def __call__(self, prompt: str) -> dict[str, Any]:
            with sqlite3.connect(root / "daemon.db") as db:
                failures = db.execute(
                    "SELECT count(*) FROM budget WHERE state='failed'"
                ).fetchone()[0]
            if failures < 3:
                raise OSError("synthetic transient")
            if not (root / "recover").exists():
                raise OSError("synthetic awaiting recovery")
            return super().__call__(prompt)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("real model or credential access forbidden")

    daemon_wiring.FixtureAdapter = Source
    daemon_wiring.FixtureModel = Model
    daemon_wiring.StableModel = forbidden  # type: ignore[assignment]
    daemon_wiring.launcher.read_key = forbidden
    daemon_wiring.launcher.launch = forbidden
    jarvis_daemon.IDLE_SECONDS = 2
    raise SystemExit(jarvis_daemon.main())


def offline_supervisor_bootstrap() -> None:
    import sys
    from dataclasses import replace

    import daemon_wiring
    import supervisor

    original = daemon_wiring.component

    def component(root: Path, **kwargs: Any) -> Any:
        spec = original(root, fixture=True, speed=30)
        code = (
            f"import sys; sys.path.insert(0,{str(Path(__file__).parent)!r}); "
            "from test_jarvis_daemon import offline_daemon_bootstrap; offline_daemon_bootstrap()"
        )
        return replace(spec, command=(sys.executable, "-B", "-c", code, *spec.command[3:]))

    daemon_wiring.component = component
    raise SystemExit(supervisor.main())


class DaemonTests(unittest.TestCase):
    def setUp(self) -> None:
        from unittest.mock import patch

        # 79578f7f: raw perception ingestion is an explicit compatibility mode.
        ingress = patch("daemon_wiring.SENSES_RAW_TO_MIND", True)
        ingress.start()
        self.addCleanup(ingress.stop)
        self.temporary = tempfile.TemporaryDirectory(prefix="jarvis-acceptance-daemon-", dir="/tmp")
        self.addCleanup(self.temporary.cleanup)
        # acceptance=True 的生产约定：数据根必须是 <BASE>/t/acceptance-*，且 <BASE>/t 私有。
        # 原来直接在临时目录下建 data/，validate_root 会抛
        # "Acceptance BASE requires an existing t directory"（整类用例全红）。
        acc_base = Path(self.temporary.name).resolve() / "acc"
        acc_t = acc_base / "t"
        acc_t.mkdir(parents=True, exist_ok=True)
        acc_t.chmod(0o700)
        previous = os.environ.get("JARVIS_ACCEPTANCE_BASE")
        os.environ["JARVIS_ACCEPTANCE_BASE"] = str(acc_base)
        self.addCleanup(
            lambda: (
                os.environ.pop("JARVIS_ACCEPTANCE_BASE", None)
                if previous is None
                else os.environ.__setitem__("JARVIS_ACCEPTANCE_BASE", previous)
            )
        )
        self.root = acc_t / "acceptance-daemon-1"
        self.root.mkdir(mode=0o700)
        self.now = datetime(2026, 10, 16, 23, 29, tzinfo=CST).timestamp()

    def wiring(self) -> Any:
        import daemon_wiring

        self.assertTrue(hasattr(daemon_wiring, "Wiring"), "resident adapters are missing")
        return daemon_wiring.Wiring.create(
            self.root, fixture=True, acceptance=True, clock=lambda: self.now
        )

    @_slow_test(420)  # four 90s polling waits on a host shared with other suites
    def test_offline_default_supervisor_backfill_fail_recover_kill_restart(self) -> None:
        import os
        import signal
        import socket
        import subprocess
        import sys
        import time

        parent = self.root.parent
        config = parent / "offline-config.json"
        key = parent / "fake-key"
        key.write_text("FAKE-DAEMON-NONSECRET")
        key.chmod(0o600)
        config.write_text(
            json.dumps(
                {
                    "model": "fake-test-model",
                    "provider": "custom",
                    "base_url": "http://127.0.0.1:57431/v1",
                    "api_mode": "chat_completions",
                    "context_length": 256000,
                    "reasoning_effort": "low",
                }
            )
        )
        config.chmod(0o600)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        code = (
            f"import sys; sys.path.insert(0,{str(Path(__file__).parent)!r}); "
            "from test_jarvis_daemon import offline_supervisor_bootstrap; "
            "offline_supervisor_bootstrap()"
        )
        log = (parent / "offline-process.log").open("wb")
        self.addCleanup(log.close)
        # senses-waste: this lifecycle test drives THREE failed rounds before
        # letting the model recover, then requires the original batch to still
        # be consumable. With the new shipping budget (3) that third failure
        # parks the batch instead of retrying it, so the child is given the
        # previous, more tolerant budget explicitly. The parking behaviour
        # itself is covered by packaging/test_senses_waste.py.
        previous_limit = os.environ.get("JARVIS_SENSE_FAILURE_LIMIT")

        def restore_limit() -> None:
            if previous_limit is None:
                os.environ.pop("JARVIS_SENSE_FAILURE_LIMIT", None)
            else:
                os.environ["JARVIS_SENSE_FAILURE_LIMIT"] = previous_limit

        os.environ["JARVIS_SENSE_FAILURE_LIMIT"] = "5"
        self.addCleanup(restore_limit)
        process = subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-c",
                code,
                "run",
                "--data-root",
                str(self.root),
                "--config",
                str(config),
                "--key-file",
                str(key),
                "--port",
                str(port),
                "--test-port",
                "57431",
                "--acceptance-mode",
                "--tick",
                "0.05",
            ],
            stdout=log,
            stderr=log,
        )

        def cleanup() -> None:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)

        self.addCleanup(cleanup)

        def read(name: str) -> Any:
            try:
                return json.loads((self.root / name).read_text())
            except (FileNotFoundError, ValueError):
                return {}

        def wait(predicate: Any, timeout: float = 90) -> None:
            # Polling wait: returns as soon as the predicate holds, so the budget
            # only matters on a slow host. 25s was enough on an idle machine but
            # the offline probe -> cognition -> degraded chain exceeded it while
            # three other test suites shared these 4 vCPUs.
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if predicate():
                    return
                if process.poll() is not None:
                    self.fail((parent / "offline-process.log").read_text())
                time.sleep(0.05)
            self.fail(
                "offline lifecycle timeout: "
                + json.dumps(read("supervisor-status.json"))
                + (parent / "offline-process.log").read_text()
            )

        wait(lambda: read("daemon.heartbeat").get("status") == "degraded")
        first_health = read("daemon.heartbeat")
        self.assertGreaterEqual(first_health["cognition"]["recent_failures"], 3)
        with sqlite3.connect(self.root / "mind.db") as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM entries WHERE category='daemon_sense_consumed'"
                ).fetchone()[0],
                0,
            )
        (self.root / "recover").touch()
        wait(lambda: read("daemon.heartbeat").get("status") == "healthy")
        wait(
            lambda: all(
                c["state"] == "healthy"
                for c in read("supervisor-status.json").get("components", {}).values()
            )
        )
        state = read("supervisor-status.json")
        self.assertEqual(set(state["components"]), {"web", "jarvis-daemon"})
        first_pid = state["components"]["jarvis-daemon"]["pid"]
        timeline = read("daemon.heartbeat")["timeline_id"]
        os.kill(first_pid, signal.SIGKILL)
        wait(
            lambda: (
                read("supervisor-status.json")
                .get("components", {})
                .get("jarvis-daemon", {})
                .get("restart_count", 0)
                >= 1
            )
        )
        wait(lambda: read("daemon.heartbeat").get("pid") != first_pid)
        self.assertEqual(read("daemon.heartbeat")["timeline_id"], timeline)
        (self.root / "release-new").touch()

        def consumed_new() -> bool:
            with sqlite3.connect(self.root / "mind.db") as db:
                return (
                    db.execute(
                        "SELECT count(*) FROM entries WHERE category='daemon_sense_consumed'"
                    ).fetchone()[0]
                    == 2
                )

        wait(consumed_new)
        with sqlite3.connect(self.root / "daemon.db") as db:
            inbox = [json.loads(row[0]) for row in db.execute("SELECT payload FROM inbox")]
            self.assertEqual(len(inbox), 2)
            self.assertEqual(sum(e["payload"].get("count", 0) for e in inbox), 20000)
            self.assertEqual(db.execute("SELECT count(*) FROM backfill_seen").fetchone()[0], 20000)
        with sqlite3.connect(self.root / "mind.db") as db:
            markers = [
                json.loads(row[0])["event_id"]
                for row in db.execute(
                    "SELECT payload FROM entries WHERE category='daemon_sense_consumed'"
                )
            ]
            self.assertEqual(len(markers), len(set(markers)))
        tracked = [first_pid] + [
            c["pid"] for c in read("supervisor-status.json")["components"].values()
        ]
        process.terminate()
        self.assertEqual(process.wait(timeout=20), 0)
        self.assertEqual(read("supervisor-status.json")["state"], "stopped")
        self.assertEqual(read("daemon.heartbeat")["phase"], "stopped")
        for pid in tracked:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
        with socket.socket() as sock:
            self.assertNotEqual(sock.connect_ex(("127.0.0.1", port)), 0)
        self.offline_result = {
            "backfill_history_count": 20000,
            "inbox_count": len(inbox),
            "consumption_markers": len(markers),
            "unique_consumption_markers": len(set(markers)),
            "degraded_heartbeat": first_health,
            "final_heartbeat": read("daemon.heartbeat"),
            "final_supervisor": read("supervisor-status.json"),
            "tracked_pids": tracked,
            "exit_code": process.returncode,
            "data_parent": str(parent),
            "port_closed": True,
            "all_pids_gone": True,
        }

    def test_continuous_idle_thoughts_cover_every_hour_of_a_day(self) -> None:
        from jarvis_daemon import Daemon

        self.now = datetime(2026, 10, 16, 0, 0, tzinfo=CST).timestamp()
        wiring = self.wiring()
        wiring.adapters = []
        daemon = Daemon(wiring, clock=lambda: self.now)
        counts: list[int] = []
        for _ in range(24):
            before = len(wiring.mind.store.entries("thought"))
            for _ in range(12):
                daemon.tick()
                self.now += 300
            counts.append(len(wiring.mind.store.entries("thought")) - before)
        self.assertTrue(all(count > 0 for count in counts), counts)
        self.assertGreater(sum(counts), 30)

    def test_burst_is_paced_and_restart_does_not_refill_bucket(self) -> None:
        from daemon_wiring import CALL_BUCKET_CAPACITY, CALL_REFILL_SECONDS, MODEL_CALLS_PER_DAY

        wiring = self.wiring()

        def good(prompt: str) -> dict[str, Any]:
            return {"text": "synthetic"}

        wiring.raw_model = good
        for _ in range(int(CALL_BUCKET_CAPACITY)):
            wiring.model("{}", "thought")
        with self.assertRaisesRegex(RuntimeError, "ModelBudgetDeferred"):
            wiring.model("{}", "thought")
        restarted = self.wiring()
        self.assertFalse(restarted.budget_status()["allowed"])
        self.now += CALL_REFILL_SECONDS
        self.assertTrue(restarted.budget_status()["allowed"])
        self.assertLessEqual(restarted.used(), MODEL_CALLS_PER_DAY)
        self.now -= 3600
        self.assertLessEqual(restarted.budget_status()["tokens"], 1)

    def test_near_daily_ceiling_slows_without_counting_budget_as_failure(self) -> None:
        from daemon_wiring import CALL_REFILL_SECONDS, MODEL_CALLS_PER_DAY

        self.now = datetime(2026, 10, 16, 12, 0, tzinfo=CST).timestamp()
        wiring = self.wiring()
        with wiring.connect() as db:
            db.executemany(
                "INSERT INTO budget(day,phase,state) VALUES(?,?,'completed')",
                [(wiring.day(), "thought")] * (MODEL_CALLS_PER_DAY - 25),
            )
        status = wiring.budget_status()
        self.assertGreater(status["interval_seconds"], CALL_REFILL_SECONDS)
        self.assertTrue(wiring.think())
        self.assertFalse(wiring.think())
        self.assertEqual(wiring.cognition_health()["recent_failures"], 0)
        self.now += status["interval_seconds"] + 1
        self.assertTrue(wiring.think())
        self.assertLess(wiring.used(), MODEL_CALLS_PER_DAY)
        self.assertFalse(wiring.budget_status("task")["allowed"])

    def test_backlog_summary_is_bounded_and_receipts_reconcile(self) -> None:
        from daemon_wiring import PENDING_SENSE_LIMIT

        wiring = self.wiring()
        for n in range(128):
            wiring.mind.ingest(
                "tool_result",
                {
                    "daemon_event_id": str(n),
                    "sense_event": {
                        "source": "source-" + str(n % 2),
                        "kind": "speech",
                        "observed_at": datetime.fromtimestamp(self.now, CST).isoformat(),
                        "summary": "private raw values",
                        "payload": {"private": n},
                    },
                },
                source="senses:source-" + str(n % 2),
            )
        wiring.compact_pending()
        accounting = wiring.queue_accounting()
        self.assertLessEqual(accounting["pending"], PENDING_SENSE_LIMIT)
        self.assertEqual(accounting["merged"], 128)
        self.assertEqual(accounting["residual"], 0)
        summary = wiring.mind.store.entries("event")[-1]["payload"]["data"]["sense_event"]
        self.assertEqual(summary["payload"]["count"], 128)
        self.assertEqual(len(summary["payload"]["groups"]), 2)
        self.assertNotIn("private", json.dumps(summary))
        self.assertTrue(wiring.think())
        result = wiring.queue_accounting()
        self.assertEqual(result["pending"], 0)
        self.assertEqual(
            result["enqueued"], result["consumed"] + result["merged"] + result["suspended"]
        )
        self.assertEqual(self.wiring().queue_accounting(), result)

    def test_sir_turn_and_pending_senses_wake_idle_thoughts(self) -> None:
        import sqlite3

        from jarvis_daemon import ACTIVE_SECONDS, IDLE_SECONDS, Daemon

        wiring = self.wiring()
        wiring.adapters = []
        daemon = Daemon(wiring, clock=lambda: self.now)
        daemon.tick()
        self.assertGreaterEqual(daemon.next_due["think"] - self.now, IDLE_SECONDS)
        self.now += 16
        # BRAIN-004: activity_pending() no longer reads the timeline through
        # launcher.read_timeline(); it queries engine-home/state.db directly
        # (O(new rows), never the whole history), so a real public user row
        # is what wakes it now rather than a mocked read_timeline() return.
        database = wiring.root / "engine-home/state.db"
        with sqlite3.connect(database) as db:
            db.executescript(
                "CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, "
                "session_id TEXT, role TEXT, content TEXT, timestamp REAL)"
            )
            db.execute(
                "INSERT INTO messages VALUES(?,?,?,?,?)",
                (1, "web", "user", "synthetic new speech", self.now),
            )
        daemon.tick()
        self.assertLessEqual(daemon.next_due["think"] - self.now, ACTIVE_SECONDS)

    # r3 实测（docs/reports/linux-regress/durations.md）：单独跑 3 次 170s/120s/107s，
    # 中位数正好 120s = 全局 --timeout=120 的硬顶，满载那一次已实测 170s 被杀风险。
    # 按 3×中位数 = 360s 给预算；断言未改。
    @_slow_test(360)  # 中位数 120s × 3
    def test_poll_burst_compacts_pending_before_returning(self) -> None:
        from datetime import datetime
        from unittest.mock import patch

        import daemon_wiring
        from daemon_wiring import PENDING_SENSE_LIMIT
        from senses.base import Provenance, SenseEvent

        wiring = self.wiring()
        at = datetime.fromtimestamp(self.now, UTC)
        events = [
            SenseEvent(
                "fixture",
                "speech",
                at,
                at,
                "synthetic",
                {"synthetic": True},
                "low",
                Provenance("fixture", str(n)),
            )
            for n in range(1000)
        ]
        original = daemon_wiring.senses.poll_all

        def source(**kwargs: Any) -> list[SenseEvent]:
            original(**kwargs)
            return events

        with patch.object(daemon_wiring.senses, "poll_all", side_effect=source):
            wiring.poll()
        self.assertLessEqual(wiring.queue_accounting()["pending"], PENDING_SENSE_LIMIT)
        with wiring.connect() as db:
            self.assertLessEqual(
                db.execute("SELECT count(*) FROM inbox WHERE delivered=0").fetchone()[0],
                PENDING_SENSE_LIMIT,
            )
        self.assertEqual(wiring.queue_accounting()["residual"], 0)

    def test_merge_crash_restarts_without_overlapping_consumption(self) -> None:
        wiring = self.wiring()
        for n in range(64):
            wiring.mind.ingest("tool_result", {"daemon_event_id": str(n)}, source="synthetic")
        original = wiring.mind.store.append
        failed = False

        def interrupted(category: str, payload: Any, **kwargs: Any) -> Any:
            nonlocal failed
            if category == "daemon_sense_merged" and not failed:
                failed = True
                raise OSError("synthetic merge receipt crash")
            return original(category, payload, **kwargs)

        wiring.mind.store.append = interrupted
        with self.assertRaises(OSError):
            wiring.compact_pending()
        restarted = self.wiring()
        self.assertEqual(restarted.queue_accounting()["merged"], 64)
        self.assertEqual(restarted.queue_accounting()["pending"], 1)
        self.assertTrue(restarted.think())
        self.assertEqual(restarted.queue_accounting()["pending"], 0)

    def test_nested_merges_preserve_every_source_and_time_window(self) -> None:
        wiring = self.wiring()
        for batch in range(2):
            for n in range(64):
                wiring.mind.ingest(
                    "tool_result",
                    {
                        "daemon_event_id": f"{batch}-{n}",
                        "sense_event": {
                            "kind": "backfill_summary",
                            "source": str(n),
                            "observed_at": datetime.fromtimestamp(
                                self.now + n * 300, CST
                            ).isoformat(),
                            "payload": {"count": 10},
                            "background_only": True,
                        },
                    },
                    source="senses:" + str(n),
                )
            wiring.compact_pending()
        with wiring.connect() as db:
            groups = json.loads(
                db.execute("SELECT groups_json FROM summary_groups ORDER BY rowid DESC").fetchone()[
                    0
                ]
            )
        self.assertEqual(sum(group["count"] for group in groups), 1280)
        self.assertEqual(len(groups), 64)
        self.assertEqual(wiring.queue_accounting()["pending"], 1)

    def test_summary_context_preserves_counts_without_receipt_member_ids(self) -> None:
        wiring = self.wiring()
        for n in range(128):
            wiring.mind.ingest("tool_result", {"daemon_event_id": str(n)}, source="synthetic")
        wiring.compact_pending()
        pending = wiring.mind.context()["daemon_pending_senses"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].get("summary", {}).get("count"), 128)
        self.assertNotIn("merged_event_ids", json.dumps(wiring.mind.context()))

    @_slow_test(420)  # 24 simulated hours x ~5000 real sqlite-backed model calls
    def test_full_day_continuous_burst_stays_under_single_daily_cap(self) -> None:
        from daemon_wiring import CALL_REFILL_SECONDS, MODEL_CALLS_PER_DAY

        self.now = datetime(2026, 10, 16, 0, 0, tzinfo=CST).timestamp()
        wiring = self.wiring()

        def good(prompt: str) -> dict[str, Any]:
            return {"text": "synthetic"}

        wiring.raw_model = good
        hourly: list[int] = []
        for _ in range(24):
            count = 0
            for _ in range(int(3600 / CALL_REFILL_SECONDS)):
                while wiring.budget_status()["allowed"]:
                    wiring.model("{}", "thought")
                    count += 1
                self.now += CALL_REFILL_SECONDS
            hourly.append(count)
        with wiring.connect() as db:
            total = db.execute("SELECT count(*) FROM budget").fetchone()[0]
        self.assertTrue(all(count > 0 for count in hourly), hourly)
        self.assertLessEqual(total, MODEL_CALLS_PER_DAY)
        self.assertGreater(total, 5000)

    def test_daily_hard_ceiling_cannot_be_bypassed_by_other_phases(self) -> None:
        from daemon_wiring import MODEL_CALLS_PER_DAY

        wiring = self.wiring()
        with wiring.connect() as db:
            db.executemany(
                "INSERT INTO budget(day,phase,state) VALUES(?,?,'completed')",
                [(wiring.day(), "thought")] * MODEL_CALLS_PER_DAY,
            )
        for phase in ("thought", "question", "review", "task", "digest", "reflection"):
            with self.assertRaisesRegex(RuntimeError, "ModelBudgetDeferred"):
                wiring.model("{}", phase)
        self.assertEqual(wiring.used(), MODEL_CALLS_PER_DAY)

    def test_live_recovery_reconciles_consumption_before_merging_more_inputs(self) -> None:
        wiring = self.wiring()
        wiring.poll()
        original = wiring.mind.store.append

        def interrupted(category: str, payload: Any, **kwargs: Any) -> Any:
            if category == "daemon_sense_consumed":
                raise OSError("synthetic consumed receipt crash")
            return original(category, payload, **kwargs)

        wiring.mind.store.append = interrupted
        with self.assertRaises(OSError):
            wiring.think()
        wiring.mind.store.append = original
        for n in range(64):
            wiring.mind.ingest("tool_result", {"daemon_event_id": str(n)}, source="synthetic")
        wiring.compact_pending()
        wiring.reconcile_consumption()
        self.assertEqual(wiring.queue_accounting()["consumed"], 1)
        self.assertEqual(wiring.queue_accounting()["merged"], 64)

    def test_pending_inputs_are_canonical_ref_targets_without_merge_metadata(self) -> None:
        wiring = self.wiring()
        for n in range(32):
            wiring.mind.ingest("tool_result", {"daemon_event_id": str(n)}, source="synthetic")
        for n in range(10):
            wiring.mind.ingest("time", {"n": n}, source="clock")
        context = wiring.mind.context()
        pending_ids = {row["id"] for row in context["daemon_pending_senses"]}
        canonical_ids = {row["id"] for row in context["events"]}
        self.assertTrue(pending_ids <= canonical_ids)

    def test_soak_analysis_reports_all_logical_hours_and_honest_gaps(self) -> None:
        analyze = importlib.import_module("soak.analyze_soak")
        cognition_coverage = analyze.cognition_coverage
        samples: list[dict[str, Any]] = [
            {"logical_elapsed_seconds": n * 1800, "counters": {"thoughts": n}} for n in range(49)
        ]
        result = cognition_coverage(samples)
        self.assertEqual(result["status"], "OBSERVED_OK")
        self.assertEqual(result["complete_hours"], 24)
        self.assertEqual(result["hours_without_verified_thoughts"], [])
        samples[19]["counters"]["thoughts"] = 18
        samples[20]["counters"]["thoughts"] = 18
        self.assertEqual(cognition_coverage(samples)["status"], "ISSUE")
        self.assertEqual(cognition_coverage([])["status"], "UNKNOWN")

    def test_launcher_error_remains_unknown_not_a_retryable_failed_call(self) -> None:
        from unittest.mock import patch

        import daemon_wiring
        from daemon_wiring import StableModel

        wiring = self.wiring()
        wiring.raw_model = StableModel(wiring.root, {}, "FAKE-offline", wiring.timeline_id)
        with patch.object(
            daemon_wiring.launcher,
            "launch",
            side_effect=daemon_wiring.launcher.LauncherError("synthetic unknown dispatch"),
        ):
            with self.assertRaisesRegex(RuntimeError, "ModelOutcomeUnknown"):
                wiring.model("{}", "thought")
        with wiring.connect() as db:
            self.assertEqual(
                db.execute("SELECT state FROM budget").fetchone()[0], "dispatched_unknown"
            )
        with self.assertRaisesRegex(RuntimeError, "ModelBudgetDeferred"):
            wiring.model("{}", "thought")

    def test_context_trimming_keeps_candidate_origins_linked(self) -> None:
        from daemon_wiring import CONTEXT_BYTE_LIMIT, bounded_context

        context = {
            "instructions": "protocol",
            "pending_memories": [
                {"origin_id": "memory:a", "text": "a" * CONTEXT_BYTE_LIMIT},
                {"origin_id": "memory:b", "text": "b" * CONTEXT_BYTE_LIMIT},
            ],
            "beliefs": [],
            "pending_observations": [],
            "cached_relevance": [],
            "relevance_candidates": [{"belief_id": "memory:a"}, {"belief_id": "memory:b"}],
        }
        result = bounded_context(context)
        origins = {row["origin_id"] for row in result["pending_memories"]}
        self.assertTrue({row["belief_id"] for row in result["relevance_candidates"]} <= origins)

    def test_late_day_soft_threshold_still_tapers_before_hard_cap(self) -> None:
        from daemon_wiring import CALL_REFILL_SECONDS, MODEL_CALLS_PER_DAY

        self.now = datetime(2026, 10, 16, 23, 50, tzinfo=CST).timestamp()
        wiring = self.wiring()
        with wiring.connect() as db:
            db.executemany(
                "INSERT INTO budget(day,phase,state) VALUES(?,?,'completed')",
                [(wiring.day(), "thought")] * int(MODEL_CALLS_PER_DAY * 0.9),
            )
        self.assertGreater(wiring.budget_status()["interval_seconds"], CALL_REFILL_SECONDS)
        self.assertLessEqual(wiring.budget_status()["tokens"], 1)

    def test_compaction_does_not_reset_existing_failure_backoff(self) -> None:
        wiring = self.wiring()
        wiring.poll()
        identity = wiring.mind.context()["daemon_pending_senses"][0]["id"]
        with wiring.connect() as db:
            db.execute(
                "INSERT INTO sense_retry(event_id,failures,next_at,state,reason) "
                "VALUES(?,4,?,'pending','OSError')",
                (identity, self.now + 300),
            )
        for n in range(64):
            wiring.mind.ingest("tool_result", {"daemon_event_id": str(n)}, source="synthetic")
        wiring.compact_pending()
        # senses-waste: the merged summary inherits the batch's backoff, so it is
        # deliberately NOT in this round's context. Read it from the raw ledger.
        from daemon_wiring import sense_rows

        summaries = [
            row
            for row in sense_rows(wiring.mind.store, 80)
            if row["payload"]["data"]["sense_event"].get("kind") == "backlog_summary"
        ]
        self.assertEqual(len(summaries), 1)
        summary = str(summaries[0]["id"])
        with wiring.connect() as db:
            row = db.execute(
                "SELECT failures,next_at,state FROM sense_retry WHERE event_id=?", (summary,)
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], 4)
        self.assertEqual(row[1], self.now + 300)
        self.assertEqual(row[2], "pending")
        # senses-waste: a batch inside its backoff no longer pauses the whole
        # loop -- it is simply not offered again until next_at passes, so the
        # round runs (and succeeds) with no perception input.
        self.assertTrue(wiring.think())
        with wiring.connect() as db:
            after = db.execute(
                "SELECT failures,next_at,state,feeds FROM sense_retry WHERE event_id=?",
                (summary,),
            ).fetchone()
        self.assertEqual(tuple(after), (4, self.now + 300, "pending", 0))

    def test_daemon_entrypoint_exists(self) -> None:
        self.assertIsNotNone(importlib.util.find_spec("jarvis_daemon"))

    def test_sensor_reaches_model_and_reviewed_question_reaches_outreach(self) -> None:
        wiring = self.wiring()
        self.assertEqual(wiring.poll(), 1)
        self.assertTrue(wiring.think())
        wiring.contact()
        events = [
            r
            for r in wiring.mind.store.entries("event")
            if r["payload"]["data"].get("daemon_event_id")
        ]
        self.assertEqual(len(events), 1)
        calls = wiring.mind.store.entries("model_call")
        self.assertTrue(any(e["id"] in json.dumps(c["payload"]) for e in events for c in calls))
        questions = [r for r in wiring.mind.questions() if r["state"] == "ask_sir"]
        self.assertEqual(len(questions), 1)
        with sqlite3.connect(self.root / "outreach.db") as db:
            queued = db.execute("SELECT payload FROM intents").fetchall()
        self.assertEqual(len(queued), 1)
        queued_intent = json.loads(queued[0][0])
        self.assertTrue(queued_intent["needs_response"])
        self.assertEqual(queued_intent["reviewed_question"], questions[0]["text"])
        self.assertEqual(
            [c["payload"]["phase"] for c in calls], ["thought", "question", "question_review"]
        )

    def test_busy_ack_pool_is_model_authored_and_rotates_without_immediate_repeat(self) -> None:
        """Audit BRAIN-009(a): the busy receipt is pre-authored by the model
        (via the normal budgeted self.model path), never a hardcoded sentence,
        and never repeats the line it just used."""
        wiring = self.wiring()
        wiring.fixture = False  # exercise the real idle-hook path
        wiring.owner_sources = {"imessage"}
        lines = ["好的，稍后回复一", "好的，稍后回复二", "好的，稍后回复三"]

        def author(prompt: str) -> Any:
            return {"text": json.dumps({"lines": lines}, ensure_ascii=False)}

        wiring.raw_model = author
        self.assertTrue(wiring.refresh_busy_acks())
        with sqlite3.connect(self.root / "daemon.db") as db:
            pool = [r[0] for r in db.execute("SELECT text FROM busy_ack_pool ORDER BY id")]
        self.assertEqual(set(pool), set(lines))
        # Daily ceiling: a same-day refresh is a no-op (no second model call).
        wiring.raw_model = lambda prompt: (_ for _ in ()).throw(AssertionError("no re-call"))
        self.assertFalse(wiring.refresh_busy_acks())
        last = None
        for _ in range(8):
            text = wiring._pick_busy_ack()
            self.assertIn(text, pool)
            if last is not None:
                self.assertNotEqual(text, last)
            last = text

    def test_busy_ack_skips_silently_when_pool_empty_or_stale(self) -> None:
        """No model-authored line yet (or pool >7 days stale): silence plus a
        machine-readable event, never a fallback sentence."""
        wiring = self.wiring()
        wiring.fixture = False
        wiring.owner_sources = {"imessage"}
        logged: list[tuple[str, dict[str, Any]]] = []
        original_log = wiring.log

        def capture(event: str, **fields: Any) -> None:
            logged.append((event, fields))
            original_log(event, **fields)

        wiring.log = capture

        class RecordingAdapter:
            def __init__(self) -> None:
                self.sent: list[str] = []

            def deliver(self, delivery: Any, data_root: Path) -> None:
                self.sent.append(delivery.text)

        adapter = RecordingAdapter()
        wiring.outreach.imessage_adapter = adapter
        self.assertIsNone(wiring._pick_busy_ack())
        wiring._acknowledge_busy_imessage()
        assert wiring._busy_ack_thread is not None
        wiring._busy_ack_thread.join(timeout=5)
        self.assertEqual(adapter.sent, [])
        self.assertIn(
            ("imessage_busy_ack_skipped", {"reason": "no_model_authored_receipt"}), logged
        )

    def test_check_key_requests_enqueues_structured_intent_not_a_sentence(self) -> None:
        """Audit BRAIN-009(b): the model-upgrade suggestion becomes an outreach
        intent (facts only); the model authors the ask at dispatch time."""
        wiring = self.wiring()
        wiring.model_registry.upsert(
            "fictional-model-x",
            provider="fictional-provider",
            name="Fictional Model X",
            task_types=["reasoning"],
            quality_score=0.95,
            has_key=0,
            source_urls=["https://example.invalid/benchmark"],
        )
        wiring.check_key_requests()
        with sqlite3.connect(self.root / "outreach.db") as db:
            rows = db.execute("SELECT payload FROM intents").fetchall()
        self.assertEqual(len(rows), 1)
        intent = json.loads(rows[0][0])
        self.assertEqual(intent["urgency"], "low")
        self.assertTrue(intent["needs_response"])
        self.assertEqual(intent["model_candidate"]["provider"], "fictional-provider")
        self.assertTrue(intent["model_candidate"]["credential_in_chat_forbidden"])
        self.assertNotIn("text", intent)
        self.assertNotIn("Sir", json.dumps(intent, ensure_ascii=False))
        # Same-day re-run must not duplicate the pending/enqueued request.
        wiring.check_key_requests()
        with sqlite3.connect(self.root / "outreach.db") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM intents").fetchone()[0], 1)

    def test_check_key_requests_lock_busy_logs_and_skips_without_name_error(self) -> None:
        """Negative control (ruff F821): the busy-lock branch used an undefined
        `logger`; it must log a warning and return instead of raising NameError."""
        import fcntl
        import os

        wiring = self.wiring()
        wiring.model_registry.upsert(
            "fictional-model-z",
            provider="fictional-provider",
            name="Fictional Model Z",
            task_types=["reasoning"],
            quality_score=0.95,
            has_key=0,
            source_urls=["https://example.invalid/benchmark"],
        )
        fd = os.open(self.root / "key_requests.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertLogs("daemon_wiring", level="WARNING") as captured:
                wiring.check_key_requests()
        finally:
            os.close(fd)
        self.assertTrue(
            any("lock busy" in line for line in captured.output),
            captured.output,
        )
        with sqlite3.connect(self.root / "outreach.db") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM intents").fetchone()[0], 0)

    def test_delivered_key_request_does_not_silence_next_day_reminder(self) -> None:
        """A committed (delivered) request is terminal; after the 24h ledger cooldown
        the same still-keyless model may be suggested again."""
        wiring = self.wiring()
        wiring.model_registry.upsert(
            "fictional-model-y",
            provider="fictional-provider",
            name="Fictional Model Y",
            task_types=["reasoning"],
            quality_score=0.95,
            has_key=0,
            source_urls=["https://example.invalid/benchmark"],
        )
        start = wiring.clock()
        wiring.check_key_requests()
        with sqlite3.connect(self.root / "outreach.db") as db:
            db.execute("UPDATE intents SET status='committed'")
        wiring.clock = lambda: start + 90000.0
        wiring.check_key_requests()
        with sqlite3.connect(self.root / "outreach.db") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM intents").fetchone()[0], 2)

    def test_failed_round_requeues_without_consumption_then_recovers(self) -> None:
        wiring = self.wiring()
        wiring.poll()
        good = wiring.raw_model

        def broken(prompt: str) -> Any:
            raise OSError("synthetic failure")

        wiring.raw_model = broken
        self.assertFalse(wiring.think())
        self.assertEqual(wiring.mind.store.entries("daemon_sense_consumed"), [])
        calls = len(wiring.mind.store.entries("model_call"))
        wiring.think()
        self.assertEqual(len(wiring.mind.store.entries("model_call")), calls)
        wiring.raw_model = good
        self.now += 3600
        self.assertTrue(wiring.think())
        self.assertEqual(len(wiring.mind.store.entries("daemon_sense_consumed")), 1)
        restarted = self.wiring()
        self.assertEqual(restarted.mind.context()["daemon_pending_senses"], [])
        restarted.think()
        self.assertEqual(len(restarted.mind.store.entries("daemon_sense_consumed")), 1)

    def test_unknown_dispatch_stays_unknown_and_new_thought_can_continue(self) -> None:
        wiring = self.wiring()
        wiring.poll()
        with wiring.connect() as db:
            db.execute(
                "INSERT INTO budget(day,phase,state) VALUES(?,?,?)",
                (wiring.day(), "thought", "dispatched_unknown"),
            )
        self.assertTrue(wiring.think())
        self.assertTrue(wiring.mind.store.entries("daemon_sense_consumed"))
        with wiring.connect() as db:
            self.assertEqual(
                db.execute("SELECT state FROM budget WHERE id=1").fetchone()[0],
                "dispatched_unknown",
            )

    def test_partial_thought_write_never_consumes_the_batch(self) -> None:
        wiring = self.wiring()
        wiring.poll()
        base = wiring.raw_model

        def two_thoughts(prompt: str) -> Any:
            result = base(prompt)
            parsed = json.loads(result["text"])
            if "thoughts" in parsed:
                import copy

                second = copy.deepcopy(parsed["thoughts"][0])
                second["id"] = "t2"
                parsed["thoughts"].append(second)
                result["text"] = json.dumps(parsed)
            return result

        original = wiring.mind.store.append
        persisted = 0

        def interrupted(category: str, payload: Any, **kwargs: Any) -> Any:
            nonlocal persisted
            if category == "thought":
                persisted += 1
                if persisted == 2:
                    raise OSError("crash in multi-thought commit")
            return original(category, payload, **kwargs)

        wiring.raw_model = two_thoughts
        wiring.mind.store.append = interrupted
        batch = wiring.mind.context()["daemon_pending_senses"]
        self.assertTrue(batch, "fixture must have produced a pending sense to protect")
        with self.assertRaises(OSError):
            wiring.think()
        restarted = self.wiring()
        self.assertFalse(restarted.mind.store.entries("daemon_sense_consumed"))
        # senses-waste: the crashed round spends one delivery slot (a local
        # write failure is a channel fault, not evidence against the sense),
        # and the batch waits out its (short) backoff instead of being offered
        # again immediately.
        with restarted.connect() as db:
            retry = db.execute(
                "SELECT failures,feeds,next_at,state FROM sense_retry WHERE event_id=?",
                (batch[0]["id"],),
            ).fetchone()
        self.assertIsNotNone(retry)
        self.assertEqual((retry[0], retry[1], retry[3]), (0, 1, "pending"))
        self.now = float(retry[2]) + 1
        self.assertTrue(restarted.mind.context()["daemon_pending_senses"])

    def test_persisted_thought_crash_is_reconciled_without_model_replay(self) -> None:
        wiring = self.wiring()
        wiring.poll()
        original = wiring.reconcile_consumption
        count = 0

        def interrupted() -> None:
            nonlocal count
            count += 1
            if count == 2:
                raise OSError("crash after thought commit")
            original()

        wiring.reconcile_consumption = interrupted
        with self.assertRaises(OSError):
            wiring.think()
        self.assertFalse(wiring.mind.store.entries("daemon_sense_consumed"))
        self.assertTrue(wiring.mind.store.entries("thought"))
        restarted = self.wiring()
        self.assertEqual(len(restarted.mind.store.entries("daemon_sense_consumed")), 1)
        self.assertEqual(restarted.mind.context()["daemon_pending_senses"], [])

    def test_invalid_model_response_does_not_consume_perceptions(self) -> None:
        wiring = self.wiring()
        wiring.poll()

        def invalid(prompt: str) -> Any:
            return {"text": "invalid json"}

        wiring.raw_model = invalid
        self.assertFalse(wiring.think())
        self.assertFalse(wiring.mind.store.entries("daemon_sense_consumed"))
        self.assertTrue(wiring.mind.store.entries("validation_error"))

    def test_failures_degrade_heartbeat_and_suspend_poison_batch(self) -> None:
        from daemon_wiring import SENSE_FAILURE_LIMIT
        from jarvis_daemon import Daemon

        wiring = self.wiring()
        wiring.poll()

        def broken(prompt: str) -> Any:
            # Not a channel fault (OSError/timeout): those only spend the
            # delivery budget. A broken round that produced no usable thought
            # for this input is what parks a poison batch.
            raise RuntimeError("synthetic failure")

        wiring.raw_model = broken
        for _ in range(SENSE_FAILURE_LIMIT):
            wiring.think()
            self.now += 3600
        daemon = Daemon(wiring, clock=lambda: self.now)
        # force=True: this inspects content right after a state change, not the
        # new write-rate throttle (BRAIN-016), so bypass it deliberately.
        daemon.heartbeat("idle", force=True)
        health = json.loads((self.root / "daemon.heartbeat").read_text())
        self.assertEqual(health["status"], "degraded")
        self.assertEqual(health["cognition"]["recent_failures"], SENSE_FAILURE_LIMIT)
        self.assertEqual(health["cognition"]["last_error_type"], "RuntimeError")
        self.assertEqual(wiring.mind.store.entries("daemon_sense_consumed"), [])
        suspended = wiring.mind.store.entries("daemon_sense_suspended")
        self.assertEqual(len(suspended), 1)
        self.assertEqual(suspended[0]["payload"]["reason"], "failure_limit")
        self.assertEqual(wiring.mind.context()["daemon_pending_senses"], [])
        wiring.raw_model = __import__("daemon_wiring").FixtureModel()
        wiring.think()
        daemon.heartbeat("idle", force=True)
        self.assertEqual(
            json.loads((self.root / "daemon.heartbeat").read_text())["status"], "healthy"
        )

    def test_checkpoint_a_interrupt_is_neutral_not_a_failed_cognitive_round(self) -> None:
        """Independent review BLOCKER: inner_runtime.InnerLoop.step() checkpoint
        A (urgent ingress already pending before any model call for this round)
        must read as a cooperative yield in Wiring.think(), never a failure.

        Before this fix, think() judged success purely from whether a new
        phase=thought model_call appeared after mind.step() returned
        (`new_calls`); checkpoint A dispatches none, so that check alone cannot
        tell "interrupted before starting" apart from "the thought call
        failed". Every entry in `pending` -- including the very urgent sense
        that set the interrupt -- was charged a failure via finish_round, and
        a success=0 cognitive_rounds row could flip cognition_health() to
        degraded on nothing but an interruption. Run SENSE_FAILURE_LIMIT+2
        rounds, all checkpoint-A-interrupted: the urgent sense must survive
        every one of them still pending, never suspended.
        """
        import threading

        from daemon_wiring import SENSE_FAILURE_LIMIT

        wiring = self.wiring()
        wiring.poll()
        pending_before = wiring.mind.context()["daemon_pending_senses"]
        self.assertTrue(pending_before, "fixture must have produced a pending sense to protect")

        wiring.mind.interrupt_event = threading.Event()
        wiring.mind.interrupt_event.set()

        for _ in range(SENSE_FAILURE_LIMIT + 2):
            self.assertTrue(wiring.think())
            self.assertEqual(wiring.mind.last_step_outcome, "interrupted_before_thought")

        rounds_run = SENSE_FAILURE_LIMIT + 2
        # No model was ever dispatched (checkpoint A yields before that), and
        # no failure accounting at all: no cognitive_rounds row, no sense_retry
        # row, and -- the sharpest regression check -- the urgent sense is
        # never suspended even after far more than SENSE_FAILURE_LIMIT rounds.
        self.assertEqual(wiring.mind.store.entries("model_call"), [])
        self.assertEqual(wiring.mind.store.entries("thought"), [])
        self.assertEqual(len(wiring.mind.store.entries("step_interrupted")), rounds_run)
        for row in wiring.mind.store.entries("step_interrupted"):
            self.assertEqual(row["payload"]["checkpoint"], "thought")
        with wiring.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM cognitive_rounds").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM sense_retry").fetchone()[0], 0)
        self.assertEqual(wiring.mind.store.entries("daemon_sense_suspended"), [])
        self.assertEqual(wiring.cognition_health()["status"], "healthy")
        self.assertEqual(wiring.cognition_health()["recent_failures"], 0)
        self.assertEqual(wiring.mind.context()["daemon_pending_senses"], pending_before)

        # Once uninterrupted, the same pending sense is processed normally.
        wiring.mind.interrupt_event.clear()
        self.assertTrue(wiring.think())
        self.assertEqual(wiring.mind.last_step_outcome, "completed")
        self.assertTrue(wiring.mind.store.entries("model_call"))

    def test_stop_from_main_module_copy_is_also_neutral(self) -> None:
        """Production starts jarvis_daemon.py as __main__: the StopRequested its
        signal handler raises is __main__.StopRequested, not
        jarvis_daemon.StopRequested. The carve-out must still recognise it."""
        StopRequested = type("StopRequested", (BaseException,), {"__module__": "__main__"})

        wiring = self.wiring()
        wiring.poll()

        def stopped() -> Any:
            raise StopRequested()

        wiring.mind.step = stopped  # type: ignore[method-assign]
        with self.assertRaises(StopRequested):
            wiring.think()
        with wiring.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM cognitive_rounds").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM sense_retry").fetchone()[0], 0)

    def test_cooperative_stop_mid_think_is_not_a_failed_cognitive_round(self) -> None:
        """INCIDENT 20261026-231106: Daemon.stop() raises StopRequested *from*
        the SIGTERM/SIGINT handler, so a service-manager or watchdog restart
        lands in the middle of step() -- typically inside a 60-90s model call --
        rather than between stages. think()'s blanket `except BaseException`
        booked that as a failed round: one success=0 cognitive_rounds row plus a
        sense_retry failure for every entry in `pending`. Run that SENSE_FAILURE_LIMIT
        + 2 times and Sir's own queued messages get suspended as "poison", which
        is exactly what the watchdog restart loop produced tonight. A cooperative
        stop must be accounting-neutral: nothing consumed, nothing charged, and
        the batch retried unchanged by the next process.
        """
        from daemon_wiring import SENSE_FAILURE_LIMIT
        from jarvis_daemon import StopRequested

        wiring = self.wiring()
        wiring.poll()
        pending_before = wiring.mind.context()["daemon_pending_senses"]
        self.assertTrue(pending_before, "fixture must have produced a pending sense to protect")

        def stopped() -> Any:
            raise StopRequested()

        wiring.mind.step = stopped  # type: ignore[method-assign]
        for attempt in range(SENSE_FAILURE_LIMIT + 2):
            with self.assertRaises(StopRequested):
                wiring.think()
            # Checked per attempt, not just at the end: the first charged round
            # already pushes the batch into sense_retry backoff, after which a
            # later attempt returns False early and hides the damage.
            with wiring.connect() as db:
                self.assertEqual(
                    db.execute("SELECT count(*) FROM cognitive_rounds").fetchone()[0],
                    0,
                    f"attempt {attempt}: an interrupted round is not a failed round",
                )
                self.assertEqual(
                    db.execute("SELECT count(*) FROM sense_retry").fetchone()[0],
                    0,
                    f"attempt {attempt}: a stopped round must not charge its senses",
                )

        with wiring.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM cognitive_rounds").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM sense_retry").fetchone()[0], 0)
        self.assertEqual(wiring.mind.store.entries("daemon_sense_suspended"), [])
        self.assertEqual(wiring.mind.store.entries("daemon_sense_consumed"), [])
        self.assertEqual(wiring.cognition_health()["status"], "healthy")
        self.assertEqual(wiring.cognition_health()["recent_failures"], 0)
        self.assertEqual(wiring.mind.context()["daemon_pending_senses"], pending_before)

    def test_schema_rejection_names_its_reason_in_the_cognitive_ledger(self) -> None:
        """INCIDENT 20261026-231106: a model answer that inner_runtime *rejects*
        (bad envelope, duplicate JSON key) and a model call that never produced
        an answer both used to be recorded as the catch-all
        "InvalidOrUnavailableThought". The self-heal report therefore blamed the
        model channel for what the ledger already knew was a format rejection,
        and the 20-row incident listing mixed the two kinds indistinguishably.
        The round still counts as a failure -- it is spent either way -- but it
        must carry the specific reason.
        """
        wiring = self.wiring()
        wiring.poll()

        def invalid(prompt: str) -> Any:
            return {"text": "invalid json"}

        wiring.raw_model = invalid
        self.assertFalse(wiring.think())
        rejected = wiring.mind.store.entries("validation_error")
        self.assertTrue(rejected, "the fixture response must be rejected, not accepted")
        reason = rejected[-1]["payload"]["reason"]
        with wiring.connect() as db:
            row = db.execute(
                "SELECT success, error_type FROM cognitive_rounds ORDER BY seq DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(row[0], 0)
        self.assertEqual(row[1], "InvalidOrUnavailableThought:" + reason)
        self.assertEqual(wiring.cognition_health()["last_error_type"], row[1])

    def test_long_stage_refreshes_heartbeat_mtime_so_the_watchdog_does_not_kill_it(
        self,
    ) -> None:
        """Long stages refresh JSON wall_time and mtime atomically together."""
        import os
        import threading
        import time

        import jarvis_daemon
        from jarvis_daemon import Daemon

        wiring = self.wiring()
        writing = Daemon(wiring, clock=lambda: self.now)
        writing.heartbeat("think", force=True)
        beat = self.root / "daemon.heartbeat"
        self.assertTrue(beat.exists())
        initial = json.loads(beat.read_text())
        stale = time.time() - 900
        os.utime(beat, (stale, stale))
        original = jarvis_daemon.STAGE_PROGRESS_BEAT_SECONDS
        self.addCleanup(setattr, jarvis_daemon, "STAGE_PROGRESS_BEAT_SECONDS", original)
        jarvis_daemon.STAGE_PROGRESS_BEAT_SECONDS = 0.05
        seen: dict[str, Any] = {}

        def slow() -> None:
            time.sleep(0.4)
            seen["age"] = time.time() - beat.stat().st_mtime
            seen["phase"] = json.loads(beat.read_text())["phase"]
            seen["wall_time"] = json.loads(beat.read_text())["wall_time"]

        self.assertIsNone(writing.stage("think", slow, 30.0))
        self.assertLess(seen["age"], 30.0, "release freshness bound must not expire")
        self.assertEqual(seen["phase"], "think")
        self.assertGreater(seen["wall_time"], initial["wall_time"])
        self.assertEqual(
            [t.name for t in threading.enumerate() if t.name == "stage-beat:think"],
            [],
            "the beat thread must not outlive the stage",
        )

    def test_daemon_start_writes_fresh_heartbeat_before_first_tick(self) -> None:
        """A new PID cannot be judged by a previous generation's file."""
        import os
        import time

        from jarvis_daemon import Daemon

        wiring = self.wiring()
        target = self.root / "daemon.heartbeat"
        stale = time.time() - 900
        target.write_text(json.dumps({"pid": 1, "wall_time": stale, "status": "healthy"}))
        os.utime(target, (stale, stale))
        daemon = Daemon(wiring, clock=lambda: self.now)

        def first_tick() -> None:
            payload = json.loads(target.read_text())
            self.assertEqual(payload["pid"], os.getpid())
            self.assertEqual(payload["phase"], "starting")
            self.assertLess(time.time() - target.stat().st_mtime, 1.0)
            daemon.stopping.set()

        daemon.tick = first_tick  # type: ignore[method-assign]
        self.assertEqual(daemon.run(), 0)

    def test_stage_heartbeat_does_not_refresh_old_or_failed_health(self) -> None:
        """No snapshot from this process, or a failed probe, stays unhealthy."""
        import os
        from jarvis_daemon import Daemon

        wiring = self.wiring()
        daemon = Daemon(wiring, clock=lambda: self.now)
        target = self.root / "daemon.heartbeat"
        target.write_text('{"status":"healthy","pid":1,"wall_time":1}')
        os.utime(target, (1, 1))
        daemon._refresh_stage_heartbeat()  # type: ignore[attr-defined]
        self.assertEqual(target.stat().st_mtime, 1)
        daemon.heartbeat("healthy", force=True)
        before = target.read_bytes(), target.stat().st_mtime_ns

        def broken() -> dict[str, object]:
            raise RuntimeError("health observation failed")

        wiring.cognition_health = broken  # type: ignore[method-assign]
        daemon.heartbeat("broken", force=True)
        daemon._refresh_stage_heartbeat()  # type: ignore[attr-defined]
        self.assertEqual((target.read_bytes(), target.stat().st_mtime_ns), before)

    def test_oversized_multibyte_context_is_trimmed_before_runtime_guard(self) -> None:
        from context_limits import INNER_CONTEXT_BYTE_LIMIT as CONTEXT_BYTE_LIMIT

        wiring = self.wiring()
        for number in range(20):
            wiring.mind.ingest(
                "tool_result",
                {"daemon_event_id": str(number), "value": "感知" * 10000},
                source="synthetic",
            )
        context = wiring.mind.context()
        self.assertLessEqual(
            len(json.dumps(context, ensure_ascii=False).encode()), CONTEXT_BYTE_LIMIT
        )
        # Oversized perceptions are charged to daemon_pending_senses (they are
        # removed with their canonical event as one unit); other history is
        # charged to events. Either way the overflow must be counted, never
        # silently dropped.
        omitted = {**context["daemon_context_omitted"], **context.get("context_omitted", {})}
        self.assertGreater(omitted.get("events", 0) + omitted.get("daemon_pending_senses", 0), 0)
        seen: list[str] = []
        good = wiring.raw_model

        def capture(prompt: str) -> Any:
            seen.append(prompt)
            return good(prompt)

        wiring.raw_model = capture
        self.assertTrue(wiring.think())
        self.assertTrue(seen)
        self.assertTrue(all(len(p.encode()) <= CONTEXT_BYTE_LIMIT for p in seen))
        self.assertFalse(wiring.mind.store.entries("context_error"))

    def test_context_budget_aliases_share_one_source(self) -> None:
        import daemon_wiring
        import inner_model
        import jarvis_daemon
        from context_limits import INNER_CONTEXT_BYTE_LIMIT

        self.assertEqual(jarvis_daemon.CONTEXT_BYTE_LIMIT, INNER_CONTEXT_BYTE_LIMIT)
        self.assertEqual(daemon_wiring.CONTEXT_BYTE_LIMIT, INNER_CONTEXT_BYTE_LIMIT)
        self.assertEqual(inner_model.INNER_CONTEXT_BYTE_LIMIT, INNER_CONTEXT_BYTE_LIMIT)

    def test_auxiliary_prefix_and_multibyte_context_fit_shared_budget(self) -> None:
        from context_limits import INNER_CONTEXT_BYTE_LIMIT

        wiring = self.wiring()
        seen: list[str] = []

        def capture(prompt: str) -> Any:
            seen.append(prompt)
            return {"text": "synthetic"}

        wiring.raw_model = capture
        prefix = "复盘材料："
        # 负载必须**按当前预算缩放**：INNER_CONTEXT_BYTE_LIMIT 从 16000 抬到 48000 后，
        # 原来写死的 10000 个汉字（~30KB）已经装得下，触发不到截断路径，断言必然假红。
        # 每个汉字 3 字节，这里取 limit/3 + 2000 字 ≈ 超预算 6KB。
        blob = "界" * (INNER_CONTEXT_BYTE_LIMIT // 3 + 2000)
        wiring.model(prefix + json.dumps({"events": [blob]}, ensure_ascii=False), "task")
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].startswith(prefix))
        self.assertLessEqual(len(seen[0].encode("utf-8")), INNER_CONTEXT_BYTE_LIMIT)
        self.assertIn("daemon_context_omitted", json.loads(seen[0][len(prefix) :]))

    def test_initial_backfill_summarizes_history_but_keeps_new_arrivals_raw(self) -> None:
        from datetime import datetime
        from unittest.mock import patch

        import daemon_wiring
        from senses.base import Provenance, SenseEvent

        wiring = self.wiring()
        old = datetime.fromtimestamp(self.now - 86400 * 2, UTC)
        recent = datetime.fromtimestamp(self.now - 10, UTC)

        def event(number: int, stamp: datetime) -> SenseEvent:
            return SenseEvent(
                "synthetic",
                "speech",
                stamp,
                recent,
                f"private-{number}",
                {"secret": number},
                "high",
                Provenance("synthetic", str(number)),
            )

        events = [event(n, old) for n in range(20000)] + [event(20001, recent)]
        real_poll = daemon_wiring.senses.poll_all

        def poll(**kwargs: Any) -> list[SenseEvent]:
            real_poll(**kwargs)  # Create the real staged cursor database.
            return events

        with patch.object(daemon_wiring.senses, "poll_all", side_effect=poll):
            self.assertEqual(wiring.poll(), 2)
            events = [event(20002, old)]  # Late arrival is new, even with an old observation time.
            self.assertEqual(wiring.poll(), 1)
        rows = wiring.mind.store.entries("event")
        summaries = [
            r for r in rows if r["payload"]["data"]["sense_event"]["kind"] == "backfill_summary"
        ]
        self.assertEqual(len(summaries), 1)
        summary = summaries[0]["payload"]["data"]["sense_event"]
        self.assertEqual(summary["payload"]["count"], 20000)
        self.assertNotIn("private-", json.dumps(summary))
        self.assertNotIn("secret", json.dumps(summary))
        self.assertEqual(len(rows), 3)

    def test_backfill_replay_after_cursor_crash_does_not_expand_summary(self) -> None:
        from datetime import datetime
        from unittest.mock import patch

        import daemon_wiring
        from senses.base import Provenance, SenseEvent

        wiring = self.wiring()
        stamp = datetime.fromtimestamp(self.now - 86400, UTC)
        event = SenseEvent(
            "synthetic",
            "speech",
            stamp,
            stamp,
            "private",
            {"secret": 1},
            "high",
            Provenance("synthetic", "one"),
        )
        original_poll = daemon_wiring.senses.poll_all

        def source(**kwargs: Any) -> list[SenseEvent]:
            original_poll(**kwargs)
            return [event]

        with patch.object(daemon_wiring.senses, "poll_all", side_effect=source):
            with patch.object(daemon_wiring.os, "replace", side_effect=OSError("cursor crash")):
                with self.assertRaises(OSError):
                    wiring.poll()
            restarted = self.wiring()
            self.assertEqual(restarted.poll(), 1)
            self.assertEqual(restarted.poll(), 0)
        summaries = restarted.mind.store.entries("event")
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0]["payload"]["data"]["sense_event"]["payload"]["count"], 1)

    def test_claimed_todo_uses_model_and_is_not_lost_after_generation_crash(self) -> None:
        wiring = self.wiring()
        with sqlite3.connect(self.root / "affect.db") as db:
            db.execute(
                "INSERT INTO todos(created_at,task,recovery) VALUES(?,?,?)",
                (self.now - 86400, "synthetic task", "synthetic"),
            )
        wiring.tasks()
        self.assertEqual(wiring.used("task"), 1)
        with sqlite3.connect(self.root / "affect.db") as db:
            self.assertEqual(db.execute("SELECT status FROM todos").fetchone()[0], "resumed")
            self.assertEqual(
                db.execute("SELECT count(*) FROM dialogue_todo_delivery").fetchone()[0], 1
            )
        wiring.tasks()
        self.assertEqual(wiring.used("task"), 1)

    def test_reflection_model_is_budgeted_and_lessons_enter_both_contexts(self) -> None:
        from datetime import datetime
        from unittest.mock import patch

        wiring = self.wiring()
        # Wiring's fixture clock does not control MindStore's wall-clock writes.
        with patch("inner_loop.datetime", wraps=datetime) as store_datetime:
            store_datetime.now.return_value = datetime.fromtimestamp(self.now, UTC)
            wiring.poll()
        wiring.reflect("2026-10-16")
        self.assertEqual(wiring.used("reflection"), 1)
        self.assertTrue(wiring.dialogue_context()["lessons"])
        self.assertTrue(wiring.mind.context()["lessons"])

    def test_restart_replay_does_not_duplicate_event_or_outreach(self) -> None:
        wiring = self.wiring()
        wiring.poll()
        wiring.think()
        wiring.contact()
        timeline = wiring.timeline_id
        restarted = self.wiring()
        self.assertEqual(restarted.timeline_id, timeline)
        self.assertEqual(restarted.poll(), 0)
        restarted.contact()
        events = [
            r
            for r in restarted.mind.store.entries("event")
            if r["payload"]["data"].get("daemon_event_id")
        ]
        self.assertEqual(len(events), 1)
        with sqlite3.connect(self.root / "outreach.db") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM intents").fetchone()[0], 1)
        self.assertEqual(restarted.used(), 3)

    def test_reflection_at_2330_once_including_restart(self) -> None:
        from jarvis_daemon import Daemon

        wiring = self.wiring()
        daemon = Daemon(wiring, clock=lambda: self.now)
        daemon.tick()
        self.assertEqual(wiring.used("reflection"), 0)
        self.now += 60
        daemon.tick()
        daemon.tick()
        Daemon(self.wiring(), clock=lambda: self.now).tick()
        self.assertEqual(wiring.used("reflection"), 1)

    def test_failure_isolated_and_heartbeat_changes(self) -> None:
        from jarvis_daemon import Daemon

        wiring = self.wiring()

        def broken() -> int:
            raise OSError("synthetic")

        wiring.poll = broken
        # Same fake clock drives both `clock` and `wall_clock`: advancing
        # self.now also advances the heartbeat/log write-rate throttle
        # (BRAIN-016), so the second tick()'s heartbeat is not skipped as a
        # near-simultaneous duplicate of the first.
        daemon = Daemon(wiring, clock=lambda: self.now, wall_clock=lambda: self.now)
        daemon.tick()
        before = json.loads((self.root / "daemon.heartbeat").read_text())
        self.now += 16
        daemon.tick()
        after = json.loads((self.root / "daemon.heartbeat").read_text())
        self.assertGreater(after["ticks"], before["ticks"])
        with wiring.connect() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM log WHERE event='stage_error'").fetchone()[0], 2
            )
        self.assertGreaterEqual(wiring.used("thought"), 1)

    def test_model_budget_persists_on_restart_and_renews_next_day(self) -> None:
        from daemon_wiring import MODEL_CALLS_PER_DAY

        wiring = self.wiring()
        with wiring.connect() as db:
            db.executemany(
                "INSERT INTO budget(day,phase,state) VALUES(?,?,?)",
                [(wiring.day(), "thought", "completed")] * MODEL_CALLS_PER_DAY,
            )
        self.assertFalse(self.wiring().think())
        self.now += 86400
        self.assertTrue(self.wiring().think())

    def test_reflection_has_reserved_daily_budget(self) -> None:
        from daemon_wiring import MODEL_CALLS_PER_DAY

        wiring = self.wiring()
        with wiring.connect() as db:
            db.executemany(
                "INSERT INTO budget(day,phase,state) VALUES(?,?,?)",
                [(wiring.day(), "thought", "completed")] * (MODEL_CALLS_PER_DAY - 1),
            )
        self.assertFalse(wiring.think())
        wiring.reflect("2026-10-16")
        self.assertEqual(wiring.used("reflection"), 1)

    def test_stop_at_phase_boundary_starts_no_more_work(self) -> None:
        from jarvis_daemon import Daemon

        wiring = self.wiring()
        daemon = Daemon(wiring, clock=lambda: self.now)
        wiring.think = lambda: daemon.stopping.set()

        def unexpected() -> None:
            self.fail("work started after stop")

        wiring.contact = unexpected
        wiring.tasks = unexpected
        wiring.dispatch = unexpected
        daemon.tick()

    def test_pending_sensor_batch_is_visible_to_mind(self) -> None:
        wiring = self.wiring()
        for number in range(12):
            wiring.mind.ingest("tool_result", {"daemon_event_id": str(number)}, source="synthetic")
        context = wiring.mind.context()
        # 上下文按字节预算裁剪，pending senses 属于可裁剪项；断言的是
        # "没有被静默丢掉"：在场的条数 + 被记入 omitted 的条数必须等于 12。
        shown = len(context["daemon_pending_senses"])
        trimmed = context.get("context_omitted", {}).get("daemon_pending_senses", 0)
        self.assertEqual(shown + trimmed, 12)

    def test_generated_todo_result_recovered_without_model_retry(self) -> None:
        wiring = self.wiring()
        with sqlite3.connect(self.root / "affect.db") as db:
            db.execute(
                "INSERT INTO todos(created_at,task,recovery) VALUES(?,?,?)",
                (self.now - 86400, "synthetic task", "synthetic"),
            )

        def interrupted(key: str, text: str, reason: str) -> str:
            raise OSError("synthetic enqueue interruption")

        wiring.enqueue_once = interrupted
        with self.assertRaises(OSError):
            wiring.tasks()
        restarted = self.wiring()
        restarted.tasks()
        self.assertEqual(restarted.used("task"), 1)
        with sqlite3.connect(self.root / "outreach.db") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone()[0], 1)

    def test_quiet_backlog_gets_model_digest_without_database_lock(self) -> None:
        from jarvis_daemon import CST

        wiring = self.wiring()
        self.now = datetime(2026, 10, 16, 3, 0, tzinfo=CST).timestamp()
        wiring.enqueue_once("synthetic-quiet", "synthetic body", "synthetic")
        wiring.dispatch()
        self.now = datetime(2026, 10, 16, 7, 31, tzinfo=CST).timestamp()
        wiring.dispatch()
        with sqlite3.connect(self.root / "outreach.db") as db:
            row = db.execute("SELECT kind,text FROM deliveries").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "quiet")
        self.assertEqual(wiring.used("digest"), 1)

    def test_no_perception_no_outreach_negative_control(self) -> None:
        wiring = self.wiring()
        wiring.think()
        wiring.contact()
        with sqlite3.connect(self.root / "outreach.db") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone()[0], 0)

    def test_real_launcher_offline_http_keeps_internal_json_off_public_timeline(self) -> None:
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        import chat_launcher as launcher
        from daemon_wiring import StableModel

        calls: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                calls.append(self.rfile.read(int(self.headers["Content-Length"])).decode())
                response = json.dumps(
                    {
                        "id": "synthetic-http",
                        "object": "chat.completion",
                        "created": 1,
                        "model": "fake-test-model",
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {
                                    "role": "assistant",
                                    "content": json.dumps({"synthetic": True}),
                                },
                            }
                        ],
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        route = {
            "model": "fake-test-model",
            "provider": "custom",
            "base_url": f"http://127.0.0.1:{server.server_port}/v1",
            "api_mode": "chat_completions",
            "context_length": 256000,
            "reasoning_effort": "low",
        }
        root = launcher.prepare_root(self.root)
        timeline = launcher.timeline_identity(root)
        model = StableModel(
            root, route, "FAKE-DAEMON-NONSECRET", timeline, test_port=server.server_port
        )
        from context_limits import INNER_CONTEXT_BYTE_LIMIT

        prompts = [
            json.dumps(
                {
                    "outreach_intent": {"reason": "synthetic event"},
                    "instructions": "FAKE outward system instruction",
                }
            ),
            json.dumps({"synthetic": "internal"}),
            "x" * INNER_CONTEXT_BYTE_LIMIT,
            "界" * (INNER_CONTEXT_BYTE_LIMIT // 3) + "x" * (INNER_CONTEXT_BYTE_LIMIT % 3),
            "\0" * INNER_CONTEXT_BYTE_LIMIT,
        ]
        for prompt in prompts:
            with self.subTest(prompt_bytes=len(prompt.encode("utf-8")), first=repr(prompt[:1])):
                result = model(prompt)
                self.assertEqual(result["text"], json.dumps({"synthetic": True}))
                self.assertEqual(result["session_id"], timeline)
        self.assertEqual(len(calls), len(prompts))
        self.assertEqual(
            json.loads(calls[0])["messages"][0],
            {"role": "system", "content": "FAKE outward system instruction"},
        )
        from inner_voice import SYSTEM_PROMPT

        self.assertEqual(
            json.loads(calls[1])["messages"][0], {"role": "system", "content": SYSTEM_PROMPT}
        )
        self.assertEqual(launcher.read_timeline(root), [])
        # senses-waste low: prompt_senses() only produces a record when the
        # prompt parses as JSON. That claim was never exercised through the real
        # launcher, so drive an actual inner round end to end and read the trace
        # the launcher wrote for it.
        daemon_prompt = json.dumps(
            {
                "instructions": "inner",
                "daemon_pending_senses": [
                    {
                        "id": "evt-health",
                        "source": "digest:health",
                        "kind": "health_anomaly",
                        "payload": {"synthetic": "SENSITIVE-PERCEPTION-TEXT"},
                    }
                ],
            }
        )
        self.assertEqual(model(daemon_prompt)["text"], json.dumps({"synthetic": True}))
        trace_path = root / "turn-traces" / "current.jsonl"
        self.assertTrue(trace_path.exists(), "the real launcher must write a turn trace")
        traced = [
            json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines() if line
        ]
        with_senses = [row for row in traced if row.get("senses")]
        self.assertEqual(len(with_senses), 1)
        self.assertEqual(with_senses[0]["senses"]["count"], 1)
        self.assertEqual(with_senses[0]["senses"]["by_kind"], {"digest:health": 1})
        self.assertNotIn(
            "SENSITIVE-PERCEPTION-TEXT", json.dumps(with_senses[0], ensure_ascii=False)
        )
        with sqlite3.connect(root / "engine-home/state.db") as db:
            sessions = db.execute("SELECT id FROM sessions").fetchall()
        self.assertEqual(sessions, [(timeline,)])

    def test_delivery_visible_once_in_public_timeline(self) -> None:
        import chat_launcher as launcher

        wiring = self.wiring()
        wiring.poll()
        wiring.think()
        wiring.contact()
        wiring.dispatch()
        wiring.dispatch()
        timeline = launcher.read_timeline(self.root)
        self.assertEqual(len(timeline), 1)
        self.assertEqual(timeline[0]["role"], "assistant")
        self.assertTrue(timeline[0]["content"].startswith("synthetic:"))
        self.wiring().dispatch()
        self.assertEqual(len(launcher.read_timeline(self.root)), 1)

    def test_stage_deadline_bypasses_module_exception_fallback(self) -> None:
        import time

        from jarvis_daemon import Daemon

        wiring = self.wiring()
        daemon = Daemon(wiring, clock=lambda: self.now)
        fallback: list[bool] = []

        def stalled() -> None:
            try:
                time.sleep(1)
            except Exception:
                fallback.append(True)
                time.sleep(1)

        started = time.monotonic()
        daemon.stage("synthetic-stall", stalled, 0.03)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(fallback, [])

    def test_sensor_cursor_crash_recovers_without_duplicate_ingestion(self) -> None:
        from unittest.mock import patch

        import daemon_wiring

        wiring = self.wiring()
        real_replace = daemon_wiring.os.replace

        def interrupted(source: Path, target: Path) -> None:
            if target.name == "senses_cursor.db":
                raise OSError("synthetic cursor publication crash")
            real_replace(source, target)

        with patch.object(daemon_wiring.os, "replace", side_effect=interrupted):
            with self.assertRaises(OSError):
                wiring.poll()
        restarted = self.wiring()
        self.assertEqual(restarted.poll(), 1)
        self.assertEqual(restarted.poll(), 0)

    def test_default_raw_ingress_crash_recovers_receipt_and_deduplicates(self) -> None:
        from unittest.mock import patch

        import daemon_wiring

        wiring = self.wiring()
        real_replace = daemon_wiring.os.replace

        def interrupted(source: Path, target: Path) -> None:
            if target.name == "senses_cursor.db":
                raise OSError("synthetic default-path cursor publication crash")
            real_replace(source, target)

        # Default mode durably acknowledges raw inbox events but deliberately
        # does not create mind events for them.
        with patch("daemon_wiring.SENSES_RAW_TO_MIND", False):
            self.assertFalse(daemon_wiring.SENSES_RAW_TO_MIND)
            with patch.object(daemon_wiring.os, "replace", side_effect=interrupted):
                with self.assertRaises(OSError):
                    wiring.poll()

            with wiring.connect() as db:
                pending = db.execute(
                    "SELECT id,payload,delivered FROM inbox WHERE id NOT LIKE 'socket:%'"
                ).fetchall()
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0][2], 0)

            restarted = self.wiring()
            self.assertEqual(restarted.poll(), 0)
            self.assertEqual(restarted.poll(), 0)
            with restarted.connect() as db:
                receipts = db.execute(
                    "SELECT id,payload,delivered FROM inbox WHERE id NOT LIKE 'socket:%'"
                ).fetchall()
            self.assertEqual(len(receipts), 1)
            self.assertEqual(receipts[0][0], pending[0][0])
            self.assertEqual(receipts[0][2], 1)
            event_ids = [
                row["payload"]["data"].get("daemon_event_id")
                for row in restarted.mind.store.entries("event")
            ]
            self.assertNotIn(receipts[0][0], event_ids)

    def test_daemon_wires_interrupt_event_into_mind_for_soft_preemption(self) -> None:
        """BRAIN-008 plumbing: Daemon.__init__ injects the same Event it treats
        as urgent ingress into InnerLoop.interrupt_event (via Wiring.mind), so
        inner_runtime.step() can see it without daemon_wiring.py changing."""
        from jarvis_daemon import Daemon

        wiring = self.wiring()
        daemon = Daemon(wiring, clock=lambda: self.now)
        self.assertIs(wiring.mind.interrupt_event, wiring.interrupt_event)
        self.assertIs(wiring.mind.interrupt_event, daemon.interrupt_event)

    def test_thought_delay_failure_falls_back_and_backs_off_repeat_logging(self) -> None:
        """BRAIN-002: thought_delay() reaches budget_status()/reconcile_model_
        calls() (file + sqlite IO) outside stage() protection (jarvis_daemon.py
        tick(), the `self.next_due["think"] = ... + thought_delay(...)` lines).
        A locked daemon.db must fall back to the plain cadence constant, not
        propagate and kill the process; repeat failures at the same instant
        must log once, not flood (BRAIN-015: unthrottled, 4 lines/second)."""
        import sqlite3

        from jarvis_daemon import IDLE_SECONDS, Daemon

        wiring = self.wiring()

        def boom() -> dict[str, object]:
            raise sqlite3.OperationalError("database is locked")

        wiring.budget_status = boom  # type: ignore[method-assign]
        daemon = Daemon(wiring, clock=lambda: self.now, wall_clock=lambda: self.now)
        self.assertEqual(daemon._thought_delay(True), IDLE_SECONDS)
        self.assertEqual(daemon._thought_delay(False), IDLE_SECONDS)
        with wiring.connect() as db:
            rows = db.execute(
                "SELECT fields FROM log WHERE event='thought_delay_error' ORDER BY rowid"
            ).fetchall()
        self.assertEqual(len(rows), 1)
        fields = json.loads(rows[0][0])
        self.assertEqual(fields["error_type"], "OperationalError")
        # Type only: the exception message/credentials never reach the ledger.
        self.assertEqual(set(fields), {"error_type", "consecutive"})

    def test_tick_survives_a_persistent_internal_fault_across_many_rounds(self) -> None:
        """BRAIN-002: the scheduler never dies from a single step's exception;
        only the documented stop signals (SIGTERM/SIGINT -> StopRequested) may
        end run(). Here budget_status() is broken for every tick, every stage
        that touches it degrades gracefully, and tick() itself never raises."""
        import sqlite3

        from jarvis_daemon import Daemon

        wiring = self.wiring()
        wiring.adapters = []

        def boom() -> dict[str, object]:
            raise sqlite3.OperationalError("database is locked")

        wiring.budget_status = boom  # type: ignore[method-assign]
        daemon = Daemon(wiring, clock=lambda: self.now, wall_clock=lambda: self.now)
        for _ in range(5):
            daemon.tick()
            self.now += 1
        self.assertEqual(daemon.ticks, 5)

    def test_heartbeat_failure_does_not_raise_and_backs_off_repeat_logging(self) -> None:
        """BRAIN-002: heartbeat() itself (cognition_health() + file write) must
        never be a reason the loop dies; BRAIN-015: repeat failures at the same
        wall-clock instant must not each get their own log line."""
        from jarvis_daemon import Daemon

        wiring = self.wiring()

        def boom() -> dict[str, object]:
            raise OSError("synthetic disk failure")

        wiring.cognition_health = boom  # type: ignore[method-assign]
        daemon = Daemon(wiring, clock=lambda: self.now, wall_clock=lambda: self.now)
        daemon.heartbeat("idle", force=True)
        daemon.heartbeat("idle", force=True)
        with wiring.connect() as db:
            count = db.execute("SELECT count(*) FROM log WHERE event='heartbeat_error'").fetchone()[
                0
            ]
        self.assertEqual(count, 1)

    def test_heartbeat_writes_are_throttled_and_force_bypasses_it(self) -> None:
        """BRAIN-016: ticks run at 4Hz but nothing reads the heartbeat file at
        that resolution -- daemon_wiring.component()'s supervisor Health check
        is the actual safety basis, polling every 2s with a 2130s timeout (see
        the HEARTBEAT_MIN_INTERVAL_SECONDS comment: scripts/healthcheck.py's
        900s threshold is not a basis here, it reads a different, unwritten
        path). Collapsing writes to at most one per
        HEARTBEAT_MIN_INTERVAL_SECONDS cannot make the supervisor misjudge
        liveness. `force=True` (used for the terminal "stopped" heartbeat)
        always bypasses the throttle."""
        from jarvis_daemon import HEARTBEAT_MIN_INTERVAL_SECONDS, Daemon

        wiring = self.wiring()
        wall = [1_000_000.0]
        daemon = Daemon(wiring, clock=lambda: self.now, wall_clock=lambda: wall[0])
        daemon.heartbeat("thinking")
        first = (self.root / "daemon.heartbeat").read_text()
        wall[0] += HEARTBEAT_MIN_INTERVAL_SECONDS / 2
        daemon.heartbeat("idle")  # inside the throttle window: a no-op
        self.assertEqual((self.root / "daemon.heartbeat").read_text(), first)
        wall[0] += HEARTBEAT_MIN_INTERVAL_SECONDS
        daemon.heartbeat("idle")  # window elapsed: writes
        second = json.loads((self.root / "daemon.heartbeat").read_text())
        self.assertEqual(second["phase"], "idle")
        self.assertNotEqual(json.dumps(second), first)
        daemon.heartbeat("forced", force=True)  # bypasses the throttle outright
        third = json.loads((self.root / "daemon.heartbeat").read_text())
        self.assertEqual(third["phase"], "forced")

    def test_persistent_non_think_failure_flips_heartbeat_degraded_via_failing_stages(
        self,
    ) -> None:
        """MAJOR (independent review): heartbeat `status` previously came only
        from cognition_health(), which only ever observes think()'s own
        cognitive_rounds ledger. A persistent failure in any other stage
        (contact here; the same _note_failure path also covers tasks/dispatch/
        background/tick) was therefore invisible on the heartbeat -- "alive
        but some function is permanently broken" never showed up anywhere
        something could alert on. Both gating conditions (consecutive count
        AND elapsed wall time) must hold before a key is reported: neither
        alone is enough to call a fault "persistent"."""
        from jarvis_daemon import (
            FAILING_STAGE_MIN_CONSECUTIVE,
            FAILING_STAGE_MIN_SECONDS,
            Daemon,
        )

        wiring = self.wiring()
        wall = [1_000_000.0]
        daemon = Daemon(wiring, clock=lambda: self.now, wall_clock=lambda: wall[0])

        def broken() -> None:
            raise OSError("synthetic contact failure")

        # Reach the consecutive-count threshold quickly (tick cadence), well
        # before FAILING_STAGE_MIN_SECONDS has elapsed: count alone must not
        # be enough to report it yet.
        for _ in range(FAILING_STAGE_MIN_CONSECUTIVE):
            daemon.stage("contact", broken, 1.0)
        daemon.heartbeat("idle", force=True)
        health = json.loads((self.root / "daemon.heartbeat").read_text())
        self.assertEqual(health["failing_stages"], {})
        self.assertEqual(health["status"], "healthy")

        # Elapsed time alone (no further stage() calls) now also clears the
        # threshold: the streak's `since` was set on its first failure above.
        wall[0] += FAILING_STAGE_MIN_SECONDS + 1
        daemon.heartbeat("idle", force=True)
        health = json.loads((self.root / "daemon.heartbeat").read_text())
        self.assertIn("stage:contact", health["failing_stages"])
        failing = health["failing_stages"]["stage:contact"]
        self.assertEqual(failing["consecutive"], FAILING_STAGE_MIN_CONSECUTIVE)
        self.assertEqual(failing["error_type"], "OSError")
        self.assertEqual(health["status"], "degraded")
        # Not via cognition_health: no model call or cognitive_rounds row was
        # ever written in this test, so that sub-status stays healthy -- this
        # is a genuinely new, independent signal, not a relabeling of the old
        # one. The MAJOR fix must never let failing_stages downgrade a status
        # cognition_health already reported as worse than "healthy" either,
        # but there is nothing worse to preserve here.
        self.assertEqual(health["cognition"]["status"], "healthy")

        # Recovery clears it immediately.
        daemon.stage("contact", lambda: None, 1.0)
        daemon.heartbeat("idle", force=True)
        health = json.loads((self.root / "daemon.heartbeat").read_text())
        self.assertEqual(health["failing_stages"], {})
        self.assertEqual(health["status"], "healthy")

    def test_failure_log_backoff_is_keyed_on_logged_count_not_raw_call_count(self) -> None:
        """MINOR (independent review): backing off by raw call count
        exponentiates once per call even when nothing is actually logged, so
        at the 4Hz tick cadence (TICK_SECONDS=0.25s) it reached the 60s cap
        within ~1.5s of wall time -- skipping the 2/4/8/16/32s rungs the
        ERROR_LOG_MAX_BACKOFF_SECONDS comment describes. Keyed on how many
        times this fault has actually been logged instead, the wall-clock gap
        between successive log lines is 1,2,4,8,...s as intended, regardless
        of how many non-logging calls land in between."""
        from jarvis_daemon import TICK_SECONDS, Daemon

        wiring = self.wiring()
        wall = [0.0]
        daemon = Daemon(wiring, clock=lambda: self.now, wall_clock=lambda: wall[0])

        def log_count() -> int:
            with wiring.connect() as db:
                return db.execute("SELECT count(*) FROM log WHERE event='x_error'").fetchone()[0]

        # 8 continuous seconds of failure at tick cadence (32 calls). Expected
        # log instants are the cumulative backoff gaps 1,2,4,8: t=0,1,3,7.
        before = 0
        logged_at: list[float] = []
        ticks = round(8 / TICK_SECONDS)
        for _ in range(ticks):
            daemon._note_failure("x", "x_error", OSError("synthetic"))
            after = log_count()
            if after > before:
                logged_at.append(round(wall[0], 2))
                before = after
            wall[0] += TICK_SECONDS
        self.assertEqual(logged_at, [0.0, 1.0, 3.0, 7.0])
        # `count` still reflects every call (used for `consecutive` in both
        # the log line and _failing_stages), independent of the log throttle.
        self.assertEqual(daemon._error_state["x"].count, ticks)


class PruneDaemonDbTests(unittest.TestCase):
    """BRAIN-015: prune_daemon_db removes rows older than keep_days from time-series tables."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="jarvis-acceptance-prune-", dir="/tmp")
        self.addCleanup(self.temporary.cleanup)
        # acceptance=True 的生产约定：数据根必须是 <BASE>/t/acceptance-*，且 <BASE>/t 私有。
        # 原来直接在临时目录下建 data/，validate_root 会抛
        # "Acceptance BASE requires an existing t directory"（整类用例全红）。
        acc_base = Path(self.temporary.name).resolve() / "acc"
        acc_t = acc_base / "t"
        acc_t.mkdir(parents=True, exist_ok=True)
        acc_t.chmod(0o700)
        previous = os.environ.get("JARVIS_ACCEPTANCE_BASE")
        os.environ["JARVIS_ACCEPTANCE_BASE"] = str(acc_base)
        self.addCleanup(
            lambda: (
                os.environ.pop("JARVIS_ACCEPTANCE_BASE", None)
                if previous is None
                else os.environ.__setitem__("JARVIS_ACCEPTANCE_BASE", previous)
            )
        )
        self.root = acc_t / "acceptance-daemon-2"
        self.root.mkdir(mode=0o700)
        self.now = datetime(2026, 10, 16, 23, 29, tzinfo=CST).timestamp()

    def wiring(self) -> Any:
        import daemon_wiring

        return daemon_wiring.Wiring.create(
            self.root, fixture=True, acceptance=True, clock=lambda: self.now
        )

    def test_old_log_rows_removed_new_rows_kept(self) -> None:
        wiring = self.wiring()
        old_ts = self.now - 35 * 86400.0  # 35 days ago — beyond keep_days=30
        new_ts = self.now - 5 * 86400.0  # 5 days ago — within window

        with wiring.connect() as db:
            db.execute(
                "INSERT INTO log(timestamp,event,fields) VALUES(?,?,?)",
                (old_ts, "old_event", "{}"),
            )
            db.execute(
                "INSERT INTO log(timestamp,event,fields) VALUES(?,?,?)",
                (new_ts, "new_event", "{}"),
            )

        wiring.prune_daemon_db(keep_days=30)

        with wiring.connect() as db:
            events = [row[0] for row in db.execute("SELECT event FROM log")]
        self.assertNotIn("old_event", events)
        self.assertIn("new_event", events)

    def test_prune_is_idempotent_and_does_not_raise(self) -> None:
        wiring = self.wiring()
        # Running prune on an empty DB must not raise.
        wiring.prune_daemon_db(keep_days=30)
        wiring.prune_daemon_db(keep_days=30)

    def test_old_budget_rows_removed_new_budget_rows_kept(self) -> None:
        wiring = self.wiring()
        old_ts = self.now - 40 * 86400.0
        new_ts = self.now - 2 * 86400.0
        with wiring.connect() as db:
            db.execute(
                "INSERT INTO budget(day,phase,state,call_identity,dispatched_at) VALUES(?,?,?,?,?)",
                ("2026-09-01", "thought", "completed", "old-ci", old_ts),
            )
            db.execute(
                "INSERT INTO budget(day,phase,state,call_identity,dispatched_at) VALUES(?,?,?,?,?)",
                ("2026-10-14", "thought", "completed", "new-ci", new_ts),
            )
        wiring.prune_daemon_db(keep_days=30)
        with wiring.connect() as db:
            identities = [row[0] for row in db.execute("SELECT call_identity FROM budget")]
        self.assertNotIn("old-ci", identities)
        self.assertIn("new-ci", identities)


class DeliveryRetryCapTests(unittest.TestCase):
    """BRAIN-020: publish_deliveries stops retrying after DELIVERY_MAX_RETRIES failures."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="jarvis-acceptance-retry-", dir="/tmp")
        self.addCleanup(self.temporary.cleanup)
        # acceptance=True 的生产约定：数据根必须是 <BASE>/t/acceptance-*，且 <BASE>/t 私有。
        # 原来直接在临时目录下建 data/，validate_root 会抛
        # "Acceptance BASE requires an existing t directory"（整类用例全红）。
        acc_base = Path(self.temporary.name).resolve() / "acc"
        acc_t = acc_base / "t"
        acc_t.mkdir(parents=True, exist_ok=True)
        acc_t.chmod(0o700)
        previous = os.environ.get("JARVIS_ACCEPTANCE_BASE")
        os.environ["JARVIS_ACCEPTANCE_BASE"] = str(acc_base)
        self.addCleanup(
            lambda: (
                os.environ.pop("JARVIS_ACCEPTANCE_BASE", None)
                if previous is None
                else os.environ.__setitem__("JARVIS_ACCEPTANCE_BASE", previous)
            )
        )
        self.root = acc_t / "acceptance-daemon-3"
        self.root.mkdir(mode=0o700)
        self.now = datetime(2026, 10, 16, 23, 29, tzinfo=CST).timestamp()

    def wiring(self) -> Any:
        import daemon_wiring

        return daemon_wiring.Wiring.create(
            self.root, fixture=True, acceptance=True, clock=lambda: self.now
        )

    def test_permanently_failed_delivery_is_skipped(self) -> None:
        """A delivery already at permanently_failed=1 must not be retried."""

        wiring = self.wiring()
        identity = 42
        # Seed delivery_retry as permanently_failed.
        with wiring.connect() as db:
            db.execute(
                "INSERT INTO delivery_retry(delivery_id,retries,permanently_failed) VALUES(?,5,1)",
                (identity,),
            )
        calls: list[int] = []

        # Patch outreach.db_path to return our identity, and subprocess to track calls.
        import unittest.mock as mock

        with mock.patch.object(wiring.outreach, "db_path", new=wiring.root / "outreach_stub.db"):
            import sqlite3 as _sqlite3

            conn = _sqlite3.connect(str(wiring.root / "outreach_stub.db"))
            conn.execute("CREATE TABLE deliveries(id INTEGER PRIMARY KEY)")
            conn.execute("INSERT INTO deliveries VALUES(?)", (identity,))
            conn.commit()
            conn.close()

            with mock.patch(
                "subprocess.run",
                side_effect=lambda *a, **kw: calls.append(1) or type("R", (), {"returncode": 0})(),
            ) as _:
                wiring.publish_deliveries()

        # subprocess.run must never be called for a permanently_failed delivery.
        self.assertEqual(calls, [])

    def test_retry_counter_increments_on_failure_and_caps_at_max(self) -> None:
        """After DELIVERY_MAX_RETRIES failures, delivery is marked permanently_failed."""
        import unittest.mock as mock

        import daemon_wiring

        max_retries = daemon_wiring.DELIVERY_MAX_RETRIES
        wiring = self.wiring()
        identity = 7

        # Seed outreach stub DB.
        import sqlite3 as _sqlite3

        outreach_path = wiring.root / "outreach_stub.db"
        conn = _sqlite3.connect(str(outreach_path))
        conn.execute("CREATE TABLE deliveries(id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO deliveries VALUES(?)", (identity,))
        conn.commit()
        conn.close()

        class _FailResult:
            returncode = 1
            stderr = b"synthetic failure"

        with mock.patch.object(wiring.outreach, "db_path", new=outreach_path):
            for _ in range(max_retries + 2):
                with mock.patch("subprocess.run", return_value=_FailResult()):
                    wiring.publish_deliveries()

        with wiring.connect() as db:
            row = db.execute(
                "SELECT retries, permanently_failed FROM delivery_retry WHERE delivery_id=?",
                (identity,),
            ).fetchone()

        self.assertIsNotNone(row)
        self.assertTrue(row[1], "delivery should be permanently_failed after max retries")
        self.assertGreaterEqual(row[0], max_retries)


if __name__ == "__main__":
    unittest.main()
