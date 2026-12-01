"""Presented governance IDs are control metadata, never thought evidence."""

from __future__ import annotations

import json
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from inner_loop import MindStore
from inner_runtime import InnerLoop, validate

# Redacted structure of the two production contexts (rounds 8825/8826).
# Only three canonical event IDs were allowed; governance IDs survived trimming.
EVENT = "a" * 32
TURN = "b" * 32
JOB = "c" * 32
GAP = "gap:" + "d" * 24
BELIEF = "belief:" + "e" * 32
PAIR = "pair:cache+timeout"


def context() -> dict[str, Any]:
    return {
        "events": [{"id": EVENT, "payload": {"kind": "time", "data": {}}}],
        "thoughts": [], "memories": [], "beliefs": [], "recent_thoughts": [],
        "recalled": [], "pending_observations": [], "relevance_candidates": [],
        "pending_memories": [], "capabilities": [], "unresolved_questions": [],
        "cached_relevance": [], "as_of": "2026-11-01T05:00:00+00:00",
        "topic_escalations": [{"topic": GAP}, {"topic": BELIEF}, {"topic": PAIR}],
        "k0_feedback": {
            "turn": {"turn_id": TURN, "round_index": 1},
            "requests": [{"turn_id": TURN, "job_id": JOB, "state": "refused"}],
            "results": [{"turn_id": TURN, "job_id": JOB}],
            "late_results": [{"turn_id": TURN, "job_id": JOB}],
        },
    }


def body(refs: list[object]) -> str:
    return json.dumps({
        "thoughts": [{"id": "t1", "kind": "plan", "text": "Inspect the pending work", "refs": refs, "question": None}],
        "resolved_questions": [], "relevance": [], "scheduler_question": None,
        "belief_updates": [], "knowledge_gaps": [], "outreach_intents": [],
        "k0_requests": [], "shelve_topics": [],
    })


def parse(text: str, supplied: dict[str, Any]) -> dict[str, Any]:
    # The fallback makes the same regression runnable against 503dcbdf as a
    # real negative control: the original provenance gate must turn it red.
    kwargs = {}
    if hasattr(InnerLoop, "non_evidence_refs"):
        kwargs["non_evidence_refs"] = InnerLoop.non_evidence_refs(supplied)
    return validate(text, InnerLoop.outreach_refs(supplied), [], [], set(), **kwargs)


def production_control_context() -> dict[str, Any]:
    """Redacted common shape of failed calls 8892/8900/8904/8905/8906."""
    supplied = context()
    supplied["topic_escalations"] = [
        {"topic": topic, "label": "Synthetic topic", "count": 6, "hours": 24,
         "protected_by": None, "instruction": "Inspect or shelve this topic"}
        for topic in (GAP, BELIEF, "belief:" + "f" * 32)
    ]
    supplied["k0_feedback"] = {
        "turn": {"turn_id": TURN, "round_index": 1},
        "requests": [{"turn_id": TURN, "round_index": 1, "kind": "sandbox.exec",
                      "state": "refused", "detail": "Synthetic refusal", "seq": 1,
                      "at": supplied["as_of"], "age_minutes": 1}],
        "results": [],
    }
    return supplied


def test_governance_control_ids_are_explicitly_non_evidence_in_context_prompt(monkeypatch) -> None:
    supplied = production_control_context()
    with tempfile.TemporaryDirectory(dir=Path.home()) as name:
        root = Path(name)
        root.chmod(0o700)
        loop = InnerLoop(MindStore(root), lambda _: {}, catalog=[])
        monkeypatch.setattr(
            "inner_runtime.mind_governance.view",
            lambda _: {
                "topic_escalations": supplied["topic_escalations"],
                "k0_feedback": supplied["k0_feedback"],
            },
        )
        prompt = loop.context()["instructions"]

    assert "topic_escalations.topic" in prompt
    assert "k0_feedback.turn_id/job_id" in prompt
    assert "非证据" in prompt
    assert "refs 写真实支持来源" in prompt
    assert "无据用 idle 空 refs" in prompt
    clock_scope_present = "时钟事件只能支撑关于时间的判断，不能作议题或执行结果的依据" in prompt
    assert clock_scope_present, "CONTROL_CLOCK_SCOPE_SENTENCE_MISSING"


def test_prompt_omits_governance_guidance_without_control_items(monkeypatch) -> None:
    with tempfile.TemporaryDirectory(dir=Path.home()) as name:
        root = Path(name)
        root.chmod(0o700)
        loop = InnerLoop(MindStore(root), lambda _: {}, catalog=[])
        monkeypatch.setattr("inner_runtime.mind_governance.view", lambda _: {})
        prompt = loop.context()["instructions"]

    assert "topic_escalations.topic" not in prompt


@pytest.mark.parametrize("ref", [GAP, BELIEF, PAIR, TURN, JOB])
def test_presented_governance_refs_do_not_void_grounded_thought(ref: str) -> None:
    supplied = context()
    before = deepcopy(supplied)
    allowed = InnerLoop.outreach_refs(supplied)
    assert ref not in allowed
    parsed = parse(body([EVENT, ref]), supplied)
    assert parsed["thoughts"][0]["refs"] == [EVENT]
    assert supplied == before
    assert InnerLoop.outreach_refs(supplied) == allowed
    assert parsed["ref_normalizations"] == [{
        "thought_id": "t1", "action": "refs_removed",
        "reason": "context_control_id_not_evidence", "count": 1,
    }]


@pytest.mark.parametrize("section", ["turn", "requests", "results", "late_results"])
def test_each_feedback_section_supplies_exact_control_ids(section: str) -> None:
    supplied = context()
    supplied["k0_feedback"] = {section: supplied["k0_feedback"][section]}
    parsed = parse(body([EVENT, TURN]), supplied)
    assert parsed["thoughts"][0]["refs"] == [EVENT]


@pytest.mark.parametrize("ref", ["gap:not-presented", "belief:not-presented", "pair:not-presented", "f" * 32, "unknown:private-value"])
def test_unknown_refs_still_reject(ref: str) -> None:
    with pytest.raises(ValueError, match="^Invalid thought provenance$"):
        parse(body([EVENT, ref]), context())


def test_nested_arbitrary_metadata_is_not_a_control_id() -> None:
    supplied = context()
    supplied["k0_feedback"]["requests"][0]["params"] = {"turn_id": "private-unknown"}
    with pytest.raises(ValueError, match="^Invalid thought provenance$"):
        parse(body([EVENT, "private-unknown"]), supplied)


def test_citable_id_also_in_governance_keeps_evidence() -> None:
    supplied = context()
    supplied["topic_escalations"][0]["topic"] = EVENT
    assert parse(body([EVENT]), supplied)["thoughts"][0]["refs"] == [EVENT]


def test_production_round_shape_drops_all_thoughts_without_evidence() -> None:
    supplied = production_control_context()
    response = json.loads(body([]))
    response["thoughts"] = [
        {"id": "t1", "kind": "inference", "text": "Synthetic", "refs": [GAP, TURN], "question": None},
        {"id": "t2", "kind": "plan", "text": "Synthetic", "refs": [TURN, "t1"], "question": None},
        {"id": "t3", "kind": "review", "text": "Synthetic", "refs": [BELIEF, "belief:" + "f" * 32], "question": None},
    ]
    parsed = parse(json.dumps(response), supplied)

    assert parsed["thoughts"] == []
    assert sum(row["count"] for row in parsed["ref_normalizations"]) == 5
    assert len(parsed["validation_degradations"]) == 3
    assert [row["reason"] for row in parsed["validation_degradations"]] == [
        "missing_evidence", "unsupported_dependency", "missing_evidence",
    ]
    assert InnerLoop.outreach_refs(supplied) == {EVENT}


def test_production_shaped_control_only_thoughts_are_still_isolated() -> None:
    supplied = production_control_context()
    parsed = parse(body([GAP]), supplied)
    assert parsed["thoughts"] == []
    assert parsed["ref_normalizations"] == [{
        "thought_id": "t1", "action": "refs_removed",
        "reason": "context_control_id_not_evidence", "count": 1,
    }]
    assert parsed["validation_degradations"] == [{
        "thought_id": "t1", "kind": "plan", "action": "dropped",
        "reason": "missing_evidence",
    }]
    assert InnerLoop.outreach_refs(supplied) == {EVENT}


def test_control_only_refs_use_existing_missing_evidence_isolation() -> None:
    parsed = parse(body([TURN]), context())
    assert parsed["thoughts"] == []
    assert parsed["validation_degradations"][0]["reason"] == "missing_evidence"


def test_step_passes_exact_presented_ids_and_preserves_grounded_thought(monkeypatch) -> None:
    with tempfile.TemporaryDirectory(dir=Path.home()) as name:
        root = Path(name)
        root.chmod(0o700)
        store = MindStore(root)
        loop = InnerLoop(store, lambda _: {}, catalog=[])
        supplied = context()
        call = store.append("model_call", {"context": supplied, "phase": "thought", "round": 1}, source="test")
        monkeypatch.setattr(loop, "context", lambda: supplied)
        monkeypatch.setattr(loop, "call_model", lambda *args: {"call_id": call["id"], "text": body([EVENT, GAP, TURN])})
        assert loop.step()
        assert not store.entries("validation_error"), [r["payload"] for r in store.entries("validation_error")]
        assert store.entries("thought")[-1]["refs"] == [EVENT]
        assert store.entries("ref_normalized")[-1]["payload"]["details"][0]["count"] == 2


def test_rejected_ref_diagnostics_count_safe_categories_only() -> None:
    refs: list[object] = [
        EVENT, "gap:private-value", "gap:other-private-value", "belief:private-value",
        "memory:private-value", "mind:entries:private-value", "t4", "f" * 32,
        "sensitive-prefix:private-value", "private-free-text", 42, {"private": "body"},
    ]
    with pytest.raises(ValueError, match="^Invalid thought provenance$") as caught:
        parse(body(refs), context())
    assert caught.value.rejected_ref_prefixes == {
        "gap:": 2, "belief:": 1, "memory:": 1, "mind:entries:": 1,
        "local_thought_id": 1, "hex32": 1, "unknown_string": 2, "non_string": 2,
    }
    assert str(caught.value) == "Invalid thought provenance"
    assert "private" not in json.dumps(vars(caught.value))


def test_step_logs_ref_categories_without_ref_values(monkeypatch) -> None:
    with tempfile.TemporaryDirectory(dir=Path.home()) as name:
        root = Path(name)
        root.chmod(0o700)
        store = MindStore(root)
        loop = InnerLoop(store, lambda _: {}, catalog=[])
        supplied = context()
        call = store.append("model_call", {"context": supplied, "phase": "thought", "round": 1}, source="test")
        monkeypatch.setattr(loop, "context", lambda: supplied)
        monkeypatch.setattr(loop, "call_model", lambda *args: {
            "call_id": call["id"], "text": body([EVENT, "gap:private-value", "opaque:private-value"]),
        })
        assert loop.step()
        payload = store.entries("validation_error")[-1]["payload"]
        assert payload["rejected_ref_prefixes"] == {"gap:": 1, "unknown_string": 1}
        assert payload["reason"] == "Invalid thought provenance"
        assert payload["error_type"] == "ValueError"
        assert "private" not in json.dumps(payload)
        assert not store.entries("thought")


def test_control_ids_never_become_outreach_evidence() -> None:
    supplied = context()
    doc = json.loads(body([EVENT, TURN]))
    doc["outreach_intents"] = [{
        "reason": "send grounded update", "evidence": [TURN],
        "urgency": "normal", "needs_response": False,
    }]
    with pytest.raises(ValueError):
        parse(json.dumps(doc), supplied)


def test_offline_metrics_and_quota_match_live_control_ref_handling() -> None:
    from context_metrics import classify_outcome
    from replay_quota import evaluate

    supplied = context()
    text = body([EVENT, GAP, TURN])
    report = classify_outcome(text, context=supplied)
    assert report["tolerant_usable"]
    assert report["full_round_accepted"]
    quota = evaluate(text, supplied)
    assert quota["validate_pass"]
    assert quota["effective"]
    assert quota["invalid_thought_provenance"] == 0


def test_export_replay_matches_live_control_ref_handling() -> None:
    import importlib.util
    import sqlite3

    script = Path(__file__).resolve().parents[1] / "scripts" / "export_mind_stats.py"
    spec = importlib.util.spec_from_file_location("provenance_export", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE entries(id TEXT, category TEXT, payload TEXT)")
        db.execute("INSERT INTO entries VALUES (?, ?, ?)",
                   ("call", "model_call", json.dumps({"context": context()})))
        assert module.replay_response(db, {"call_id": "call", "text": body([EVENT, GAP, TURN])}) == {"status": "passed"}


def test_earlier_local_id_also_in_control_metadata_is_preserved() -> None:
    supplied = context()
    supplied["topic_escalations"].append({"topic": "t1"})
    doc = json.loads(body([EVENT]))
    doc["thoughts"].append({"id": "t2", "kind": "review", "text": "Review the first step", "refs": ["t1"], "question": None})
    parsed = parse(json.dumps(doc), supplied)
    assert parsed["thoughts"][1]["refs"] == ["t1"]
    assert "ref_normalizations" not in parsed
