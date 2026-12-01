"""K1 邮件批复窄桥（守护进程侧）。

mail_bridge 是独立的 EXTERNAL 守护进程，注册表把它登记成「非驻留孤岛」——
它不许静态依赖产品包。所以审批批复的判定放在这里：守护进程收到
``{"type": "chat", "channel": "email", "from": ..., "text": ...}`` 时先问本模块，
命中审批邮件就返回确认文案，不再当普通聊天处理。

行为边界：
- ``JARVIS_K1_MODE`` 缺省 off；off 时立刻返回 None，聊天路径与现在完全一致。
- 任何异常都吞掉并返回 None（K1 是可选子系统，不能影响主聊天链路）。
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import time
from pathlib import Path
from typing import Any

# HMAC authenticates this mail process, NOT the human sender. mail_bridge only
# checks the parsed From header in a TLS-authenticated IMAP mailbox: it does not
# verify DKIM/SPF/DMARC or a trusted Authentication-Results header. A forged From
# accepted by that mailbox can therefore still be signed. Same-uid code able to
# read the receipt key can sign too; this is not an isolation boundary. Use a
# dedicated mail service uid/key and independently authenticated sender ingress
# when untrusted workers run under the daemon uid.
_REVIEW_MAIL_PURPOSE = "jarvis.review-resolution.email.v1"
_REVIEW_MAIL_TTL = 300

# 邮件里能当命令处理的首词。解除审查 = 解除跨任务去重；
# 放行/重做/取消 = Sir 处理停在执行确认门的后台任务（一次性凭证同一套）。
CONFIRM_COMMANDS = {"放行": "release", "重做": "redo", "取消": "cancel"}
CONFIRM_PREFIXES = tuple(CONFIRM_COMMANDS)
MAIL_COMMANDS = ("解除审查", *CONFIRM_PREFIXES)
SIR_CONFIRM_FORMAT = ("格式：一行只写 放行 <编号> / 重做 <编号> / 取消 <编号>"
                      "（编号形如 apr-… = 执行审批，t-… = 停下的后台任务）")
_CONFIRM_LINE = re.compile(
    r"\A(放行|重做|取消)[ \t]+(apr-[0-9a-f]{32}|t-[0-9a-f]{12})\Z"
)
#: 任务编号的形态与 task_workers.TASK_ID 同一份口径（那边是整行匹配的唯一来源）。
_TASK_ID = re.compile(r"t-[0-9a-f]{12}")


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _review_mail_key(*, create: bool) -> tuple[bytes, Path]:
    # Reuse the existing receipt key; domain separation prevents receipt reuse.
    from redteam_gate import load_receipt_key, receipt_key_path
    key = load_receipt_key(os.environ, create=create)
    path = receipt_key_path(os.environ)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise ValueError("unsafe review mail key")
    return key, path


def _mail_binding(request: dict[str, Any]) -> dict[str, str]:
    fields = ("type", "channel", "from", "text", "message_id")
    if any(not isinstance(request.get(field), str) for field in fields):
        raise ValueError("invalid review mail binding")
    return {field: request[field] for field in fields}


def issue_review_mail_credential(request: dict[str, Any], *, allowed_sender: str,
                                 uidvalidity: str, mail_uid: int) -> dict[str, Any]:
    """Called only after mail_bridge admits the registered From via IMAP.

    This is a local HMAC proof, not a DKIM proof or same-uid sandbox. It is the
    mail-ingress proof for every command mail, 解除审查 and 放行/重做/取消 alike:
    one binding, one purpose, one consumption ledger.
    """
    binding = _mail_binding(request)
    if (not allowed_sender or binding["from"].strip().lower() != allowed_sender.strip().lower()
            or binding["type"] != "chat" or binding["channel"] != "email"
            or not binding["text"].strip().startswith(MAIL_COMMANDS)
            or type(mail_uid) is not int or mail_uid < 1):
        raise ValueError("unregistered review sender")
    key, _ = _review_mail_key(create=True)
    credential = {"purpose": _REVIEW_MAIL_PURPOSE, "issued_at": int(time.time()),
                  "nonce": secrets.token_hex(32), "uidvalidity": str(uidvalidity),
                  "mail_uid": mail_uid}
    credential["signature"] = hmac.new(key, _canonical(
        {"credential": credential, "request": binding}), hashlib.sha256).hexdigest()
    return credential


def _consume_review_mail_credential(request: dict[str, Any]) -> bool:
    """Verify and durably burn both nonce and IMAP delivery under one flock.

    Consumption precedes the journal write: a crash/failure burns permission,
    never revives it. A fresh human mail is required after uncertain delivery.
    No task-table columns are needed, and concurrent processes share this lock.
    """
    try:
        credential = request.get("review_mail_credential")
        fields = {"purpose", "issued_at", "nonce", "uidvalidity", "mail_uid", "signature"}
        if not isinstance(credential, dict) or set(credential) != fields:
            return False
        import re
        if (credential["purpose"] != _REVIEW_MAIL_PURPOSE
                or type(credential["issued_at"]) is not int
                or not 0 <= time.time() - credential["issued_at"] <= _REVIEW_MAIL_TTL
                or type(credential["mail_uid"]) is not int or credential["mail_uid"] < 1
                or not isinstance(credential["uidvalidity"], str)
                or not isinstance(credential["nonce"], str)
                or re.fullmatch(r"[0-9a-f]{64}", credential["nonce"]) is None
                or not isinstance(credential["signature"], str)
                or re.fullmatch(r"[0-9a-f]{64}", credential["signature"]) is None):
            return False
        key, path = _review_mail_key(create=False)
        unsigned = {name: value for name, value in credential.items() if name != "signature"}
        binding = _mail_binding(request)
        expected = hmac.new(key, _canonical({"credential": unsigned, "request": binding}),
                            hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, credential["signature"]):
            return False
        delivery = hashlib.sha256(_canonical({
            "from": binding["from"], "message_id": binding["message_id"],
            "uidvalidity": credential["uidvalidity"], "mail_uid": credential["mail_uid"]})).hexdigest()
        record = credential["nonce"] + " " + delivery
        ledger = path.with_name(path.name + ".review-mail-consumed")
        fd = os.open(ledger, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a+", encoding="ascii") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) & 0o077):
                return False
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            stream.seek(0)
            seen: set[str] = set()
            for line in stream:
                if re.fullmatch(r"[0-9a-f]{64} [0-9a-f]{64}\n", line) is None:
                    return False  # truncated/corrupt ledger must not revive a proof
                seen.update(line.split())
            if credential["nonce"] in seen or delivery in seen:
                return False
            stream.write(record + "\n")
            stream.flush()
            os.fsync(stream.fileno())
            # Persist the new ledger directory entry before changing task state.
            parent_fd = os.open(ledger.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
        return True
    except Exception:
        return False  # missing key, unsafe files, IO failure, malformed proof: deny

__all__ = [
    "approval_reply_for_email",
    "issue_review_mail_credential",
    "review_resolution_for_email",
    "sir_confirm_for_email",
]


def task_data_root(environ: dict[str, str] | None = None) -> Path:
    """Task ledger + tool_policy root: JARVIS_HOME > ~/.jarvis (same as cost_ledger)."""
    env = os.environ if environ is None else environ
    home = (env.get("JARVIS_HOME") or "").strip()
    return Path(home) if home else Path.home() / ".jarvis"


def _apply_confirmation(verdict: str, approval_id: str, *, data_root: Path) -> dict[str, Any]:
    """放行 = execute once; 重做 = void and re-ask next run; 取消 = void + cancel task."""
    import task_api
    import tool_policy

    policy = tool_policy.ToolPolicy.for_data_root(data_root)
    record = policy.get(approval_id)
    if record is None:
        return {"error": "unknown_approval",
                "reply": f"没有 {approval_id} 这条待确认申请（可能已过期、已处理或不在 {data_root}）；"
                         "没有执行任何动作。"}
    state = str(record.get("state") or "")
    task_id = record.get("conversation_id")
    if verdict == "release":
        if state != "pending":
            return {"error": "approval_not_pending",
                    "reply": f"{approval_id} 现在不是待确认状态（{state}）；没有执行任何动作。"}
        # shortcut: this executes inside the mail reply, so a slow tool can outlast
        # mail_bridge's 40 s receipt window; a resend then only gets a refusal (the
        # approval is no longer pending) and never a second run.
        result = tool_policy.approve_pending(data_root, approval_id, "once", decided_by="email")
        status = str(result.get("status") or "unknown")
        return {"approval": {"approval_id": approval_id, "status": status, "decided_by": "email"},
                "reply": f"已放行 {approval_id}：按原参数执行一次，结果 {status}，不会重跑；"
                         f"任务下次跑到这一步会采纳这次结果。"}
    if verdict == "redo":
        if state != "pending":
            return {"error": "approval_not_pending",
                    "reply": f"{approval_id} 现在不是待确认状态（{state}）；没有作废、也没有执行。"}
        if not isinstance(task_id, str) or not task_id.startswith("task-"):
            return {"error": "approval_without_task",
                    "reply": f"{approval_id} 不属于可重做的后台任务；没有作废、也没有执行。"}
        policy.reject(approval_id, decided_by="email")
        try:
            task_api.redo_paused_step(data_root, task_id, approval_id)
        except Exception as exc:  # noqa: BLE001 - say exactly what is still true
            return {"error": "redo_step_failed",
                    "reply": f"已作废 {approval_id}（未执行），但任务 {task_id} 的暂停记录没清掉"
                             f"（{type(exc).__name__}）；它下次重跑会按拒绝处理。"}
        return {"approval": {"approval_id": approval_id, "status": "rejected", "decided_by": "email"},
                "reply": f"已作废 {approval_id}，这一步没有执行；任务 {task_id} 下次跑到这里会重新申请"
                         "（新编号，会再发一封确认邮件）。"}
    # 取消
    notes: list[str] = []
    if state == "pending":
        policy.reject(approval_id, decided_by="email")
        notes.append(f"已作废 {approval_id}（没有执行）")
    elif state in {"rejected", "expired"}:
        notes.append(f"{approval_id} 早已 {state}（没有执行）")
    else:
        notes.append(f"{approval_id} 已是 {state}：已发生的动作不能撤回")
    if isinstance(task_id, str) and task_id.startswith("task-"):
        try:
            task_api.cancel(data_root, task_id)
            notes.append(f"任务 {task_id} 已标记取消，后面的步骤不再执行")
        except Exception as exc:  # noqa: BLE001 - report, never pretend
            notes.append(f"任务 {task_id} 取消失败（{type(exc).__name__}）")
    else:
        notes.append("这条申请不挂在后台任务上，没有任务可取消")
    return {"approval": {"approval_id": approval_id, "status": "cancelled", "decided_by": "email"},
            "reply": "；".join(notes) + "。"}


def _apply_task_confirmation(verdict: str, task_id: str, *, server: Any = None,
                             data_root: Path | None = None) -> dict[str, Any]:
    """放行/重做/取消 落在后台任务池（waiting_sir），不是执行审批门。

    编号前缀决定语义：``apr-`` 是执行审批门，``t-`` 是停下的后台任务。两个
    账本互不冒充：任务编号绝不进 tool_policy，审批编号也绝不进任务池。
    """
    try:
        from task_workers import sir_confirm_task
    except Exception as exc:  # noqa: BLE001 - 任务池装不起来就说清楚，不改状态
        return {"error": "task_pool_unavailable",
                "reply": f"后台任务账本读不到（{type(exc).__name__}）；没有执行任何动作。"}
    try:
        return sir_confirm_task(verdict, task_id, root=data_root, server=server)
    except Exception as exc:  # noqa: BLE001 - 绝不回退成一次模型调用
        return {"error": "sir_confirm_failed",
                "reply": f"处理 {task_id} 失败（{type(exc).__name__}）；状态可能没变，请先看 status。"}


def sir_confirm_for_email(request: dict[str, Any], *, peer_uid: int | None,
                          data_root: Path | None = None,
                          server: Any = None) -> dict[str, Any] | None:
    """Sir 用一行邮件处理停下的后台工作：放行 / 重做 / 取消 <编号>。

    两种编号走同一道门、同一张凭证：``apr-…`` 是执行审批门（这一步要不要执行），
    ``t-…`` 是后台任务池（任务停下等 Sir 收尾）。Trust boundary is the same as
    解除审查: registered From, same-uid socket peer and a fresh single-use
    mail_bridge credential. The credential is consumed before anything durable
    changes, so a replayed mail only asks Sir to resend.
    """
    text = request.get("text")
    if not isinstance(text, str) or not text.strip().startswith(CONFIRM_PREFIXES):
        return None
    allowed = os.environ.get("JARVIS_SIR_EMAIL", "").strip().lower()
    sender = request.get("from")
    if (request.get("channel") != "email" or peer_uid != os.geteuid() or not allowed
            or not isinstance(sender, str) or sender.strip().lower() != allowed
            or not _consume_review_mail_credential(request)):
        return {"error": "sir_confirm_forbidden",
                "reply": "拒绝确认：需要 Sir 注册邮箱，以及可信邮件通道的一次性凭证；"
                         "请重新发一封只写一行的邮件。"}
    # Only the new first line is a command; a quoted or padded mail authorizes nothing.
    match = _CONFIRM_LINE.fullmatch(text.strip())
    if match is None:
        return {"error": "invalid_sir_confirm", "reply": SIR_CONFIRM_FORMAT}
    try:
        if _TASK_ID.fullmatch(match[2]):
            return _apply_task_confirmation(CONFIRM_COMMANDS[match[1]], match[2],
                                            server=server, data_root=data_root)
        return _apply_confirmation(CONFIRM_COMMANDS[match[1]], match[2],
                                   data_root=data_root or task_data_root())
    except Exception as exc:  # noqa: BLE001 - never fall back to a model for a command
        return {"error": "sir_confirm_failed",
                "reply": f"确认失败：{type(exc).__name__}；请对照编号重发，或先看 list-pending。"}


def approval_reply_for_email(request: dict[str, Any]) -> str | None:
    """邮件渠道的审批批复处理；不是审批邮件（或 K1 关闭）返回 None。"""
    if os.environ.get("JARVIS_K1_MODE", "off").strip().lower() not in {"shadow", "on"}:
        return None
    sender = request.get("from")
    text = request.get("text")
    if not isinstance(sender, str) or not isinstance(text, str):
        return None
    try:
        from jarvis.k1_approval_outbox import inbound_decision
    except Exception:  # noqa: BLE001 - 产品未安装/导入失败时降级为普通聊天
        return None
    try:
        decision = inbound_decision(os.environ, from_addr=sender, body=text)
    except Exception:  # noqa: BLE001 - 审批子系统故障不得打断聊天
        return None
    if decision is None:
        return None
    return str(decision.get("reply_text") or "")


def review_resolution_for_email(request: dict[str, Any], *, runner: Any,
                                peer_uid: int | None) -> dict[str, Any] | None:
    """Only a fresh, single-use mail_bridge HMAC can authorize resolution.

    Registered sender and socket uid remain necessary, but are not credentials.
    See the module's explicit mail-sender and same-uid trust limitations.
    """
    text = request.get("text")
    if not isinstance(text, str) or not text.strip().startswith("解除审查"):
        return None
    allowed = os.environ.get("JARVIS_SIR_EMAIL", "").strip().lower()
    sender = request.get("from")
    if (request.get("channel") != "email" or peer_uid != os.geteuid() or not allowed
            or not isinstance(sender, str) or sender.strip().lower() != allowed
            or not _consume_review_mail_credential(request)):
        return {"error": "review_resolution_forbidden", "reply": "拒绝解除：需要 Sir 注册邮箱和可信邮件通道的一次性凭证；请发送新邮件确认。"}
    import re
    # Only the new first line is a command; quoted mail cannot authorize a retry.
    match = re.fullmatch(r"解除审查[ \t]+([A-Za-z0-9][A-Za-z0-9_.:-]{0,127})[ \t]+([^\r\n]{1,1000})",
                         text.strip())
    if match is None or not match[2].strip():
        return {"error": "invalid_review_resolution", "reply": "格式：解除审查 <job_id> <明确解除原因>"}
    if runner is None:
        return {"error": "k0_disabled", "reply": "K0 未启用，未写入解除事件。"}
    try:
        result = runner.journal.resolve_review(match[1], actor="sir", reason=match[2],
            apply=True, source="email", message_id=str(request.get("message_id") or "")[:500])
    except Exception as exc:  # no model fallback and no leaked ledger details
        from jarvis.k0.tasks.errors import TaskRejected
        code = exc.code if isinstance(exc, TaskRejected) else "review_resolution_failed"
        return {"error": code, "reply": "未解除：" + code}
    return {"review_resolution": result,
            "reply": f"已确认解除 {match[1]} 的跨任务去重。原任务仍为 UNKNOWN，不采纳未审结果，也不会自动重做；请重新提交请求（使用新 job_id）。"}


def self_evaluate(environ: dict[str, str] | None = None) -> dict[str, object]:
    """静态自检：不碰网络、不写盘，只报开关档位。"""
    mode = (environ or os.environ).get("JARVIS_K1_MODE", "off").strip().lower()
    return {"mode": mode, "bridge": "ready"}
