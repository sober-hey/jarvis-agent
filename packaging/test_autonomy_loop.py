"""Tests for AutonomyLoop (P5 S5.9.1): authorization, offline progress, revoke."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from autonomy_loop import AutonomyLoop
from item_ledger import ItemLedger

BASE = 1_760_000_000.0


@pytest.fixture()
def data_root(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="jarvis-acceptance-ts-") as temp:
        base = Path(temp).resolve()
        (base / "t").mkdir(mode=0o700)
        root = base / "t" / "acceptance-ts"
        root.mkdir(mode=0o700)
        monkeypatch.setenv("JARVIS_ACCEPTANCE_BASE", str(base))
        monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
        monkeypatch.setenv("JARVIS_AUTONOMY_MODE", "on")
        yield root


def _effects(root: Path) -> list[dict]:
    path = root / "state" / "items" / "autonomy-effects.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_offline_72h_authorized_progress_unauthorized_no_effect(data_root):
    clock = [BASE]
    led = ItemLedger(data_root)
    loop = AutonomyLoop(data_root, led, clock=lambda: clock[0])
    ok_item = led.create_item(type="project", title="授权推进", confidence=1.0)
    led.create_item(type="project", title="未授权", confidence=1.0)
    loop.grant(scope="item", scope_ref=ok_item, allowed_actions=["advance"], budget={},
               expires_at=None, granted_by="sir", source_ref="s1")
    for hour in range(72):
        clock[0] = BASE + hour * 3600
        loop.tick()
    effects = _effects(data_root)
    assert any(e["item_id"] == ok_item for e in effects)  # authorized progressed
    assert all(e["item_id"] == ok_item for e in effects)  # unauthorized produced nothing


def test_grant_scope_and_expiry(data_root):
    clock = [BASE]
    led = ItemLedger(data_root)
    loop = AutonomyLoop(data_root, led, clock=lambda: clock[0])
    iid = led.create_item(type="todo", title="x", session_id="s9", confidence=1.0)
    gid = loop.grant(scope="item", scope_ref=iid, allowed_actions=["advance"], budget={},
                     expires_at=BASE + 10, granted_by="sir", source_ref="s")
    assert loop.is_authorized("s9", iid, "advance", BASE) is True
    assert loop.is_authorized("s9", iid, "advance", BASE + 100) is False  # expired
    assert loop.is_authorized("s9", iid, "delete", BASE) is False  # action not allowed
    # session scope
    loop.grant(scope="session", scope_ref="s9", allowed_actions=["advance"], budget={},
               expires_at=None, granted_by="sir", source_ref="s")
    assert loop.is_authorized("s9", None, "advance", BASE) is True
    # category scope
    loop.grant(scope="category", scope_ref="todo", allowed_actions=["advance"], budget={},
               expires_at=None, granted_by="sir", source_ref="s")
    assert loop.is_authorized(None, iid, "advance", BASE) is True


def test_revoke_stops_autonomy(data_root):
    clock = [BASE]
    led = ItemLedger(data_root)
    loop = AutonomyLoop(data_root, led, clock=lambda: clock[0])
    iid = led.create_item(type="project", title="x", confidence=1.0)
    gid = loop.grant(scope="item", scope_ref=iid, allowed_actions=["advance"], budget={},
                     expires_at=None, granted_by="sir", source_ref="s")
    loop.tick()
    before = len([e for e in _effects(data_root) if e["item_id"] == iid])
    assert before == 1
    loop.revoke(gid)
    clock[0] = BASE + 3600
    loop.tick()
    after = len([e for e in _effects(data_root) if e["item_id"] == iid])
    assert after == before  # no new effects after revoke
