"""Sir 回日报邮件的回执归口 + 生活卡过期（life-memory E 包）。

不联网：``life_memory``（D 包）用 sys.modules 打桩，SMTP 用假 sender，daemon 用假 call。
"""

from __future__ import annotations

import sys
import types
from datetime import datetime
from email.message import EmailMessage

import pytest

import decision_inbox as di
import digest_reply
import mail_bridge as mail
import mode_flags
import session_lifecycle
import session_registry as sr
from reminder_engine import CST

NOW = datetime(2026, 11, 23, 20, 30, tzinfo=CST).timestamp()
LIFE_REF = "life:location:2026-11-23"


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
    monkeypatch.setenv("JARVIS_SESSION_ARCHIVE_MODE", "on")
    monkeypatch.setitem(mode_flags.REGISTERED, "JARVIS_LIFE_MEMORY_MODE", (mode_flags.MODES, "on"))
    monkeypatch.setenv("JARVIS_LIFE_MEMORY_MODE", "on")
    return base


def _stub_apply_reply(monkeypatch, result=None):
    """打桩 life_memory.apply_reply，记录收到的参数。"""
    module = types.ModuleType("life_memory")
    seen: list[tuple] = []

    def apply_reply(root, inbox_id, text, *, now, judge=None):
        seen.append((root, inbox_id, text, now))
        return dict(result if result is not None else {"ok": True, "confirmed": 1, "corrected": 1,
                                                       "ignored": 0})

    module.apply_reply = apply_reply
    module.seen = seen
    monkeypatch.setitem(sys.modules, "life_memory", module)
    return module


def _life_card(root, *, due_at: float = NOW + 172800):
    return di.open_item(root, source_kind="item_confirm", source_ref=LIFE_REF,
                        title="2026-11-23 定位分析确认", question="我对 11月23日 的判断：\n1. 在商场",
                        urgency="low", due_at=due_at, already_gated=True)


def test_inbox_id_from_text():
    assert digest_reply.inbox_id_from_text("1 对 2 不对 #q-0123456789ab") == "q-0123456789ab"
    assert digest_reply.inbox_id_from_text("先说点别的 #q-0123456789ab 再说") == "q-0123456789ab"
    assert digest_reply.inbox_id_from_text("我没带编号") is None
    assert digest_reply.inbox_id_from_text("") is None


def test_route_writes_back_life_card(root, monkeypatch):
    stub = _stub_apply_reply(monkeypatch)
    inbox_id = _life_card(root)
    body = f"1 对 2 不对，我在公司加班 #{inbox_id}"

    reply = digest_reply.route(root, body, now=NOW)

    assert reply == "Sir，11-23 的定位判断已更新：1 条确认，1 条改正。"
    assert stub.seen == [(root, inbox_id, body, NOW)]


def test_route_ignores_other_sources(root, monkeypatch):
    _stub_apply_reply(monkeypatch)
    inbox_id = di.open_item(root, source_kind="approval", source_ref="a1", title="批一下", question="可以吗")
    assert digest_reply.route(root, f"对 #{inbox_id}", now=NOW) is None


def test_route_without_id_is_left_to_chat(root, monkeypatch):
    stub = _stub_apply_reply(monkeypatch)
    _life_card(root)
    assert digest_reply.route(root, "我在公司加班", now=NOW) is None
    assert stub.seen == []


def test_route_unparsed_reply_returns_none(root, monkeypatch):
    """D 说没看懂（ok=False）：卡片保持 open，信继续走原路，不能当已答复。"""
    _stub_apply_reply(monkeypatch, result={"ok": False})
    inbox_id = _life_card(root)
    assert digest_reply.route(root, f"嗯 #{inbox_id}", now=NOW) is None


def test_mail_inbound_life_reply_does_not_enter_chat(root, monkeypatch):
    _stub_apply_reply(monkeypatch)
    inbox_id = _life_card(root)
    monkeypatch.setattr(mail, "DATA", root)
    monkeypatch.setattr(mail, "STATE", root / "mail-state.json")
    message = EmailMessage()
    message["From"] = "sir@example"
    message["Message-ID"] = "<life-reply@example>"
    message["References"] = "<digest@example>"
    message["Subject"] = "JARVIS 日报 2026-11-23"
    message.set_content(f"1 对 2 不对 #{inbox_id}\n\n> 待确认 #{inbox_id}：2026-11-23 定位分析确认")
    monkeypatch.setattr(mail, "fetch_new", lambda *_: [{"uid": 7, "from": "sir@example", "msg": message}])

    def chat(payload, **_):
        pytest.fail(f"life reply must not reach chat: {payload}")

    sent: list = []
    state: dict = {}
    cfg = {"MAIL_FROM": "jarvis@example", "MAIL_TO": "sir@example"}
    mail.inbound(cfg, state, sender=lambda m, _: sent.append(m), call=chat)

    assert len(sent) == 1
    assert "定位判断已更新" in sent[0].get_content()
    assert sent[0]["In-Reply-To"] == "<life-reply@example>"
    assert state["pending"] == {}


def test_mail_inbound_plain_mail_still_goes_to_chat(root, monkeypatch):
    """负控对照：没有编号的信照旧进聊天（钩子不能顺手吞掉普通信）。"""
    _stub_apply_reply(monkeypatch)
    _life_card(root)
    monkeypatch.setattr(mail, "DATA", root)
    monkeypatch.setattr(mail, "STATE", root / "mail-state.json")
    message = EmailMessage()
    message["From"] = "sir@example"
    message["Message-ID"] = "<plain@example>"
    message["Subject"] = "画图"
    message.set_content("帮我画张图")
    monkeypatch.setattr(mail, "fetch_new", lambda *_: [{"uid": 8, "from": "sir@example", "msg": message}])

    seen: list = []

    def chat(payload, **kwargs):
        seen.append(payload)
        return {"request_id": "req-1", "reply": None}

    state: dict = {}
    cfg = {"MAIL_FROM": "jarvis@example", "MAIL_TO": "sir@example"}
    mail.inbound(cfg, state, sender=lambda *_: pytest.fail("no mail expected"), call=chat)
    assert seen and seen[0]["type"] == "chat"


def test_expire_overdue_only_touches_life_cards(root):
    overdue_life = _life_card(root, due_at=NOW - 10)
    future_life = di.open_item(root, source_kind="item_confirm", source_ref="life:health:2026-11-24",
                               title="健康", question="q", urgency="low", due_at=NOW + 1000,
                               already_gated=True)
    overdue_other = di.open_item(root, source_kind="approval", source_ref="a9", title="批", question="q",
                                 due_at=NOW - 10)

    assert di.expire_overdue(root, NOW, source_ref_prefix="life:") == 1
    states = {row["inbox_id"]: row["state"] for row in sr.open_registry(root).read("SELECT * FROM inbox")}
    assert states[overdue_life] == "expired"
    assert states[future_life] == "open"
    assert states[overdue_other] == "open"   # 别的来源这一轮不碰

    assert di.expire_overdue(root, NOW) == 1  # 不带前缀时才清算其余来源
    assert di.expire_overdue(root, NOW) == 0  # 幂等


def test_upkeep_tick_expires_overdue_life_card(root):
    """挂到 session_lifecycle.Upkeep.tick 的那一路真的会过期生活卡。"""
    inbox_id = _life_card(root)
    session_lifecycle.Upkeep(root, clock=lambda: NOW - 10).tick()
    assert sr.open_registry(root).read("SELECT state FROM inbox WHERE inbox_id=?", (inbox_id,))[0]["state"] == "open"
    session_lifecycle.Upkeep(root, clock=lambda: NOW + 3 * 86400).tick()
    assert sr.open_registry(root).read("SELECT state FROM inbox WHERE inbox_id=?", (inbox_id,))[0]["state"] == "expired"
