"""Exit-code semantics of scripts/migrate_reflection_source_digest.py.

The migration itself is covered by test_reflection_digest; this file pins the
CLI contract an operator (or a rollout script) depends on:

    0  migrated rows, or an idempotent re-run where every row is already a summary
    2  at least one row we could NOT migrate (unknown source_digest format)
    1  an exception (unwinds to the interpreter)

Before this, "every row already a summary" returned 2, so a harmless second run
looked like a failure.
"""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "scripts"))

import migrate_reflection_source_digest as cli  # noqa: E402
from test_reflection_digest import SCHEMA, legacy_digest  # noqa: E402


def _legacy(day: str) -> str:
    return json.dumps(legacy_digest(day), ensure_ascii=False)


class MigrationCliExitCodeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="jarvis-migrate-cli-", dir="/tmp")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.db_path = self.root / "reflection.db"
        with sqlite3.connect(self.db_path) as db:
            db.executescript(SCHEMA)
            db.execute(
                "INSERT INTO reflections VALUES(?,?,?,?,?,?)",
                (
                    "2026-10-18",
                    "completed",
                    '{"date": "2026-10-18", "lessons": []}',
                    None,
                    "2026-10-18T23:30:00+08:00",
                    _legacy("2026-10-18"),
                ),
            )

    def _run(self, *extra: str) -> int:
        with contextlib.redirect_stdout(io.StringIO()):
            return cli.main(["--db", str(self.db_path), "--no-vacuum", *extra])

    def test_real_migration_exits_zero(self) -> None:
        self.assertEqual(self._run(), 0)
        with sqlite3.connect(self.db_path) as db:
            digest = db.execute("SELECT source_digest FROM reflections WHERE day='2026-10-18'").fetchone()[0]
        self.assertIn('"format"', digest)

    def test_idempotent_rerun_exits_zero(self) -> None:
        self.assertEqual(self._run(), 0)
        # Second run: every row is already a summary, nothing to migrate.
        self.assertEqual(self._run(), 0)

    def test_unknown_format_exits_two(self) -> None:
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                "INSERT INTO reflections VALUES(?,?,?,?,?,?)",
                ("2026-10-27", "completed", "{}", None, "2026-10-27T23:31:00+08:00", '{"unexpected": 1}'),
            )
        self.assertEqual(self._run(), 2)

    def test_dry_run_exits_zero(self) -> None:
        self.assertEqual(self._run("--dry-run"), 0)


if __name__ == "__main__":
    unittest.main()
