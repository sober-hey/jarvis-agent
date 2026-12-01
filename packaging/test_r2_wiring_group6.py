"""Group 6 (R2 wiring) e2e: moa_ceo._reserve_slot -> coord.db lease/quota row.

Covers acceptance-report §4 group 6: entering from ``moa_ceo._reserve_slot`` and
finding a lease row in the *new* coord ledger (``packaging/coord_ledger.py`` /
``resource_monitor.open_ledger``). With JARVIS_RESOURCE_MODE=on the coord.db
``agent_leases`` table is the single source of truth (no double counting with the
legacy JSON slot counter); releasing the slot removes the coord.db lease too.

Negative control: with the switch off (default) no coord.db is created at all.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import moa_ceo
import resource_monitor


def _root() -> Path:
    base = Path(tempfile.mkdtemp(prefix="r2w-g6-"))
    (base / "t").mkdir(mode=0o700)
    root = base / "t" / "acceptance-r2w"
    root.mkdir(mode=0o700)
    return root


def test_reserve_slot_writes_and_release_clears_coord_lease(monkeypatch):
    root = _root()
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")

    lease_id = moa_ceo._reserve_slot(root)
    assert lease_id, "_reserve_slot should hand back a slot id"

    led = resource_monitor.open_ledger(root)
    rows = led.read("SELECT lease_id, lane, ref FROM agent_leases")
    assert rows, "expected an agent_leases row in coord.db after _reserve_slot"
    assert any(r["ref"] == "moa_slot" for r in rows), rows

    # 释放后 coord.db 租约行也要清掉（JSON 槽位与 coord 租约同生同灭，不重复计数）
    moa_ceo._release_slot(root, lease_id)
    left = resource_monitor.open_ledger(root).read("SELECT lease_id FROM agent_leases")
    assert left == []


def test_reserve_slot_off_creates_no_coord_db(monkeypatch):
    root = _root()
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "off")  # 默认已改为 on；本用例测 off 档不碰 coord.db

    lease_id = moa_ceo._reserve_slot(root)
    assert lease_id  # JSON 路径照常放行
    moa_ceo._release_slot(root, lease_id)

    # off 档不碰 coord.db
    assert not (root / "state" / "coord" / "coord.db").exists()
