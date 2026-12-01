"""Bounded read retry: only idempotent reads, re-arm on interrupt, back off on lock.

Incident 20261029: 391 ``OperationalError: interrupted`` / ``database is locked``
lines in one production day, each one unwinding a whole stage.  These tests pin
the three properties the fix must keep:

1. ``interrupted`` is retried only after the SQL budget is re-armed (the old
   progress handler keeps firing until it is replaced);
2. a second failure is an explicit error with a final-failure ledger line --
   never a silent empty list;
3. the write path is rejected before it touches the connection, so a
   partially-committed write can never be replayed.
"""

from __future__ import annotations

import contextlib
import sqlite3
import unittest
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import mock

import inner_loop
import sql_bounded

Record = dict[str, Any]


class _Cursor:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def fetchall(self) -> list[object]:
        return list(self._rows)

    def fetchone(self) -> object | None:
        return self._rows[0] if self._rows else None


class _FlakyConnection:
    """Raises the queued failures, then returns ``rows`` like a real read would."""

    def __init__(self, failures: list[BaseException], rows: list[object]) -> None:
        self.failures = list(failures)
        self.rows = rows
        self.calls: list[tuple[str, object]] = []
        self.armed: list[int | None] = []

    def execute(self, sql: str, params: object = ()) -> _Cursor:
        self.calls.append((sql, params))
        if self.failures:
            raise self.failures.pop(0)
        return _Cursor(self.rows)

    def set_progress_handler(self, handler: object, instructions: int) -> None:
        self.armed.append(instructions)


class BoundedReadRetryTests(unittest.TestCase):
    def test_interrupted_retry_rearms_budget_and_records_once(self) -> None:
        db = _FlakyConnection([sqlite3.OperationalError("interrupted")], [(1,), (2,)])
        events: list[tuple[str, dict[str, object]]] = []
        rows = sql_bounded.bounded_read(
            db,
            "SELECT seq FROM entries",
            point="unit.interrupted",
            record=lambda event, **fields: events.append((event, fields)),
            rearm=lambda: db.set_progress_handler(lambda: 0, 2000),
            sleep=lambda _seconds: self.fail("interrupted must not sleep"),
        )
        self.assertEqual(rows, [(1,), (2,)])
        self.assertEqual(len(db.calls), 2)
        self.assertEqual(len(db.armed), 1, "the budget must be re-armed before the retry")
        self.assertEqual([event for event, _ in events], ["sql_read_retry"])
        self.assertEqual(events[0][1]["cause"], "interrupted")
        self.assertEqual(events[0][1]["point"], "unit.interrupted")
        self.assertEqual(events[0][1]["attempt"], 1)

    def test_two_interruptions_fail_explicitly_and_record_final_failure(self) -> None:
        failure = sqlite3.OperationalError("interrupted")
        db = _FlakyConnection([failure, sqlite3.OperationalError("interrupted")], [])
        events: list[tuple[str, dict[str, object]]] = []
        with self.assertRaises(sqlite3.OperationalError):
            sql_bounded.bounded_read(
                db,
                "SELECT 1 FROM entries",
                point="unit.twice",
                record=lambda event, **fields: events.append((event, fields)),
                rearm=lambda: db.set_progress_handler(lambda: 0, 2000),
                sleep=lambda _seconds: None,
            )
        self.assertEqual([event for event, _ in events], ["sql_read_retry", "sql_read_failed"])
        final = events[-1][1]
        self.assertTrue(final["final"])
        self.assertEqual(final["attempts"], 2)
        self.assertEqual(final["cause"], "interrupted")

    def test_interrupted_without_rearm_is_not_retried_and_says_so(self) -> None:
        """A retry under the exhausted budget is doomed: do not spend it."""
        db = _FlakyConnection([sqlite3.OperationalError("interrupted")], [(9,)])
        events: list[tuple[str, dict[str, object]]] = []
        with self.assertRaises(sqlite3.OperationalError):
            sql_bounded.bounded_read(
                db,
                "SELECT 1 FROM entries",
                point="unit.no_rearm",
                record=lambda event, **fields: events.append((event, fields)),
                sleep=lambda _seconds: self.fail("interrupted must not sleep"),
            )
        self.assertEqual(len(db.calls), 1, "no re-arm hook means no retry")
        self.assertEqual(len(db.armed), 0)
        self.assertEqual([event for event, _ in events], ["sql_read_failed"])
        final = events[0][1]
        self.assertTrue(final["final"])
        self.assertEqual(final["attempts"], 1)
        self.assertEqual(final["cause"], "interrupted")
        self.assertEqual(final["rearm"], "missing")
        self.assertFalse(final["retried"])

    def test_interrupted_lines_carry_the_budget_they_burned(self) -> None:
        """point + attempt + spent budget + retried: one line, no guessing."""
        db = _FlakyConnection(
            [
                sqlite3.OperationalError("interrupted"),
                sqlite3.OperationalError("interrupted"),
            ],
            [],
        )
        events: list[tuple[str, dict[str, object]]] = []
        with self.assertRaises(sqlite3.OperationalError):
            sql_bounded.bounded_read(
                db,
                "SELECT 1 FROM entries",
                point="unit.budget",
                record=lambda event, **fields: events.append((event, fields)),
                rearm=lambda: db.set_progress_handler(lambda: 0, 2000),
                sleep=lambda _seconds: None,
            )
        retry, final = events[0][1], events[1][1]
        self.assertEqual(events[0][0], "sql_read_retry")
        self.assertTrue(retry["retried"])
        self.assertIsInstance(retry["elapsed_ms"], float)
        self.assertGreaterEqual(retry["elapsed_ms"], 0.0)
        self.assertEqual(final["rearm"], "ok")
        self.assertFalse(final["retried"])
        self.assertGreaterEqual(
            final["total_elapsed_ms"], final["elapsed_ms"],
            "the total must cover at least the last attempt",
        )

    def test_locked_backs_off_instead_of_rearming(self) -> None:
        db = _FlakyConnection([sqlite3.OperationalError("database is locked")], [(7,)])
        slept: list[float] = []
        events: list[tuple[str, dict[str, object]]] = []
        rows = sql_bounded.bounded_read(
            db,
            "SELECT 1",
            point="unit.locked",
            record=lambda event, **fields: events.append((event, fields)),
            rearm=lambda: self.fail("locked must not touch the SQL budget"),
            sleep=slept.append,
        )
        self.assertEqual(rows, [(7,)])
        self.assertEqual(slept, [0.2])
        self.assertEqual(events[0][1]["cause"], "locked")

    def test_locked_twice_uses_second_backoff_step(self) -> None:
        db = _FlakyConnection(
            [
                sqlite3.OperationalError("database is locked"),
                sqlite3.OperationalError("database is locked"),
            ],
            [(3,)],
        )
        slept: list[float] = []
        rows = sql_bounded.bounded_read(
            db,
            "SELECT 1",
            point="unit.locked_twice",
            attempts=3,
            record=lambda event, **fields: None,
            rearm=lambda: None,
            sleep=slept.append,
        )
        self.assertEqual(rows, [(3,)])
        self.assertEqual(slept, [0.2, 0.5])

    def test_write_statements_are_rejected_before_execution(self) -> None:
        for sql in (
            "INSERT INTO entries(id) VALUES(1)",
            "UPDATE entries SET category='x'",
            "DELETE FROM entries",
            "  -- comment\n DELETE FROM entries",
        ):
            db = _FlakyConnection([], [])
            with self.assertRaises(sql_bounded.ReadNotIdempotent):
                sql_bounded.bounded_read(db, sql, point="unit.write")
            self.assertEqual(db.calls, [], "a write must never reach the connection")

    def test_unrelated_operational_error_is_not_retried(self) -> None:
        db = _FlakyConnection([sqlite3.OperationalError("no such table: nope")], [])
        events: list[tuple[str, dict[str, object]]] = []
        with self.assertRaises(sqlite3.OperationalError):
            sql_bounded.bounded_read(
                db,
                "SELECT * FROM nope",
                point="unit.broken",
                record=lambda event, **fields: events.append((event, fields)),
                rearm=lambda: None,
                sleep=lambda _seconds: None,
            )
        self.assertEqual(len(db.calls), 1)
        self.assertEqual(events, [])

    def test_final_failure_without_recorder_goes_to_stderr(self) -> None:
        import contextlib
        import io

        db = _FlakyConnection(
            [
                sqlite3.OperationalError("database is locked"),
                sqlite3.OperationalError("database is locked"),
            ],
            [],
        )
        buffer = io.StringIO()
        with contextlib.redirect_stderr(buffer), self.assertRaises(sqlite3.OperationalError):
            sql_bounded.bounded_read(
                db,
                "SELECT 1",
                point="unit.no_recorder",
                rearm=lambda: None,
                sleep=lambda _seconds: None,
            )
        self.assertIn("sql_read_failed", buffer.getvalue())
        self.assertIn("point=unit.no_recorder", buffer.getvalue())


class MindStoreBoundedReadTests(unittest.TestCase):
    """The store-level path the daemon actually uses."""

    def _root(self, temporary: str) -> Path:
        root = Path(temporary).resolve() / "data"
        root.mkdir(mode=0o700)
        return root

    def test_read_rearms_the_real_budget_after_interrupt(self) -> None:
        with TemporaryDirectory(dir="/tmp", prefix="jarvis-sql-bounded-") as tmp:
            store = inner_loop.MindStore(self._root(tmp))
            store.SQL_TIME_LIMIT_MS = 20000
            events: list[tuple[str, dict[str, object]]] = []
            store.recorder = lambda event, **fields: events.append((event, fields))
            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            calls: list[str] = []
            # Ordered evidence: the re-arm must sit *between* the failed attempt
            # and the retry, otherwise the retry runs under the dead deadline.
            timeline: list[str] = []
            real_execute = conn.execute

            def flaky(sql: str, params: object = ()) -> object:
                timeline.append("execute")
                calls.append(sql)
                if len(calls) == 1:
                    raise sqlite3.OperationalError("interrupted")
                return real_execute(sql, params)

            class _Wrap:
                row_factory = conn.row_factory

                def execute(self, sql: str, params: object = ()) -> object:
                    return flaky(sql, params)

                def set_progress_handler(self, handler: object, instructions: int) -> None:
                    timeline.append("arm")
                    conn.set_progress_handler(handler, instructions)

            rows = store.read(
                _Wrap(),  # type: ignore[arg-type]
                "SELECT 1 AS value",
                point="mind.test",
            )
            self.assertEqual([tuple(row) for row in rows], [(1,)])
            self.assertEqual(len(calls), 2)
            self.assertEqual(
                timeline,
                ["execute", "arm", "execute"],
                "interrupted must re-arm the SQL budget before the retry",
            )
            self.assertEqual([event for event, _ in events], ["sql_read_retry"])
            self.assertEqual(events[0][1]["point"], "mind.test")
            conn.close()

    def test_store_reads_report_through_the_store_recorder(self) -> None:
        with TemporaryDirectory(dir="/tmp", prefix="jarvis-sql-bounded-") as tmp:
            store = inner_loop.MindStore(self._root(tmp))
            store.append("event", {"kind": "time"}, source="test")
            events: list[tuple[str, dict[str, object]]] = []
            store.recorder = lambda event, **fields: events.append((event, fields))
            self.assertEqual(store.count("event"), 1)
            self.assertEqual(store.latest_seq(), 1)
            self.assertTrue(store.exists("event"))
            self.assertEqual(len(store.entries("event")), 1)
            self.assertEqual(events, [], "a clean read must not write retry noise")


class CallSiteBoundedReadTests(unittest.TestCase):
    """Call sites that used to die on one ``interrupted`` (stage-level incident).

    The ledger assertions are the point: a retry that is not counted is
    indistinguishable from a silent swallow, and the incident review needs
    "how many retries, how many final failures" out of the existing receipts.
    """

    def _store(self, temporary: str) -> inner_loop.MindStore:
        root = Path(temporary).resolve() / "data"
        root.mkdir(mode=0o700)
        store = inner_loop.MindStore(root)
        store.SQL_TIME_LIMIT_MS = 20000
        store.recorder = lambda event, **fields: self.events.append((event, fields))  # type: ignore[assignment]
        self.root = root
        return store

    def setUp(self) -> None:
        self.temp = TemporaryDirectory(dir="/tmp", prefix="jarvis-sql-callsite-")
        self.addCleanup(self.temp.cleanup)
        self.events: list[tuple[str, dict[str, object]]] = []

    @contextlib.contextmanager
    def _faulty(
        self, store: inner_loop.MindStore, marker: str, failures: list[BaseException]
    ) -> Iterator[None]:
        """Make ``marker`` SQL fail ``failures`` times inside store.connection."""
        real_connection = store.connection

        class _Wrapper:
            def __init__(self, conn: sqlite3.Connection) -> None:
                self._conn = conn

            def execute(self, sql: str, params: object = ()) -> object:
                if marker in sql and failures:
                    raise failures.pop(0)
                return self._conn.execute(sql, params)

            def __getattr__(self, name: str) -> object:
                return getattr(self._conn, name)

        @contextlib.contextmanager
        def connection(**kwargs: object) -> Iterator[object]:
            with real_connection(**kwargs) as conn:  # type: ignore[arg-type]
                yield _Wrapper(conn)

        with mock.patch.object(store, "connection", connection):
            yield

    def _one_pending(self, store: inner_loop.MindStore) -> list[Record]:
        import curiosity

        store.ingest("conversation", {"text": "紫晶传感器校准失败"}, source="sir")
        return [dict(row) for row in curiosity.Curiosity(store)._pending_events([])]

    def test_pending_events_retries_one_interrupt_and_keeps_its_rows(self) -> None:
        import curiosity

        store = self._store(self.temp.name)
        clean = [row["id"] for row in self._one_pending(store)]
        self.assertEqual(len(clean), 1, "fixture must produce exactly one pending row")

        self.events.clear()
        with self._faulty(
            store,
            "curiosity_pending_v1 p JOIN entries",
            [sqlite3.OperationalError("interrupted")],
        ):
            rows = [dict(row) for row in curiosity.Curiosity(store)._pending_events([])]
        self.assertEqual([row["id"] for row in rows], clean, "a retried page must not lose rows")
        self.assertEqual(
            [(event, fields.get("point")) for event, fields in self.events],
            [("sql_read_retry", "curiosity_pending")],
        )

    def test_pending_events_fails_loudly_when_the_retry_also_breaks(self) -> None:
        import curiosity

        store = self._store(self.temp.name)
        self._one_pending(store)
        self.events.clear()
        with self._faulty(
            store,
            "curiosity_pending_v1 p JOIN entries",
            [
                sqlite3.OperationalError("interrupted"),
                sqlite3.OperationalError("interrupted"),
            ],
        ):
            with self.assertRaises(sqlite3.OperationalError):
                list(curiosity.Curiosity(store)._pending_events([]))
        self.assertEqual(
            [event for event, _ in self.events],
            ["sql_read_retry", "sql_read_failed"],
        )
        final = self.events[-1][1]
        self.assertTrue(final["final"])
        self.assertEqual(final["attempts"], 2)
        self.assertEqual(final["point"], "curiosity_pending")

    def test_task_query_survives_one_interrupt(self) -> None:
        import curiosity
        import inner_loop_fts

        store = self._store(self.temp.name)
        self._one_pending(store)  # Curiosity() builds curiosity_question_latest_v1
        as_of = "2030-01-01T00:00:00+00:00"
        baseline = inner_loop_fts.task_query(store, as_of)
        self.events.clear()
        with self._faulty(
            store, "julianday(created_at)<=julianday(?)", [sqlite3.OperationalError("interrupted")]
        ):
            retried = inner_loop_fts.task_query(store, as_of)
        self.assertEqual(retried, baseline)
        self.assertIn("紫晶", retried)
        self.assertEqual(
            [event for event, _ in self.events], ["sql_read_retry"], "one retry, one ledger line"
        )

    def test_locked_read_at_a_call_site_backs_off_then_succeeds(self) -> None:
        import curiosity

        store = self._store(self.temp.name)
        clean = [row["id"] for row in self._one_pending(store)]
        self.events.clear()
        slept: list[float] = []
        real_sleep = sql_bounded.time.sleep
        sql_bounded.time.sleep = slept.append  # type: ignore[assignment]
        self.addCleanup(setattr, sql_bounded.time, "sleep", real_sleep)
        with self._faulty(
            store,
            "curiosity_pending_v1 p JOIN entries",
            [sqlite3.OperationalError("database is locked")],
        ):
            rows = list(curiosity.Curiosity(store)._pending_events([]))
        self.assertEqual([row["id"] for row in rows], clean)
        self.assertEqual(slept, [0.2], "locked must back off, not re-arm the budget")
        self.assertEqual(self.events[0][1]["cause"], "locked")


if __name__ == "__main__":
    unittest.main()
