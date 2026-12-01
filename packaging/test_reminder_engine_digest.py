"""Tests for compose_digest (P5 F5.4 / S5.4.1): number traceability, template fallback, records."""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
from datetime import datetime
from pathlib import Path

import pytest

from item_ledger import ItemLedger
from reminder_engine import CST, ReminderEngine

DIGEST_NOW = datetime(2025, 11, 22, 19, 0, tzinfo=CST).timestamp()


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


def _engine(data_root):
    led = ItemLedger(data_root)
    return led, ReminderEngine(data_root, led, clock=lambda: DIGEST_NOW)


def test_every_number_traceable(data_root):
    led, eng = _engine(data_root)
    led.create_item(type="todo", title="a", due_at=DIGEST_NOW - 10, urgency=0, importance=0, confidence=1.0)
    led.create_item(type="commitment", title="b", deadline_at=DIGEST_NOW + 600, confidence=1.0)
    led.create_item(type="todo", title="c", due_at=DIGEST_NOW - 5, confidence=0.4)  # proposed
    text, numbers = eng.compose_digest(DIGEST_NOW)
    for token in re.findall(r"\d+", text):
        assert token in numbers, f"number {token} not traceable"


def test_model_down_uses_template(data_root):
    led, eng = _engine(data_root)
    led.create_item(type="todo", title="a", due_at=DIGEST_NOW - 10, confidence=1.0)
    text, numbers = eng.compose_digest(DIGEST_NOW, author=lambda *a, **k: None)  # model returns None
    assert "JARVIS 日报" in text
    for token in re.findall(r"\d+", text):
        assert token in numbers


def test_digest_records_body_sha256_and_count(data_root):
    led, eng = _engine(data_root)
    led.create_item(type="todo", title="a", due_at=DIGEST_NOW - 10, confidence=1.0)
    text, numbers = eng.compose_digest(DIGEST_NOW)
    rows = led.read("SELECT * FROM digests")
    assert len(rows) == 1
    row = rows[0]
    assert row["body_sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest()
    stored = json.loads(row["numbers_json"])
    assert stored and stored == numbers
    assert row["item_count"] >= 1
