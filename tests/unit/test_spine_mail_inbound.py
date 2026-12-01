"""Inbound email with a card subject answers exactly that card."""

from __future__ import annotations

from email.message import EmailMessage
from pathlib import Path

import mail_bridge as mail
from spine_cards import CardService
from spine_mail_inbound import answer_from_email, card_id_from_subject

from jarvis.spine import Rule, RuleSet, Store, decide

NOW = "2026-11-14T16:00:00+08:00"


def make_card(root: Path) -> int:
    path = root / "state" / "spine" / "spine.db"
    path.parent.mkdir(parents=True)
    store = Store(path)
    rule = Rule(
        name="watch",
        when_source="github",
        when_types=("repo.updated",),
        backend="task",
        to="worker",
        cwd="/tmp",
        access="read",
        prompt="do",
    )
    facts, value = decide(
        store.view,
        {"type": "event", "event": {"source": "github", "key": "k", "type": "repo.updated"}},
        NOW,
        RuleSet(version=1, rules=(rule,)),
    )
    store.commit(lambda _view: facts, at=NOW)
    card = CardService(store).open_for_run(
        int(value["runs"][0]),
        {"title": "选方向", "text": "A 还是 B？", "options": ["A", "B"]},
        now=NOW,
    )
    store.close()
    return int(card["id"])


def test_direct_answer(tmp_path: Path) -> None:
    card_id = make_card(tmp_path)
    value = answer_from_email(tmp_path, card_id, "A", by="sir@example")
    assert value["runs"]
    assert card_id_from_subject(f"[JARVIS 卡片 #{card_id}] 选方向") == card_id


def test_mail_inbound_answers_card_not_chat(tmp_path: Path, monkeypatch) -> None:
    card_id = make_card(tmp_path)
    monkeypatch.setattr(mail, "DATA", tmp_path)
    monkeypatch.setattr(mail, "STATE", tmp_path / "mail-state.json")
    message = EmailMessage()
    message["From"] = "sir@example"
    message["Message-ID"] = "<card-reply@example>"
    message["Subject"] = f"[JARVIS 卡片 #{card_id}] 选方向"
    message.set_content("A")
    monkeypatch.setattr(
        mail, "fetch_new", lambda *_: [{"uid": 1, "from": "sir@example", "msg": message}]
    )
    sent = []

    def call(_payload, **_kwargs):
        raise AssertionError("card reply must not become a chat prompt")

    cfg = {"MAIL_FROM": "jarvis@example", "MAIL_TO": "sir@example"}
    reply_count = mail.inbound(cfg, {}, sender=lambda msg, _cfg: sent.append(msg), call=call)
    assert reply_count == 1
    assert len(sent) == 1
    assert "卡片" in sent[0].get_content()
