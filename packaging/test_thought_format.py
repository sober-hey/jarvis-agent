"""Thought-envelope rejections: what is repaired, what stays fatal, what is captured.

Each repair has a positive control (the tolerated shape now validates) and a
negative control (the same class of defect in a form that carries meaning still
fails). Provenance, outreach review and question review are untouched here on
purpose: these tests assert they still reject.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import capabilities
import pytest
import thought_diagnostics
from curiosity import validate_matrix
from inner_loop import MindStore
from inner_runtime import InnerLoop, validate


@pytest.fixture
def mind_root() -> Iterator[Path]:
    # A product data root must not live under the host Hermes home, so mirror
    # test_inner_loop: a private temporary directory beside the user home.
    with tempfile.TemporaryDirectory(dir=Path.home()) as name:
        root = Path(name)
        root.chmod(0o700)
        yield root


def envelope(**overrides: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "thoughts": [{"id": "t1", "kind": "idle", "text": "一次思考", "refs": []}],
        "resolved_questions": [],
        "relevance": [],
        "scheduler_question": None,
        "belief_updates": [],
        "knowledge_gaps": [],
        "outreach_intents": [],
        # mind_governance (release-2 merge) added the eighth list key: a round
        # may shelve a topic with a stated reason. validate() fills it with []
        # silently, so the reference envelope must carry it or the key-set
        # comparison below reports a phantom extra key.
        "shelve_topics": [],
    }
    doc.update(overrides)
    return doc


def text_of(**overrides: Any) -> str:
    return json.dumps(envelope(**overrides), ensure_ascii=False)


def row(belief_id: str, capability_id: str = "c1", score: float = 0.5) -> dict[str, Any]:
    return {"belief_id": belief_id, "capability_id": capability_id, "score": score, "reason": "相关"}


# --- envelope -------------------------------------------------------------


def test_unexpected_envelope_key_is_dropped_and_reported() -> None:
    parsed = validate(text_of(note="内部备注", debug=True), set(), [], [])
    assert "note" not in parsed
    assert "debug" not in parsed
    assert parsed["envelope_dropped"] == ["debug", "note"]
    assert len(parsed["thoughts"]) == 1


def test_unknown_envelope_key_is_never_interpreted() -> None:
    # Fail-closed: an unknown key that looks authoritative is discarded, not read.
    parsed = validate(text_of(admin=True, outreach_override=["x"]), set(), [], [])
    assert parsed["outreach_intents"] == []
    assert "admin" not in parsed
    assert "outreach_override" not in parsed


def test_missing_thoughts_key_is_filled_and_reported() -> None:
    # The tolerant envelope fills an absent "thoughts" key with [] and reports
    # it instead of voiding the round. Meaning-carrying defects (empty text, a
    # non-existent ref, an unknown kind) are still fatal -- see the hard-limit
    # tests in test_thought_envelope_replay.py.
    parsed = validate(json.dumps({"resolved_questions": []}), set(), [], [])
    assert parsed["thoughts"] == []
    assert "thoughts" in parsed["envelope_missing"]
    assert "envelope_retyped" not in parsed


def test_missing_optional_list_key_filled_and_reported() -> None:
    # A missing required list key (relevance) is filled with [] and the round
    # continues with its thought intact; the fill is visible in envelope_missing.
    body = json.dumps(
        {"thoughts": [{"id": "t1", "kind": "idle", "text": "一次思考", "refs": []}]}
    )
    parsed = validate(body, set(), [], [])
    assert parsed["relevance"] == []
    assert "relevance" in parsed["envelope_missing"]
    assert len(parsed["thoughts"]) == 1
    assert parsed["thoughts"][0]["text"] == "一次思考"


def test_envelope_without_k0_requests_is_still_accepted() -> None:
    # Pre-K0 envelopes carry no k0_requests key at all. Absence means "nothing
    # to execute", not a malformed envelope: the round must still validate and
    # get the empty default, with every other key preserved as written.
    body = json.dumps(envelope(), ensure_ascii=False)
    assert "k0_requests" not in body
    parsed = validate(body, set(), [], [])
    assert "envelope_dropped" not in parsed
    assert parsed["k0_requests"] == []
    assert set(parsed) - {"parse_warnings"} == set(envelope()) | {"k0_requests"}
    assert parsed["thoughts"][0]["text"] == "一次思考"


def test_wrong_typed_relevance_is_filled_and_reported() -> None:
    # A list key written as an object is treated exactly like a missing key:
    # coerced to [], the round continues, and the type error is recorded.
    parsed = validate(text_of(relevance={"b1": 1}), set(), [], [])
    assert parsed["relevance"] == []
    assert any(item["key"] == "relevance" for item in parsed["envelope_retyped"])
    assert len(parsed["thoughts"]) == 1


def test_outreach_provenance_still_rejects_invented_ref() -> None:
    intent = {"reason": "提醒", "evidence": ["invented"], "urgency": "low", "needs_response": False}
    with pytest.raises(ValueError, match="Invalid outreach intent or provenance"):
        validate(text_of(outreach_intents=[intent]), set(), [], [])


# --- duplicate JSON key (deliberately NOT repaired) -----------------------


def test_duplicate_json_key_still_rejected() -> None:
    thought = {"id": "t1", "kind": "idle", "text": "一次思考", "refs": []}
    body = text_of()
    last_pairs = json.dumps({"thoughts": [thought]}, ensure_ascii=False)[1:-1]
    duplicated = body.replace(
        json.dumps({"thoughts": [thought]}, ensure_ascii=False)[1:-1],
        last_pairs + ", " + last_pairs,
    )
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        validate(duplicated, set(), [], [])


def test_duplicate_key_is_not_resolved_by_taking_the_last_value() -> None:
    # Both copies are individually valid, so a last-wins parser would accept this.
    body = (
        '{"thoughts": [{"id": "t1", "kind": "idle", "text": "第一次", "refs": []}],'
        ' "thoughts": [{"id": "t1", "kind": "idle", "text": "第二次", "refs": []}],'
        ' "resolved_questions": [], "relevance": [], "scheduler_question": null,'
        ' "belief_updates": [], "knowledge_gaps": [], "outreach_intents": []}'
    )
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        validate(body, set(), [], [])


def test_comma_repair_does_not_rescue_duplicate_keys() -> None:
    # A body with both defects must still fail on the semantic one: repairing the
    # comma may not turn a key collision into an accepted document.
    body = (
        '{"thoughts": [{"id": "t1", "kind": "idle", "text": "第一次", "refs": []}],'
        ' "thoughts": [{"id": "t1", "kind": "idle", "text": "第二次", "refs": []}],'
        ' "resolved_questions": [], "relevance": [], "scheduler_question": null,'
        ' "belief_updates": [], "knowledge_gaps": [] "outreach_intents": []}'
    )
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        validate(body, set(), [], [])


# --- single missing comma ------------------------------------------------


def test_missing_comma_between_members_is_repaired_and_reported() -> None:
    body = text_of().replace('null, "belief_updates"', 'null "belief_updates"')
    assert '"belief_updates"' in body
    parsed = validate(body, set(), [], [])
    assert "envelope_dropped" not in parsed
    expected = envelope()
    # k0_requests is the eighth envelope key: validate() fills it with [] when
    # the model omits it, so an exact key-set comparison must include it.
    assert set(parsed) - {"parse_warnings"} == set(expected) | {"k0_requests"}
    for key in ("resolved_questions", "relevance", "scheduler_question", "belief_updates",
                "knowledge_gaps", "outreach_intents"):
        assert parsed[key] == expected[key]
    assert parsed["thoughts"][0]["text"] == "一次思考"
    assert parsed["thoughts"][0]["id"] == "t1"
    assert [(w["action"], w["count"]) for w in parsed["parse_warnings"]] == [
        ("missing_comma_inserted", 1)
    ]


def test_missing_comma_inside_array_is_repaired_without_losing_members() -> None:
    thought = {"id": "t1", "kind": "idle", "text": "一次思考", "refs": ["ev1", "ev2"]}
    body = text_of(thoughts=[thought]).replace('"ev1", "ev2"', '"ev1" "ev2"')
    parsed = validate(body, {"ev1", "ev2"}, [], [])
    assert parsed["thoughts"][0]["refs"] == ["ev1", "ev2"]
    assert len(parsed["parse_warnings"]) == 1


def test_repair_does_not_bypass_semantic_checks() -> None:
    bad = row("b1", score=0.5)
    body = text_of(relevance=[bad]).replace('0.5, "reason"', '0.5 "reason"').replace(
        "0.5", '"0.5"'
    )
    with pytest.raises(ValueError, match="Invalid relevance"):
        validate(body, set(), [], [], {"b1"})


def test_two_missing_commas_are_not_repaired() -> None:
    body = (
        text_of()
        .replace('null, "belief_updates"', 'null "belief_updates"')
        .replace('[], "knowledge_gaps"', '[] "knowledge_gaps"')
    )
    with pytest.raises(ValueError, match="Expecting ',' delimiter"):
        validate(body, set(), [], [])


def test_truncated_body_is_not_salvaged() -> None:
    body = text_of()
    with pytest.raises(ValueError, match="truncated or has unclosed JSON"):
        validate(body[: len(body) // 2], set(), [], [])


def test_second_json_document_still_rejected() -> None:
    with pytest.raises(ValueError, match="Multiple model JSON documents"):
        validate(text_of() + '\n{"thoughts": []}', set(), [], [])


# --- relevance rows for non-candidates -----------------------------------


def test_off_candidate_relevance_rows_are_dropped_and_reported() -> None:
    parsed = validate(text_of(relevance=[row("b1"), row("b2")]), set(), [], [], {"b1"})
    assert [r["belief_id"] for r in parsed["relevance"]] == ["b1"]
    assert parsed["relevance_dropped"] == {"rows": 1, "beliefs": ["b2"]}


def test_candidate_rows_are_all_kept() -> None:
    parsed = validate(text_of(relevance=[row("b1"), row("b2")]), set(), [], [], {"b1", "b2"})
    assert [r["belief_id"] for r in parsed["relevance"]] == ["b1", "b2"]
    assert "relevance_dropped" not in parsed


def test_without_candidate_set_nothing_is_dropped() -> None:
    # Callers that pass no candidate set keep the strict behaviour.
    parsed = validate(text_of(relevance=[row("b9")]), set(), [], [])
    assert [r["belief_id"] for r in parsed["relevance"]] == ["b9"]


def test_relevance_gate_itself_is_unchanged() -> None:
    context = {"relevance_candidates": [{"belief_id": "b1"}]}
    with pytest.raises(ValueError, match="Relevance belief outside current candidates"):
        validate_matrix([row("b2")], context, [], require_complete=False)


def test_missing_pair_accounting_is_unchanged_after_drop() -> None:
    catalog = [{"id": "c1"}]
    context = {"relevance_candidates": [{"belief_id": "b1"}, {"belief_id": "b2"}]}
    parsed = validate(text_of(relevance=[row("b1")]), set(), catalog, [], {"b1", "b2"})
    assert validate_matrix(parsed["relevance"], context, catalog, require_complete=False) == {
        ("b2", "c1")
    }


# --- diagnostics ---------------------------------------------------------


def diagnostics_root(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    return root


def test_capture_is_inert_without_flag(tmp_path: Path) -> None:
    root = diagnostics_root(tmp_path)
    assert thought_diagnostics.record_rejection(
        root, call_id="c1", round_number=1, field="response", error_type="ValueError",
        reason="Envelope fields", text="{}", context={},
    ) is False
    assert not (root / thought_diagnostics.LOG_NAME).exists()


def test_capture_writes_text_and_reason_when_enabled(tmp_path: Path) -> None:
    root = diagnostics_root(tmp_path)
    (root / thought_diagnostics.FLAG_NAME).write_text("")
    assert thought_diagnostics.record_rejection(
        root,
        call_id="c1",
        round_number=7,
        field="response",
        error_type="ValueError",
        reason="Envelope fields",
        text='{"thoughts": [], "note": "x"}',
        context={"relevance_candidates": [{"belief_id": "b1"}], "beliefs": [{"belief_id": "b2"}]},
    ) is True
    path = root / thought_diagnostics.LOG_NAME
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    lines = path.read_text().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["text"] == '{"thoughts": [], "note": "x"}'
    assert record["reason"] == "Envelope fields"
    assert record["round"] == 7 and record["call_id"] == "c1"
    assert record["context"]["relevance_candidates"]["values"] == ["b1"]
    assert "instructions" not in lines[0]


def test_capture_keeps_only_newest_records(tmp_path: Path) -> None:
    root = diagnostics_root(tmp_path)
    (root / thought_diagnostics.FLAG_NAME).write_text("")
    for index in range(thought_diagnostics.MAX_RECORDS + 5):
        thought_diagnostics.record_rejection(
            root, call_id=f"c{index}", round_number=index, field="response",
            error_type="ValueError", reason="Envelope fields", text="{}", context={},
        )
    lines = (root / thought_diagnostics.LOG_NAME).read_text().splitlines()
    assert len(lines) == thought_diagnostics.MAX_RECORDS == 200
    assert json.loads(lines[0])["call_id"] == "c5"
    assert json.loads(lines[-1])["call_id"] == f"c{thought_diagnostics.MAX_RECORDS + 4}"


def test_capture_failure_never_raises(tmp_path: Path) -> None:
    root = diagnostics_root(tmp_path)
    (root / thought_diagnostics.FLAG_NAME).write_text("")
    (root / thought_diagnostics.LOG_NAME).mkdir()  # unwritable target
    assert thought_diagnostics.record_rejection(
        root, call_id="c1", round_number=1, field="response", error_type="ValueError",
        reason="Envelope fields", text="{}", context={},
    ) is False


# --- wiring through step() ----------------------------------------------


def loop(root: Path, text: str) -> tuple[InnerLoop, MindStore]:
    store = MindStore(root)
    return InnerLoop(store, lambda _prompt: {"text": text}, catalog=capabilities.fixture_catalog()), store


def test_step_commits_thought_despite_unexpected_envelope_key(mind_root: Path) -> None:
    inner, store = loop(mind_root, text_of(note="备注"))
    assert inner.step() is True
    assert len(store.entries("thought")) == 1
    degraded = store.entries("validation_degraded")
    assert [e["payload"]["reason"] for e in degraded] == ["unexpected_envelope_key"]
    assert degraded[0]["payload"]["dropped_keys"] == ["note"]


def test_step_records_repair_and_keeps_thought(mind_root: Path) -> None:
    body = text_of().replace('null, "belief_updates"', 'null "belief_updates"')
    inner, store = loop(mind_root, body)
    assert inner.step() is True
    assert len(store.entries("thought")) == 1
    degraded = store.entries("validation_degraded")
    assert [e["payload"]["reason"] for e in degraded] == ["json_repaired"]
    assert degraded[0]["payload"]["repairs"][0]["count"] == 1


def test_step_captures_rejected_text_when_flag_set(mind_root: Path) -> None:
    body = json.dumps({"thoughts": []})
    (mind_root / thought_diagnostics.FLAG_NAME).write_text("")
    store = MindStore(mind_root)
    inner = InnerLoop(
        store, lambda _prompt: {"text": body}, catalog=capabilities.fixture_catalog()
    )
    assert inner.step() is True
    assert store.entries("thought") == []
    errors = store.entries("validation_error")
    assert [e["payload"]["reason"] for e in errors] == ["Bounded thoughts required"]
    lines = (mind_root / thought_diagnostics.LOG_NAME).read_text().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["text"] == body
    assert os.stat(mind_root / thought_diagnostics.LOG_NAME).st_mode & 0o777 == 0o600
