"""JARVIS ↔ Sir 邮件通道（2026-10-28 Sir 令：通信窗口改为邮件，不再用 iMessage）。

两件事，一个常驻进程：
1. 出：outreach 写进 loop-data/outbox/*.eml 的信（主动联系、摘要、告警）经 SMTP 真发给 Sir。
   成功挪到 outbox/sent/，按 Message-ID 去重，同一封绝不发两次；连续失败 5 次挪到 outbox/failed/。
2. 进：IMAP 轮询收件箱里 Sir 发来的新邮件，去掉引用的旧信，交给守护进程对话（/run/jarvis/jarvis.sock），
   把 JARVIS 的回答作为回信发回（带 In-Reply-To）。先记下 request_id 再等回答，进程中途重启也不会重复提问。

配置 /etc/jarvis/smtp.env：SMTP_HOST/SMTP_PORT/SMTP_USER/SMTP_PASS/MAIL_FROM/MAIL_TO，可选 IMAP_HOST/IMAP_PORT。
"""
from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import email
import imaplib
import json
import os
import re
import socket
import sys
import time
from email import policy
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

import smtp_notify  # 唯一发信实现（并轨后 mail_bridge 不再自己建 SMTP 连接）

DATA = Path(os.environ.get("JARVIS_DATA_ROOT", _site_path("/var/lib/jarvis/loop-data")))
CONFIG = Path(os.environ.get("JARVIS_SMTP_ENV", _site_path("/etc/jarvis/smtp.env")))
SOCK = os.environ.get("JARVIS_SOCKET", _site_path("/run/jarvis/jarvis.sock"))
STATE = DATA / "mail-bridge/state.json"
POLL_SECONDS = int(os.environ.get("JARVIS_MAIL_POLL_SECONDS", "60"))
REPLY_WAIT_SECONDS = 3600
MAX_SEND_ATTEMPTS = 5
SIGNATURE = "JARVIS"

QUOTE_MARKERS = (
    re.compile(r"^-{2,}\s*原始邮件\s*-{2,}"),
    re.compile(r"^-{2,}\s*Original Message\s*-{2,}", re.I),
    re.compile(r"^在.{0,80}写道[:：]\s*$"),
    re.compile(r"^On .{0,200}wrote:\s*$"),
    re.compile(r"^(发件人|From)[:：]"),
    re.compile(r"^发自我的"),
    re.compile(r"^>"),
)


def log(event: str, **fields: object) -> None:
    print(json.dumps({"ts": time.strftime("%F %T"), "event": event, **fields}, ensure_ascii=False), flush=True)


def load_config(path: Path = CONFIG) -> dict[str, str]:
    data: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            data[key.strip()] = value.strip()
    for key in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASS", "MAIL_FROM", "MAIL_TO"):
        if not data.get(key):
            raise SystemExit(f"SMTP 配置缺 {key}")
    data.setdefault("IMAP_HOST", data["SMTP_HOST"].replace("smtp.", "imap.", 1))
    data.setdefault("IMAP_PORT", "993")
    return data


def read_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, STATE)


def strip_quoted(text: str) -> str:
    """只留 Sir 这次新写的部分：遇到第一处引用标记就截断。"""
    kept: list[str] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if any(p.match(line.strip()) for p in QUOTE_MARKERS):
            break
        kept.append(line)
    return "\n".join(kept).strip()


def subject_for(body: str) -> str:
    """主题取正文第一句（去掉称呼），不超过 36 字。outreach 的 reason 是内部判断，不给 Sir 看。"""
    text = re.sub(r"^\s*Sir[，,：:\s]*", "", body.strip())
    first = re.split(r"[。！？!?\n]", text, maxsplit=1)[0].strip() or "来自 JARVIS"
    return first if len(first) <= 36 else first[:35] + "…"


def body_text(msg: email.message.EmailMessage) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    content = part.get_content()
    if part.get_content_type() == "text/html":
        content = re.sub(r"<br\s*/?>|</p>|</div>", "\n", content, flags=re.I)
        content = re.sub(r"<[^>]+>", "", content)
    return content


def sign(body: str) -> str:
    return body.rstrip() + f"\n\n{SIGNATURE}\n"


def smtp_send(mail: EmailMessage, cfg: dict[str, str]) -> None:
    """发信原语统一走 :func:`smtp_notify.send`——邮件只保留**一处** SMTP 实现。

    这里原本是第二份 ``SMTP_SSL + login + send_message``（与 smtp_notify 同 5 行）。并轨时有两个
    必须处理的差异：

    * ``attempts=1``：outbox 自己有重试状态机（``send_attempts`` / ``MAX_SEND_ATTEMPTS``），
      再叠加 smtp_notify 的指数退避会在"其实已投递但超时"的情形上重复发信；
    * ``SystemExit`` 转换：smtp_notify 的 CLI 语义用 ``SystemExit`` 表示最终失败，而 ``outbound``
      只 ``except Exception``——不转换会让整条 mail-bridge 进程退出（且失败次数不记账）。
    """
    try:
        smtp_notify.send(mail, cfg, attempts=1)
    except SystemExit as exc:  # smtp_notify 用它表示"最终发送失败"
        raise RuntimeError(str(exc)) from None


# ---------- 出 ----------

def outbound(cfg: dict[str, str], state: dict, sender=smtp_send) -> int:
    outbox = DATA / "outbox"
    if not outbox.is_dir():
        return 0
    (outbox / "sent").mkdir(exist_ok=True, mode=0o700)
    (outbox / "failed").mkdir(exist_ok=True, mode=0o700)
    sent_ids: list[str] = state.setdefault("sent_message_ids", [])
    attempts: dict[str, int] = state.setdefault("send_attempts", {})
    count = 0
    for path in sorted(outbox.glob("*.eml"), key=lambda p: p.stat().st_mtime):
        draft = email.message_from_bytes(path.read_bytes(), policy=policy.default)
        mid = str(draft["Message-ID"] or path.stem)
        if mid in sent_ids:
            os.replace(path, outbox / "sent" / path.name)
            continue
        text = body_text(draft).strip()
        if not text:
            os.replace(path, outbox / "failed" / path.name)
            log("outbox_empty", file=path.name)
            continue
        mail = EmailMessage()
        mail["From"] = cfg["MAIL_FROM"]
        mail["To"] = cfg["MAIL_TO"]
        mail["Subject"] = subject_for(text)
        mail["Date"] = formatdate(localtime=True)
        mail["Message-ID"] = mid
        mail["X-JARVIS-Channel"] = "email"
        mail["X-JARVIS-Urgency"] = str(draft["X-JARVIS-Urgency"] or "normal")
        mail.set_content(sign(text))
        try:
            sender(mail, cfg)
        except Exception as exc:  # noqa: BLE001 - 记下原因，下轮再试
            attempts[path.name] = attempts.get(path.name, 0) + 1
            log("outbox_send_failed", file=path.name, error=type(exc).__name__, attempt=attempts[path.name])
            if attempts[path.name] >= MAX_SEND_ATTEMPTS:
                os.replace(path, outbox / "failed" / path.name)
            write_state(state)
            continue
        sent_ids.append(mid)
        del sent_ids[:-2000]
        attempts.pop(path.name, None)
        os.replace(path, outbox / "sent" / path.name)
        write_state(state)
        log("outbox_sent", file=path.name, subject=str(mail["Subject"]))
        count += 1
    return count


# ---------- 进 ----------

def sock_call(payload: dict, timeout: float = 40) -> dict:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(SOCK)
    try:
        s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    finally:
        s.close()
    return json.loads(buf.split(b"\n")[0].decode("utf-8", "replace"))


def imap_connect(cfg: dict[str, str]) -> imaplib.IMAP4_SSL:
    box = imaplib.IMAP4_SSL(cfg["IMAP_HOST"], int(cfg["IMAP_PORT"]), timeout=30)
    box.login(cfg["SMTP_USER"], cfg["SMTP_PASS"])
    # 163 不发 IMAP ID 就拒绝 SELECT（Unsafe Login）
    imaplib.Commands.setdefault("ID", ("AUTH", "SELECTED"))
    box._simple_command("ID", '("name" "jarvis" "version" "1.0" "vendor" "jarvis")')
    return box


def fetch_new(cfg: dict[str, str], state: dict) -> list[dict]:
    box = imap_connect(cfg)
    try:
        typ, data = box.select("INBOX", readonly=True)
        validity = box.response("UIDVALIDITY")[1][0]
        validity = validity.decode() if isinstance(validity, bytes) else str(validity)
        typ, data = box.uid("search", None, "ALL")
        all_uids = [int(x) for x in data[0].split()] if data and data[0] else []
        if state.get("uidvalidity") != validity or "last_uid" not in state:
            # 首次或邮箱重建：只认从现在起的新信，旧信一律不处理
            state["uidvalidity"] = validity
            state["last_uid"] = max(all_uids, default=0)
            log("inbox_baseline", last_uid=state["last_uid"])
            return []
        out = []
        for uid in sorted(u for u in all_uids if u > state["last_uid"]):
            typ, parts = box.uid("fetch", str(uid), "(BODY.PEEK[])")
            raw = next((p[1] for p in parts if isinstance(p, tuple)), b"")
            msg = email.message_from_bytes(raw, policy=policy.default)
            sender = email.utils.parseaddr(str(msg["From"] or ""))[1].lower()
            out.append({"uid": uid, "from": sender, "msg": msg})
        return out
    finally:
        try:
            box.logout()
        except Exception:  # noqa: BLE001
            pass


def reply_mail(cfg: dict[str, str], item: dict, text: str) -> EmailMessage:
    mail = EmailMessage()
    mail["From"] = cfg["MAIL_FROM"]
    mail["To"] = cfg["MAIL_TO"]
    subject = item.get("subject") or "来自 JARVIS"
    mail["Subject"] = subject if subject.lower().startswith(("re:", "回复")) else "Re: " + subject
    mail["Date"] = formatdate(localtime=True)
    mail["Message-ID"] = make_msgid(domain=cfg["MAIL_FROM"].split("@")[-1])
    if item.get("message_id"):
        mail["In-Reply-To"] = item["message_id"]
        mail["References"] = " ".join(dict.fromkeys((str(item.get("references") or "") + " " + item["message_id"]).split()))
    mail["X-JARVIS-Channel"] = "email"
    mail.set_content(sign(text))
    return mail


def inbound(cfg: dict[str, str], state: dict, sender=smtp_send, call=sock_call) -> int:
    sir = cfg["MAIL_TO"].strip().lower()
    pending: dict[str, dict] = state.setdefault("pending", {})
    for item in fetch_new(cfg, state):
        state["last_uid"] = max(state.get("last_uid", 0), item["uid"])
        msg = item["msg"]
        # This is a From-header whitelist, not DKIM/SPF/DMARC authentication.
        # TLS authenticates the IMAP server, not the author of a delivered mail.
        headers = msg.get_all("From", [])
        addresses = email.utils.getaddresses([str(value) for value in headers])
        if (item["from"] != sir or len(headers) != 1 or len(addresses) != 1
                or addresses[0][1].strip().lower() != sir or not sir):
            write_state(state)
            continue  # Not the registered sender; never issue a review credential.
        text = strip_quoted(body_text(msg))
        subject = str(msg["Subject"] or "")
        if not text:
            write_state(state)
            log("inbound_empty", uid=item["uid"])
            continue
        # 生活记忆的确认卡回执：认得出 #q- 编号就写回，不再进聊天。
        # 编号既可能在正文里，也可能只在被 strip_quoted 去掉的原文里，两处都找。
        try:
            from digest_reply import inbox_id_from_text as _life_inbox_id, route as _life_route

            _life_reply = _life_route(DATA, text if _life_inbox_id(text) else body_text(msg),
                                      now=time.time())
        except Exception:  # noqa: BLE001 - 生活回执坏了不能把收信轮询弄死
            _life_reply = None
        if _life_reply:
            pending[str(item["uid"])] = {"subject": subject, "message_id": str(msg["Message-ID"] or ""),
                                         "references": str(msg["References"] or ""), "asked_at": time.time(),
                                         "reply": _life_reply}
            write_state(state)
            log("inbound_life_reply", uid=item["uid"])
            continue
        # A reply to a K3.1 card is not a chat prompt: answer exactly one card
        # and let the daemon's spine tick dispatch the follow-up run.
        try:
            from spine_mail_inbound import answer_from_email, card_id_from_subject

            spine_card = card_id_from_subject(subject)
        except Exception:  # noqa: BLE001 - bridge optional; fall back to chat
            spine_card = None
            answer_from_email = None
        if spine_card is not None and answer_from_email is not None:
            try:
                answer_from_email(DATA, spine_card, text, by=item["from"])
                reply = f"Sir，卡片 #{spine_card} 的回答已收到，接着处理。"
                log("inbound_spine_card", uid=item["uid"], card=spine_card)
            except Exception as exc:  # noqa: BLE001 - one bad card must not kill mail
                reply = f"Sir，卡片 #{spine_card} 没能接收这次回答（{type(exc).__name__}），可能已经答过或已过期。"
                log("inbound_spine_card_error", uid=item["uid"], card=spine_card, error=type(exc).__name__)
            pending[str(item["uid"])] = {
                "subject": subject,
                "message_id": str(msg["Message-ID"] or ""),
                "references": str(msg["References"] or ""),
                "asked_at": time.time(),
                "reply": reply,
            }
            write_state(state)
            continue
        # Classify exactly as the receiving socket does, including leading space.
        # Command mails (解除审查 / 放行 / 重做 / 取消) keep their raw first line and
        # get the single-use ingress credential; everything else is a chat prompt.
        try:
            from k1_approval_bridge import _CONFIRM_LINE as confirm_line
        except Exception:  # noqa: BLE001 - 桥坏了就都当聊天，别把收信轮询弄死
            confirm_line = None
        stripped = text.strip()
        is_command = (stripped.startswith("解除审查")
                      or (confirm_line is not None and confirm_line.fullmatch(stripped) is not None))
        prompt = text.strip() if is_command else f"（Sir 通过邮件发来，主题：{subject or '无'}）\n{text}"
        payload = {"type": "chat", "text": prompt, "channel": "email", "from": item["from"],
                   "message_id": str(msg["Message-ID"] or ""),
                   "references": str(msg["References"] or ""), "subject": subject}
        try:
            if is_command:
                from k1_approval_bridge import issue_review_mail_credential
                payload["review_mail_credential"] = issue_review_mail_credential(
                    payload, allowed_sender=sir,
                    uidvalidity=str(state.get("uidvalidity", "")), mail_uid=item["uid"])
            first = call(payload)
        except Exception as exc:  # noqa: BLE001 - socket timeout/refusal: nothing was queued
            # sock_call raises on a 40 s timeout or a refused connect. The
            # message never reached the inbox, so advancing the cursor here
            # silently ate Sir's mail (main() persists state after the step).
            # Rewind it and ask again next round, exactly like retry_later.
            state["last_uid"] = item["uid"] - 1
            write_state(state)
            log("inbound_retry_later", uid=item["uid"], error=type(exc).__name__)
            break
        if not first.get("reply") and not first.get("request_id"):
            # 守护进程暂时收不了（重启中等）：退回游标，下轮重新问，不丢信
            state["last_uid"] = item["uid"] - 1
            write_state(state)
            log("inbound_retry_later", uid=item["uid"], error=first.get("error"))
            break
        entry = {
            "subject": subject,
            "message_id": str(msg["Message-ID"] or ""),
            "references": str(msg["References"] or ""),
            "asked_at": time.time(),
            "request_id": first.get("request_id"),
            "reply": first.get("reply"),
        }
        if first.get("company_task_id"):
            # 守护进程把这一封信接成公司任务了：回执马上发，结果由 company_results 后送。
            entry["company_task_id"] = str(first["company_task_id"])
            log("inbound_company_admitted", uid=item["uid"], task_id=entry["company_task_id"])
        pending[str(item["uid"])] = entry
        write_state(state)  # 先落盘再等回答：重启后接着等，不会再问一遍
        log("inbound_asked", uid=item["uid"], immediate=bool(entry["reply"]))
    done = 0
    for uid, entry in list(pending.items()):
        if task_pending(entry):
            # Receipt and final result use separate durable effects. Neither
            # retries a send whose outcome is uncertain.
            task_receipt(cfg, entry, sender)
            pending.pop(uid)
            write_state(state)
            continue
        reply = entry.get("reply")
        if not reply and entry.get("request_id"):
            out = call({"type": "chat_result", "request_id": entry["request_id"]}, timeout=10)
            reply = out.get("reply")
            if not reply and (out.get("error") or time.time() - entry["asked_at"] > REPLY_WAIT_SECONDS):
                # 终态失败或等太久：不让 Sir 的信石沉大海，回一句请他重发
                log("inbound_chat_failed", uid=uid, error=out.get("error") or "timeout")
                reply = "Sir，这封信我这边没能答上（内部对话出错了），麻烦再发一次。"
        if not reply:
            continue
        entry["reply"] = reply
        try:
            sender(reply_mail(cfg, entry, reply), cfg)
        except Exception as exc:  # noqa: BLE001 - 下轮再发
            write_state(state)
            log("reply_send_failed", uid=uid, error=type(exc).__name__)
            continue
        pending.pop(uid)
        write_state(state)
        log("reply_sent", uid=uid)
        done += 1
    return done



def task_pending(entry):
    import task_workers
    path = Path(os.environ.get("JARVIS_TASK_LEDGER_DB", str(DATA / "task-ledger.db")))
    if not path.exists() or not entry.get("request_id"):
        return False
    ledger = task_workers.open_ledger(DATA)
    tid = ledger.task_for_msg(entry["request_id"])
    if not tid:
        return False
    task = ledger.get(tid)
    return task is not None and task.lane == "background" and task.origin_channel == "email"


def task_receipt(cfg, entry, sender):
    import task_workers as tw
    ledger = tw.open_ledger(DATA)
    task = ledger.get(ledger.task_for_msg(entry["request_id"]))
    key = tw.reserve_notice(ledger, task, "email_receipt", "accepted")
    if not key:
        return
    try:
        sender(reply_mail(cfg, entry, f"收到，Sir。我会在后台办：{task.title}。做完回这封邮件。"), cfg)
    except Exception as exc:
        ledger.event(task.task_id, task.revision, "delivery_unknown", {"effect_key": key, "error": type(exc).__name__})
        return
    tw.finish_effect(ledger, key, "committed")


def task_results(cfg, state, sender=smtp_send):
    """Single SMTP exit for task results; never retries an uncertain send."""
    import task_workers as tw
    if os.environ.get("JARVIS_TASK_REPLY", "off") != "on":
        return 0
    path = Path(os.environ.get("JARVIS_TASK_LEDGER_DB", str(DATA / "task-ledger.db")))
    if not path.exists():
        return 0
    ledger = tw.open_ledger(DATA)
    with ledger.connection() as db:
        ids = [r[0] for r in db.execute("SELECT task_id FROM tasks WHERE lane='background' AND origin_channel='email' AND result_json IS NOT NULL")]
    count = 0
    with ledger.connection() as db:
        deferred = [r[0] for r in db.execute("SELECT task_id FROM tasks WHERE lane='background' AND origin_channel='email' AND state='queued' AND error='budget_deferred'")]
    for tid in deferred:
        task = ledger.get(tid)
        key = tw.reserve_notice(ledger, task, "email_budget_notice", str(task.retry_after))
        if not key:
            continue
        item = json.loads(task.delivery_json)
        item["message_id"] = task.reply_ref or item.get("message_id", "")
        try:
            sender(reply_mail(cfg, item, tw.BUDGET_REPLY), cfg)
        except Exception as exc:
            ledger.event(tid, task.revision, "delivery_unknown", {"effect_key": key, "error": type(exc).__name__})
            continue
        tw.finish_effect(ledger, key, "committed")
        count += 1
    for tid in ids:
        task = ledger.get(tid)
        result = json.loads(task.result_json)
        # can_deliver is the single exit gate: it now refuses a result whose
        # review refused it and any task still paused in waiting_sir, so a
        # rejected result cannot be mailed behind Sir's back. Only his own 放行
        # (sir_released) opens it again, once, with the effect key as dedupe.
        if not ledger.can_deliver(tid, result["attempt_id"])[0]:
            continue
        item = json.loads(task.delivery_json)
        item["message_id"] = task.reply_ref or item.get("message_id", "")
        text = result["text"]
        attachments = []
        total = 0
        for file in result.get("files", []):
            # Budget includes MIME base64 overhead, so the SMTP message stays bounded.
            if total + file["size"] * 4 // 3 > 15 * 1024 * 1024:
                base = os.environ.get("JARVIS_TASK_WEB_URL", "").rstrip("/")
                text += "\n" + base + tw.file_url(tid, file["name"])
                continue
            blob, mime = tw.read_file(ledger, DATA, tid, file["name"])
            attachments.append((file, blob, mime))
            total += len(blob) * 4 // 3
        mail = reply_mail(cfg, item, text)
        for file, blob, mime in attachments:
            main, sub = mime.split("/", 1)
            mail.add_attachment(blob, maintype=main, subtype=sub, filename=Path(file["name"]).name)
        key = tw.reserve_effect(ledger, task, result["attempt_id"], "email_send")
        if key is None:
            continue
        mail.replace_header("Message-ID", f"<task-{key}@jarvis.local>")
        try:
            sender(mail, cfg)
        except Exception as exc:
            ledger.event(tid, task.revision, "delivery_unknown", {"effect_key": key, "error": type(exc).__name__})
            continue
        tw.finish_effect(ledger, key, "committed")
        ledger.event(tid, task.revision, "delivered", {"effect_key": key})
        count += 1
    return count


def company_results(cfg, state, sender=smtp_send):
    """公司任务的邮件出口：只发一次，不确定的发送绝不重放。

    公司模式 off 时一行都不碰账本（关掉开关不能还偷偷往外发信）。

    本进程的服务身份是 ``mail``（显式取自入口，不是默认值）：它不建任务、
    不 claim、不 fail_stale，但它在共用 company.db 上写的每条投递记录都带上
    自己的身份，出问题时能分清是谁写的。
    """
    if os.environ.get("JARVIS_TASK_REPLY", "off") != "on":
        return 0
    try:
        import company_ledger
        import company_runner
    except ImportError:
        return 0
    if not company_runner.enabled():
        return 0
    service = company_runner.SERVICE_MAIL
    if not company_ledger.db_path(DATA).exists():
        return 0
    ledger = company_ledger.CompanyLedger(root=DATA)
    count = 0
    for task in ledger.undelivered_email():
        target = ledger.email_target(task["id"]) or {}
        # 先占位再发送：SMTP 结果不确定时保留占位，宁可不重发也不发两遍。
        if not ledger.reserve_once(task["id"], "email_sent",
                                   {"channel": "email", "service": service}):
            continue
        item = {
            "subject": target.get("subject") or "来自 JARVIS",
            "message_id": target.get("message_id", ""),
            "references": target.get("references", ""),
        }
        try:
            sender(reply_mail(cfg, item, task["result_summary"]), cfg)
        except Exception as exc:  # noqa: BLE001 - 占位保留，下轮不重发
            ledger.decide("ceo", "email_delivery_unknown",
                          {"task_id": task["id"], "service": service,
                           "error": type(exc).__name__})
            continue
        ledger.decide("ceo", "email_delivered",
                      {"task_id": task["id"], "service": service})
        count += 1
    return count


def self_evaluate() -> dict[str, object]:
    """Report this email bridge's static wiring; never connects to SMTP/IMAP.

    Integration-registry admission/self-audit hook only, not runtime acceptance.
    """

    return {
        "module": "mail_bridge",
        "domain": "standalone outbound SMTP + inbound IMAP email bridge daemon",
        "daemon_socket": _site_path("/run/jarvis/jarvis.sock (inbound asks the daemon for replies)"),
        "known_limitations": [
            "No product module imports or spawns it; it is its own long-running process.",
            "Owns no mind category or KG node and no UI.",
            "Static wiring report only; real mail delivery is not exercised here.",
        ],
    }


def main() -> int:
    import mode_flags

    _errors = mode_flags.validate_all()
    if _errors:
        for _e in _errors:
            print(_e, file=sys.stderr)
        return 2

    cfg = load_config()
    once = "--once" in sys.argv
    while True:
        state = read_state()
        for step in (outbound, inbound, company_results, task_results):
            try:
                step(cfg, state)
            except Exception as exc:  # noqa: BLE001 - 一边坏了不拖另一边
                log(f"{step.__name__}_error", error=type(exc).__name__, detail=str(exc)[:200])
        write_state(state)
        if once:
            return 0
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    raise SystemExit(main())
