"""Append-only event ledger with same-transaction projection tables (00 §5.1).

Every new ledger in this programme (session, coord, items, acceptance) stores one
full copy of each changed projection row inside an event, so a rebuild is a plain
"replay in seq order" with no business logic. Multi-process safe: every operation
opens a fresh connection, takes ``BEGIN IMMEDIATE`` and retries bounded on
``locked``/``busy``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

MODULE = "ledger_base"
VERSION = "1.0"

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_WRITE_ATTEMPTS = 5
_WRITE_BASE_DELAY = 0.05


class LedgerError(RuntimeError):
    """The ledger file is unsafe to use, or an operation was rejected."""


class Conflict(LedgerError):
    """A guard refused the write (optimistic concurrency)."""


@dataclass(frozen=True)
class Change:
    table: str
    key: Mapping[str, Any]
    row: Mapping[str, Any] | None


def _looks_locked(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _retry_bounded(action: Callable[[], Any], *, attempts: int = _WRITE_ATTEMPTS,
                   base_delay: float = _WRITE_BASE_DELAY):
    """Retry only sqlite ``locked``/``busy`` with bounded exponential backoff."""
    last: BaseException | None = None
    for index in range(attempts):
        try:
            return action()
        except sqlite3.OperationalError as exc:
            last = exc
            if not _looks_locked(exc) or index == attempts - 1:
                raise
        time.sleep(base_delay * (2 ** index))
    raise last  # pragma: no cover


def _check_ident(name: str) -> str:
    if not _IDENT.fullmatch(name):
        raise LedgerError(f"unsafe identifier {name!r}")
    return name


class EventLedger:
    """Append-only events plus projections updated in the same transaction."""

    DDL: str = ""
    MIGRATIONS: tuple[tuple[str, str, str], ...] = ()
    EVENTS_TABLE: str = ""
    PROJECTIONS: tuple[str, ...] = ()

    def __init__(self, path: Path, *, readonly: bool = False,
                 post_apply: Callable[[sqlite3.Connection, list[dict[str, Any]]], None] | None = None) -> None:
        self.path = Path(path)
        self.readonly = readonly
        self.post_apply = post_apply
        if readonly:
            return
        parent = self.path.parent
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(parent, 0o700)
        except OSError:
            pass
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        except OSError as exc:
            raise LedgerError(f"Unsafe ledger database: {self.path} ({exc.__class__.__name__})") from None
        try:
            info = os.fstat(fd)
            if stat.S_ISLNK(info.st_mode) or info.st_nlink > 1:
                raise LedgerError(f"Unsafe ledger database: {self.path} (link/hardlink)")
        finally:
            os.close(fd)
        self._init_schema()

    # ---------------------------------------------------------------- storage

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("PRAGMA foreign_keys=ON")
            yield db
        finally:
            db.close()

    def _init_schema(self) -> None:
        with self.connection() as db:
            db.executescript(self.DDL)
            for table, column, statement in self.MIGRATIONS:
                if not self._has_column(db, table, column):
                    db.execute(statement)
            if self.EVENTS_TABLE:
                events = _check_ident(self.EVENTS_TABLE)
                db.execute(
                    f"CREATE TRIGGER IF NOT EXISTS {events}_no_update BEFORE UPDATE ON {events} "
                    "BEGIN SELECT RAISE(ABORT,'append only'); END"
                )
                db.execute(
                    f"CREATE TRIGGER IF NOT EXISTS {events}_no_delete BEFORE DELETE ON {events} "
                    "BEGIN SELECT RAISE(ABORT,'append only'); END"
                )

    @staticmethod
    def _has_column(db: sqlite3.Connection, table: str, column: str) -> bool:
        rows = db.execute(f"PRAGMA table_info({_check_ident(table)})").fetchall()
        return any(row["name"] == column for row in rows)

    # ------------------------------------------------------------------ write

    def write(self, event_type: str, changes: list[Change], *, actor: str,
              session_id: str | None = None, idem_key: str | None = None,
              guard: Callable[[sqlite3.Connection], None] | None = None) -> int | None:
        """One transaction: idempotency check, guard, event insert, projection apply."""
        if not self.EVENTS_TABLE:
            raise LedgerError("EVENTS_TABLE is not defined")
        events = _check_ident(self.EVENTS_TABLE)
        for change in changes:
            if change.table not in self.PROJECTIONS:
                raise LedgerError(f"unknown projection table {change.table!r}")

        def action() -> int | None:
            with self.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    if idem_key is not None:
                        found = db.execute(
                            f"SELECT seq FROM {events} WHERE idem_key=?", (idem_key,)
                        ).fetchone()
                        if found is not None:
                            db.execute("COMMIT")
                            return None
                    if guard is not None:
                        guard(db)
                    body = json.dumps(
                        {
                            "changes": [
                                {
                                    "table": change.table,
                                    "key": dict(change.key),
                                    "row": None if change.row is None else dict(change.row),
                                }
                                for change in changes
                            ]
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                    cursor = db.execute(
                        f"INSERT INTO {events}(at,actor,type,session_id,idem_key,body) VALUES(?,?,?,?,?,?)",
                        (time.time(), actor, event_type, session_id, idem_key, body),
                    )
                    seq = int(cursor.lastrowid)
                    for change in changes:
                        self._apply(db, change)
                    if self.post_apply is not None:
                        self.post_apply(db, [{"seq": seq, "type": event_type, "body": body,
                                              "session_id": session_id}])
                    db.execute("COMMIT")
                    return seq
                except BaseException:
                    db.execute("ROLLBACK")
                    raise

        return _retry_bounded(action)

    def _apply(self, db: sqlite3.Connection, change: Change) -> None:
        table = _check_ident(change.table)
        key = {_check_ident(k): v for k, v in change.key.items()}
        if not key:
            raise LedgerError(f"change for {table} has no key")
        if change.row is None:
            where = " AND ".join(f"{column}=?" for column in key)
            db.execute(f"DELETE FROM {table} WHERE {where}", tuple(key.values()))
            return
        row = {_check_ident(k): v for k, v in change.row.items()}
        columns = list(row)
        placeholders = ",".join("?" for _ in columns)
        db.execute(
            f"INSERT OR REPLACE INTO {table}({','.join(columns)}) VALUES({placeholders})",
            tuple(row[column] for column in columns),
        )

    # ------------------------------------------------------------------- read

    def read(self, sql: str, params=()) -> list[dict]:
        with self.connection() as db:
            rows = db.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def events(self) -> list[dict]:
        return self.read(f"SELECT * FROM {_check_ident(self.EVENTS_TABLE)} ORDER BY seq")

    # --------------------------------------------------------------- rebuild

    def rebuild_into(self, target: Path) -> None:
        """Replay this ledger's events into a brand-new file (DDL only, no triggers logic)."""
        target = Path(target)
        if target.exists():
            raise LedgerError(f"rebuild target already exists: {target}")
        fresh = type(self)(target)
        fresh.post_apply = None
        with fresh.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                for event in self.events():
                    body = json.loads(event["body"])
                    for item in body.get("changes", []):
                        fresh._apply(db, Change(item["table"], item["key"], item["row"]))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            self._rebuild_derived(db)

    def _rebuild_derived(self, db: sqlite3.Connection) -> None:
        """Subclass hook for derived tables (e.g. FTS) that are not event projections."""

    def projection_digest(self) -> dict[str, str]:
        """sha256 of each projection table, rows ordered by primary key."""
        digests: dict[str, str] = {}
        with self.connection() as db:
            for table in self.PROJECTIONS:
                name = _check_ident(table)
                exists = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
                ).fetchone()
                if not exists:
                    digests[name] = "missing"
                    continue
                primary = [
                    row["name"] for row in _retry_bounded(
                        lambda: db.execute(f"PRAGMA table_info({name})").fetchall()
                    )
                    if row["pk"]
                ]
                order = ", ".join(primary) or "1"
                rows = db.execute(f"SELECT * FROM {name} ORDER BY {order}").fetchall()
                digest = hashlib.sha256()
                for row in rows:
                    digest.update(
                        json.dumps(dict(row), ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
                    )
                    digest.update(b"\n")
                digests[name] = digest.hexdigest()
        return digests


def self_evaluate() -> dict[str, object]:
    """Static metadata only."""
    return {
        "module": MODULE,
        "domain": "ledger_foundation",
        "current_version": VERSION,
        "known_limitations": [
            "投影行整行写入事件，事件体积随行宽增长，未做压缩",
            "rebuild_into 只校验投影一致，不校验外部系统副作用",
            "多机共写同一库不在支持范围（文件锁是单机的）",
        ],
        "write_attempts": _WRITE_ATTEMPTS,
    }
