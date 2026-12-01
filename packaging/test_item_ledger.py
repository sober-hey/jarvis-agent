"""Tests for item_ledger (P5 S5.1.1): state machine, idempotency, priority, concurrency, rebuild."""

from __future__ import annotations

import multiprocessing
import tempfile
from pathlib import Path

import pytest

from ledger_base import Conflict
import item_ledger  # noqa: F401 - ensures module import is side-effect free
from item_ledger import InvalidTransition, ItemLedger, _priority


@pytest.fixture()
def data_root(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="jarvis-acceptance-ts-") as temp:
        base = Path(temp).resolve()
        (base / "t").mkdir(mode=0o700)
        root = base / "t" / "acceptance-ts"
        root.mkdir(mode=0o700)
        monkeypatch.setenv("JARVIS_ACCEPTANCE_BASE", str(base))
        monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
        yield root


def test_projection_tables_created(data_root):
    led = ItemLedger(data_root)
    names = {r["name"] for r in led.read("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in ("item_events", "items", "reminders", "digests", "autonomy_grants", "improvement_records"):
        assert table in names
    assert ItemLedger.PROJECTIONS == ("items", "reminders", "digests", "autonomy_grants", "improvement_records")


def test_illegal_transitions_rejected_one_per_type(data_root):
    led = ItemLedger(data_root)
    # each entry: (type, target status that is NOT in TRANSITIONS for an active item)
    illegal = {
        "long_goal": "proposed",   # active -> proposed forbidden
        "stage_goal": "proposed",
        "project": "proposed",
        "plan": "proposed",
        "commitment": "done",      # commitment active must go via waiting
        "todo": "proposed",
        "research": "proposed",
        "risk": "waiting",         # risk active -> waiting forbidden
    }
    for item_type, target in illegal.items():
        item_id = led.create_item(type=item_type, title=f"{item_type} X", confidence=1.0)
        assert led.get(item_id)["status"] == "active"
        with pytest.raises(InvalidTransition):
            led.transition(item_id, target, actor="t")
        assert led.get(item_id)["status"] == "active"  # unchanged after rejection
    # terminal states have no out-edges
    done_id = led.create_item(type="todo", title="finished", confidence=1.0)
    led.transition(done_id, "done", actor="t")
    for bad in ("active", "waiting", "proposed"):
        with pytest.raises(InvalidTransition):
            led.transition(done_id, bad, actor="t")
    # commitment can reach done only via waiting
    cid = led.create_item(type="commitment", title="c", confidence=1.0)
    with pytest.raises(InvalidTransition):
        led.transition(cid, "done", actor="t")
    led.transition(cid, "waiting", actor="t")
    led.transition(cid, "done", actor="t")
    assert led.get(cid)["status"] == "done"


def test_create_is_idempotent_on_idem_key(data_root):
    led = ItemLedger(data_root)
    first = led.create_item(type="todo", title="same", idem_key="k1")
    second = led.create_item(type="todo", title="same", idem_key="k1")
    assert first == second
    count = led.read(
        "SELECT count(*) AS n FROM item_events WHERE type='item.created' AND idem_key='k1'"
    )[0]["n"]
    assert count == 1


def test_priority_matrix_monotonic(data_root):
    led = ItemLedger(data_root)
    a = led.create_item(type="todo", title="a", urgency=0, importance=0)
    b = led.create_item(type="todo", title="b", urgency=4, importance=4)
    assert led.get(a)["priority"] > led.get(b)["priority"]
    assert _priority(0, 0) > _priority(1, 1) > _priority(2, 2)


def test_optimistic_version_conflict_rolls_back(data_root, monkeypatch):
    led_a = ItemLedger(data_root)
    led_b = ItemLedger(data_root)
    item_id = led_a.create_item(type="todo", title="race", confidence=1.0)
    snap = led_a.get(item_id)  # version 1
    led_a.update_fields(item_id, actor="t", title="A wins")  # version 2
    assert led_a.get(item_id)["version"] == 2
    monkeypatch.setattr(led_b, "get", lambda _id: snap)  # led_b sees stale version 1
    with pytest.raises(Conflict):
        led_b.transition(item_id, "waiting", actor="t")
    final = led_a.get(item_id)
    assert final["version"] == 2
    assert final["title"] == "A wins"


def test_rebuild_into_matches_projection_digest(data_root, tmp_path):
    led = ItemLedger(data_root)
    a = led.create_item(type="long_goal", title="goal", confidence=1.0)
    led.create_item(type="plan", title="plan", parent_id=a, confidence=1.0)
    led.transition(a, "waiting", actor="t")
    target = tmp_path / "rebuilt.db"
    led.rebuild_into(target)
    rebuilt = ItemLedger(tmp_path / "scratch")
    rebuilt.path = target  # point the digest reader at the rebuilt file
    assert rebuilt.projection_digest() == led.projection_digest()


def _mp_worker(root_str: str, n: int) -> None:
    import time as _time

    from item_ledger import ItemLedger as _L

    for attempt in range(50):
        try:
            led = _L(Path(root_str))
            break
        except Exception:  # noqa: BLE001 - first-open schema lock contention between spawned procs
            _time.sleep(0.1 * (attempt + 1))
    else:  # pragma: no cover
        raise SystemExit("could not open ledger in worker")
    for i in range(n):
        led.create_item(type="todo", title=f"t{i}", source_ref="mp")


def test_multiprocess_append_consistent(data_root):
    ItemLedger(data_root)  # create schema once in the parent before spawning
    ctx = multiprocessing.get_context("spawn")
    n = 500
    procs = [ctx.Process(target=_mp_worker, args=(str(data_root), n)) for _ in range(2)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=180)
        assert p.exitcode == 0
    led = ItemLedger(data_root)
    events = led.events()
    assert len(events) == 2 * n
    assert [e["seq"] for e in events] == list(range(1, 2 * n + 1))
