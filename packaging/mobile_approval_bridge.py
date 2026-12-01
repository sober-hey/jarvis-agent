"""Server-authoritative Watch/iPhone approval bridge.

This adapter owns only the mobile projection and idempotency ledger. Execution
and waiting_sir transitions deliberately remain in tool_policy/task_workers.
It is safe to import without a running daemon; all state roots are explicit.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

try:
    import approval_reason
except ImportError:  # pragma: no cover - packaged as packaging.*
    from packaging import approval_reason

APPROVAL_ID_RE = re.compile(r"apr-[0-9a-f]{32}")
TASK_ID_RE = re.compile(r"t-[0-9a-f]{12}")
REQUEST_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
KINDS = {"execution_approval", "waiting_sir"}
DECISIONS = {"approve", "reject"}
IN_FLIGHT_STALE_SECONDS = 900

DDL = """
CREATE TABLE IF NOT EXISTS mobile_approval_requests (
 request_id TEXT PRIMARY KEY,
 kind TEXT NOT NULL,
 item_id TEXT NOT NULL,
 payload_digest TEXT NOT NULL,
 decision TEXT NOT NULL,
 status TEXT NOT NULL,
 receipt_json TEXT NOT NULL,
 device_id TEXT NOT NULL,
 created_at REAL NOT NULL,
 updated_at REAL NOT NULL,
 reason TEXT,
 reason_sha256 TEXT
);
CREATE INDEX IF NOT EXISTS mobile_approval_requests_item ON mobile_approval_requests(kind,item_id);
CREATE TABLE IF NOT EXISTS mobile_approval_item_claims (
 kind TEXT NOT NULL,
 item_id TEXT NOT NULL,
 revision INTEGER NOT NULL,
 digest TEXT NOT NULL,
 request_id TEXT NOT NULL,
 decision TEXT NOT NULL,
 payload_digest TEXT NOT NULL,
 device_id TEXT NOT NULL,
 created_at REAL NOT NULL,
 reason TEXT,
 reason_sha256 TEXT,
 state TEXT NOT NULL DEFAULT 'committed',
 PRIMARY KEY (kind, item_id, revision)
);
"""


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _sha(value: Any) -> str:
    return "sha256:" + hashlib.sha256(_canonical(value)).hexdigest()


def _iso(value: float | None) -> str | None:
    if value is None:
        return None
    # Second precision: iOS' ISO8601 date decoder (and RFC3339 timestamps in
    # the mobile contract) do not consistently accept fractional seconds.
    return datetime.fromtimestamp(float(value), timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if hasattr(value, "__dict__"):
        return dict(vars(value))
    return {}


class BridgeError(Exception):
    def __init__(self, status: int, code: str, *, receipt: dict[str, Any] | None = None,
                 data: dict[str, Any] | None = None) -> None:
        super().__init__(code)
        self.status, self.code, self.receipt = status, code, receipt
        # Extra machine-readable body fields (already_decided/current_revision).
        self.data = dict(data or {})


_AGENT_BOILERPLATE = "你是 JARVIS 公司里的执行岗位"

# 把内部的原因码翻成 Sir 能听懂的话。术语不许出现在卡片正文里。
_REASON_HUMAN = {
    "unknown": "这一步做到一半断了,我拿不到确定的结果。",
    "orphaned_attempt_unknown": "上一轮执行中途掉线,不确定做到哪一步。",
    "review_delivery_uncertain": "评审意见可能没送到,我不确定对方看过没有。",
    "review_resume_failed": "评审中断后没能接着走完。",
    "release_delivery_unknown": "发布动作有没有送到,我确认不了。",
    "delivery_unknown": "结果有没有送到,我确认不了。",
    "redteam_rejected": "对抗评审没通过。",
    "review_rejected": "评审没通过。",
    "release_not_delivered": "这次放行没有送出去，什么都没改变。",
    "release_delivery_failed": "放行时发送失败，没有交付。",
    "execution_not_completed": "这一步没有执行完，什么都没改变。",
    "approval_changed": "这一步的内容刚刚变了，需要重新确认。",
    "approval_not_completed": "执行没有完成，什么都没改变。",
    "worker_lanes_incomplete": "并行任务还没全部做完。",
    "task_child_timeout": "子任务等太久了，已经停下来。",
    "waiting_input": "这一步在等你补充信息。",
    "expired": "等太久了，这一步已经过期，没有执行。",
    "risk:read": "只会读取内容，不会改动。",
    "risk:write": "会写入或修改真实文件。",
    "risk:exec": "会运行命令。",
    "risk:network": "会访问外部网络。",
    "risk:install": "会安装软件。",
    "risk:spend": "会花钱。",
    "sensitive_boundary": "会碰到隐私数据或外部边界。",
    "tainted": "输入里可能夹带了不该信的内容。",
    "unknown_risk": "风险等级不清楚。",
    "policy_unassessable": "当前策略没法判断这一步的风险。",
}


def _plain_reason(reason: str) -> str:
    if not reason:
        return "这个事情卡在了等你决定的环节。"
    text = _REASON_HUMAN.get(reason)
    if text:
        return text
    if "private" in reason.lower():
        return "这件事涉及私人内容,我不替你往下走。"
    # Unknown internal code: say only what is true. Do not turn "I have no
    # mapping for this code" into "the result is uncertain".
    return "这一步有需要你知道的情况；具体原因已经记在后台。"


_REQUEST_LINE = re.compile(r"总任务（Sir 的原话，是指令）：(.+)")
_STEP_LINE = re.compile(r"第 \d+ 步（([^）]*)）：(.+)")


def _brief_parts(brief: str) -> tuple[str, str]:
    """从任务简报里取出 Sir 的原话和这一步要干的活 —— 这两样才是人看的。"""
    request = ""
    goal = ""
    match = _REQUEST_LINE.search(brief or "")
    if match:
        request = re.sub(r"\s+", " ", match.group(1)).strip()[:60]
    match = _STEP_LINE.search(brief or "")
    if match:
        goal = re.sub(r"\s+", " ", match.group(2)).strip()[:50]
    return request, goal


def _plain_title(task: dict[str, Any]) -> str:
    """任务的一句话说明。

    任务标题有时被写成写给 AI 的作业指令("你是 JARVIS 公司里的执行岗位…"),
    那不是给 Sir 看的东西:退回任务简报里取"这一步干什么"。
    """
    title = str(task.get("title") or "").strip()
    if title.startswith(_AGENT_BOILERPLATE) or len(title) > 80:
        title = ""
    title = re.sub(r"\s+", " ", title)
    if title:
        return title[:60]
    request, goal = _brief_parts(str(task.get("brief") or ""))
    if goal:
        # 这一步干什么最重要,原话只当背景,而且只在短的时候带
        return goal[:44] if len(goal) <= 44 else goal[:42].rstrip("，,、 ") + "…"
    if request:
        return f"「{request}」的后续动作"
    return "一个后台任务在等你拿主意"


def _explain_task(task: dict[str, Any], reason: str, restricted: bool) -> dict[str, str]:
    """Sir 2026-11-14:不只给按钮,要说明白是什么、为什么、两个选择的后果、以及我的建议。"""
    what = _plain_title(task)
    why = _plain_reason(reason)
    if reason in ("redteam_rejected", "review_rejected"):
        if_approve = "我就照原样往下推,当评审的意见没发生过。"
        if_reject = "我就打回,让它按评审意见改一版,改完再来问你。"
        advice = "建议别批:评审认为这版有问题,重做一版比硬推下去划算。"
    elif restricted:
        if_approve = "我就按原计划继续做;已经做过的部分不会再做一遍。"
        if_reject = "我就停在这里,不再推进;我去把它到底做过什么查清楚,再向你报告。"
        advice = "建议先别批。状态不清的时候继续往下做,比停下来风险大。"
    else:
        if_approve = "我就按计划把这步做完,做完把结果告诉你。"
        if_reject = "我就停下,这个任务不再推进,也不会产生后续动作。"
        advice = "建议批准。我没看到需要你担心的点。"
    request, _goal = _brief_parts(str(task.get("brief") or ""))
    return {"what": what,
            # 整件事的来龙去脉放这里,不挤在标题里
            "context": (f"这是你在「{request}」里的一步" if request else ""),
            "why": why, "if_approve": if_approve,
            "if_reject": if_reject, "advice": advice}


#: These are the only reasons that honestly mean "we don't know whether an
#: external effect happened". A red-team rejection or a normal pause is not an
#: unknown side effect and must not raise the red banner.
_UNKNOWN_TASK_REASONS = {
    "unknown", "orphaned_attempt_unknown", "review_delivery_uncertain",
    "review_resume_failed", "release_delivery_unknown", "delivery_unknown",
    "execution_unknown",
}

_TASK_PHASE = {
    "queued": "not_started",
    "running": "running",
    "waiting_sir": "waiting_approval",
    "done": "completed",
    "failed": "failed",
    "cancelled": "stopped_by_sir",
    "superseded": "stopped_by_sir",
}

_EXECUTION_PHASE = {
    "pending": "waiting_approval",
    "executing": "running",
    "executed": "completed",
    "rejected": "stopped_by_sir",
    "expired": "failed",
    "unknown": "running",
}

_STEP_TITLES = {
    "created": "创建任务",
    "dispatched": "开始执行",
    "completed": "执行完成",
    "failed": "执行失败",
    "redteam_rejected": "复核未通过",
    "sir_released": "Sir 已放行",
    "sir_closed_no_delivery": "已收尾（未外发）",
    "sir_closed_company_step": "已收尾（公司步骤）",
    "cancelled": "已停止",
    "delivered": "结果已交付",
    "review_delivery_started": "开始交付复核结果",
    "review_delivery_finished": "复核结果已交付",
}


def _authority_label(value: Any) -> str | None:
    """Map internal actors onto the contract's four authority labels."""
    text = str(value or "").strip()
    if not text:
        return None
    if text.startswith("watch:") or text.startswith("phone:") or text in {"sir", "email", "cli", "operator"}:
        return "sir"
    if text in {"timeout", "deadline"}:
        return "timeout"
    if text in {"policy", "system", "router"}:
        return "system"
    return "agent"


def _effect_for_risk(risk: str) -> str:
    if risk == "read":
        return "read_only"
    # Every non-read approval reaches a real target: a file, a device, a
    # remote service or a payment. The contract has no "spend" effect value.
    return "external_write"


def _step_effect_for_task(task: dict[str, Any]) -> str:
    delivery = task.get("delivery_json")
    if task.get("reply_ref") or (isinstance(delivery, str) and delivery not in {"", "{}", "null"}):
        return "external_write"
    return "internal_write"


def _task_steps_done(events: list[Any]) -> list[dict[str, Any]]:
    """Project the append-only task events into Sir-readable completed steps."""
    done: list[dict[str, Any]] = []
    secret = re.compile(r"(?i)(bearer\s+|(?:token|secret|password|credential|authorization|api[_-]?key)\s*[=:]\s*)[^\s,;]+")
    for event in events:
        name = str(getattr(event, "event", "") or "")
        title = _STEP_TITLES.get(name)
        if not title:
            continue
        payload = getattr(event, "payload", {}) or {}
        result = ""
        if isinstance(payload, dict):
            raw = payload.get("reason") or payload.get("to") or payload.get("delivered")
            if raw is not None:
                result = secret.sub(r"\1[redacted]", str(raw))[:80]
        done.append({
            "at": _iso(getattr(event, "at", None)),
            "title": title,
            "effect": "external_write" if name in {"delivered", "review_delivery_finished"} else "internal_write",
            "result": result or None,
        })
    return done[-20:]


def _task_question(task: dict[str, Any]) -> str:
    raw = task.get("result_json")
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        data = None
    if isinstance(data, dict):
        text = data.get("question") or data.get("prompt") or data.get("message")
        if isinstance(text, str) and text.strip():
            return text.strip()[:160]
    return "这一步在等你补充信息。"


def _task_steps_pending(task: dict[str, Any], explain: dict[str, str]) -> list[dict[str, Any]]:
    """What approval would still do.

    The task ledger records task-level events, not the model's internal plan
    steps. Do not pretend every numbered line in the brief is still pending:
    return the one action the server actually knows — continue / stop this
    paused task — with the effect derived from whether delivery is configured.
    A finished task has nothing pending; a question is answered, not approved.
    """
    status = str(task.get("state") or "")
    if status != "waiting_sir":
        return []
    if str(task.get("waiting_kind") or "") == "question":
        return [{"index": 1, "title": "回答这个问题", "effect": "internal_write"}]
    return [{
        "index": 1,
        "title": explain.get("if_approve") or "按你的决定继续这一步",
        "effect": _step_effect_for_task(task),
    }]


class MobileApprovalBridge:
    def __init__(self, data_root: Path, *, policy_root: Path | None = None, device_lookup: Callable[[str], Any] | None = None) -> None:
        self.data_root = Path(data_root)
        if policy_root is None:
            raise ValueError("policy_root_required")
        self.policy_root = Path(policy_root)
        if self.data_root.resolve() != self.policy_root.resolve():
            raise ValueError("policy_root_must_match_data_root")
        self.db_path = self.data_root / "mobile-approvals.db"
        self.device_lookup = device_lookup
        self._decision_lock = threading.RLock()
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.data_root.chmod(0o700)
        self._init_db()
        try:
            self.db_path.chmod(0o600)
            for suffix in ("-wal", "-shm"):
                sidecar = Path(str(self.db_path) + suffix)
                if sidecar.exists():
                    sidecar.chmod(0o600)
        except OSError:
            raise BridgeError(503, "approval_storage_permissions") from None

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=10000")
        db.execute("PRAGMA journal_mode=WAL")
        try:
            yield db
        finally:
            db.close()

    def _init_db(self) -> None:
        with self._db() as db:
            db.executescript(DDL)
            # Existing claim rows predate the state column and were only ever
            # written after a successful decision, so 'committed' is the safe
            # default. New claims start in 'in_flight' and are released on a
            # known no-effect failure.
            columns = {row[1] for row in db.execute("PRAGMA table_info(mobile_approval_item_claims)")}
            if "state" not in columns:
                db.execute("ALTER TABLE mobile_approval_item_claims ADD COLUMN state TEXT NOT NULL DEFAULT 'committed'")
            # A process killed between claim commit and apply completion leaves
            # an in_flight row; release it after a conservative grace period so
            # one crash cannot lock the approval forever.
            db.execute("DELETE FROM mobile_approval_item_claims WHERE state='in_flight' AND created_at < ?",
                       (time.time() - IN_FLIGHT_STALE_SECONDS,))
            # approval_reason_v1: add-only migration; SQLite has no
            # ADD COLUMN IF NOT EXISTS, so presence is checked first. Old
            # rows keep NULL reason columns (contract §1).
            approval_reason.migrate(db)

    def authenticate(self, token: str | None) -> Any:
        if self.device_lookup is None:
            raise BridgeError(503, "device_store_unavailable")
        if not isinstance(token, str) or not token:
            raise BridgeError(401, "unauthorized")
        try:
            device = self.device_lookup(token)
        except Exception:
            raise BridgeError(401, "unauthorized") from None
        if device is None:
            raise BridgeError(401, "unauthorized")
        return device

    @staticmethod
    def _device_id(device: Any) -> str:
        value = getattr(device, "device_id", None)
        return value if isinstance(value, str) and value else "device"

    @staticmethod
    def _device_kind(device: Any) -> str:
        value = getattr(device, "kind", None)
        return value if isinstance(value, str) else "unknown"

    def _execution_record(self, approval_id: str) -> dict[str, Any] | None:
        from tool_policy import ToolPolicy
        policy = ToolPolicy.for_data_root(self.policy_root)
        # An absent approval ledger means this id is unknown, not a bridge
        # infrastructure failure. ToolPolicy only creates the directory on a
        # write path; detail/list must remain a read-only 404 in that case.
        if not policy.state_dir.exists():
            return None
        return policy.get(approval_id)

    def _task_record(self, task_id: str) -> dict[str, Any] | None:
        from task_ledger import TaskLedger
        try:
            task = TaskLedger(self.data_root / "task-ledger.db", readonly=True).get(task_id)
        except FileNotFoundError:
            return None
        return _as_dict(task) if task else None

    def _task_events(self, task_id: str, revision: int | None = None) -> list[Any]:
        from task_ledger import TaskLedger
        root = getattr(self, "data_root", None)
        if root is None:
            return []
        try:
            events = TaskLedger(root / "task-ledger.db", readonly=True).events(task_id)
        except (FileNotFoundError, OSError, AttributeError, sqlite3.Error):
            return None
        if revision is None:
            return events
        return [event for event in events if getattr(event, "revision", revision) == revision]

    @staticmethod
    def _risk_restricted(record: dict[str, Any]) -> tuple[bool, list[str]]:
        """Watch is only a low-risk confirmation surface; derive risk server-side."""
        raw_risk = record.get("risk")
        if not isinstance(raw_risk, str) or raw_risk not in {"read", "write", "exec", "network", "install", "spend"}:
            return True, ["unknown_risk"]
        try:
            from tool_policy import assess
            assessment = assess(str(record.get("tool") or ""), record.get("args") or {},
                                risk=raw_risk,
                                executor=str(record.get("executor") or "local"),
                                context=record.get("context") or {})
        except Exception:
            return True, ["policy_unassessable"]
        reasons = list(assessment.warnings)
        if assessment.risk not in {"read"}:
            reasons.append("risk:" + assessment.risk)
        if assessment.egress or assessment.reads_private or assessment.risk in {"install", "spend"}:
            reasons.append("sensitive_boundary")
        if record.get("tainted"):
            reasons.append("tainted")
        return bool(reasons), sorted(set(reasons))

    @staticmethod
    def _safe_text(value: Any, limit: int = 160) -> str | None:
        if value is None:
            return None
        text = str(value)
        text = re.sub(r"(?i)(bearer\s+|(?:token|secret|password|credential|authorization|api[_-]?key)\s*[=:]\s*)[^\s,;]+", r"\1[redacted]", text)
        return text[:limit]

    @staticmethod
    def _safe_result(value: Any, *, depth: int = 0) -> Any:
        """Bounded audit projection; never persist raw result/target/args."""
        if depth >= 2:
            return "[redacted]"
        if isinstance(value, dict):
            return {str(k)[:64]: MobileApprovalBridge._safe_result(v, depth=depth + 1)
                    for k, v in list(value.items())[:32] if str(k).lower() not in {"token", "secret", "password", "credential", "authorization", "raw", "body"}}
        if isinstance(value, (list, tuple)):
            return [MobileApprovalBridge._safe_result(v, depth=depth + 1) for v in list(value)[:32]]
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value if not isinstance(value, str) else value[:160]
        return "[redacted]"

    def _receipt(self, receipt: dict[str, Any]) -> dict[str, Any]:
        # approval_reason_v1: reason/reason_sha256 ride last; receipts from
        # before the feature project to None (allowed two-null-keys delta).
        return {key: receipt.get(key) for key in approval_reason.RECEIPT_FIELDS}

    def _execution_view(self, record: dict[str, Any]) -> dict[str, Any]:
        approval_id = str(record["approval_id"])
        from tool_policy import binding_digest
        binding_sha256 = record.get("binding_sha256") or binding_digest(record)
        risk = str(record.get("risk") or "")
        restricted, risk_reasons = self._risk_restricted(record)
        state = str(record.get("state") or "unknown")
        # 2026-11-14:同一个口径 —— 两个选择都摆出来,风险用大白话讲,由 Sir 定。
        allowed = ["approve", "reject"] if state == "pending" else []
        requires = False
        reasons_plain = [_plain_reason(str(item)) if isinstance(item, str) else str(item)
                         for item in (risk_reasons or [])][:6]
        target_text = self._safe_text(record.get("target")) or "目标"
        explain = {
            "what": f"要用「{record.get('tool') or '某个工具'}」对 {target_text} 做一件事",
            "why": ("这一步会动到真实的东西:" + ";".join(reasons_plain)) if reasons_plain
                   else "这一步会真的执行,不是只做计划。",
            "if_approve": "我就真的执行这一步,执行完把结果告诉你。",
            "if_reject": "我就不执行,什么都不会发生。",
            "advice": ("建议先别批,风险点在上面写着了。" if restricted
                       else "建议批准,我没看到额外的风险。"),
        }
        details = {"tool": record.get("tool"), "target": self._safe_text(record.get("target")), "risk": risk or None, "warnings": list(record.get("warnings") or [])[:32], "risk_reasons": risk_reasons, "handoff_required": restricted, "binding_sha256": binding_sha256}
        receipt = record.get("outcome")
        expires = record.get("expires_at")
        if isinstance(expires, str):
            expires_at = expires
        elif expires is not None:
            expires_at = _iso(float(expires))
        else:
            expires_at = None
        revision = int(record.get("revision") or 1)
        view_digest = _sha({"revision": revision, "binding_sha256": binding_sha256})
        details["reason_plain"] = explain["why"]
        decision = record.get("decision") if isinstance(record.get("decision"), dict) else {}
        decided_by = _authority_label(decision.get("decided_by"))
        decided_at = _iso(decision.get("decided_at")) if decision.get("decided_at") is not None else None
        if state == "rejected" and str(decision.get("reason") or "") == "policy_changed":
            # ToolPolicy.claim() records the approver (watch:...) even when it
            # rejects because policy tightened. That is a system decision, not
            # Sir rejecting himself.
            decided_by = "system"
        if state == "expired":
            # ToolPolicy expires on read without writing a decision. That is a
            # real, automatic decision and must never look like "nobody decided".
            decided_by = "timeout"
            decided_at = decided_at or expires_at
        elif state in {"failed", "rejected", "executed"} and decided_by is None:
            # A terminal failure/completion is a system outcome, not an empty
            # decision owner.
            decided_by = "system"
            decided_at = decided_at or _iso(record.get("updated_at")) or _iso(record.get("created_at"))
        if decided_by in {"system", "timeout", "agent"}:
            explain["why"] = (explain["why"] + " " if explain["why"] else "") + \
                f"这一步由系统在 {decided_at or '之前'} 自动处理。"
        details["reason_plain"] = explain["why"]
        phase = _EXECUTION_PHASE.get(state, "failed")
        if state == "rejected" and decided_by not in {None, "sir"}:
            phase = "failed"
        executing_unknown = state == "executing"
        unknown_effects = state == "unknown" or executing_unknown
        unknown_reason = None
        if state == "unknown":
            unknown_reason = explain["why"] or "这一步做到一半断了，我拿不到确定的结果。"
        elif executing_unknown:
            unknown_reason = "这一步已经开始执行，结果还没回来；可能已经产生副作用。"
        authority = "system" if decided_by in {"system", "timeout", "agent"} else "sir"
        task_state = {
            "phase": phase,
            "summary": explain["what"],
            "steps_done": [],
            "steps_pending": ([{
                "index": 1,
                "title": explain["what"],
                "effect": _effect_for_risk(risk),
            }] if state == "pending" else []),
            "unknown_effects": unknown_effects,
            "unknown_reason": unknown_reason,
            "decided_by": decided_by,
            "decided_at": decided_at,
            "authority": authority,
        }
        return {"kind": "execution_approval", "id": approval_id, "revision": revision,
                "digest": view_digest, "summary": explain["what"],
                "human": explain, "details": details, "status": state,
                "expires_at": expires_at, "allowed_actions": allowed,
                "requires_strong_auth": requires,
                "task_state": task_state,
                "receipt": self._safe_result(receipt) if receipt is not None else None}

    def _task_view(self, task: dict[str, Any]) -> dict[str, Any]:
        tid = str(task["task_id"])
        revision = int(task.get("revision", 1))
        reason = str(task.get("error") or "")
        status = str(task.get("state") or "unknown")
        waiting_kind = str(task.get("waiting_kind") or "")
        is_question = status == "waiting_sir" and waiting_kind == "question"
        unknown_reasons = {"unknown", "orphaned_attempt_unknown", "review_delivery_uncertain", "review_resume_failed", "release_delivery_unknown", "delivery_unknown", "redteam_rejected", "review_rejected"}
        restricted = not is_question and (reason in unknown_reasons or reason.endswith("_unknown") or "private" in reason.lower())
        digest = _sha({"id": tid, "revision": revision, "state": task.get("state"), "error": reason, "result_json": task.get("result_json")})
        # 2026-11-14: 选择权在 Sir 手上,不做"只给个按钮"或"干脆不给按钮"。
        # 状态不明时也不是不让他选,而是把风险和我的建议讲清楚由他定。
        # A question is not an approve/reject decision: no buttons, show the
        # question itself. Otherwise "approve" would silently cancel a task
        # that was waiting for an answer.
        allowed = [] if is_question else (["approve", "reject"] if status == "waiting_sir" else [])
        if is_question:
            question = _task_question(task)
            explain = {
                "what": question,
                "why": "这一步在等你回答问题，不是批准或拒绝。",
                "if_approve": "这一屏没有“通过/拒绝”的按钮。",
                "if_reject": "这一屏没有“通过/拒绝”的按钮。",
                "advice": "请直接回答这个问题，我再接着做。",
            }
        else:
            explain = _explain_task(task, reason, restricted)
        events = self._task_events(tid, revision)
        events_unknown = events is None
        events = events or []
        decided_event = next(
            (event for event in reversed(events)
             if str(getattr(event, "event", "")) in {
                 "sir_released", "sir_closed_no_delivery", "sir_closed_company_step",
                 "cancelled", "failed", "completed",
             }),
            None,
        )
        decision_payload = getattr(decided_event, "payload", {}) if decided_event is not None else {}
        decided_by = _authority_label(decision_payload.get("decided_by")) if isinstance(decision_payload, dict) else None
        if decided_by is None and str(getattr(decided_event, "event", "")) in {
            "sir_released", "sir_closed_no_delivery", "sir_closed_company_step",
        }:
            decided_by = "sir"
        decided_at = _iso(getattr(decided_event, "at", None)) if decided_event is not None else None
        if status in {"failed", "done", "cancelled"} and decided_by is None:
            # Do not leave a terminal item with an empty "who decided"; an
            # automatic/system end is still a decision owner the client can show.
            decided_by = "system"
            decided_at = decided_at or _iso(task.get("updated_at"))
        if decided_by in {"system", "timeout", "agent"}:
            explain["why"] = (explain["why"] + " " if explain["why"] else "") + \
                f"这一步由系统在 {decided_at or '之前'} 自动处理。"
        unknown_effects = reason in _UNKNOWN_TASK_REASONS or status == "unknown" or events_unknown
        unknown_reason = explain["why"] if unknown_effects else None
        if events_unknown:
            unknown_reason = "读不到任务历史，无法确认它做过什么。"
        phase = _TASK_PHASE.get(status, "failed")
        if status in {"cancelled", "done"} and decided_by not in {None, "sir"}:
            phase = "failed" if status == "cancelled" else "completed"
        authority = "system" if decided_by in {"system", "timeout", "agent"} else "sir"
        task_state = {
            "phase": phase,
            "summary": explain["what"],
            "steps_done": _task_steps_done(events),
            "steps_pending": _task_steps_pending(task, explain),
            "unknown_effects": unknown_effects,
            "unknown_reason": unknown_reason,
            "decided_by": decided_by,
            "decided_at": decided_at,
            "authority": authority,
        }
        return {"kind": "waiting_sir", "id": tid, "revision": revision,
                "digest": digest, "summary": explain["what"],
                "human": explain,
                "details": {"reason": reason or None, "reason_plain": explain["why"],
                            "handoff_required": restricted,
                            "state_seq": task.get("state_seq")},
                "status": status, "expires_at": None,
                "allowed_actions": allowed,
                "task_state": task_state,
                # Sir 2026-11-14: 鉴权跟账号走,登录即管理员,不再要求强认证。
                "requires_strong_auth": False, "receipt": None}

    def list_items(self, *, kind: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        if kind is not None and kind not in KINDS:
            raise BridgeError(400, "invalid_kind")
        if status is not None and status not in {"pending", "executing", "executed", "rejected", "expired", "waiting_sir", "queued", "running", "done", "failed", "cancelled", "unknown"}:
            raise BridgeError(400, "invalid_status")
        out: list[dict[str, Any]] = []
        if kind in (None, "execution_approval"):
            from tool_policy import ToolPolicy
            try:
                records = ToolPolicy.for_data_root(self.policy_root).list_pending(include_full=True)
            except (OSError, sqlite3.Error):
                # A broken policy store must not 500 the whole approval list.
                records = []
            for record in records:
                view = self._execution_view(record)
                if status is None or view["status"] == status:
                    out.append(view)
        if kind in (None, "waiting_sir"):
            try:
                from task_ledger import TaskLedger
                ledger = TaskLedger(self.data_root / "task-ledger.db", readonly=True)
                with ledger.connection() as db:
                    rows = db.execute("SELECT * FROM tasks WHERE lane='background' AND state='waiting_sir' ORDER BY updated_at").fetchall()
                for row in rows:
                    view = self._task_view(dict(row))
                    if status is None or view["status"] == status:
                        out.append(view)
            except (FileNotFoundError, OSError, sqlite3.Error):
                # A locked/corrupt task ledger must not take down the whole
                # approval list (including execution approvals).
                pass
        return out

    def detail(self, item_id: str) -> dict[str, Any]:
        if not isinstance(item_id, str):
            raise BridgeError(400, "invalid_id")
        if APPROVAL_ID_RE.fullmatch(item_id):
            record = self._execution_record(item_id)
            if record is None:
                raise BridgeError(404, "not_found")
            return self._execution_view(record)
        if TASK_ID_RE.fullmatch(item_id):
            record = self._task_record(item_id)
            if record is None or record.get("lane") != "background":
                raise BridgeError(404, "not_found")
            return self._task_view(record)
        raise BridgeError(400, "invalid_id")

    def _payload_digest(self, item_id: str, decision: str, view: dict[str, Any], reason_normalized: str | None = None) -> str:
        payload: dict[str, Any] = {"id": item_id, "decision": decision, "kind": view["kind"], "revision": view["revision"], "digest": view["digest"]}
        if reason_normalized is not None:
            # approval_reason_v1: the reason joins the digest, but only when
            # present, so a no-reason replay keeps the historical digest.
            payload["reason"] = reason_normalized
        return _sha(payload)

    def _existing(self, request_id: str) -> sqlite3.Row | None:
        with self._db() as db:
            return db.execute("SELECT * FROM mobile_approval_requests WHERE request_id=?", (request_id,)).fetchone()

    def _wait_receipt(self, request_id: str, timeout: float = 10.0) -> dict[str, Any] | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            row = self._existing(request_id)
            if row is None:
                return None
            receipt = json.loads(row["receipt_json"])
            if receipt.get("status") != "accepted":
                return receipt
            time.sleep(0.01)
        row = self._existing(request_id)
        if row is None:
            return None
        receipt = json.loads(row["receipt_json"])
        if receipt.get("status") == "accepted":
            receipt = {**receipt, "status": "unknown", "error_code": "decision_outcome_unknown", "completed_at": _iso(time.time())}
        return receipt

    def _validate_reason(self, decision: str, reason: Any) -> tuple[str | None, str | None, str | None]:
        """approval_reason_v1 (contract §1): reasons ride on reject only.

        Returns (raw, normalized, sha256-hex); None triplet when no reason.
        """
        if reason is None:
            return None, None, None
        # R3 (bridge mirror of the gateway's contract guard): a reason rides on
        # reject only. The gateway already refuses the field for any other
        # decision, but the bridge enforces the same rule itself so a caller that
        # skips the gateway can never carry a reason in: an unknown decision is
        # rejected for the decision first (invalid_decision), and anything else
        # that is not reject is reason_not_allowed. The reason is never even
        # normalized for those decisions.
        if isinstance(decision, str) and decision not in DECISIONS:
            raise BridgeError(400, "invalid_decision")
        if decision != "reject":
            raise BridgeError(400, "reason_not_allowed")
        try:
            normalized, sha_hex = approval_reason.normalize_reason(reason)
        except approval_reason.ReasonError as exc:
            raise BridgeError(exc.status, exc.code) from None
        return reason, normalized, sha_hex

    def decide(self, item_id: str, request_id: str, decision: str, *, device: Any, revision: int | None = None, digest: str | None = None, reason: Any = None) -> dict[str, Any]:
        reason_raw, reason_normalized, reason_sha = self._validate_reason(decision, reason)
        with self._decision_lock:
            return self._decide_locked(item_id, request_id, decision, device=device, revision=revision, digest=digest, reason=(reason_raw, reason_normalized, reason_sha))

    def _decide_locked(self, item_id: str, request_id: str, decision: str, *, device: Any, revision: int | None = None, digest: str | None = None, reason: tuple[str | None, str | None, str | None] | None = None) -> dict[str, Any]:
        if not REQUEST_ID_RE.fullmatch(request_id or ""):
            raise BridgeError(400, "invalid_request_id")
        if decision not in DECISIONS:
            raise BridgeError(400, "invalid_decision")
        device_id = self._device_id(device)
        existing = self._existing(request_id)
        if existing is not None:
            if existing["device_id"] != device_id:
                raise BridgeError(403, "forbidden")
            if existing["item_id"] != item_id or existing["decision"] != decision:
                raise BridgeError(409, "request_id_payload_conflict")
            # approval_reason_v1: a stored decision replays only with the same
            # reason (normalized); any change is a payload conflict.
            if (reason[2] if reason else None) != (existing["reason_sha256"] or None):
                raise BridgeError(409, "request_id_payload_conflict")
            receipt = json.loads(existing["receipt_json"])
            if revision is not None and (receipt.get("revision") != revision or receipt.get("digest") != digest):
                raise BridgeError(409, "request_id_payload_conflict")
            return receipt if receipt.get("status") != "accepted" else (self._wait_receipt(request_id) or receipt)
        view = self.detail(item_id)
        if type(revision) is not int:
            raise BridgeError(400, "invalid_request")
        if revision != view["revision"]:
            raise BridgeError(409, "stale_revision", data={
                "current_revision": view["revision"], "digest": view["digest"]})
        device_id = self._device_id(device)
        if view["status"] in {"executing", "unknown"}:
            # In flight is not a finished decision; returning already_decided
            # here would claim a decision that has not happened.
            raise BridgeError(409, "not_allowed", data={
                "allowed_actions": list(view["allowed_actions"]),
                "current_revision": view["revision"],
            })
        if view["status"] not in {"pending", "waiting_sir"}:
            receipt = view.get("receipt") if isinstance(view.get("receipt"), dict) else {}
            decided = receipt.get("decision") if isinstance(receipt, dict) else None
            if decided is None:
                decided = {"done": "approve", "cancelled": "reject", "executed": "approve",
                           "rejected": "reject", "expired": "reject", "failed": "reject"}.get(str(view["status"]))
            state = view.get("task_state") if isinstance(view.get("task_state"), dict) else {}
            raise BridgeError(409, "already_decided", data={
                "decision": decided,
                "decided_by": state.get("decided_by"),
                "decided_at": state.get("decided_at"),
                "current_revision": view["revision"],
            })
        if not isinstance(digest, str) or digest != view["digest"]:
            raise BridgeError(409, "digest_mismatch", data={
                "current_revision": view["revision"], "digest": view["digest"]})
        if decision not in view["allowed_actions"]:
            raise BridgeError(409, "not_allowed", data={
                "allowed_actions": list(view["allowed_actions"]),
                "current_revision": view["revision"],
            })
        payload_digest = self._payload_digest(item_id, decision, view, reason_normalized=(reason[1] if reason else None))
        now = time.time()
        receipt: dict[str, Any] = {"request_id": request_id, "decision": decision, "kind": view["kind"], "id": item_id, "revision": view["revision"], "digest": view["digest"], "accepted_at": _iso(now), "completed_at": None, "status": "accepted", "effect": None, "error_code": None, "reason": reason[0] if reason else None, "reason_sha256": reason[2] if reason else None}
        winner = False
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM mobile_approval_requests WHERE request_id=?", (request_id,)).fetchone()
            if row is not None:
                prior = json.loads(row["receipt_json"])
                if (row["item_id"], row["decision"], row["payload_digest"], row["device_id"]) != (item_id, decision, payload_digest, device_id):
                    raise BridgeError(409, "request_id_payload_conflict")
            else:
                conflict = db.execute("SELECT * FROM mobile_approval_item_claims WHERE kind=? AND item_id=? AND revision=?", (view["kind"], item_id, view["revision"])).fetchone()
                if conflict is not None:
                    claim_state = str(conflict["state"] or "committed")
                    if claim_state == "in_flight":
                        age = time.time() - float(conflict["created_at"] or 0)
                        if age <= IN_FLIGHT_STALE_SECONDS:
                            raise BridgeError(409, "decision_in_progress", data={
                                "decision": conflict["decision"],
                                "current_revision": view["revision"],
                            })
                        # Crashed process: release the abandoned claim so this
                        # decision can proceed. The old request keeps its
                        # receipt for audit; a fresh request_id is used here.
                        db.execute("DELETE FROM mobile_approval_item_claims WHERE kind=? AND item_id=? AND revision=? AND request_id=?",
                                   (view["kind"], item_id, view["revision"], conflict["request_id"]))
                    elif claim_state == "unknown":
                        raise BridgeError(409, "decision_outcome_unknown", data={
                            "decision": conflict["decision"],
                            "decided_by": "system",
                            "decided_at": _iso(conflict["created_at"]),
                            "current_revision": view["revision"],
                        })
                    else:
                        raise BridgeError(409, "already_decided", data={
                            "decision": conflict["decision"],
                            "decided_by": "sir",
                            "decided_at": _iso(conflict["created_at"]),
                            "current_revision": view["revision"],
                        })
                db.execute("INSERT INTO mobile_approval_item_claims (kind,item_id,revision,digest,request_id,decision,payload_digest,device_id,created_at,reason,reason_sha256,state) VALUES(?,?,?,?,?,?,?,?,?,?,?,'in_flight')", (view["kind"], item_id, view["revision"], view["digest"], request_id, decision, payload_digest, device_id, now, reason[0] if reason else None, reason[2] if reason else None))
                db.execute("INSERT INTO mobile_approval_requests (request_id,kind,item_id,payload_digest,decision,status,receipt_json,device_id,created_at,updated_at,reason,reason_sha256) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (request_id, view["kind"], item_id, payload_digest, decision, "accepted", json.dumps(receipt, ensure_ascii=False), device_id, now, now, reason[0] if reason else None, reason[2] if reason else None))
                db.commit()
                prior = None
                winner = True
        if not winner:
            return prior if prior.get("status") != "accepted" else (self._wait_receipt(request_id) or prior)
        try:
            result = self._apply(view, decision, device)
            receipt.update(result)
        except BridgeError as exc:
            receipt.update({"status": "rejected", "error_code": exc.code})
        except Exception as exc:
            receipt.update({"status": "unknown", "error_code": type(exc).__name__})
        receipt["completed_at"] = _iso(time.time())
        outcome = str(receipt.get("status") or "unknown")
        no_effect_failure = outcome in {"rejected", "failed"} and bool(receipt.get("error_code"))
        if outcome == "executed" or (outcome == "rejected" and not receipt.get("error_code")):
            claim_state = "committed"
        elif outcome == "failed" or no_effect_failure:
            claim_state = "delete"
        else:
            claim_state = "unknown"
        with self._db() as db:
            db.execute("UPDATE mobile_approval_requests SET status=?,receipt_json=?,updated_at=? WHERE request_id=?", (receipt["status"], json.dumps(self._receipt(receipt), ensure_ascii=False), time.time(), request_id))
            if claim_state == "delete":
                db.execute("DELETE FROM mobile_approval_item_claims WHERE kind=? AND item_id=? AND revision=? AND request_id=?", (view["kind"], item_id, view["revision"], request_id))
            else:
                db.execute("UPDATE mobile_approval_item_claims SET state=? WHERE kind=? AND item_id=? AND revision=? AND request_id=?", (claim_state, view["kind"], item_id, view["revision"], request_id))
            db.commit()
        return self._receipt(receipt)

    def _apply(self, view: dict[str, Any], decision: str, device: Any) -> dict[str, Any]:
        item_id = view["id"]
        actor = "watch:" + self._device_id(device)
        if view["kind"] == "execution_approval":
            from tool_policy import ToolPolicy, binding_digest
            policy = ToolPolicy.for_data_root(self.policy_root)
            record = policy.get(item_id)
            if record is None:
                raise BridgeError(404, "not_found")
            if record.get("state") != "pending":
                raise BridgeError(409, "approval_not_actionable")
            # Reuse the exact policy seal. Reconstructing a subset here would
            # reject every legitimate Watch decision because the policy binding
            # also covers warnings, executor, grant/conversation context, and
            # creation time.
            from tool_policy import binding_digest
            expected_binding = record.get("binding_sha256") or binding_digest(record)
            if decision == "reject":
                try:
                    record = policy.reject(item_id, decided_by=actor, expected_binding_sha256=expected_binding, expected_state="pending")
                except Exception:
                    raise BridgeError(409, "approval_changed") from None
                if record is None:
                    raise BridgeError(404, "not_found")
                if record.get("state") != "rejected":
                    raise BridgeError(409, "approval_not_rejected")
                return {"status": "rejected", "effect": "none"}
            # The policy claim performs the binding check in its write lock; this
            # is the atomic CAS boundary between detail and execution.
            from tool_policy import approve_pending
            try:
                result = approve_pending(self.data_root, item_id, "once", decided_by=actor, expected_binding_sha256=expected_binding)
            except Exception:
                raise BridgeError(409, "approval_changed") from None
            result_status = str(result.get("status") or "unknown")
            if result_status == "completed":
                return {"status": "executed", "effect": "existing_tool_router", "receipt": self._safe_result(result)}
            if result_status in {"unknown", "executing"}:
                return {"status": "unknown", "effect": None, "error_code": "execution_unknown"}
            return {"status": "rejected", "effect": None, "error_code": str(result.get("error") or "approval_not_completed")}
        from task_workers import sir_confirm_task
        verb = "release" if decision == "approve" else "cancel"
        result = sir_confirm_task(verb, item_id, root=self.data_root)
        if result.get("error"):
            code = str(result["error"])
            if code == "release_delivery_unknown":
                return {"status": "unknown", "effect": None, "error_code": code}
            # release_not_delivered is a known no-effect failure: task_workers
            # explicitly says nothing left the machine. Raise so the claim is
            # released and Sir can retry instead of being told "system decided".
            raise BridgeError(409, code)
        result_status = str(result.get("status") or ((result.get("task") or {}).get("state")) or "unknown") if isinstance(result, dict) else "unknown"
        if result_status not in {"completed", "done", "cancelled"}:
            if result_status in {"unknown", "executing", "replay"}:
                return {"status": "unknown", "effect": None, "error_code": "execution_unknown"}
            return {"status": "rejected", "effect": None, "error_code": "execution_not_completed"}
        return {"status": "executed", "effect": "existing_task_semantics", "receipt": self._safe_result(result)}

    def receipt(self, request_id: str, *, device: Any | None = None) -> dict[str, Any]:
        if not REQUEST_ID_RE.fullmatch(request_id or ""):
            raise BridgeError(400, "invalid_request_id")
        row = self._existing(request_id)
        if row is None:
            raise BridgeError(404, "not_found")
        if device is not None and row["device_id"] != self._device_id(device):
            raise BridgeError(403, "forbidden")
        return self._receipt(json.loads(row["receipt_json"]))

    def decision_history(self, item_id: str, *, device: Any = None,
                         limit: Any = None, cursor: Any = None) -> dict[str, Any]:
        """approval_reason_v1: every stored decision for one item, newest first.

        Scope is deliberately owner-wide, and this is the exact behaviour:

        * every decision recorded for the item is returned, whichever of the
          owner's devices made it - a decision row carries nothing
          device-specific, and the view exists to answer "who rejected this and
          why" from whichever device is at hand;
        * an item id with no decisions returns an empty page rather than 404, so
          the ledger says nothing about whether an approval id exists;
        * individual receipts stay device-scoped: ``receipt()`` answers 403 for
          another device's request_id.

        ``device`` is accepted for symmetry with the other entry points and for
        the capability gate the caller performs; it does not narrow the result.
        """
        if not isinstance(item_id, str):
            raise BridgeError(400, "invalid_id")
        # Parameter errors are answered before the id is looked up, so a bad
        # limit/cursor is 400 invalid_request whatever the item is.
        try:
            approval_reason._parse_limit(limit)
            if cursor not in (None, ""):
                approval_reason.decode_cursor(cursor)
        except approval_reason.ReasonError as exc:
            raise BridgeError(exc.status, exc.code) from None
        try:
            return approval_reason.decision_history(self.db_path, item_id, limit=limit, cursor=cursor)
        except approval_reason.ReasonError as exc:
            raise BridgeError(exc.status, exc.code) from None


def make_device_lookup(store: Any) -> Callable[[str], Any]:
    return store.authenticate

__all__ = ["MobileApprovalBridge", "BridgeError", "make_device_lookup"]

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "mobile_approval_bridge",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
