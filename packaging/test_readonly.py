"""engine_plugins/guard/readonly：只读读文件步的守门插件（Hermes 官方 pre_tool_call 钩子）。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent
GUARD = HERE / "engine_plugins" / "guard" / "readonly" / "__init__.py"


def _guard(monkeypatch, on: bool):
    if on:
        monkeypatch.setenv("JARVIS_READONLY_STEP", "1")
    else:
        monkeypatch.delenv("JARVIS_READONLY_STEP", raising=False)
    spec = importlib.util.spec_from_file_location("jarvis_guard_readonly_test", GUARD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_guard_blocks_write_tools_only_when_switch_on(monkeypatch):
    guard = _guard(monkeypatch, on=True)
    for tool in ("write_file", "patch", "terminal", "execute_code", "delegate_task"):
        out = guard._on_pre_tool_call(tool_name=tool, args={})
        assert out["action"] == "block" and tool in out["message"]
    for tool in ("read_file", "search_files", "web_search", "web_extract"):
        assert guard._on_pre_tool_call(tool_name=tool, args={}) is None
    off = _guard(monkeypatch, on=False)
    assert off._on_pre_tool_call(tool_name="write_file", args={}) is None


def test_guard_registers_through_official_hook():
    seen = []

    class Ctx:
        def register_hook(self, name, cb):
            seen.append(name)
    spec = importlib.util.spec_from_file_location("g2", GUARD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.register(Ctx())
    assert seen == ["pre_tool_call"]
    import yaml
    manifest = yaml.safe_load((GUARD.parent / "plugin.yaml").read_text(encoding="utf-8"))
    assert manifest["provides_hooks"] == ["pre_tool_call"]
