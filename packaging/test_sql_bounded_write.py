"""daemon.db writes under lock contention: bounded retry, loud accounting, WAL.

Two layers are covered:

* ``sql_bounded_write.bounded_write`` against a scripted connection -- which
  errors are retried, which are not, and what lands in the ledger/journal;
* real disposable SQLite stores -- the journal-mode switch, and the incident's
  own shape (a reader holding a snapshot while a writer commits) in
  ``delete`` versus ``wal``.
"""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import daemon_wiring
import sql_bounded_write
from chat_launcher import prepare_root
from daemon_wiring import FixtureModel, Wiring

LOCKED = "database is locked"


class ScriptedDB:
    """Minimal connection: ``execute`` raises the scripted errors, in order."""

    def __init__(
        self,
        errors: list[BaseException] | None = None,
        *,
        commit_errors: list[BaseException] | None = None,
        in_transaction: bool = False,
    ) -> None:
        self.errors = list(errors or ())
        self.commit_errors = list(commit_errors or ())
        self.in_transaction = in_transaction
        self.executed: list[tuple[str, tuple[object, ...]]] = []
        self.commits = 0
        self.rollbacks = 0
        self.cursor = object()

    def execute(self, sql: str, params: tuple[object, ...] = ()):
        self.executed.append((sql, tuple(params)))
        if self.errors:
            # A statement that never started leaves the transaction untouched,
            # exactly as SQLite does when the lock is refused before writing.
            raise self.errors.pop(0)
        self.in_transaction = True
        return self.cursor

    def commit(self) -> None:
        self.commits += 1
        if self.commit_errors:
            raise self.commit_errors.pop(0)
        self.in_transaction = False

    def rollback(self) -> None:
        self.rollbacks += 1
        self.in_transaction = False


class Recorder:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def __call__(self, event: str, **fields: object) -> None:
        self.events.append((event, fields))

    def named(self, event: str) -> list[dict[str, object]]:
        return [fields for name, fields in self.events if name == event]

    def names(self) -> list[str]:
        return [name for name, _ in self.events]


class FakeConnectionWriteTests(unittest.TestCase):
    def test_one_lock_is_retried_then_succeeds_with_one_retry_line(self) -> None:
        db = ScriptedDB([sqlite3.OperationalError(LOCKED)])
        record = Recorder()
        sleeps: list[float] = []
        cursor = sql_bounded_write.bounded_write(
            db,
            "INSERT INTO log(event) VALUES(?)",
            ("stage",),
            point="daemon.log",
            record=record,
            sleep=sleeps.append,
        )
        self.assertIs(cursor, db.cursor)
        self.assertEqual(len(db.executed), 2)
        self.assertEqual(record.names(), ["sql_write_retry"])
        retry = record.named("sql_write_retry")[0]
        self.assertEqual(retry["point"], "daemon.log")
        self.assertEqual(retry["attempt"], 1)
        self.assertEqual(retry["cause"], "locked")
        self.assertEqual(sleeps, [0.2])

    def test_two_locks_fail_loudly_and_journal_a_final_line(self) -> None:
        db = ScriptedDB([sqlite3.OperationalError(LOCKED), sqlite3.OperationalError(LOCKED)])
        record = Recorder()
        journal = io.StringIO()
        with contextlib.redirect_stderr(journal), self.assertRaises(sqlite3.OperationalError) as ctx:
            sql_bounded_write.bounded_write(
                db,
                "INSERT INTO once_keys VALUES(?)",
                ("k",),
                point="daemon.once_keys",
                record=record,
                sleep=lambda _: None,
            )
        self.assertIn(LOCKED, str(ctx.exception))
        self.assertEqual(len(db.executed), 2)
        self.assertEqual(record.names(), ["sql_write_retry", "sql_write_failed"])
        final = record.named("sql_write_failed")[0]
        self.assertIs(final["final"], True)
        self.assertEqual(final["attempt"], 2)
        self.assertEqual(final["attempts"], 2)
        self.assertEqual(final["cause"], "locked")
        # The failure is countable even if every ledger write in the storm failed.
        self.assertIn("sql_write_failed", journal.getvalue())
        self.assertIn("final=True", journal.getvalue())
        self.assertIn("point=daemon.once_keys", journal.getvalue())
        self.assertIn("bounded_write point=daemon.once_keys attempt=2 attempts=2", str(ctx.exception.__notes__))

    def test_interrupted_is_never_retried_and_raises_unchanged(self) -> None:
        original = sqlite3.OperationalError("interrupted")
        db = ScriptedDB([original])
        record = Recorder()
        sleeps: list[float] = []
        with self.assertRaises(sqlite3.OperationalError) as ctx:
            sql_bounded_write.bounded_write(
                db,
                "UPDATE jobs SET state='done' WHERE key='k'",
                point="jobs.update",
                record=record,
                sleep=sleeps.append,
            )
        self.assertIs(ctx.exception, original)
        self.assertEqual(len(db.executed), 1)
        self.assertEqual(sleeps, [])
        self.assertEqual(record.names(), ["sql_write_failed"])
        self.assertEqual(record.named("sql_write_failed")[0]["cause"], "interrupted")

    def test_other_operational_error_is_not_retried(self) -> None:
        original = sqlite3.OperationalError("no such table: log")
        db = ScriptedDB([original])
        record = Recorder()
        with self.assertRaises(sqlite3.OperationalError) as ctx:
            sql_bounded_write.bounded_write(
                db, "INSERT INTO log(event) VALUES('x')", point="daemon.log", record=record,
                sleep=lambda _: None,
            )
        self.assertIs(ctx.exception, original)
        self.assertEqual(len(db.executed), 1)
        self.assertEqual(record.named("sql_write_failed")[0]["cause"], "operational")

    def test_attempts_one_never_retries(self) -> None:
        db = ScriptedDB([sqlite3.OperationalError(LOCKED)])
        record = Recorder()
        with self.assertRaises(sqlite3.OperationalError):
            sql_bounded_write.bounded_write(
                db, "INSERT INTO log(event) VALUES('x')", point="daemon.log",
                attempts=1, record=record, sleep=lambda _: None,
            )
        self.assertEqual(len(db.executed), 1)
        self.assertEqual(record.names(), ["sql_write_failed"])

    def test_non_write_statement_is_refused_before_touching_the_connection(self) -> None:
        db = ScriptedDB()
        for sql in ("SELECT * FROM log", "PRAGMA journal_mode", "WITH x AS (SELECT 1) SELECT * FROM x"):
            with self.subTest(sql=sql), self.assertRaises(sql_bounded_write.WriteNotBounded):
                sql_bounded_write.bounded_write(db, sql, point="probe")
        self.assertEqual(db.executed, [])

    def test_locked_commit_rolls_back_and_replays_the_statement(self) -> None:
        db = ScriptedDB(commit_errors=[sqlite3.OperationalError(LOCKED)])
        record = Recorder()
        cursor = sql_bounded_write.bounded_write(
            db, "INSERT INTO log(event) VALUES('x')", point="daemon.log",
            commit=True, record=record, sleep=lambda _: None,
        )
        self.assertIs(cursor, db.cursor)
        self.assertEqual(db.rollbacks, 1)
        self.assertEqual(db.commits, 2)
        self.assertEqual(len(db.executed), 2)
        self.assertEqual(record.names(), ["sql_write_retry"])

    def test_accounting_inside_an_open_transaction_goes_to_the_journal(self) -> None:
        # A nested ledger write would queue behind the caller's own write lock.
        db = ScriptedDB([sqlite3.OperationalError(LOCKED), sqlite3.OperationalError(LOCKED)],
                        in_transaction=True)
        record = Recorder()
        journal = io.StringIO()
        with contextlib.redirect_stderr(journal), self.assertRaises(sqlite3.OperationalError):
            sql_bounded_write.bounded_write(
                db, "INSERT INTO once_keys VALUES('k')", point="daemon.once_keys",
                record=record, sleep=lambda _: None,
            )
        self.assertEqual(record.names(), [])
        text = journal.getvalue()
        self.assertIn("sql_write_retry", text)
        self.assertIn("sql_write_failed", text)


@contextlib.contextmanager
def opened(path: Path) -> Iterator[sqlite3.Connection]:
    """Read/inspect a store and always release the handle."""
    db = sqlite3.connect(path)
    try:
        yield db
    finally:
        db.close()


class RealStoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="jarvis-sql-write-")
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "daemon.db"

    def build(self, mode: str) -> Path:
        db = sqlite3.connect(self.path)
        db.execute(f"PRAGMA journal_mode={mode}")
        db.execute("CREATE TABLE t(x INTEGER)")
        db.commit()
        db.close()
        return self.path


class JournalModeTests(RealStoreCase):
    def test_enable_wal_switches_and_is_idempotent(self) -> None:
        self.build("delete")
        self.assertEqual(sql_bounded_write.journal_mode(self.path), "delete")
        journal = io.StringIO()
        with contextlib.redirect_stderr(journal):
            self.assertEqual(sql_bounded_write.enable_wal(self.path), "wal")
            self.assertEqual(sql_bounded_write.journal_mode(self.path), "wal")
            # Second call: already WAL, no new transition line, still returns wal.
            before = journal.getvalue()
            self.assertEqual(sql_bounded_write.enable_wal(self.path), "wal")
            self.assertEqual(journal.getvalue(), before)
            self.assertEqual(sql_bounded_write.journal_mode(self.path), "wal")
        self.assertEqual(journal.getvalue().count("daemon_db_journal_mode"), 1)
        self.assertIn("mode=wal previous=delete", journal.getvalue())
        # The mode is a property of the file: new connections inherit it.
        with opened(self.path) as fresh:
            self.assertEqual(str(fresh.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "wal")

    def test_enable_wal_survives_an_unusable_path_without_raising(self) -> None:
        missing = Path(self.temp.name) / "no-such-dir" / "daemon.db"
        record = Recorder()
        self.assertEqual(sql_bounded_write.enable_wal(missing, record=record), "unknown")
        final = record.named("daemon_db_journal_mode")[0]
        self.assertIs(final["final"], True)
        self.assertEqual(final["mode"], "unknown")

    def test_delete_mode_writer_commit_fails_while_a_reader_holds_a_snapshot(self) -> None:
        self.build("delete")
        reader = sqlite3.connect(self.path, timeout=0)
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM t").fetchone()
        writer = sqlite3.connect(self.path, timeout=0)
        self.addCleanup(writer.close)
        writer.execute("INSERT INTO t VALUES(1)")
        with self.assertRaises(sqlite3.OperationalError) as ctx:
            writer.commit()
        self.assertIn(LOCKED, str(ctx.exception))
        reader.rollback()

    def test_wal_writer_commits_while_a_reader_holds_a_snapshot(self) -> None:
        self.build("wal")
        reader = sqlite3.connect(self.path, timeout=0)
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        self.assertEqual(reader.execute("SELECT count(*) FROM t").fetchone()[0], 0)
        writer = sqlite3.connect(self.path, timeout=0)
        self.addCleanup(writer.close)
        writer.execute("INSERT INTO t VALUES(1)")
        writer.commit()  # the exact call that raised "database is locked" above
        self.assertEqual(reader.execute("SELECT count(*) FROM t").fetchone()[0], 0)
        reader.rollback()
        with opened(self.path) as check:
            self.assertEqual(check.execute("SELECT count(*) FROM t").fetchone()[0], 1)

    def test_wal_two_writers_do_not_lose_rows(self) -> None:
        self.build("wal")
        errors: list[BaseException] = []

        def writer(start: int) -> None:
            try:
                db = sqlite3.connect(self.path, timeout=2)
                for i in range(start, start + 150):
                    db.execute("INSERT INTO t VALUES(?)", (i,))
                    db.commit()
                db.close()
            except BaseException as exc:  # noqa: BLE001 - surfaced by the assert below
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(n * 150,)) for n in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        with opened(self.path) as check:
            self.assertEqual(check.execute("SELECT count(*) FROM t").fetchone()[0], 450)
            self.assertEqual(check.execute("PRAGMA integrity_check").fetchone()[0], "ok")


@contextlib.contextmanager
def short_timeout(path: Path, timeout: float = 0.05) -> Iterator[sqlite3.Connection]:
    db = sqlite3.connect(path, timeout=timeout)
    try:
        with db:
            yield db
    finally:
        db.close()


class WiringLockTests(unittest.TestCase):
    """The incident's call sites: ledger, once-keys, round accounting."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(
            prefix="jarvis-daemon-lock-", dir="/tmp"
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / "data"
        self.root.mkdir(mode=0o700)
        self.wiring = Wiring(prepare_root(self.root), FixtureModel(), fixture=True,
                             clock=lambda: time.time())

    def hold_write_lock(self, held: threading.Event, release: threading.Event) -> threading.Thread:
        def hold() -> None:
            db = sqlite3.connect(self.wiring.path, timeout=5)
            try:
                db.execute("BEGIN IMMEDIATE")
                db.execute("INSERT INTO log(timestamp,event,fields) VALUES(0,'locker','{}')")
                held.set()
                release.wait(5)
                db.commit()
            finally:
                db.close()

        thread = threading.Thread(target=hold, daemon=True)
        thread.start()
        self.assertTrue(held.wait(5), "locker never acquired the write lock")
        self.addCleanup(release.set)
        return thread

    def log_rows(self) -> list[tuple[object, ...]]:
        with opened(self.wiring.path) as db:
            return db.execute("SELECT event, fields FROM log WHERE event!='locker'").fetchall()

    def test_daemon_db_is_wal_after_construction(self) -> None:
        self.assertEqual(self.wiring.journal_mode, "wal")
        self.assertEqual(sql_bounded_write.journal_mode(self.wiring.path), "wal")

    def test_log_retries_through_a_momentary_lock(self) -> None:
        held, release = threading.Event(), threading.Event()
        self.hold_write_lock(held, release)
        threading.Timer(0.15, release.set).start()
        journal = io.StringIO()
        with patch.object(daemon_wiring, "sqlite_connection", short_timeout), \
                contextlib.redirect_stderr(journal):
            self.wiring.log("dialogue_turn", ok=True)
        rows = self.log_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "dialogue_turn")
        self.assertEqual(json.loads(rows[0][1]), {"ok": True})
        self.assertIn("sql_write_retry", journal.getvalue())

    def test_log_failure_raises_and_leaves_a_journal_line(self) -> None:
        held, release = threading.Event(), threading.Event()
        thread = self.hold_write_lock(held, release)
        journal = io.StringIO()
        with patch.object(daemon_wiring, "sqlite_connection", short_timeout), \
                contextlib.redirect_stderr(journal), self.assertRaises(sqlite3.OperationalError):
            self.wiring.log("dialogue_turn", ok=False)
        release.set()
        thread.join(5)
        text = journal.getvalue()
        self.assertIn("sql_write_retry", text)
        self.assertIn("sql_write_failed", text)
        self.assertIn("point=daemon.log", text)
        self.assertEqual(self.log_rows(), [])

    def test_once_raises_instead_of_returning_false_on_a_lock(self) -> None:
        held, release = threading.Event(), threading.Event()
        thread = self.hold_write_lock(held, release)
        with patch.object(daemon_wiring, "sqlite_connection", short_timeout), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(sqlite3.OperationalError):
            self.wiring.once("reflection:2026-10-29")
        release.set()
        thread.join(5)
        with opened(self.wiring.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM once_keys").fetchone()[0], 0)

    def test_once_claims_once_and_reports_duplicate(self) -> None:
        self.assertTrue(self.wiring.once("reflection:2026-10-29"))
        self.assertFalse(self.wiring.once("reflection:2026-10-29"))

    def test_round_accounting_and_ledger_survive_concurrent_writers(self) -> None:
        errors: list[BaseException] = []

        def write(n: int) -> None:
            try:
                for i in range(40):
                    self.wiring.log("storm", worker=n, i=i)
            except BaseException as exc:  # noqa: BLE001 - surfaced by the assert below
                errors.append(exc)

        threads = [threading.Thread(target=write, args=(n,)) for n in range(4)]
        for thread in threads:
            thread.start()
        self.wiring.finish_round([], success=True, error_type=None)
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        with opened(self.wiring.path) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM log WHERE event='storm'").fetchone()[0], 160
            )
            self.assertEqual(db.execute("SELECT count(*) FROM cognitive_rounds").fetchone()[0], 1)


class BoundedBeginTests(unittest.TestCase):
    """The transaction opener is the only write a concurrent writer can refuse."""

    def test_locked_begin_is_retried_then_opens_the_transaction(self) -> None:
        db = ScriptedDB([sqlite3.OperationalError(LOCKED)])
        record = Recorder()
        slept: list[float] = []
        sql_bounded_write.bounded_begin(
            db, point="unit.begin", record=record, sleep=slept.append
        )
        self.assertEqual([sql for sql, _ in db.executed], ["BEGIN IMMEDIATE"] * 2)
        self.assertEqual(slept, [0.2])
        self.assertTrue(db.in_transaction, "the retried BEGIN must leave a live transaction")
        self.assertEqual(db.rollbacks, 0, "an untouched failed BEGIN has nothing to roll back")
        self.assertEqual(record.names(), ["sql_write_retry"])
        retry = record.named("sql_write_retry")[0]
        self.assertEqual(retry["point"], "unit.begin")
        self.assertEqual(retry["attempt"], 1)
        self.assertEqual(retry["attempts"], 2)
        self.assertEqual(retry["cause"], "locked")

    def test_two_locked_begins_raise_and_account_one_final_failure(self) -> None:
        db = ScriptedDB(
            [sqlite3.OperationalError(LOCKED), sqlite3.OperationalError(LOCKED)]
        )
        record = Recorder()
        with self.assertRaises(sqlite3.OperationalError) as caught:
            sql_bounded_write.bounded_begin(
                db, point="unit.begin2", record=record, sleep=lambda _: None
            )
        self.assertEqual(record.names(), ["sql_write_retry", "sql_write_failed"])
        final = record.named("sql_write_failed")[0]
        self.assertTrue(final["final"])
        self.assertEqual(final["attempt"], 2)
        self.assertEqual(final["attempts"], 2)
        self.assertEqual(final["cause"], "locked")
        notes = " ".join(getattr(caught.exception, "__notes__", []))
        self.assertIn("bounded_begin point=unit.begin2", notes)
        self.assertIn("retried=1", notes)

    def test_interrupted_begin_is_never_retried(self) -> None:
        db = ScriptedDB([sqlite3.OperationalError("interrupted")])
        record = Recorder()
        slept: list[float] = []
        with self.assertRaises(sqlite3.OperationalError):
            sql_bounded_write.bounded_begin(
                db, point="unit.begin3", record=record, sleep=slept.append
            )
        self.assertEqual(len(db.executed), 1, "interrupted must not be replayed")
        self.assertEqual(slept, [])
        self.assertEqual(record.names(), ["sql_write_failed"])
        self.assertEqual(record.named("sql_write_failed")[0]["cause"], "interrupted")

    def test_half_open_transaction_is_rolled_back_before_the_retry(self) -> None:
        db = ScriptedDB([sqlite3.OperationalError(LOCKED)], in_transaction=True)
        sql_bounded_write.bounded_begin(
            db, point="unit.begin4", record=Recorder(), sleep=lambda _: None
        )
        self.assertEqual(db.rollbacks, 1, "the half-open txn must not be replayed on top of")
        self.assertTrue(db.in_transaction)
        self.assertEqual(len(db.executed), 2)


class BeginHoldsTheLockTests(RealStoreCase):
    """Evidence for the design claim: once BEGIN IMMEDIATE is held, the unit's
    own statements can no longer be refused with ``database is locked`` -- so
    wrapping the inner DML in bounded_write would be redundant, and only the
    opener needs the bounded retry."""

    def test_second_writer_begin_is_refused_while_the_first_holds_the_lock(self) -> None:
        self.build("wal")
        first = sqlite3.connect(self.path, timeout=0)
        second = sqlite3.connect(self.path, timeout=0)
        try:
            first.execute("BEGIN IMMEDIATE")
            with self.assertRaises(sqlite3.OperationalError) as caught:
                second.execute("BEGIN IMMEDIATE")
            self.assertIn("database is locked", str(caught.exception))
            # The holder keeps working: its own DML is not refused.
            first.execute("INSERT INTO t VALUES(1)")
            first.execute("INSERT INTO t VALUES(2)")
            first.commit()
        finally:
            first.close()
            second.close()
        with opened(self.path) as check:
            self.assertEqual(check.execute("SELECT count(*) FROM t").fetchone()[0], 2)

    def test_bounded_begin_retries_a_momentary_lock_then_the_unit_lands(self) -> None:
        self.build("wal")
        held, release = threading.Event(), threading.Event()

        def hold() -> None:
            locker = sqlite3.connect(self.path, timeout=5)
            try:
                locker.execute("BEGIN IMMEDIATE")
                locker.execute("INSERT INTO t VALUES(0)")
                held.set()
                release.wait(5)
                locker.rollback()
            finally:
                locker.close()

        thread = threading.Thread(target=hold, daemon=True)
        thread.start()
        self.assertTrue(held.wait(5), "locker never took the lock")
        threading.Timer(0.15, release.set).start()
        db = sqlite3.connect(self.path, timeout=0.05)
        record = Recorder()
        try:
            sql_bounded_write.bounded_begin(db, point="unit.begin_real", record=record)
            db.execute("INSERT INTO t VALUES(7)")
            db.commit()
        finally:
            db.close()
            thread.join(5)
        self.assertEqual(len(record.named("sql_write_retry")), 1)
        with opened(self.path) as check:
            self.assertEqual(check.execute("SELECT count(*) FROM t WHERE x=7").fetchone()[0], 1)


class WiringWritePointLockTests(unittest.TestCase):
    """Real momentary-lock retries for the write points wired this round."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(
            prefix="jarvis-daemon-lock-points-", dir="/tmp"
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / "data"
        self.root.mkdir(mode=0o700)
        self.wiring = Wiring(prepare_root(self.root), FixtureModel(), fixture=True,
                             clock=lambda: time.time())

    def hold_write_lock(self, held: threading.Event, release: threading.Event) -> threading.Thread:
        def hold() -> None:
            db = sqlite3.connect(self.wiring.path, timeout=5)
            try:
                db.execute("BEGIN IMMEDIATE")
                db.execute("INSERT INTO log(timestamp,event,fields) VALUES(0,'locker','{}')")
                held.set()
                release.wait(5)
                db.commit()
            finally:
                db.close()

        thread = threading.Thread(target=hold, daemon=True)
        thread.start()
        self.assertTrue(held.wait(5), "locker never acquired the write lock")
        self.addCleanup(release.set)
        return thread

    def test_record_model_failure_retries_through_a_momentary_lock(self) -> None:
        held, release = threading.Event(), threading.Event()
        self.hold_write_lock(held, release)
        threading.Timer(0.15, release.set).start()
        with patch.object(daemon_wiring, "sqlite_connection", short_timeout):
            self.wiring.record_model_failure("model")
        with opened(self.wiring.path) as db:
            row = db.execute(
                "SELECT failures FROM model_failure_backoff WHERE singleton=1"
            ).fetchone()
        self.assertEqual(row[0], 1, "the retried begin must still land exactly one failure")

    def test_pick_busy_ack_retries_through_a_momentary_lock(self) -> None:
        now = time.time()
        with opened(self.wiring.path) as db:
            self.wiring._busy_ack_tables(db)
            db.executemany(
                "INSERT INTO busy_ack_pool(text,generated_at) VALUES(?,?)",
                [("one moment", now), ("still here", now)],
            )
            db.execute(
                "INSERT OR REPLACE INTO busy_ack_refresh VALUES(1,?,?,NULL)", (now, now)
            )
            db.commit()
        held, release = threading.Event(), threading.Event()
        self.hold_write_lock(held, release)
        threading.Timer(0.15, release.set).start()
        with patch.object(daemon_wiring, "sqlite_connection", short_timeout):
            line = self.wiring._pick_busy_ack()
        self.assertIn(line, {"one moment", "still here"})

    def _locked_write(self, statement, params, point, *, commit, prepare=None):
        """Run one production statement under a real momentary lock."""
        path = self.wiring.path
        if prepare is not None:
            with opened(path) as db:
                prepare(db)
                db.commit()
        held, release = threading.Event(), threading.Event()
        self.hold_write_lock(held, release)
        threading.Timer(0.15, release.set).start()
        db = sqlite3.connect(path, timeout=0.05)
        record = Recorder()
        try:
            sql_bounded_write.bounded_write(
                db, statement, params, point=point, commit=commit, record=record
            )
        finally:
            db.close()
        return record

    def test_summary_groups_insert_retries_through_a_momentary_lock(self) -> None:
        record = self._locked_write(
            "INSERT OR IGNORE INTO summary_groups VALUES(?,?)",
            ("sig-1", "[1,2]"),
            "summary_groups.insert",
            commit=True,
        )
        self.assertEqual(len(record.named("sql_write_retry")), 1)
        with opened(self.wiring.path) as db:
            self.assertEqual(
                db.execute("SELECT groups_json FROM summary_groups WHERE signature='sig-1'").fetchone()[0],
                "[1,2]",
            )

    def test_delivery_retry_record_failure_does_not_double_count_after_a_lock(self) -> None:
        statement = (
            "INSERT INTO delivery_retry(delivery_id,retries,last_attempt) "
            "VALUES(?,1,?) ON CONFLICT(delivery_id) DO UPDATE SET "
            "retries=retries+1, last_attempt=excluded.last_attempt"
        )

        def prepare(db) -> None:
            db.execute("DELETE FROM delivery_retry")
            # delivery_id is INTEGER PRIMARY KEY in the daemon schema; production
            # passes the int timeline identity, so the fixture must too.
            db.execute("INSERT INTO delivery_retry(delivery_id,retries,last_attempt) VALUES(4242,1,0)")

        record = self._locked_write(
            statement, (4242, time.time()), "delivery_retry.record_failure",
            commit=True, prepare=prepare,
        )
        self.assertEqual(len(record.named("sql_write_retry")), 1)
        with opened(self.wiring.path) as db:
            retries = db.execute(
                "SELECT retries FROM delivery_retry WHERE delivery_id=4242"
            ).fetchone()[0]
        self.assertEqual(retries, 2, "the failed lock attempt must be rolled back, not counted")


if __name__ == "__main__":
    unittest.main()
