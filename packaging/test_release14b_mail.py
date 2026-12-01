"""Release-14b mail routing stays chat unless a whole command line matches."""
from email.message import EmailMessage
from pathlib import Path

import k1_approval_bridge as bridge
import mail_bridge as mail

SIR = "sir@example.invalid"
CFG = {"MAIL_FROM": "jarvis@example.invalid", "MAIL_TO": SIR}


def _message(text: str, *, uid: int) -> EmailMessage:
    message = EmailMessage()
    message["From"] = SIR
    message["Message-ID"] = f"<release14b-{uid}@example.invalid>"
    message["Subject"] = "Sir mail"
    message.set_content(text)
    return message


def _route(monkeypatch, tmp_path: Path, text: str, *, uid: int):
    calls = []
    monkeypatch.setattr(mail, "STATE", tmp_path / "mail-state.json")
    monkeypatch.setattr(mail, "fetch_new", lambda *_: [
        {"uid": uid, "from": SIR, "msg": _message(text, uid=uid)}
    ])
    monkeypatch.setattr(mail, "task_pending", lambda _: False)
    monkeypatch.setattr(bridge, "issue_review_mail_credential",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(
                            AssertionError("ordinary mail must not receive a credential")))
    mail.inbound(
        CFG,
        {"uidvalidity": "1"},
        sender=lambda *_: None,
        call=lambda payload: calls.append(payload) or {"reply": "chat reply", "request_id": "chat:1"},
    )
    assert len(calls) == 1
    return calls[0]


def test_confirm_prefixes_that_are_not_exact_commands_stay_ordinary_chat(monkeypatch, tmp_path):
    for uid, text in enumerate((
        "取消明天的会",
        "重做一下那个表",
        "放行吧",
        "取消 t-abc",
        "放行 apr-xyz",
    ), start=1):
        payload = _route(monkeypatch, tmp_path, text, uid=uid)
        assert payload["text"] == f"（Sir 通过邮件发来，主题：Sir mail）\n{text}"
        assert "review_mail_credential" not in payload


def test_exact_confirmation_line_still_gets_the_mail_credential(monkeypatch, tmp_path):
    calls = []
    credential = {"purpose": "test"}
    text = "取消 t-0123456789ab"
    monkeypatch.setattr(mail, "STATE", tmp_path / "mail-state.json")
    monkeypatch.setattr(mail, "fetch_new", lambda *_: [
        {"uid": 9, "from": SIR, "msg": _message(text, uid=9)}
    ])
    monkeypatch.setattr(mail, "task_pending", lambda _: False)
    monkeypatch.setattr(bridge, "issue_review_mail_credential",
                        lambda *args, **kwargs: credential)
    mail.inbound(
        CFG,
        {"uidvalidity": "1"},
        sender=lambda *_: None,
        call=lambda payload: calls.append(payload) or {"reply": "received"},
    )
    assert calls[0]["text"] == text
    assert calls[0]["review_mail_credential"] == credential
