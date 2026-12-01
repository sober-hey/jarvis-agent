"""S0.4.1: every service entry point refuses to start on an invalid switch."""

from __future__ import annotations

import jarvis_daemon
import mail_bridge
import web_server


def test_daemon_main_rejects_bad_switch(monkeypatch):
    monkeypatch.setenv("JARVIS_SESSION_MODE", "yes")
    monkeypatch.setattr("sys.argv", ["jarvis_daemon.py", "--data-root", "/nonexistent"])
    assert jarvis_daemon.main() == 2


def test_web_main_rejects_bad_switch(monkeypatch):
    monkeypatch.setenv("JARVIS_SESSION_MODE", "yes")
    monkeypatch.setattr("sys.argv", ["web_server.py"])
    assert web_server.main() == 2


def test_mail_bridge_main_rejects_bad_switch(monkeypatch):
    monkeypatch.setenv("JARVIS_SESSION_MODE", "yes")
    assert mail_bridge.main() == 2


def test_error_text_names_the_switch(monkeypatch, capsys):
    monkeypatch.setenv("JARVIS_SESSION_MODE", "yes")
    assert mail_bridge.main() == 2
    assert "JARVIS_SESSION_MODE" in capsys.readouterr().err
