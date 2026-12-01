"""Tests for the historical backfill (P1 F1.6)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

import session_registry as sr

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str):
    path = ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


backfill = _load("session_backfill")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture()
def ledgers(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    company = base / "company" / "company.db"
    company.parent.mkdir(parents=True)
    db = sqlite3.connect(company)
    db.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT, created_at REAL)")
    now = time.time()
    db.executemany("INSERT INTO tasks VALUES (?,?,?,?)", [
        ("c1", "JARVIS 时间线改造", "queued", now - 100),
        ("c2", "客户端发布", "running", now - 200),
        ("c3", "JARVIS 归档", "done", now - 300),
    ])
    db.commit()
    db.close()
    task_db = base / "task-ledger.db"
    db = sqlite3.connect(task_db)
    db.execute("CREATE TABLE tasks (task_id TEXT PRIMARY KEY, text TEXT, state TEXT, created_at REAL)")
    db.executemany("INSERT INTO tasks VALUES (?,?,?,?)", [
        ("t1", "外卖系统重构", "queued", now - 400),
        ("t2", "外卖系统复盘", "done", now - 500),
    ])
    db.commit()
    db.close()
    return base, [company, task_db]


def test_scan_readonly_hashes_unchanged(ledgers):
    base, paths = ledgers
    before = [_sha(path) for path in paths]
    scanned = backfill.scan_sources(base, company_db=paths[0], task_db=paths[1])
    assert scanned["records"]
    assert [_sha(path) for path in paths] == before


def test_cluster_by_project_map(ledgers):
    base, paths = ledgers
    scanned = backfill.scan_sources(base, company_db=paths[0], task_db=paths[1])
    candidates = backfill.cluster_candidates(
        scanned["records"], project_map={"JARVIS 开发": ["JARVIS"], "外卖系统": ["外卖"]})
    titles = {candidate["title"]: candidate["task_count"] for candidate in candidates}
    assert titles["JARVIS 开发"] == 1  # c3 已 done，按回填口径跳过
    assert titles["外卖系统"] == 1


def test_dry_run_no_write(ledgers):
    base, paths = ledgers
    scanned = backfill.scan_sources(base, company_db=paths[0], task_db=paths[1])
    candidates = backfill.cluster_candidates(scanned["records"], project_map={"JARVIS 开发": ["JARVIS"]})
    result = backfill.write_backfill(base, candidates, dry_run=True)
    assert result["created"] == 0
    assert not (base / "state" / "session" / "session.db").exists()


def test_apply_writes_sessions_and_refs(ledgers):
    base, paths = ledgers
    scanned = backfill.scan_sources(base, company_db=paths[0], task_db=paths[1])
    candidates = backfill.cluster_candidates(scanned["records"], project_map={"JARVIS 开发": ["JARVIS"]})
    result = backfill.write_backfill(base, candidates, dry_run=False)
    assert result["created"] >= 1
    reg = sr.open_registry(base)
    methods = {row["method"] for row in reg.read("SELECT method FROM session_refs")}
    assert "backfill" in methods


def test_unassigned_kept(ledgers):
    base, paths = ledgers
    scanned = backfill.scan_sources(base, company_db=paths[0], task_db=paths[1])
    candidates = backfill.cluster_candidates(scanned["records"], project_map={})
    assert len(candidates) == 1
    assert candidates[0]["unassigned"] is True
    result = backfill.write_backfill(base, candidates, dry_run=False)
    assert result["created"] == 0  # 未归属的不强建 Session


def test_backfill_report_shape(ledgers):
    base, paths = ledgers
    scanned = backfill.scan_sources(base, company_db=paths[0], task_db=paths[1])
    candidates = backfill.cluster_candidates(scanned["records"], project_map={"JARVIS 开发": ["JARVIS"]})
    backfill.write_backfill(base, candidates, dry_run=False)
    report = json.loads((base / "state" / "session" / "backfill_report.json").read_text(encoding="utf-8"))
    assert set(report) == {"sessions", "unassigned", "at"}
    assert (base / "state" / "session" / "backfill_report.json").stat().st_mode & 0o777 == 0o600
