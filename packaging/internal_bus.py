"""内部总线：只追加的事件/消息总线（<DATA>/internal-bus.db）。

Sir 时间线 / outreach 只承载对 Sir 的话；JARVIS 内部模块之间（巡检、CEO 决策、
任务终态、升级）走这条总线。只追加：bus_messages 有 UPDATE/DELETE 触发器直接
RAISE(ABORT)。读取者各持游标 bus_cursors，按 rowid 增量消费。

import 无副作用：顶层不建库、不起线程、不联网。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

MODULE = "internal_bus"
VERSION = "1.0"

#: 只用于查询窗口，不删数据（§6）。
INTERNAL_BUS_RETENTION_DAYS = int(os.environ.get("INTERNAL_BUS_RETENTION_DAYS", "30"))

MAX_BODY_BYTES = 16 * 1024

#: §7.2.1 固定 topic 白名单：新 topic 必须先在本阶段文件登记再进这里。
TOPICS = frozenset({
    "internal.ceo.report", "internal.ceo.decision",
    "internal.hold.created", "internal.hold.decided",
    "internal.feature_guard.review", "internal.feature_guard.fix_task",
    "internal.spine.run", "internal.evolution.proposal", "internal.health.stall",
    "internal.eval_curator.status",
    "internal.task.done", "internal.task.failed", "internal.escalation",
})

KINDS = frozenset({"report", "request", "decision", "escalation", "note"})
SEVERITIES = frozenset({"normal", "high", "critical"})

DDL = """\
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS bus_messages (
  id          TEXT PRIMARY KEY,
  topic       TEXT NOT NULL,
  sender      TEXT NOT NULL,
  recipient   TEXT NOT NULL DEFAULT '',
  task_id     TEXT NOT NULL DEFAULT '',
  context_id  TEXT NOT NULL DEFAULT '',
  kind        TEXT NOT NULL,
  severity    TEXT NOT NULL DEFAULT 'normal',
  category    TEXT NOT NULL DEFAULT '',
  body_json   TEXT NOT NULL,
  created_at  REAL NOT NULL,
  CHECK (kind IN ('report','request','decision','escalation','note')),
  CHECK (severity IN ('normal','high','critical')),
  CHECK (topic LIKE 'internal.%')
);
CREATE INDEX IF NOT EXISTS bus_by_topic ON bus_messages(topic, created_at);
CREATE INDEX IF NOT EXISTS bus_by_recipient ON bus_messages(recipient, created_at);
CREATE INDEX IF NOT EXISTS bus_by_context ON bus_messages(context_id, created_at);

CREATE TABLE IF NOT EXISTS bus_cursors (
  consumer    TEXT PRIMARY KEY,
  last_rowid  INTEGER NOT NULL DEFAULT 0,
  updated_at  REAL NOT NULL
);

CREATE TRIGGER IF NOT EXISTS bus_no_update BEFORE UPDATE ON bus_messages
BEGIN SELECT RAISE(ABORT, 'bus is append only'); END;
CREATE TRIGGER IF NOT EXISTS bus_no_delete BEFORE DELETE ON bus_messages
BEGIN SELECT RAISE(ABORT, 'bus is append only'); END;
"""


def _db_path(root) -> Path:
    override = os.environ.get("JARVIS_INTERNAL_BUS_DB")
    if override:
        return Path(override)
    return Path(root) / "internal-bus.db"


@contextmanager
def _connect(path: Path):
    # 每次操作新开连接，不缓存、不跨线程共享（§5.4）；isolation_level=None 便于手动 BEGIN IMMEDIATE。
    conn = sqlite3.connect(path, timeout=5, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        yield conn
    finally:
        conn.close()


def _ensure(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bus_messages'"
    ).fetchone()
    if not row:
        conn.executescript(DDL)


def _encode_body(body) -> str:
    doc = {"text": body} if isinstance(body, str) else body
    try:
        raw = json.dumps(doc, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        raw = json.dumps({"text": repr(body)}, ensure_ascii=False)
    encoded = raw.encode("utf-8")
    if len(encoded) <= MAX_BODY_BYTES:
        return raw
    # 超 16KB：保持仍是合法 JSON，标 truncated，保留可读预览（§S3.1 要求）。
    preview = encoded[: MAX_BODY_BYTES - 160].decode("utf-8", "ignore")
    wrapped = {"truncated": True, "original_bytes": len(encoded), "preview": preview}
    return json.dumps(wrapped, ensure_ascii=False, sort_keys=True)


def publish(root, *, topic: str, sender: str, kind: str, body, recipient: str = "",
            task_id: str = "", context_id: str = "", severity: str = "normal",
            category: str = "") -> str:
    """写一条总线消息，返回 'm-'||16hex。topic/kind/severity 非法抛 ValueError。

    铁律 9：内部调用方必须 try/except 吞掉写失败（总线坏了不能影响 Sir 侧）；
    本函数自身对 sqlite 异常如实上抛，由调用方吞。
    """
    if topic not in TOPICS:
        raise ValueError("unknown_internal_topic")
    if kind not in KINDS:
        raise ValueError("invalid_internal_kind")
    if severity not in SEVERITIES:
        raise ValueError("invalid_internal_severity")
    body_json = _encode_body(body)
    msg_id = "m-" + uuid.uuid4().hex[:16]
    path = _db_path(root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _connect(path) as conn:
        _ensure(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO bus_messages(id,topic,sender,recipient,task_id,context_id,"
                "kind,severity,category,body_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (msg_id, topic, str(sender or ""), str(recipient or ""), str(task_id or ""),
                 str(context_id or ""), kind, severity, str(category or ""), body_json, time.time()),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return msg_id


def read(root, *, consumer: str, recipient: str | None = None,
         kinds: tuple[str, ...] | list[str] | None = None, limit: int = 100) -> list[dict]:
    """自 consumer 游标起 peek 新消息（不推进游标）。recipient/kinds 为 AND 过滤。"""
    path = _db_path(root)
    with _connect(path) as conn:
        _ensure(conn)
        cur = conn.execute(
            "SELECT last_rowid FROM bus_cursors WHERE consumer=?", (str(consumer),)
        ).fetchone()
        last = int(cur[0]) if cur else 0
        sql = ("SELECT rowid,id,topic,sender,recipient,task_id,context_id,kind,severity,"
               "category,body_json,created_at FROM bus_messages WHERE rowid>?")
        params: list = [last]
        if recipient is not None:
            sql += " AND recipient=?"
            params.append(str(recipient))
        if kinds:
            ks = list(kinds)
            sql += " AND kind IN (" + ",".join("?" * len(ks)) + ")"
            params.extend(ks)
        sql += " ORDER BY rowid ASC LIMIT ?"
        params.append(int(limit))
        rows = conn.execute(sql, params).fetchall()
    out = []
    for r in rows:
        try:
            body = json.loads(r[10]) if r[10] else {}
        except (TypeError, ValueError):
            body = {"raw": r[10]}
        out.append({
            "rowid": r[0], "id": r[1], "topic": r[2], "sender": r[3], "recipient": r[4],
            "task_id": r[5], "context_id": r[6], "kind": r[7], "severity": r[8],
            "category": r[9], "body": body, "created_at": r[11],
        })
    return out


def ack(root, consumer: str, last_rowid: int) -> int:
    """推进消费者游标到 max(当前, last_rowid)，返回新游标（单调不回退）。"""
    path = _db_path(root)
    with _connect(path) as conn:
        _ensure(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT last_rowid FROM bus_cursors WHERE consumer=?", (str(consumer),)
            ).fetchone()
            current = int(row[0]) if row else 0
            target = max(current, int(last_rowid))
            conn.execute(
                "INSERT INTO bus_cursors(consumer,last_rowid,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(consumer) DO UPDATE SET last_rowid=excluded.last_rowid, "
                "updated_at=excluded.updated_at",
                (str(consumer), target, time.time()),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return target


def self_evaluate() -> dict[str, object]:
    return {
        "module": MODULE,
        "domain": "internal bus",
        "current_version": VERSION,
        "topics": len(TOPICS),
        "max_body_bytes": MAX_BODY_BYTES,
        "retention_days": INTERNAL_BUS_RETENTION_DAYS,
        "known_limitations": [
            "只追加：bus_messages 的 UPDATE/DELETE 被触发器 RAISE(ABORT)",
            "retention 只作查询窗口，不删任何行",
        ],
    }
