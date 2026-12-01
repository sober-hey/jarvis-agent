"""历史回填：只读扫描既有账本，生成候选 Session（不写执行面账本）。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve()
for _candidate in (_HERE.parents[1] / "packaging", _HERE.parents[1] / "src"):
    if str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

import session_registry  # noqa: E402

#: 回填只看近 180 天（待确认参数 见方案附录 A）
BACKFILL_DAYS = 180
TERMINAL = {"done", "failed", "cancelled", "unknown", "archived"}


def _ro(path: Path) -> sqlite3.Connection:
    """Open strictly read-only: the execution ledgers must not change."""
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return bool(row)


def scan_sources(
    root: Path | str | None,
    *,
    company_db: Path | None = None,
    task_db: Path | None = None,
    spine_db: Path | None = None,
    goals_db: Path | None = None,
) -> dict:
    """Read-only scan of the four ledgers; returns ``{"records": [...], "errors": [...]}``."""
    root = Path(root) if root is not None else Path(os.environ.get("JARVIS_DATA_ROOT") or ".")
    since = time.time() - BACKFILL_DAYS * 86400
    records: list[dict[str, Any]] = []
    errors: list[str] = []

    sources = {
        "company_task": (company_db or root / "company" / "company.db", "tasks", "id", "status"),
        "bg_task": (task_db or root / "task-ledger.db", "tasks", "task_id", "state"),
        "spine_run": (spine_db or root / "state" / "spine" / "spine.db", "facts", None, None),
        "goal": (goals_db or root / "goals.db", "goals", "id", "state"),
    }
    for kind, (path, table, id_column, state_column) in sources.items():
        if not Path(path).exists():
            continue
        try:
            db = _ro(Path(path))
            try:
                if not _table_exists(db, table):
                    continue
                if kind == "spine_run":
                    # spine 的 run 是投影：这里只按 facts 计数，不重放（脚本不解释纯核）。
                    rows = db.execute(
                        "SELECT seq, at FROM facts WHERE type LIKE '%run%' LIMIT 500"
                    ).fetchall()
                    for row in rows:
                        records.append(
                            {
                                "source": kind,
                                "id": str(row[0]),
                                "title": f"spine run {row[0]}",
                                "created_at": _as_time(row[1]),
                                "channel": "spine",
                            }
                        )
                    continue
                columns = {info[1] for info in db.execute(f"PRAGMA table_info({table})")}
                title_column = (
                    "title" if "title" in columns else ("text" if "text" in columns else None)
                )
                created_column = "created_at" if "created_at" in columns else None
                select = [id_column]
                if title_column:
                    select.append(title_column)
                if created_column:
                    select.append(created_column)
                if state_column and state_column in columns:
                    select.append(state_column)
                rows = db.execute(f"SELECT {','.join(select)} FROM {table} LIMIT 2000").fetchall()
                for row in rows:
                    item = dict(zip(select, row, strict=False))
                    state = str(item.get(state_column) or "")
                    if state in TERMINAL:
                        continue
                    created = _as_time(item.get("created_at")) if created_column else 0.0
                    if created and created < since:
                        continue
                    records.append(
                        {
                            "source": kind,
                            "id": str(item[id_column]),
                            "title": str(item.get(title_column) or item[id_column])[:120],
                            "created_at": created,
                            "channel": kind,
                        }
                    )
            finally:
                db.close()
        except Exception as exc:  # noqa: BLE001 - 单库失败只计入报告
            errors.append(f"{kind}: {type(exc).__name__}")
    return {"records": records, "errors": errors}


def _as_time(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number / 1000 if number > 1e11 else number


def cluster_candidates(records: list[dict], *, project_map: dict) -> list[dict]:
    """Group records into one candidate Session per project keyword hit (unmatched stay unassigned)."""
    candidates: dict[str, dict] = {}
    for record in records:
        target = None
        haystack = f"{record.get('title', '')} {record.get('id', '')}"
        for project, keywords in (project_map or {}).items():
            for keyword in keywords:
                if keyword and keyword in haystack:
                    target = project
                    break
            if target:
                break
        if target is None:
            candidates.setdefault(
                "__unassigned__", {"title": "未归属", "records": [], "unassigned": True}
            )
            candidates["__unassigned__"]["records"].append(record)
            continue
        entry = candidates.setdefault(target, {"title": target, "records": [], "unassigned": False})
        entry["records"].append(record)
    out = []
    for key, entry in candidates.items():
        out.append({**entry, "task_count": len(entry["records"]), "key": key})
    out.sort(key=lambda item: item["task_count"], reverse=True)
    return out


def write_backfill(
    root: Path | str | None,
    candidates: list[dict],
    *,
    dry_run: bool = True,
    actor: str = "backfill",
) -> dict:
    """Create Sessions and refs for the candidates; ``dry_run`` only prints."""
    if dry_run:
        for candidate in candidates:
            print(f"[dry-run] {candidate['title']}: {candidate['task_count']} 条")
        return {"created": 0, "refs": 0, "sessions": [c["title"] for c in candidates]}
    reg = session_registry.open_registry(root)
    created = 0
    refs = 0
    for candidate in candidates:
        if candidate.get("unassigned"):
            continue
        sid = reg.create(title=candidate["title"][:60], kind="project", actor=actor)
        created += 1
        for record in candidate["records"]:
            reg.add_ref(sid, record["source"], record["id"], method="backfill", actor=actor)
            refs += 1
    report = backfill_report(root, candidates)
    _write_report(root, report)
    return {"created": created, "refs": refs, "sessions": [c["title"] for c in candidates]}


def backfill_report(root: Path | str | None, candidates: list[dict]) -> dict:
    unassigned = sum(c["task_count"] for c in candidates if c.get("unassigned"))
    return {
        "sessions": [{"title": c["title"], "task_count": c["task_count"]} for c in candidates],
        "unassigned": unassigned,
        "at": time.time(),
    }


def _write_report(root: Path | str | None, report: dict) -> None:
    base = session_registry.session_data_root(root) / "state" / "session"
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = base / "backfill_report.json"
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.chmod(temp, 0o600)
    os.replace(temp, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--project-map", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    project_map = {}
    if args.project_map:
        project_map = json.loads(args.project_map.read_text(encoding="utf-8"))
    scanned = scan_sources(args.root)
    candidates = cluster_candidates(scanned["records"], project_map=project_map)
    result = write_backfill(args.root, candidates, dry_run=not args.apply)
    print(
        json.dumps(
            {"scanned": len(scanned["records"]), "errors": scanned["errors"], **result},
            ensure_ascii=False,
        )
    )
    return 0


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


if __name__ == "__main__":
    raise SystemExit(main())
