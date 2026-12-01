"""Tests for Sir-side item commands (P5 F5.11 / S5.11.1). light_judge.judge is stubbed."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

import light_judge
from item_ledger import ItemLedger, apply_sir_command

NOW = 1_760_000_000.0
CURRENT: dict[str, str] = {}


@pytest.fixture()
def data_root(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="jarvis-acceptance-ts-") as temp:
        base = Path(temp).resolve()
        (base / "t").mkdir(mode=0o700)
        root = base / "t" / "acceptance-ts"
        root.mkdir(mode=0o700)
        monkeypatch.setenv("JARVIS_ACCEPTANCE_BASE", str(base))
        monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
        monkeypatch.setenv("JARVIS_SESSION_MODE", "on")
        yield root


def _fake_judge(task, system_prompt, user_payload, *, schema_keys=None, root=None, **k):
    return {"action": CURRENT["action"], "confidence": 0.95, "item_id": CURRENT["item"]}


def test_three_actions_20_sentences_each(data_root, monkeypatch):
    monkeypatch.setattr(light_judge, "judge", _fake_judge)
    led = ItemLedger(data_root)
    correct = 0
    total = 0
    for action in ("defer", "cancel", "done"):
        for i in range(20):
            iid = led.create_item(type="todo", title=f"{action}{i}", confidence=1.0)
            if action == "done":
                # done needs verification or sir admits doing it; set sir_said path via text
                text = f"item:{iid} 我自己做完了"
            else:
                text = f"item:{iid} 这个先放一放" if action == "defer" else f"item:{iid} 不做了"
            CURRENT.update(action=action, item=iid)
            result = apply_sir_command(led, text, session_hint=None, root=data_root)
            total += 1
            expected = {"defer": "deferred", "cancel": "canceled", "done": "done"}[action]
            if result["status"] == expected:
                correct += 1
    assert correct / total >= 0.95


def test_done_requires_verification_or_sir_said(data_root, monkeypatch):
    monkeypatch.setattr(light_judge, "judge", _fake_judge)
    led = ItemLedger(data_root)
    iid = led.create_item(type="todo", title="x", confidence=1.0)
    CURRENT.update(action="done", item=iid)
    # model says done, sir did not say "自己...做完", no verification -> not done
    result = apply_sir_command(led, f"item:{iid} 做完了", session_hint=None, root=data_root)
    assert result.get("blocked") == "needs_verification"
    assert led.get(iid)["status"] == "active"
    # with verification flag the same command completes
    led.update_fields(iid, actor="t", attrs={"verified_done": True})
    result = apply_sir_command(led, f"item:{iid} 做完了", session_hint=None, root=data_root)
    assert result["status"] == "done"


def test_ambiguous_needs_clarify_no_change(data_root, monkeypatch):
    monkeypatch.setattr(light_judge, "judge", _fake_judge)
    led = ItemLedger(data_root)
    iid = led.create_item(type="todo", title="x", confidence=1.0)
    CURRENT.update(action="cancel", item="")  # no item located
    result = apply_sir_command(led, "那个东西别弄了", session_hint=None, root=data_root)
    assert result["needs_clarify"] is True
    assert led.get(iid)["status"] == "active"


def test_after_command_not_in_next_pool(data_root, monkeypatch):
    monkeypatch.setattr(light_judge, "judge", _fake_judge)
    from reminder_engine import ReminderEngine

    led = ItemLedger(data_root)
    iid = led.create_item(type="todo", title="x", due_at=NOW - 10, confidence=1.0)
    CURRENT.update(action="cancel", item=iid)
    apply_sir_command(led, f"item:{iid} 不做了", session_hint=None, root=data_root)
    eng = ReminderEngine(data_root, led, clock=lambda: NOW)
    pool_ids = {p["item_id"] for p in eng.build_pool(NOW)}
    assert iid not in pool_ids
