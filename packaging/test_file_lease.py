"""Tests for file_lease (P4 S4.4.2)."""

from __future__ import annotations

import os

import pytest

import coord_ledger as cl
import file_lease as fl
from ledger_base import Conflict


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COORD_MODE", "on")
    ledger = cl.CoordLedger(tmp_path / "coord.db")
    guard = fl.LeaseGuard(ledger, root=tmp_path, default_ttl_s=60.0)
    return tmp_path, ledger, guard


def test_normalize_resolves_symlink_and_case(tmp_path):
    real = tmp_path / "Target.txt"
    real.write_text("x")
    link = tmp_path / "Alias.txt"
    os.symlink(real, link)
    a = fl.normalize_path(tmp_path, "Alias.txt")
    b = fl.normalize_path(tmp_path, str(real))
    assert a == b
    c = fl.normalize_path(tmp_path, "target.TXT")
    assert c == b  # 大小写统一


def test_acquire_queues_same_session(env):
    root, ledger, guard = env
    got = guard.acquire("f.txt", "company:t1:s0", session_id="s1")
    assert got["leased"] is True and got["fencing"] == 1
    queued = guard.acquire("f.txt", "company:t1:s1", session_id="s1")
    assert queued.get("queued") is True


def test_stale_fencing_rejected(env):
    root, ledger, guard = env
    got = guard.acquire("f.txt", "a", session_id="s1")
    old = got["fencing"]
    ledger.expire_leases(now=9999999999.0)
    got2 = guard.acquire("f.txt", "b", session_id="s2")
    assert got2["fencing"] > old
    with pytest.raises(Conflict) as exc:
        guard.assert_fencing("f.txt", old)
    assert "stale_fencing" in str(exc.value)


def test_off_does_not_block(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COORD_MODE", "off")
    ledger = cl.CoordLedger(tmp_path / "coord.db")
    guard = fl.LeaseGuard(ledger, root=tmp_path)
    assert guard.acquire("f.txt", "a")["fencing"] == 0


def test_self_evaluate_static():
    data = fl.self_evaluate()
    assert data["module"] == "file_lease"
    assert set(data) == {"module", "domain", "current_version", "known_limitations"}
