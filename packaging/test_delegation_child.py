"""delegation_child 工人入口：身份槽不是 JARVIS 工人身份就拒绝上岗（金字塔分层，红队 identity r1/r2）。"""

from __future__ import annotations

import os

import delegation_child
import delegation_lane as lane


def test_child_entry_refuses_without_jarvis_identity(tmp_path, monkeypatch):
    """r1 high：工人入口第二道闸——身份槽缺失/被改都拒绝上岗，正确时放行。"""
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert delegation_child._worker_soul_problem() == "FileNotFoundError"
    (home / "SOUL.md").write_text("You are Hermes Agent", encoding="utf-8")
    assert delegation_child._worker_soul_problem() == "slot_mismatch"
    lane.stage_worker_soul(home)
    assert delegation_child._worker_soul_problem() == ""
    task = tmp_path / "task.json"
    task.write_text('{"prompt": "hi"}', encoding="utf-8")
    (home / "SOUL.md").write_text("tampered", encoding="utf-8")
    out = tmp_path / "out.md"
    code = delegation_child.main(["--task", str(task), "--out", str(out), "--usage", str(tmp_path / "u.json"),
                                  "--engine-root", str(tmp_path)])
    assert code == 4 and "worker identity not staged" in out.read_text(encoding="utf-8")


def test_child_identity_check_refuses_symlink_slot_without_reading_target(tmp_path, monkeypatch):
    """r2 high：槽位是指向“正确内容”的符号链接也拒绝（O_NOFOLLOW 打开即失败），不先查后读。"""
    home = tmp_path / "hermes-home"
    home.mkdir()
    good = tmp_path / "good.md"
    good.write_bytes(lane.WORKER_SOUL_PATH.read_bytes())
    os.symlink(good, home / "SOUL.md")
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert delegation_child._worker_soul_problem() == "slot_is_symlink"


def test_child_identity_check_refuses_fifo_slot(tmp_path, monkeypatch):
    """槽位是 FIFO 等特殊文件：不阻塞、判为非普通文件。"""
    home = tmp_path / "hermes-home"
    home.mkdir()
    os.mkfifo(home / "SOUL.md")
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert delegation_child._worker_soul_problem() == "slot_not_regular"
