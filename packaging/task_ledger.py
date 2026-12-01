"""P0/P1 dialogue ledger, independent of daemon.db; no model or egress calls."""
from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import json
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

#: Task error that means "the review refused this result". Delivery is
#: fail-closed on it: only Sir's own 放行 (``sir_released``) turns a refused
#: attempt into something that may leave the machine. Other pause reasons
#: (uncertain delivery, retries exhausted) are covered by the state itself.
REFUSED_DELIVERY_ERRORS = frozenset({"redteam_rejected"})

DDL = r"""
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS tasks (
  task_id          TEXT PRIMARY KEY,              -- 't-' || 12 hex
  revision         INTEGER NOT NULL DEFAULT 1,    -- 单调递增，只由 correct_task 推进
  state            TEXT NOT NULL,                 -- 见状态机
  state_seq        INTEGER NOT NULL DEFAULT 0,    -- 每次迁移 +1，防乱序覆盖
  parent_task_id   TEXT,                          -- 由哪个已完成任务派生出（纠错历史结果时用）
  superseded_by    TEXT,
  origin_channel   TEXT NOT NULL,                 -- email|web|socket|imessage|system
  origin_ref       TEXT NOT NULL,                 -- email:<Message-ID> | socket:<request_id> | web:<attempt_id>
  reply_ref        TEXT,                          -- 回信/回帖所需：邮件线程 Message-ID
  title            TEXT NOT NULL,                 -- ≤80 字动作摘要
  brief            TEXT NOT NULL,                 -- 任务简报（模型可读）
  snapshot_json    TEXT,                          -- 派发时的对话快照（§3.8）
  route_id         TEXT,
  session_id       TEXT NOT NULL,                 -- 'task-<task_id>'，永不复用
  reserved_mb      INTEGER NOT NULL DEFAULT 0,
  reserved_disk_mb INTEGER NOT NULL DEFAULT 0,
  cost_in          INTEGER NOT NULL DEFAULT 0,
  cost_out         INTEGER NOT NULL DEFAULT 0,
  error            TEXT,
  created_at       REAL NOT NULL,
  updated_at       REAL NOT NULL,
  CHECK (state IN ('queued','running','waiting_sir','waiting_ceo','done','failed','cancelled','superseded'))
);
CREATE INDEX IF NOT EXISTS tasks_by_state ON tasks(state, updated_at);

CREATE TABLE IF NOT EXISTS task_revisions (
  task_id      TEXT NOT NULL,
  revision     INTEGER NOT NULL,
  source_msg_id TEXT NOT NULL,
  delta        TEXT NOT NULL,          -- Sir 原话
  interpretation TEXT NOT NULL,        -- 归一化指令（来自判定 JSON）
  created_at   REAL NOT NULL,
  PRIMARY KEY (task_id, revision)
);

CREATE TABLE IF NOT EXISTS task_attempts (
  attempt_id   TEXT PRIMARY KEY,       -- 32 hex，直接作 chat_launcher 的 attempt_id
  task_id      TEXT NOT NULL,
  revision     INTEGER NOT NULL,
  state        TEXT NOT NULL,          -- dispatched|completed|aborted|unknown|failed
  child_pid    INTEGER,
  dispatched_at REAL NOT NULL,
  ended_at     REAL,
  outbound_text TEXT,                  -- 成功时的引擎原文
  error        TEXT,
  CHECK (state IN ('dispatched','completed','aborted','unknown','failed'))
);
-- I2 的硬保证：一个任务最多一个在途
CREATE UNIQUE INDEX IF NOT EXISTS one_live_attempt_per_task
  ON task_attempts(task_id) WHERE state='dispatched';

CREATE TABLE IF NOT EXISTS task_events (          -- 只追加，永不 UPDATE/DELETE
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id   TEXT NOT NULL,
  revision  INTEGER NOT NULL,
  event     TEXT NOT NULL,   -- created|claimed|dispatched|abort_requested|aborted|completed|delivered|failed|recovered_orphan|revision_bumped
  payload   TEXT,
  at        REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS task_effects (         -- 副作用账本（幂等键）
  effect_key TEXT PRIMARY KEY,                    -- sha256(task_id|revision|kind|payload_digest)
  task_id    TEXT NOT NULL,
  revision   INTEGER NOT NULL,
  kind       TEXT NOT NULL,                       -- email_send|outreach_enqueue|web_post|file_write
  irrecoverable INTEGER NOT NULL DEFAULT 0,       -- 1 = 发出后不可撤回
  state      TEXT NOT NULL,                       -- planned|committed|failed
  at         REAL NOT NULL,
  CHECK (state IN ('planned','committed','failed'))
);

CREATE TABLE IF NOT EXISTS inbound_messages (
  msg_id      TEXT PRIMARY KEY,     -- 源入口稳定 id
  channel     TEXT NOT NULL,
  text        TEXT NOT NULL,
  received_at REAL NOT NULL,
  decision    TEXT,                 -- new_task|correct_task|cancel_task|ask_progress|chitchat
  task_id     TEXT,
  decision_json TEXT                -- 模型原始输出，供准确率统计与复盘
);
"""

EDGES = {
    "queued": {"running", "cancelled", "superseded", "waiting_ceo"},
    "running": {"done", "failed", "waiting_sir", "waiting_ceo", "queued"},
    # waiting_sir -> done 只有一个来源：Sir 用邮件「放行」后把暂停收尾
    # （交付已落盘的产出，不重跑）。别处没有这条边，停下的任务不会被悄悄合上。
    "waiting_sir": {"queued", "cancelled", "superseded", "done"},
    # waiting_ceo：内部单的「需要人」终态，由 CEO（internal_hold.review）裁决，
    # 绝不出现在 Sir 视野。合法流转：retry→queued / cancel→cancelled / done。
    "waiting_ceo": {"queued", "cancelled", "done", "failed"},
    "done": set(), "failed": set(), "cancelled": set(), "superseded": set(),
}
_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _migrate_state_check(db) -> None:
    """让存量 tasks 表的 CHECK 接受 ``waiting_ceo``（SQLite 改 CHECK 只能重建表）。

    幂等：表里已经能写 waiting_ceo（新库或已迁移）就直接返回；否则按现有列重建
    tasks 表（保留全部行，不删任何数据），再恢复索引与触发器。迁移失败不得 panic
    启动——只吞异常并保持原表。
    """
    try:
        row = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone()
    except sqlite3.Error:
        return
    if not row or not row[0]:
        return
    old_sql = row[0]
    if "waiting_ceo" in old_sql:
        return
    new_sql = old_sql.replace("'superseded')", "'superseded','waiting_ceo')")
    if new_sql == old_sql:
        return  # 结构不认识，宁可不动也不破坏
    tmp = "tasks__ceo_migrate"
    create_new = re.sub(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?tasks\b",
                        f"CREATE TABLE {tmp}", new_sql, count=1, flags=re.IGNORECASE)
    columns = [r[1] for r in db.execute("PRAGMA table_info(tasks)").fetchall()]
    collist = ", ".join(columns)
    try:
        db.execute(f"DROP TABLE IF EXISTS {tmp}")
        db.execute(create_new)
        db.execute(f"INSERT INTO {tmp} ({collist}) SELECT {collist} FROM tasks")
        db.execute("DROP TABLE tasks")
        db.execute(f"ALTER TABLE {tmp} RENAME TO tasks")
        db.executescript(
            "CREATE INDEX IF NOT EXISTS tasks_by_state ON tasks(state, updated_at);"
            "CREATE TRIGGER IF NOT EXISTS revision_monotonic"
            " BEFORE UPDATE OF revision ON tasks WHEN NEW.revision < OLD.revision"
            " BEGIN SELECT RAISE(ABORT, 'revision cannot decrease'); END;"
        )
    except sqlite3.Error:
        # 迁移没做成：尽力恢复旧表，绝不让启动失败。
        try:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='tasks'").fetchone() is None:
                db.execute(f"ALTER TABLE {tmp} RENAME TO tasks")
        except sqlite3.Error:
            pass
        return


def ledger_mode():
    value = os.environ.get("JARVIS_TASK_LEDGER", "shadow").strip().lower()
    return value if value in {"off", "shadow", "on"} else "shadow"


class InvalidTransition(ValueError):
    pass


class TaskLedger:
    def __init__(self, path=None, *, readonly=False):
        self.path = Path(path or os.environ.get(
            "JARVIS_TASK_LEDGER_DB", _site_path("/var/lib/jarvis/loop-data/task-ledger.db")))
        self.readonly = readonly
        if readonly:
            if not self.path.is_file():
                raise FileNotFoundError(self.path)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        with _LOCKS_GUARD:
            self.lock = _LOCKS.setdefault(str(self.path.resolve()), threading.RLock())
        if readonly:
            return
        with self.lock, self.connection() as db:
            db.executescript(DDL)
            columns = {r[1] for r in db.execute("PRAGMA table_info(tasks)")}
            for name, definition in {
                "lane": "TEXT NOT NULL DEFAULT 'dialogue'",
                "delivery_json": "TEXT NOT NULL DEFAULT '{}'",
                "result_json": "TEXT",
                "retry_after": "REAL NOT NULL DEFAULT 0",
                "dispatch_ready": "INTEGER NOT NULL DEFAULT 1",
                "agent_session": "TEXT NOT NULL DEFAULT ''",
                "waiting_kind": "TEXT NOT NULL DEFAULT ''",
                "priority_score": "REAL NOT NULL DEFAULT 0",
                "priority_reason": "TEXT NOT NULL DEFAULT ''",
            }.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {definition}")
            _migrate_state_check(db)
            db.executescript("""
                CREATE TRIGGER IF NOT EXISTS revision_monotonic
                BEFORE UPDATE OF revision ON tasks WHEN NEW.revision < OLD.revision
                BEGIN SELECT RAISE(ABORT, 'revision cannot decrease'); END;
                CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON task_events
                BEGIN SELECT RAISE(ABORT, 'events are append only'); END;
                CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON task_events
                BEGIN SELECT RAISE(ABORT, 'events are append only'); END;
            """)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5) if self.readonly else sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA synchronous=NORMAL")
        try:
            with db:
                yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self):
        with self.lock, self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def _row(self, query, args=()):
        with self.connection() as db:
            row = db.execute(query, args).fetchone()
        return SimpleNamespace(**dict(row)) if row else None

    def get(self, task_id):
        return self._row("SELECT * FROM tasks WHERE task_id=?", (task_id,))

    def attempt(self, attempt_id):
        return self._row("SELECT * FROM task_attempts WHERE attempt_id=?", (attempt_id,))

    def live_attempt(self, task_id):
        return self._row("SELECT * FROM task_attempts WHERE task_id=? AND state='dispatched'", (task_id,))

    def task_for_msg(self, msg_id):
        row = self._row("SELECT task_id FROM inbound_messages WHERE msg_id=?", (msg_id,))
        return row.task_id if row else None

    @staticmethod
    def _event(db, task_id, revision, event, payload=None):
        if event == "redteam_rejected" and "mode" not in (payload or {}):
            task = db.execute("SELECT state FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            payload = {**(payload or {}), "mode": "on" if task and task["state"] == "waiting_sir" else "shadow"}
        db.execute("INSERT INTO task_events(task_id,revision,event,payload,at) VALUES(?,?,?,?,?)",
                   (task_id, revision, event, json.dumps(payload or {}, ensure_ascii=False), time.time()))

    def event(self, task_id, revision, event, payload=None):
        with self.transaction() as db:
            self._event(db, task_id, revision, event, payload)

    def record_inbound(self, msg_id, request):
        with self.transaction() as db:
            db.execute("INSERT OR IGNORE INTO inbound_messages(msg_id,channel,text,received_at) VALUES(?,?,?,?)",
                       (msg_id, request.get("source_channel", "socket"), str(request.get("text") or ""), time.time()))

    def create_task(self, msg_id, text, channel="socket", parent_task_id=None, *, lane="dialogue", metadata=None, ready=True,
                    initial_state="queued", initial_reason="awaiting_ceo_triage"):
        task_id = "t-" + uuid.uuid4().hex[:12]
        now = time.time()
        if initial_state not in ("queued", "waiting_ceo", "cancelled"):
            raise ValueError("invalid_initial_state")
        with self.transaction() as db:
            if lane == "background":
                existing = db.execute("SELECT task_id,text FROM inbound_messages WHERE msg_id=?", (msg_id,)).fetchone()
                if existing and existing["task_id"]:
                    if existing["text"] != text:
                        raise ValueError("task_payload_conflict")
                    return existing["task_id"]
                db.execute("INSERT OR IGNORE INTO inbound_messages(msg_id,channel,text,received_at) VALUES(?,?,?,?)", (msg_id, channel, text, now))
            db.execute("INSERT INTO tasks(task_id,state,parent_task_id,origin_channel,origin_ref,title,brief,session_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (task_id, "queued", parent_task_id, channel, msg_id, text[:80], text, "task-" + task_id, now, now))
            db.execute("INSERT INTO task_revisions VALUES(?,?,?,?,?,?)", (task_id, 1, msg_id, text, "initial", now))
            db.execute("UPDATE inbound_messages SET task_id=?,decision='new_task' WHERE msg_id=?", (task_id, msg_id))
            if lane == "background":
                db.execute("UPDATE tasks SET lane=?,reply_ref=?,delivery_json=?,dispatch_ready=? WHERE task_id=?",
                           (lane, (metadata or {}).get("message_id"), json.dumps(metadata or {}), int(ready), task_id))
            self._event(db, task_id, 1, "created")
            if initial_state == "waiting_ceo":
                # 低-1：建单即入 waiting_ceo，与建单同一事务（无“建 queued→park”之间的派发窗口）。
                # 先以 queued 落行（复用既有 queued→waiting_ceo 边），同一事务内转 waiting_ceo
                # 并写 internal_hold 事件。CEO retry 时才置 queued + dispatch_ready=1 真正派发。
                self._transition(db, task_id, "waiting_ceo", initial_reason)
                self._event(db, task_id, 1, "internal_hold",
                            {"reason": initial_reason, "channel": str(channel or "")})
            elif initial_state == "cancelled":
                # 镜像单（shadow 档在内部账本记一条同内容单）：建成即终态 cancelled，
                # 先以 queued 落行再走 queued→cancelled 边，同一事务内写 transition 事件
                # reason='shadow_mirror' 并把 tasks.error 置 'shadow_mirror'。这样镜像永不会
                # 出现在 queued/waiting_ceo/running，recover_tasks/pump/internal_hold/
                # _find_active_fix_task/_active_topics 全都捡不到它（复审 REVIEW_11 P1）。
                self._transition(db, task_id, "cancelled", "shadow_mirror")
                db.execute("UPDATE tasks SET error=? WHERE task_id=?", ("shadow_mirror", task_id))
        try:
            from session_registry import register_dispatch_ref
            register_dispatch_ref(None, "bg_task", task_id)
        except Exception:
            pass  # 登记层失败不得影响开单（S1.2.x，铁律 7）
        return task_id

    @staticmethod
    def _transition(db, task_id, state, reason):
        task = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if task is None or state not in EDGES.get(task["state"], set()):
            raise InvalidTransition(f"{task['state'] if task else 'missing'} -> {state}")
        db.execute("UPDATE tasks SET state=?,state_seq=state_seq+1,updated_at=? WHERE task_id=?",
                   (state, time.time(), task_id))
        TaskLedger._event(db, task_id, task["revision"], "transition", {"to": state, "reason": reason})

    def transition(self, task_id, state, reason=""):
        with self.transaction() as db:
            self._transition(db, task_id, state, reason)

    def park_for_ceo(self, task_id, *, reason="awaiting_ceo_triage"):
        """把刚建的内部单从 queued 立即转 waiting_ceo（交 CEO 分诊，先不进执行队列）。

        用现有 queued→waiting_ceo 边 + ``internal_hold`` 事件（payload 带原因）。
        只有 CEO 在 ``internal_hold.review`` 判 retry 后才会 ``→ queued`` 真正执行；
        cancel/done 不花工人钱。这样内部修复单不会一建出来就被 TaskPool 派发执行。
        返回是否发生了转移。
        """
        with self.transaction() as db:
            task = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task is None or task["state"] != "queued":
                return False
            self._transition(db, task_id, "waiting_ceo", reason)
            self._event(db, task_id, task["revision"], "internal_hold",
                        {"reason": reason, "channel": str(task["origin_channel"] or "")})
        return True

    def bump_revision(self, task_id, msg_id, text, interpretation="correction"):
        with self.transaction() as db:
            return self._bump_revision(db, task_id, msg_id, text, interpretation)

    def _bump_revision(self, db, task_id, msg_id, text, interpretation="correction"):
        task = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if task["state"] not in {"queued", "running", "waiting_sir"}:
            raise InvalidTransition("terminal task requires a new child task")
        rev = task["revision"] + 1
        db.execute("UPDATE tasks SET revision=?,brief=?,updated_at=? WHERE task_id=?", (rev, text, time.time(), task_id))
        db.execute("INSERT INTO task_revisions VALUES(?,?,?,?,?,?)", (task_id, rev, msg_id, text, interpretation, time.time()))
        db.execute("UPDATE inbound_messages SET task_id=?,decision='correct_task' WHERE msg_id=?", (task_id, msg_id))
        self._event(db, task_id, rev, "revision_bumped", {"msg_id": msg_id})
        if task["state"] != "queued":
            self._transition(db, task_id, "queued", "correction")
        return rev

    def set_agent_session(self, task_id, session):
        """Persist the engine session id so a later revision can resume it."""
        with self.transaction() as db:
            db.execute("UPDATE tasks SET agent_session=?,updated_at=? WHERE task_id=?",
                       (str(session or ""), time.time(), task_id))
            self._event(db, task_id, int(db.execute(
                "SELECT revision FROM tasks WHERE task_id=?", (task_id,)
            ).fetchone()[0]), "agent_session", {"session": str(session or "")[:500]})

    def wait_for_input(self, task_id, question, result=None):
        """Pause a running task on a question; no worker slot is retained."""
        with self.transaction() as db:
            task = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task is None or task["state"] != "running":
                raise InvalidTransition("only a running task can wait for input")
            payload = {"question": question}
            if result is not None:
                payload["result"] = result
            db.execute(
                "UPDATE tasks SET waiting_kind='question',result_json=?,error='waiting_input',"
                "state_seq=state_seq+1,updated_at=? WHERE task_id=?",
                (json.dumps(payload, ensure_ascii=False), time.time(), task_id),
            )
            self._transition(db, task_id, "waiting_sir", "waiting_input")
            self._event(db, task_id, task["revision"], "waiting_input", {"question": question})

    def release_waiting_input(self, task_id, answer):
        """Resume a task paused on a question; same agent session is kept."""
        with self.transaction() as db:
            task = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task is None or task["state"] != "waiting_sir" or task["waiting_kind"] != "question":
                raise InvalidTransition("task is not waiting for input")
            rev = self._bump_revision(db, task_id, f"card:{task_id}", str(answer), "answer")
            db.execute(
                "UPDATE tasks SET waiting_kind='',error=NULL,dispatch_ready=1,updated_at=? WHERE task_id=?",
                (time.time(), task_id),
            )
            self._event(db, task_id, rev, "waiting_input_answered", {"answer": str(answer)[:500]})
            return rev

    def start_attempt(self, task_id, attempt_id):
        with self.transaction() as db:
            self._transition(db, task_id, "running", "claim")
            rev = db.execute("SELECT revision FROM tasks WHERE task_id=?", (task_id,)).fetchone()[0]
            db.execute("INSERT INTO task_attempts(attempt_id,task_id,revision,state,dispatched_at) VALUES(?,?,?,'dispatched',?)",
                       (attempt_id, task_id, rev, time.time()))
            self._event(db, task_id, rev, "dispatched", {"attempt_id": attempt_id})
        return rev

    def finish_attempt(self, attempt_id, state, text=None, error=None):
        if state not in {"completed", "aborted", "unknown", "failed"}:
            raise ValueError(state)
        with self.transaction() as db:
            att = db.execute("SELECT * FROM task_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            # Late worker completion cannot overwrite an accepted abort.
            if att["state"] != "dispatched":
                return
            db.execute("UPDATE task_attempts SET state=?,ended_at=?,outbound_text=?,error=? WHERE attempt_id=?",
                       (state, time.time(), text, error, attempt_id))
            self._event(db, att["task_id"], att["revision"], state, {"attempt_id": attempt_id})

    def revisions(self, task_id):
        with self.connection() as db:
            return [dict(r) for r in db.execute("SELECT * FROM task_revisions WHERE task_id=? ORDER BY revision", (task_id,))]

    def attempts(self, task_id):
        with self.connection() as db:
            return [SimpleNamespace(**dict(r)) for r in db.execute("SELECT * FROM task_attempts WHERE task_id=? ORDER BY dispatched_at,rowid", (task_id,))]

    def events(self, task_id):
        with self.connection() as db:
            return [SimpleNamespace(**{**dict(r), "payload": json.loads(r["payload"])}) for r in db.execute("SELECT * FROM task_events WHERE task_id=? ORDER BY id", (task_id,))]

    def can_deliver(self, task_id, attempt_id, *, release_requested=False):
        """May this attempt's result leave the machine?

        Fail closed on everything that is not a settled, deliverable result. A
        pause waiting for Sir is not a delivery licence, and a blocking review
        denial is not a result he consented to receive -- mail_bridge reads the
        same answer, so a rejected result can no longer be mailed while the task
        sits in waiting_sir (rrtp8 / sir-confirm hazard).

        ``release_requested`` is Sir's own 放行 in flight: it is the one caller
        allowed past the pause/refusal gate (the send itself stays idempotent via
        the effect reservation). Every other caller, including mail_bridge, needs
        the durable ``sir_released`` event that 放行 writes.
        """
        with self.lock, self.connection() as db:
            att = db.execute("SELECT * FROM task_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            task = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if att["revision"] != task["revision"]:
                return False, "stale_revision"
            if not task["result_json"] and task["state"] == "done":
                return False, "no_result"
            if att["state"] != "completed":
                return False, "attempt_not_completed"
            if task["state"] in {"cancelled", "superseded"}:
                return False, "cancelled"
            released = release_requested or db.execute(
                "SELECT 1 FROM task_events WHERE task_id=? AND revision=? AND event='sir_released'"
                " AND json_valid(payload) AND json_extract(payload,'$.attempt_id')=? LIMIT 1",
                (task_id, task["revision"], attempt_id)).fetchone() is not None
            if not released:
                # A blocking refusal is fail-closed: the event names the attempt,
                # and an unreadable verdict is unknown, not a pass.
                refused = False
                rejections = db.execute(
                    "SELECT id,payload FROM task_events WHERE task_id=? AND revision=?"
                    " AND event='redteam_rejected' ORDER BY id", (task_id, task["revision"]))
                for rejection in rejections:
                    try:
                        payload = json.loads(rejection["payload"])
                        if not isinstance(payload, dict):
                            payload = {}
                    except (TypeError, ValueError):
                        payload = {}
                    mode = payload.get("mode")
                    if "mode" not in payload:
                        # Old rows are immutable. Recover the state at their append,
                        # never from today's (possibly done) task state.
                        prior = db.execute(
                            "SELECT json_extract(payload,'$.to') FROM task_events"
                            " WHERE task_id=? AND revision=? AND id<? AND event='transition'"
                            " AND json_valid(payload) ORDER BY id DESC LIMIT 1",
                            (task_id, task["revision"], rejection["id"])).fetchone()
                        mode = "on" if prior and prior[0] == "waiting_sir" else "shadow"
                    if mode == "on" and payload.get("attempt_id") in (None, attempt_id):
                        refused = True
                        break
                if refused:
                    return False, "review_rejected"
            if task["state"] in {"waiting_sir", "waiting_ceo"} and not released:
                # The pause exists precisely because this result is not settled.
                # waiting_ceo（内部单等 CEO）同样 fail-closed：内部结果绝不因 pause 泄漏出门。
                return False, task["state"]
            return True, "ok"

    def recoverable(self, lane="dialogue"):
        # Only known, idle queued revisions. Unknown/dispatched are NEVER replayed.
        with self.connection() as db:
            return [r[0] for r in db.execute("SELECT task_id FROM tasks t WHERE lane=? AND state='queued' AND NOT EXISTS (SELECT 1 FROM task_attempts a WHERE a.task_id=t.task_id AND a.state IN ('dispatched','unknown')) ORDER BY priority_score DESC, created_at", (lane,))]


def self_evaluate():
    return {"module": "task_ledger", "owns": ["dialogue revision ledger"],
            "not_verified": ["production durability and crash recovery"]}
