"""Durable, revision-fenced Sir steering for company tasks.

Only independent tables are added. Old company rows and red-team pins are never
migrated. CEO candidates are untrusted: rollback and external-effect reuse are
computed here, rather than taken from the CEO's completed-step declarations.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from copy import deepcopy
from typing import Any, Callable

ENV = "JARVIS_COMPANY_STEER"
MAX_REPLANS = 10
#: ``process()`` 对 ``PlanChanged`` 的重入上限（红队 rcst2 medium）。这类重入不经过
#: ``before_step``，不增加 ``replan_count``，十次上限管不到：没有独立计数时，一个
#: 持续不满足的条件（例如 current_passes 一直不是 redteam+acceptance）会无限重跑
#: 红队和验收的模型调用。
MAX_REENTRIES = 12
MAX_REENTRIES_PER_REVISION = 4
#: 放宽核心表 CHECK 的一次性迁移的标记名。
TASKS_CHECK_MIGRATION = "tasks_check_waiting_sir"
ACK = "收到，Sir。已转给 CEO，下一步开始前生效。"
FAILED_NOTE = "Sir，这次重排没改成，按原计划继续。"
DDL = """
CREATE TABLE IF NOT EXISTS company_steer_tasks (
 task_id TEXT PRIMARY KEY, original_request TEXT NOT NULL DEFAULT '',
 revision INTEGER NOT NULL DEFAULT 0, replan_count INTEGER NOT NULL DEFAULT 0,
 status TEXT NOT NULL DEFAULT 'active', updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS company_steer_inbox (
 seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, msg_id TEXT NOT NULL,
 text TEXT NOT NULL, expected_revision INTEGER, received_at REAL NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending', processed_revision INTEGER,
 result_json TEXT NOT NULL DEFAULT '', UNIQUE(task_id,msg_id)
);
CREATE INDEX IF NOT EXISTS company_steer_inbox_pending
 ON company_steer_inbox(task_id,status,seq);
CREATE TABLE IF NOT EXISTS company_steer_runtime (
 task_id TEXT PRIMARY KEY, plan_json TEXT NOT NULL DEFAULT '',
 dispatch_id TEXT NOT NULL DEFAULT '', model_id TEXT NOT NULL DEFAULT '',
 phase TEXT NOT NULL DEFAULT 'execution', phase_revision INTEGER NOT NULL DEFAULT 0,
 parent_task_id TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS company_steer_checkpoints (
 task_id TEXT NOT NULL, revision INTEGER NOT NULL, step_index INTEGER NOT NULL,
 step_json TEXT NOT NULL, result_json TEXT NOT NULL,
 PRIMARY KEY(task_id,revision,step_index)
);
CREATE TABLE IF NOT EXISTS company_steer_notices (
 seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, text TEXT NOT NULL,
 delivered INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS company_steer_control (
 task_id TEXT PRIMARY KEY, plan_revision INTEGER NOT NULL DEFAULT 0,
 control_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS company_steer_reviews (
 review_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, revision INTEGER NOT NULL, phase TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS company_steer_migrations (
 name TEXT PRIMARY KEY, applied_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS company_steer_cancels (
 msg_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, receipt_json TEXT NOT NULL DEFAULT '',
 created_at REAL NOT NULL
);
"""

#: ``tasks.status`` 的 CHECK：只认 ``status IN (...)`` 这一种写法，抓不到就不迁移。
TASKS_CHECK = re.compile(r"CHECK\s*\(\s*status\s+IN\s*\(([^()]*)\)\s*\)", re.IGNORECASE)
#: 核心表 DDL 的表名：SQLite 会把改过名的表存成 ``CREATE TABLE "tasks"``，所以表名
#: 可能带引号 —— 只认 ``CREATE TABLE tasks`` 会漏掉这一整类库。
TASKS_TABLE = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\"tasks\"|`tasks`|\[tasks\]|tasks)(?=\s|\()",
                         re.IGNORECASE)
WAITING_STATUS = "'waiting_sir'"


class PlanChanged(Exception):
    def __init__(self, plan: dict):
        self.plan = plan
        super().__init__("company_steer_replan")


class LimitReached(Exception):
    pass


def self_evaluate() -> dict:
    return {"module": "company_steer", "domain": "company task steering",
            "default": "on inside company mode", "runtime_verified": False,
            "known_limitations": ["Static metadata only; use real-loop tests and release gate."]}


def enabled() -> bool:
    return os.environ.get(ENV, "on").strip().lower() != "off"


def ensure_schema(ledger) -> None:
    with ledger.connection() as db:
        db.executescript(DDL)
        db.commit()
        if not _tasks_check_widened(db):
            _migrate_tasks_check(db, ledger)


def _tasks_check_widened(db) -> bool:
    """``tasks.status`` 已能写 ``waiting_sir`` 吗？（读不到核心表就当已放宽）"""
    schema = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone()
    if not schema or not schema[0]:
        return True
    # Look only inside the status column's CHECK list (rcst3): a default,
    # comment, trigger or other column mentioning waiting_sir must not count.
    import re as _re
    match = _re.search(r"\bstatus\b[^,]*?\bCHECK\s*\(([^()]*(?:\([^()]*\)[^()]*)*)\)",
                       schema[0], _re.I | _re.S)
    if match is None:
        return "check" not in schema[0].casefold()  # no CHECK at all: anything is writable
    in_list = _re.search(r"\bIN\s*\(([^()]*)\)", match.group(1), _re.I)
    if in_list is None:
        return False
    allowed = {part.strip().strip("'\"") for part in in_list.group(1).split(",")}
    return WAITING_STATUS.strip("'") in allowed


def _migration_done(db, name: str) -> bool:
    return db.execute("SELECT 1 FROM company_steer_migrations WHERE name=?", (name,)).fetchone() is not None


def _mark_migration(db, name: str) -> None:
    db.execute("INSERT OR REPLACE INTO company_steer_migrations(name,applied_at) VALUES(?,?)",
               (name, time.time()))


def _widen_tasks_sql(sql: str) -> str:
    """把 ``tasks`` 的 CHECK 白名单改写成含 ``waiting_sir`` 的新表 DDL。

    这里**不**做 ``'done','failed'`` 字面量替换（rcst2 medium）：当时的写法遇到
    ``CHECK ( status IN ( 'triage', ... ) )`` 这种带空格的正常 DDL 就换不到，随即照样
    ``DROP TABLE tasks`` —— 迁完 CHECK 还是没放宽，之后每次调用都重建整张表，
    ``pause()`` 还会因 CHECK 违例抛错。所以改成按 CHECK 结构改，改不出来就不迁移。
    """
    match = TASKS_CHECK.search(sql)
    if not match:
        return ""
    # TASKS_CHECK only matches CHECK(status IN (...)); a CHECK on any other column
    # never matches. Refuse anyway if more than one status CHECK exists.
    if len(TASKS_CHECK.findall(sql)) != 1:
        return ""
    allowed = [part.strip() for part in match.group(1).split(",") if part.strip()]
    if not allowed or "waiting_sir" in {part.strip("'\"") for part in allowed}:
        return ""
    widened = ", ".join([*allowed, WAITING_STATUS])
    replacement = match.group(0).replace(match.group(1), widened)
    candidate = sql[:match.start()] + replacement + sql[match.end():]
    # 只有真的改出来了才允许往下走：宁可少一个入口，也不重建一张没有 waiting_sir 的表。
    if WAITING_STATUS not in candidate or "company_steer_tasks_upgrade" in candidate:
        return ""
    renamed = TASKS_TABLE.sub("CREATE TABLE company_steer_tasks_upgrade", candidate, count=1)
    if "company_steer_tasks_upgrade" not in renamed:
        return ""
    return renamed


def _columns(db, table: str) -> list[str]:
    return [row[1] for row in db.execute(f"PRAGMA table_info({table})").fetchall()]


def _copy_by_shared_columns(db, source: str, target: str) -> str:
    """按「新旧两表列的交集」显式列名拷贝。

    写 `SELECT *` 会在两侧列数不一致时直接抛错（`table X has N columns but M values
    were supplied`）：老库缺新列、或新表 DDL 由老库 DDL 派生时都可能对不上。列名来自
    PRAGMA，不是外部输入。
    """
    target_columns = set(_columns(db, target))
    shared = [name for name in _columns(db, source) if name in target_columns]
    if not shared:
        raise RuntimeError("company_steer_tasks_no_shared_columns")
    names = ",".join(shared)
    return f"INSERT INTO {target}({names}) SELECT {names} FROM {source}"


def _backup_ledger(db, ledger) -> str:
    """迁移前落一份完整备份（WAL 下直接拷文件会丢已提交的 WAL 内容）。"""
    path = getattr(ledger, "path", None)
    if not path:
        raise FileNotFoundError("steer_backup_no_path")  # no backup, no migration
    stem = f"{path}.bak-steer-{time.strftime('%Y%m%d%H%M%S')}"
    target = ""
    for suffix in ("", "-1", "-2", "-3"):
        if not os.path.exists(stem + suffix):
            target = stem + suffix
            break
    if not target:
        raise FileExistsError("steer_backup_name_exhausted")  # never overwrite a backup
    # Claim the name atomically (O_EXCL + O_NOFOLLOW): a file or link appearing
    # after the existence check makes this fail instead of being overwritten.
    if not hasattr(os, "O_NOFOLLOW"):
        raise OSError("steer_backup_requires_o_nofollow")  # no safe exclusive create: no migration
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        # Write the consistent snapshot through the exclusive descriptor itself:
        # the path is never reopened, so a swapped name cannot redirect the write.
        image = db.serialize()
        view = memoryview(image)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            os.remove(target)  # never leave a partial backup occupying a name
        except OSError:
            pass
        raise
    os.close(fd)
    return target


def _migrate_tasks_check(db, ledger) -> None:
    """一次性放宽核心表 CHECK：有备份、关外键、校验结果，绝不在坏状态下落库。"""
    if _migration_done(db, TASKS_CHECK_MIGRATION):
        # 迁移做过一次，库里却又回到旧 CHECK（降级/手工改表）：绝不再 DROP 核心表。
        db.commit()
        ledger.decide("ceo", "steer_schema_drift", {
            "task": "tasks", "note": "tasks.CHECK 缺 waiting_sir 但一次性迁移已执行过；不再重建核心表"})
        return
    row = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone()
    sql = _widen_tasks_sql(str(row[0] or "")) if row else ""
    if not sql:
        # 核心表 DDL 换不出来：不迁移、不备份、不 DROP，只记一笔让运维看见。
        db.commit()
        ledger.decide("ceo", "steer_schema_unsupported", {
            "task": "tasks", "note": "tasks.status CHECK 不是 status IN (...) 写法；未迁移，waiting_sir 只记在引导表"})
        return
    objects = [r[0] for r in db.execute(
        "SELECT sql FROM sqlite_master WHERE tbl_name='tasks' AND sql IS NOT NULL"
        " AND type IN ('index','trigger')")]
    try:
        backup = _backup_ledger(db, ledger)
    except Exception as exc:  # noqa: BLE001 - no backup, no migration: stay on the old table
        ledger.decide("ceo", "steer_schema_migration_failed",
                      {"task": "tasks", "error": type(exc).__name__, "stage": "backup"})
        return
    db.commit()
    previous_fk = db.execute("PRAGMA foreign_keys").fetchone()[0]
    db.execute("PRAGMA foreign_keys=OFF")
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute(sql)
        db.execute(_copy_by_shared_columns(db, "tasks", "company_steer_tasks_upgrade"))
        copied = db.execute("SELECT count(*) FROM company_steer_tasks_upgrade").fetchone()[0]
        original = db.execute("SELECT count(*) FROM tasks").fetchone()[0]
        if copied != original:
            raise RuntimeError("company_steer_tasks_copy_mismatch")
        db.execute("DROP TABLE tasks")
        db.execute("ALTER TABLE company_steer_tasks_upgrade RENAME TO tasks")
        for statement in objects:
            db.execute(statement)
        problems = db.execute("PRAGMA foreign_key_check").fetchall()
        if problems:
            raise RuntimeError("company_steer_tasks_fk_broken")
        _mark_migration(db, TASKS_CHECK_MIGRATION)
        db.commit()
    except Exception as exc:  # noqa: BLE001 - 迁移失败必须留在旧表上
        db.rollback()
        try:
            db.execute("DROP TABLE IF EXISTS company_steer_tasks_upgrade")
            db.commit()
        except Exception:  # noqa: BLE001
            pass
        ledger.decide("ceo", "steer_schema_migration_failed",
                      {"task": "tasks", "error": type(exc).__name__, "backup": backup})
        return
    finally:
        if previous_fk:
            db.execute("PRAGMA foreign_keys=ON")
    ledger.decide("ceo", "steer_schema_migrated", {"task": "tasks", "backup": backup})


def ensure_task(ledger, task_id: str, original_request: str = "") -> None:
    if not enabled():
        return
    ensure_schema(ledger)
    with ledger.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT OR IGNORE INTO company_steer_tasks(task_id,original_request,updated_at) VALUES(?,?,?)",
                   (task_id, original_request, time.time()))
        if original_request:
            db.execute("UPDATE company_steer_tasks SET original_request=? WHERE task_id=? AND original_request=''",
                       (original_request, task_id))
        db.execute("INSERT OR IGNORE INTO company_steer_runtime(task_id) VALUES(?)", (task_id,))
        db.commit()


def status(ledger, task_id: str) -> dict | None:
    if not enabled():
        return None
    ensure_schema(ledger)
    with ledger.connection() as db:
        row = db.execute("SELECT s.*,r.plan_json,r.dispatch_id,r.model_id,r.phase,r.phase_revision,r.parent_task_id"
                         " FROM company_steer_tasks s JOIN company_steer_runtime r USING(task_id) WHERE s.task_id=?",
                         (task_id,)).fetchone()
    return dict(row) if row else None


def revision(ledger, task_id: str) -> int:
    return int((status(ledger, task_id) or {}).get("revision", 0))


def pending(ledger, task_id: str) -> list[dict]:
    if not enabled():
        return []
    ensure_schema(ledger)
    with ledger.connection() as db:
        rows = db.execute("SELECT * FROM company_steer_inbox WHERE task_id=? AND status='pending' ORDER BY seq",
                          (task_id,)).fetchall()
    return [dict(row) for row in rows]


def notice(service, task_id: str, text: str) -> None:
    # Never use _deliver_text: it reserves the single FINAL company delivery.
    with service.ledger.connection() as db:
        cur = db.execute("INSERT INTO company_steer_notices(task_id,text) VALUES(?,?)", (task_id, text))
        seq = cur.lastrowid
        db.commit()
    service.ledger.decide("ceo", "steer_notice", {"task_id": task_id, "text": text, "notice_seq": seq})
    task = service.ledger.get_task(task_id) or {}
    channel = task.get("source_channel", "web")
    try:
        if service._deliver is not None:
            service._deliver(task_id, channel, text)
        elif channel != "email":
            if service.server is not None and channel != "web":
                service.server.complete_dialogue([task.get("origin") or task_id], text)
            else:
                import task_workers
                task_workers.append_timeline(service.root, task_id, text,
                    key="company-steer:" + task_id + ":" + str(seq))
        elif channel == "email":
            import mail_bridge
            # The steering outbox owns its own key, never final email_sent. SMTP
            # uncertainty keeps the reservation and is never auto-replayed.
            if not service.ledger.reserve_once(task_id, "steer_notice_sent:" + str(seq), {"notice_seq": seq}):
                return
            target = service.ledger.email_target(task_id) or {}
            cfg = mail_bridge.load_config()
            mail_bridge.smtp_send(mail_bridge.reply_mail(cfg, target, text), cfg)
        else:
            return
    except Exception as exc:
        service.ledger.decide("ceo", "steer_notice_failed", {"task_id": task_id, "notice_seq": seq,
            "channel": channel, "error": type(exc).__name__, "retry": "include_in_final_delivery"})
        import logging
        logging.getLogger(__name__).warning("steer notice %s for %s failed: %s", seq, task_id, type(exc).__name__)
        return
    with service.ledger.connection() as db:
        db.execute("UPDATE company_steer_notices SET delivered=1 WHERE seq=?", (seq,))
        db.commit()


def undelivered(ledger, task_id, summary):
    if not enabled():
        return summary
    with ledger.connection() as db:
        rows = db.execute("SELECT text FROM company_steer_notices WHERE task_id=? AND delivered=0 ORDER BY seq", (task_id,)).fetchall()
    return summary + ("\n\n未送达的引导通知：\n" + "\n".join(r[0] for r in rows) if rows else "")


def observe(ledger, task_id: str, text: str, msg_id: str = "", expected_revision: int | None = None) -> dict:
    if not enabled():
        return {"status": "audit_only", "task_id": task_id, "enabled": False}
    if ledger.get_task(task_id) is None:
        return {"status": "missing_task", "task_id": task_id}
    ensure_task(ledger, task_id)
    if not msg_id:
        return {"status": "missing_msg_id", "task_id": task_id}
    task = ledger.get_task(task_id)
    if task is None:
        return {"status": "missing_task", "task_id": task_id}
    with ledger.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        state = db.execute("SELECT revision,status FROM company_steer_tasks WHERE task_id=?", (task_id,)).fetchone()
        if state is None:
            # Not registered with steering (e.g. created before the upgrade): no
            # crash inside the write transaction; the message is not admitted.
            db.commit()
            return {"status": "missing_task", "task_id": task_id}
        current = int(state[0])
        if state["status"] == "waiting_sir":
            db.commit()
            return {"status": "waiting_sir", "task_id": task_id}
        prior = db.execute("SELECT * FROM company_steer_inbox WHERE task_id=? AND msg_id=?", (task_id, msg_id)).fetchone()
        if prior:
            db.commit()
            return {"status": "queued", "duplicate": True, "task_id": task_id,
                    "revision": prior["processed_revision"]}
        if expected_revision is not None and (isinstance(expected_revision, bool) or expected_revision != current):
            db.commit()
            return {"status": "revision_mismatch", "revision": current, "task_id": task_id}
        task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        phase_row = db.execute("SELECT phase FROM company_steer_runtime WHERE task_id=?", (task_id,)).fetchone()
        if task is None or phase_row is None:
            db.commit()
            return {"status": "missing_task", "task_id": task_id}
        terminal = str(task["status"]) not in {"triage", "planning", "running", "review"}
        phase = phase_row[0]
        # Delivery in flight is not steerable; the row queues until its callback
        # returns. It becomes a linked follow-up after the irreversible send.
        if terminal and (phase != "delivery" or not owner_alive(task["owner"])):
            db.commit()
            return {"status": "new_task", "task_id": task_id}
        db.execute("INSERT INTO company_steer_inbox(task_id,msg_id,text,expected_revision,received_at) VALUES(?,?,?,?,?)",
                   (task_id, msg_id, text, expected_revision, time.time()))
        db.execute("UPDATE company_steer_tasks SET revision=revision+1,updated_at=? WHERE task_id=?",
                   (time.time(), task_id))
        db.commit()
    ledger.decide("secretary", "steer_received", {"task_id": task_id, "msg_id": msg_id, "revision": current + 1})
    return {"status": "queued", "duplicate": False, "task_id": task_id, "revision": current + 1}


def new_followup(service, parent: str, text: str, msg_id: str) -> dict:
    import company_ledger
    original = service.ledger.get_task(parent)
    # rcst2 medium：显式 task_id 也要认 owner 车道，且父任务的模型线路必须还在本服务
    # 里。原来会把父任务的 email_target 复制给子任务，路由缺失时还会用 None 顶上：
    # 结果是替别的服务开单，并把改口的结果发到原邮件对象。
    if original is None or not _task_owned_by_service(service, original):
        service.ledger.decide("ceo", "steer_followup_rejected",
                              {"task_id": parent, "reason": "owner_mismatch"})
        return {"task_id": parent, "status": "task_mismatch", "steer": True,
                "text": "Sir，这件任务不在本服务名下，不能给它开后续任务；请重发一次。"}
    # 线路身份：本进程里**登记过**这条任务的 route 才允许接手（值可以是 None = 用公司
    # 自己的端点）。重启/异进程后 routes 里根本没有这一条 —— 那时派生子任务等于让它
    # 换一条线路重跑，宁可不接。
    if parent not in service.routes:
        service.ledger.decide("ceo", "steer_followup_rejected",
                              {"task_id": parent, "reason": "route_missing"})
        return {"task_id": parent, "status": "route_missing", "steer": True,
                "text": "Sir，原任务的模型线路已经不在本服务（多半是重启过），"
                        "这次改口没法安全接手；请把要求重发一次。"}
    route = service.routes.get(parent)
    request = f"对原公司任务 {parent} 的后续改口（原任务已结束）：\n{text}"
    origin = "company-steer:" + msg_id
    task_id = company_ledger.new_task_id()
    with service._lock:
        service.requests[task_id] = request
        service.routes[task_id] = route
        try:
            service.ledger.create_task_once(task_id, original["source_channel"], request,
                owner=service.owner, origin=origin, summary="原公司任务的后续改口")
        except company_ledger.OriginTaken as taken:
            service.requests.pop(task_id, None)
            service.routes.pop(task_id, None)
            task_id = taken.task_id
            # The existing follow-up for this same message gets this request/route.
            service.requests[task_id] = request
            service.routes[task_id] = route
        except BaseException:
            service.requests.pop(task_id, None)  # creation failed: no orphan mapping
            service.routes.pop(task_id, None)
            raise
        ensure_task(service.ledger, task_id, request)
        with service.ledger.connection() as db:
            db.execute("UPDATE company_steer_runtime SET parent_task_id=? WHERE task_id=?", (parent, task_id))
            db.commit()
    target = service.ledger.email_target(parent)
    if target:
        service.ledger.decide("secretary", "email_target", {**target, "task_id": task_id})
    service.ledger.decide("secretary", "missed_correction", {"task_id": task_id, "parent_task_id": parent})
    if service.autostart:
        service.start()
    return {"task_id": task_id, "parent_task_id": parent, "text": "收到，Sir。原任务已结束，已开新任务并引用原任务。", "steer": True}


def _task_owned_by_service(service, task) -> bool:
    """同一 service 车道的任务（跨进程、跨重启都算）；别的服务/无主任务一律不算。

    rcst2 high 的根因是拿**进程级** owner token 判身份：重启后 owner 还是旧 token，
    于是 waiting_sir 的任务永远取消不了。身份锚在「服务名 + 来源渠道」上才跨得过重启。
    """
    token = str((task or {}).get("owner") or "")
    return bool(token) and token.startswith(service.service + "/")


def _channel_matches(task, channel) -> bool:
    want = str(channel or "").strip()
    if not want:
        return True
    return str((task or {}).get("source_channel") or "") == want


def _command_target(text: str, verbs: tuple[str, ...]) -> str:
    """``取消 c-xxx`` / ``继续 c-xxx`` 这种指令里的任务号；不是指令就当没有。"""
    body = str(text or "").strip()
    for verb in verbs:
        if not body.startswith(verb):
            continue
        target = body[len(verb):].strip()
        if target.startswith("c-") and len(target) > 2:
            return target.split()[0]
    return ""


def _cancel_record(ledger, identity: str):
    if not identity:
        return None
    with ledger.connection() as db:
        row = db.execute("SELECT * FROM company_steer_cancels WHERE msg_id=?", (identity,)).fetchone()
    return dict(row) if row else None


def _record_control_receipt(service, identity: str, receipt: dict) -> dict:
    """把「取消/继续」的回执按消息身份落一条，重放时回同一张（幂等）。"""
    key = identity or ("task:" + str(receipt.get("task_id") or ""))
    with service.ledger.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if identity:
            # First receipt for a message identity wins; a losing racer replays it.
            # (Identity-less calls share a per-task key across different commands,
            # so they keep last-write semantics on purpose.)
            existing = db.execute("SELECT receipt_json FROM company_steer_cancels WHERE msg_id=?", (key,)).fetchone()
            if existing:
                db.commit()
                try:
                    prior = json.loads(existing[0] or "{}")
                except ValueError:
                    prior = {}
                if isinstance(prior, dict) and prior:
                    return {**prior, "replay": True}
        db.execute("INSERT OR REPLACE INTO company_steer_cancels(msg_id,task_id,receipt_json,created_at)"
                   " VALUES(?,?,?,?)",
                   (key, str(receipt.get("task_id") or ""), json.dumps(receipt, ensure_ascii=False), time.time()))
        db.commit()
    return receipt


def cancel_waiting(service, text, identity: str = "", channel: str = "") -> dict | None:
    """取消 waiting_sir 的任务。同一条消息重放返回同一张回执，且永不落进 CEO 立项。"""
    if not enabled():
        return None
    task_id = _command_target(text, ("取消",))
    if not task_id:
        return None
    ensure_schema(service.ledger)
    prior = _cancel_record(service.ledger, identity)
    if prior:
        try:
            receipt = json.loads(prior["receipt_json"] or "{}")
        except ValueError:
            receipt = {}
        if receipt:
            return {**receipt, "replay": True}
    task = service.ledger.get_task(task_id)
    if task is not None and not _task_owned_by_service(service, task):
        task = None
    if task is None:
        return _record_control_receipt(service, identity, {
            "task_id": task_id, "status": "not_found", "steer": True,
            "text": f"Sir，没找到可以取消的公司任务（{task_id}）；这单不在本服务名下，请核对单号。"})
    if not str(channel or "").strip() or not _channel_matches(task, channel):
        # Cancel/continue are Sir control commands: they must name their channel.
        return _record_control_receipt(service, identity, {
            "task_id": task_id, "status": "channel_mismatch", "steer": True,
            "text": f"Sir，这件任务不是从 {channel} 进来的，请在原渠道确认。"})
    state = status(service.ledger, task_id) or {}
    if state.get("status") == "cancelled":
        return _record_control_receipt(service, identity, {
            "task_id": task_id, "status": "cancelled", "already": True, "steer": True,
            "text": "Sir，这单已按您的指令取消；重复的取消指令不再重复处理。"})
    if state.get("status") != "waiting_sir" or task["status"] != "waiting_sir":
        current = state.get("status") or task["status"]
        return _record_control_receipt(service, identity, {
            "task_id": task_id, "status": "not_cancellable", "steer": True,
            "text": f"Sir，这单现在的状态是 {current}；只有等您处置（waiting_sir）的任务能取消。"})
    receipt = {"task_id": task_id, "status": "cancelled", "steer": True,
               "text": "Sir，这单已按您的指令取消。取消不保留副作用历史："
                       "若重下任务，之前已经做过的外部动作不会自动带入。"}
    key = identity or ("task:" + task_id)
    with service.ledger.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        cur = db.execute("UPDATE tasks SET status='failed',result_summary="
                         "'Sir，这单已按您的指令取消。' WHERE id=? AND status='waiting_sir' AND owner=?",
                         (task_id, task["owner"]))
        if cur.rowcount != 1:
            db.rollback()
            return _record_control_receipt(service, identity, {
                "task_id": task_id, "status": "not_cancellable", "steer": True,
                "text": "Sir，这单刚刚有了新进展，不是等您处置的状态；没有取消。"})
        db.execute("UPDATE company_steer_tasks SET status='cancelled',updated_at=? WHERE task_id=?",
                   (time.time(), task_id))
        db.execute("UPDATE company_steer_inbox SET status='cancelled' WHERE task_id=? AND status='pending'",
                   (task_id,))
        db.execute("INSERT OR REPLACE INTO company_steer_cancels(msg_id,task_id,receipt_json,created_at)"
                   " VALUES(?,?,?,?)",
                   (key, task_id, json.dumps(receipt, ensure_ascii=False), time.time()))
        db.commit()
    service.ledger.decide("ceo", "steer_cancelled", {"task_id": task_id, "msg_id": key})
    return receipt


def resume_waiting(service, text, identity: str = "", channel: str = "") -> dict | None:
    """waiting_sir 的第二个出口：Sir 核对完副作用后「继续 c-…」。

    rcst2 medium：原来 waiting_sir 对 Sir 是死胡同，只能取消。取消之后重下任务不带副作用
    历史，等于把已经发生过的外部动作再做一次的风险。这里把所有冲突按 Sir 的确认落成
    effect_results（已发生的不重做），把没执行过、被副作用历史挡住的新步骤解封按新计划
    补做，并把这次确认计进 replan_count 审计。
    """
    if not enabled():
        return None
    task_id = _command_target(text, ("继续", "确认"))
    if not task_id:
        return None
    ensure_schema(service.ledger)
    prior = _cancel_record(service.ledger, identity)
    if prior:
        try:
            receipt = json.loads(prior["receipt_json"] or "{}")
        except ValueError:
            receipt = {}
        if receipt:
            return {**receipt, "replay": True}
    task = service.ledger.get_task(task_id)
    if task is not None and not _task_owned_by_service(service, task):
        task = None
    if task is None:
        return _record_control_receipt(service, identity, {
            "task_id": task_id, "status": "not_found", "steer": True,
            "text": f"Sir，没找到可以继续的公司任务（{task_id}）；这单不在本服务名下，请核对单号。"})
    if not str(channel or "").strip() or not _channel_matches(task, channel):
        # Cancel/continue are Sir control commands: they must name their channel.
        return _record_control_receipt(service, identity, {
            "task_id": task_id, "status": "channel_mismatch", "steer": True,
            "text": f"Sir，这件任务不是从 {channel} 进来的，请在原渠道确认。"})
    state = status(service.ledger, task_id) or {}
    if state.get("status") != "waiting_sir":
        return _record_control_receipt(service, identity, {
            "task_id": task_id, "status": "not_waiting", "steer": True,
            "text": f"Sir，这单现在不在等您处置（{state.get('status') or task['status']}），不用再确认。"})
    metadata = control(service.ledger, task_id)
    def _list(name):
        value = metadata.get(name)
        return value if isinstance(value, list) else []
    conflicts = [item for item in _list("_steer_conflicts") if isinstance(item, dict)]
    blocked = {i for i in _list("_steer_blocked_side_effect_steps") if isinstance(i, int) and not isinstance(i, bool)}
    required = {i for i in _list("_steer_required_steps") if isinstance(i, int) and not isinstance(i, bool)}
    try:
        plan = json.loads(state.get("plan_json") or "{}")
    except (TypeError, ValueError):
        plan = None
    if not isinstance(plan, dict):
        return _record_control_receipt(service, identity, {
            "task_id": task_id, "status": "plan_invalid", "steer": True,
            "text": f"Sir，这单保存的计划已损坏，不能继续；请取消后重下（{task_id}）。"})
    steps = plan.get("steps")
    if not isinstance(steps, list) or not steps or not all(isinstance(step, dict) for step in steps):
        return _record_control_receipt(service, identity, {
            "task_id": task_id, "status": "plan_invalid", "steer": True,
            "text": f"Sir，这单保存的计划已损坏，不能继续；请取消后重下（{task_id}）。"})
    rev = plan_revision(service.ledger, task_id)
    confirmed: dict[str, dict] = {}
    reopened: set[int] = set()
    for item in conflicts:
        index = item.get("index")
        if not isinstance(index, int) or isinstance(index, bool) or not (0 <= index < len(steps)):
            continue
        if item.get("kind") == "already_happened":
            confirmed[str(index)] = {
                "index": index, "status": "ok", "side_effect": True, "confirmed_by": "sir",
                "output": str(item.get("output") or "") or "Sir 已核对：这步的副作用已经发生，不重做。",
                "idempotency_key": str(item.get("idempotency_key") or f"{task_id}:s{index}")}
        elif item.get("kind") == "not_executed":
            # 没执行过、只是被历史副作用挡住：Sir 确认后才按新计划补做。
            reopened.add(index)
    raw_effects = metadata.get("_steer_effect_results")
    effects = {key: value for key, value in (raw_effects.items() if isinstance(raw_effects, dict) else ())
               if str(key).isdigit() and int(key) < len(steps) and isinstance(value, dict)
               and value.get("status") == "ok"}  # only a recorded success can skip a step
    effects.update(confirmed)
    metadata["_steer_effect_results"] = effects
    metadata["_steer_conflicts"] = []
    metadata["_steer_blocked_side_effect_steps"] = sorted(blocked - reopened)
    metadata["_steer_required_steps"] = sorted((required | reopened) - (blocked - reopened))
    metadata["_steer_pause_reason"] = ""
    resumes = metadata.get("_steer_resumes")
    metadata["_steer_resumes"] = (resumes if isinstance(resumes, int) and not isinstance(resumes, bool) else 0) + 1
    with service.ledger.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if identity:
            # Same-identity replay that raced us: return the receipt the winner wrote.
            raced = db.execute("SELECT receipt_json FROM company_steer_cancels WHERE msg_id=?", (identity,)).fetchone()
            if raced:
                db.rollback()
                try:
                    return {**json.loads(raced[0] or "{}"), "replay": True}
                except ValueError:
                    return {"task_id": task_id, "status": "replay", "steer": True, "replay": True}
        cur = db.execute("UPDATE company_steer_tasks SET status='active',replan_count=min(replan_count+1,?),"
                         "updated_at=? WHERE task_id=? AND status='waiting_sir' AND revision=?",
                         (MAX_REPLANS, time.time(), task_id, state.get("revision")))
        if cur.rowcount != 1:
            db.rollback()
            return _record_control_receipt(service, identity, {
                "task_id": task_id, "status": "not_waiting", "steer": True,
                "text": "Sir，这单刚刚有了新进展，现在不在等您处置；没有改动。"})
        flipped = db.execute("UPDATE tasks SET status='triage',owner=? WHERE id=? AND status='waiting_sir'",
                             (service.owner, task_id))
        if flipped.rowcount != 1:
            db.rollback()
            return _record_control_receipt(service, identity, {
                "task_id": task_id, "status": "not_waiting", "steer": True,
                "text": "Sir，这单刚刚有了新进展，现在不在等您处置；没有改动。"})
        # Re-read control under the write lock and apply only our keys (no lost update).
        row = db.execute("SELECT control_json FROM company_steer_control WHERE task_id=?", (task_id,)).fetchone()
        try:
            fresh = json.loads(row[0]) if row and row[0] else {}
        except ValueError:
            fresh = {}
        fresh = fresh if isinstance(fresh, dict) else {}
        for key in ("_steer_effect_results", "_steer_conflicts", "_steer_blocked_side_effect_steps",
                    "_steer_required_steps", "_steer_pause_reason", "_steer_resumes"):
            fresh[key] = metadata[key]
        metadata = fresh
        db.execute("UPDATE company_steer_control SET control_json=? WHERE task_id=?",
                   (json.dumps(metadata, ensure_ascii=False), task_id))
        for index, result in confirmed.items():
            db.execute("INSERT OR REPLACE INTO company_steer_checkpoints VALUES(?,?,?,?,?)",
                       (task_id, rev, int(index), json.dumps(steps[int(index)], ensure_ascii=False),
                        json.dumps(result, ensure_ascii=False)))
        resumed_text = "Sir，已按新计划继续；您核对过的副作用不重做。" + (
            "按新计划补做步骤 " + json.dumps(sorted(reopened)) + "。" if reopened else "")
        resumed_receipt = {"task_id": task_id, "status": "resumed", "steer": True, "text": resumed_text}
        db.execute("INSERT OR REPLACE INTO company_steer_cancels(msg_id,task_id,receipt_json,created_at)"
                   " VALUES(?,?,?,?)", (identity or ("task:" + task_id), task_id,
                                        json.dumps(resumed_receipt, ensure_ascii=False), time.time()))
        db.commit()
    service.ledger.decide("ceo", "steer_resumed", {
        "task_id": task_id, "msg_id": identity or ("task:" + task_id),
        "confirmed_effects": sorted(int(i) for i in confirmed), "reopened_steps": sorted(reopened),
        "resumes": metadata["_steer_resumes"]})
    if service.autostart:
        service.start()
    return resumed_receipt


def receive_service(service, text: str, msg_id: str, task_id: str = "", expected_revision=None,
                    audit_detail=None, channel: str = "") -> dict | None:
    if not enabled():
        active = service.ledger.active_task()
        if active:
            service.ledger.decide("secretary", "steer_observed", {
                "task_id": active["id"], **(audit_detail or {"text_hash": hashlib.sha256(text.encode()).hexdigest()})})
        return None
    cancelled = cancel_waiting(service, text, identity=msg_id, channel=channel)
    if cancelled:
        return cancelled
    resumed = resume_waiting(service, text, identity=msg_id, channel=channel)
    if resumed:
        return resumed
    if not task_id:
        with service.ledger.connection() as db:
            rows = db.execute("SELECT id FROM tasks WHERE status IN ('triage','planning','running','review')"
                              " AND owner=? AND (?='' OR source_channel=?) ORDER BY created_at",
                              (service.owner, str(channel or "").strip(), str(channel or "").strip())).fetchall()
        if len(rows) != 1:
            return {"task_id": "", "text": "Sir，请指明要改哪一件公司任务。", "steer": True, "status": "ambiguous"}
        task_id = rows[0][0]
    else:
        # rcst2 medium：显式 task_id（ctx['company_task_id'] 或公开 steer()）原来完全不校验，
        # 可以把改口写进别的服务进程的收件箱，还会借父任务的 email_target 把结果发出去。
        target = service.ledger.get_task(task_id)
        if target is None or not _task_owned_by_service(service, target):
            service.ledger.decide("ceo", "steer_target_rejected",
                                  {"task_id": task_id, "reason": "owner_mismatch", "msg_id": msg_id})
            return {"task_id": task_id, "status": "task_mismatch", "steer": True,
                    "text": "Sir，任务对不上：这单不在本服务名下，不能对它改口。"}
        if not _channel_matches(target, channel):
            service.ledger.decide("ceo", "steer_target_rejected",
                                  {"task_id": task_id, "reason": "channel_mismatch",
                                   "channel": channel, "msg_id": msg_id})
            return {"task_id": task_id, "status": "task_mismatch", "steer": True,
                    "text": f"Sir，任务对不上：这单不是从 {channel} 进来的，不能对它改口。"}
    ensure_task(service.ledger, task_id, service.requests.get(task_id, ""))
    result = observe(service.ledger, task_id, text, msg_id, expected_revision)
    if result["status"] == "waiting_sir":
        return {**result, "text": waiting_text(service.ledger, task_id), "steer": True}
    if result["status"] == "new_task":
        return new_followup(service, task_id, text, msg_id)
    if result["status"] == "queued":
        return {**result, "text": ACK, "steer": True}
    return {**result, "text": "Sir，任务或版本对不上，请确认要改的任务。", "steer": True}


def _step_signature(step: Any) -> str:
    if not isinstance(step, dict):
        return repr(step)
    # A stable business identity is independent of provider/model/parallelization.
    return json.dumps({k: step.get(k) for k in ("role", "goal", "side_effect", "requires_tools", "irreversible")},
                      sort_keys=True, ensure_ascii=False)


def step_fingerprint(step):
    # Fingerprint the persisted (cleaned) form so saved and runtime steps compare equal.
    return hashlib.sha256(json.dumps(clean_plan(step), sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def clean_plan(value):
    """Discard reserved control keys at every untrusted JSON level."""
    if isinstance(value, dict):
        return {k: clean_plan(v) for k, v in value.items() if not str(k).startswith("_steer_")}
    if isinstance(value, list):
        return [clean_plan(v) for v in value]
    return value


def owner_alive(token):
    import company_ledger
    pid = company_ledger.owner_pid(token or "")
    return pid is not None and company_ledger.pid_alive(pid)


def control(ledger, task_id):
    if not enabled():
        return {}
    ensure_schema(ledger)
    with ledger.connection() as db:
        row = db.execute("SELECT control_json FROM company_steer_control WHERE task_id=?", (task_id,)).fetchone()
    if not row:
        return {}
    try:
        value = json.loads(row[0] or "{}")
    except (TypeError, ValueError):
        return {}  # damaged control metadata: treat as no steering state
    return value if isinstance(value, dict) else {}


def plan_revision(ledger, task_id):
    ensure_schema(ledger)
    with ledger.connection() as db:
        row = db.execute("SELECT plan_revision FROM company_steer_control WHERE task_id=?", (task_id,)).fetchone()
    if not row:
        return 0
    value = row[0]
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def waiting_text(ledger, task_id):
    """waiting_sir 的话术：既要说明为什么停，也要给出**两个**出口。"""
    state = control(ledger, task_id)
    exits = (f"可回复‘继续 {task_id}’（您已核对过的副作用不重做，其余按新计划继续），"
             f"或‘取消 {task_id}’（取消后副作用历史不带入重下的任务）。")
    if state.get("_steer_conflicts"):
        return ("Sir，副作用冲突，任务已转 waiting_sir，需您核对："
                + json.dumps(state["_steer_conflicts"], ensure_ascii=False) + "。" + exits)
    if state.get("_steer_pause_reason") == "reentry_limit":
        return ("Sir，这次改口反复触发重排（重入超过上限），任务已转 waiting_sir，"
                "不再自动重跑红队与验收。" + exits)
    # Only the replan-count limit (MAX_REPLANS = 10) reaches this default text;
    # reentry and conflict pauses return their own wording above.
    return f"Sir，已达十次上限，任务已转 waiting_sir。" + exits


def reentries_exhausted(total: int, per_revision: int) -> bool:
    """``PlanChanged`` 重入是否该停了（总次数与单版本次数各有一道闸）。"""
    return total >= MAX_REENTRIES or per_revision >= MAX_REENTRIES_PER_REVISION


def pause(ledger, task_id, reason: str = "limit", detail: dict | None = None) -> None:
    """转 waiting_sir：引导侧状态一定落下；核心表写不进去也不静默重建它。"""
    with ledger.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE company_steer_tasks SET status='waiting_sir',updated_at=? WHERE task_id=?",
                   (time.time(), task_id))
        metadata = db.execute("SELECT control_json FROM company_steer_control WHERE task_id=?",
                              (task_id,)).fetchone()
        try:
            current = json.loads(metadata[0]) if metadata and metadata[0] else {}
        except (TypeError, ValueError):
            current = {}
        if not isinstance(current, dict):
            current = {}
        current["_steer_pause_reason"] = reason
        if detail:
            current["_steer_pause_detail"] = detail
        db.execute("INSERT OR IGNORE INTO company_steer_control(task_id) VALUES(?)", (task_id,))
        db.execute("UPDATE company_steer_control SET control_json=? WHERE task_id=?",
                   (json.dumps(current, ensure_ascii=False), task_id))
        try:
            db.execute("UPDATE tasks SET status='waiting_sir' WHERE id=?", (task_id,))
        except sqlite3.IntegrityError as exc:
            if not str(exc).startswith("CHECK constraint failed"):
                db.rollback()
                raise  # a non-CHECK integrity error is a real failure, not "CHECK not widened"
            # 核心表 CHECK 还没放宽（迁移被中止）：只记引导侧状态，绝不整表重建。
            db.rollback()
            with ledger.connection() as inner:
                inner.execute("BEGIN IMMEDIATE")
                inner.execute("UPDATE company_steer_tasks SET status='waiting_sir',updated_at=? WHERE task_id=?",
                              (time.time(), task_id))
                inner.execute("INSERT OR IGNORE INTO company_steer_control(task_id) VALUES(?)", (task_id,))
                inner.execute("UPDATE company_steer_control SET control_json=? WHERE task_id=?",
                              (json.dumps(current, ensure_ascii=False), task_id))
                inner.commit()
            ledger.decide("ceo", "steer_pause_unsupported",
                          {"task_id": task_id, "reason": reason, "note": "tasks.CHECK 未放宽，未改核心表状态"})
            return
        db.commit()


def _persist_plan(db, task_id, plan, revision_, metadata):
    db.execute("UPDATE company_steer_runtime SET plan_json=? WHERE task_id=?",
               (json.dumps(clean_plan(plan), ensure_ascii=False), task_id))
    db.execute("INSERT OR REPLACE INTO company_steer_control VALUES(?,?,?)",
               (task_id, revision_, json.dumps(metadata, ensure_ascii=False)))


def save_plan(ledger, task_id: str, plan: dict, request: str, binding=None) -> None:
    if not enabled():
        return
    steps = plan.get("steps") if isinstance(plan, dict) else None
    if not isinstance(steps, list) or not steps or not all(isinstance(step, dict) for step in steps):
        raise ValueError("steer_plan_invalid")  # never persist a plan the reader must reject
    ensure_task(ledger, task_id, request)
    with ledger.connection() as db:
        db.execute("INSERT OR IGNORE INTO company_steer_control(task_id) VALUES(?)", (task_id,))
        db.execute("UPDATE company_steer_runtime SET plan_json=? WHERE task_id=?",
                   (json.dumps(clean_plan(plan), ensure_ascii=False), task_id))
        if binding:
            db.execute("UPDATE company_steer_runtime SET dispatch_id=?,model_id=? WHERE task_id=?",
                       (binding[0], binding[1], task_id))
        db.commit()


def execution_end(ledger, task_id):
    if not enabled():
        return
    metadata = control(ledger, task_id)
    metadata["_steer_required_steps"] = []
    with ledger.connection() as db:
        db.execute("UPDATE company_steer_control SET control_json=? WHERE task_id=?",
                   (json.dumps(metadata, ensure_ascii=False), task_id))
        db.commit()


def clean_completed(value) -> dict:
    """Completed-step map with real-int keys and object values only (others dropped)."""
    if not isinstance(value, dict):
        return {}
    return {key: result for key, result in value.items()
            if isinstance(key, int) and not isinstance(key, bool) and key >= 0 and isinstance(result, dict)}


def save_completed(ledger, task_id: str, plan: dict, index: int, result: dict) -> None:
    if not enabled():
        return
    steps = plan.get("steps") if isinstance(plan, dict) else None
    if (not isinstance(steps, list) or not isinstance(index, int) or isinstance(index, bool)
            or not (0 <= index < len(steps)) or not isinstance(result, dict)):
        return  # never persist a checkpoint the reader would have to discard
    rev = plan_revision(ledger, task_id)
    with ledger.connection() as db:
        db.execute("INSERT OR REPLACE INTO company_steer_checkpoints VALUES(?,?,?,?,?)",
                   (task_id, rev, index, json.dumps(steps[index], ensure_ascii=False),
                    json.dumps(result, ensure_ascii=False)))
        db.commit()


def checkpoints(ledger, task_id: str, fallback: dict) -> dict:
    if not enabled():
        return fallback
    state = status(ledger, task_id)
    if not state:
        return fallback
    rev = plan_revision(ledger, task_id)
    try:
        plan = json.loads(state["plan_json"] or '{}')
    except (TypeError, ValueError):
        plan = {}
    if not isinstance(plan, dict):
        plan = {}
    with ledger.connection() as db:
        rows = db.execute("SELECT * FROM company_steer_checkpoints WHERE task_id=? AND revision=? ORDER BY step_index",
                          (task_id, rev)).fetchall()
    # Legacy ordinal-only artifacts cannot authenticate the current plan.
    result = {}
    steps = plan.get("steps") if isinstance(plan.get("steps"), list) else []
    for row in rows:
        try:
            raw_index = row["step_index"]
            if not isinstance(raw_index, int) or isinstance(raw_index, bool):
                continue  # 1.9 / "1" / NULL: damaged, never coerced
            index = raw_index
            if not (0 <= index < len(steps)):
                continue
            if step_fingerprint(json.loads(row["step_json"])) == step_fingerprint(steps[index]):
                value = json.loads(row["result_json"])
                if isinstance(value, dict):
                    result[index] = value
        except (TypeError, ValueError, KeyError):
            continue  # damaged checkpoint row: redo that step rather than crash
    return result


def _system_plan(old_plan: dict, new_plan: dict, completed: dict[int, dict]) -> tuple[dict, int | None, set[int], set[int]]:
    # Keep original positions (never renumber): a damaged entry becomes {} in place.
    old_steps = ([s if isinstance(s, dict) else {} for s in old_plan["steps"]]
                 if isinstance(old_plan.get("steps"), list) else [])
    new_steps = new_plan.get("steps")
    if not isinstance(new_steps, list) or not new_steps or not all(isinstance(s, dict) for s in new_steps):
        raise ValueError("replan_plan_invalid")
    conflict = next((i for i in range(min(len(old_steps), len(new_steps)))
                     if _step_signature(old_steps[i]) != _step_signature(new_steps[i])),
                    min(len(old_steps), len(new_steps)) if len(old_steps) != len(new_steps) else len(new_steps))
    required = set(range(conflict, len(new_steps)))
    blocked = set()
    reuse_map = {}
    effects = [(i, s) for i, s in enumerate(old_steps) if i in completed and
               (s.get("side_effect") or s.get("irreversible") or completed[i].get("side_effect"))]
    raw_history = old_plan.get("_steer_effect_history")
    if not isinstance(raw_history, list):
        raw_history = []
    historic = [e for e in raw_history
                if isinstance(e, dict) and isinstance(e.get("key"), str)
                and isinstance(e.get("index"), int) and not isinstance(e.get("index"), bool)
                and 0 <= e["index"] < max(len(old_plan.get("steps")) if isinstance(old_plan.get("steps"), list) else 0, 1)
                and isinstance(e.get("step"), dict) and isinstance(e.get("result"), dict)]
    for i, step in effects:
        result = completed[i]
        key = result.get("idempotency_key") or str(i)
        if not any(e["key"] == key for e in historic):
            historic.append({"key": key, "index": i, "step": deepcopy(step), "result": deepcopy(result)})
    for i, step in enumerate(new_steps):
        # Exact semantic matches retain the old key even after position changes.
        matches = [j for j, old in effects if _step_signature(old) == _step_signature(step)]
        if matches:
            blocked.add(i)
            reuse_map[str(i)] = matches[0]
        elif i in completed and i >= conflict and any(j == i for j, _ in effects):
            blocked.add(i)
            reuse_map[str(i)] = i
        elif effects and step.get("side_effect") and i >= conflict:
            # A changed/moved irreversible action cannot be proven new. Stop for
            # Sir instead of inventing a fresh idempotency key and repeating it.
            blocked.add(i)
    out = clean_plan(new_plan)
    out.update(_steer_required_steps=sorted(required - blocked),
               _steer_blocked_side_effect_steps=sorted(blocked), _steer_reuse_map=reuse_map,
               _steer_conflict_index=conflict)
    out["_steer_effect_history"] = historic
    out["_steer_effect_results"] = {}
    for i, step in enumerate(new_steps):
        if historic and (step.get("side_effect") or step.get("irreversible")):
            blocked.add(i)
            match = next((e for e in reversed(historic) if _step_signature(e["step"]) == _step_signature(step)), None)
            if match and match["result"].get("status") == "ok":
                out["_steer_effect_results"][str(i)] = deepcopy(match["result"])
    out["_steer_required_steps"] = sorted(required - blocked)
    out["_steer_blocked_side_effect_steps"] = sorted(blocked)
    out["_steer_compensation"] = [{"index": i, "goal": old.get("goal", ""),
                                   "idempotency_key": completed[i].get("idempotency_key", ""),
                                   "output": completed[i].get("output", "")}
                                  for i, old in effects if i >= conflict]
    exact = set(out["_steer_effect_results"])
    unresolved = sorted(i for i in blocked if str(i) not in exact)
    removed_effects = any(not any(_step_signature(e["step"]) == _step_signature(s) for s in new_steps) for e in historic)
    out["_steer_conflicts"] = ([{"kind": "already_happened", "index": e["index"],
        "goal": e["step"].get("goal", ""), "idempotency_key": e["key"],
        "output": e["result"].get("output", "")} for e in historic]
        + [{"kind": "not_executed", "index": i, "goal": new_steps[i].get("goal", "")} for i in unresolved]) if unresolved or removed_effects else []
    return out, conflict, required, blocked


def _prompt(original: str, rows: list[dict], completed: dict, old_plan: dict) -> str:
    return ("Sir 新指令（置顶；同批按序，冲突以最后一条为准）：\n"
            + "\n".join(f"[{r['seq']}] {r['text']}" for r in rows if r["status"] == "pending")
            + "\n\n原始要求：\n" + original
            + "\n\n历次引导：\n" + json.dumps([{k: r[k] for k in ("seq", "text", "status")} for r in rows], ensure_ascii=False)
            + "\n\n旧计划（含步骤可逆性）：\n" + json.dumps(old_plan, ensure_ascii=False)
            + "\n\n已完成步骤及产出（side_effect/irreversible 不能自动重做）：\n" + json.dumps(completed, ensure_ascii=False)
            + "\n输出一个 JSON 对象：{plan: 新计划, diff: 与旧计划差异说明, completed_steps: "
              "[{index: 已完成步骤序号, decision: 复用|重做|需补偿, reason: 理由}]}。"
              "每个已完成步骤必须给判定；最早冲突之前系统强制复用，已发生副作用只列给 Sir。")


def before_step(ledger, task_id: str, plan: dict, request: str,
                completed: dict[int, dict], replan: Callable[[str, dict], dict]) -> tuple[dict, bool]:
    if not enabled():
        return plan, False
    ensure_task(ledger, task_id, request)
    state = status(ledger, task_id)
    if state["status"] == "waiting_sir":
        raise LimitReached()
    captured = pending(ledger, task_id)
    if not captured:
        return plan, False
    if state["replan_count"] >= MAX_REPLANS:
        pause(ledger, task_id)
        ledger.decide("ceo", "steer_limit", {"task_id": task_id, "limit": MAX_REPLANS})
        raise LimitReached()
    with ledger.connection() as db:
        history = [dict(r) for r in db.execute("SELECT * FROM company_steer_inbox WHERE task_id=? ORDER BY seq", (task_id,))]
    # Do not accidentally consume messages received while the CEO is thinking.
    max_seq = captured[-1]["seq"]
    history = [r for r in history if r["seq"] <= max_seq]
    # A crashed/unknown external action is still an effect, not permission to
    # rerun it under a shifted plan index. Include durable effect claims even if
    # the worker never reached finish_step/save_completed.
    completed = deepcopy(completed)
    with ledger.connection() as db:
        effect_rows = db.execute("SELECT * FROM effects WHERE task_id=? AND released_at IS NULL", (task_id,)).fetchall()
    for effect in effect_rows:
        index = effect["step_index"]
        if not isinstance(index, int) or isinstance(index, bool):
            continue  # damaged effect row: never coerced
        if 0 <= index < len(plan.get("steps", [])):
            completed.setdefault(index, {"index": index, "side_effect": True,
                "idempotency_key": effect["key"], "output": effect["output"] or "副作用已认领，结果未知；需 Sir 核对"})
    prompt = _prompt(state["original_request"] or request, history, completed, plan)
    try:
        answer = replan(prompt, plan)
        candidate = answer.get("plan", answer)
        if (not isinstance(candidate, dict) or not isinstance(candidate.get("steps"), list)
                or not candidate["steps"] or not all(isinstance(step, dict) for step in candidate["steps"])):
            raise ValueError("replan_plan_invalid")
        trusted_old = {**clean_plan(plan), **control(ledger, task_id)}
        candidate, conflict, required, blocked = _system_plan(trusted_old, candidate, completed)
        candidate["_steer_revision"] = state["revision"]
        candidate["_steer_instructions"] = [r["text"] for r in history]
        result = {"revision": state["revision"], "conflict_index": conflict,
                  "required_steps": sorted(required - blocked), "blocked_side_effect_steps": sorted(blocked),
                  "msg_ids": [r["msg_id"] for r in captured], "diff": answer.get("diff", "计划已按新指令重排"),
                  "completed_steps": answer.get("completed_steps", []), "plan": candidate}
        outcome = "processed"
    except sqlite3.DatabaseError:
        raise  # ledger integrity/storage failures are real errors, not "replan failed"
    except Exception as exc:  # noqa: BLE001 - a bad CEO answer keeps the current plan
        candidate = plan
        result = {"error": type(exc).__name__, "reason": str(exc)[:200], "note": FAILED_NOTE}
        outcome = "failed"
    prior_control = control(ledger, task_id)
    marks = ",".join("?" for _ in captured)
    with ledger.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        claimed = db.execute("UPDATE company_steer_inbox SET status=?,processed_revision=?,result_json=? WHERE task_id=?"
                   f" AND seq IN ({marks}) AND status='pending'",
                   (outcome, state["revision"], json.dumps(result, ensure_ascii=False), task_id, *[r["seq"] for r in captured]))
        if claimed.rowcount != len(captured):
            # Another before_step processed (some of) these messages first: our
            # plan is stale, so persist nothing and keep the current plan.
            db.rollback()
            return plan, False
        current_plan = db.execute("SELECT plan_json FROM company_steer_runtime WHERE task_id=?", (task_id,)).fetchone()
        try:
            stored_plan = json.loads(current_plan[0]) if current_plan and current_plan[0] else None
        except ValueError:
            stored_plan = None
        if stored_plan is not None and stored_plan != clean_plan(plan):
            # Another boundary replanned from the same old plan first. Our candidate
            # would overwrite its plan: roll back (our messages stay pending) and
            # let the next boundary replan on top of the newer plan.
            db.rollback()
            return plan, False
        bumped = db.execute("UPDATE company_steer_tasks SET replan_count=replan_count+1,updated_at=?"
                            " WHERE task_id=? AND replan_count<?",
                            (time.time(), task_id, MAX_REPLANS))
        if bumped.rowcount != 1:
            # The 10-replan cap was reached by a concurrent boundary. (Newer
            # messages arriving meanwhile stay pending for the next boundary;
            # the atomic inbox claim above already fences concurrent replans.)
            db.rollback()
            return plan, False
        metadata = {k: v for k, v in candidate.items() if k.startswith("_steer_")} if outcome == "processed" else prior_control
        if outcome != "processed":
            metadata.update(_steer_required_steps=[], _steer_conflict_index=len(plan.get("steps", [])))
        _persist_plan(db, task_id, candidate, state["revision"], metadata)
        for i, old_result in completed.items():
            if i < len(plan.get("steps", [])) and i < len(candidate.get("steps", [])) and _step_signature(plan["steps"][i]) == _step_signature(candidate["steps"][i]):
                db.execute("INSERT OR REPLACE INTO company_steer_checkpoints VALUES(?,?,?,?,?)",
                    (task_id, state["revision"], i, json.dumps(candidate["steps"][i], ensure_ascii=False), json.dumps(old_result, ensure_ascii=False)))
        effect_results = metadata.get("_steer_effect_results")
        for i, old_result in (effect_results.items() if isinstance(effect_results, dict) else ()):
            if not str(i).isdigit() or int(i) >= len(candidate.get("steps", [])):
                continue  # out-of-range index from damaged metadata: never index past the plan
            db.execute("INSERT OR REPLACE INTO company_steer_checkpoints VALUES(?,?,?,?,?)",
                (task_id, state["revision"], int(i), json.dumps(candidate["steps"][int(i)], ensure_ascii=False), json.dumps(old_result, ensure_ascii=False)))
        db.commit()
    ledger.decide("ceo", "steer_replanned" if outcome == "processed" else "steer_replan_failed", {"task_id": task_id, **result})
    return candidate, outcome == "processed"


def replan(service, task_id: str, request: str, prompt: str, old_plan: dict, binding=None) -> dict:
    import ceo
    import company_runner
    state = status(service.ledger, task_id) or {}
    binding = binding or ((state.get("dispatch_id"), state.get("model_id")) if state.get("dispatch_id") else None)
    selected = ""
    if binding:
        selected = company_runner.dispatch_bound_model(service.ledger, binding[0], task_id, request,
                                                       binding[1], root=service.root)
        if not selected:
            raise ValueError("ceo_dispatch_binding_invalid")
    reply_line = None
    if service.planner is not None:
        # Injected planner is an in-process test seam (production builds no planner);
        # it is still required to return an object.
        answer = service.planner(prompt)
        if not isinstance(answer, dict):
            raise ValueError("replan_not_object")
    else:
        complete = service.ceo_completer(service.routes.get(task_id), selected_model=selected)
        if selected and ceo.completer_model(complete) != selected:
            raise ValueError("ceo_replan_completer_model_mismatch")
        raw = complete([{"role": "system", "content": "你是该任务绑定的 CEO。只输出要求的 JSON；不要执行工具。"},
                        {"role": "user", "content": prompt}])
        if not isinstance(raw, str):
            raise ValueError("replan_response_not_text")
        # rcst2 medium：原来这里拿不到线路就硬编码 "0.95" 当计划的 relay_line。那是未经
        # 验证的身份声明：来源不明的重排计划会带着伪造的线路标记通过后面的绑定/独立性
        # 判定。拿不到就 fail closed，按原计划继续（FAILED_NOTE），绝不替 CEO 报线路。
        reply_line = ceo.relay_line_of_reply(raw) or ceo.relay_line_of(complete)
        if not reply_line:
            raise ValueError("replan_relay_line_unverified")
        raw = raw.strip()
        if raw.startswith("```"):
            if "\n" not in raw or not raw.endswith("```") or len(raw) < 7:
                raise ValueError("replan_fence_malformed")
            raw = raw.split("\n", 1)[1].rsplit("```", 1)[0]
        answer = json.loads(raw)
        if not isinstance(answer, dict):
            raise ValueError("replan_not_object")
        if not isinstance(answer.get("diff"), str) or not answer["diff"].strip():
            raise ValueError("replan_diff_missing")
        expected = set(checkpoints(service.ledger, task_id, {}))
        with service.ledger.connection() as db:
            effect_indexes = {row[0] for row in db.execute(
                "SELECT step_index FROM effects WHERE task_id=? AND released_at IS NULL", (task_id,)).fetchall()
                if isinstance(row[0], int) and not isinstance(row[0], bool)}
        expected |= {i for i in effect_indexes if 0 <= i < len(old_plan.get("steps") or [])}
        declared = answer.get("completed_steps")
        if (not isinstance(declared, list)
                or any(not isinstance(r, dict) or not isinstance(r.get("index"), int)
                       or isinstance(r.get("index"), bool) for r in declared)
                or len(declared) != len({r.get("index") for r in declared})
                or {r.get("index") for r in declared if isinstance(r, dict)} != expected):
            raise ValueError("replan_completed_decisions_missing")
        if any(r.get("decision") not in {"复用", "重做", "需补偿"} for r in declared):
            raise ValueError("replan_decision_invalid")
    candidate = clean_plan(answer.get("plan", answer))
    if reply_line is not None:
        candidate["relay_line"] = reply_line
    ceo.bind_plan_identity(candidate, selected)
    candidate, errors = service.checked_plan(candidate)
    allowed, reason = service.redteam_plan_allowed(candidate)
    if errors or not allowed:
        raise ValueError("replan_plan_rejected:" + ",".join(errors or [reason]))
    return {"plan": candidate, "diff": answer.get("diff", "计划已按新指令重排"),
            "completed_steps": answer.get("completed_steps", [])}


def boundary(service, task_id: str, plan: dict, request: str, completed: dict, binding=None) -> None:
    if not enabled():
        return
    completed = {**checkpoints(service.ledger, task_id, {}), **clean_completed(completed)}
    had = bool(pending(service.ledger, task_id))
    new, changed = before_step(service.ledger, task_id, plan, request, completed,
                              lambda prompt, old: replan(service, task_id, request, prompt, old, binding))
    if had:
        if changed:
            save_plan(service.ledger, task_id, new, request, binding)
            note = "Sir，CEO 已按新指令重排，最早冲突前的步骤复用，后续按新计划继续。"
            if new.get("_steer_blocked_side_effect_steps") or new.get("_steer_compensation"):
                note += "已发生的副作用不重做，需您处理的冲突：" + json.dumps(new.get("_steer_compensation", []), ensure_ascii=False)
            notice(service, task_id, note)
            service.ledger.decide("ceo", "steer_revision_invalidated", {
                "task_id": task_id, "revision": revision(service.ledger, task_id), "old_reviews_and_acceptance": "invalid"})
            raise PlanChanged(clean_plan(new))
        notice(service, task_id, FAILED_NOTE)
        retained = deepcopy(plan)
        retained["_steer_required_steps"] = []
        retained["_steer_conflict_index"] = len(plan.get("steps", []))
        save_plan(service.ledger, task_id, retained, request, binding)
        raise PlanChanged(retained)


def add_review(ledger, task_id, step_id, round_, model, verdict, findings, *, revision_, phase, plan):
    if not enabled():
        return ledger.add_review(task_id, step_id, round_, model, verdict, findings)
    review_id = 'r-' + uuid.uuid4().hex[:12]
    with ledger.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        current = db.execute('SELECT revision FROM company_steer_tasks WHERE task_id=?', (task_id,)).fetchone()[0]
        if current != revision_:
            db.rollback()
            raise PlanChanged(clean_plan(plan))
        db.execute('INSERT INTO reviews(id,task_id,step_id,round,reviewer_model,verdict,findings_json,created_at) VALUES(?,?,?,?,?,?,?,?)',
            (review_id, task_id, step_id, round_, model, verdict,
             json.dumps(([{**item, "steer_revision": revision_, "phase": phase} if isinstance(item, dict) else item for item in findings] or [{"steer_revision": revision_, "phase": phase}]), ensure_ascii=False), time.time()))
        db.execute('INSERT INTO company_steer_reviews VALUES(?,?,?,?)', (review_id, task_id, revision_, phase))
        db.commit()
    return review_id


def current_passes(db, task_id, revision_):
    return {r[0] for r in db.execute("SELECT s.phase FROM company_steer_reviews s JOIN reviews r ON s.review_id=r.id WHERE s.task_id=? AND s.revision=? AND r.verdict='pass'", (task_id, revision_))}


def phase_begin(ledger, task_id: str, phase: str) -> int:
    if not enabled():
        return 0
    rev = revision(ledger, task_id)
    with ledger.connection() as db:
        db.execute("UPDATE company_steer_runtime SET phase=?,phase_revision=? WHERE task_id=?", (phase, rev, task_id))
        db.commit()
    return rev


def phase_end(service, task_id: str, phase: str, old_revision: int, plan: dict, request: str, completed: dict, binding=None) -> None:
    if not enabled():
        return
    phase_begin(service.ledger, task_id, "execution")
    if revision(service.ledger, task_id) != old_revision or pending(service.ledger, task_id):
        service.ledger.decide("ceo", "steer_phase_stale", {"task_id": task_id, "phase": phase, "old_revision": old_revision})
        boundary(service, task_id, plan, request, completed, binding)
        # Even a failed replan increments the accepted Sir revision. Re-review the
        # retained original plan rather than use the old review/acceptance.
        raise PlanChanged(plan)


def delivery_begin(service, task_id: str, plan: dict, request: str, completed: dict, binding=None) -> None:
    if not enabled():
        return
    # Serialize the final fence with inbox acceptance across processes. Any steer
    # accepted after this transaction belongs to the non-interruptible delivery.
    with service.ledger.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        queued = db.execute("SELECT 1 FROM company_steer_inbox WHERE task_id=? AND status='pending' LIMIT 1",
                            (task_id,)).fetchone()
        current = db.execute("SELECT revision FROM company_steer_tasks WHERE task_id=?", (task_id,)).fetchone()[0]
        valid = current_passes(db, task_id, current) == {"redteam", "acceptance"}
        if not queued and valid:
            db.execute("UPDATE company_steer_runtime SET phase='delivery',phase_revision="
                       "(SELECT revision FROM company_steer_tasks WHERE task_id=?) WHERE task_id=?",
                       (task_id, task_id))
        db.commit()
    if queued or not valid:
        boundary(service, task_id, plan, request, completed, binding)
        raise PlanChanged(plan)


def recover(service) -> None:
    """Reclaim dead-owner steering tasks only; leave ordinary legacy tasks alone."""
    if not enabled():
        return
    import company_ledger
    ensure_schema(service.ledger)
    with service.ledger.connection() as db:
        rows = db.execute("SELECT t.*,s.original_request,r.plan_json FROM tasks t"
            " JOIN company_steer_tasks s ON t.id=s.task_id JOIN company_steer_runtime r ON t.id=r.task_id"
            " WHERE (t.status IN ('triage','planning','running','review') OR (t.status='failed'"
            " AND t.result_summary='服务重启，该任务未完成；未自动重跑。')) AND s.status='active'"
            # Only tasks Sir steered are recovered: the baseline deliberately does not
            # auto-rerun other interrupted company tasks (repeat side effects).
            " AND EXISTS(SELECT 1 FROM company_steer_inbox i WHERE i.task_id=t.id)").fetchall()
    with service.ledger.connection() as db:
        abandoned = db.execute("SELECT t.id,t.owner FROM tasks t JOIN company_steer_runtime r ON t.id=r.task_id WHERE t.status IN ('done','failed') AND r.phase='delivery' AND substr(t.owner,1,?)=?", (len(service.service) + 1, service.service + "/")).fetchall()
    for row in abandoned:
        if not owner_alive(row["owner"]):
            delivery_end(service, row["id"])
    for row in rows:
        token = row["owner"] or ""
        if token == service.owner or not token.startswith(service.service + "/"):
            continue
        pid = company_ledger.owner_pid(token)
        if pid is not None and company_ledger.pid_alive(pid):
            continue
        had_mapping = row["id"] in service.requests
        previous = service.requests.get(row["id"])
        service.requests[row["id"]] = row["original_request"]  # mapped before the row becomes ours
        with service.ledger.connection() as db:
            cur = db.execute("UPDATE tasks SET owner=?,status='triage' WHERE id=? AND owner=? AND status=?",
                             (service.owner, row["id"], token, row["status"]))
            db.commit()
        if cur.rowcount != 1:
            if had_mapping:
                service.requests[row["id"]] = previous  # restore, never drop someone else's mapping
            else:
                service.requests.pop(row["id"], None)
            continue  # state or owner changed meanwhile: not ours to recover
        service.ledger.decide("ceo", "steer_recovered", {"task_id": row["id"], "previous_owner": token})
    # rcst2 high：死进程留下的 waiting_sir 任务原来没人接管 —— 重启后 Sir 既取消不了
    # （owner 是旧 token）也继续不了（没有活着的服务认领它）。这里只换 owner，不动
    # waiting_sir 状态：处置权仍然在 Sir 手里。
    with service.ledger.connection() as db:
        waiting = db.execute("SELECT t.id,t.owner,s.original_request FROM tasks t JOIN company_steer_tasks s ON t.id=s.task_id"
                             " WHERE s.status='waiting_sir' AND t.status='waiting_sir' AND substr(t.owner,1,?)=?",
                             (len(service.service) + 1, service.service + "/")).fetchall()
    for row in waiting:
        token = row["owner"] or ""
        if token == service.owner:
            continue
        pid = company_ledger.owner_pid(token)
        if pid is not None and company_ledger.pid_alive(pid):
            continue
        had_waiting_mapping = row["id"] in service.requests
        previous_waiting = service.requests.get(row["id"])
        service.requests[row["id"]] = row["original_request"] or ""  # mapped before the owner flips
        with service.ledger.connection() as db:
            cur = db.execute("UPDATE tasks SET owner=? WHERE id=? AND owner=? AND status='waiting_sir'"
                             " AND EXISTS(SELECT 1 FROM company_steer_tasks s WHERE s.task_id=tasks.id"
                             " AND s.status='waiting_sir')",
                             (service.owner, row["id"], token))
            db.commit()
        if cur.rowcount != 1:
            if had_waiting_mapping:
                service.requests[row["id"]] = previous_waiting
            else:
                service.requests.pop(row["id"], None)
            continue  # another process adopted it first
        service.ledger.decide("ceo", "steer_waiting_adopted",
                              {"task_id": row["id"], "previous_owner": token})


def delivery_end(service, task_id: str) -> None:
    if not enabled():
        return
    for row in pending(service.ledger, task_id):
        new_followup(service, task_id, row["text"], row["msg_id"])
        with service.ledger.connection() as db:
            marked = db.execute("UPDATE company_steer_inbox SET status='followup' WHERE task_id=? AND seq=?"
                                " AND status='pending'", (task_id, row["seq"]))
            db.commit()
        if marked.rowcount != 1 and pending(service.ledger, task_id):
            return  # not every row was handed over: stay in delivery for the abandoned scan
    # Finished only after every pending follow-up is handed over: a crash mid-loop
    # leaves the phase at delivery so the abandoned scan resumes it (origin-unique
    # follow-ups make the retry idempotent).
    phase_begin(service.ledger, task_id, "finished")
