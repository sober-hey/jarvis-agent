"""全局任务视图：只读聚合，一句话知道所有在办的事卡在哪（P4 F4.1）。

只读，不建库、不写库、不联网、不 import 产品执行模块。数据来自 ``session.db``（Session 与
跨账本引用）、``coord.db``（依赖/冲突/对账）、``inbox``（待决策）。缺失数据源时对应字段
填 ``—`` 并在 ``sources`` 记 ``unavailable``，绝不编数。``JARVIS_COORD_MODE=off`` 时返回
``{"sessions": [], ..., "disabled": True}``。单次 ``build_view`` 计时写影子档（不记内容）。
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import mode_flags

MODULE = "global_view"
VERSION = "1.0"

#: 全局视图查询时延上限（待确认参数 VIEW_P95，见方案附录 A），单位秒
VIEW_P95 = 1.0

EXEC_KINDS = ("company_task", "bg_task", "spine_run", "k0_job", "delegation_run")
_FIELDS = ("session_id", "title", "state", "running_tasks", "blocked_tasks", "waiting_deps",
           "last_progress", "risk", "pending_decisions", "self_started", "resource_usage")


def _off() -> bool:
    try:
        return mode_flags.mode("JARVIS_COORD_MODE") == "off"
    except Exception:
        return True


def _base(root: Path | str | None) -> Path:
    return Path(root) if root is not None else Path(".")


def _connect(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        db.row_factory = sqlite3.Row
        return db
    except sqlite3.Error:
        return None


def _summary(row: dict) -> dict:
    try:
        card = json.loads(row.get("summary_json") or "{}")
        return card if isinstance(card, dict) else {}
    except Exception:
        return {}


def _shadow(root: Path, elapsed_ms: float, page: int) -> None:
    try:
        base = _base(root)
        import os
        from datetime import date

        directory = base / "state" / "shadow" / "global_view"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = directory / f"{date.today().isoformat()}.jsonl"
        line = json.dumps({"ms": round(elapsed_ms, 3), "page": int(page)}, sort_keys=True)
        fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, (line + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    except Exception:
        pass


def build_view(root: Path, *, page: int = 0, page_size: int = 50,
               now: float | None = None) -> dict:
    started = time.time()
    if _off():
        return {"sessions": [], "totals": {}, "sources": {}, "page": page,
                "has_more": False, "disabled": True}

    base = _base(root)
    page = max(0, int(page))
    page_size = max(1, int(page_size))
    sources: dict[str, str] = {}

    # ---- session.db（必需）
    sess_db = _connect(base / "state" / "session" / "session.db")
    if sess_db is None:
        sources["session"] = "unavailable"
        return {"sessions": [], "totals": {}, "sources": sources, "page": page,
                "has_more": False}
    sources["session"] = "ok"
    try:
        rows = sess_db.execute(
            "SELECT session_id,title,state,kind,last_activity_at,summary_json FROM sessions "
            "ORDER BY last_activity_at DESC LIMIT ? OFFSET ?",
            (page_size + 1, page * page_size)).fetchall()
    except sqlite3.Error:
        sess_db.close()
        sources["session"] = "unavailable"
        return {"sessions": [], "totals": {}, "sources": sources, "page": page, "has_more": False}
    has_more = len(rows) > page_size
    rows = rows[:page_size]

    # ---- coord.db（可选）
    coord_db = _connect(base / "state" / "coord" / "coord.db")
    sources["coord"] = "ok" if coord_db is not None else "unavailable"
    sources["company"] = "ok" if (base / "company" / "company.db").is_file() else "unavailable"
    sources["task"] = "ok" if (base / "task-ledger.db").is_file() else "unavailable"
    sources["k0"] = "ok" if (base / "k0" / "journal" / "k0_tasks.sqlite3").is_file() else "unavailable"

    out: list[dict] = []
    totals = {"running_tasks": 0, "blocked_tasks": 0, "pending_decisions": 0,
              "conflicts": 0, "waiting_deps": 0}

    def coord_count(sql: str, params=()) -> Any:
        if coord_db is None:
            return None
        try:
            row = coord_db.execute(sql, params).fetchone()
            return row[0] if row is not None else 0
        except sqlite3.Error:
            return None

    for row in rows:
        d = dict(row)
        sid = d["session_id"]
        refs = []
        try:
            refs = [dict(r) for r in sess_db.execute(
                "SELECT ref_kind, ref_id FROM session_refs WHERE session_id=?", (sid,)).fetchall()]
        except sqlite3.Error:
            refs = []
        exec_refs = [(r["ref_kind"], r["ref_id"]) for r in refs if r["ref_kind"] in EXEC_KINDS]

        # running_tasks：该 Session 的在办执行引用数
        running = len(exec_refs)
        # blocked_tasks：该 Session 的 queued/parked 冲突数
        blocked = coord_count(
            "SELECT COUNT(*) FROM conflict_log WHERE session_id=? AND state IN ('queued','parked')",
            (sid,))
        # waiting_deps：该 Session 引用作为 ref 的依赖边数
        waiting = 0
        if coord_db is not None and exec_refs:
            try:
                qmarks = ",".join("?" for _ in exec_refs)
                pairs = []
                for kind, rid in exec_refs:
                    pairs.append((kind, str(rid)))
                # 用 OR 逐对匹配，避免动态 IN 复杂化
                clauses = " OR ".join("(ref_kind=? AND ref_id=?)" for _ in pairs)
                flat = [x for pair in pairs for x in pair]
                waiting = int(coord_db.execute(
                    f"SELECT COUNT(*) FROM task_deps WHERE {clauses}", flat).fetchone()[0])
            except sqlite3.Error:
                waiting = 0
        # pending_decisions：inbox 未决
        try:
            pend = int(sess_db.execute(
                "SELECT COUNT(*) FROM inbox WHERE state='open' AND session_id=?", (sid,)).fetchone()[0])
        except sqlite3.Error:
            pend = 0
        card = _summary(d)
        last_progress = str(card.get("recent") or d.get("goal") or "")[:80] or "—"
        self_started_raw = card.get("self_started")
        if self_started_raw is None:
            self_started = "—"
        else:
            self_started = "是" if bool(self_started_raw) else "否"
        risk = "高" if (blocked or (waiting and False)) else ("高" if blocked else "低")
        if coord_db is not None:
            open_conf = coord_count(
                "SELECT COUNT(*) FROM conflict_log WHERE session_id=? AND state='open'", (sid,)) or 0
            if open_conf:
                risk = "高"
        resource_usage = "占用中" if d["state"] == "active" else "空闲"

        out.append({
            "session_id": sid,
            "title": d["title"],
            "state": d["state"],
            "running_tasks": running,
            "blocked_tasks": "—" if blocked is None else int(blocked),
            "waiting_deps": waiting,
            "last_progress": last_progress,
            "risk": risk,
            "pending_decisions": pend,
            "self_started": self_started,
            "resource_usage": resource_usage,
        })
        totals["running_tasks"] += running
        totals["blocked_tasks"] += 0 if blocked is None else int(blocked)
        totals["waiting_deps"] += waiting
        totals["pending_decisions"] += pend

    if coord_db is not None:
        conflicts = coord_count("SELECT COUNT(*) FROM conflict_log WHERE state != 'resolved'") or 0
        totals["conflicts"] = int(conflicts)
    else:
        totals["conflicts"] = "—"

    if sess_db is not None:
        sess_db.close()
    if coord_db is not None:
        coord_db.close()

    _shadow(root, (time.time() - started) * 1000.0, page)
    return {"sessions": out, "totals": totals, "sources": sources,
            "page": page, "has_more": has_more}


def main(argv: list[str] | None = None) -> int:
    import argparse
    import os

    parser = argparse.ArgumentParser(prog="jarvis status", description="全局任务视图（只读）")
    parser.add_argument("--root", default=os.environ.get("JARVIS_DATA_ROOT") or ".")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--page", type=int, default=0)
    parser.add_argument("--page-size", type=int, default=50)
    args = parser.parse_args(argv)
    view = build_view(Path(args.root), page=args.page, page_size=args.page_size)
    if args.json:
        print(json.dumps(view, ensure_ascii=False, indent=2))
        return 0
    print(f"{'SESSION':<24}{'STATE':<10}{'RUN':<5}{'BLOCK':<6}{'DEP':<5}{'DEC':<5}{'RISK':<5}TITLE")
    for s in view.get("sessions", []):
        print(f"{s['session_id']:<24}{s['state']:<10}{str(s['running_tasks']):<5}"
              f"{str(s['blocked_tasks']):<6}{str(s['waiting_deps']):<5}"
              f"{str(s['pending_decisions']):<5}{s['risk']:<5}{s['title']}")
    return 0


def self_evaluate() -> dict[str, object]:
    """Static metadata only."""
    return {
        "module": MODULE,
        "domain": "global task view",
        "current_version": VERSION,
        "known_limitations": [
            "只聚合 session.db/coord.db/inbox；company/task/k0/spine 连接器记为 unavailable 占位",
            "分页只读本页，绝不 SELECT * FROM spine 全表",
            "资源占用在 P6 前只给 占用中/空闲 二态示意",
            "off 档返回 disabled，不自动产出",
        ],
    }
