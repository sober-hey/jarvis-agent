"""fail-first：`scrubbed_env(home=...)` 必须存在，且不能把真实家目录传给工具子进程。

2026-11-25 实测：mcp_bridge 一直调用
    subprocess_env.scrubbed_env(env, trust_extra=True, home="sandbox")
但 scrubbed_env 在重构后没有 home 形参 → 每个 MCP server 在 Popen 前抛
TypeError，device.agent 全部 device_unreachable（MCP 桥接整条路是死的）。
"""
from __future__ import annotations

import os
import stat
from pathlib import Path

import subprocess_env


def test_sandbox_home_is_not_the_real_home() -> None:
    real = Path(os.path.expanduser("~")).resolve()
    env = subprocess_env.scrubbed_env({"X_TEST": "1"}, trust_extra=True, home="sandbox")
    home = Path(env["HOME"])
    assert home.exists() and home.is_dir()
    assert home.resolve() != real, "工具子进程不能拿到真实家目录"
    mode = stat.S_IMODE(home.stat().st_mode)
    assert mode == 0o700, oct(mode)


def test_explicit_home_is_used() -> None:
    import tempfile

    target = Path(tempfile.mkdtemp()) / "toolhome"
    env = subprocess_env.scrubbed_env(None, home=target)
    assert Path(env["HOME"]) == target
    assert target.is_dir()


def test_default_keeps_behaviour_without_home() -> None:
    env = subprocess_env.scrubbed_env({"A": "b"}, trust_extra=True)
    assert env.get("A") == "b"
