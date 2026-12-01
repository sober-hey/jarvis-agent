#!/usr/bin/env python3
"""Cross-platform JARVIS data backup (ENG-008, AUDIT_COWORK_20261023).

Replaces the mind.db-only, macOS-broken scripts/backup_mind_db.sh (kept as a
thin wrapper for existing launchd/cron/systemd-timer callers; see that file).

What it backs up, under a data root (the directory passed to jarvis_daemon.py
as --data-root, e.g. ~/.jarvis/loop-data):

- Every *.db file found there, discovered by walking the tree rather than a
  hardcoded list, so it naturally covers mind.db, daemon.db, outreach.db,
  memory.db, affect.db, reflection.db, model_registry.db,
  engine-home/state.db, skills/registry.db and whatever else actually exists.
  Each one is snapshotted with sqlite3's own online backup API (consistent
  under WAL, no need to stop anything), then PRAGMA integrity_check'd.
- config.json from the config root (the directory holding config.json and the
  key/token files, e.g. ~/.jarvis or /etc/jarvis) -- config.json holds no
  secrets (packaging/product_config.CONFIG_FIELDS is model/provider/base_url/
  api_mode/context_length/reasoning_effort only).

What it does NOT back up by default: key/token files (*.key, *.token). A
backup directory's retention window and any offsite copy step are usually
looser than key-rotation policy, and bundling secrets with data that may need
to be handed to a restore target, a debugger, or offsite storage only grows
the leak surface for no operational benefit (restoring data does not require
restoring the old key -- a fresh key works against the restored databases
exactly as well). Pass --include-keys to opt in when that trade-off is
intentional; included keys still land at 0600, not re-encrypted.

Every run writes a timestamped subdirectory containing a manifest.json (per
file sha256, size, and -- for sqlite files -- the integrity_check result) and
updates dest/latest.json (read by scripts/healthcheck.py for backup-age
alerting). Old runs are pruned by age (--keep-days, default 30), never by
count, and only directories this tool created (carrying its own manifest.json)
are ever removed.

Usage:
  backup_data.py backup [DEST] [--data-root DIR] [--config-root DIR]
                         [--keep-days N] [--include-keys]
  backup_data.py verify RUN_DIR [--restore-into DIR]

Environment (used only when the matching flag is omitted, for drop-in
compatibility with the old shell script's launchd/cron/systemd-timer units):
  JARVIS_HOME         default data/config root base (~/.jarvis)
  JARVIS_DATA_ROOT     default --data-root (JARVIS_HOME/loop-data)
  JARVIS_BACKUP_DIR    default DEST (JARVIS_HOME/backups)
  JARVIS_BACKUP_KEEP   default --keep-days (was a backup *count* in the old
                       script; it is a day count here -- see deploy/README.md)

Exit codes: 0 everything backed up/verified cleanly, 1 otherwise.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_KEEP_DAYS = 30.0
SECRET_SUFFIXES = (".key", ".token")
MANIFEST_NAME = "manifest.json"
LATEST_NAME = "latest.json"


def _default_home() -> Path:
    return Path(os.environ.get("JARVIS_HOME", str(Path.home() / ".jarvis")))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def discover_databases(data_root: Path, dest: Path | None = None) -> list[Path]:
    """Every *.db under data_root, skipping symlinks and the backup dest itself."""
    if not data_root.is_dir():
        return []
    dest_resolved = dest.resolve() if dest is not None and dest.exists() else None
    found: list[Path] = []
    for path in sorted(data_root.rglob("*.db")):
        if path.is_symlink() or not path.is_file():
            continue
        if dest_resolved is not None:
            try:
                path.resolve().relative_to(dest_resolved)
                continue  # never back up the backup directory itself
            except ValueError:
                pass
        found.append(path)
    return found


def _integrity_check(connection: sqlite3.Connection) -> str:
    rows = connection.execute("PRAGMA integrity_check").fetchall()
    return "; ".join(str(row[0]) for row in rows) or "unknown"


def backup_sqlite(source: Path, target: Path) -> str:
    """Online consistent snapshot via sqlite3's backup API; safe to run under WAL.

    pages=1024 (instead of the default -1, "copy the whole database in a
    single step") makes the backup copy in bounded chunks with a short sleep
    between them, so a multi-GB mind.db does not hold one long read
    transaction against the source for the entire copy -- a single-step
    backup of a large, actively-written database can otherwise starve
    writers for the whole duration (NIT, independent review 2026-10-24).
    """
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(source))) as src, closing(sqlite3.connect(str(target))) as dst:
        src.backup(dst, pages=1024, sleep=0.025)
        integrity = _integrity_check(dst)
    os.chmod(target, 0o600)
    return integrity


def copy_plain(source: Path, target: Path) -> None:
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    os.chmod(target, 0o600)


def _manifest_entry(
    relative: Path, target: Path, *, kind: str, integrity: str | None
) -> dict[str, Any]:
    return {
        "relative_path": str(relative),
        "kind": kind,
        "sha256": _sha256_file(target),
        "size_bytes": target.stat().st_size,
        "integrity_check": integrity,
    }


def run_backup(
    *,
    data_root: Path,
    config_root: Path,
    dest: Path,
    keep_days: float,
    include_keys: bool,
) -> dict[str, Any]:
    previous_umask = os.umask(0o077)
    try:
        return _run_backup_under_umask(
            data_root=data_root,
            config_root=config_root,
            dest=dest,
            keep_days=keep_days,
            include_keys=include_keys,
        )
    finally:
        # MINOR (independent review 2026-10-23): os.umask is process-wide and
        # permanent until changed again; leaving it at 0o077 after this call
        # returns would silently tighten every file this process creates for
        # the rest of its life (e.g. the caller's own subsequent output).
        os.umask(previous_umask)


def _run_backup_under_umask(
    *,
    data_root: Path,
    config_root: Path,
    dest: Path,
    keep_days: float,
    include_keys: bool,
) -> dict[str, Any]:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(dest, 0o700)
    run_dir = dest / stamp
    run_dir.mkdir(mode=0o700, parents=False, exist_ok=False)

    entries: list[dict[str, Any]] = []
    problems: list[str] = []

    for source in discover_databases(data_root, dest):
        relative = source.relative_to(data_root)
        target = run_dir / "dbs" / relative
        try:
            integrity = backup_sqlite(source, target)
        except sqlite3.Error as exc:
            problems.append(f"{relative}: backup failed ({exc})")
            continue
        if integrity != "ok":
            problems.append(f"{relative}: integrity_check={integrity}")
        entries.append(
            _manifest_entry(Path("dbs") / relative, target, kind="sqlite", integrity=integrity)
        )

    config_path = config_root / "config.json"
    if config_path.is_file():
        target = run_dir / "config" / "config.json"
        copy_plain(config_path, target)
        entries.append(
            _manifest_entry(Path("config") / "config.json", target, kind="file", integrity=None)
        )

    if include_keys and config_root.is_dir():
        for key_path in sorted(config_root.glob("*")):
            if key_path.is_file() and key_path.suffix in SECRET_SUFFIXES:
                target = run_dir / "keys" / key_path.name
                copy_plain(key_path, target)
                entries.append(
                    _manifest_entry(
                        Path("keys") / key_path.name, target, kind="file", integrity=None
                    )
                )

    manifest = {
        "created_at": datetime.now(UTC).isoformat(),
        "data_root": str(data_root),
        "config_root": str(config_root),
        "keys_included": include_keys,
        "problems": problems,
        "ok": not problems,
        "files": entries,
    }
    manifest_path = run_dir / MANIFEST_NAME
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2))
    os.chmod(manifest_path, 0o600)

    _write_latest(dest, run_dir, manifest)
    if problems:
        # A failed backup must never trim older good runs: the fresh snapshot is
        # incomplete, so pruning intact history could leave *no* usable restore
        # point at all. Keep every existing run and record why we skipped.
        manifest["removed_old_runs"] = []
        manifest["retention_skipped"] = "backup_failed"
    else:
        manifest["removed_old_runs"] = _apply_retention(dest, keep_days=keep_days, keep=run_dir)
    return manifest


def _write_latest(dest: Path, run_dir: Path, manifest: dict[str, Any]) -> None:
    latest = {"created_at": manifest["created_at"], "path": str(run_dir), "ok": manifest["ok"]}
    latest_path = dest / LATEST_NAME
    temporary = latest_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(latest, ensure_ascii=False, sort_keys=True))
    os.chmod(temporary, 0o600)
    os.replace(temporary, latest_path)


def _validated_keep_days(value: float) -> float:
    """Reject retention windows that would delete everything or never prune.

    A retention window must be a finite number of days strictly greater than
    zero. Anything else turns the cutoff (``now - keep_days*86400``) into a
    value that silently defeats the intent:

      * ``<= 0``  -> cutoff lands at/after *now*, so every existing backup looks
                     "old" and a single run wipes the whole history;
      * ``NaN``   -> ``mtime < cutoff`` is always False, so retention silently
                     never prunes and the disk fills up;
      * ``+inf``  -> cutoff is ``-inf`` and every backup is deleted;
      * ``-inf``  -> cutoff is ``+inf`` and nothing is ever deleted.

    Raise instead of letting any of these reach ``shutil.rmtree``.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"keep_days must be a number, got {value!r}") from None
    if not math.isfinite(number) or number <= 0:
        raise ValueError(
            f"invalid retention window keep_days={value!r}; must be a finite number "
            "of days greater than zero (refusing to prune on an invalid window)"
        )
    return number


def _apply_retention(dest: Path, *, keep_days: float, keep: Path) -> list[str]:
    # Defence in depth: never prune on an invalid window, even if a caller
    # bypassed the CLI validation in main(). A <=0 / NaN / inf keep_days would
    # otherwise delete every prior backup in one run.
    keep_days = _validated_keep_days(keep_days)
    cutoff = datetime.now(UTC).timestamp() - keep_days * 86400
    removed: list[str] = []
    for child in sorted(dest.iterdir()):
        if child == keep or not child.is_dir():
            continue
        if not (child / MANIFEST_NAME).is_file():
            continue  # not one of our run directories; never touch unrelated content
        if child.stat().st_mtime < cutoff:
            shutil.rmtree(child)
            removed.append(child.name)
    return removed


def verify_backup(run_dir: Path, *, restore_into: Path | None = None) -> dict[str, Any]:
    manifest_path = run_dir / MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text())
    problems: list[str] = []
    for entry in manifest["files"]:
        path = run_dir / entry["relative_path"]
        if not path.is_file():
            problems.append(f"{entry['relative_path']}: missing")
            continue
        if _sha256_file(path) != entry["sha256"]:
            problems.append(f"{entry['relative_path']}: sha256 mismatch")
        if entry["kind"] == "sqlite":
            try:
                with closing(sqlite3.connect(str(path))) as db:
                    actual = _integrity_check(db)
            except sqlite3.Error as exc:
                actual = f"error:{exc}"
            if actual != entry["integrity_check"]:
                problems.append(
                    f"{entry['relative_path']}: integrity_check now {actual!r}, "
                    f"was {entry['integrity_check']!r}"
                )
    if restore_into is not None:
        problems.extend(_restore_trial(run_dir, manifest, restore_into))
    return {"ok": not problems, "problems": problems, "manifest": manifest}


def _restore_trial(run_dir: Path, manifest: dict[str, Any], restore_into: Path) -> list[str]:
    restore_into.mkdir(mode=0o700, parents=True, exist_ok=True)
    if any(restore_into.iterdir()):
        return [f"--restore-into {restore_into} is not empty"]
    problems: list[str] = []
    for entry in manifest["files"]:
        source = run_dir / entry["relative_path"]
        target = restore_into / entry["relative_path"]
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        os.chmod(target, 0o600)
        if entry["kind"] == "sqlite":
            try:
                with closing(sqlite3.connect(str(target))) as db:
                    _integrity_check(db)
            except sqlite3.Error as exc:
                problems.append(f"restored {entry['relative_path']}: {exc}")
    return problems


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)

    backup_parser = sub.add_parser("backup", help="snapshot every *.db plus config.json")
    backup_parser.add_argument("dest", nargs="?", type=Path, default=None)
    backup_parser.add_argument("--data-root", type=Path, default=None)
    backup_parser.add_argument("--config-root", type=Path, default=None)
    backup_parser.add_argument("--keep-days", type=float, default=None)
    backup_parser.add_argument("--include-keys", action="store_true")

    verify_parser = sub.add_parser("verify", help="re-check sha256 + integrity_check")
    verify_parser.add_argument("run_dir", type=Path)
    verify_parser.add_argument("--restore-into", type=Path, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    if args.action == "backup":
        home = _default_home()
        data_root = args.data_root or Path(
            os.environ.get("JARVIS_DATA_ROOT", str(home / "loop-data"))
        )
        config_root = args.config_root or home
        dest = args.dest or Path(os.environ.get("JARVIS_BACKUP_DIR", str(home / "backups")))
        keep_days = args.keep_days
        if keep_days is None:
            raw_keep = os.environ.get("JARVIS_BACKUP_KEEP", str(DEFAULT_KEEP_DAYS))
            try:
                keep_days = float(raw_keep)
            except ValueError:
                print(
                    f"错误：JARVIS_BACKUP_KEEP={raw_keep!r} 不是数字，已拒绝运行。",
                    file=sys.stderr,
                )
                return 1
        try:
            keep_days = _validated_keep_days(keep_days)
        except ValueError as exc:
            # Fail closed: never let an invalid window reach the prune step.
            print(f"错误：保留窗口无效——{exc}", file=sys.stderr)
            return 1
        if keep_days < 2:
            # MINOR (independent review 2026-10-23): the old backup_mind_db.sh
            # read JARVIS_BACKUP_KEEP as a backup *count* ("keep the last N
            # files"); this tool reads the same variable name as a *day*
            # count. An old deployment's small count (e.g. 1 or 2, meaning
            # "keep a couple of recent backups") now silently means "delete
            # anything older than a day or two" -- flag it instead of pruning
            # someone's whole backup history on a units mismatch.
            print(
                f"警告：--keep-days/JARVIS_BACKUP_KEEP={keep_days} 天——"
                "该变量语义已从“保留份数”改为“保留天数”，数值很小时请确认这确实是"
                "你想要的保留天数，不是沿用旧脚本的份数设置。",
                file=sys.stderr,
            )
        if not data_root.is_dir():
            print(f"找不到数据根：{data_root}", file=sys.stderr)
            return 1
        result = run_backup(
            data_root=data_root,
            config_root=config_root,
            dest=dest,
            keep_days=keep_days,
            include_keys=args.include_keys,
        )
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0 if result["ok"] else 1

    result = verify_backup(args.run_dir, restore_into=args.restore_into)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
