"""秘书「待批项」读取口：approvals() 的契约钉子（只读、受上限约束、错误不塌链路）。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import secretary_reads


def _request(root: Path, name: str, record: dict) -> None:
    directory = root / "approvals" / "requests"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.json").write_text(json.dumps(record), encoding="utf-8")


def test_read_approvals_lists_pending(tmp_path):
    _request(tmp_path, "a1", {"approval_id": "a1", "state": "pending", "tool": "shell.run",
                              "target": "rm -rf /tmp/x", "risk": "high", "created_at": 1.0})
    result = secretary_reads.read_approvals(tmp_path)
    assert result["ok"] is True
    assert result["counts"]["tool_policy"] == 1
    assert [item["id"] for item in result["items"]] == ["a1"]
    assert result["read_only"] is True
    # 信封必须是可 JSON 化的（秘书链路会 json.dumps）
    json.dumps(result, allow_nan=False)


def test_read_approvals_empty_is_not_an_error(tmp_path):
    result = secretary_reads.read_approvals(tmp_path)
    assert result["empty"] is True and result["items"] == []
    assert result["errors"] == {}


def test_read_approvals_respects_row_limit(tmp_path):
    for n in range(secretary_reads._SR_ROWS + 4):
        _request(tmp_path, f"r{n}", {"approval_id": f"r{n}", "state": "pending",
                                     "tool": "t", "created_at": float(n)})
    result = secretary_reads.read_approvals(tmp_path)
    assert len(result["items"]) == secretary_reads._SR_ROWS
    assert result["counts"]["tool_policy"] == secretary_reads._SR_ROWS + 4  # 计数不因展示上限缩水


def test_read_approvals_survives_bad_root(tmp_path):
    """data root 坏掉也必须返回结构化结果，不能把秘书链路打断。"""
    class BadPath:
        def __fspath__(self):
            raise RuntimeError("nope")

    result = secretary_reads.read_approvals(BadPath())  # type: ignore[arg-type]
    assert result["ok"] is False or result["items"] == []
    json.dumps(result, allow_nan=False)


def test_read_approvals_ignores_argument(tmp_path):
    """argument 不能用来选别的存储：传什么都读同一个配置根。"""
    _request(tmp_path, "a1", {"approval_id": "a1", "state": "pending", "tool": "t", "created_at": 1.0})
    a = secretary_reads.read_approvals(tmp_path, "../../etc/passwd")
    b = secretary_reads.read_approvals(tmp_path, "")
    assert [i["id"] for i in a["items"]] == [i["id"] for i in b["items"]] == ["a1"]


def test_secretary_registers_approvals_query():
    """闭合能力表里必须有 approvals，且提示词里列出来（否则模型不知道能查）。"""
    import secretary

    assert "approvals" in secretary.READ_QUERIES
    assert secretary.READ_QUERIES["approvals"] is secretary_reads.read_approvals
    assert "approvals()" in secretary._TOOL_PROMPT  # 工具提示词里必须列出，否则模型不知道能查

def test_view_returning_garbage_does_not_break_the_chain(tmp_path, monkeypatch):
    """视图返回 None / 非映射时，读取口必须给结构化失败而不是 AttributeError（r1 medium）。"""
    monkeypatch.setattr(secretary_reads, "_read_approvals_view", lambda root: None)
    result = secretary_reads.read_approvals(tmp_path)
    assert result["ok"] is False and result["items"] == []
    json.dumps(result, allow_nan=False)

    monkeypatch.setattr(secretary_reads, "_read_approvals_view", lambda root: ["not", "a", "dict"])
    result2 = secretary_reads.read_approvals(tmp_path)
    assert result2["ok"] is False and result2["items"] == []
    json.dumps(result2, allow_nan=False)


def test_envelope_failure_is_still_structured(tmp_path, monkeypatch):
    """连 _sr_result 都抛时也不能逸出：返回最小结构化结果。"""
    monkeypatch.setattr(secretary_reads, "_read_approvals_view", lambda root: {"items": [], "errors": {}})

    def boom(_value):
        raise RuntimeError("envelope exploded")

    monkeypatch.setattr(secretary_reads, "_sr_result", boom)
    result = secretary_reads.read_approvals(tmp_path)
    assert result["ok"] is False and result["truncated"] is True

