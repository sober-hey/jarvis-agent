"""The runtime DDL snapshot must equal the declarative contract DDL.

``src/jarvis/k0/_schema_sql.py`` is generated from
``contracts/draft/sqlite_schema.yaml``.  This test renders the contract through
the same test-only renderer used by ``tests/contract/test_sqlite_schema_draft.py``
and compares the complete table + index set against what ``store.bootstrap``
actually creates.  A hand edit to either side (for example dropping a CHECK)
fails here before it can silently diverge.
"""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

from jarvis.k0 import store

ROOT = Path(__file__).resolve().parents[2]
RENDERER = ROOT / "tests" / "contract" / "test_sqlite_schema_draft.py"


def _renderer():
    spec = importlib.util.spec_from_file_location("k0_contract_schema_renderer", RENDERER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _schema(connection: sqlite3.Connection) -> dict[str, str]:
    rows = connection.execute(
        "SELECT type, name, sql FROM sqlite_master "
        "WHERE type IN ('table', 'index') AND name NOT LIKE 'sqlite_%' "
        "AND sql IS NOT NULL ORDER BY type, name"
    ).fetchall()
    return {name: " ".join(sql.split()) for _, name, sql in rows}


def test_runtime_ddl_matches_contract_snapshot() -> None:
    renderer = _renderer()
    contract = renderer._apply_candidate(renderer._load())
    try:
        expected = _schema(contract)
    finally:
        contract.close()

    runtime = sqlite3.connect(":memory:")
    try:
        runtime.execute("PRAGMA foreign_keys = ON")
        assert store.bootstrap(runtime) is True
        actual = _schema(runtime)
    finally:
        runtime.close()

    assert actual == expected, (
        "runtime DDL drifted from contracts/draft/sqlite_schema.yaml: "
        f"missing={sorted(set(expected) - set(actual))} "
        f"extra={sorted(set(actual) - set(expected))} "
        f"changed={sorted(k for k in expected.keys() & actual.keys() if expected[k] != actual[k])}"
    )


def test_contract_remains_draft_and_not_approved() -> None:
    """Freezing requires owner/ADR approval; code must not self-promote it."""
    renderer = _renderer()
    document = renderer._load()
    assert document["status"] == "DRAFT"
    assert document["approval_status"] == "NOT_APPROVED"
    assert document["contract_pack_status"] == "NOT_FROZEN"
    assert document["runtime_enabled"] is False
