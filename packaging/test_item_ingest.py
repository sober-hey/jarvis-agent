"""Tests for F5.2 item ingest/classify (P5 S5.2.1). light_judge.judge is stubbed."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

import light_judge
import item_ledger
from item_ledger import ItemLedger, ingest_extraction, on_extracted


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


def _ext(**kw):
    base = {"kind": "requirement", "title": "把报表做出来", "sir_text": "帮我做个月报", "id": "e1", "source_ref": "self_promise:1"}
    base.update(kw)
    return base


def test_low_confidence_goes_proposed(data_root, monkeypatch):
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: {"type": "todo", "confidence": 0.5, "title": "月报"})
    led = ItemLedger(data_root)
    iid = ingest_extraction(led, extracted=_ext(), root=data_root, session_id="s1", idem_key="k-low")
    assert led.get(iid)["status"] == "proposed"


def test_high_confidence_goes_active(data_root, monkeypatch):
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: {"type": "todo", "confidence": 0.95, "title": "月报"})
    led = ItemLedger(data_root)
    iid = ingest_extraction(led, extracted=_ext(), root=data_root, session_id="s1", idem_key="k-high")
    assert led.get(iid)["status"] == "active"


def test_judge_none_falls_back_conservatively(data_root, monkeypatch):
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: None)
    led = ItemLedger(data_root)
    iid = ingest_extraction(led, extracted=_ext(kind="commitment"), root=data_root,
                            session_id="s1", idem_key="k-none")
    row = led.get(iid)
    assert row["type"] == "commitment"  # raw_type mapping
    assert row["status"] == "proposed"  # conservative confidence 0.5


def test_jarvis_self_commitment_direction(data_root, monkeypatch):
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: {"type": "commitment", "confidence": 0.9, "title": "我明天给结果"})
    led = ItemLedger(data_root)
    iid = ingest_extraction(led, extracted=_ext(kind="commitment", speaker="jarvis"), root=data_root,
                            session_id="s1", idem_key="k-self")
    import json
    attrs = json.loads(led.get(iid)["attrs_json"])
    assert attrs["direction"] == "我欠Sir"


def test_extraction_callback_failure_is_nonfatal(data_root, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("extractor down")

    monkeypatch.setattr(item_ledger, "ingest_extraction", boom)
    led = ItemLedger(data_root)
    created = on_extracted(led, [_ext()], root=data_root, session_id="s1")  # must not raise
    assert created == []
    pending = data_root / "state" / "items" / "pending-ingest.jsonl"
    assert pending.exists() and pending.read_text(encoding="utf-8").strip()


def test_decision_kind_creates_no_item(data_root, monkeypatch):
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: {"type": "plan", "confidence": 0.9, "title": "决策"})
    led = ItemLedger(data_root)
    assert ingest_extraction(led, extracted=_ext(kind="decision"), root=data_root,
                            session_id="s1", idem_key="k-dec") is None
    assert led.read("SELECT count(*) AS n FROM items")[0]["n"] == 0


def test_self_promise_30_samples_all_ingested(data_root, monkeypatch):
    monkeypatch.setattr(light_judge, "judge", lambda *a, **k: {"type": "commitment", "confidence": 0.9, "title": "t"})
    led = ItemLedger(data_root)
    items = [_ext(kind="commitment", speaker="jarvis", id=f"p{i}", source_ref=f"self_promise:{i}") for i in range(30)]
    created = on_extracted(led, items, root=data_root, session_id="s1")
    assert len(created) == 30
    assert led.read("SELECT count(*) AS n FROM items WHERE source_ref LIKE 'self_promise%'")[0]["n"] == 30
