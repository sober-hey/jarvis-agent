"""Task mail exit tests, entirely in-memory/fake SMTP; no config/key reads."""
import json
from email.message import EmailMessage
from types import SimpleNamespace

import pytest
import mail_bridge as mail
import task_workers as tw
from test_task_workers import env, pool, PNG


def test_inbound_preserves_thread_and_sends_receipt_once(env, monkeypatch):
    root, ledger = env
    monkeypatch.setattr(mail, 'DATA', root)
    monkeypatch.setattr(mail, 'STATE', root/'mail-state.json')
    message = EmailMessage()
    message['From'] = 'sir@example'
    message['Message-ID'] = '<incoming@example>'
    message['References'] = '<parent@example>'
    message['Subject'] = '画图'
    message.set_content('帮我画张图')
    monkeypatch.setattr(mail, 'fetch_new', lambda *_: [{'uid': 1, 'from': 'sir@example', 'msg': message}])
    def call(payload, **_):
        assert payload['message_id'] == '<incoming@example>'
        assert payload['references'] == '<parent@example>'
        tw.submit(ledger, 'socket:mail', payload['text'], 'email', payload)
        return {'request_id': 'socket:mail', 'reply': 'queued'}
    sent = []
    cfg = {'MAIL_FROM': 'jarvis@example', 'MAIL_TO': 'sir@example'}
    state = {}
    mail.inbound(cfg, state, sender=lambda m, _: sent.append(m), call=call)
    assert len(sent) == 1
    assert sent[0]['In-Reply-To'] == '<incoming@example>'
    assert state['pending'] == {}
    mail.task_receipt(cfg, {'request_id': 'socket:mail', 'message_id': '<incoming@example>'}, lambda *_: pytest.fail('duplicate receipt'))


def test_large_attachment_absolute_link_and_unknown_failure(env, monkeypatch):
    root, ledger = env
    monkeypatch.setattr(mail, 'DATA', root)
    monkeypatch.setenv('JARVIS_TASK_WEB_URL', 'https://jarvis.example/chat')
    tid = tw.submit(ledger, 'large', 'make video', 'email', {'message_id': '<orig@example>'})
    def execute(task, prompt, directory, decision):
        (directory/'large.mp4').write_bytes(b'x' * (16 * 1024 * 1024))
        return {'text': '视频完成'}
    p = pool(env, execute); p.pump(); p.children[tid].join(10)
    sent = []
    def uncertain(message, _):
        sent.append(message)
        raise TimeoutError('SMTP may have accepted')
    cfg = {'MAIL_FROM': 'jarvis@example', 'MAIL_TO': 'sir@example'}
    assert mail.task_results(cfg, {}, sender=uncertain) == 0
    assert len(sent) == 1
    assert not list(sent[0].iter_attachments())
    assert 'https://jarvis.example/chat/api/tasks/' in sent[0].get_content()
    assert mail.task_results(cfg, {}, sender=lambda *_: pytest.fail('unknown resent')) == 0


def test_email_budget_notice_once(env, monkeypatch):
    root, ledger = env
    monkeypatch.setattr(mail, 'DATA', root)
    tid = tw.submit(ledger, 'budget-mail', 'write', 'email', {'message_id': '<budget@example>'})
    with ledger.transaction() as db:
        db.execute("UPDATE tasks SET error='budget_deferred',retry_after=9999999999 WHERE task_id=?", (tid,))
    sent = []
    cfg = {'MAIL_FROM': 'jarvis@example', 'MAIL_TO': 'sir@example'}
    assert mail.task_results(cfg, {}, sender=lambda m, _: sent.append(m)) == 1
    assert tw.BUDGET_REPLY in sent[0].get_content()
    assert sent[0]['In-Reply-To'] == '<budget@example>'
    assert mail.task_results(cfg, {}, sender=lambda *_: pytest.fail('duplicate notice')) == 0


def test_rejected_result_is_not_mailed_until_sir_releases(env, monkeypatch):
    """A refused review must not mail its result; only Sir's 放行 opens the gate."""
    root, ledger = env
    monkeypatch.setattr(mail, 'DATA', root)
    monkeypatch.setenv('JARVIS_REDTEAM_MODE', 'on')

    def execute(task, *_):
        return {'text': 'REJECTED RESULT'}

    def check(**_):
        return {'report': {'verdict': 'deny', 'severity': 'medium', 'findings': []}}

    p = pool(env, execute, redteam=SimpleNamespace(mode='on', check=check))
    tid = tw.submit(ledger, 'rejected-mail', 'write the thing', 'email',
                    {'message_id': '<rejected@example>'})
    p.pump()
    p.children[tid].join(10)
    task = ledger.get(tid)
    assert task.state == 'waiting_sir' and task.error == 'redteam_rejected'
    assert task.result_json is not None  # durable, but not deliverable
    attempt = json.loads(task.result_json)['attempt_id']
    assert ledger.can_deliver(tid, attempt) == (False, 'review_rejected')
    cfg = {'MAIL_FROM': 'jarvis@example', 'MAIL_TO': 'sir@example'}
    sent = []
    assert mail.task_results(cfg, {}, sender=lambda m, _: sent.append(m)) == 0
    assert sent == []
    # Sir says 放行 through the real one-line entry: the pause closes and the
    # durable result goes out exactly once.
    released = tw.sir_confirm_task('release', tid, root=root, ledger=ledger)
    assert released['task']['state'] == 'done'
    assert '已放行' in released['reply']
    assert ledger.can_deliver(tid, attempt) == (True, 'ok')
    assert mail.task_results(cfg, {}, sender=lambda m, _: sent.append(m)) == 1
    assert 'REJECTED RESULT' in sent[0].get_content()
    assert sent[0]['In-Reply-To'] == '<rejected@example>'
    assert mail.task_results(cfg, {}, sender=lambda *_: pytest.fail('resent after release')) == 0


def test_paused_result_is_not_mailed_while_waiting_sir(env, monkeypatch):
    """An unconfirmed pause is not a licence: uncertain delivery waits for Sir."""
    root, ledger = env
    monkeypatch.setattr(mail, 'DATA', root)
    tid = tw.submit(ledger, 'paused-mail', 'write', 'email', {'message_id': '<paused@example>'})
    ledger.start_attempt(tid, 'paused-attempt')
    ledger.finish_attempt('paused-attempt', 'completed', text='PAUSED RESULT')
    result = {'text': 'PAUSED RESULT', 'files': [], 'attempt_id': 'paused-attempt', 'revision': 1}
    with ledger.transaction() as db:
        db.execute('UPDATE tasks SET result_json=?,error=? WHERE task_id=?',
                   (json.dumps(result), 'review_delivery_uncertain', tid))
    ledger.transition(tid, 'waiting_sir', 'review_delivery_uncertain')
    assert ledger.can_deliver(tid, 'paused-attempt') == (False, 'waiting_sir')
    assert mail.task_results({'MAIL_FROM': 'jarvis@example', 'MAIL_TO': 'sir@example'}, {},
                             sender=lambda *_: pytest.fail('paused result mailed')) == 0

# --------------------------------------------------------------------------- #
# 发信并轨（dedup：邮件只保留一处 SMTP 实现）
# --------------------------------------------------------------------------- #

def test_smtp_send_delegates_to_smtp_notify_without_extra_retry(monkeypatch):
    """mail_bridge 不再自己建 SMTP 连接；且 attempts=1（outbox 自己管重试，避免重复投递）。"""
    import smtp_notify

    calls = []
    monkeypatch.setattr(smtp_notify, "send", lambda mail, cfg, attempts=2: calls.append((mail, cfg, attempts)))

    message = EmailMessage()
    message["From"] = "a@example"
    message["To"] = "b@example"
    message["Subject"] = "s"
    cfg = {"SMTP_HOST": "h", "SMTP_PORT": "465", "SMTP_USER": "u", "SMTP_PASS": "p"}
    mail.smtp_send(message, cfg)

    assert len(calls) == 1
    assert calls[0][2] == 1  # 只发一次
    assert calls[0][1] == cfg


def test_smtp_send_turns_systemexit_into_exception(monkeypatch):
    """smtp_notify 用 SystemExit 表示最终失败；不转换会让 outbound 的 except Exception 漏掉、
    整条 mail-bridge 进程退出（失败也不记账）。"""
    import smtp_notify

    def boom(mail, cfg, attempts=2):
        raise SystemExit("SMTP 发送失败：TimeoutError")

    monkeypatch.setattr(smtp_notify, "send", boom)
    message = EmailMessage()
    with pytest.raises(RuntimeError):
        mail.smtp_send(message, {"SMTP_HOST": "h", "SMTP_PORT": "465", "SMTP_USER": "u", "SMTP_PASS": "p"})


def test_outbound_counts_unified_sender_failure(tmp_path, monkeypatch):
    """端到端：outbox 发信失败要记账并留在队列里，进程不倒（走并轨后的 smtp_send）。"""
    import smtp_notify

    monkeypatch.setattr(mail, "DATA", tmp_path)
    monkeypatch.setattr(mail, "STATE", tmp_path / "mail-state.json")
    outbox = tmp_path / "outbox"
    outbox.mkdir(parents=True)
    (outbox / "draft.eml").write_bytes(_draft_bytes("你好，帮我看看这个"))

    def boom(mail_obj, cfg, attempts=2):
        raise SystemExit("SMTP 发送失败：TimeoutError")

    monkeypatch.setattr(smtp_notify, "send", boom)
    state: dict = {}
    cfg = {"SMTP_HOST": "h", "SMTP_PORT": "465", "SMTP_USER": "u", "SMTP_PASS": "p",
           "MAIL_FROM": "jarvis@example", "MAIL_TO": "sir@example"}

    assert mail.outbound(cfg, state) == 0
    assert state["send_attempts"]["draft.eml"] == 1        # 失败被记账
    assert (outbox / "draft.eml").exists()                  # 还在队列里，等下轮重试
    assert state.get("sent_message_ids") in (None, [])


def _draft_bytes(text: str) -> bytes:
    draft = EmailMessage()
    draft["From"] = "jarvis@example"
    draft["To"] = "sir@example"
    draft["Message-ID"] = "<draft@example>"
    draft["Subject"] = "草稿"
    draft.set_content(text)
    return draft.as_bytes()

def test_outbound_shadow_happy_path_uses_unified_sender(tmp_path, monkeypatch):
    """影子测试：用真实 outbound 走完整发信路径（只把最底层 smtp_notify.send 换成记录器），
    确认「一封草稿 = 一次发信 = 一条 sent 记录 = 文件移到 sent/」。"""
    import smtp_notify

    monkeypatch.setattr(mail, "DATA", tmp_path)
    monkeypatch.setattr(mail, "STATE", tmp_path / "mail-state.json")
    outbox = tmp_path / "outbox"
    outbox.mkdir(parents=True)
    (outbox / "hello.eml").write_bytes(_draft_bytes("影子测试正文"))

    sent = []

    def capture(mail_obj, cfg, attempts=2):
        sent.append((str(mail_obj["Subject"]), str(mail_obj["Message-ID"]), attempts))

    monkeypatch.setattr(smtp_notify, "send", capture)
    state: dict = {}
    cfg = {"SMTP_HOST": "h", "SMTP_PORT": "465", "SMTP_USER": "u", "SMTP_PASS": "p",
           "MAIL_FROM": "jarvis@example", "MAIL_TO": "sir@example"}

    assert mail.outbound(cfg, state) == 1
    assert len(sent) == 1 and sent[0][2] == 1          # 恰好一次，且不叠加重试
    assert (outbox / "sent" / "hello.eml").exists()     # 移到 sent/
    assert state["sent_message_ids"] == ["<draft@example>"]

