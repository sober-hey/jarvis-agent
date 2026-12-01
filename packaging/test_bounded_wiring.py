"""Bounded resident-history queries with real, disposable SQLite stores."""

from __future__ import annotations

import contextlib
import inspect
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import capabilities
from chat_launcher import prepare_root
from daemon_wiring import NEW_PUBLIC_USER_TURN_SQL, FixtureModel, Wiring, sense_rows
from inner_runtime import InnerLoop
from jarvis_daemon import CST


class BoundedWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        # 79578f7f: this history-query test explicitly exercises raw ingress.
        ingress = patch("daemon_wiring.SENSES_RAW_TO_MIND", True)
        ingress.start()
        self.addCleanup(ingress.stop)
        self.temp = tempfile.TemporaryDirectory(
            prefix="jarvis-acceptance-bounded-wiring-", dir="/tmp"
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / "data"
        self.root.mkdir(mode=0o700)
        self.now = datetime(2026, 10, 16, 12, tzinfo=CST).timestamp()
        # Unit-level history checks inject the fake directly. Wiring.create's
        # fixture gate remains acceptance-only; these roots obey caller TMPDIR.
        self.wiring = self.restart()

    def restart(self) -> Wiring:
        return Wiring(prepare_root(self.root), FixtureModel(), fixture=True, clock=lambda: self.now)

    def test_connection_context_closes_after_commit_and_rollback(self) -> None:
        with self.wiring.connect() as db:
            db.execute("INSERT INTO once_keys VALUES('committed')")
        with self.assertRaises(sqlite3.ProgrammingError):
            db.execute("SELECT 1")
        failed: sqlite3.Connection = db
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with self.wiring.connect() as failed:
                failed.execute("INSERT INTO once_keys VALUES('rolled-back')")
                raise RuntimeError("rollback")
        assert failed is not None
        with self.assertRaises(sqlite3.ProgrammingError):
            failed.execute("SELECT 1")
        with self.wiring.connect() as check:
            self.assertEqual(
                check.execute("SELECT key FROM once_keys").fetchall(), [("committed",)]
            )

    def test_resident_paths_do_not_materialize_history(self) -> None:
        store = self.wiring.mind.store
        original = store.entries

        def guarded(
            category: str | None = None, limit: int | None = None
        ) -> list[dict[str, object]]:
            caller = inspect.currentframe()
            assert caller is not None and caller.f_back is not None
            self.assertFalse(
                Path(caller.f_back.f_code.co_filename).name == "daemon_wiring.py" and limit is None,
                "daemon path requested unbounded history",
            )
            return original(category, limit)

        with patch.object(store, "entries", new=guarded):
            self.assertEqual(self.wiring.poll(), 1)
            self.wiring.mind.context()
            self.wiring.compact_pending()
            self.assertTrue(self.wiring.think())
            self.assertEqual(self.wiring.queue_accounting()["pending"], 0)
            self.assertTrue(self.wiring.completed_thought_calls())

    def test_sense_rows_survives_one_interrupt_and_records_the_retry(self) -> None:
        """Stage-level proof: an interrupted sense read retries instead of killing the round."""
        store = self.wiring.mind.store
        entry = store.append(
            "event", {"data": {"daemon_event_id": "evt-1", "kind": "time"}}, source="test"
        )
        real_connection = store.connection
        armed: list[int] = []

        class _OnceInterrupted:
            def __init__(self, conn: sqlite3.Connection) -> None:
                self._conn = conn
                self._tripped = False

            def execute(self, sql: str, params: object = ()) -> object:
                if "INDEXED BY" in sql and not self._tripped:
                    self._tripped = True
                    raise sqlite3.OperationalError("interrupted")
                return self._conn.execute(sql, params)

            def set_progress_handler(self, handler: object, instructions: int) -> None:
                armed.append(instructions)
                self._conn.set_progress_handler(handler, instructions)

        @contextlib.contextmanager
        def flaky() -> object:
            with real_connection() as db:
                yield _OnceInterrupted(db)

        store.connection = flaky  # type: ignore[method-assign]
        self.addCleanup(setattr, store, "connection", real_connection)

        rows = sense_rows(store, 5)

        self.assertEqual([row["id"] for row in rows], [entry["id"]])
        self.assertTrue(armed, "the retry must re-arm the SQL budget on the real connection")
        with self.wiring.connect() as db:
            events = [
                (row[0], json.loads(row[1]))
                for row in db.execute("SELECT event,fields FROM log ORDER BY seq")
            ]
        retries = [fields for event, fields in events if event == "sql_read_retry"]
        self.assertEqual(len(retries), 1, f"expected exactly one retry line, got {events}")
        self.assertEqual(retries[0]["point"], "sense_rows")
        self.assertEqual(retries[0]["cause"], "interrupted")
        self.assertFalse([event for event, _ in events if event == "sql_read_failed"])

    def test_sense_rows_reports_final_failure_instead_of_returning_empty(self) -> None:
        """Two failed attempts must surface as an error plus a final-failure ledger line."""
        store = self.wiring.mind.store
        store.append("event", {"data": {"daemon_event_id": "evt-2", "kind": "time"}}, source="test")
        real_connection = store.connection

        class _AlwaysInterrupted:
            def __init__(self, conn: sqlite3.Connection) -> None:
                self._conn = conn

            def execute(self, sql: str, params: object = ()) -> object:
                if "INDEXED BY" in sql:
                    raise sqlite3.OperationalError("interrupted")
                return self._conn.execute(sql, params)

            def set_progress_handler(self, handler: object, instructions: int) -> None:
                self._conn.set_progress_handler(handler, instructions)

        @contextlib.contextmanager
        def flaky() -> object:
            with real_connection() as db:
                yield _AlwaysInterrupted(db)

        store.connection = flaky  # type: ignore[method-assign]
        self.addCleanup(setattr, store, "connection", real_connection)

        with self.assertRaises(sqlite3.OperationalError):
            sense_rows(store, 5)
        with self.wiring.connect() as db:
            events = [
                (row[0], json.loads(row[1]))
                for row in db.execute("SELECT event,fields FROM log ORDER BY seq")
            ]
        self.assertEqual([event for event, _ in events], ["sql_read_retry", "sql_read_failed"])
        self.assertEqual(events[-1][1]["point"], "sense_rows")
        self.assertTrue(events[-1][1]["final"])

    def test_steady_think_does_not_run_full_completion_audit(self) -> None:
        self.wiring.poll()
        with patch.object(
            self.wiring, "completed_thought_calls", side_effect=AssertionError("full audit in tick")
        ):
            self.assertTrue(self.wiring.think())

    def test_late_partial_commit_is_repaired_after_checkpoint_and_restart(self) -> None:
        store = self.wiring.mind.store
        event = store.ingest("tool_result", {"daemon_event_id": "old"}, source="test")
        call = store.append(
            "model_call", {"context": {"daemon_pending_senses": [event]}}, source="test"
        )
        store.append(
            "model_response",
            {"call_id": call["id"], "text": json.dumps({"thoughts": [{}, {}]})},
            source="test",
        )
        store.append("thought", {"call_id": call["id"]}, source="test")
        self.wiring.reconcile_consumption()
        self.assertEqual(store.entries("daemon_sense_consumed"), [])
        store.append("thought", {"call_id": call["id"]}, source="test")
        restarted = self.restart()
        restarted.reconcile_consumption()
        receipts = store.entries("daemon_sense_consumed")
        self.assertEqual([r["payload"]["event_id"] for r in receipts], [event["id"]])

    def test_degraded_round_is_complete_when_all_retained_thoughts_are_stored(self) -> None:
        store = self.wiring.mind.store
        event = store.ingest("tool_result", {"daemon_event_id": "deg"}, source="test")
        call = store.append(
            "model_call", {"context": {"daemon_pending_senses": [event]}}, source="test"
        )
        store.append(
            "model_response",
            {"call_id": call["id"], "text": json.dumps({"thoughts": [{}, {}, {}]})},
            source="test",
        )
        store.append(
            "validation_degraded", {"call_id": call["id"], "dropped_count": 2}, source="test"
        )
        self.assertFalse(self.wiring.thought_call_complete(call["id"]))
        store.append("thought", {"call_id": call["id"]}, source="test")
        self.assertTrue(self.wiring.thought_call_complete(call["id"]))
        self.wiring.reconcile_consumption()
        receipts = store.entries("daemon_sense_consumed")
        self.assertEqual([r["payload"]["event_id"] for r in receipts], [event["id"]])

    def test_suppressed_thoughts_count_as_retained(self) -> None:
        store = self.wiring.mind.store
        call = store.append("model_call", {"context": {}}, source="test")
        store.append(
            "model_response",
            {"call_id": call["id"], "text": json.dumps({"thoughts": [{}, {}, {}, {}]})},
            source="test",
        )
        store.append("thought", {"call_id": call["id"]}, source="test")
        for _ in range(2):
            store.append("thought_suppressed", {"call_id": call["id"]}, source="test")
        self.assertFalse(self.wiring.thought_call_complete(call["id"]))
        store.append("thought_suppressed", {"call_id": call["id"]}, source="test")
        self.assertTrue(self.wiring.thought_call_complete(call["id"]))

    def test_fully_suppressed_round_is_complete(self) -> None:
        store = self.wiring.mind.store
        call = store.append("model_call", {"context": {}}, source="test")
        store.append(
            "model_response",
            {"call_id": call["id"], "text": json.dumps({"thoughts": [{}, {}]})},
            source="test",
        )
        for _ in range(2):
            store.append("thought_suppressed", {"call_id": call["id"]}, source="test")
        self.assertTrue(self.wiring.thought_call_complete(call["id"]))

    def test_fully_dropped_round_is_not_complete(self) -> None:
        store = self.wiring.mind.store
        call = store.append("model_call", {"context": {}}, source="test")
        store.append(
            "model_response",
            {"call_id": call["id"], "text": json.dumps({"thoughts": [{}, {}]})},
            source="test",
        )
        store.append(
            "validation_degraded", {"call_id": call["id"], "dropped_count": 2}, source="test"
        )
        self.assertFalse(self.wiring.thought_call_complete(call["id"]))

    def _kind_round(self, kinds: list[object]) -> str:
        """Drive a real step() whose thoughts all carry the given `kind` values."""
        doc = {
            "thoughts": [
                {"id": f"t{index}", "kind": kind, "text": "synthetic", "refs": []}
                for index, kind in enumerate(kinds, 1)
            ],
            "resolved_questions": [],
            "relevance": [],
            "scheduler_question": None,
            "belief_updates": [],
            "knowledge_gaps": [],
            "outreach_intents": [],
        }
        store = self.wiring.mind.store
        inner = InnerLoop(
            store,
            lambda _prompt: {"text": json.dumps(doc)},
            catalog=capabilities.fixture_catalog(),
        )
        self.assertTrue(inner.step())
        return store.entries("model_response")[0]["payload"]["call_id"]

    def test_idle_empty_refs_survive_validation_and_complete_persisted_round(self) -> None:
        call_id = self._kind_round(["idle"])
        store = self.wiring.mind.store
        thoughts = [row for row in store.entries("thought") if row["payload"].get("call_id") == call_id]
        self.assertEqual(len(thoughts), 1, "IDLE_EMPTY_REFS_MUST_BE_RETAINED")
        self.assertEqual(thoughts[0]["payload"]["kind"], "idle")
        self.assertEqual(thoughts[0]["refs"], [])
        self.assertTrue(self.wiring.thought_call_complete(call_id))

    def test_non_idle_empty_refs_are_dropped_and_all_dropped_round_is_incomplete(self) -> None:
        call_id = self._kind_round(["inference"])
        store = self.wiring.mind.store
        self.assertFalse(any(row["payload"].get("call_id") == call_id for row in store.entries("thought")),
                         "NON_IDLE_EMPTY_REFS_MUST_BE_DROPPED")
        degraded = [row["payload"] for row in store.entries("validation_degraded")
                    if row["payload"].get("call_id") == call_id]
        self.assertEqual(degraded[-1]["dropped_count"], 1)
        self.assertEqual(degraded[-1]["details"][0]["reason"], "missing_evidence")
        self.assertFalse(self.wiring.thought_call_complete(call_id))

    def test_fully_kind_dropped_round_records_dropped_count_and_stays_incomplete(self) -> None:
        # Every thought carries an unusable kind, so the round ends with zero
        # retained thoughts. The evidence_isolation row must still count them:
        # 2 written - 2 dropped == 0 expected, which is NOT a completion (the
        # `expected > 0` guard), and never a negative expectation.
        call_id = self._kind_round(["dance", []])
        store = self.wiring.mind.store
        self.assertEqual(store.entries("thought"), [])
        self.assertEqual(store.entries("thought_suppressed"), [])
        rows = [
            row["payload"]
            for row in store.entries("validation_degraded")
            if row["payload"].get("reason") == "evidence_isolation"
        ]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["dropped_count"], 2)
        self.assertEqual(rows[0]["call_id"], call_id)
        self.assertEqual(
            [item["reason"] for item in rows[0]["details"]], ["invalid_thought_kind"] * 2
        )
        self.assertFalse(self.wiring.thought_call_complete(call_id))

    def test_partially_kind_dropped_round_completes_on_retained_thought(self) -> None:
        # One unusable kind is dropped and counted; the retained thought is
        # stored, so completion accounting (2 - 1 == 1) still lands.
        call_id = self._kind_round(["dance", "idle"])
        store = self.wiring.mind.store
        self.assertEqual(len(store.entries("thought")), 1)
        rows = [
            row["payload"]
            for row in store.entries("validation_degraded")
            if row["payload"].get("reason") == "evidence_isolation"
        ]
        self.assertEqual([row["dropped_count"] for row in rows], [1])
        self.assertTrue(self.wiring.thought_call_complete(call_id))

    def test_accounting_preserves_orphan_duplicate_and_overlap_semantics(self) -> None:
        store = self.wiring.mind.store
        store.append("daemon_sense_consumed", {"event_id": "orphan"}, source="test")
        store.append("daemon_sense_consumed", {"event_id": "orphan"}, source="test")
        self.assertEqual(
            self.wiring.queue_accounting(),
            {
                "enqueued": 0,
                "consumed": 1,
                "merged": 0,
                "suspended": 0,
                "pending": 0,
                "residual": -1,
            },
        )
        store.append("daemon_sense_suspended", {"event_id": "orphan"}, source="test")
        with self.assertRaisesRegex(RuntimeError, "OverlappingSenseReceipts"):
            self.wiring.queue_accounting()

    def test_partial_merge_recovery_retries_before_advancing_checkpoint(self) -> None:
        store = self.wiring.mind.store
        events = [
            store.ingest("tool_result", {"daemon_event_id": str(n)}, source="test")
            for n in range(3)
        ]
        store.ingest(
            "tool_result",
            {"daemon_event_id": "summary:old", "merged_event_ids": [e["id"] for e in events]},
            source="test",
        )
        original = store.append
        count = 0

        def interrupted(
            category: str,
            payload: dict[str, object],
            *,
            source: str = "jarvis",
            refs: list[str] | None = None,
        ) -> dict[str, object]:
            nonlocal count
            if category == "daemon_sense_merged":
                count += 1
                if count == 2:
                    raise OSError("receipt crash")
            return original(category, payload, source=source, refs=refs)

        with patch.object(store, "append", new=interrupted):
            with self.assertRaisesRegex(OSError, "receipt crash"):
                self.wiring.reconcile_merges()
        restarted = self.restart()
        self.assertEqual(restarted.queue_accounting()["merged"], 3)
        restarted.reconcile_merges()
        self.assertEqual(len(store.entries("daemon_sense_merged")), 3)

    def test_reconcile_merges_skips_events_without_merge_data(self) -> None:
        """Internal round markers carry no "data" envelope; a fresh reconcile
        (merge checkpoint at 0) must not crash on them."""
        store = self.wiring.mind.store
        store.append("event", {"round": 7, "phase": "context", "note": "internal"}, source="test")
        store.append("event", {"data": {"merged_event_ids": []}}, source="test")
        self.wiring.reconcile_merges()
        self.assertEqual(len(store.entries("daemon_sense_merged")), 0)

    def test_context_tolerates_pending_events_without_data_envelope(self) -> None:
        """Internal round markers appear in the event ledger without a "data"
        envelope; building the daemon context must not crash on them."""
        store = self.wiring.mind.store
        store.append("event", {"round": 5, "phase": "context"}, source="test")
        context = self.wiring.mind.context()
        self.assertIsInstance(context["daemon_pending_senses"], list)
        self.assertTrue(all("payload" in e for e in context["events"]))

    def test_checkpoint_excludes_older_completed_work_from_later_ticks(self) -> None:
        self.wiring.poll()
        self.assertTrue(self.wiring.think())
        with patch.object(
            self.wiring, "thought_call_complete", side_effect=AssertionError("old call revisited")
        ):
            self.wiring.reconcile_consumption()
            self.wiring.reconcile_merges()


if __name__ == "__main__":
    unittest.main()


class RawContextCaptureTests(unittest.TestCase):
    """Untrimmed-context capture is observation only and never fatal."""

    def test_capture_writes_private_copy_without_mutating_context(self):
        import stat

        from daemon_wiring import capture_raw_context

        with tempfile.TemporaryDirectory(prefix="jarvis-rawcap-", dir=Path.home()) as folder:
            root = Path(folder)
            root.chmod(0o700)
            context = {"as_of": "2026-10-20T00:00:00+00:00", "recalled": [{"id": "r1"}]}
            snapshot = json.dumps(context, sort_keys=True)
            capture_raw_context(root, context)
            self.assertEqual(json.dumps(context, sort_keys=True), snapshot)
            path = root / "raw-context-capture.jsonl"
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            record = json.loads(path.read_text().strip())
            self.assertEqual(record["context"], context)
            self.assertEqual(record["as_of"], context["as_of"])

    def test_capture_never_raises(self):
        from daemon_wiring import capture_raw_context

        capture_raw_context(Path("/nonexistent-root-for-rawcap"), {"as_of": None})


class OptionalMindServicesTests(unittest.TestCase):
    """2026-10-29: the resident mind must receive the K0/delegation seams."""

    def test_services_are_forwarded_when_available_and_absent_when_off(self) -> None:
        import daemon_wiring
        import delegation_lane
        import k0_tasks_runtime

        sentinel_k0, sentinel_lane = object(), object()
        with tempfile.TemporaryDirectory(prefix="jarvis-acceptance-services-", dir="/tmp") as directory:
            root = Path(directory).resolve() / "data"
            root.mkdir(mode=0o700)
            store = daemon_wiring.MindStore(prepare_root(root))
            with patch.object(
                k0_tasks_runtime.K0TaskService, "from_env", return_value=sentinel_k0
            ), patch.object(
                delegation_lane.DelegationService, "from_env", return_value=sentinel_lane
            ):
                services = daemon_wiring._optional_mind_services(store)
            self.assertIs(services["k0_service"], sentinel_k0)
            self.assertIs(services["delegation_service"], sentinel_lane)
            with patch.object(
                k0_tasks_runtime.K0TaskService, "from_env", return_value=None
            ), patch.object(
                delegation_lane.DelegationService, "from_env", side_effect=RuntimeError
            ):
                self.assertEqual(daemon_wiring._optional_mind_services(store), {})


class ActivityPendingTests(unittest.TestCase):
    """BRAIN-004: activity_pending() must stay O(1)/O(new) as the ledger grows."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(
            prefix="jarvis-acceptance-activity-pending-", dir="/tmp"
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / "data"
        self.root.mkdir(mode=0o700)
        self.now = datetime(2026, 10, 16, 12, tzinfo=CST).timestamp()
        self.wiring = Wiring(
            prepare_root(self.root), FixtureModel(), fixture=True, clock=lambda: self.now
        )

    def insert_message(self, message_id: int, session_id: str, role: str, content: str) -> None:
        database = self.wiring.root / "engine-home/state.db"
        with sqlite3.connect(database) as db:
            db.executescript(
                "CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, "
                "session_id TEXT, role TEXT, content TEXT, timestamp REAL)"
            )
            db.execute(
                "INSERT INTO messages VALUES(?,?,?,?,?)",
                (message_id, session_id, role, content, self.now),
            )

    def old_reference_pending(self, last_signature: list[str | None]) -> bool:
        """Reimplements the pre-BRAIN-004 activity_pending() formula so the
        new, lightweight implementation can be checked against it on the
        same ledger data (same Wiring instance, same calls interleaved)."""
        import hashlib

        import chat_launcher

        pending = bool(self.wiring.mind.context()["daemon_pending_senses"])
        rows = chat_launcher.read_timeline(self.wiring.root)
        latest = next((row for row in reversed(rows) if row.get("role") == "user"), None)
        signature = hashlib.sha256(json.dumps(latest, sort_keys=True).encode()).hexdigest()
        changed = bool(latest) and (last_signature[0] is None or last_signature[0] != signature)
        last_signature[0] = signature
        return pending or changed

    def test_matches_old_formula_across_timeline_and_sense_backlog_changes(self) -> None:
        last_signature: list[str | None] = [None]

        def compare() -> None:
            self.assertEqual(
                self.old_reference_pending(last_signature), self.wiring.activity_pending()
            )

        compare()  # no messages, no sense backlog yet
        self.insert_message(1, "web", "user", "你好")
        compare()  # a new public user turn wakes both old and new logic
        compare()  # nothing new: both report no change
        self.insert_message(2, "task-digest", "user", "内部任务")
        compare()  # a background task-/inner- session message must not count
        self.insert_message(3, "web", "user", "还在吗")
        compare()  # another real public turn
        self.wiring.mind.store.ingest("tool_result", {"daemon_event_id": "evt-1"}, source="test")
        compare()  # an unconsumed sense event also wakes both, independent of the timeline

    def test_an_unconsumed_sense_row_wakes_once_not_forever(self) -> None:
        # 2026-10-29: undeliverable digest rows stayed pending and pinned the
        # scheduler at the 15 s active cadence all day.
        store = self.wiring.mind.store
        self.assertFalse(self.wiring.activity_pending())
        store.ingest("tool_result", {"daemon_event_id": "evt-1"}, source="test")
        self.assertTrue(self.wiring.activity_pending())
        self.assertFalse(self.wiring.activity_pending())
        self.assertFalse(self.wiring.activity_pending())
        store.ingest("tool_result", {"daemon_event_id": "evt-2"}, source="test")
        self.assertTrue(self.wiring.activity_pending())
        self.assertFalse(self.wiring.activity_pending())

    def test_does_not_append_to_the_ledger_or_scan_the_full_timeline(self) -> None:
        store = self.wiring.mind.store
        for number in range(500):
            role = "user" if number % 2 == 0 else "assistant"
            self.insert_message(number + 1, "web", role, f"消息 {number}")
        before = store.count("recall")
        for _ in range(20):
            self.wiring.activity_pending()
        # BRAIN-004: activity_pending() must never append a `recall` row by
        # itself; that was the old context()-driven audit write (~5760/day).
        self.assertEqual(store.count("recall"), before)

    def test_lightweight_timeline_query_does_not_sort_the_whole_table(self) -> None:
        for number in range(50):
            self.insert_message(number + 1, "web", "user", f"消息 {number}")
        database = self.wiring.root / "engine-home/state.db"
        with sqlite3.connect(database) as db:
            plan = [
                row[3]
                for row in db.execute("EXPLAIN QUERY PLAN " + NEW_PUBLIC_USER_TURN_SQL, (0,))
            ]
        # `id` is the rowid (INTEGER PRIMARY KEY); scanning it in its own
        # order must not require materializing/sorting the whole table.
        self.assertFalse(any("TEMP B-TREE" in row for row in plan), plan)

    def seed_activity_signature(self, value: str) -> None:
        with self.wiring.connect() as db:
            db.execute("INSERT OR REPLACE INTO activity VALUES(1,?)", (value,))

    def read_activity_signature(self) -> str | None:
        with self.wiring.connect() as db:
            row = db.execute("SELECT signature FROM activity WHERE singleton=1").fetchone()
        return row[0] if row else None

    def test_old_hash_format_cursor_falls_back_once_then_upgrades(self) -> None:
        # BRAIN-004 follow-up: a pre-upgrade row holds a sha256 hex digest,
        # not an "id:"-prefixed cursor. It must be treated as "no cursor"
        # (wakes once on whatever is newest) rather than crashing or being
        # misread as a message id.
        self.seed_activity_signature("ab12cd34" * 8)  # looks nothing like id:<n>
        self.insert_message(5, "web", "user", "你好")
        self.assertTrue(self.wiring._new_public_user_turn())
        self.assertEqual(self.read_activity_signature(), "id:5")
        # The cursor is now in the new format; no new rows means no wake.
        self.assertFalse(self.wiring._new_public_user_turn())

    def test_new_format_cursor_resumes_without_rewaking(self) -> None:
        self.insert_message(1, "web", "user", "你好")
        self.assertTrue(self.wiring._new_public_user_turn())
        self.assertEqual(self.read_activity_signature(), "id:1")
        self.assertFalse(self.wiring._new_public_user_turn())  # nothing new yet
        self.insert_message(2, "web", "user", "还在吗")
        self.assertTrue(self.wiring._new_public_user_turn())
        self.assertEqual(self.read_activity_signature(), "id:2")
        self.assertFalse(self.wiring._new_public_user_turn())


class SirMemoryContextTests(unittest.TestCase):
    """MEM-001 (independent-review batch K): off(default)/shadow/on mode gate
    for the daemon think context's Sir profile / knowledge-graph read."""

    setUp = BoundedWiringTests.setUp
    restart = BoundedWiringTests.restart

    def seed(self) -> tuple[dict, str]:
        fact = self.wiring.sir_profile.upsert(
            "preference", "fictional-tea", "睡前喝一杯枸杞茶", 0.95, "self_report", ["fixture-e1"]
        )
        node = self.wiring.knowledge_graph.add_node(
            "behavior_pattern", "habit", "fictional-walk", "晚饭后散步半小时", 0.7, "observed"
        )
        return fact, node

    def test_off_mode_performs_zero_reads_and_is_byte_identical(self) -> None:
        # off is the default: no JARVIS_SIR_MEMORY_MODE needed.
        self.seed()
        with patch("sir_profile.memory_query", return_value="晚饭后想去散步") as probe:
            context = self.wiring.mind.context()
        probe.assert_not_called()  # off is zero queries, not just no injection
        self.assertNotIn("sir_memory", context)
        self.assertNotIn("sir_memory", context["instructions"])
        # Byte-identical to a context that never carried the key at all:
        # dropping the (already absent) key changes nothing to serialize.
        before = json.dumps(context, ensure_ascii=False, sort_keys=True)
        context.pop("sir_memory", None)
        after = json.dumps(context, ensure_ascii=False, sort_keys=True)
        self.assertEqual(before, after)

    def test_shadow_mode_logs_metrics_without_injecting(self) -> None:
        self.seed()
        with (
            patch.dict(os.environ, {"JARVIS_SIR_MEMORY_MODE": "shadow"}),
            patch("sir_profile.memory_query", return_value="晚饭后想去散步"),
        ):
            context = self.wiring.mind.context()
        self.assertNotIn("sir_memory", context)
        self.assertNotIn("sir_memory", context["instructions"])
        shadow_entries = self.wiring.mind.store.entries("sir_memory_shadow")
        self.assertTrue(shadow_entries)
        metrics = shadow_entries[-1]["payload"]
        self.assertGreater(metrics["hit_count"], 0)
        self.assertGreater(metrics["byte_size"], 0)
        self.assertIn("profile", metrics["source_kinds"])

    def test_on_mode_injects_traceable_items_with_ids_within_budget(self) -> None:
        from context_limits import INNER_CONTEXT_BYTE_LIMIT, INNER_SIR_MEMORY_BYTE_BUDGET

        fact, node = self.seed()
        with (
            patch.dict(os.environ, {"JARVIS_SIR_MEMORY_MODE": "on"}),
            patch("sir_profile.memory_query", return_value="晚饭后想去散步"),
        ):
            context = self.wiring.mind.context()
        memory = context["sir_memory"]
        traces = [item["trace"] for item in memory]
        self.assertIn("sir_profile:" + fact["id"], traces)
        self.assertIn("kg:" + node, traces)
        self.assertIn("sir_memory", context["instructions"])
        # MEM-004: no field name a model might mistake for a citable evidence id.
        self.assertTrue(all("id" not in item and "origin" not in item for item in memory))
        self.assertLessEqual(
            len(json.dumps(memory, ensure_ascii=False).encode("utf-8")),
            INNER_SIR_MEMORY_BYTE_BUDGET,
        )
        self.assertLessEqual(
            len(json.dumps(context, ensure_ascii=False).encode("utf-8")) + 512,
            INNER_CONTEXT_BYTE_LIMIT,
        )

    def test_on_mode_corrupt_graph_and_profile_degrade_to_no_injection(self) -> None:
        self.wiring.sir_profile.upsert(
            "preference", "fictional-tea", "枸杞茶", 0.95, "self_report", []
        )
        self.wiring.knowledge_graph.path.write_bytes(b"corrupt" * 512)
        with (
            patch.dict(os.environ, {"JARVIS_SIR_MEMORY_MODE": "on"}),
            patch("sir_profile.memory_query", return_value="枸杞茶"),
            self.assertLogs("sir_profile", "WARNING"),
        ):
            context = self.wiring.mind.context()
        traces = [item["trace"] for item in context["sir_memory"]]
        self.assertTrue(traces and all(t.startswith("sir_profile:") for t in traces))
        self.wiring.sir_profile.path.write_bytes(b"corrupt" * 512)
        with (
            patch.dict(os.environ, {"JARVIS_SIR_MEMORY_MODE": "on"}),
            self.assertLogs("sir_profile", "WARNING"),
        ):
            context = self.wiring.mind.context()
        self.assertNotIn("sir_memory", context)
        self.assertIn("events", context)  # the round itself is unaffected

    def test_empty_profile_adds_nothing_even_in_on_mode(self) -> None:
        with patch.dict(os.environ, {"JARVIS_SIR_MEMORY_MODE": "on"}):
            context = self.wiring.mind.context()
        self.assertNotIn("sir_memory", context)
        self.assertNotIn("sir_memory", context["instructions"])
