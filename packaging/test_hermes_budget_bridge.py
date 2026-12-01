"""两层长度上限桥的单测（金字塔 dedup #12 第 2 项）。

实现是「只解析、不执行」：这里同时钉住三件事——
1. 上游在时读上游常量；不在时用与上游一致的默认值；
2. 不 import 上游、不动 sys.path、不碰 sys.modules（没有可被劫持的执行路径）；
3. layer_check 的大小关系与量纲（字节 vs 字符）判据。
"""
from __future__ import annotations

import importlib
import sys

import hermes_budget_bridge as hb


def _write_upstream(tmp_path, result=12345, turn=67890, preview=456):
    tools = tmp_path / "tools"
    tools.mkdir(parents=True, exist_ok=True)
    (tools / "__init__.py").write_text("", encoding="utf-8")
    (tools / "budget_config.py").write_text(
        "PINNED_THRESHOLDS = {'read_file': float('inf')}\n"
        f"DEFAULT_RESULT_SIZE_CHARS: int = {result}\n"
        f"DEFAULT_TURN_BUDGET_CHARS: int = {turn}\n"
        f"DEFAULT_PREVIEW_SIZE_CHARS: int = {preview}\n",
        encoding="utf-8",
    )
    return tools


def _reset():
    hb._constants.cache_clear()


def test_defaults_used_when_engine_missing(monkeypatch):
    monkeypatch.setenv("JARVIS_ENGINE_ROOT", "/nonexistent-engine-root")
    _reset()
    try:
        assert hb.result_size() == 100_000
        assert hb.turn_budget() == 200_000
        assert hb.preview_size() == 1_500
    finally:
        _reset()


def test_values_read_statically_from_engine(monkeypatch, tmp_path):
    """上游在时必须读上游的值——而且是静态解析，不执行。"""
    _write_upstream(tmp_path)
    monkeypatch.setenv("JARVIS_ENGINE_ROOT", str(tmp_path))
    _reset()
    try:
        assert hb.result_size() == 12345
        assert hb.turn_budget() == 67890
        assert hb.preview_size() == 456
    finally:
        _reset()


def test_reading_does_not_import_upstream_or_touch_sys_path(monkeypatch, tmp_path):
    """读配置不能 import 上游、不能改 sys.path（r5：没有执行就没有符号链接劫持面）。"""
    _write_upstream(tmp_path, result=777, turn=888, preview=999)
    monkeypatch.setenv("JARVIS_ENGINE_ROOT", str(tmp_path))
    before_path = list(sys.path)
    sys.modules.pop("tools.budget_config", None)
    _reset()
    try:
        assert hb.result_size() == 777
    finally:
        _reset()
    assert list(sys.path) == before_path
    assert "tools.budget_config" not in sys.modules


def test_decoy_module_in_sys_modules_is_ignored(monkeypatch, tmp_path):
    """sys.modules 里已有同名包也不影响（我们根本不 import）。"""
    import types
    decoy = types.ModuleType("tools")
    decoy.DEFAULT_RESULT_SIZE_CHARS = 1
    monkeypatch.setitem(sys.modules, "tools", decoy)
    monkeypatch.setenv("JARVIS_ENGINE_ROOT", "/nonexistent-engine-root")
    _reset()
    try:
        assert hb.result_size() == hb.DEFAULT_RESULT_SIZE_CHARS
    finally:
        _reset()


def test_layer_check_ordering_and_units():
    ok = hb.layer_check(16_000)
    assert ok["ordered"] is True and ok["warnings"] == []
    assert hb.layer_check(10_000_000)["ordered"] is False          # 超过字符上限
    assert hb.layer_check(100)["ordered"] is False                 # 放不下预览
    assert hb.layer_check(0)["ordered"] is None                    # 拿不到预算不声称对齐


def test_upper_bound_compares_bytes_to_chars_directly():
    got = hb.layer_check(hb.result_size() + 1)
    assert got["ordered"] is False and got["warnings"]


def test_context_limits_exposes_layer_status():
    cl = importlib.import_module("context_limits")
    status = cl.hermes_layer_status()
    assert status["prompt_budget"] == cl.INNER_CONTEXT_BYTE_LIMIT
    assert status["ordered"] is True


def test_secretary_tool_budget_never_exceeds_hermes_result_size():
    sec = importlib.import_module("secretary")
    assert sec.TOOL_RESULT_BUDGET <= hb.result_size()


def test_missing_budget_is_not_auto_filled():
    """不给预算就是“不知道”，不能自己补一个数再声称对齐（r6 medium）。"""
    got = hb.layer_check(None)
    assert got["ordered"] is None and got["warnings"]
    assert got["prompt_budget"] is None


def test_layer_check_callable_without_arguments():
    """无参调用不能抛 TypeError；它只表示“没给预算”→ ordered=None（r7 medium）。"""
    got = hb.layer_check()
    assert got["ordered"] is None and got["prompt_budget"] is None and got["warnings"]
