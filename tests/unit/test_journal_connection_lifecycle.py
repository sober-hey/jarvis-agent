"""Journal connection ownership must not rely on cyclic garbage collection."""

import sqlite3

import pytest

from jarvis.k0.tasks import journal


def test_schema_initialization_closes_connection_before_return(tmp_path, monkeypatch):
    opened = []
    connect = sqlite3.connect

    def tracked(*args, **kwargs):
        connection = connect(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(journal.sqlite3, "connect", tracked)
    journal.Journal(tmp_path / "tasks.db")
    assert opened
    for connection in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")
