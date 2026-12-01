#!/usr/bin/env python3
"""Remove JARVIS acceptance turns from Sir's web timeline. Dry-run by default.

Sir's web transcript lives in ``<data-root>/engine-home/state.db`` (SQLite),
table ``messages`` (``id INTEGER PRIMARY KEY AUTOINCREMENT``, ``session_id``
REFERENCES sessions(id), ``role``, ``content``, ``timestamp`` REAL epoch
seconds, plus display/compaction columns). There is no hash chain and no
append-only trigger: the triggers on ``messages`` maintain FTS, display order
and ``message_uid``, so a row can be deleted without breaking a constraint.
What a delete *does* leave behind is derived state, and this script handles or
reports each piece:

* ``messages_fts`` / ``messages_fts_trigram`` -- rebuilt in the same
  transaction (their AFTER DELETE triggers normally suffice; the rebuild makes
  it independent of the trigger's high-water condition).
* ``sessions.message_count`` -- decremented for the affected session.
* ``memory.db`` ``boundaries.cutoff`` -- a *positional* index into the timeline
  list, shifted by the number of deleted rows that sat before it.
* ``memory.db`` ``facts.source_message`` -- only reported (a fact is Sir's
  memory, never silently rewritten by a cleanup).
* ``mind.db`` entries that quote a purged turn -- only reported.

Usage:
    scripts/timeline_purge_selftests.py --data-root /var/lib/jarvis/loop-data
    scripts/timeline_purge_selftests.py --data-root ... --apply --archive-dir /var/lib/jarvis/purge-archive

Stop ``jarvis-web`` (and the daemon, so no turn is appended mid-purge) before
``--apply``. Re-run ``--dry-run`` afterwards: it must list zero turns.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

CST = timezone(timedelta(hours=8))
WINDOW_START = datetime(2026, 10, 28, 11, 0, 0, tzinfo=CST)
WINDOW_END = datetime(2026, 10, 28, 13, 30, 0, tzinfo=CST)
DEFAULT_DATA_ROOT = Path("/var/lib/jarvis/loop-data")

# Every acceptance prompt Sir's timeline must lose, verbatim. Anything else --
# including the three real messages he sent in the same window -- is kept.
EXACT_PROMPTS = frozenset(
    {
        "网页新界面验收，回一句短话",
        "统一入口验收，回一句短话",
        "防火墙启用后自检，回一句短话",
        "安全更新后自检，回一句短话",
        "收尾自检，回一句短话",
        "我的个人运转台地址是什么",
        "股票面板和考公的地址呢",
        "运转台现在运行正常吗",
        "四套系统现在各自运行情况如何",
        "股票面板和考公脑库现在跑着吗",
        "考公脑库在线吗",
        "运转台此刻在服务吗",
    }
)
PREFIX = "（Hermes "
QUARANTINE_PREFIX = "selftest-quarantine-"


@dataclass(frozen=True)
class Turn:
    """One purged pair: the acceptance prompt and the reply right after it."""

    user_id: int
    assistant_id: int | None
    session_id: str
    timestamp: float
    content: str

    def as_report(self) -> dict[str, object]:
        return {
            "user_id": self.user_id,
            "assistant_id": self.assistant_id,
            "session_id": self.session_id,
            "at": datetime.fromtimestamp(self.timestamp, CST).isoformat(),
            "content": self.content,
        }


def is_selftest_prompt(content: object) -> bool:
    """Exact match against the acceptance list, or the (Hermes ...) marker."""
    text = str(content or "").strip()
    return text in EXACT_PROMPTS or text.startswith(PREFIX)


def in_window(timestamp: Any) -> bool:
    try:
        moment = float(timestamp)
    except (TypeError, ValueError):
        return False
    return WINDOW_START.timestamp() <= moment <= WINDOW_END.timestamp()


def _database(root: Path) -> Path:
    return Path(root) / "engine-home" / "state.db"


def _connect(path: Path, *, write: bool = False) -> sqlite3.Connection:
    mode = "rw" if write else "ro"
    connection = sqlite3.connect(f"file:{path}?mode={mode}", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?", (name,)
    ).fetchone()
    return row is not None


def select_turns(database: Path) -> list[Turn]:
    """Acceptance prompts inside the window, each paired with its own reply."""
    database = Path(database)
    if not database.exists():
        return []
    with _connect(database) as db:
        if not _has_table(db, "messages"):
            return []
        columns = {str(row[1]) for row in db.execute("PRAGMA table_info(messages)")}
        if not {"id", "session_id", "role", "content", "timestamp"} <= columns:
            return []
        rows = db.execute(
            "SELECT id, session_id, role, content, timestamp FROM messages "
            "WHERE role IN ('user','assistant') ORDER BY timestamp, id"
        ).fetchall()
    turns: list[Turn] = []
    for index, row in enumerate(rows):
        if row["role"] != "user" or not is_selftest_prompt(row["content"]):
            continue
        if not in_window(row["timestamp"]):
            continue
        reply: int | None = None
        if index + 1 < len(rows):
            following = rows[index + 1]
            if following["session_id"] == row["session_id"] and following["role"] == "assistant":
                reply = int(following["id"])
        turns.append(
            Turn(
                user_id=int(row["id"]),
                assistant_id=reply,
                session_id=str(row["session_id"]),
                timestamp=float(row["timestamp"]),
                content=str(row["content"] or ""),
            )
        )
    return turns


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def archive(database: Path, archive_dir: Path, turns: list[Turn]) -> Path:
    """Copy every involved file aside and record a sha256 manifest first."""
    archive_dir = Path(archive_dir)
    archive_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(archive_dir, 0o700)
    stamp = datetime.now(CST).strftime("%Y%m%dT%H%M%S")
    folder = archive_dir / f"timeline-purge-{stamp}"
    folder.mkdir(mode=0o700)
    manifest: dict[str, object] = {
        "taken_at": datetime.now(CST).isoformat(),
        "source_database": str(database),
        "window": {"from": WINDOW_START.isoformat(), "to": WINDOW_END.isoformat()},
        "planned_turns": [turn.as_report() for turn in turns],
        "files": [],
    }
    files: list[dict[str, object]] = []
    # ``-wal`` carries committed-but-uncheckpointed rows, so it is part of the
    # backup; ``-shm`` is only a shared-memory index and is deliberately skipped.
    for suffix in ("", "-wal"):
        source = Path(str(database) + suffix)
        if not source.is_file():
            continue
        target = folder / source.name
        shutil.copy2(source, target)
        os.chmod(target, 0o600)
        files.append(
            {
                "name": source.name,
                "bytes": target.stat().st_size,
                "sha256": _sha256(target),
                "sha256_original": _sha256(source),
            }
        )
    manifest["files"] = files
    path = folder / "manifest.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(path, 0o600)
    return folder


def _delete_is_blocked(db: sqlite3.Connection) -> str | None:
    """A trigger that aborts DELETE means the store is append-only for us."""
    for row in db.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'"):
        sql = str(row[1] or "")
        if "messages" not in sql or "DELETE" not in sql.upper():
            continue
        if "RAISE(ABORT" in sql.replace(" ", "") or "RAISE (ABORT" in sql:
            return str(row[0])
    return None


def _public_ids(db: sqlite3.Connection) -> list[int]:
    """The timeline list read_timeline builds, as ids in display order."""
    rows = db.execute(
        "SELECT id FROM messages WHERE role IN ('user','assistant') "
        "AND session_id NOT LIKE 'task-%' AND session_id NOT LIKE 'inner-%' "
        "AND session_id NOT LIKE 'selftest-%' "
        "ORDER BY timestamp,id"
    ).fetchall()
    return [int(row[0]) for row in rows]


def _shift_boundaries(root: Path, positions: dict[int, int]) -> dict[str, object]:
    """Move memory.db's positional history cutoff past the removed rows."""
    memory = Path(root) / "memory.db"
    timeline = Path(root) / "timeline.json"
    if not memory.is_file() or not timeline.is_file() or not positions:
        return {"shifted": 0}
    try:
        identity = str(json.loads(timeline.read_text(encoding="utf-8"))["session_id"])
    except (OSError, ValueError, KeyError, TypeError):
        return {"shifted": 0, "error": "timeline_identity_unreadable"}
    report: dict[str, object] = {"shifted": 0}
    connection = sqlite3.connect(str(memory))
    connection.row_factory = sqlite3.Row
    try:
        if not _has_table(connection, "boundaries"):
            return report
        row = connection.execute(
            "SELECT cutoff FROM boundaries WHERE session=?", (identity,)
        ).fetchone()
        if row is None:
            return report
        cutoff = int(row["cutoff"])
        removed_before = sum(1 for index in positions.values() if index < cutoff)
        if removed_before:
            connection.execute(
                "UPDATE boundaries SET cutoff=? WHERE session=?",
                (max(0, cutoff - removed_before), identity),
            )
            connection.commit()
        report.update({"session": identity, "cutoff": cutoff, "removed_before": removed_before})
    finally:
        connection.close()
    return report


def _derived_report(root: Path, turns: list[Turn], ids: list[int]) -> dict[str, object]:
    """What else references these turns; reported, never rewritten."""
    report: dict[str, object] = {}
    memory = Path(root) / "memory.db"
    if memory.is_file() and ids:
        connection = sqlite3.connect(f"file:{memory}?mode=ro", uri=True)
        try:
            if _has_table(connection, "facts"):
                marks = ",".join("?" * len(ids))
                row = connection.execute(
                    f"SELECT count(*) FROM facts WHERE source_message IN ({marks})",
                    [str(item) for item in ids],
                ).fetchone()
                report["memory_facts_sourced_from_turns"] = int(row[0]) if row else 0
        finally:
            connection.close()
    mind = Path(root) / "mind.db"
    if mind.is_file():
        connection = sqlite3.connect(f"file:{mind}?mode=ro", uri=True)
        try:
            if _has_table(connection, "entries"):
                like = "收尾自检，回一句短话"
                row = connection.execute(
                    "SELECT count(*) FROM entries WHERE payload LIKE ?", (f"%{like}%",)
                ).fetchone()
                report["mind_entries_quoting_a_purged_prompt"] = int(row[0]) if row else 0
        finally:
            connection.close()
    trace = Path(root) / "turn_trace"
    if trace.is_dir():
        report["turn_trace_files"] = sum(1 for _ in trace.glob("*.json"))
        report["turn_trace_note"] = (
            "默认 shadow 模式不落正文；若曾开过 JARVIS_TURN_TRACE=on，按文件名(attempt_id)人工核对后删除"
        )
    capture = Path(root) / "capture-requests.flag"
    if capture.is_file():
        report["request_capture"] = (
            "capture-requests.flag 存在：请求原文 JSONL 需人工核对同一 attempt_id"
        )
    return report


def run(root: Path, *, apply: bool = False, archive_dir: Path | None = None) -> dict[str, Any]:
    """Select, report and (only with ``apply``) delete the acceptance turns."""
    root = Path(root)
    database = _database(root)
    turns = select_turns(database)
    ids = [turn.user_id for turn in turns] + [
        turn.assistant_id for turn in turns if turn.assistant_id is not None
    ]
    report: dict[str, Any] = {
        "mode": "apply" if apply else "dry-run",
        "data_root": str(root),
        "database": str(database),
        "database_exists": database.exists(),
        "matched_turns": len(turns),
        "matched_rows": len(ids),
        "turns": [turn.as_report() for turn in turns],
        "window": {"from": WINDOW_START.isoformat(), "to": WINDOW_END.isoformat()},
    }
    if not turns or not apply:
        report["derived"] = _derived_report(root, turns, ids)
        return report
    if archive_dir is None:
        raise ValueError("--archive-dir is required with --apply")

    folder = archive(database, Path(archive_dir), turns)
    report["archive"] = str(folder)

    with _connect(database, write=True) as db:
        blocked = _delete_is_blocked(db)
        if blocked is not None:
            # No existing "mark as test" column: the one mechanism this code
            # base honours is the session prefix, so the rows are moved into a
            # quarantine session instead of being destroyed.
            quarantine = QUARANTINE_PREFIX + datetime.now(CST).strftime("%Y%m%dT%H%M%S")
            db.execute(
                "INSERT OR IGNORE INTO sessions(id, source, started_at) VALUES(?,?,?)",
                (quarantine, "selftest-quarantine", datetime.now(CST).timestamp()),
            )
            marks = ",".join("?" * len(ids))
            moved = db.execute(
                f"UPDATE messages SET session_id=? WHERE id IN ({marks})", [quarantine, *ids]
            ).rowcount
            db.commit()
            report.update(
                {
                    "mode": "quarantine",
                    "blocked_by_trigger": blocked,
                    "quarantined_rows": int(moved),
                    "quarantine_session": quarantine,
                }
            )
            report["derived"] = _derived_report(root, turns, ids)
            return report

        positions = {identity: index for index, identity in enumerate(_public_ids(db))}
        db.execute("BEGIN IMMEDIATE")
        try:
            marks = ",".join("?" * len(ids))
            fresh = db.execute(f"SELECT id FROM messages WHERE id IN ({marks})", ids).fetchall()
            if len(fresh) != len(ids):
                raise RuntimeError("selection changed while purging; nothing deleted")
            db.execute(f"DELETE FROM messages WHERE id IN ({marks})", ids)
            for name in ("messages_fts", "messages_fts_trigram"):
                if _has_table(db, name):
                    try:
                        db.execute(f"INSERT INTO {name}({name}) VALUES('rebuild')")
                    except sqlite3.Error as exc:  # noqa: BLE001 - report, never abort
                        report.setdefault("fts_errors", []).append(f"{name}: {exc}")
            columns = {str(row[1]) for row in db.execute("PRAGMA table_info(sessions)")}
            if "message_count" in columns:
                for turn in turns:
                    removed = 1 + (1 if turn.assistant_id is not None else 0)
                    db.execute(
                        "UPDATE sessions SET message_count=max(0, message_count-?) WHERE id=?",
                        (removed, turn.session_id),
                    )
            db.commit()
        except Exception:
            db.rollback()
            raise
        report["deleted_rows"] = len(ids)
        report["deleted_ids"] = ids
        report["boundaries"] = _shift_boundaries(
            root, {pid: index for pid, index in positions.items() if pid in set(ids)}
        )
    report["derived"] = _derived_report(root, turns, ids)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="timeline_purge_selftests",
        description="删除 Sir 网页 timeline 里的验收测试轮次（默认 dry-run）",
    )
    parser.add_argument(
        "--data-root",
        default=os.environ.get("JARVIS_DATA_ROOT", str(DEFAULT_DATA_ROOT)),
        help=f"JARVIS 数据根（默认 {DEFAULT_DATA_ROOT}）",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只报告，不改数据（默认）")
    mode.add_argument("--apply", action="store_true", help="先归档再删除")
    parser.add_argument("--archive-dir", default=None, help="--apply 时的归档目录")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    args = parser.parse_args(argv)

    apply = bool(args.apply)
    if apply and not args.archive_dir:
        parser.error("--apply 需要 --archive-dir")
    try:
        report = run(Path(args.data_root), apply=apply, archive_dir=args.archive_dir)
    except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
        print(f"清理失败：{exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"数据根 {report['data_root']}（{report['mode']}）")
        print(f"匹配轮次 {report['matched_turns']} 条 / 待删行 {report['matched_rows']}")
        for turn in report["turns"]:
            print(f"  #{turn['user_id']}+{turn['assistant_id']} {turn['at']} {turn['content']}")
        if "archive" in report:
            print(f"归档：{report['archive']}")
        if "deleted_rows" in report:
            print(f"已删除 {report['deleted_rows']} 行")
        if "quarantined_rows" in report:
            print(f"触发器禁止删除，已移入隔离 session：{report['quarantine_session']}")
        derived: dict[str, Any] = report.get("derived") or {}
        if derived:
            print("派生副本：")
            for key, value in derived.items():
                print(f"  {key}: {value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
