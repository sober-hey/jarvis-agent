"""SQLite fact store and in-memory projection for the K3.1 control plane.

The fact log is the only durable source of truth.  The projection is rebuilt
from it on open; a later optimisation may persist it behind projection_meta.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .model import Change, Fact

FORMAT = "k3.1-spine-v1"
TABLES = (
    "events",
    "runs",
    "run_events",
    "receipts",
    "cards",
    "timers",
    "schedules",
    "rule_versions",
)

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS facts (
  seq  INTEGER PRIMARY KEY,
  at   TEXT NOT NULL,
  type TEXT NOT NULL,
  body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS projection_meta (
  id     INTEGER PRIMARY KEY CHECK (id = 1),
  seq    INTEGER NOT NULL,
  format TEXT NOT NULL
);
"""


@dataclass
class View:
    seq: int = 0
    tables: dict[str, dict[str, dict[str, Any]]] = field(
        default_factory=lambda: {name: {} for name in TABLES}
    )

    def rows(self, table: str) -> list[dict[str, Any]]:
        return list(self.tables[table].values())

    def get(self, table: str, key: str | int) -> dict[str, Any] | None:
        return self.tables[table].get(str(key))

    def put(self, table: str, key: str | int, row: dict[str, Any] | None) -> Change:
        return Change(table, str(key), row)

    def next_id(self, table: str) -> int:
        values = [int(key) for key in self.tables[table] if key.isdigit()]
        return max(values, default=0) + 1

    def apply(self, facts: list[Fact]) -> None:
        for item in facts:
            for change in item.changes:
                if change.row is None:
                    self.tables[change.table].pop(change.key, None)
                else:
                    self.tables[change.table][change.key] = dict(change.row)
            self.seq = item.seq

    def snapshot(self) -> dict[str, Any]:
        return {"seq": self.seq, "tables": self.tables}


class Store:
    """Single-writer SQLite fact log with an in-memory view."""

    def __init__(self, path: str | Path, *, format: str = FORMAT) -> None:
        self.path = Path(path)
        self.format = format
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._connection.row_factory = sqlite3.Row
        self._connection.executescript(SCHEMA)
        self.view = self._load()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def _load(self) -> View:
        view = View()
        rows = self._connection.execute(
            "SELECT seq, at, type, body FROM facts ORDER BY seq"
        ).fetchall()
        facts: list[Fact] = []
        for row in rows:
            body = json.loads(row["body"])
            changes = tuple(
                Change(item["table"], item["key"], item["row"]) for item in body["changes"]
            )
            facts.append(Fact(int(row["seq"]), str(row["at"]), str(row["type"]), changes))
        view.apply(facts)
        self._connection.execute(
            "INSERT INTO projection_meta(id, seq, format) VALUES(1, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET seq=excluded.seq, format=excluded.format",
            (view.seq, self.format),
        )
        return view

    def commit(self, produce: Callable[[View], list[Fact]], *, at: str) -> tuple[View, list[Fact]]:
        """Run ``produce`` under the write lock and append its facts atomically."""

        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                latest = self._connection.execute(
                    "SELECT COALESCE(MAX(seq), 0) AS seq FROM facts"
                ).fetchone()
                if int(latest["seq"]) != self.view.seq:
                    raise RuntimeError("fact log changed under the writer")
                produced = produce(self.view)
                if not produced:
                    self._connection.execute("COMMIT")
                    return self.view, []
                insert = self._connection.execute
                for item in produced:
                    insert(
                        "INSERT INTO facts(seq, at, type, body) VALUES(?,?,?,?)",
                        (
                            item.seq,
                            item.at or at,
                            item.type,
                            json.dumps(
                                {
                                    "changes": [
                                        {"table": c.table, "key": c.key, "row": c.row}
                                        for c in item.changes
                                    ]
                                },
                                ensure_ascii=False,
                                sort_keys=True,
                            ),
                        ),
                    )
                self.view.apply(produced)
                self._connection.execute(
                    "UPDATE projection_meta SET seq=?, format=? WHERE id=1",
                    (self.view.seq, self.format),
                )
                self._connection.execute("COMMIT")
                return self.view, produced
            except BaseException:
                self._connection.execute("ROLLBACK")
                raise

    def fact_count(self) -> int:
        with self._lock:
            row = self._connection.execute("SELECT COUNT(*) AS n FROM facts").fetchone()
            return int(row["n"])

    def integrity(self) -> bool:
        with self._lock:
            row = self._connection.execute("PRAGMA integrity_check").fetchone()
            return bool(row and row[0] == "ok")
