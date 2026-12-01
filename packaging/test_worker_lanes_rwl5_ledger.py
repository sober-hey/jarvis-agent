"""RWL5 ledger regressions; synthetic receipts/prices only, no model calls."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest


_spec = importlib.util.spec_from_file_location(
    "cost_ledger_rwl5_under_test", Path(__file__).with_name("cost_ledger.py")
)
assert _spec is not None and _spec.loader is not None
cl = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = cl
_spec.loader.exec_module(cl)

DAY = "2026-10-29"


@pytest.fixture
def book():
    return cl.PriceBook({
        "defaults": {"token_input": 2.0, "token_output": 8.0,
                     "delegation_usd_cny": 7.0},
        "tokens": {"priced-model": {"input": 1.0, "output": 4.0}},
    })


@pytest.mark.parametrize("calls, expected", [(0, 0), (3, 3), (None, 1),
                                             (-1, 1), (False, 1)])
def test_worker_receipt_preserves_zero_calls(tmp_path, monkeypatch, book, calls, expected):
    monkeypatch.setenv("JARVIS_DELEGATION_MODE", "on")
    receipt = tmp_path / "tasks" / "t-synthetic" / "attempt.receipts" / "worker-usage-route-rejected.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps({
        "provider": "synthetic", "model": "synthetic-worker",
        "attempt_id": "attempt", "status": "route_rejected",
        "estimated_cost_usd": 0.0, "api_calls": calls,
        "cost_unknown": False, "api_calls_unknown": calls is None,
    }), encoding="utf-8")

    rows = cl.collect_splits(tmp_path)
    assert len(rows) == 1
    ledger = cl.summarize_rows(rows.values(), book)
    usage = ledger.to_dict()
    assert ledger.calls == expected
    assert usage["by_purpose_calls"]["delegation"] == expected
    assert usage["spent_cny"] == 0.0
    assert usage["cost_unknown"] is False
    assert usage["spent_is_lower_bound"] is False
    assert usage["spent_display"] == "0.00 元"


def test_missing_worker_usage_remains_unpriced(tmp_path, monkeypatch, book):
    monkeypatch.setenv("JARVIS_DELEGATION_MODE", "on")
    receipt = tmp_path / "tasks" / "t-synthetic" / "attempt.receipts" / "worker-usage-missing.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps({
        "provider": "synthetic", "model": "synthetic-worker", "attempt_id": "attempt",
        "estimated_cost_usd": None, "api_calls": None,
        "cost_unknown": True, "api_calls_unknown": True,
    }), encoding="utf-8")

    usage = cl.summarize_rows(cl.collect_splits(tmp_path).values(), book).to_dict()
    assert usage["calls"] == 1
    assert usage["estimated_calls"] == 0
    assert usage["unpriced_calls"] == 1
    assert usage["cost_unknown"] is True
    assert usage["spent_is_lower_bound"] is True
    assert usage["spent_display"] == "已知 0.00 元 + 1 笔未知"


def _known_split():
    return cl.Split(day=DAY, purpose="chat", provider="synthetic", model="priced-model",
                    reported_cny=10.0, calls=1)


def _estimated_split():
    return cl.Split(day=DAY, purpose="think", provider="synthetic", model="unlisted-model",
                    input_tokens=1_000_000, calls=2)


def _unpriced_split():
    return cl.Split(day=DAY, purpose="delegation", provider="synthetic", model="synthetic-worker",
                    unit_kind="usd", calls=3, cost_unknown=True)


@pytest.mark.parametrize(
    "kind, spent, known, estimated, unpriced, display",
    [
        ("known", 10.0, 10.0, 0, 0, "10.00 元"),
        ("estimated", 2.0, 0.0, 2, 0, "2.00 元（含 2 笔估价）"),
        ("unpriced", 0.0, 0.0, 0, 3, "已知 0.00 元 + 3 笔未知"),
        ("mixed", 12.0, 10.0, 2, 3, "已计 12.00 元 + 3 笔未知（含 2 笔估价）"),
    ],
)
def test_estimated_and_unpriced_display_matches_lower_bound(
    tmp_path, book, kind, spent, known, estimated, unpriced, display
):
    splits = {"known": [_known_split()], "estimated": [_estimated_split()],
              "unpriced": [_unpriced_split()],
              "mixed": [_known_split(), _estimated_split(), _unpriced_split()]}
    ledger = cl.summarize_rows(splits[kind], book, day=DAY)
    usage = ledger.to_dict()
    assert usage["spent_display"] == display
    assert usage["estimated_calls"] == estimated
    assert usage["unpriced_calls"] == unpriced
    assert usage["spent_is_lower_bound"] is bool(unpriced)
    assert usage["cost_unknown"] is bool(unpriced)
    assert ("笔未知" in display) is usage["spent_is_lower_bound"]
    assert usage["spent_cny"] == spent
    assert usage["known_spent_cny"] == known
    # Preserve legacy price_unknown accounting, including fallback estimates.
    assert usage["unknown_calls"] == estimated + unpriced
    assert usage["price_unknown"]["calls"] == estimated + unpriced

    decision = cl.decide(ledger, mode="off", cap_cny=100.0)
    snapshot = json.loads(cl.write_snapshot(tmp_path, ledger, decision, force=True).read_text())
    for key in ("spent_display", "spent_is_lower_bound", "cost_unknown", "unknown_calls",
                "estimated_calls", "unpriced_calls", "known_spent_cny"):
        assert snapshot[key] == usage[key]
        assert snapshot["usage"][key] == usage[key]
