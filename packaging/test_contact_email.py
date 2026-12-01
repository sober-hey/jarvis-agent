"""Sir 令（2026-10-28）：通信窗口改为邮件。"""
import email
import os
import sys
import tempfile
import unittest
from email import policy
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mail_bridge  # noqa: E402
import outreach  # noqa: E402


class ChannelTest(unittest.TestCase):
    def test_email_primary_routes_every_urgency_to_email(self):
        with mock.patch.dict(os.environ, {"JARVIS_CONTACT_CHANNEL": "email"}):
            state = outreach.SirState(imessage_available=True)
        for urgency in ("low", "normal", "high", "emergency"):
            self.assertEqual(outreach.select_channel(urgency, state), "email", urgency)

    def test_without_env_behaviour_unchanged(self):
        env = {k: v for k, v in os.environ.items() if k != "JARVIS_CONTACT_CHANNEL"}
        with mock.patch.dict(os.environ, env, clear=True):
            state = outreach.SirState(imessage_available=True)
        self.assertEqual(outreach.select_channel("high", state), "imessage")
        self.assertEqual(outreach.select_channel("normal", state), "web")

    def test_voice_still_wins_when_audible(self):
        with mock.patch.dict(os.environ, {"JARVIS_CONTACT_CHANNEL": "email"}):
            state = outreach.SirState(voice_available=True)
        self.assertEqual(outreach.select_channel("emergency", state), "voice")

    def test_dispatch_treats_email_as_reachable(self):
        src = (Path(__file__).with_name("daemon_wiring.py")).read_text()
        self.assertIn("route_state.email_primary", src)


class BridgeTest(unittest.TestCase):
    CFG = {"SMTP_HOST": "smtp.x", "SMTP_PORT": "465", "SMTP_USER": "j@x", "SMTP_PASS": "p",
           "MAIL_FROM": "j@x", "MAIL_TO": "sir@y", "IMAP_HOST": "imap.x", "IMAP_PORT": "993"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.patches = [mock.patch.object(mail_bridge, "DATA", root),
                        mock.patch.object(mail_bridge, "STATE", root / "mail-bridge/state.json")]
        for p in self.patches:
            p.start()
        self.outbox = root / "outbox"
        self.outbox.mkdir()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def draft(self, name, body, mid):
        m = email.message.EmailMessage(policy=policy.SMTP)
        m["From"], m["To"], m["Subject"] = "jarvis@example.invalid", "sir@example.invalid", "internal reason"
        m["Message-ID"] = mid
        m.set_content(body)
        (self.outbox / name).write_bytes(m.as_bytes())

    def test_outbox_sent_once_with_real_addresses(self):
        self.draft("a.eml", "Sir，磁盘的事解决了。后面还有。", "<a@jarvis.invalid>")
        sent = []
        state = {}
        mail_bridge.outbound(self.CFG, state, sender=lambda m, c: sent.append(m))
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["To"], "sir@y")
        self.assertEqual(sent[0]["Subject"], "磁盘的事解决了")
        self.assertTrue(sent[0].get_content().rstrip().endswith("JARVIS"))
        # 同一封被重新写回 outbox（重试路径），绝不重发
        self.draft("a.eml", "Sir，磁盘的事解决了。后面还有。", "<a@jarvis.invalid>")
        mail_bridge.outbound(self.CFG, state, sender=lambda m, c: sent.append(m))
        self.assertEqual(len(sent), 1)
        self.assertTrue((self.outbox / "sent/a.eml").exists())

    def test_failed_send_stays_for_retry(self):
        self.draft("b.eml", "Sir，测试。", "<b@jarvis.invalid>")

        def boom(m, c):
            raise OSError("down")
        state = {}
        mail_bridge.outbound(self.CFG, state, sender=boom)
        self.assertTrue((self.outbox / "b.eml").exists())
        self.assertEqual(state["send_attempts"]["b.eml"], 1)

    def test_strip_quoted(self):
        text = "好的，就这么办。\n\n------------------ 原始邮件 ------------------\n发件人: JARVIS\n旧内容"
        self.assertEqual(mail_bridge.strip_quoted(text), "好的，就这么办。")
        self.assertEqual(mail_bridge.strip_quoted("行\n> 引用"), "行")

    def test_inbound_asks_once_and_replies(self):
        msg = email.message.EmailMessage(policy=policy.default)
        msg["From"], msg["Subject"], msg["Message-ID"] = "Sir <sir@y>", "问一下", "<q1@y>"
        msg.set_content("今天怎么样？\n> 旧的")
        other = email.message.EmailMessage(policy=policy.default)
        other["From"] = "no-reply@apple.com"
        other.set_content("通知")
        state = {"uidvalidity": "1", "last_uid": 10}
        calls, sent = [], []

        def call(payload, timeout=40):
            calls.append(payload)
            if payload["type"] == "chat":
                return {"error": "reply_timeout", "request_id": "socket:1"}
            return {"reply": "Sir，挺好。", "request_id": "socket:1"}

        items = [{"uid": 11, "from": "sir@y", "msg": msg}, {"uid": 12, "from": "no-reply@apple.com", "msg": other}]
        with mock.patch.object(mail_bridge, "fetch_new", lambda c, s: items):
            mail_bridge.inbound(self.CFG, state, sender=lambda m, c: sent.append(m), call=call)
        chats = [c for c in calls if c["type"] == "chat"]
        self.assertEqual(len(chats), 1)
        self.assertIn("今天怎么样？", chats[0]["text"])
        self.assertNotIn("旧的", chats[0]["text"])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["In-Reply-To"], "<q1@y>")
        self.assertEqual(sent[0]["Subject"], "Re: 问一下")
        self.assertEqual(state["last_uid"], 12)
        self.assertEqual(state["pending"], {})
        # 再跑一轮：没有新信，不再提问也不再发
        with mock.patch.object(mail_bridge, "fetch_new", lambda c, s: []):
            mail_bridge.inbound(self.CFG, state, sender=lambda m, c: sent.append(m), call=call)
        self.assertEqual(len(sent), 1)

    def test_daemon_unavailable_rewinds_cursor(self):
        msg = email.message.EmailMessage(policy=policy.default)
        msg["From"] = "sir@y"
        msg.set_content("在吗")
        state = {"uidvalidity": "1", "last_uid": 10}
        with mock.patch.object(mail_bridge, "fetch_new", lambda c, s: [{"uid": 11, "from": "sir@y", "msg": msg}]):
            mail_bridge.inbound(self.CFG, state, sender=lambda m, c: None,
                                call=lambda p, timeout=40: {"error": "chat_unavailable"})
        self.assertEqual(state["last_uid"], 10)
        self.assertEqual(state.get("pending"), {})

    def test_socket_exception_rewinds_cursor_instead_of_eating_the_mail(self):
        """sock_call raises on a 40 s timeout / refused connect: not "delivered"."""
        msg = email.message.EmailMessage(policy=policy.default)
        msg["From"] = "sir@y"
        msg["Message-ID"] = "<q2@y>"
        msg.set_content("在吗")
        state = {"uidvalidity": "1", "last_uid": 10}

        def call(payload, timeout=40):
            raise TimeoutError("timed out")

        with mock.patch.object(mail_bridge, "fetch_new", lambda c, s: [{"uid": 11, "from": "sir@y", "msg": msg}]):
            mail_bridge.inbound(self.CFG, state, sender=lambda m, c: None, call=call)
        # The cursor must not move: main() persists state after the step, so an
        # advanced uid here silently skipped this mail forever.
        self.assertEqual(state["last_uid"], 10)
        self.assertEqual(state.get("pending"), {})


if __name__ == "__main__":
    unittest.main()
