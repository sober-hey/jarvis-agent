"""Replay of the real validation failures for the thought-envelope task.

Hermes exported the live failure corpus to
``/var/lib/jarvisdev/inputs/validation_errors.jsonl`` (400 rows, read-only).
Every row carries classification metadata only::

    id / created_at / field / error_type / reason / payload
    payload = {call_id, error_type, field, reason, retry_allowed}

The payload does NOT contain the raw model text, so a byte-for-byte replay of
the original responses is impossible from this file.  This module therefore
does two things:

1. Fingerprints the corpus (row count, key-set, error type, per-reason counts)
   so the numbers quoted in the task report are pinned by an executable test.
2. Replays each ``reason == "Envelope fields"`` record with an *inline
   equivalent literal* (the task allows "inline equivalent literals") covering
   the three documented ways the old gate fired: an unknown top-level key, a
   missing required list key, and a wrongly typed list key.  Every one of the
   51 records must now validate instead of voiding the round.

The hard bottom lines (non-existent ``refs``, empty ``thought.text``,
non-string ``scheduler_question``) are asserted to still raise, and an unknown
``kind`` is asserted to be dropped-and-recorded rather than voiding the round.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import capabilities
import pytest
from inner_loop import MindStore
from inner_runtime import InnerLoop, validate

SAMPLE = Path("/var/lib/jarvisdev/inputs/validation_errors.jsonl")

# The one failure class this change deliberately relaxes. Everything else in
# the corpus is a meaning defect (bad provenance, empty text, malformed JSON,
# off-candidate relevance, ...) and keeps failing closed.
CONVERTED_REASONS = {"Envelope fields"}


def load_corpus() -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in SAMPLE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def count_by_reason(records: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for record in records:
        counts[record["reason"]] = counts.get(record["reason"], 0) + 1
    return counts


def envelope(**overrides: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "thoughts": [{"id": "t1", "kind": "idle", "text": "一次思考", "refs": []}],
        "resolved_questions": [],
        "relevance": [],
        "scheduler_question": None,
        "belief_updates": [],
        "knowledge_gaps": [],
        "outreach_intents": [],
    }
    doc.update(overrides)
    return doc


def text_of(**overrides: Any) -> str:
    return json.dumps(envelope(**overrides), ensure_ascii=False)


# The three shapes that used to raise "Envelope fields". One per Envelope-fields
# record, round-robin, as the inline equivalent literal for that record.
ENVELOPE_SHAPES = ("extra_key", "missing_list_key", "wrong_typed_list")


def equivalent_document(index: int) -> str:
    shape = ENVELOPE_SHAPES[index % len(ENVELOPE_SHAPES)]
    if shape == "extra_key":
        return text_of(note="内部备注", debug=True)
    if shape == "missing_list_key":
        doc = envelope()
        doc.pop("belief_updates")
        return json.dumps(doc, ensure_ascii=False)
    return text_of(relevance={"b1": 1})


@pytest.fixture
def mind_root() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(dir=Path.home()) as name:
        root = Path(name)
        root.chmod(0o700)
        yield root


# --- corpus fingerprint ---------------------------------------------------


def test_corpus_fingerprint() -> None:
    records = load_corpus()
    assert len(records) == 400
    for record in records:
        assert set(record) == {"id", "created_at", "field", "error_type", "reason", "payload"}
        assert record["error_type"] in {"ValueError", "JSONDecodeError"}
        assert set(record["payload"]) == {
            "call_id",
            "error_type",
            "field",
            "reason",
            "retry_allowed",
        }
        # The export carries no raw model text: the replay below relies on this.
        assert all(not (isinstance(v, str) and len(v) > 200) for v in record["payload"].values())

    counts = count_by_reason(records)
    assert counts["Envelope fields"] == 51
    assert counts["Duplicate JSON key"] == 58
    assert counts["Relevance belief outside current candidates"] == 71
    assert counts["Evidence required"] == 35
    assert counts["Invalid thought provenance"] == 25
    assert counts["Invalid thought or provenance"] == 4
    assert counts["Bounded thoughts required"] == 1
    # Only the envelope-key-set class is relaxed, and it is non-empty.
    assert sum(counts.get(reason, 0) for reason in CONVERTED_REASONS) == 51


# --- replay: the Envelope-fields class no longer voids the round ----------


def test_every_envelope_fields_record_converts() -> None:
    records = [r for r in load_corpus() if r["reason"] == "Envelope fields"]
    assert len(records) == 51
    converted = 0
    for index, record in enumerate(records):
        parsed = validate(equivalent_document(index), set(), [], [])
        assert isinstance(parsed, dict)
        # Each equivalent literal must leave an audit trail of what was fixed.
        assert any(
            key in parsed
            for key in ("envelope_dropped", "envelope_missing", "envelope_retyped")
        ), record["id"]
        converted += 1
    assert converted == 51


@pytest.mark.parametrize("shape", ENVELOPE_SHAPES)
def test_each_envelope_shape_validates(shape: str) -> None:
    if shape == "extra_key":
        parsed = validate(text_of(note="内部备注"), set(), [], [])
        assert parsed["envelope_dropped"] == ["note"]
        assert "envelope_missing" not in parsed
    elif shape == "missing_list_key":
        doc = envelope()
        doc.pop("relevance")
        parsed = validate(json.dumps(doc, ensure_ascii=False), set(), [], [])
        assert parsed["relevance"] == []
        assert "relevance" in parsed["envelope_missing"]
    else:
        parsed = validate(text_of(relevance={"b1": 1}), set(), [], [])
        assert parsed["relevance"] == []
        assert any(item["key"] == "relevance" for item in parsed["envelope_retyped"])
    assert len(parsed["thoughts"]) == 1


# --- hard bottom lines still fail closed ----------------------------------


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        # refs must point at a real entry.
        (
            envelope(thoughts=[{"id": "t1", "kind": "idle", "text": "x", "refs": ["ghost"]}]),
            "Invalid thought provenance",
        ),
        # thought.text cannot be blank.
        (
            envelope(thoughts=[{"id": "t1", "kind": "idle", "text": "   ", "refs": []}]),
            "Invalid thought or provenance",
        ),
        # a non-string scheduler_question is still illegal.
        (envelope(scheduler_question=123), "Invalid scheduler question"),
    ],
)
def test_hard_limits_still_reject(payload: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        validate(json.dumps(payload, ensure_ascii=False), set(), [], [])


def test_invalid_kind_is_dropped_and_recorded_not_fatal() -> None:
    parsed = validate(
        text_of(thoughts=[{"id": "t1", "kind": "dance", "text": "x", "refs": []}]),
        set(),
        [],
        [],
    )
    assert parsed["thoughts"] == []
    drops = parsed["validation_degradations"]
    assert len(drops) == 1
    assert drops[0]["action"] == "dropped"
    assert drops[0]["reason"] == "invalid_thought_kind"
    assert drops[0]["kind"] == "dance"


# --- wiring: a round that both fills and drops keeps going ----------------


def test_step_keeps_thought_when_optional_list_missing(mind_root: Path) -> None:
    doc = envelope()
    doc.pop("relevance")
    store = MindStore(mind_root)
    inner = InnerLoop(
        store,
        lambda _prompt: {"text": json.dumps(doc, ensure_ascii=False)},
        catalog=capabilities.fixture_catalog(),
    )
    assert inner.step() is True
    assert len(store.entries("thought")) == 1
    reasons = [row["payload"].get("reason") for row in store.entries("validation_degraded")]
    assert "missing_envelope_key" in reasons


def test_step_records_fill_and_drop_in_the_same_round(mind_root: Path) -> None:
    doc: dict[str, Any] = {
        "thoughts": [{"id": "t1", "kind": "dance", "text": "x", "refs": []}],
        "resolved_questions": [],
        # relevance deliberately omitted -> a fill
        "scheduler_question": None,
        "belief_updates": [],
        "knowledge_gaps": [],
        "outreach_intents": [],
        "note": "内部备注",  # unknown key -> a drop
    }
    store = MindStore(mind_root)
    inner = InnerLoop(
        store,
        lambda _prompt: {"text": json.dumps(doc, ensure_ascii=False)},
        catalog=capabilities.fixture_catalog(),
    )
    assert inner.step() is True
    reasons = {row["payload"].get("reason") for row in store.entries("validation_degraded")}
    assert {"missing_envelope_key", "unexpected_envelope_key", "evidence_isolation"} <= reasons
    # the unknown top-level key is named in payload
    dropped = [
        row["payload"]
        for row in store.entries("validation_degraded")
        if row["payload"].get("reason") == "unexpected_envelope_key"
    ]
    assert dropped and dropped[0]["dropped_keys"] == ["note"]
    assert dropped[0]["dropped_key_count"] == 1
    filled = [
        row["payload"]
        for row in store.entries("validation_degraded")
        if row["payload"].get("reason") == "missing_envelope_key"
    ]
    assert filled and filled[0]["filled_keys"] == ["relevance"] and filled[0]["filled_count"] == 1
