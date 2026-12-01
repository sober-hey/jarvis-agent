#!/usr/bin/env python3
"""一次性运维工具（internal-split P4）：把 task-ledger.db 里的内部单**复制**到 internal-ledger.db。

只复制、只追加、绝不删行：

* 复制 ``tasks`` 及其四张子表（``task_revisions`` / ``task_attempts`` / ``task_events`` /
  ``task_effects``）到新库，保留原 ``task_id`` 与 ``task_events.id``；
* 在旧账本给每条已复制的单追加一条 ``migrated_to_internal`` 事件；
* 仍非终态（``queued`` / ``waiting_sir`` / ``waiting_ceo``）的单在旧账本走合法边置
  ``cancelled``（``error='migrated_to_internal'``）；
* ``state=running`` 的单整条跳过（复制会让两本账各有一份“在跑”的同一单，状态必然分叉）；
* ``company.db`` 只读统计，不改任何行；``outreach.db`` 完全不碰。

幂等：第二次 ``--apply`` 的所有计数为 0。``--dry-run``（默认）只读、不建库、不写文件。

退出码：0 = ok；1 = 旧账本不存在；2 = ok=False（有 running 单、撞号或复制失败）。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

_HERE = Path(__file__).resolve()
_REPO = next(p for p in _HERE.parents if (p / "packaging/site_paths.py").is_file())
# 只**追加**、不插到前面：packaging/ 里有一个 jarvis.py 模块，一旦抢在
# src/（真正的 jarvis 包）之前，`import jarvis.spine`（spine_cards 需要）就会
# ModuleNotFoundError: 'jarvis' is not a package。迁移脚本只借用 packaging 的
# channel_policy/task_ledger 与 scripts 的 backup_data，不需要抢路径优先级。
sys.path.append(str(_REPO / "scripts"))
sys.path.append(str(_REPO / "packaging"))

import channel_policy  # noqa: E402
import task_ledger as ledger_module  # noqa: E402
from backup_data import backup_sqlite  # noqa: E402

TABLES = ("task_revisions", "task_attempts", "task_events", "task_effects")
TERMINAL = frozenset({"done", "failed", "cancelled", "superseded"})
CANCELLABLE = frozenset({"queued", "waiting_sir", "waiting_ceo"})
EVENT = "migrated_to_internal"


def _paths(root: Path) -> tuple[Path, Path]:
    old = Path(os.environ.get("JARVIS_TASK_LEDGER_DB") or (root / "task-ledger.db"))
    new = Path(os.environ.get("JARVIS_INTERNAL_LEDGER_DB") or (root / "internal-ledger.db"))
    return old, new


def _insert(db, table: str, row) -> int:
    cols = list(row.keys())
    sql = f"INSERT OR IGNORE INTO {table} ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})"
    return db.execute(sql, tuple(row[c] for c in cols)).rowcount


def _existing(conn, task_id: str):
    if conn is None:
        return None
    return conn.execute("SELECT origin_ref FROM tasks WHERE task_id=?", (task_id,)).fetchone()


class _nullctx:
    def __init__(self, value):
        self.value = value

    def __enter__(self):
        return self.value

    def __exit__(self, *exc):
        return False


def migrate(data_root, *, apply: bool = False, now: float | None = None, report_out=None) -> dict:
    root = Path(data_root)
    moment = time.time() if now is None else float(now)
    old_path, new_path = _paths(root)
    counts = {
        "internal_tasks": 0,
        "copied_tasks": 0,
        "skipped_tasks": 0,
        "copied_rows": {t: 0 for t in ("tasks",) + TABLES},
        "events_appended": 0,
        "cancelled": 0,
        "skipped_running": 0,
    }
    report = {
        "mode": "apply" if apply else "dry-run",
        "data_root": str(root),
        "backup_dir": None,
        "ledger_paths": {
            "old": str(old_path),
            "new": str(new_path),
            "old_exists": old_path.exists(),
        },
        "company_db": {"present": False, "system_tasks": None, "action": "left_unchanged"},
        "counts": counts,
        "skipped": [],
        "warnings": [],
        "ok": True,
    }
    if not old_path.exists():
        report["ok"] = False
        report["warnings"].append("task-ledger.db 不存在")
        if report_out is not None:
            report_out(report)
        return report
    if apply:  # 先备份再写；备份失败直接上抛（整体中止）
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        bdir = root / "backups" / f"internal-split-{stamp}"
        bdir.mkdir(parents=True, exist_ok=True)
        backup_sqlite(old_path, bdir / old_path.name)
        if new_path.exists():
            backup_sqlite(new_path, bdir / new_path.name)
        report["backup_dir"] = str(bdir)

    old = ledger_module.TaskLedger(old_path, readonly=not apply)
    if apply:
        new = ledger_module.TaskLedger(new_path, readonly=False)
    elif new_path.exists():
        new = ledger_module.TaskLedger(new_path, readonly=True)
    else:
        new = None

    with old.connection() as odb:
        rows = odb.execute("SELECT * FROM tasks").fetchall()
    internal = [r for r in rows if channel_policy.audience_of_task(r) == "internal"]
    counts["internal_tasks"] = len(internal)

    def _new_conn():
        return new.connection() if new is not None else _nullctx(None)

    for task in internal:
        tid = task["task_id"]
        state = task["state"]
        if state == "running":
            counts["skipped_running"] += 1
            report["skipped"].append(
                {"task_id": tid, "state": state, "reason": "state_running_requires_pool_stop"}
            )
            continue
        with _new_conn() as ndb:
            hit = _existing(ndb, tid)
        if hit is not None:
            reason = (
                "already_exists" if hit["origin_ref"] == task["origin_ref"] else "task_id_collision"
            )
            counts["skipped_tasks"] += 1
            report["skipped"].append({"task_id": tid, "state": state, "reason": reason})
            continue
        with old.connection() as odb:
            groups = {
                t: odb.execute(f"SELECT * FROM {t} WHERE task_id=?", (tid,)).fetchall()
                for t in TABLES
            }
        if apply:
            try:
                with new.transaction() as ndb:
                    counts["copied_rows"]["tasks"] += _insert(ndb, "tasks", task)
                    for t in TABLES:
                        for r in groups[t]:
                            n = _insert(ndb, t, r)
                            counts["copied_rows"][t] += n
                            if n == 0 and t == "task_events":
                                report["warnings"].append(f"event id already used: {r['id']}")
            except sqlite3.Error as exc:
                counts["skipped_tasks"] += 1
                report["skipped"].append({"task_id": tid, "state": state, "reason": "copy_failed"})
                report["warnings"].append(f"{tid}: copy_failed {exc}")
                continue
        counts["copied_tasks"] += 1
        if apply:
            try:
                with old.transaction() as odb:
                    seen = odb.execute(
                        "SELECT 1 FROM task_events WHERE task_id=? AND event=? LIMIT 1",
                        (tid, EVENT),
                    ).fetchone()
                    if not seen:
                        odb.execute(
                            "INSERT INTO task_events(task_id,revision,event,payload,at) "
                            "VALUES(?,?,?,?,?)",
                            (
                                tid,
                                int(task["revision"] or 1),
                                EVENT,
                                json.dumps({"to": "internal-ledger.db", "mode": report["mode"]}),
                                moment,
                            ),
                        )
                        counts["events_appended"] += 1
                    if state in CANCELLABLE:
                        old._transition(odb, tid, "cancelled", EVENT)
                        odb.execute("UPDATE tasks SET error=? WHERE task_id=?", (EVENT, tid))
                        counts["cancelled"] += 1
            except ledger_module.InvalidTransition:
                report["skipped"].append(
                    {"task_id": tid, "state": state, "reason": "unknown_state"}
                )
        elif state in CANCELLABLE:
            counts["cancelled"] += 1  # dry-run 只预估

    # company.db：只读统计，不改（依据见 HANDOFF_P4「迁移结论」）
    cpath = Path(os.environ.get("JARVIS_COMPANY_DB") or (root / "company.db"))
    if cpath.exists():
        report["company_db"]["present"] = True
        try:
            conn = sqlite3.connect(cpath.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
            report["company_db"]["system_tasks"] = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE source_channel='system'"
            ).fetchone()[0]
            conn.close()
        except sqlite3.Error as exc:
            report["warnings"].append(f"company.db 只读统计失败：{exc}")

    report["ok"] = counts["skipped_running"] == 0 and not any(
        s["reason"] in {"task_id_collision", "copy_failed"} for s in report["skipped"]
    )
    if counts["skipped_running"]:
        report["warnings"].append("存在 running 单：先停内部池再重跑")
    if report_out is not None:
        report_out(report)
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--data-root", required=True, type=Path)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    report = migrate(args.data_root, apply=args.apply)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report["ledger_paths"]["old_exists"]:
        return 1
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
