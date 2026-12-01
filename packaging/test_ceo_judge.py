"""Tests for ceo_judge (R4 CEO-line judgment exit). monkeypatch the completer, no network."""

from __future__ import annotations

import json
from pathlib import Path

import ceo_judge


def _fake_completer(payload_text: str):
    def complete(messages):
        # 断言调用形状：system + user 两条
        assert messages[0]["role"] == "system"
        assert messages[1]["role"] == "user"
        return payload_text
    return complete


def test_judge_returns_schema_checked_dict(tmp_path, monkeypatch):
    import ceo

    monkeypatch.setattr(ceo, "completer_for",
                        lambda *a, **k: _fake_completer(json.dumps({"session_id": "s-a", "reason": "看着像"})))
    out = ceo_judge.judge("route_gray", "sys", {"sir_text": "x"},
                          schema_keys={"session_id": str, "reason": str}, root=tmp_path)
    assert out == {"session_id": "s-a", "reason": "看着像"}


def test_judge_none_completer_returns_none(tmp_path, monkeypatch):
    import ceo

    monkeypatch.setattr(ceo, "completer_for", lambda *a, **k: None)
    assert ceo_judge.judge("t", "sys", {"x": 1}, schema_keys={"session_id": str}, root=tmp_path) is None


def test_judge_completer_raises_returns_none(tmp_path, monkeypatch):
    import ceo

    def boom(*a, **k):
        raise RuntimeError("ceo down")

    monkeypatch.setattr(ceo, "completer_for", boom)
    assert ceo_judge.judge("t", "sys", {"x": 1}, schema_keys={"session_id": str}, root=tmp_path) is None


def test_judge_bad_json_returns_none(tmp_path, monkeypatch):
    import ceo

    monkeypatch.setattr(ceo, "completer_for", lambda *a, **k: _fake_completer("not json"))
    assert ceo_judge.judge("t", "sys", {"x": 1}, schema_keys={"session_id": str}, root=tmp_path) is None


def test_judge_missing_key_returns_none(tmp_path, monkeypatch):
    import ceo

    monkeypatch.setattr(ceo, "completer_for",
                        lambda *a, **k: _fake_completer(json.dumps({"reason": "no id"})))
    assert ceo_judge.judge("t", "sys", {"x": 1}, schema_keys={"session_id": str, "reason": str},
                           root=tmp_path) is None


def test_judge_writes_usage_line(tmp_path, monkeypatch):
    import ceo

    monkeypatch.setattr(ceo, "completer_for",
                        lambda *a, **k: _fake_completer(json.dumps({"session_id": "s"})))
    ceo_judge.judge("route_gray", "sys", {"x": 1}, schema_keys={"session_id": str}, root=tmp_path)
    base = tmp_path / "state" / "shadow" / "ceo_judge"
    files = list(base.glob("*.jsonl"))
    assert files, "应写一条用量记录"
    assert "route_gray" in files[0].read_text(encoding="utf-8")


def test_self_evaluate_is_static():
    meta = ceo_judge.self_evaluate()
    assert meta["module"] == "ceo_judge"
    assert meta["domain"] == "ceo_judge"
    assert meta["default_timeout"] == ceo_judge.DEFAULT_TIMEOUT
