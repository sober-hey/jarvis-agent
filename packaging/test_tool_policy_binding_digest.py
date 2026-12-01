"""fail-first：`tool_policy.binding_digest` 必须存在且稳定。

mobile_approval_bridge 有 3 处 `from tool_policy import binding_digest`，
但这个函数从未定义 —— 审批执行视图一渲染就 ImportError（手机审批整条路死）。
"""
from __future__ import annotations

import tool_policy


def test_binding_digest_is_stable_and_sensitive() -> None:
    record = {"approval_id": "a-1", "state": "pending", "tool": "shell"}
    first = tool_policy.binding_digest(record)
    assert first == tool_policy.binding_digest(dict(record))
    assert len(first) == 64
    changed = dict(record, state="approved")
    assert tool_policy.binding_digest(changed) != first


def test_mobile_bridge_imports_binding_digest() -> None:
    from tool_policy import binding_digest  # noqa: F401 - 存在性即契约
