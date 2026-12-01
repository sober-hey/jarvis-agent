"""Tests for the light judgment exit (P0 S0.6.2). No real model, ever."""

from __future__ import annotations

import json

import company_ledger
import light_judge
import secretary

SCHEMA = {"assign": bool, "confidence": float}


def _patch(monkeypatch, payload, *, endpoint=True):
    monkeypatch.setattr(
        company_ledger, "secretary_endpoint",
        lambda route=None, *, allow_fallback=True: (
            {"base_url": "http://x", "api_key": "k"} if endpoint else None
        ),
    )
    monkeypatch.setattr(company_ledger, "load_policy", lambda root=None, **kw: {})
    captured = {}

    def completer(base_url, api_key, model, **kwargs):
        captured["kwargs"] = kwargs
        captured["model"] = model
        return lambda messages: payload

    monkeypatch.setattr(secretary, "http_completer", completer)
    return captured


def test_no_endpoint_returns_none(monkeypatch):
    _patch(monkeypatch, '{"assign": true, "confidence": 0.5}', endpoint=False)
    assert light_judge.judge("t", "s", {"sir_text": "x"}, schema_keys=SCHEMA) is None


def test_valid_json_returns_dict(monkeypatch):
    _patch(monkeypatch, '{"assign": true, "confidence": 0.5, "extra": 1}')
    out = light_judge.judge("t", "s", {"sir_text": "x"}, schema_keys=SCHEMA)
    assert out == {"assign": True, "confidence": 0.5}


def test_missing_key_returns_none(monkeypatch):
    _patch(monkeypatch, '{"assign": true}')
    assert light_judge.judge("t", "s", {"sir_text": "x"}, schema_keys=SCHEMA) is None


def test_wrong_type_returns_none(monkeypatch):
    _patch(monkeypatch, '{"assign": "yes", "confidence": 0.5}')
    assert light_judge.judge("t", "s", {"sir_text": "x"}, schema_keys=SCHEMA) is None


def test_bool_is_not_an_int(monkeypatch):
    _patch(monkeypatch, '{"assign": true, "confidence": true}')
    assert light_judge.judge("t", "s", {"sir_text": "x"}, schema_keys=SCHEMA) is None


def test_non_json_returns_none(monkeypatch):
    _patch(monkeypatch, "oops")
    assert light_judge.judge("t", "s", {"sir_text": "x"}, schema_keys=SCHEMA) is None


def test_json_in_prose_is_recovered(monkeypatch):
    _patch(monkeypatch, 'sure: {"assign": false, "confidence": 0.1} done')
    assert light_judge.judge("t", "s", {"sir_text": "x"}, schema_keys=SCHEMA) == {
        "assign": False,
        "confidence": 0.1,
    }


def test_oversize_returns_none(monkeypatch):
    _patch(monkeypatch, "x" * 20000)
    assert light_judge.judge("t", "s", {"sir_text": "x"}, schema_keys=SCHEMA) is None


def test_completer_timeout_and_tokens(monkeypatch):
    captured = _patch(monkeypatch, '{"assign": true, "confidence": 0.5}')
    light_judge.judge("t", "s", {"sir_text": "x"}, schema_keys=SCHEMA, timeout=7.0)
    assert captured["kwargs"]["timeout"] == 7.0
    assert captured["kwargs"]["max_tokens"] == light_judge.MAX_TOKENS


def test_usage_line_written(monkeypatch, tmp_path):
    _patch(monkeypatch, '{"assign": true, "confidence": 0.5}')
    light_judge.judge("route", "s", {"sir_text": "秘密原话"}, schema_keys=SCHEMA, root=tmp_path)
    files = list((tmp_path / "state" / "shadow" / "light_judge").glob("*.jsonl"))
    assert len(files) == 1
    line = json.loads(files[0].read_text(encoding="utf-8").splitlines()[0])
    assert line["task"] == "route"
    assert line["ok"] is True
    assert "秘密原话" not in files[0].read_text(encoding="utf-8")


def test_exception_inside_never_raises(monkeypatch):
    _patch(monkeypatch, '{"assign": true, "confidence": 0.5}')

    def boom(*a, **k):
        raise RuntimeError("network")

    monkeypatch.setattr(secretary, "http_completer", boom)
    assert light_judge.judge("t", "s", {"sir_text": "x"}, schema_keys=SCHEMA) is None
