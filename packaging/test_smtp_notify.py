"""Offline behavior of the outbound SMTP notifier (no network, no real mail)."""

from __future__ import annotations

import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import smtp_notify

CONFIG_TEXT = "\n".join(
    (
        "SMTP_HOST=smtp.example.invalid",
        "SMTP_PORT=465",
        "SMTP_USER=jarvis",
        "SMTP_PASS=not-a-real-secret",
        "MAIL_FROM=jarvis@example.invalid",
        "MAIL_TO=sir@example.invalid",
    )
) + "\n"


class FakeSmtp:
    """Minimal stand-in for smtplib.SMTP_SSL; records what the sender did."""

    instances: list[FakeSmtp] = []

    def __init__(self, host, port, context=None, timeout=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.login_args: tuple[str, str] | None = None
        self.messages: list = []
        self.closed = False
        FakeSmtp.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.closed = True
        return False

    def login(self, user, password):
        self.login_args = (user, password)

    def send_message(self, mail):
        self.messages.append(mail)


class FailingSmtp(FakeSmtp):
    """SMTP_SSL that always refuses: the notifier must surface the failure."""

    attempts = 0

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        FailingSmtp.attempts += 1

    def login(self, user, password):
        raise OSError("connection refused")


class SmtpNotifyTest(unittest.TestCase):
    def setUp(self) -> None:
        FakeSmtp.instances = []
        FailingSmtp.attempts = 0

    def config_file(self, text: str = CONFIG_TEXT, mode: int = 0o600) -> Path:
        directory = Path(tempfile.mkdtemp(prefix="smtp-notify-"))
        self.addCleanup(shutil.rmtree, directory, True)
        path = directory / "smtp.env"
        path.write_text(text, encoding="utf-8")
        path.chmod(mode)
        return path

    def test_load_config_reads_the_documented_keys(self) -> None:
        path = self.config_file()
        cfg = smtp_notify.load_config(path)
        self.assertEqual(cfg["SMTP_HOST"], "smtp.example.invalid")
        self.assertEqual(cfg["SMTP_PORT"], "465")
        self.assertEqual(cfg["MAIL_TO"], "sir@example.invalid")
        # The file is expected to be private; the loader must not relax that.
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_load_config_ignores_comments_and_blank_lines(self) -> None:
        path = self.config_file("# comment\n\n" + CONFIG_TEXT)
        self.assertEqual(smtp_notify.load_config(path)["SMTP_USER"], "jarvis")

    def test_load_config_refuses_a_missing_file(self) -> None:
        missing = Path(tempfile.mkdtemp(prefix="smtp-notify-")) / "absent.env"
        with self.assertRaises(SystemExit) as caught:
            smtp_notify.load_config(missing)
        self.assertIn("缺少 SMTP 配置", str(caught.exception))

    def test_load_config_names_the_missing_key(self) -> None:
        path = self.config_file(CONFIG_TEXT.replace("MAIL_TO=sir@example.invalid\n", ""))
        with self.assertRaises(SystemExit) as caught:
            smtp_notify.load_config(path)
        self.assertIn("MAIL_TO", str(caught.exception))

    def test_build_sets_headers_and_body(self) -> None:
        cfg = smtp_notify.load_config(self.config_file())
        mail = smtp_notify.build("hello sir", "subject line", cfg)
        self.assertEqual(mail["From"], "jarvis@example.invalid")
        self.assertEqual(mail["To"], "sir@example.invalid")
        self.assertEqual(mail["Subject"], "subject line")
        self.assertEqual(mail["X-JARVIS-Channel"], "email")
        self.assertIn("hello sir", mail.get_content())

    def test_send_logs_in_then_sends_once(self) -> None:
        cfg = smtp_notify.load_config(self.config_file())
        mail = smtp_notify.build("hello", "s", cfg)
        with patch.object(smtp_notify.smtplib, "SMTP_SSL", FakeSmtp):
            smtp_notify.send(mail, cfg)
        self.assertEqual(len(FakeSmtp.instances), 1)
        sent = FakeSmtp.instances[0]
        self.assertEqual((sent.host, sent.port), ("smtp.example.invalid", 465))
        self.assertEqual(sent.login_args, ("jarvis", "not-a-real-secret"))
        self.assertEqual(len(sent.messages), 1)
        self.assertTrue(sent.closed)

    def test_send_retries_then_reports_the_failure(self) -> None:
        cfg = smtp_notify.load_config(self.config_file())
        mail = smtp_notify.build("hello", "s", cfg)
        with patch.object(smtp_notify.smtplib, "SMTP_SSL", FailingSmtp):
            with patch.object(smtp_notify.time, "sleep") as slept:
                with self.assertRaises(SystemExit) as caught:
                    smtp_notify.send(mail, cfg)
        self.assertEqual(FailingSmtp.attempts, 2)
        self.assertEqual(slept.call_count, 1)
        self.assertIn("SMTP 发送失败", str(caught.exception))

    def test_main_rejects_an_empty_body_without_touching_smtp(self) -> None:
        with patch.object(smtp_notify.smtplib, "SMTP_SSL", FakeSmtp):
            with self.assertRaises(SystemExit) as caught:
                smtp_notify.main(["jarvis-notify", "   \n  "])
        self.assertIn("正文为空", str(caught.exception))
        self.assertEqual(FakeSmtp.instances, [])

    def test_main_rejects_a_body_over_the_cap(self) -> None:
        body = "x" * (smtp_notify.MAX_BODY + 1)
        with patch.object(smtp_notify.smtplib, "SMTP_SSL", FakeSmtp):
            with self.assertRaises(SystemExit) as caught:
                smtp_notify.main(["jarvis-notify", body])
        self.assertIn("正文超过", str(caught.exception))
        self.assertEqual(FakeSmtp.instances, [])

    def main_with_fake_smtp(self, argv: list[str], text: str = CONFIG_TEXT):
        """Run main() against a temp config; main()'s default arg is bound at import."""
        cfg = smtp_notify.load_config(self.config_file(text))
        with patch.object(smtp_notify, "load_config", lambda *a, **k: cfg):
            with patch.object(smtp_notify.smtplib, "SMTP_SSL", FakeSmtp):
                return smtp_notify.main(argv)

    def test_main_sends_the_configured_message(self) -> None:
        code = self.main_with_fake_smtp(["jarvis-notify", "hello sir", "greeting"])
        self.assertEqual(code, 0)
        self.assertEqual(len(FakeSmtp.instances), 1)
        mail = FakeSmtp.instances[0].messages[0]
        self.assertEqual(mail["Subject"], "greeting")

    def test_main_derives_the_subject_from_the_first_line(self) -> None:
        self.main_with_fake_smtp(["jarvis-notify", "first line\nsecond line"])
        self.assertEqual(FakeSmtp.instances[0].messages[0]["Subject"], "first line")

    def test_self_evaluate_is_honest_about_unwired_delivery(self) -> None:
        report = smtp_notify.self_evaluate()
        self.assertEqual(report["module"], "smtp_notify")
        self.assertTrue(report["known_limitations"])


if __name__ == "__main__":
    unittest.main()
