"""session.db 唯一写入口：Session 实体、关系、引用归属（P1 交付，默认 off）。"""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Mapping

from ledger_base import Change, Conflict, EventLedger, LedgerError

MODULE = "session_registry"
VERSION = "1.0"

UNASSIGNED = "s-unassigned"
ROUTINE = "s-routine"
SYSTEM_SESSIONS: tuple[str, ...] = (ROUTINE, UNASSIGNED)

KINDS = ("project", "research", "routine", "adhoc", "system")
STATES = ("active", "waiting", "blocked", "dormant", "archived")
RELS = ("depends_on", "research_for", "forked_from", "related")
REF_KINDS = ("company_task", "bg_task", "spine_run", "k0_job", "delegation_run",
             "timeline_msg", "item", "memory", "file")

DDL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS session_events (
  seq        INTEGER PRIMARY KEY AUTOINCREMENT,
  at         REAL NOT NULL,
  actor      TEXT NOT NULL,
  type       TEXT NOT NULL,
  session_id TEXT,
  idem_key   TEXT,
  body       TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS session_events_idem ON session_events(idem_key) WHERE idem_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS session_events_by_session ON session_events(session_id, seq);

CREATE TABLE IF NOT EXISTS sessions (
  session_id        TEXT PRIMARY KEY,
  title             TEXT NOT NULL,
  goal              TEXT NOT NULL DEFAULT '',
  deliverable       TEXT NOT NULL DEFAULT '',
  kind              TEXT NOT NULL CHECK (kind IN ('project','research','routine','adhoc','system')),
  state             TEXT NOT NULL CHECK (state IN ('active','waiting','blocked','dormant','archived')),
  parent_session_id TEXT,
  fork_from_seq     INTEGER,
  importance        INTEGER NOT NULL DEFAULT 2 CHECK (importance BETWEEN 0 AND 4),
  urgency           INTEGER NOT NULL DEFAULT 2 CHECK (urgency BETWEEN 0 AND 4),
  created_at        REAL NOT NULL,
  last_activity_at  REAL NOT NULL,
  archived_at       REAL,
  archive_reason    TEXT NOT NULL DEFAULT '',
  summary_json      TEXT NOT NULL DEFAULT '{}',
  summary_seq       INTEGER NOT NULL DEFAULT 0,
  summary_stale     INTEGER NOT NULL DEFAULT 1,
  keywords          TEXT NOT NULL DEFAULT '',
  version           INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS sessions_by_state ON sessions(state, last_activity_at);

CREATE TABLE IF NOT EXISTS session_links (
  from_id      TEXT NOT NULL,
  to_id        TEXT NOT NULL,
  rel          TEXT NOT NULL CHECK (rel IN ('depends_on','research_for','forked_from','related')),
  created_at   REAL NOT NULL,
  confirmed_by TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (from_id, to_id, rel)
);

CREATE TABLE IF NOT EXISTS session_refs (
  ref_kind   TEXT NOT NULL CHECK (ref_kind IN
               ('company_task','bg_task','spine_run','k0_job','delegation_run','timeline_msg','item','memory','file')),
  ref_id     TEXT NOT NULL,
  session_id TEXT NOT NULL,
  added_at   REAL NOT NULL,
  method     TEXT NOT NULL DEFAULT 'default',
  PRIMARY KEY (ref_kind, ref_id)
);
CREATE INDEX IF NOT EXISTS session_refs_by_session ON session_refs(session_id, added_at);

CREATE TABLE IF NOT EXISTS route_decisions (
  route_id    TEXT PRIMARY KEY,
  message_key TEXT NOT NULL,
  segment     INTEGER NOT NULL DEFAULT 0,
  session_id  TEXT,
  decision    TEXT NOT NULL CHECK (decision IN ('assign','new','ask','routine')),
  confidence  REAL NOT NULL,
  top_json    TEXT NOT NULL,
  method      TEXT NOT NULL,
  mode        TEXT NOT NULL CHECK (mode IN ('shadow','on')),
  decided_at  REAL NOT NULL,
  UNIQUE (message_key, segment)
);

CREATE TABLE IF NOT EXISTS inbox (
  inbox_id     TEXT PRIMARY KEY,
  source_kind  TEXT NOT NULL CHECK (source_kind IN
                 ('task_waiting_sir','spine_waiting_input','spine_card','approval','route_ask',
                  'research_push','direction_change','item_confirm','irreversible_delete','spend',
                  'conflict_escalation','reconcile')),
  source_ref   TEXT NOT NULL,
  session_id   TEXT,
  sir_class    TEXT NOT NULL DEFAULT '',
  urgency      TEXT NOT NULL CHECK (urgency IN ('low','normal','high','emergency')),
  title        TEXT NOT NULL,
  question     TEXT NOT NULL,
  options_json TEXT NOT NULL DEFAULT '[]',
  asked_at     REAL NOT NULL,
  due_at       REAL,
  state        TEXT NOT NULL CHECK (state IN ('open','answered','expired','withdrawn')),
  answered_at  REAL,
  answered_by  TEXT,
  answer_sha256 TEXT,
  UNIQUE (source_kind, source_ref)
);
CREATE INDEX IF NOT EXISTS inbox_open ON inbox(state, urgency, asked_at);

CREATE VIRTUAL TABLE IF NOT EXISTS session_search USING fts5(session_id UNINDEXED, text, tokenize='trigram');
"""


# ------------------------------------------------------------------ helpers

def mode() -> str:
    import mode_flags

    return mode_flags.mode("JARVIS_SESSION_MODE")


def enabled() -> bool:
    return mode() == "on"


def shadow() -> bool:
    return mode() == "shadow"


def session_data_root(root: Path | str | None = None) -> Path:
    base = Path(root) if root is not None else Path(os.environ.get("JARVIS_DATA_ROOT") or ".")
    return base


def open_registry(root: Path | str | None = None, *, readonly: bool = False) -> "SessionRegistry":
    return SessionRegistry(session_data_root(root) / "state" / "session" / "session.db", readonly=readonly)


def new_session_id() -> str:
    return "s-" + uuid.uuid4().hex[:12]


def new_route_id() -> str:
    return "r-" + uuid.uuid4().hex[:12]


def new_inbox_id() -> str:
    return "q-" + uuid.uuid4().hex[:12]


# ------------------------------------------------------------------ ledger

class SessionRegistry(EventLedger):
    DDL = DDL
    MIGRATIONS: tuple[tuple[str, str, str], ...] = ()
    EVENTS_TABLE = "session_events"
    PROJECTIONS = ("sessions", "session_links", "session_refs", "route_decisions", "inbox")

    def __init__(self, path: Path, *, readonly: bool = False) -> None:
        super().__init__(path, readonly=readonly, post_apply=None if readonly else self._refresh_search)

    # ---------------------------------------------------------- FTS upkeep

    def _refresh_search(self, db: sqlite3.Connection, events: list[dict[str, Any]]) -> None:
        """Same-transaction FTS refresh (D-P0-8 / D-P1-3)."""
        touched: set[str] = set()
        for event in events:
            try:
                body = json.loads(event["body"])
            except Exception:
                continue
            for item in body.get("changes", []):
                if item.get("table") == "sessions" and isinstance(item.get("key"), dict):
                    sid = item["key"].get("session_id")
                    if isinstance(sid, str):
                        touched.add(sid)
        for sid in touched:
            row = db.execute("SELECT * FROM sessions WHERE session_id=?", (sid,)).fetchone()
            db.execute("DELETE FROM session_search WHERE session_id=?", (sid,))
            if row is None:
                continue
            db.execute(
                "INSERT INTO session_search(session_id, text) VALUES(?,?)",
                (sid, _search_text(dict(row))),
            )

    def reindex(self, session_id: str) -> None:
        """Refresh one Session's FTS row (safe to call any time)."""
        row = self.read("SELECT * FROM sessions WHERE session_id=?", (session_id,))
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("DELETE FROM session_search WHERE session_id=?", (session_id,))
                if row:
                    db.execute("INSERT INTO session_search(session_id, text) VALUES(?,?)",
                               (session_id, _search_text(row[0])))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    # ------------------------------------------------------------- writes

    def create(self, *, title: str, kind: str, goal: str = "", deliverable: str = "",
               parent_session_id: str | None = None, fork_from_seq: int | None = None,
               importance: int = 2, urgency: int = 2, session_id: str | None = None,
               actor: str = "registry", now: float | None = None) -> str:
        _check_kind(kind)
        _check_level(importance, "importance")
        _check_level(urgency, "urgency")
        sid = session_id or new_session_id()
        at = time.time() if now is None else float(now)
        row = {
            "session_id": sid,
            "title": str(title)[:60],
            "goal": goal,
            "deliverable": deliverable,
            "kind": kind,
            "state": "active",
            "parent_session_id": parent_session_id,
            "fork_from_seq": fork_from_seq,
            "importance": importance,
            "urgency": urgency,
            "created_at": at,
            "last_activity_at": at,
            "archived_at": None,
            "archive_reason": "",
            "summary_json": "{}",
            "summary_seq": 0,
            "summary_stale": 1,
            "keywords": "",
            "version": 1,
        }
        self.write("session.created", [Change("sessions", {"session_id": sid}, row)],
                   actor=actor, session_id=sid, idem_key=f"create:{sid}")
        return sid

    def update(self, session_id: str, *, expect_version: int | None = None,
               actor: str = "registry", now: float | None = None, **fields: Any) -> int | None:
        row = self._require(session_id)
        mutable = {"title", "goal", "deliverable", "kind", "state", "importance", "urgency",
                   "archived_at", "archive_reason", "summary_json", "summary_seq", "summary_stale",
                   "keywords", "parent_session_id", "fork_from_seq"}
        unknown = set(fields) - mutable
        if unknown:
            raise ValueError(f"unknown session fields: {sorted(unknown)}")
        if "kind" in fields:
            _check_kind(fields["kind"])
        if "state" in fields:
            _check_state(fields["state"])
        for level in ("importance", "urgency"):
            if level in fields:
                _check_level(fields[level], level)
        new_row = dict(row)
        new_row.update(fields)
        new_row["last_activity_at"] = time.time() if now is None else float(now)
        new_row["version"] = int(row["version"]) + 1
        event = "session.state_changed" if "state" in fields else "session.updated"
        seq = self.write(event, [Change("sessions", {"session_id": session_id}, new_row)],
                         actor=actor, session_id=session_id,
                         guard=_version_guard(session_id, expect_version))
        return None if seq is None else int(new_row["version"])

    def set_state(self, session_id: str, state: str, *, expect_version: int | None = None,
                  actor: str = "registry", now: float | None = None) -> int | None:
        _check_state(state)
        fields: dict[str, Any] = {"state": state, "summary_stale": 1}
        if state == "archived":
            fields["archived_at"] = time.time() if now is None else float(now)
        return self.update(session_id, expect_version=expect_version, actor=actor, now=now, **fields)

    def touch(self, session_id: str, *, now: float | None = None) -> None:
        self.update(session_id, now=now)

    def link(self, from_id: str, to_id: str, rel: str, *, confirmed_by: str = "",
             now: float | None = None) -> int | None:
        if rel not in RELS:
            raise ValueError(f"invalid rel {rel!r}")
        row = {"from_id": from_id, "to_id": to_id, "rel": rel,
               "created_at": time.time() if now is None else float(now),
               "confirmed_by": confirmed_by}
        return self.write("session.linked",
                          [Change("session_links", {"from_id": from_id, "to_id": to_id, "rel": rel}, row)],
                          actor="registry", session_id=from_id)

    def unlink(self, from_id: str, to_id: str, rel: str, *, now: float | None = None) -> int | None:
        if rel not in RELS:
            raise ValueError(f"invalid rel {rel!r}")
        return self.write("session.unlinked",
                          [Change("session_links", {"from_id": from_id, "to_id": to_id, "rel": rel}, None)],
                          actor="registry", session_id=from_id)

    def add_ref(self, session_id: str, ref_kind: str, ref_id: str, *,
                method: str = "default", actor: str = "registry", now: float | None = None) -> int | None:
        if ref_kind not in REF_KINDS:
            raise ValueError(f"invalid ref_kind {ref_kind!r}")
        at = time.time() if now is None else float(now)
        existing = self.read("SELECT session_id FROM session_refs WHERE ref_kind=? AND ref_id=?",
                             (ref_kind, ref_id))
        row = {"ref_kind": ref_kind, "ref_id": str(ref_id), "session_id": session_id,
               "added_at": at, "method": method}
        event = "session.ref_moved" if existing else "session.ref_added"
        if existing and existing[0]["session_id"] == session_id:
            return None
        seq = self.write(event, [Change("session_refs", {"ref_kind": ref_kind, "ref_id": str(ref_id)}, row)],
                         actor=actor, session_id=session_id)
        if seq is not None:
            self._mark_stale(session_id, now=at)
        return seq

    def move_ref(self, ref_kind: str, ref_id: str, session_id: str, *,
                 method: str = "router", actor: str = "router", now: float | None = None) -> int | None:
        return self.add_ref(session_id, ref_kind, ref_id, method=method, actor=actor, now=now)

    def _mark_stale(self, session_id: str, *, now: float) -> None:
        """Flag the summary card as stale without touching ``summary_stale`` loops."""
        row = self.read("SELECT summary_stale FROM sessions WHERE session_id=?", (session_id,))
        if row and row[0]["summary_stale"]:
            return
        try:
            self.update(session_id, summary_stale=1, now=now)
        except LedgerError:
            pass

    # -------------------------------------------------------------- reads

    def _require(self, session_id: str) -> dict:
        rows = self.read("SELECT * FROM sessions WHERE session_id=?", (session_id,))
        if not rows:
            raise LedgerError(f"unknown session {session_id}")
        return rows[0]

    def get(self, session_id: str) -> dict | None:
        rows = self.read("SELECT * FROM sessions WHERE session_id=?", (session_id,))
        return rows[0] if rows else None

    def list_sessions(self, *, state: str | None = None, limit: int = 100) -> list[dict]:
        if state:
            return self.read("SELECT * FROM sessions WHERE state=? ORDER BY last_activity_at DESC LIMIT ?",
                             (state, limit))
        return self.read("SELECT * FROM sessions ORDER BY last_activity_at DESC LIMIT ?", (limit,))

    def refs_of(self, session_id: str) -> list[dict]:
        return self.read("SELECT * FROM session_refs WHERE session_id=? ORDER BY added_at", (session_id,))

    def resolve_ref(self, ref_kind: str, ref_id: str) -> dict | None:
        rows = self.read("SELECT * FROM session_refs WHERE ref_kind=? AND ref_id=?", (ref_kind, ref_id))
        return rows[0] if rows else None

    def search(self, query: str, *, limit: int = 20) -> list[dict]:
        try:
            return self.read(
                "SELECT session_id, text FROM session_search WHERE session_search MATCH ? LIMIT ?",
                (query, limit))
        except sqlite3.OperationalError:
            return []

    # ------------------------------------------------------------ rebuild

    def _rebuild_derived(self, db: sqlite3.Connection) -> None:
        db.execute("DELETE FROM session_search")
        for row in db.execute("SELECT * FROM sessions").fetchall():
            db.execute("INSERT INTO session_search(session_id, text) VALUES(?,?)",
                       (row["session_id"], _search_text(dict(row))))


def _search_text(row: Mapping[str, Any]) -> str:
    parts = [str(row.get("title") or ""), str(row.get("goal") or ""),
             str(row.get("deliverable") or ""), str(row.get("keywords") or "")]
    try:
        card = json.loads(row.get("summary_json") or "{}")
    except Exception:
        card = {}
    for key in ("goal", "deliverable", "recent", "keywords"):
        value = card.get(key)
        if isinstance(value, str):
            parts.append(value)
    for key in ("key_decisions", "open_items", "files", "risks"):
        for item in card.get(key) or []:
            parts.append(item.get("text", "") if isinstance(item, dict) else str(item))
    return " ".join(part for part in parts if part)


def _check_kind(kind: str) -> None:
    if kind not in KINDS:
        raise ValueError(f"invalid kind {kind!r}")


def _check_state(state: str) -> None:
    if state not in STATES:
        raise ValueError(f"invalid state {state!r}")


def _check_level(value: Any, name: str) -> None:
    if type(value) is not int or not 0 <= value <= 4:
        raise ValueError(f"{name} must be an int 0..4")


def _version_guard(session_id: str, expect: int | None):
    if expect is None:
        return None

    def guard(db: sqlite3.Connection) -> None:
        row = db.execute("SELECT version FROM sessions WHERE session_id=?", (session_id,)).fetchone()
        current = int(row["version"]) if row is not None else None
        if current != int(expect):
            raise Conflict(f"version mismatch for {session_id}: expected {expect}, found {current}")

    return guard


def ensure_system_sessions(root: Path | str | None = None) -> None:
    reg = open_registry(root)
    reg.create(title="日常琐事与闲聊", kind="system", session_id=ROUTINE, actor="registry")
    reg.create(title="暂未归属", kind="system", session_id=UNASSIGNED, actor="registry")


def reindex_all(root: Path | str | None = None) -> int:
    reg = open_registry(root)
    rows = reg.read("SELECT session_id FROM sessions")
    for row in rows:
        reg.reindex(row["session_id"])
    return len(rows)


def register_dispatch_ref(root: Path | str | None, ref_kind: str, ref_id: str, *,
                          session_id: str = UNASSIGNED, method: str = "default") -> None:
    """Register one dispatch; never raises and never blocks the caller (iron rule 7)."""
    try:
        if mode() == "off":
            return
    except Exception:
        return
    try:
        reg = open_registry(root)
        reg.add_ref(session_id, ref_kind, str(ref_id), method=method, actor="registry")
        return
    except Exception as exc:  # noqa: BLE001 - 登记失败只进补偿队列
        _queue_pending(root, ref_kind, ref_id, session_id, method)
        try:
            import system_alerts

            system_alerts.record(
                session_data_root(root), level="warning", source="session_registry",
                message=f"pending_ref {ref_kind}:{ref_id} ({type(exc).__name__})",
                alert_id=f"pending-ref-{ref_kind}-{ref_id}",
            )
        except Exception:
            pass


def _pending_path(root: Path | str | None) -> Path:
    directory = session_data_root(root) / "state" / "session"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory / "pending-refs.jsonl"


def _queue_pending(root: Path | str | None, ref_kind: str, ref_id: str, session_id: str, method: str) -> None:
    try:
        path = _pending_path(root)
        line = json.dumps({"ref_kind": ref_kind, "ref_id": str(ref_id), "session_id": session_id,
                           "method": method, "at": time.time()},
                          ensure_ascii=False, sort_keys=True)
        fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, (line + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    except Exception:
        return


def flush_pending(root: Path | str | None = None) -> int:
    """Replay ``pending-refs.jsonl``; returns how many were registered."""
    try:
        path = _pending_path(root)
    except Exception:
        return 0
    if not path.exists():
        return 0
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines:
        return 0
    try:
        reg = open_registry(root)
    except Exception:
        return 0  # session.db 不可用：整批保留
    done = 0
    failed: list[str] = []
    for line in lines:
        try:
            item = json.loads(line)
            reg.add_ref(item["session_id"], item["ref_kind"], item["ref_id"],
                        method=item.get("method", "default"), actor="registry")
            done += 1
        except Exception:
            failed.append(line)
    try:
        temp = path.with_name(path.name + ".tmp")
        temp.write_text("\n".join(failed) + ("\n" if failed else ""), encoding="utf-8")
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except Exception:
        pass
    return done


def self_evaluate() -> dict[str, object]:
    """Static metadata only."""
    return {
        "module": MODULE,
        "domain": "session ledger",
        "current_version": VERSION,
        "known_limitations": [
            "只登记不派发：Session 归属不改变执行面行为",
            "P1 期归属一律 s-unassigned，真实归属由 P2 归属器给",
            "缩略卡摘要依赖轻量模型，判定失败时保留旧卡并保持 stale",
        ],
    }
