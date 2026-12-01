"""K1 关口 + 出站诚实记账（opt-in，默认 off）。r4：审批方改为 JARVIS 自审。

2026-10-28 所有者指令：Sir 不是审批人，所有问题由 JARVIS 自己处理。因此本模块
的关口形态从"高风险动作发邮件等 Sir 批"改成"规则分级 + 独立模型复核"：

* ``auto``        —— 确定性规则判为低风险（只读、授权根内写入、白名单体检），
                     记账后直接执行。
* ``self_review`` —— 中高风险（restart-unit、授权根外写入、带网络 sandbox_exec、
                     kernel-update、web.fetch、device.command…）由**另一次独立
                     模型调用**复核，approve 才执行；复核不可用/超时/输出不合法
                     = defer（不执行、可重试），绝不当作 approve。规则说 deny 时
                     即使复核说 approve 也不执行（规则优先，复核根本不会被调用）。
* ``deny``        —— 规则直接拒（restart-unit 不在白名单、写系统目录、未登记的
                     维护子命令）。

分级与复核客户端在 :mod:`jarvis.k1_self_review`；本模块负责持久化与接线。

邮件批复那套代码**保留但从产品路径摘掉**：不再有任何"等 Sir 批"的状态超时接线。
``escalate_to_email()`` / ``reply()`` / ``inbound_decision()`` 仍可用，但只是保留
能力与测试对象；产品路径只把邮件当作 FYI 知会（``notify_fyi()``，不等回复、
不阻塞执行）。

开关：``JARVIS_K1_MODE=off|shadow|on``，缺省 ``off``。

* ``off``    —— 不构造任何对象，产品行为与接入前完全一致。
* ``shadow`` —— 只判定 + 记账，照旧执行（观察期用）。
* ``on``     —— 按上面的三档办事。

记账：每次判定落 ``k1_self_reviews`` 一行（档位、规则、复核原文摘要、决定、
执行结果）。不可撤回动作（kernel-update、restart-unit、security-update、带网络
sandbox、web.fetch、device.command）放行前先落 ``planned``，job 终态后由
``note_outcome()`` 改成 ``committed``/``failed``/``unknown``；结果未知不自动重做。

预算：``autonomy_budget`` 的滚动小时额度超限时 **defer 到下一个窗口**，不再发审批
邮件（``BudgetGuard.before_action`` 返回 ``allowed=False, state=deferred``）。

历史能力（保留，未接线）：``jarvis.approval`` 的 ``RiskLevel`` / ``ApprovalPolicy``
仍提供风险分级口径；``autonomy_budget.AutonomyLedger`` 提供滚动小时预算；
``packaging/mail_bridge.py`` 的 outbox 目录协议（``*.eml`` + ``Message-ID`` 头 +
``mail-bridge/state.json`` 的 ``send_attempts``）被复用，但"写盘成功"只算 queued，
绝不等于已送达。

保留的邮件审批状态机（仅 ``escalate_to_email`` 这条显式路径）::

    PENDING --批复 APPROVE--> APPROVED --release--> 执行
    PENDING --批复 REJECT --> REJECTED（不执行）
    PENDING --超过 expires_ms --> EXPIRED（不执行）

一次性消费用 ``UPDATE ... SET consumed_at=? WHERE token=? AND consumed_at IS NULL
AND status='PENDING'`` 看 rowcount 判定，整个判定在同一 ``BEGIN IMMEDIATE``
事务里完成，因此同一 token 并发批复只有一个赢家。

边界（如实写在报告里）：SMTP 接受 ≠ 用户读到。``reconcile_outbox()`` 只能证明
"mail_bridge 的 sender 返回成功并把文件移进 sent/"，不能证明 Sir 打开过邮件。
复核模型说 approve 也不等于动作一定安全——它只是第二道模型判断，最终责任在
规则表与账本可追溯性上。
"""

from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate
from pathlib import Path
from typing import Any

from jarvis import k1_self_review

MODE_ENV = "JARVIS_K1_MODE"
MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_ON = "on"
MODES = (MODE_OFF, MODE_SHADOW, MODE_ON)

DATA_ENV = "JARVIS_DATA_ROOT"
DB_ENV = "JARVIS_K1_DB"
SIR_EMAIL_ENV = "JARVIS_SIR_EMAIL"
TIMEOUT_ENV = "JARVIS_K1_APPROVAL_TIMEOUT_SECONDS"
# r5：FYI 开关接线（缺省开；显式 off/0/false 才关）。只影响是否写 .eml，不影响执行。
FYI_ENV = "JARVIS_K1_FYI"
#: 2026-11-22 Sir：可反悔的动作 CEO 自审就放行；不可反悔的要 Sir 一次性批复。
#: 缺省 off（保持 r4 行为：只 FYI 知会），产品环境显式开。
ESCALATE_ENV = "JARVIS_K1_ESCALATE_SIR"
_FALSY = {"off", "0", "false", "no", "disable", "disabled"}
DEFAULT_TIMEOUT_SECONDS = 1800
MAX_TARGET_LEN = 200

# 审批 token：前缀 + 32 字节 urlsafe（43 字符），正文里原样回传即可。
TOKEN_PREFIX = "K1-"
_TOKEN_BODY = re.compile(r"\bK1-[A-Za-z0-9_-]{20,64}\b")

DECISION_APPROVE = "APPROVED"
DECISION_REJECT = "REJECTED"

STATUS_PENDING = "PENDING"
STATUS_APPROVED = "APPROVED"
STATUS_REJECTED = "REJECTED"
STATUS_EXPIRED = "EXPIRED"
STATUS_RELEASED = "RELEASED"

_APPROVE_WORDS = ("APPROVE", "APPROVED", "同意", "批准", "通过")
_REJECT_WORDS = ("REJECT", "REJECTED", "拒绝", "驳回", "不同意")

# 判定时只读 Sir 新写的第一段正文，最多扫这么多字符（兜底无空行的极端输入）。
_DECISION_SCAN_LIMIT = 500

# ---------------------------------------------------------------------------
# 风险分级表：按 handler 的真实语义逐条对照，不是凭空拍的。
#
# system.maintain  —— handlers/system_maintain.py 的 COMMANDS 白名单：
#                     restart-unit / kernel-update / security-update 会改服务或
#                     系统状态，判 HIGH；check/disk-report/disk-guard 只读或
#                     写自有日志，判 MEDIUM（记录咨询事件后执行）。
# sandbox.exec     —— handlers/sandbox_exec.py：带 network=True 的出网执行判
#                     HIGH；不带网络的本机沙箱执行判 MEDIUM。
# workspace.write  —— handlers/workspace_write.py：目标路径落在授权根之外判
#                     HIGH（越界写）；根内写判 MEDIUM。
# web.fetch        —— 主动出网取内容，判 HIGH（外部调用）。
# device.*         —— 通过 MCP 指挥 Sir 设备，命令判 MEDIUM、回执判 LOW。
# inventory.generate —— 只读清单，判 LOW。
#
# 未登记的 operation_type 一律按 ApprovalPolicy 的缺省走 HIGH（fail-closed）。
# ---------------------------------------------------------------------------
RISK_RULES: dict[str, Any] = {}
_POLICY: Any | None = None


def _build_policy() -> Any:
    """延迟构造，避免 off 模式下引入 jarvis.approval 的 import 成本/风险。"""
    global _POLICY
    from jarvis.approval import ApprovalPolicy, RiskLevel

    rules = {
        "k0.system.maintain.check": RiskLevel.MEDIUM,
        "k0.system.maintain.disk-report": RiskLevel.MEDIUM,
        "k0.system.maintain.disk-guard": RiskLevel.MEDIUM,
        "k0.system.maintain.restart-unit": RiskLevel.HIGH,
        "k0.system.maintain.kernel-update": RiskLevel.HIGH,
        "k0.system.maintain.security-update": RiskLevel.HIGH,
        "k0.sandbox.exec": RiskLevel.MEDIUM,
        "k0.sandbox.exec.network": RiskLevel.HIGH,
        "k0.web.fetch": RiskLevel.HIGH,
        "k0.workspace.write": RiskLevel.MEDIUM,
        "k0.workspace.write.outside_root": RiskLevel.HIGH,
        "k0.device.command": RiskLevel.MEDIUM,
        "k0.device.receipt": RiskLevel.LOW,
        # Sir 书面授权 JARVIS 自行控制设备、不需逐次批准。放行边界在设备登记的
        # autonomous_tools 和设备侧白名单；这里照常审计。
        "k0.device.agent": RiskLevel.LOW,
        "k0.skill.read": RiskLevel.LOW,
        "k0.inventory.generate": RiskLevel.LOW,
        "k1.autonomy_budget.exceeded": RiskLevel.HIGH,
    }
    RISK_RULES.clear()
    RISK_RULES.update({name: risk.value for name, risk in rules.items()})
    _POLICY = ApprovalPolicy(rules)
    return _POLICY


def risk_level_value(operation_type: str) -> str:
    """仅用于观测/报告：给定 operation_type 的判定值。"""
    if _POLICY is None:
        _build_policy()
    assert _POLICY is not None
    return _POLICY.classify(operation_type).value


def k1_mode(environ: Mapping[str, str] | None = None) -> str:
    """读取开关。非法值一律折回 off（fail-closed 到"与现在一致"）。"""
    raw = (environ if environ is not None else os.environ).get(MODE_ENV, "")
    value = raw.strip().lower()
    return value if value in MODES else MODE_OFF


def _env_flag(environ: Mapping[str, str] | None, key: str, *, default: bool) -> bool:
    """布尔环境变量：缺省用 default；显式 off/0/false/no/disable 视为关，其余视为开。"""
    raw = str((environ if environ is not None else os.environ).get(key, "")).strip().lower()
    if not raw:
        return default
    return raw not in _FALSY


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _sha16(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _target_text(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text[:MAX_TARGET_LEN]


def _params_digest(params: Mapping[str, Any]) -> str:
    return _sha16(json.dumps(dict(params), sort_keys=True, default=str, separators=(",", ":")))


def _outside_roots(path_value: str, roots: tuple[str, ...]) -> bool:
    candidate = Path(path_value).expanduser()
    try:
        resolved = candidate.resolve()
    except OSError:
        resolved = candidate
    for root in roots:
        try:
            resolved.relative_to(Path(root).expanduser().resolve())
            return False
        except (ValueError, OSError):
            continue
    return True


AUTHORIZED_WRITE_ROOTS: tuple[str, ...] = (
    _site_path("/var/lib/jarvis"),
    "/var/lib/jarvisdev",
    "/tmp/jarvis-work",
)


def assess(kind: str, params: Mapping[str, Any], *, network: bool = False) -> tuple[str, str, str]:
    """按 handler 语义给出 (risk, operation_type, target)。

    不读文件、不做 IO，纯函数；参数来自已经通过 handler 校验的 TaskRequest。
    """
    params = dict(params or {})
    if kind == "system.maintain":
        command = str(params.get("command", "")).strip()
        operation = f"k0.system.maintain.{command}" if command else "k0.system.maintain.unknown"
        unit = params.get("unit")
        target = f"{command}:{unit}" if unit else command or "system.maintain"
        return risk_level_value(operation), operation, _target_text(target)
    if kind == "sandbox.exec":
        argv = params.get("argv") or []
        operation = "k0.sandbox.exec.network" if network else "k0.sandbox.exec"
        target = f"sandbox:{_sha16(json.dumps(argv, default=str))}"
        return risk_level_value(operation), operation, target
    if kind == "workspace.write":
        path = str(params.get("path", ""))
        # handler 只接受 job 工作区内的相对路径（validate→split_relpath 拒绝逃逸），
        # 因此相对路径一律是"授权根内写"；绝对路径才需要查授权根。
        outside = Path(path).is_absolute() and _outside_roots(path, AUTHORIZED_WRITE_ROOTS)
        operation = "k0.workspace.write.outside_root" if outside else "k0.workspace.write"
        return risk_level_value(operation), operation, _target_text(f"write:{path}")
    if kind == "web.fetch":
        url = str(params.get("url", ""))
        return risk_level_value("k0.web.fetch"), "k0.web.fetch", _target_text(f"fetch:{url}")
    if kind == "device.command":
        device = str(params.get("device", ""))
        return (
            risk_level_value("k0.device.command"),
            "k0.device.command",
            _target_text(f"device:{device}:{_params_digest(params)}"),
        )
    if kind == "device.receipt":
        return (
            risk_level_value("k0.device.receipt"),
            "k0.device.receipt",
            _target_text(f"receipt:{params.get('receipt_id', '')}"),
        )
    if kind == "device.agent":
        device = str(params.get("device_id", ""))
        action = str(params.get("action", ""))
        return (
            risk_level_value("k0.device.agent"),
            "k0.device.agent",
            _target_text(f"device-agent:{device}:{action}:{_params_digest(params)}"),
        )
    if kind == "skill.read":
        name = str(params.get("name", ""))
        return risk_level_value("k0.skill.read"), "k0.skill.read", _target_text(f"skill:{name}")
    if kind == "inventory.generate":
        return risk_level_value("k0.inventory.generate"), "k0.inventory.generate", "inventory"
    operation = f"k0.{kind}"
    return risk_level_value(operation), operation, _target_text(f"{kind}:{_params_digest(params)}")


# ---------------------------------------------------------------------------
# 持久层
# ---------------------------------------------------------------------------

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS k1_approvals (
        id INTEGER PRIMARY KEY,
        approval_id TEXT NOT NULL UNIQUE,
        task_kind TEXT NOT NULL,
        target TEXT NOT NULL,
        operation_type TEXT NOT NULL,
        risk TEXT NOT NULL,
        actor TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        status TEXT NOT NULL,
        token TEXT NOT NULL UNIQUE,
        smtp_message_id TEXT NOT NULL,
        created_ms INTEGER NOT NULL,
        expires_ms INTEGER NOT NULL,
        decided_ms INTEGER,
        decided_by TEXT,
        consumed_at INTEGER,
        note TEXT
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS k1_one_pending ON k1_approvals(task_kind, target) "
    "WHERE status = 'PENDING'",
    """CREATE TABLE IF NOT EXISTS k1_events (
        id INTEGER PRIMARY KEY,
        approval_id TEXT,
        event TEXT NOT NULL,
        created_ms INTEGER NOT NULL,
        payload_json TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS k1_outbox (
        message_id TEXT PRIMARY KEY,
        approval_id TEXT NOT NULL,
        actor TEXT NOT NULL,
        task_kind TEXT NOT NULL,
        target TEXT NOT NULL,
        file_name TEXT NOT NULL,
        created_ms INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS k1_budget_grants (
        id INTEGER PRIMARY KEY,
        action_type TEXT NOT NULL,
        approval_id TEXT NOT NULL UNIQUE,
        granted_ms INTEGER NOT NULL,
        consumed_at INTEGER
    )""",
    # r4：自审账本。每次判定一行：档位、规则命中、复核原文摘要、决定、执行结果。
    """CREATE TABLE IF NOT EXISTS k1_self_reviews (
        id INTEGER PRIMARY KEY,
        review_id TEXT NOT NULL UNIQUE,
        job_id TEXT,
        task_kind TEXT NOT NULL,
        operation_type TEXT NOT NULL,
        target TEXT NOT NULL,
        risk TEXT NOT NULL,
        tier TEXT NOT NULL,
        rule TEXT NOT NULL,
        rule_reason TEXT NOT NULL,
        mode TEXT NOT NULL,
        irreversible INTEGER NOT NULL,
        review_model TEXT,
        review_decision TEXT,
        review_reason TEXT,
        review_raw TEXT,
        decision TEXT NOT NULL,
        outcome TEXT NOT NULL,
        fyi_file TEXT,
        created_ms INTEGER NOT NULL,
        updated_ms INTEGER NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS k1_self_reviews_job ON k1_self_reviews(job_id)",
    "CREATE INDEX IF NOT EXISTS k1_self_reviews_kind ON k1_self_reviews(task_kind, id)",
)


class K1Error(RuntimeError):
    """K1 前置条件失败；调用方不得执行动作。"""


class ApprovalStore:
    """K1 自己的 SQLite 存储：审批记录、事件、出站台账、预算放行单。"""

    def __init__(self, path: str | Path, *, clock_ms: Callable[[], int] = _now_ms) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._clock = clock_ms
        self.connection = sqlite3.connect(str(self.path), autocommit=True, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA busy_timeout=8000")
        for statement in _SCHEMA:
            self.connection.execute(statement)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> ApprovalStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @contextmanager
    def _immediate(self) -> Iterator[sqlite3.Connection]:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield self.connection
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise
        else:
            self.connection.execute("COMMIT")

    # -- 写 ---------------------------------------------------------------
    def insert_pending(
        self,
        *,
        approval_id: str,
        task_kind: str,
        target: str,
        operation_type: str,
        risk: str,
        actor: str,
        payload_json: str,
        token: str,
        message_id: str,
        now: int,
        timeout_s: int,
    ) -> tuple[dict[str, Any], bool]:
        """落一条 PENDING；同 (task_kind,target) 已有 PENDING 时返回旧的。"""
        expires = now + timeout_s * 1000
        try:
            with self._immediate() as conn:
                conn.execute(
                    "INSERT INTO k1_approvals(approval_id,task_kind,target,operation_type,risk,"
                    "actor,payload_json,status,token,smtp_message_id,created_ms,expires_ms) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        approval_id,
                        task_kind,
                        target,
                        operation_type,
                        risk,
                        actor,
                        payload_json,
                        STATUS_PENDING,
                        token,
                        message_id,
                        now,
                        expires,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM k1_approvals WHERE approval_id=?", (approval_id,)
                ).fetchone()
                return dict(row), True
        except sqlite3.IntegrityError:
            with self._immediate() as conn:
                row = conn.execute(
                    "SELECT * FROM k1_approvals WHERE task_kind=? AND target=? AND status=?",
                    (task_kind, target, STATUS_PENDING),
                ).fetchone()
            if row is None:  # token 撞了（极不可能），换 token 重试一次由调用方决定
                raise K1Error("pending insert conflicted but no pending row found") from None
            return dict(row), False

    def event(
        self, approval_id: str | None, event: str, *, payload: Mapping[str, Any] | None = None
    ) -> None:
        with self._immediate() as conn:
            conn.execute(
                "INSERT INTO k1_events(approval_id,event,created_ms,payload_json) VALUES (?,?,?,?)",
                (
                    approval_id,
                    event,
                    self._clock(),
                    json.dumps(dict(payload or {}), sort_keys=True),
                ),
            )

    def record_outbox(
        self,
        *,
        message_id: str,
        approval_id: str,
        actor: str,
        task_kind: str,
        target: str,
        file_name: str,
    ) -> None:
        with self._immediate() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO k1_outbox(message_id,approval_id,actor,task_kind,target,file_name,created_ms) "
                "VALUES (?,?,?,?,?,?,?)",
                (message_id, approval_id, actor, task_kind, target, file_name, self._clock()),
            )

    # -- 自审账本（r4） ----------------------------------------------------
    def insert_self_review(
        self,
        *,
        review_id: str,
        job_id: str | None,
        task_kind: str,
        operation_type: str,
        target: str,
        risk: str,
        tier: str,
        rule: str,
        rule_reason: str,
        mode: str,
        irreversible: bool,
        decision: str,
        outcome: str,
    ) -> dict[str, Any]:
        now = self._clock()
        with self._immediate() as conn:
            conn.execute(
                "INSERT INTO k1_self_reviews(review_id,job_id,task_kind,operation_type,target,"
                "risk,tier,rule,rule_reason,mode,irreversible,decision,outcome,created_ms,updated_ms) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    review_id,
                    job_id,
                    task_kind,
                    operation_type,
                    target,
                    risk,
                    tier,
                    rule,
                    rule_reason,
                    mode,
                    1 if irreversible else 0,
                    decision,
                    outcome,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM k1_self_reviews WHERE review_id=?", (review_id,)
            ).fetchone()
        return dict(row)

    def update_self_review(self, review_id: str, **fields: Any) -> None:
        allowed = {
            "job_id",
            "review_model",
            "review_decision",
            "review_reason",
            "review_raw",
            "decision",
            "outcome",
            "fyi_file",
        }
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return
        assignments = ",".join(f"{key}=?" for key in updates)
        values = list(updates.values())
        with self._immediate() as conn:
            conn.execute(
                f"UPDATE k1_self_reviews SET {assignments},updated_ms=? WHERE review_id=?",  # noqa: S608 - 列名白名单
                (*values, self._clock(), review_id),
            )

    def finish_planned_self_review(
        self, review_id: str, *, outcome: str, event: str, payload: Mapping[str, Any]
    ) -> bool:
        """CAS one owned planned row and its receipt in the same transaction."""
        with self._immediate() as conn:
            changed = conn.execute(
                "UPDATE k1_self_reviews SET outcome=?,updated_ms=? "
                "WHERE review_id=? AND outcome='planned'",
                (outcome, self._clock(), review_id),
            ).rowcount
            if not changed:
                return False
            conn.execute(
                "INSERT INTO k1_events(approval_id,event,created_ms,payload_json) VALUES (?,?,?,?)",
                (review_id, event, self._clock(), json.dumps(dict(payload), sort_keys=True)),
            )
        return True

    def planned_self_reviews(
        self,
        *,
        after_id: int = 0,
        limit: int = 200,
        job_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Bounded retry queue; primary-key cursor rotates past nonterminal jobs.

        No schema/index migration: SQLite may scan history, but only planned
        rows cross the SQL boundary and memory/result work is capped at 200.
        """
        values: list[Any] = [int(after_id)]
        job_clause = ""
        if job_id is not None:
            job_clause = " AND job_id=?"
            values.append(job_id)
        values.append(max(1, min(int(limit), 200)))
        rows = self.connection.execute(
            "SELECT * FROM k1_self_reviews WHERE outcome='planned' AND id>?"
            + job_clause
            + " ORDER BY id ASC LIMIT ?",
            tuple(values),
        ).fetchall()
        return [dict(row) for row in rows]

    def self_reviews(
        self, *, job_id: str | None = None, task_kind: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        values: list[Any] = []
        if job_id is not None:
            clauses.append("job_id=?")
            values.append(job_id)
        if task_kind is not None:
            clauses.append("task_kind=?")
            values.append(task_kind)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        values.append(int(limit))
        rows = self.connection.execute(
            f"SELECT * FROM k1_self_reviews{where} ORDER BY id DESC LIMIT ?",  # noqa: S608 - 只有白名单片段
            tuple(values),
        ).fetchall()
        return [dict(row) for row in rows]

    def recent_same_kind(self, task_kind: str, *, limit: int = 5) -> list[dict[str, Any]]:
        """最近同类任务结果（只给复核用的最小事实：档位/决定/结果/时间）。"""

        rows = self.self_reviews(task_kind=task_kind, limit=limit)
        recent: list[dict[str, Any]] = []
        for row in rows:
            recent.append(
                {
                    "tier": row["tier"],
                    "rule": row["rule"],
                    "decision": row["decision"],
                    "outcome": row["outcome"],
                    "review_decision": row["review_decision"],
                    "created_ms": row["created_ms"],
                }
            )
        return recent

    def consume(
        self, token: str, *, decision: str, actor: str
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """原子消费。返回 (ok, reason, row_before_update)。"""
        if decision not in (DECISION_APPROVE, DECISION_REJECT):
            raise ValueError("decision must be APPROVED or REJECTED")
        now = self._clock()
        with self._immediate() as conn:
            row = conn.execute("SELECT * FROM k1_approvals WHERE token=?", (token,)).fetchone()
            if row is None:
                return False, "unknown_token", None
            record = dict(row)
            if record["consumed_at"] is not None:
                return False, "token_consumed", record
            if record["status"] != STATUS_PENDING:
                return False, record["status"].lower(), record
            if int(record["expires_ms"]) <= now:
                conn.execute(
                    "UPDATE k1_approvals SET status=? WHERE id=? AND status=?",
                    (STATUS_EXPIRED, record["id"], STATUS_PENDING),
                )
                conn.execute(
                    "INSERT INTO k1_events(approval_id,event,created_ms,payload_json) VALUES (?,?,?,?)",
                    (record["approval_id"], "approval.expired", now, "{}"),
                )
                return False, "expired", record
            cursor = conn.execute(
                "UPDATE k1_approvals SET status=?,decided_ms=?,decided_by=?,consumed_at=?,note=? "
                "WHERE token=? AND consumed_at IS NULL AND status=?",
                (decision, now, actor, now, f"email:{decision}", token, STATUS_PENDING),
            )
            if cursor.rowcount != 1:
                return False, "race_lost", record
            if decision == DECISION_APPROVE and record["task_kind"] == "autonomy.budget":
                key = (
                    record["target"].split(":", 1)[1]
                    if ":" in record["target"]
                    else record["target"]
                )
                conn.execute(
                    "INSERT OR IGNORE INTO k1_budget_grants(action_type,approval_id,granted_ms) VALUES (?,?,?)",
                    (key, record["approval_id"], now),
                )
            conn.execute(
                "INSERT INTO k1_events(approval_id,event,created_ms,payload_json) VALUES (?,?,?,?)",
                (record["approval_id"], f"approval.{decision.lower()}", now, "{}"),
            )
            record["status"] = decision
            return True, decision.lower(), record

    def mark_released(self, approval_id: str) -> bool:
        """原子把 APPROVED 置为 RELEASED；同一审批单只放行一次。"""

        with self._immediate() as conn:
            cursor = conn.execute(
                "UPDATE k1_approvals SET status=? WHERE approval_id=? AND status=?",
                (STATUS_RELEASED, approval_id, DECISION_APPROVE),
            )
            if cursor.rowcount != 1:
                return False
            conn.execute(
                "INSERT INTO k1_events(approval_id,event,created_ms,payload_json) VALUES (?,?,?,?)",
                (approval_id, "approval.released", self._clock(), "{}"),
            )
            return True

    def sweep_expired(self) -> int:
        now = self._clock()
        with self._immediate() as conn:
            rows = conn.execute(
                "SELECT approval_id FROM k1_approvals WHERE status=? AND expires_ms<=?",
                (STATUS_PENDING, now),
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE k1_approvals SET status=? WHERE approval_id=? AND status=?",
                    (STATUS_EXPIRED, row["approval_id"], STATUS_PENDING),
                )
                conn.execute(
                    "INSERT INTO k1_events(approval_id,event,created_ms,payload_json) VALUES (?,?,?,?)",
                    (row["approval_id"], "approval.expired", now, "{}"),
                )
            return len(rows)

    def take_grant(self, action_type: str) -> str | None:
        now = self._clock()
        with self._immediate() as conn:
            row = conn.execute(
                "SELECT id,approval_id FROM k1_budget_grants WHERE action_type=? AND consumed_at IS NULL "
                "ORDER BY id LIMIT 1",
                (action_type,),
            ).fetchone()
            if row is None:
                return None
            updated = conn.execute(
                "UPDATE k1_budget_grants SET consumed_at=? WHERE id=? AND consumed_at IS NULL",
                (now, row["id"]),
            )
            return row["approval_id"] if updated.rowcount == 1 else None

    # -- 读 ---------------------------------------------------------------
    def get(self, approval_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM k1_approvals WHERE approval_id=?", (approval_id,)
        ).fetchone()
        return dict(row) if row else None

    def by_token(self, token: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM k1_approvals WHERE token=?", (token,)
        ).fetchone()
        return dict(row) if row else None

    def list(self, *, status: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM k1_approvals"
        args: tuple[Any, ...] = ()
        if status is not None:
            sql += " WHERE status=?"
            args = (status,)
        rows = self.connection.execute(sql + " ORDER BY id", args).fetchall()
        return [dict(row) for row in rows]

    def events(self, approval_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM k1_events"
        args: tuple[Any, ...] = ()
        if approval_id is not None:
            sql += " WHERE approval_id=?"
            args = (approval_id,)
        return [dict(row) for row in self.connection.execute(sql + " ORDER BY id", args)]


# ---------------------------------------------------------------------------
# 出站邮件
# ---------------------------------------------------------------------------


def _fmt_ms(ms: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(ms / 1000))


def approval_body(row: Mapping[str, Any]) -> str:
    """审批邮件正文（不含任何密钥；token 本身是一次性单据）。"""
    payload: Any
    try:
        payload = json.loads(str(row["payload_json"]))
    except ValueError:
        payload = str(row["payload_json"])
    return "\n".join(
        (
            "JARVIS 高风险动作审批请求",
            "",
            f"审批单号: {row['approval_id']}",
            f"任务类型: {row['task_kind']}",
            f"目标: {row['target']}",
            f"风险级别: {row['risk']}",
            f"操作类型: {row['operation_type']}",
            f"触发者: {row['actor']}",
            f"创建时间: {_fmt_ms(int(row['created_ms']))}",
            f"超时时间: {_fmt_ms(int(row['expires_ms']))}（超时未批复自动 EXPIRED，不执行）",
            "",
            "要做的事（待批准后才执行）:",
            "```",
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, default=str),
            "```",
            "",
            "影响面:",
            f"- 该动作会以 K0 任务 {row['task_kind']} 在服务器上真实执行。",
            "- 批准即放行同一 (task_kind,target) 的这一条记录；拒绝或超时则永不执行。",
            "",
            f"一次性 token: {row['token']}",
            "",
            "批复方式: 回复本邮件（保留 token 原文，必要时也保留审批单号），",
            "正文第一行写 APPROVE 或 REJECT（中文“批准/同意”“拒绝/驳回”同样识别）。",
            "只有 Sir 注册邮箱、token 完全匹配且未被消费过的回复才算数。",
        )
    )


def write_outbox_draft(
    outbox_dir: str | Path,
    *,
    message_id: str,
    to_addr: str,
    subject: str,
    text: str,
    file_stem: str,
    urgency: str = "high",
    kind: str | None = None,
) -> Path:
    """按 mail_bridge 的 outbox 协议落一个 .eml（queued，不等于已送达）。"""
    outbox = Path(outbox_dir)
    outbox.mkdir(parents=True, exist_ok=True, mode=0o700)
    message = EmailMessage()
    message["Message-ID"] = message_id
    message["Date"] = formatdate(localtime=True)
    message["From"] = "jarvis@localhost"
    message["To"] = to_addr
    message["Subject"] = subject
    message["X-JARVIS-Channel"] = "email"
    message["X-JARVIS-Urgency"] = urgency
    if kind:
        message["X-JARVIS-Kind"] = kind
    message.set_content(text)
    path = outbox / f"{file_stem}.eml"
    tmp = path.with_suffix(".eml.tmp")
    tmp.write_bytes(message.as_bytes())
    try:
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return path


def _message_id(approval_id: str) -> str:
    return f"<k1-{approval_id}@jarvis.local>"


# ---------------------------------------------------------------------------
# 闸门
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GateDecision:
    approval_id: str
    status: str
    risk: str
    operation_type: str
    target: str
    blocks: bool
    created: bool
    expires_ms: int

    def view(self) -> dict[str, Any]:
        return {
            "state": "awaiting_approval",
            "error_code": "k1_approval_" + self.status.lower(),
            "kind": self.operation_type,
            "job_id": None,
            "approval_id": self.approval_id,
            "approval_status": self.status,
            "risk": self.risk,
            "target": self.target,
            "expires_ms": self.expires_ms,
            "blocked": self.blocks,
            "created": self.created,
        }


@dataclass(frozen=True)
class SelfReviewDecision:
    """r4：自审关口的判定结果。blocks=True 时调用方不得执行该动作。"""

    review_id: str
    tier: str
    state: str
    risk: str
    operation_type: str
    target: str
    rule: str
    reason: str
    irreversible: bool
    review_model: str | None = None
    review_decision: str | None = None
    blocks: bool = True
    error_code: str = ""

    def view(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "error_code": self.error_code or self.rule,
            "kind": self.operation_type,
            "job_id": None,
            "review_id": self.review_id,
            "tier": self.tier,
            "risk": self.risk,
            "target": self.target,
            "blocked": self.blocks,
            "rule": self.rule,
            "reason": self.reason,
            "irreversible": self.irreversible,
            "review_model": self.review_model,
            "review_decision": self.review_decision,
        }


@dataclass(frozen=True)
class ReplyResult:
    ok: bool
    reason: str
    approval: dict[str, Any] | None = None


class K1ApprovalGate:
    def __init__(
        self,
        store: ApprovalStore,
        *,
        mode: str,
        sir_address: str = "",
        outbox_dir: str | Path,
        timeout_s: int = DEFAULT_TIMEOUT_SECONDS,
        reviewer: Any = None,
        fyi_enabled: bool = True,
        escalate_sir: bool = False,
        data_root: str | Path | None = None,
        adjudicator: Callable[[list[dict[str, str]]], str] | None = None,
        adjudicator_model: str = "",
        clock_ms: Callable[[], int] = _now_ms,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        if mode not in (MODE_SHADOW, MODE_ON):
            raise K1Error("gate requires mode shadow|on")
        address = (sir_address or "").strip().lower()
        if address and "@" not in address:
            raise K1Error("sir_address must be a real email address when provided")
        # 分级用的环境（白名单等）必须与构造闸门时同一份，不能偷偷读 os.environ。
        self.environ: Mapping[str, str] | None = dict(environ) if environ is not None else None
        self.store = store
        self.mode = mode
        # r4：邮件只是 FYI 知会，地址可以缺省（缺省则不发信，只记账）。
        self.sir_address = address
        self.outbox_dir = Path(outbox_dir)
        self.timeout_s = int(timeout_s)
        # r4：复核客户端；None 表示复核不可用 -> self_review 一律 defer。
        self.reviewer = reviewer
        self.fyi_enabled = bool(fyi_enabled)
        # 2026-11-22：不可撤回动作（重启/内核/安全更新/出网执行/指挥设备）在自审
        # 通过之后还要 Sir 一次性批复；缺省 off 保持 r4 的“只知会”行为。
        self.escalate_sir = bool(escalate_sir)
        # 告警台落点：复核缺席时往这里写一条（None = 只记日志，不落告警）。
        self.data_root = Path(data_root) if data_root is not None else None
        # 2026-11-22 Sir：K1 拿不准的事交给 CEO 终裁（他不当审批人）。
        self.adjudicator = adjudicator
        self.adjudicator_model = str(adjudicator_model or "") or None
        self._clock = clock_ms
        self.budget: BudgetGuard | None = None

    # -- 分级 -------------------------------------------------------------
    def consider(
        self,
        *,
        task_kind: str,
        params: Mapping[str, Any],
        network: bool,
        payload: Mapping[str, Any],
        actor: str,
        on_review: Callable[[str], None] | None = None,
    ) -> SelfReviewDecision | None:
        """JARVIS 自审：规则分级 -> （必要时）独立模型复核。

        返回 None 表示放行（照常执行）；返回 SelfReviewDecision 表示拦住。
        规则 deny 时不调用复核（规则优先）。shadow 只记账、一律放行。
        on_review 在本次记录持久化后接收其精确 ID；不改变放行返回 None 的契约。
        """

        risk, operation_type, target = assess(task_kind, params, network=network)
        grade = k1_self_review.classify(
            task_kind,
            params,
            risk=risk,
            operation_type=operation_type,
            network=network,
            environ=self.environ,
        )
        irreversible = k1_self_review.is_irreversible(operation_type)
        now = self._clock()
        review_id = f"K1S-{now:x}-{secrets.token_hex(4)}"
        job_id = payload.get("job_id")
        job_id = str(job_id) if isinstance(job_id, str) and job_id else None

        def _record(
            *,
            decision: str,
            outcome: str,
            outcome_review: k1_self_review.ReviewOutcome | None = None,
        ) -> dict[str, Any]:
            row = self.store.insert_self_review(
                review_id=review_id,
                job_id=job_id,
                task_kind=task_kind,
                operation_type=operation_type,
                target=target,
                risk=risk,
                tier=grade.tier,
                rule=grade.rule,
                rule_reason=grade.reason,
                mode=self.mode,
                irreversible=irreversible,
                decision=decision,
                outcome=outcome,
            )
            # Per-invocation ownership, never inferred from shared ledger history.
            if on_review is not None:
                on_review(review_id)
            return row

        # -- shadow：只判定记账，照旧执行 --------------------------------
        if self.mode == MODE_SHADOW:
            # Observation is not non-execution; all shadow receipts belong to
            # the submitted execution and must remain reconcilable.
            _record(decision="observe", outcome="planned")
            self.store.event(
                review_id,
                "self_review.observed",
                payload={
                    "task_kind": task_kind,
                    "tier": grade.tier,
                    "rule": grade.rule,
                    "operation_type": operation_type,
                    "irreversible": irreversible,
                },
            )
            return None

        # -- 规则 deny：直接拒，复核连调用都不调用 ----------------------
        if grade.tier == k1_self_review.TIER_DENY:
            _record(decision="deny", outcome="skipped")
            self.store.event(
                review_id,
                "self_review.denied",
                payload={
                    "rule": grade.rule,
                    "reason": grade.reason,
                    "operation_type": operation_type,
                },
            )
            self._fyi(review_id, task_kind, operation_type, target, grade, None, "denied")
            return SelfReviewDecision(
                review_id=review_id,
                tier=grade.tier,
                state="denied",
                risk=risk,
                operation_type=operation_type,
                target=target,
                rule=grade.rule,
                reason=grade.reason,
                irreversible=irreversible,
            )

        # -- auto：记账后直接执行 ---------------------------------------
        if grade.tier == k1_self_review.TIER_AUTO:
            _record(decision="execute", outcome="planned" if irreversible else "skipped")
            self.store.event(
                review_id,
                "self_review.auto",
                payload={"rule": grade.rule, "operation_type": operation_type},
            )
            return None

        # -- self_review：独立模型复核 ---------------------------------
        recent = self.store.recent_same_kind(task_kind)
        messages = k1_self_review.build_messages(
            task_kind=task_kind,
            params=params,
            grade=grade,
            risk=risk,
            operation_type=operation_type,
            irreversible=irreversible,
            recent=recent,
        )
        if self.reviewer is None:
            import logging

            logging.getLogger(__name__).warning("no_review_model_assigned: K1 self_review deferred")
            self._alert_review_unavailable("no_review_model_assigned：未分配可用的独立复核模型")
            outcome = k1_self_review.ReviewOutcome(
                decision=k1_self_review.DECISION_DEFER,
                reason="no_review_model_assigned：未分配可用的独立复核模型，任务未执行",
            )
        else:
            outcome = self.reviewer.review(messages)
            if outcome.decision == k1_self_review.DECISION_DEFER and (
                "不可用" in (outcome.reason or "")
            ):
                # 有候选但全都不通（欠费/线路挂/凭据失效）。复核缺席必须让 Sir
                # 看得见，否则就是 11-18 那种「安静地什么都不做」。
                self._alert_review_unavailable(outcome.reason or "")
        # 复核说 approve 也只是一种输入；规则已经放行的动作才可能走到这里。
        approve = outcome.decision == k1_self_review.DECISION_APPROVE
        reject = outcome.decision == k1_self_review.DECISION_REJECT
        released: str | None = None
        awaiting: str | None = None
        # 2026-11-22 Sir：K1 拿不准的事不要找他，直接让 CEO 抉择。
        # 只有「不可撤回 + 复核没放行（defer/不可用）」才需要这次第二意见；
        # 复核明确 reject 是模型在说「这主意本身不行」，不必再问谁。
        if (
            irreversible
            and not reject
            and not approve
            and not self.escalate_sir
            and k1_self_review.requires_sir_approval(operation_type)
        ):
            verdict = self._ceo_adjudicate(messages, operation_type, target)
            if verdict is None:
                _record(decision="block", outcome="skipped", outcome_review=outcome)
                self.store.update_self_review(
                    review_id,
                    review_model=outcome.model,
                    review_decision=outcome.decision,
                    review_reason=outcome.reason,
                    review_raw=outcome.raw,
                )
                self.store.event(
                    review_id,
                    "ceo_adjudication.unavailable",
                    payload={"operation_type": operation_type, "target": target},
                )
                return SelfReviewDecision(
                    review_id=review_id,
                    tier=grade.tier,
                    state="deferred",
                    risk=risk,
                    operation_type=operation_type,
                    target=target,
                    rule=grade.rule,
                    reason="复核不确定，且 CEO 裁决不可用；动作不执行（fail closed）",
                    irreversible=True,
                    review_model=outcome.model,
                    review_decision=outcome.decision,
                    error_code="ceo_adjudicator_unavailable",
                )
            self.store.event(
                review_id,
                "ceo_adjudication.decided",
                payload={
                    "decision": verdict.decision,
                    "model": verdict.model,
                    "review_decision": outcome.decision,
                    "reason": (verdict.reason or "")[: k1_self_review.MAX_REASON_CHARS],
                },
            )
            outcome = verdict
            approve = outcome.decision == k1_self_review.DECISION_APPROVE
            reject = outcome.decision == k1_self_review.DECISION_REJECT
        # 不可撤回的动作：复核放行或复核“不确定”时，都交 Sir 一次性批复。
        # 复核明确说 reject 就不打扰他——那是模型在说“这主意本身不行”。
        if (
            irreversible
            and self.escalate_sir
            and not reject
            and (k1_self_review.requires_sir_approval(operation_type))
        ):
            released = self._take_sir_release(operation_type, target)
            if released is None:
                awaiting = self._request_sir_approval(
                    task_kind=task_kind,
                    params=params,
                    network=network,
                    payload=payload,
                    actor=actor,
                    operation_type=operation_type,
                    target=target,
                )
        if awaiting is not None:
            _record(decision="block", outcome="skipped", outcome_review=outcome)
            self.store.update_self_review(
                review_id,
                review_model=outcome.model,
                review_decision=outcome.decision,
                review_reason=outcome.reason,
                review_raw=outcome.raw,
            )
            self.store.event(
                review_id,
                "sir_approval.requested",
                payload={"approval_id": awaiting, "operation_type": operation_type},
            )
            # 不发 FYI：审批邮件本身就是通知，一次动作只该有一封信。
            return SelfReviewDecision(
                review_id=review_id,
                tier=grade.tier,
                state="awaiting_sir_approval",
                risk=risk,
                operation_type=operation_type,
                target=target,
                rule=grade.rule,
                reason=(
                    f"不可撤回动作：复核结论 {outcome.decision}，等 Sir 一次性批复"
                    f"（{awaiting}）；批复前不执行"
                ),
                irreversible=True,
                review_model=outcome.model,
                review_decision=outcome.decision,
                error_code="sir_approval_required",
            )
        if approve or released is not None:
            _record(
                decision="execute",
                outcome="planned" if irreversible else "skipped",
                outcome_review=outcome,
            )
            self.store.update_self_review(
                review_id,
                review_model=outcome.model,
                review_decision=outcome.decision,
                review_reason=outcome.reason,
                review_raw=outcome.raw,
            )
            self.store.event(review_id, "self_review.approved", payload=outcome.as_event())
            if released is not None:
                # Sir 的批复只放行一次：这一单已被 mark_released 原子置为 RELEASED。
                self.store.event(
                    review_id,
                    "sir_approval.released",
                    payload={"approval_id": released, "operation_type": operation_type},
                )
            if irreversible:
                self._fyi(review_id, task_kind, operation_type, target, grade, outcome, "approved")
            return None

        _record(decision="block", outcome="skipped", outcome_review=outcome)
        self.store.update_self_review(
            review_id,
            review_model=outcome.model,
            review_decision=outcome.decision,
            review_reason=outcome.reason,
            review_raw=outcome.raw,
        )
        self.store.event(review_id, "self_review.blocked", payload=outcome.as_event())
        state = (
            "deferred"
            if outcome.decision == k1_self_review.DECISION_DEFER
            else "self_review_rejected"
        )
        self._fyi(review_id, task_kind, operation_type, target, grade, outcome, state)
        return SelfReviewDecision(
            review_id=review_id,
            tier=grade.tier,
            state=state,
            risk=risk,
            operation_type=operation_type,
            target=target,
            rule=grade.rule,
            reason=outcome.reason,
            irreversible=irreversible,
            review_model=outcome.model,
            review_decision=outcome.decision,
            error_code=("no_review_model_assigned" if self.reviewer is None else "k1_" + state),
        )

    # -- 复核拿不准 → CEO 终裁（2026-11-22） -----------------------------
    def _ceo_adjudicate(
        self, messages: list[dict[str, str]], operation_type: str, target: str
    ) -> k1_self_review.ReviewOutcome | None:
        """让 CEO 对「复核拿不准的不可撤回动作」做终裁；不可用则返回 None。

        CEO 线路断了会在 CEO 侧自己推告警（Sir 要的是「CEO 模型断线」这条消息），
        这里只把结果如实带回来：能裁就裁，裁不了就 fail closed。
        """
        if self.adjudicator is None:
            return None
        try:
            raw = self.adjudicator(messages)
        except Exception:  # noqa: BLE001 - CEO 不可用不是异常路径，是「没意见可采」
            return None
        parsed = k1_self_review.parse_reply(raw if isinstance(raw, str) else str(raw))
        if parsed is None:
            return k1_self_review.ReviewOutcome(
                decision=k1_self_review.DECISION_DEFER,
                reason="ceo_adjudication_unparseable：CEO 回包不是合法判定",
            )
        return k1_self_review.ReviewOutcome(
            decision=parsed["decision"],
            reason=parsed["reason"] or f"CEO 裁决（{operation_type} @ {target}）",
            model=self.adjudicator_model,
            raw=raw if isinstance(raw, str) else "",
        )

    # -- 复核缺席：进 Sir 的告警台 ---------------------------------------
    def _alert_review_unavailable(self, reason: str) -> None:
        """复核缺席必须看得见：11-18→11-22 就是「安静地什么都不做」半个月。

        同一天只落一条（alert_id 幂等），不因为每轮判定而刷屏。
        """
        if self.data_root is None:
            return
        try:
            import system_alerts

            system_alerts.record(
                self.data_root,
                level="warning",
                source="k1_self_review",
                message=(
                    f"K1 自审没有可用复核模型（{(reason or '')[:120]}）："
                    "中高风险动作会全部不执行，直到复核线路恢复。"
                ),
                alert_id="k1-review-unavailable-" + time.strftime("%Y-%m-%d", time.localtime()),
            )
        except Exception:  # noqa: BLE001 - 告警存储不许拖垮关口
            pass

    # -- 不可撤回动作：Sir 一次性批复（2026-11-22） ---------------------
    def _pending_sir_approval(self, operation_type: str, target: str) -> dict[str, Any] | None:
        """同一动作+目标已经有未过期的 PENDING 时不再重复发信（防轰炸 Sir）。"""
        now = self._clock()
        for row in self.store.list(status=STATUS_PENDING):
            if row.get("operation_type") != operation_type or row.get("target") != target:
                continue
            if int(row.get("expires_ms") or 0) > now:
                return row
        return None

    def _take_sir_release(self, operation_type: str, target: str) -> str | None:
        """取一张 Sir 已批复、尚未放行的一次性单据；没有就返回 None。"""
        for row in self.store.list(status=STATUS_APPROVED):
            if row.get("operation_type") != operation_type or row.get("target") != target:
                continue
            approval_id = str(row.get("approval_id") or "")
            if approval_id and self.store.mark_released(approval_id):
                return approval_id
        return None

    def _request_sir_approval(
        self,
        *,
        task_kind: str,
        params: Mapping[str, Any],
        network: bool,
        payload: Mapping[str, Any],
        actor: str,
        operation_type: str,
        target: str,
    ) -> str:
        """落一张 PENDING 并写审批邮件，返回审批号（重复请求复用同一张）。

        没有配置 Sir 地址时不发信，但仍返回占位号：动作照样被拦住（fail closed），
        只是这一次没人能批——比“没人批就放行”安全。
        """
        existing = self._pending_sir_approval(operation_type, target)
        if existing is not None:
            return str(existing["approval_id"])
        if not self.sir_address:
            return "unconfigured"
        decision = self.escalate_to_email(
            task_kind=task_kind,
            params=params,
            network=network,
            payload=payload,
            actor=actor,
        )
        return str(decision.approval_id)

    # -- FYI 知会（不是审批，不等回复、不阻塞） --------------------------
    def _fyi(
        self,
        review_id: str,
        task_kind: str,
        operation_type: str,
        target: str,
        grade: k1_self_review.Grade,
        outcome: k1_self_review.ReviewOutcome | None,
        state: str,
    ) -> None:
        if not self.fyi_enabled or not self.sir_address:
            return
        verdict = {
            "denied": "我已按规则直接拒绝，没有执行，也不需要你回复。",
            "deferred": "我没拿到有效复核结论，已搁置不执行，会在下一轮重试，不需要你回复。",
            "self_review_rejected": "复核否决了这次动作，没有执行，不需要你回复。",
            "approved": "不可撤回动作已通过自审判定并执行，此信只是知会，不需要你回复。",
        }.get(state, "此信只是知会，不需要你回复。")
        lines = [
            "[JARVIS-FYI] 这是一封知会，不是审批请求，不需要回复。",
            "",
            f"判定: {state}",
            f"档位: {grade.tier}（规则 {grade.rule}）",
            f"任务: {task_kind}",
            f"操作类型: {operation_type}",
            f"目标: {target}",
            f"规则理由: {grade.reason}",
        ]
        if outcome is not None:
            lines.append(f"复核模型: {outcome.model or '(不可用)'}")
            lines.append(f"复核结论: {outcome.decision}")
            lines.append(f"复核理由: {outcome.reason}")
        lines.extend(["", verdict, "", f"账本编号: {review_id}"])
        path = write_outbox_draft(
            self.outbox_dir,
            message_id=_message_id(review_id),
            to_addr=self.sir_address,
            subject=f"[JARVIS-FYI] {state} {grade.tier} {task_kind}",
            text="\n".join(lines),
            file_stem=f"k1-fyi-{review_id}",
            urgency="normal",
            kind="fyi",
        )
        self.store.update_self_review(review_id, fyi_file=path.name)

    # -- 执行结果回填 ------------------------------------------------------
    def note_outcome(
        self, job_id: str, *, state: str | None, error_code: str | None = None
    ) -> list[str]:
        """把该 job 的 planned 行改成 committed/failed/unknown。

        结果未知（UNKNOWN/None）不自动重做，只记 unknown，交给下一轮对账。
        """

        if (state or "").upper() == "REVIEWING":
            # Execution finished, acceptance pending: keep planned for the final receipt.
            return []
        mapping = {
            "SUCCEEDED": "committed",
            "FAILED": "failed",
            "CANCELED": "failed",
            "REJECTED": "failed",
            "UNKNOWN": "unknown",
        }
        outcome = mapping.get((state or "").upper(), "unknown")
        updated: list[str] = []
        for row in self.store.self_reviews(job_id=job_id, limit=20):
            if row["outcome"] != "planned":
                continue
            if self.store.finish_planned_self_review(
                row["review_id"],
                outcome=outcome,
                event="self_review.outcome",
                payload={"state": state, "error_code": error_code, "outcome": outcome},
            ):
                updated.append(row["review_id"])
        return updated

    # -- 历史能力：邮件审批（保留代码，产品路径已摘线） --------------------
    def escalate_to_email(
        self,
        *,
        task_kind: str,
        params: Mapping[str, Any],
        network: bool,
        payload: Mapping[str, Any],
        actor: str,
    ) -> GateDecision:
        """写一封审批邮件并落 PENDING（r4 起不再由产品路径调用）。

        保留是为了：老账本可追溯、测试可验证批复状态机、以及将来若需要人工干预
        仍有现成通道。产品路径上 Sir 不是审批人，见 ``consider()``。
        """

        if not self.sir_address:
            raise K1Error("escalate_to_email requires sir_address")
        risk, operation_type, target = assess(task_kind, params, network=network)
        now = self._clock()
        approval_id = f"K1A-{now:x}-{secrets.token_hex(4)}"
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        row, created = self.store.insert_pending(
            approval_id=approval_id,
            task_kind=task_kind,
            target=target,
            operation_type=operation_type,
            risk=risk,
            actor=actor,
            payload_json=json.dumps(dict(payload), sort_keys=True, default=str),
            token=token,
            message_id=_message_id(approval_id),
            now=now,
            timeout_s=self.timeout_s,
        )
        if created:
            path = write_outbox_draft(
                self.outbox_dir,
                message_id=row["smtp_message_id"],
                to_addr=self.sir_address,
                subject=f"[JARVIS-APPROVAL] {row['risk']} {row['task_kind']} {row['approval_id']}",
                text=approval_body(row),
                file_stem=f"k1-approval-{row['approval_id']}",
            )
            self.store.record_outbox(
                message_id=row["smtp_message_id"],
                approval_id=row["approval_id"],
                actor=actor,
                task_kind=task_kind,
                target=target,
                file_name=path.name,
            )
            self.store.event(
                row["approval_id"],
                "approval.pending",
                payload={"mode": self.mode, "operation_type": operation_type, "risk": risk},
            )
        return GateDecision(
            approval_id=row["approval_id"],
            status=row["status"],
            risk=row["risk"],
            operation_type=row["operation_type"],
            target=row["target"],
            blocks=(self.mode == MODE_ON),
            created=created,
            expires_ms=int(row["expires_ms"]),
        )

    # -- 预算（r4：超限 defer 到下一个窗口，不再发审批邮件） ---------------

    # -- 入站批复 ---------------------------------------------------------
    def reply(self, *, from_addr: str, body: str) -> ReplyResult:
        sender = (from_addr or "").strip().lower()
        if sender != self.sir_address:
            self.store.event(
                None, "approval.reply_rejected", payload={"reason": "sender_not_allowed"}
            )
            return ReplyResult(False, "sender_not_allowed")
        tokens = _TOKEN_BODY.findall(body or "")
        if not tokens:
            self.store.event(None, "approval.reply_rejected", payload={"reason": "token_missing"})
            return ReplyResult(False, "token_missing")
        if len(set(tokens)) > 1:
            self.store.event(None, "approval.reply_rejected", payload={"reason": "token_ambiguous"})
            return ReplyResult(False, "token_ambiguous")
        token = tokens[0]
        decision = _parse_decision(body or "")
        if decision is None:
            # 区分两种“没有结论”：批准/拒绝两边都出现 => decision_unclear；
            # 一个都没出现（例如只回了 token）=> decision_missing。两者都不消费 token、
            # 不改状态，只是回信文案不同，避免把“没找到词”误说成“同时命中”。
            approve_hit, reject_hit = _decision_signals(body or "")
            reason = "decision_unclear" if (approve_hit and reject_hit) else "decision_missing"
            self.store.event(None, "approval.reply_rejected", payload={"reason": reason})
            return ReplyResult(False, reason)
        ok, reason, record = self.store.consume(token, decision=decision, actor=sender)
        if not ok:
            self.store.event(
                record["approval_id"] if record else None,
                "approval.reply_rejected",
                payload={"reason": reason},
            )
            return ReplyResult(False, reason, record)
        return ReplyResult(True, reason, record)

    def approved_payload(self, approval_id: str) -> dict[str, Any]:
        row = self.store.get(approval_id)
        if row is None:
            raise K1Error("approval not found")
        if row["status"] != STATUS_APPROVED:
            raise K1Error(f"approval not approved: {row['status']}")
        return json.loads(str(row["payload_json"]))


def _first_paragraph(body: str) -> str:
    """取 Sir 这次新写的第一段正文：跳过前导空行，遇到空行或引用行即止。

    边界依据见下方 ``_DECISION_SCAN_LIMIT`` 注释。
    """
    text = (body or "").replace("\r\n", "\n").replace("\r", "\n")
    paragraph: list[str] = []
    started = False
    total = 0
    for line in text.split("\n"):
        if line.lstrip().startswith(">"):
            break
        if not line.strip():
            if started:
                break
            continue
        paragraph.append(line)
        started = True
        total += len(line) + 1
        if total >= _DECISION_SCAN_LIMIT:
            break
    return "\n".join(paragraph)[:_DECISION_SCAN_LIMIT]


def _decision_signals(body: str) -> tuple[bool, bool]:
    """只看第一段正文，独立返回 (出现批准词?, 出现拒绝词?)。"""
    head = _first_paragraph(body)
    upper = head.upper()
    reject = False
    masked = head
    for word in _REJECT_WORDS:
        if word.isascii():
            if re.search(rf"\b{re.escape(word)}\b", upper):
                reject = True
        elif word in head:
            reject = True
            # “不同意”里含“同意”：判成拒绝后把这些字从批准扫描中抹掉，
            # 避免“不同意”被误判成“同时命中”而作废。
            masked = masked.replace(word, " " * len(word))
    approve = False
    for word in _APPROVE_WORDS:
        if word.isascii():
            if re.search(rf"\b{re.escape(word)}\b", upper):
                approve = True
        elif word in masked:
            approve = True
    return approve, reject


def _parse_decision(body: str) -> str | None:
    """判定只看 Sir 新写的第一段正文，不再把被引用的原文一起判读。

    边界依据：
    * 邮件客户端引用原文时，回复正文与引用块之间一定有一个空行（段落分隔），
      无论它是 "On … wrote:" / "在…写道：" / "-----原始邮件-----" 标记行，还是
      根本没有标记、原文直接贴在下面。取“首个非空段落，遇到空行即止”，就只
      留下 Sir 手写的那一段。
    * 审批邮件正文自身第一行标题后紧跟一个空行；即使客户端把原文零标记地直接
      粘在回复下面，首个空行也会落在原文“影响面（拒绝或超时…）”之前，不会被
      原文里的拒绝词污染判读方向。
    * 500 字符上限兜底极端无空行输入；遇到 ">" 引用行也提前截断。

    批准词与拒绝词不再分优先级：两边同时命中 => 方向不明确，返回 None
    （调用方走 decision_unclear：不消费 token、不改状态、回信要求只写一行）。
    """
    approve, reject = _decision_signals(body)
    if approve and reject:
        return None
    if approve:
        return DECISION_APPROVE
    if reject:
        return DECISION_REJECT
    return None


# ---------------------------------------------------------------------------
# 预算守卫
# ---------------------------------------------------------------------------


class BudgetGuard:
    """每轮动作前查滚动小时预算；超限 **defer 到下一个窗口**，不发审批邮件。

    r4 起 Sir 不是审批人，超预算不是"等人批"而是"这一轮不做，下一窗口再来"。
    ``take_grant`` 仍被检查：历史上留下的一次性放行仍可使用（不主动生成）。
    """

    def __init__(self, ledger: Any, gate: K1ApprovalGate) -> None:
        self.ledger = ledger
        self.gate = gate
        gate.budget = self

    def before_action(self, action_type: str) -> dict[str, Any]:
        # r5：shadow 只观测记账、绝不改变执行结果。超预算也一律放行（只记一条
        # 观测事件），只有 on 才真正 defer。否则观察期会把任务静默停在 PENDING，
        # 拿到"预算拦了"的假数据，与"shadow＝照旧执行"的契约矛盾。
        if self.gate.mode == MODE_SHADOW:
            return self._observe_only(action_type)
        granted = self.gate.store.take_grant(action_type)
        if granted is not None:
            return {"allowed": True, "state": "granted", "approval_id": granted}
        if self.ledger.check_quota(action_type):
            return {"allowed": True, "state": "within_budget"}
        usage = {
            key: (value if isinstance(value, int) else str(value))
            for key, value in self.ledger.get_usage().items()
        }
        self.gate.store.event(
            None,
            "budget.deferred",
            payload={"action_type": action_type, "usage": usage, "mode": self.gate.mode},
        )
        return {
            "allowed": False,
            "state": "deferred",
            "reason": "hourly autonomy budget exhausted; retry next window",
            "action_type": action_type,
            "usage": usage,
        }

    def _observe_only(self, action_type: str) -> dict[str, Any]:
        """shadow 专用：预算只查询记账，绝不拦。不消费一次性放行、不写 budget.deferred。

        超限时写一条独立的 ``budget.shadow_over_quota`` 观测事件，方便人工看
        "如果开 on 会被拦多少次"，但执行照旧继续（allowed 恒为 True）。
        """
        if self.ledger.check_quota(action_type):
            return {"allowed": True, "state": "within_budget"}
        usage = {
            key: (value if isinstance(value, int) else str(value))
            for key, value in self.ledger.get_usage().items()
        }
        self.gate.store.event(
            None,
            "budget.shadow_over_quota",
            payload={"action_type": action_type, "usage": usage, "mode": self.gate.mode},
        )
        return {
            "allowed": True,
            "state": "shadow_over_budget",
            "reason": "shadow mode: over budget is recorded only; execution continues",
            "action_type": action_type,
            "usage": usage,
        }

    def note_action(self, action_type: str, *, tokens_used: int = 0, cost: Any = 0) -> None:
        self.ledger.record_action(action_type, tokens_used, cost)


def default_quota(environ: Mapping[str, str] | None = None) -> Any:
    """保守但正常的默认额度（每小时）；显式用小额度做测试。

    额度必须从调用方传进来的环境里读（``gate_from_env(env)`` 的 env 可能是
    测试注入的 dict，而非 os.environ），否则注入的额度会被静默忽略。
    """
    from jarvis.autonomy_budget import AutonomyQuota

    env = os.environ if environ is None else environ
    return AutonomyQuota(
        max_actions_per_hour=int(env.get("JARVIS_K1_BUDGET_ACTIONS", "120")),
        max_tokens_per_hour=int(env.get("JARVIS_K1_BUDGET_TOKENS", "2000000")),
        max_notifications_per_hour=int(env.get("JARVIS_K1_BUDGET_NOTIFICATIONS", "60")),
        max_cost_per_hour=int(env.get("JARVIS_K1_BUDGET_COST", "500")),
    )


def _ceo_adjudicator_model(data_root: Path) -> str:
    """终裁用哪个模型名（写进账本用）；读不到就让 CEO 侧如实记自己的名字。"""

    try:
        import company_ledger
        from company_policy import load as load_policy

        policy = load_policy(data_root)
        return str(company_ledger.role_setting(policy.data, "ceo", "model_id", "") or "")
    except Exception:  # noqa: BLE001 - 只是记账字段，读不到不影响裁决
        return ""


def _ceo_adjudicator(data_root: Path, env: Mapping[str, str]) -> Callable[..., str] | None:
    """K1 的终裁人＝CEO（Sir 2026-11-22：K1 不找 Sir，拿不准让 CEO 定）。

    直接复用 CEO 那条已有的调用路径（含它的主模型/代班模型与断线告警），
    不在审批闸里另造一套线路。
    """

    try:
        import ceo
        from company_policy import load as load_policy

        policy = load_policy(data_root).data
        return ceo.completer_for(policy=policy, root=data_root, timeout=180.0)
    except Exception:  # noqa: BLE001 - CEO 不可用就是「没有裁决人」，闸门按 defer 处理
        return None


def gate_from_env(environ: Mapping[str, str] | None = None) -> K1ApprovalGate | None:
    """按环境变量构造闸门；off 返回 None（产品行为不变）。

    r4：Sir 地址不再是必需项（邮件只作 FYI）；复核客户端缺省从
    ``JARVIS_K1_REVIEW_*`` 构造，未配置则 self_review 全部 defer。
    """
    env = dict(environ if environ is not None else os.environ)
    mode = k1_mode(env)
    if mode == MODE_OFF:
        return None
    sir_address = env.get(SIR_EMAIL_ENV, "").strip()
    data_root = Path(env.get(DATA_ENV, _site_path("/var/lib/jarvis/loop-data")))
    db_path = Path(env.get(DB_ENV, str(data_root / "k1-approval" / "approvals.sqlite3")))
    timeout_s = int(env.get(TIMEOUT_ENV, str(DEFAULT_TIMEOUT_SECONDS)))
    gate = K1ApprovalGate(
        ApprovalStore(db_path),
        mode=mode,
        sir_address=sir_address,
        outbox_dir=data_root / "outbox",
        timeout_s=timeout_s,
        reviewer=k1_self_review.reviewer_from_env(env),
        fyi_enabled=_env_flag(env, FYI_ENV, default=True),
        escalate_sir=_env_flag(env, ESCALATE_ENV, default=False),
        data_root=data_root,
        adjudicator=_ceo_adjudicator(data_root, env),
        adjudicator_model=_ceo_adjudicator_model(data_root),
        environ=env,
    )
    from jarvis.autonomy_budget import AutonomyLedger

    ledger = AutonomyLedger(
        data_root / "k1-approval" / "budget.sqlite3", default_quota(env), draft_fixture=True
    )
    BudgetGuard(ledger, gate)
    return gate


def inbound_decision(
    environ: Mapping[str, str] | None, *, from_addr: str, body: str
) -> dict[str, Any] | None:
    """邮件入站审批钩子：off 或非审批邮件返回 None（调用方按原逻辑处理）。

    只有 Sir 注册地址 + 正文一次性 token 完全匹配 + token 未消费才落地；
    返回不含 token 的确认文案，调用方负责回信。
    """

    env = dict(environ if environ is not None else os.environ)
    if k1_mode(env) == MODE_OFF:
        return None
    text = (body or "").strip()
    if not _TOKEN_BODY.search(text):
        return None
    gate = gate_from_env(env)
    if gate is None:  # pragma: no cover - k1_mode 已判定
        return None
    result = gate.reply(from_addr=from_addr, body=text)
    approval = result.approval or {}
    if result.ok:
        sentence = (
            "已记录你的批准。" if approval.get("status") == DECISION_APPROVE else "已记录你的拒绝。"
        )
    else:
        sentence = {
            "sender_not_allowed": "这封信不是登记邮箱发来的，没有生效。",
            "unknown_token": "token 对不上任何待批事项，没有生效。",
            "token_missing": "没有找到 token，没有生效。",
            "token_ambiguous": "信里出现了多个不同 token，没有生效。",
            "decision_unclear": "同时看到批准和拒绝两边的词，这封信没有生效，请只写一行 APPROVE 或 REJECT 再回一次。",
            "decision_missing": "没看懂是要批准还是拒绝（正文里没看到明确的批准/拒绝词），没有生效，请只写一行 APPROVE 或 REJECT 再回一次。",
            "token_consumed": "该 token 已经用过了，没有生效。",
            "expired": "该 token 已过期，没有生效。",
            "race_lost": "这条已被另一封信抢先处理，没有生效。",
        }.get(result.reason, "批复没有生效。")
    return {
        "handled": True,
        "ok": result.ok,
        "reason": result.reason,
        "approval_id": approval.get("approval_id"),
        "reply_text": sentence,
    }


# ---------------------------------------------------------------------------
# P1：出站诚实记账
# ---------------------------------------------------------------------------


def reconcile_outbox(data_root: str | Path, store: ApprovalStore | None = None) -> dict[str, Any]:
    """回答三问：谁触发的 / 发出去没有 / 失败几轮进 failed/。

    判定口径（写进报告）：
    * queued  —— 文件还在 outbox/，mail_bridge 尚未尝试发送；
    * sent    —— mail_bridge 的 sender 返回成功并已移入 outbox/sent/，
                 即"SMTP 接受了"；仍然 != 用户读到；
    * failed  —— 已移入 outbox/failed/（空正文或重试达 MAX_SEND_ATTEMPTS）；
    * missing —— 台账有记录但三个目录都找不到文件（人工移动/清理）。
    """
    root = Path(data_root)
    outbox = root / "outbox"
    state_path = root / "mail-bridge" / "state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    attempts = state.get("send_attempts", {}) if isinstance(state, dict) else {}
    sent_ids = set(state.get("sent_message_ids", [])) if isinstance(state, dict) else set()

    locations: dict[str, tuple[str, str]] = {}
    for label, directory in (
        ("queued", outbox),
        ("sent", outbox / "sent"),
        ("failed", outbox / "failed"),
    ):
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.eml")):
            mid = _read_message_id(path) or path.stem
            locations[mid] = (label, path.name)

    rows = store.list() if store is not None else []
    ledger = {row["smtp_message_id"]: row for row in rows}
    records = []
    for message_id, (label, file_name) in sorted(locations.items()):
        row = ledger.get(message_id)
        records.append(
            {
                "message_id": message_id,
                "file": file_name,
                "location": label,
                "triggered_by": row["actor"] if row else None,
                "approval_id": row["approval_id"] if row else None,
                "task_kind": row["task_kind"] if row else None,
                "target": row["target"] if row else None,
                "attempts": int(attempts.get(file_name, 0)),
                "smtp_accepted": label == "sent",
                "delivered_to_human": False,
                "unattributed": row is None,
            }
        )
    if store is not None:
        for message_id, row in ledger.items():
            if message_id in locations:
                continue
            records.append(
                {
                    "message_id": message_id,
                    "file": row["file_name"],
                    "location": "missing",
                    "triggered_by": row["actor"],
                    "approval_id": row["approval_id"],
                    "task_kind": row["task_kind"],
                    "target": row["target"],
                    "attempts": int(attempts.get(row["file_name"], 0)),
                    "smtp_accepted": message_id in sent_ids,
                    "delivered_to_human": False,
                    "unattributed": False,
                }
            )
    return {
        "records": records,
        "boundary": "SMTP 接受 != Sir 读到；本核对只覆盖传输层落点与重试轮数",
    }


def _read_message_id(path: Path) -> str | None:
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    for line in raw.splitlines():
        if line.lower().startswith(b"message-id:"):
            return line.split(b":", 1)[1].strip().decode("utf-8", "replace")
    return None


# ---------------------------------------------------------------------------
# 自检：给运维/报告用的一次性证据
# ---------------------------------------------------------------------------


@dataclass
class SelfCheck:
    mode: str = MODE_OFF
    notes: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {"mode": self.mode, "notes": list(self.notes)}


def self_evaluate(environ: Mapping[str, str] | None = None) -> SelfCheck:
    """不碰网络、不写盘：只报告开关与分级表是否自洽。"""
    check = SelfCheck(mode=k1_mode(environ))
    if check.mode == MODE_OFF:
        check.notes.append("off: 不构造 gate，产品路径与接入前一致")
        return check
    table = (
        dict(RISK_RULES)
        if RISK_RULES
        else {
            name: risk_level_value(name)
            for name in (
                "k0.system.maintain.restart-unit",
                "k0.workspace.write.outside_root",
                "k0.sandbox.exec.network",
            )
        }
    )
    check.notes.append(f"risk_rules={len(table)}")
    high = sorted(name for name, value in table.items() if value == "HIGH")
    check.notes.append("high=" + ",".join(high))
    return check
