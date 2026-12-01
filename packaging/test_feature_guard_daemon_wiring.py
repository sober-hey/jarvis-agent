"""feature_guard 急刹在 daemon 里的真实接线：background 超时累计、恢复清零、非正常退出计崩溃。"""
import json
import time
from pathlib import Path

import pytest

import feature_guard
import jarvis_daemon


class _Hooks:
    def __init__(self, root: Path, action):
        self.root = root
        self.timeline_id = "t"
        self.background = action


@pytest.fixture()
def calls(monkeypatch):
    seen = {"timeout": [], "ok": [], "crash": 0}
    monkeypatch.setattr(feature_guard, "note_background_timeout",
                        lambda root, flag, **k: seen["timeout"].append(flag) or False)
    monkeypatch.setattr(feature_guard, "note_background_ok",
                        lambda root, flag: seen["ok"].append(flag))
    monkeypatch.setattr(feature_guard, "note_crash_restart",
                        lambda root, **k: seen.__setitem__("crash", seen["crash"] + 1) or False)
    for flag in feature_guard.FEATURE_FLAGS:
        monkeypatch.setenv(flag, "on")
    return seen


def _daemon(tmp_path, action):
    d = jarvis_daemon.Daemon.__new__(jarvis_daemon.Daemon)
    d.hooks = _Hooks(tmp_path, action)
    d.stopping = __import__("threading").Event()
    d._error_state = {}
    d.heartbeat = lambda *a, **k: None
    d._note_failure = lambda *a, **k: None
    d._note_recovered = lambda *a, **k: None
    return d


def test_background_timeout_counts_against_on_flags_except_protected(tmp_path, calls):
    d = _daemon(tmp_path, lambda: time.sleep(1))
    d.stage("background", d.hooks.background, 0.05)
    assert set(calls["timeout"]) == set(feature_guard.FEATURE_FLAGS) - set(feature_guard.PROTECTED_FLAGS)


def test_off_flag_not_counted_and_recovery_clears(tmp_path, calls, monkeypatch):
    monkeypatch.setenv("JARVIS_MEMORY_BUS_MODE", "off")
    d = _daemon(tmp_path, lambda: time.sleep(1))
    d.stage("background", d.hooks.background, 0.05)
    assert "JARVIS_MEMORY_BUS_MODE" not in calls["timeout"]
    d.hooks.background = lambda: None
    d.stage("background", d.hooks.background, 1.0)
    assert set(calls["ok"]) == set(feature_guard.FEATURE_FLAGS)


def test_other_stage_timeout_not_counted(tmp_path, calls):
    d = _daemon(tmp_path, None)
    d.stage("poll", lambda: time.sleep(1), 0.05)
    assert calls["timeout"] == []


def test_unclean_previous_exit_counts_crash(tmp_path, calls):
    (tmp_path / jarvis_daemon.HEARTBEAT_FILENAME).write_text(json.dumps({"phase": "background"}))
    d = _daemon(tmp_path, None)
    d._feature_guard_call("crash_restart")  # 与 run() 启动分支同一入口
    assert calls["crash"] == 1
