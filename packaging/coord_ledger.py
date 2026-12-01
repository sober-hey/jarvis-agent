"""coord.db 底座：依赖图 / 文件租约 / 冲突记录 / 共享黑板 / 结果未知对账（P4 交付，默认 off）。

依赖图、租约、冲突、黑板、对账全部落独立库 ``DATA/state/coord/coord.db``（不写 spine，
spine 只能单进程写，见裁决 D-P4-2/MP4-1/MP4-2）。每次写新开连接 + BEGIN IMMEDIATE + 有界重试，
由 ``ledger_base.EventLedger`` 提供。全部方法受开关 ``JARVIS_COORD_MODE`` 控制，``off`` 时只读方法
返回空、写方法直返 None/不拦，保证 ``shadow``/``off`` 不改变对外行为。
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

import mode_flags
from ledger_base import Change, Conflict, EventLedger

MODULE = "coord_ledger"
VERSION = "1.0"

MODE_FLAG = "JARVIS_COORD_MODE"

#: 待确认参数 任务被 parked（冲突等待）的最长容忍时间（秒）；超过即按 proceed 超时放行，
#: 避免任务因冲突判定/CEO 失联被永久卡死。建议初值 1800（30 分钟）。
COORD_PARK_MAX_S = 1800.0

#: coord_events.type 允许值（不许自造，新增要改 00 §5.3 同类表并登记）
EVENT_TYPES = (
    "dep.added", "dep.removed", "dep.blocked", "dep.released",
    "lease.acquired", "lease.renewed", "lease.released", "lease.expired",
    "conflict.raised", "conflict.queued", "conflict.parked", "conflict.resolved",
    "board.posted", "board.plan_change_requested",
    "recon.opened", "recon.resolved", "recon.escalated",
    "priority.scored",
)

TRIGGER_RULES = ("all_success", "all_done")
_CONFLICT_KINDS = ("resource", "target", "schedule", "result")
_CONFLICT_STATES = ("open", "queued", "parked", "resolved")
_BOARD_KINDS = ("artifact", "contract", "problem", "plan_change")
_RECON_STATES = ("pending", "resolved", "to_sir")
_TERMINAL_OK = "done"
_FAILED_STATES = ("failed", "unknown", "cancelled", "canceled")
_TERMINAL_ANY = ("done", "failed", "unknown", "cancelled", "canceled", "skipped")


DDL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS coord_events (
  seq        INTEGER PRIMARY KEY AUTOINCREMENT,
  at         REAL NOT NULL,
  actor      TEXT NOT NULL,
  type       TEXT NOT NULL,
  session_id TEXT,
  idem_key   TEXT,
  body       TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS coord_events_idem ON coord_events(idem_key) WHERE idem_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS coord_events_by_session ON coord_events(session_id, seq);

CREATE TABLE IF NOT EXISTS task_deps (
  ref_kind          TEXT NOT NULL,
  ref_id            TEXT NOT NULL,
  depends_on_kind   TEXT NOT NULL,
  depends_on_id     TEXT NOT NULL,
  trigger_rule      TEXT NOT NULL DEFAULT 'all_success'
                      CHECK (trigger_rule IN ('all_success','all_done')),
  created_by        TEXT NOT NULL DEFAULT '',
  created_at        REAL NOT NULL,
  PRIMARY KEY (ref_kind, ref_id, depends_on_kind, depends_on_id)
);
CREATE INDEX IF NOT EXISTS task_deps_by_upstream ON task_deps(depends_on_kind, depends_on_id);

CREATE TABLE IF NOT EXISTS path_leases (
  lease_id     TEXT PRIMARY KEY,
  path         TEXT NOT NULL,
  mode         TEXT NOT NULL CHECK (mode IN ('exclusive','shared')),
  owner_ref    TEXT NOT NULL,
  session_id   TEXT,
  fencing      INTEGER NOT NULL,
  acquired_at  REAL NOT NULL,
  expires_at   REAL NOT NULL,
  released_at  REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS path_leases_one_exclusive
  ON path_leases(path) WHERE mode='exclusive' AND released_at IS NULL;
CREATE INDEX IF NOT EXISTS path_leases_by_path ON path_leases(path, released_at);

CREATE TABLE IF NOT EXISTS lease_counters (
  path         TEXT PRIMARY KEY,
  last_fencing INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS conflict_log (
  conflict_id  TEXT PRIMARY KEY,
  at           REAL NOT NULL,
  kind         TEXT NOT NULL CHECK (kind IN ('resource','target','schedule','result')),
  a_ref        TEXT NOT NULL,
  b_ref        TEXT NOT NULL,
  detail_json  TEXT NOT NULL DEFAULT '{}',
  state        TEXT NOT NULL CHECK (state IN ('open','queued','parked','resolved')),
  session_id   TEXT
);
CREATE INDEX IF NOT EXISTS conflict_log_open ON conflict_log(state, at);

CREATE TABLE IF NOT EXISTS blackboard (
  seq           INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id    TEXT NOT NULL,
  topic         TEXT NOT NULL DEFAULT 'default',
  post_id       TEXT NOT NULL,
  kind          TEXT NOT NULL CHECK (kind IN ('artifact','contract','problem','plan_change')),
  artifact_path TEXT NOT NULL DEFAULT '',
  sha256        TEXT NOT NULL DEFAULT '',
  summary       TEXT NOT NULL DEFAULT '',
  publisher     TEXT NOT NULL,
  hops          INTEGER NOT NULL DEFAULT 0,
  at            REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS blackboard_by_session ON blackboard(session_id, topic, seq);

CREATE TABLE IF NOT EXISTS reconcile_queue (
  ref_kind     TEXT NOT NULL,
  ref_id       TEXT NOT NULL,
  session_id   TEXT,
  reason       TEXT NOT NULL,
  unknown_at   REAL NOT NULL,
  state        TEXT NOT NULL CHECK (state IN ('pending','resolved','to_sir')),
  resolved_at  REAL,
  resolution   TEXT,
  PRIMARY KEY (ref_kind, ref_id)
);
CREATE INDEX IF NOT EXISTS reconcile_queue_pending ON reconcile_queue(state, unknown_at);
"""


# ------------------------------------------------------------------ helpers

def mode() -> str:
    return mode_flags.mode(MODE_FLAG)


def enabled() -> bool:
    return mode() == "on"


def _off() -> bool:
    return mode() == "off"


def data_root(root: Path | str | None = None) -> Path:
    import os

    if root is not None:
        return Path(root)
    return Path(os.environ.get("JARVIS_DATA_ROOT") or ".")


def open_ledger(root: Path | str | None = None, *, readonly: bool = False) -> "CoordLedger":
    base = data_root(root)
    return CoordLedger(base / "state" / "coord" / "coord.db", readonly=readonly)


def new_lease_id() -> str:
    return "l-" + uuid.uuid4().hex[:12]


def new_conflict_id() -> str:
    return "cf-" + uuid.uuid4().hex[:12]


def new_post_id() -> str:
    return "bb-" + uuid.uuid4().hex[:12]


# ------------------------------------------------------------------ ledger

class CoordLedger(EventLedger):
    DDL = DDL
    MIGRATIONS: tuple[tuple[str, str, str], ...] = ()
    EVENTS_TABLE = "coord_events"
    PROJECTIONS = ("task_deps", "path_leases", "lease_counters", "conflict_log",
                   "blackboard", "reconcile_queue")

    def ensure_tables(self, ddl: str) -> None:
        """建额外表（P6 追加表用；D-P6-2）。一次 executescript，全部 IF NOT EXISTS。"""
        with self.connection() as db:
            db.executescript(ddl)

    # ------------------------------------------------------ dependencies

    def add_dep(self, ref: tuple[str, str], upstream: tuple[str, str], *,
                trigger_rule: str = "all_success", created_by: str = "",
                idem_key: str | None = None, now: float | None = None) -> int | None:
        if _off():
            return None
        if trigger_rule not in TRIGGER_RULES:
            raise ValueError(f"invalid trigger_rule {trigger_rule!r}")
        self._reject_cycle(ref, upstream)
        at = time.time() if now is None else float(now)
        key = {"ref_kind": ref[0], "ref_id": str(ref[1]),
               "depends_on_kind": upstream[0], "depends_on_id": str(upstream[1])}
        row = dict(key, trigger_rule=trigger_rule, created_by=created_by, created_at=at)
        return self.write("dep.added", [Change("task_deps", key, row)], actor="deps",
                          idem_key=idem_key or f"dep:{ref}:{upstream}")

    def remove_dep(self, ref: tuple[str, str], upstream: tuple[str, str]) -> int | None:
        if _off():
            return None
        key = {"ref_kind": ref[0], "ref_id": str(ref[1]),
               "depends_on_kind": upstream[0], "depends_on_id": str(upstream[1])}
        return self.write("dep.removed", [Change("task_deps", key, None)], actor="deps")

    def deps_of(self, ref: tuple[str, str]) -> list[dict]:
        return self.read(
            "SELECT * FROM task_deps WHERE ref_kind=? AND ref_id=? ORDER BY created_at",
            (ref[0], str(ref[1])))

    def dependents_of(self, upstream: tuple[str, str]) -> list[dict]:
        return self.read(
            "SELECT * FROM task_deps WHERE depends_on_kind=? AND depends_on_id=? ORDER BY created_at",
            (upstream[0], str(upstream[1])))

    def dep_state(self, ref: tuple[str, str],
                  done_lookup: Callable[[str, str], str]) -> str:
        """返回 ``ready`` / ``waiting`` / ``upstream_failed``。

        ``done_lookup(kind, id)`` 由调用方注入，查对应执行面真实状态（避免跨库读）。
        状态取值：``done`` 视为完成；``failed/unknown/cancelled`` 视为失败；
        其余（含空串、running、pending）视为未完成。
        """
        deps = self.deps_of(ref)
        if not deps:
            return "ready"
        waiting = False
        for dep in deps:
            status = str(done_lookup(dep["depends_on_kind"], dep["depends_on_id"]) or "")
            if dep["trigger_rule"] == "all_success":
                if status in _FAILED_STATES:
                    return "upstream_failed"
                if status != _TERMINAL_OK:
                    waiting = True
            else:  # all_done
                if status not in _TERMINAL_ANY:
                    waiting = True
        return "waiting" if waiting else "ready"

    def _upstream_closure(self, start: tuple[str, str]) -> dict[tuple, tuple | None]:
        """从 start 沿依赖边向上游遍历，返回 {node: parent} 用于找环。"""
        parents: dict[tuple, tuple | None] = {start: None}
        stack = [start]
        while stack:
            node = stack.pop()
            for dep in self.deps_of(node):
                up = (dep["depends_on_kind"], dep["depends_on_id"])
                if up not in parents:
                    parents[up] = node
                    stack.append(up)
        return parents

    def _reject_cycle(self, ref: tuple[str, str], upstream: tuple[str, str]) -> None:
        if ref == upstream:
            raise Conflict(f"dependency_cycle:{ref}->{ref}")
        parents = self._upstream_closure(upstream)
        if ref in parents:
            # 重建环路：upstream .. -> ref （再 + ref->upstream 成环）
            chain = [ref]
            node = parents[ref]
            while node is not None:
                chain.append(node)
                node = parents[node]
            # chain 是 ref..upstream 的逆序；补回 upstream->ref 边
            path = "->".join(f"{n[0]}:{n[1]}" for n in reversed(chain))
            raise Conflict(f"dependency_cycle:{path}->{ref[0]}:{ref[1]}")

    # ------------------------------------------------------------ leases

    def acquire_lease(self, path: str, mode_: str, *, owner_ref: str,
                      session_id: str | None, ttl_s: float,
                      now: float | None = None) -> dict:
        if _off():
            return {"lease_id": "", "fencing": 0, "expires_at": 0.0, "leased": False}
        if mode_ not in ("exclusive", "shared"):
            raise ValueError(f"invalid lease mode {mode_!r}")
        at = time.time() if now is None else float(now)
        changes: list[Change] = []
        result: dict = {}

        def guard(db) -> None:
            expired = db.execute(
                "SELECT * FROM path_leases WHERE released_at IS NULL AND expires_at<?",
                (at,)).fetchall()
            for row in expired:
                db.execute("UPDATE path_leases SET released_at=? WHERE lease_id=?", (at, row["lease_id"]))
                new_row = dict(row)
                new_row["released_at"] = at
                changes.append(Change("path_leases", {"lease_id": row["lease_id"]}, new_row))
            if mode_ == "exclusive":
                holder = db.execute(
                    "SELECT * FROM path_leases WHERE path=? AND mode='exclusive' AND released_at IS NULL",
                    (path,)).fetchone()
                if holder is not None:
                    raise Conflict(f"lease_busy:{holder['owner_ref']}")
            counter = db.execute("SELECT last_fencing FROM lease_counters WHERE path=?", (path,)).fetchone()
            last = int(counter["last_fencing"]) if counter is not None else 0
            fencing = last + 1
            if counter is not None:
                db.execute("UPDATE lease_counters SET last_fencing=? WHERE path=?", (fencing, path))
            else:
                db.execute("INSERT INTO lease_counters(path,last_fencing) VALUES(?,?)", (path, fencing))
            changes.append(Change("lease_counters", {"path": path}, {"path": path, "last_fencing": fencing}))
            lease_id = new_lease_id()
            expires = at + float(ttl_s)
            row = {"lease_id": lease_id, "path": path, "mode": mode_, "owner_ref": owner_ref,
                   "session_id": session_id, "fencing": fencing, "acquired_at": at,
                   "expires_at": expires, "released_at": None}
            changes.append(Change("path_leases", {"lease_id": lease_id}, row))
            result.update({"lease_id": lease_id, "fencing": fencing,
                           "expires_at": expires, "leased": True})

        self.write("lease.acquired", changes, actor="lease", session_id=session_id, guard=guard)
        return result

    def renew_lease(self, lease_id: str, *, ttl_s: float, now: float | None = None) -> dict:
        if _off():
            return {"lease_id": lease_id, "fencing": 0, "expires_at": 0.0}
        at = time.time() if now is None else float(now)
        changes: list[Change] = []
        result: dict = {}

        def guard(db) -> None:
            row = db.execute("SELECT * FROM path_leases WHERE lease_id=?", (lease_id,)).fetchone()
            if row is None or row["released_at"] is not None:
                raise Conflict(f"lease_not_active:{lease_id}")
            expires = max(float(row["expires_at"]), at) + float(ttl_s)
            db.execute("UPDATE path_leases SET expires_at=? WHERE lease_id=?", (expires, lease_id))
            new_row = dict(row)
            new_row["expires_at"] = expires
            changes.append(Change("path_leases", {"lease_id": lease_id}, new_row))
            result.update({"lease_id": lease_id, "fencing": row["fencing"], "expires_at": expires})

        self.write("lease.renewed", changes, actor="lease", guard=guard)
        return result

    def release_lease(self, lease_id: str, *, now: float | None = None) -> None:
        if _off():
            return
        at = time.time() if now is None else float(now)
        changes: list[Change] = []

        def guard(db) -> None:
            row = db.execute("SELECT * FROM path_leases WHERE lease_id=?", (lease_id,)).fetchone()
            if row is None or row["released_at"] is not None:
                return
            db.execute("UPDATE path_leases SET released_at=? WHERE lease_id=?", (at, lease_id))
            new_row = dict(row)
            new_row["released_at"] = at
            changes.append(Change("path_leases", {"lease_id": lease_id}, new_row))

        self.write("lease.released", changes, actor="lease", guard=guard)

    def current_fencing(self, path: str) -> int:
        rows = self.read("SELECT last_fencing FROM lease_counters WHERE path=?", (path,))
        return int(rows[0]["last_fencing"]) if rows else 0

    def expire_leases(self, *, now: float | None = None) -> int:
        if _off():
            return 0
        at = time.time() if now is None else float(now)
        rows = self.read("SELECT * FROM path_leases WHERE released_at IS NULL AND expires_at<?", (at,))
        count = 0
        for row in rows:
            new_row = dict(row)
            new_row["released_at"] = at
            if self.write("lease.expired", [Change("path_leases", {"lease_id": row["lease_id"]}, new_row)],
                          actor="lease") is not None:
                count += 1
        return count

    # --------------------------------------------------------- conflicts

    def log_conflict(self, kind: str, a_ref: str, b_ref: str, *, detail: Mapping[str, Any],
                     state: str, session_id: str | None = None,
                     idem_key: str | None = None, now: float | None = None) -> int | None:
        if _off():
            return None
        if kind not in _CONFLICT_KINDS:
            raise ValueError(f"invalid conflict kind {kind!r}")
        if state not in _CONFLICT_STATES:
            raise ValueError(f"invalid conflict state {state!r}")
        import json

        cid = new_conflict_id()
        at = time.time() if now is None else float(now)
        row = {"conflict_id": cid, "at": at, "kind": kind, "a_ref": str(a_ref), "b_ref": str(b_ref),
               "detail_json": json.dumps(dict(detail), ensure_ascii=False, sort_keys=True),
               "state": state, "session_id": session_id}
        return self.write("conflict.raised", [Change("conflict_log", {"conflict_id": cid}, row)],
                          actor="conflict", session_id=session_id,
                          idem_key=idem_key or f"cf:{kind}:{a_ref}:{b_ref}")

    def open_conflicts(self) -> list[dict]:
        return self.read("SELECT * FROM conflict_log WHERE state != 'resolved' ORDER BY at")

    def resolve_conflict(self, conflict_id: str, *, resolution: str, now: float | None = None) -> int | None:
        if _off():
            return None
        rows = self.read("SELECT * FROM conflict_log WHERE conflict_id=?", (conflict_id,))
        if not rows:
            return None
        import json

        row = dict(rows[0])
        row["state"] = "resolved"
        detail = {}
        try:
            detail = json.loads(row.get("detail_json") or "{}")
        except Exception:
            detail = {}
        detail["resolution"] = str(resolution)
        detail["resolved_at"] = time.time() if now is None else float(now)
        row["detail_json"] = json.dumps(detail, ensure_ascii=False, sort_keys=True)
        return self.write("conflict.resolved", [Change("conflict_log", {"conflict_id": conflict_id}, row)],
                          actor="conflict", session_id=row.get("session_id"))

    # ------------------------------------------------------------ board

    def post_board(self, session_id: str, *, kind: str, artifact_path: str, sha256: str,
                   summary: str, publisher: str, hops: int = 0, topic: str = "default",
                   idem_key: str | None = None, now: float | None = None) -> int | None:
        if _off():
            return None
        if kind not in _BOARD_KINDS:
            raise ValueError(f"invalid board kind {kind!r}")
        at = time.time() if now is None else float(now)
        post_id = new_post_id()
        row = {"session_id": session_id, "topic": topic, "post_id": post_id, "kind": kind,
               "artifact_path": artifact_path, "sha256": sha256, "summary": str(summary)[:2000],
               "publisher": publisher, "hops": int(hops), "at": at}
        return self._post_board_body(session_id, row, at, idem_key=idem_key)

    def _post_board_body(self, session_id: str, row: dict, at: float,
                         idem_key: str | None = None) -> int | None:
        # blackboard 主键是自增 seq，无法在写事件前预知 key；在写事务 guard 里先应用行、
        # 用 lastrowid 作为投影 key，并把完整行写进事件体（可回放）。
        changes: list[Change] = []
        result: dict = {}

        def guard(db) -> None:
            cur = db.execute(
                "INSERT INTO blackboard(session_id,topic,post_id,kind,artifact_path,sha256,summary,publisher,hops,at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (row["session_id"], row["topic"], row["post_id"], row["kind"], row["artifact_path"],
                 row["sha256"], row["summary"], row["publisher"], row["hops"], row["at"]))
            seq = int(cur.lastrowid)
            full = dict(row)
            full["seq"] = seq
            changes.append(Change("blackboard", {"seq": seq}, full))
            result["seq"] = seq

        self.write("board.posted", changes, actor="board", session_id=session_id, idem_key=idem_key, guard=guard)
        if row["kind"] == "plan_change":
            # 只登记事件，不改任何计划（等主脑裁决）。
            self.write("board.plan_change_requested", [Change("blackboard", {"seq": result["seq"]},
                                                              dict(row, seq=result["seq"]))],
                       actor="board", session_id=session_id)
        return result.get("seq")

    def board_read(self, session_id: str, *, topic: str = "default",
                   after_seq: int = 0, limit: int = 100) -> list[dict]:
        if _off():
            return []
        return self.read(
            "SELECT * FROM blackboard WHERE session_id=? AND topic=? AND seq>? ORDER BY seq LIMIT ?",
            (session_id, topic, int(after_seq), int(limit)))

    # --------------------------------------------------------- reconcile

    def open_reconcile(self, ref: tuple[str, str], *, session_id: str | None,
                       reason: str, now: float | None = None) -> int | None:
        if _off():
            return None
        at = time.time() if now is None else float(now)
        key = {"ref_kind": ref[0], "ref_id": str(ref[1])}
        row = dict(key, session_id=session_id, reason=reason, unknown_at=at,
                   state="pending", resolved_at=None, resolution=None)
        return self.write("recon.opened", [Change("reconcile_queue", key, row)], actor="recon",
                          session_id=session_id, idem_key=f"recon:{ref}")

    def resolve_reconcile(self, ref: tuple[str, str], *, resolution: str,
                          now: float | None = None) -> int | None:
        if _off():
            return None
        rows = self.read("SELECT * FROM reconcile_queue WHERE ref_kind=? AND ref_id=?",
                         (ref[0], str(ref[1])))
        if not rows:
            return None
        row = dict(rows[0])
        row["state"] = "resolved"
        row["resolved_at"] = time.time() if now is None else float(now)
        row["resolution"] = str(resolution)
        return self.write("recon.resolved",
                          [Change("reconcile_queue", {"ref_kind": ref[0], "ref_id": str(ref[1])}, row)],
                          actor="recon", session_id=row.get("session_id"))

    def escalate_reconcile(self, ref: tuple[str, str], *, now: float | None = None) -> int | None:
        if _off():
            return None
        rows = self.read("SELECT * FROM reconcile_queue WHERE ref_kind=? AND ref_id=?",
                         (ref[0], str(ref[1])))
        if not rows:
            return None
        row = dict(rows[0])
        row["state"] = "to_sir"
        row["resolved_at"] = time.time() if now is None else float(now)
        return self.write("recon.escalated",
                          [Change("reconcile_queue", {"ref_kind": ref[0], "ref_id": str(ref[1])}, row)],
                          actor="recon", session_id=row.get("session_id"))

    def pending_reconciles(self) -> list[dict]:
        return self.read("SELECT * FROM reconcile_queue WHERE state='pending' ORDER BY unknown_at")


def self_evaluate() -> dict[str, object]:
    """Static metadata only."""
    return {
        "module": MODULE,
        "domain": "coordination ledger",
        "current_version": VERSION,
        "known_limitations": [
            "依赖图只持久化边，不自动驱动执行面放行（放行由调用方读 dep_state 决定）",
            "fencing 是单机计数器，跨机并发写同一路径不在支持范围",
            "黑板按 Session 隔离，跨 Session 读被拒",
            "off 档所有写方法直返 None/不拦，等价旧行为",
        ],
    }
