"""Behavioral tests for scripts/backup_data.py (ENG-008, AUDIT_COWORK_20261023).

Loaded via importlib like tests/unit/test_evidence_status.py does for
scripts/evidence_status.py -- scripts/ is not a package and does not need to
become one for this.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import stat
import sys
import unittest.mock
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from scripts import backup_data as module
else:
    spec = importlib.util.spec_from_file_location(
        "backup_data", Path(__file__).resolve().parents[2] / "scripts" / "backup_data.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)


def _make_sqlite_db(path: Path, *, rows: int = 1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE entries (seq INTEGER PRIMARY KEY, value TEXT)")
        for i in range(rows):
            connection.execute("INSERT INTO entries(value) VALUES (?)", (f"row-{i}",))
        connection.commit()
    finally:
        connection.close()


def _backup(data_root: Path, config_root: Path, dest: Path, **overrides: Any) -> dict[str, Any]:
    options = {"keep_days": 30.0, "include_keys": False, **overrides}
    return module.run_backup(data_root=data_root, config_root=config_root, dest=dest, **options)


def _only_run_dir(dest: Path) -> Path:
    return next(p for p in dest.iterdir() if p.is_dir())


@pytest.fixture
def data_root(tmp_path: Path) -> Path:
    root = tmp_path / "loop-data"
    _make_sqlite_db(root / "mind.db")
    _make_sqlite_db(root / "daemon.db")
    _make_sqlite_db(root / "engine-home" / "state.db")
    return root


@pytest.fixture
def config_root(tmp_path: Path) -> Path:
    config = tmp_path / "home"
    config.mkdir(parents=True, exist_ok=True)
    (config / "config.json").write_text(json.dumps({"model": "x", "provider": "custom"}))
    (config / "api.key").write_text("not-a-real-secret-0123456789")
    return config


class TestDiscoverDatabases:
    def test_finds_every_db_under_root_recursively(self, data_root: Path) -> None:
        found = {str(p.relative_to(data_root)) for p in module.discover_databases(data_root)}
        assert found == {"mind.db", "daemon.db", "engine-home/state.db"}

    def test_skips_symlinks(self, data_root: Path) -> None:
        target = data_root / "mind.db"
        link = data_root / "linked.db"
        link.symlink_to(target)
        found = {str(p.relative_to(data_root)) for p in module.discover_databases(data_root)}
        assert "linked.db" not in found

    def test_excludes_files_under_dest(self, data_root: Path) -> None:
        dest = data_root / "backups"
        dest.mkdir()
        _make_sqlite_db(dest / "already-backed-up.db")
        found = {str(p.relative_to(data_root)) for p in module.discover_databases(data_root, dest)}
        assert "backups/already-backed-up.db" not in found

    def test_missing_root_returns_empty(self, tmp_path: Path) -> None:
        assert module.discover_databases(tmp_path / "does-not-exist") == []


class TestRunBackup:
    def test_backs_up_every_db_plus_config_not_keys_by_default(
        self, data_root: Path, config_root: Path, tmp_path: Path
    ) -> None:
        manifest = _backup(data_root, config_root, tmp_path / "backups")
        assert manifest["ok"] is True
        relative_paths = {entry["relative_path"] for entry in manifest["files"]}
        assert relative_paths == {
            "dbs/mind.db",
            "dbs/daemon.db",
            "dbs/engine-home/state.db",
            "config/config.json",
        }
        assert not any("key" in entry["relative_path"] for entry in manifest["files"])

    def test_include_keys_opts_in(self, data_root: Path, config_root: Path, tmp_path: Path) -> None:
        manifest = _backup(data_root, config_root, tmp_path / "backups", include_keys=True)
        relative_paths = {entry["relative_path"] for entry in manifest["files"]}
        assert "keys/api.key" in relative_paths

    def test_output_permissions_are_private(
        self, data_root: Path, config_root: Path, tmp_path: Path
    ) -> None:
        dest = tmp_path / "backups"
        manifest = _backup(data_root, config_root, dest)
        run_dir_path = _only_run_dir(dest)
        assert stat.S_IMODE(dest.stat().st_mode) == 0o700
        assert stat.S_IMODE(run_dir_path.stat().st_mode) == 0o700
        for entry in manifest["files"]:
            target = run_dir_path / entry["relative_path"]
            assert stat.S_IMODE(target.stat().st_mode) == 0o600
        manifest_path = run_dir_path / module.MANIFEST_NAME
        assert stat.S_IMODE(manifest_path.stat().st_mode) == 0o600

    def test_manifest_records_sha256_size_and_integrity(
        self, data_root: Path, config_root: Path, tmp_path: Path
    ) -> None:
        manifest = _backup(data_root, config_root, tmp_path / "backups")
        by_path = {entry["relative_path"]: entry for entry in manifest["files"]}
        assert by_path["dbs/mind.db"]["integrity_check"] == "ok"
        assert by_path["dbs/mind.db"]["sha256"]
        assert by_path["dbs/mind.db"]["size_bytes"] > 0
        assert by_path["config/config.json"]["integrity_check"] is None

    def test_writes_latest_json_for_healthcheck(
        self, data_root: Path, config_root: Path, tmp_path: Path
    ) -> None:
        dest = tmp_path / "backups"
        _backup(data_root, config_root, dest)
        latest = json.loads((dest / module.LATEST_NAME).read_text())
        assert latest["ok"] is True
        assert Path(latest["path"]).is_dir()

    def test_retention_only_removes_old_run_directories(
        self, data_root: Path, config_root: Path, tmp_path: Path
    ) -> None:
        dest = tmp_path / "backups"
        unrelated = dest / "not-ours"
        unrelated.mkdir(parents=True)
        (unrelated / "keep-me.txt").write_text("hello")
        old_run = dest / "19990101T000000Z"
        old_run.mkdir(parents=True)
        (old_run / module.MANIFEST_NAME).write_text("{}")
        os.utime(old_run, (0, 0))  # 1970-01-01, far older than any keep_days window

        manifest = _backup(data_root, config_root, dest, keep_days=1)

        assert old_run.name in manifest["removed_old_runs"]
        assert not old_run.exists()
        assert unrelated.exists()  # directories without our manifest are never touched

    def test_sqlite_corruption_is_reported_not_silently_dropped(
        self, data_root: Path, config_root: Path, tmp_path: Path
    ) -> None:
        (data_root / "corrupt.db").write_bytes(b"not a real sqlite file at all")
        manifest = _backup(data_root, config_root, tmp_path / "backups")
        assert manifest["ok"] is False
        assert any("corrupt.db" in problem for problem in manifest["problems"])


class TestVerifyBackup:
    def test_verify_clean_backup_passes(
        self, data_root: Path, config_root: Path, tmp_path: Path
    ) -> None:
        dest = tmp_path / "backups"
        manifest = _backup(data_root, config_root, dest)
        result = module.verify_backup(_only_run_dir(dest))
        assert result["ok"] is True
        assert result["problems"] == []
        assert manifest["ok"] is True

    def test_verify_detects_tampered_file(
        self, data_root: Path, config_root: Path, tmp_path: Path
    ) -> None:
        dest = tmp_path / "backups"
        _backup(data_root, config_root, dest)
        run_dir_path = _only_run_dir(dest)
        (run_dir_path / "dbs" / "mind.db").write_bytes(b"tampered")
        result = module.verify_backup(run_dir_path)
        assert result["ok"] is False
        assert any("dbs/mind.db" in problem for problem in result["problems"])

    def test_verify_detects_missing_file(
        self, data_root: Path, config_root: Path, tmp_path: Path
    ) -> None:
        dest = tmp_path / "backups"
        _backup(data_root, config_root, dest)
        run_dir_path = _only_run_dir(dest)
        (run_dir_path / "dbs" / "daemon.db").unlink()
        result = module.verify_backup(run_dir_path)
        assert result["ok"] is False
        assert any("missing" in problem for problem in result["problems"])

    def test_restore_into_copies_and_rechecks_integrity(
        self, data_root: Path, config_root: Path, tmp_path: Path
    ) -> None:
        dest = tmp_path / "backups"
        _backup(data_root, config_root, dest)
        restore_into = tmp_path / "restore-trial"
        result = module.verify_backup(_only_run_dir(dest), restore_into=restore_into)
        assert result["ok"] is True
        restored_db = restore_into / "dbs" / "mind.db"
        assert restored_db.is_file()
        # The restored copy must itself be openable and sane, not just present.
        with sqlite3.connect(restored_db) as connection:
            assert connection.execute("SELECT count(*) FROM entries").fetchone()[0] == 1

    def test_restore_into_refuses_nonempty_directory(
        self, data_root: Path, config_root: Path, tmp_path: Path
    ) -> None:
        dest = tmp_path / "backups"
        _backup(data_root, config_root, dest)
        restore_into = tmp_path / "occupied"
        restore_into.mkdir()
        (restore_into / "preexisting").write_text("do not clobber me")
        result = module.verify_backup(_only_run_dir(dest), restore_into=restore_into)
        assert result["ok"] is False
        assert (restore_into / "preexisting").read_text() == "do not clobber me"


def test_main_backup_then_verify_round_trip(
    data_root: Path, config_root: Path, tmp_path: Path
) -> None:
    dest = tmp_path / "backups"
    argv = ["backup", str(dest), "--data-root", str(data_root), "--config-root", str(config_root)]
    assert module.main(argv) == 0
    run_dir = _only_run_dir(dest)
    assert module.main(["verify", str(run_dir)]) == 0


def test_main_backup_missing_data_root_is_an_error(tmp_path: Path) -> None:
    missing = tmp_path / "nowhere"
    argv = ["backup", str(tmp_path / "backups"), "--data-root", str(missing)]
    assert module.main(argv) == 1


def test_run_backup_restores_the_caller_s_original_umask(
    data_root: Path, config_root: Path, tmp_path: Path
) -> None:
    # MINOR (independent review 2026-10-23): run_backup used to call
    # os.umask(0o077) with no restoration -- process-wide and permanent, so
    # it silently tightened every file this process created afterwards.
    original = os.umask(0o022)
    try:
        _backup(data_root, config_root, tmp_path / "backups")
        after = os.umask(0o022)  # umask() returns the *previous* value
        assert after == 0o022
    finally:
        os.umask(original)


def test_run_backup_restores_umask_even_when_backup_raises(
    data_root: Path, config_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_args: Any, **_kwargs: Any) -> list[Path]:
        raise RuntimeError("injected failure")

    monkeypatch.setattr(module, "discover_databases", boom)
    original = os.umask(0o022)
    try:
        with pytest.raises(RuntimeError, match="injected failure"):
            _backup(data_root, config_root, tmp_path / "backups")
        restored = os.umask(0o022)
        assert restored == 0o022
    finally:
        os.umask(original)


def test_backup_sqlite_uses_bounded_pages_and_a_sleep_between_steps(
    data_root: Path, tmp_path: Path
) -> None:
    # NIT (independent review): backup_sqlite must not use the default
    # pages=-1 (copy a potentially multi-GB database in a single step,
    # holding one long read transaction against the source the whole time).
    # sqlite3.Connection is an immutable C type (can't patch its class
    # attribute), so connect() itself is swapped for a fake that returns
    # plain mocks and records what backup_sqlite calls .backup() with.
    connections: list[unittest.mock.MagicMock] = []

    def fake_connect(*_args: Any, **_kwargs: Any) -> unittest.mock.MagicMock:
        connection = unittest.mock.MagicMock()
        connection.execute.return_value.fetchall.return_value = [("ok",)]
        connections.append(connection)
        return connection

    target = tmp_path / "out.db"
    target.touch()  # backup_sqlite chmods it; nothing else creates it here
    with unittest.mock.patch.object(module.sqlite3, "connect", side_effect=fake_connect):
        integrity = module.backup_sqlite(data_root / "mind.db", target)
    assert integrity == "ok"
    source_connection, target_connection = connections
    source_connection.backup.assert_called_once_with(target_connection, pages=1024, sleep=0.025)


class TestBackupKeepDaysWarning:
    def test_small_keep_days_warns_that_the_unit_is_now_days(
        self,
        data_root: Path,
        config_root: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        dest = tmp_path / "backups"
        argv = [
            "backup",
            str(dest),
            "--data-root",
            str(data_root),
            "--config-root",
            str(config_root),
            "--keep-days",
            "1",
        ]
        assert module.main(argv) == 0
        stderr = capsys.readouterr().err
        assert "保留天数" in stderr or "份数" in stderr

    def test_normal_keep_days_does_not_warn(
        self,
        data_root: Path,
        config_root: Path,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        dest = tmp_path / "backups"
        argv = [
            "backup",
            str(dest),
            "--data-root",
            str(data_root),
            "--config-root",
            str(config_root),
            "--keep-days",
            "30",
        ]
        assert module.main(argv) == 0
        stderr = capsys.readouterr().err
        assert stderr == ""
