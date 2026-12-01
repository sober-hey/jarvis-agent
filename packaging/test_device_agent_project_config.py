"""fail-first：`_project_agent_config` 只该拒绝 workdir 里的残留。

2026-11-25 实测：它原来从 workdir 一路往上走到 $HOME，于是 Sir 机器上本来就有的
`/Users/sober/.claude` 让**任何**一次 run 都被拒：
    refusing to run: /Users/sober/.claude would configure the engine; remove it first
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

AGENT = Path(__file__).resolve().parent.parent / "device_agent" / "jarvis_device_agent.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("jarvis_device_agent_under_test", AGENT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_workdir_residue_is_refused(tmp_path: Path) -> None:
    agent = _load()
    workdir = tmp_path / "work"
    workdir.mkdir()
    (workdir / ".claude").mkdir()
    assert agent._project_agent_config(str(workdir)) == str(workdir / ".claude")


def test_user_home_config_is_not_the_workdir_residue(tmp_path: Path, monkeypatch) -> None:
    agent = _load()
    home = tmp_path / "home"
    home.mkdir()
    (home / ".claude").mkdir()          # 用户自己的配置：不该因此拒绝
    workdir = home / "work"
    workdir.mkdir()
    monkeypatch.setenv("HOME", str(home))
    assert agent._project_agent_config(str(workdir)) is None
