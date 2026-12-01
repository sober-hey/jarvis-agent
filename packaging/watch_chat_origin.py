"""Gateway-side record of which device started a chat turn.

The upstream timeline stores no device and its chat endpoint rejects unknown
fields, so the gateway keeps a small SQLite table of (origin_id, attempt_id,
device_id, sha256(prompt), time, status) written when a chat is forwarded, and annotates
``/v1/timeline`` entries on the way out.

Matching is deliberately conservative (red-team #7): the upstream timeline row
carries no attempt id, so the only link is prompt digest + time window.

* A user row is annotated only when every record with that digest inside the
  window belongs to ONE device and at least one of them is ``confirmed``
  (the upstream answered 2xx). Several devices -> nobody is annotated and the
  client keeps its previous approximation.
* Each actual forwarding call owns an immutable ``origin_id`` for settlement.
  Reusing an unsettled attempt with a different digest marks both ambiguous;
  ambiguity survives settlement or deletion of the other call.
* An assistant row inherits only from the user row directly before it, and
  only if that user row was annotated this way.
* ``source_device_id`` coming from the upstream is never trusted: it is
  dropped and only the locally matched value is returned.
* Records older than ``max_age`` are ignored when reading and purged on read,
  on gateway start and on write.

Statuses: ``pending`` (forwarded, no answer yet), ``confirmed`` (2xx),
``unconfirmed`` (timeout/504: the turn may still have run). A failed upstream
request deletes its record. Only digests are stored, never prompt text.

Root fix (not done here, report only): let the upstream accept and store an
optional ``source_device_id`` so the timeline carries it natively.
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

DEVICE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
MAX_ROWS = 5000
MAX_AGE_SECONDS = 7 * 24 * 3600
# The upstream stamps the user row when the turn finishes (up to ~310 s after
# the request), so the window is asymmetric.
WINDOW_BEFORE = 30.0
WINDOW_AFTER = 1800.0

PENDING, CONFIRMED, UNCONFIRMED = "pending", "confirmed", "unconfirmed"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


class ChatOrigin:
    def __init__(self, path: Path | str, *, max_rows: int = MAX_ROWS,
                 max_age: float = MAX_AGE_SECONDS,
                 clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self.max_rows = max_rows
        self.max_age = max_age
        self._clock = clock
        self._lock = threading.Lock()
        self._ready = False

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        os.close(fd)
        os.chmod(self.path, 0o600)
        db = sqlite3.connect(self.path, timeout=5)
        if not self._ready:
            db.execute(
                "CREATE TABLE IF NOT EXISTS origin("
                "attempt_id TEXT PRIMARY KEY, device_id TEXT NOT NULL, "
                "prompt_sha TEXT NOT NULL, ts REAL NOT NULL)")
            columns = {row[1] for row in db.execute("PRAGMA table_info(origin)")}
            if "status" not in columns:
                # rows from before the status column are never sole evidence
                db.execute("ALTER TABLE origin ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'")
            if "origin_id" not in columns:
                # Legacy rows cannot identify an individual forwarding call.
                db.execute("ALTER TABLE origin RENAME TO origin_legacy")
                db.execute("CREATE TABLE origin(origin_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL, "
                           "device_id TEXT NOT NULL, prompt_sha TEXT NOT NULL, ts REAL NOT NULL, "
                           "status TEXT NOT NULL, ambiguous INTEGER NOT NULL DEFAULT 0)")
                db.execute("INSERT INTO origin SELECT 'legacy:' || attempt_id, attempt_id, device_id, "
                           "prompt_sha, ts, 'unconfirmed', 0 FROM origin_legacy")
                db.execute("DROP TABLE origin_legacy")
            db.execute("CREATE INDEX IF NOT EXISTS origin_attempt ON origin(attempt_id)")
            db.execute("CREATE INDEX IF NOT EXISTS origin_ts ON origin(ts)")
            db.commit()
            self._ready = True
        return db

    # -- writes -----------------------------------------------------------

    def record(self, attempt_id: str, device_id: str, prompt: str) -> str | None:
        if not DEVICE_ID_RE.fullmatch(device_id or ""):
            return None
        now, origin_id, sha = self._clock(), uuid.uuid4().hex, _digest(prompt)
        with self._lock:
            db = self._connect()
            try:
                # Serialize conflict detection with insertion, including other connections.
                db.execute("BEGIN IMMEDIATE")
                db.execute("DELETE FROM origin WHERE ts < ?", (now - self.max_age,))
                conflict = db.execute(
                    "SELECT 1 FROM origin WHERE attempt_id=? AND prompt_sha<>? "
                    "AND status IN (?,?) LIMIT 1", (attempt_id, sha, PENDING, UNCONFIRMED)).fetchone()
                if conflict:
                    db.execute("UPDATE origin SET ambiguous=1 WHERE attempt_id=?", (attempt_id,))
                db.execute(
                    "INSERT INTO origin(origin_id, attempt_id, device_id, prompt_sha, ts, status, ambiguous) "
                    "VALUES(?,?,?,?,?,?,?)", (origin_id, attempt_id, device_id, sha, now, PENDING, int(bool(conflict))))
                db.execute("DELETE FROM origin WHERE origin_id IN (SELECT origin_id FROM origin "
                           "ORDER BY ts DESC, rowid DESC LIMIT -1 OFFSET ?)", (self.max_rows,))
                db.commit()
            finally:
                db.close()
        return origin_id

    def _set_status(self, origin_id: str, device_id: str, status: str | None) -> None:
        with self._lock:
            db = self._connect()
            try:
                if status is None:
                    db.execute("DELETE FROM origin WHERE origin_id=? AND device_id=?",
                               (origin_id, device_id))
                else:
                    db.execute("UPDATE origin SET status=? WHERE origin_id=? AND device_id=?",
                               (status, origin_id, device_id))
                db.commit()
            finally:
                db.close()

    def confirm(self, origin_id: str, device_id: str) -> None:
        self._set_status(origin_id, device_id, CONFIRMED)

    def mark_unconfirmed(self, origin_id: str, device_id: str) -> None:
        self._set_status(origin_id, device_id, UNCONFIRMED)

    def discard(self, origin_id: str, device_id: str) -> None:
        self._set_status(origin_id, device_id, None)

    def forget_device(self, device_id: str) -> None:
        with self._lock:
            db = self._connect()
            try:
                db.execute("DELETE FROM origin WHERE device_id=?", (device_id,))
                db.commit()
            finally:
                db.close()

    def purge_expired(self) -> int:
        """Delete expired rows. Never creates the database."""
        if not self.path.exists():
            return 0
        with self._lock:
            db = self._connect()
            try:
                cur = db.execute("DELETE FROM origin WHERE ts < ?", (self._clock() - self.max_age,))
                db.commit()
                return int(cur.rowcount or 0)
            finally:
                db.close()

    def count(self) -> int:
        with self._lock:
            db = self._connect()
            try:
                return int(db.execute("SELECT COUNT(*) FROM origin").fetchone()[0])
            finally:
                db.close()

    # -- read -------------------------------------------------------------

    def annotate(self, entries: list[Any]) -> list[Any]:
        """Return entries with ``source_device_id`` set only from local, unambiguous matches."""
        now = self._clock()
        rows: list[tuple[str, str, float, str, int]] = []
        if self.path.exists():
            with self._lock:
                db = self._connect()
                try:
                    db.execute("DELETE FROM origin WHERE ts < ?", (now - self.max_age,))
                    db.commit()
                    rows = db.execute(
                        "SELECT prompt_sha, device_id, ts, status, ambiguous FROM origin WHERE ts >= ? ORDER BY ts",
                        (now - self.max_age,)).fetchall()
                finally:
                    db.close()
        pool: dict[str, list[list[Any]]] = {}
        for sha, dev, ts, status, ambiguous in rows:
            pool.setdefault(sha, []).append([dev, float(ts), status, False, ambiguous])

        out: list[Any] = []
        inherit: str | None = None
        for entry in entries:
            if not isinstance(entry, dict):
                out.append(entry)
                inherit = None
                continue
            row = dict(entry)
            row.pop("source_device_id", None)  # never trust the upstream's value
            device: str | None = None
            role = row.get("role")
            if row.get("source_channel") == "jarvis_proactive":
                inherit = None
            elif role == "user":
                content, ts = row.get("content"), row.get("timestamp")
                if isinstance(content, str) and isinstance(ts, (int, float)) and not isinstance(ts, bool):
                    device = self._match(pool.get(_digest(content), []), float(ts))
                inherit = device
            elif role == "assistant":
                device, inherit = inherit, None
            else:
                inherit = None
            if device is not None:
                row["source_device_id"] = device
            out.append(row)
        return out

    @staticmethod
    def _match(candidates: list[list[Any]], ts: float) -> str | None:
        window = [c for c in candidates if -WINDOW_BEFORE <= ts - c[1] <= WINDOW_AFTER]
        devices = {c[0] for c in window}
        if len(devices) != 1 or any(c[4] for c in window):
            return None
        for cand in window:
            if cand[2] == CONFIRMED and not cand[3]:
                cand[3] = True
                return str(cand[0])
        return None

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "watch_chat_origin",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
