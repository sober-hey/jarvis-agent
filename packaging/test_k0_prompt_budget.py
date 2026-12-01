"""Prompt budget guard for the K0 self-initiated-work contract.

The round prompt shares one hard byte ceiling (``INNER_CONTEXT_BYTE_LIMIT``) with
the whole context. The largest context fixture we have leaves about 81 bytes of
headroom on the pre-K0 baseline, so any unconditional growth of ``instructions``
turns ``call_model`` into a ``request_exceeds_limit`` error, ``step`` returns
``None`` and the round silently stops thinking.

These tests pin both ends of that seam:

* K0 off (``k0_service is None``, the shipped default) ⇒ the prompt is byte-for-
  byte the baseline prompt, and the fixture context stays at the measured
  baseline size.
* K0 on ⇒ the biggest fixture still fits under the ceiling with >= 200 bytes to
  spare, and the request contract is actually present in the prompt.

pytest style on purpose: everything under packaging/ that was added after the
unittest era is pytest (``test_entity_eval.py``, ``test_thought_format.py``).
"""

from __future__ import annotations

import hashlib
import json
import tempfile
from copy import deepcopy
from pathlib import Path

import pytest

from context_limits import INNER_CONTEXT_BYTE_LIMIT
from inner_loop import MindStore, Record
from inner_runtime import K0_EXECUTION_NOTE, K0_REQUESTS_INSTRUCTIONS, InnerLoop

FIXTURE = json.loads(
    Path(__file__).with_name("test_validation_response_fixture.json").read_text()
)

# Measured on origin/main 00485351 with this exact fixture, K0 wiring absent.
# Kept as a literal lock: if the shipped prompt or the fixture drifts, this pair
# of numbers must be re-derived from the baseline rather than "fixed" to pass.
#
# Re-derived 2026-10-28 for the intentional UTC/local clock note in
# inner_runtime.INSTRUCTIONS (+186 bytes): the round prompt now names the clock
# event's data.local as the only source of Sir's local time. The K0-on bounded
# case below still measures 10339 bytes (261 to spare under 10600), so the note
# is not what pushes a real round over the ceiling; the unbounded fixture is a
# shape fingerprint, not a send path.
#
# Two fields are volatile between processes and unrelated to the prompt:
#   * ``recall_seed`` is a random int, so its decimal width (hence json size)
#     jitters by a byte or two run to run;
#   * ``as_of`` is the wall clock.
# They are pinned to sentinels before measuring, so the byte count is a stable
# fingerprint of the prompt/context shape instead of a coin flip. The pinned
# values are measured identically on origin/main and on the branch.
BASELINE_INSTRUCTIONS_BYTES = 5041
BASELINE_NORMALIZED_CONTEXT_BYTES = 10664
BASELINE_INSTRUCTIONS_SHA256 = (
    "1c6fdbbc6b5cf18b41980f8050a2cd2ca01a68f519987e33457a2b7002c97865"
)
VOLATILE_FIELDS = {"recall_seed": 0, "as_of": "<as_of>"}


class _FakeK0Service:
    """Stand-in for a wired K0TaskService; only its non-None-ness matters here."""


def _make_loop(store: MindStore, catalog: list[Record], raw: dict, k0_service) -> InnerLoop:
    return InnerLoop(
        store,
        lambda _: {"text": json.dumps(raw)},
        catalog=catalog,
        max_rounds=1,
        executor=lambda _: {},
        k0_service=k0_service,
    )


def _catalog() -> list[Record]:
    return [
        {
            "id": f"capability-{n}",
            "name": f"Synthetic source {n}",
            "persona_description": "Synthetic read-only source",
            "call": {},
            "implementation": "senses_read_only",
            "available": True,
            "costs_money": False,
            "security_sensitive": False,
        }
        for n in range(1, 12)
    ]


def _seed(store: MindStore, catalog: list[Record], k0_service) -> tuple[InnerLoop, dict]:
    raw = deepcopy(FIXTURE["response"])
    raw["relevance"] = raw["relevance"][:1]
    loop = _make_loop(store, catalog, raw, k0_service)
    context = loop.context(bounded=False)
    context["events"] = [
        {"id": ref, "payload": {"kind": "conversation", "data": {}}, "source": "sir"}
        for ref in FIXTURE["allowed_refs"]
    ]
    context["pending_observations"] = []
    context["pending_memories"] = []
    context["relevance_candidates"] = store.beliefs()
    context["cached_relevance"] = []
    context["capabilities"] = catalog
    return loop, context


def _add_beliefs(store: MindStore) -> None:
    store.append_belief(
        belief_id="belief-1",
        subject="Synthetic subject",
        attribute="record",
        value="unknown",
        source="inferred",
        confidence=0.1,
        last_verified="2000-01-01T00:00:00+00:00",
        importance=1.0,
    )


def _bytes(context: dict) -> int:
    return len(json.dumps(context, ensure_ascii=False).encode("utf-8"))


def _normalized_bytes(context: dict) -> int:
    pinned = dict(context, **VOLATILE_FIELDS)
    return len(json.dumps(pinned, ensure_ascii=False).encode("utf-8"))


def test_k0_off_prompt_and_context_are_byte_identical_to_baseline():
    """K0 off is the shipped default and must cost exactly zero prompt bytes."""
    catalog = _catalog()
    with tempfile.TemporaryDirectory(prefix="jarvis-k0-budget-", dir=Path.home()) as temp:
        store = MindStore(Path(temp))
        _add_beliefs(store)
        loop, context = _seed(store, catalog, None)

        # The exact scenario that pushed the old unconditional K0 gap over the
        # limit: eleven cached relevance rows on top of the full event set.
        raw = deepcopy(FIXTURE["response"])
        raw["relevance"][0]["score"] = 0.1
        context["cached_relevance"] = [
            {**raw["relevance"][0], "capability_id": c["id"], "score": 0.1}
            for c in catalog
            if c["id"] != raw["relevance"][0]["capability_id"]
        ]

        assert "k0_requests" not in context["instructions"]
        assert K0_EXECUTION_NOTE not in context["instructions"]
        assert len(context["instructions"].encode("utf-8")) == BASELINE_INSTRUCTIONS_BYTES
        digest = hashlib.sha256(context["instructions"].encode("utf-8")).hexdigest()
        assert digest == BASELINE_INSTRUCTIONS_SHA256
        assert _normalized_bytes(context) == BASELINE_NORMALIZED_CONTEXT_BYTES


@pytest.mark.parametrize("governance_present", [False, True])
def test_k0_on_largest_fixture_fits_with_headroom(monkeypatch, governance_present, record_property):
    """With K0 and governance controls, the bounded send context still fits."""
    from inner_runtime import mind_governance

    monkeypatch.setattr(
        mind_governance,
        "view",
        lambda _store: {
            "topic_escalations": [
                {
                    "topic": "gap:" + "x" * 24,
                    "label": "Synthetic topic",
                    "count": 6,
                    "hours": 24,
                    "protected_by": None,
                    "instruction": "Inspect or shelve this topic",
                },
                {
                    "topic": "belief:" + "y" * 32,
                    "label": "Synthetic topic",
                    "count": 5,
                    "hours": 24,
                    "protected_by": None,
                    "instruction": "Inspect or shelve this topic",
                },
                {
                    "topic": "pair:cache+timeout",
                    "label": "Synthetic topic",
                    "count": 4,
                    "hours": 24,
                    "protected_by": None,
                    "instruction": "Inspect or shelve this topic",
                },
            ],
            "k0_feedback": {
                "turn": {"turn_id": "b" * 32, "round_index": 1},
                "requests": [{
                    "turn_id": "b" * 32,
                    "job_id": "c" * 32,
                    "kind": "sandbox.exec",
                    "state": "refused",
                    "error_code": "E_REFUSED",
                    "detail": "Synthetic refusal detail",
                    "round_index": 1,
                    "seq": 1,
                    "at": "2026-11-01T05:00:00+00:00",
                    "age_minutes": 1,
                }],
                "results": [],
            },
        } if governance_present else {},
    )
    catalog = _catalog()
    with tempfile.TemporaryDirectory(prefix="jarvis-k0-budget-", dir=Path.home()) as temp:
        store = MindStore(Path(temp))
        _add_beliefs(store)
        loop = _make_loop(store, catalog, deepcopy(FIXTURE["response"]), _FakeK0Service())

        # Seed a relevance cache the way curiosity would, so the bounded context
        # exercises the cached-matrix path (the biggest fixture) and not a trimmed
        # toy.
        from curiosity import fingerprint

        probe = loop.context(bounded=False)
        live_catalog = loop.context_catalog(probe)
        belief = store.beliefs()[0]
        rows = [
            {
                "belief_id": belief["belief_id"],
                "capability_id": capability["id"],
                "score": 0.1,
                "reason": "Synthetic source relevance explanation",
            }
            for capability in live_catalog
        ]
        store.append(
            "relevance_cache",
            {"fingerprint": fingerprint(belief, live_catalog), "rows": rows},
            source="curiosity",
        )

        context = loop.context()

        assert K0_REQUESTS_INSTRUCTIONS in context["instructions"]
        note_bytes = len(K0_EXECUTION_NOTE.encode("utf-8"))
        assert note_bytes <= 200
        assert (
            len(K0_REQUESTS_INSTRUCTIONS.encode("utf-8"))
            - len(K0_REQUESTS_INSTRUCTIONS.removeprefix(K0_EXECUTION_NOTE).encode("utf-8"))
            == note_bytes
        )
        note = "topic_escalations.topic、k0_feedback.turn_id/job_id 非证据"
        assert (note in context["instructions"]) == governance_present
        assert context["cached_relevance"], "cached-matrix path must be exercised"
        size = _bytes(context)
        record_property("governance_present", governance_present)
        record_property("context_bytes", size)
        record_property("headroom_bytes", INNER_CONTEXT_BYTE_LIMIT - size)
        assert size + 200 <= INNER_CONTEXT_BYTE_LIMIT, (size, INNER_CONTEXT_BYTE_LIMIT)
