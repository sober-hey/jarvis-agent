"""Offline allocation behavior and the three regression mutation targets."""
import json
import logging
import os
import subprocess
import types
from copy import deepcopy
from pathlib import Path

import pytest

import inner_runtime as runtime
from context_limits import context_trim_mode


# Every byte assertion in this file was calibrated against the 16000-byte inner
# ceiling documented in context_limits.py (2026-10-29). The live ceiling was
# raised to 48000 on 2026-11-18 by owner decision (same record), so these
# fixtures stopped reaching it: nothing is over budget any more, v1 and v2 both
# return every row, and every trimming branch below stops executing. Pin the
# ceiling to the size the fixtures were written for - the behavioural
# assertions stay byte-for-byte unchanged. test_context_budget pins the older
# 10600 fixtures the same way.
TRIM_FIXTURE_LIMIT = 16000


@pytest.fixture(autouse=True)
def pinned_trim_budget(monkeypatch):
    monkeypatch.setattr("inner_runtime.INNER_CONTEXT_BYTE_LIMIT", TRIM_FIXTURE_LIMIT)
    monkeypatch.setattr("replay_quota.INNER_CONTEXT_BYTE_LIMIT", TRIM_FIXTURE_LIMIT)



def size(value):
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def row(identity, count):
    return {"id": identity, "text": "x" * count}


def base():
    return {"instructions": "x" * 7000, "events": [], "capabilities": [],
            "beliefs": [], "pending_observations": [], "relevance_candidates": []}


def run(context, monkeypatch, mode):
    monkeypatch.setenv("JARVIS_CONTEXT_TRIM", mode)
    return runtime.bound_context(context)


def test_v2_returns_unused_sense_share(monkeypatch):
    context = base()
    context["thoughts"] = [row(str(i), 400) for i in range(25)]
    context["daemon_pending_senses"] = [{"id": "sense", "source": "health"}]
    context["events"] = [{"id": "sense", "payload": {"kind": "health"}}]
    original = deepcopy(context)
    v1 = run(context, monkeypatch, "v1")
    v2 = run(context, monkeypatch, "v2")
    assert len(v2["thoughts"]) >= len(v1["thoughts"]) + 4
    assert v2["daemon_pending_senses"] == context["daemon_pending_senses"]
    assert v2["events"] == context["events"]
    assert size(v2) + 256 <= runtime.INNER_CONTEXT_BYTE_LIMIT
    assert context == original


def test_v2_selects_all_columns_by_density(monkeypatch):
    context = base()
    for key in ("recalled", "sir_memory", "thoughts", "recent_thoughts", "lessons"):
        context[key] = [row(str(i), 40) for i in range(8)]
    context["beliefs"] = [{"belief_id": str(i), "statement": "x" * 40} for i in range(8)]
    result = run(context, monkeypatch, "v2")
    assert all(result[key] for key in ("recalled", "beliefs", "sir_memory", "thoughts", "recent_thoughts", "lessons"))
    assert size(result) + 256 <= runtime.INNER_CONTEXT_BYTE_LIMIT


#: The production hotfix this release was built on. v1 must still be that code
#: apart from the oversized-instructions fallback (rrel15 medium).
HOTFIX_BASELINE = "1f490ee8"


def pinned_bound_context(sha):
    """bound_context of a pinned commit, executed as its own module."""
    source = subprocess.check_output(
        ["git", "-c", f"safe.directory={Path(__file__).parents[1]}",
         "show", f"{sha}:packaging/inner_runtime.py"],
        cwd=Path(__file__).parents[1], text=True,
    )
    old_module = types.ModuleType(f"pinned_inner_runtime_{sha}")
    exec(compile(source, f"<{sha}-independent-module>", "exec"), old_module.__dict__)
    return old_module.__dict__["bound_context"]


def encode(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def test_v1_matches_hotfix_baseline_source_byte_for_byte(monkeypatch):
    """The default path is compared with the actual pinned source, not a clone."""
    context = base()
    context["recalled"] = [row("r0", 240), row("r1", 160)]
    context["beliefs"] = [{"belief_id": "b0", "statement": "x" * 180,
                            "attention": {"status": "awaiting_sir"}}]
    context["thoughts"] = [row(str(i), 420) for i in range(20)]
    context["events"] = [{"id": "clock", "payload": {"kind": "time"}},
                          {"id": "sense", "payload": {"kind": "health"}}]
    context["daemon_pending_senses"] = [{"id": "sense", "source": "health"}]
    monkeypatch.setenv("JARVIS_CONTEXT_TRIM", "v1")
    expected = pinned_bound_context(HOTFIX_BASELINE)(deepcopy(context), reserved_bytes=256)
    actual = runtime.bound_context(deepcopy(context), reserved_bytes=256)
    assert encode(actual) == encode(expected)


def test_v1_governance_trim_order_matches_hotfix_baseline(monkeypatch):
    """topic_escalations -> findings -> oldest results -> k0_feedback, as in 1f490ee8."""
    context = base()
    context["instructions"] = "x" * 12000
    context["topic_escalations"] = [{"topic": f"t{i}", "reason": "y" * 300} for i in range(3)]
    context["findings"] = [{"issue": "y" * 400, "fix": "z" * 200} for i in range(3)]
    context["k0_feedback"] = {"turn_id": "turn", "results": [
        {"job_id": f"j{i}", "redteam": {"findings": [{"issue": "y" * 300, "fix": "z" * 300}]}}
        for i in range(2)]}
    context["thoughts"] = [row(str(i), 200) for i in range(6)]
    original = deepcopy(context)
    monkeypatch.setenv("JARVIS_CONTEXT_TRIM", "v1")
    expected = pinned_bound_context(HOTFIX_BASELINE)(deepcopy(context), reserved_bytes=256)
    actual = runtime.bound_context(deepcopy(context), reserved_bytes=256)
    assert encode(actual) == encode(expected)
    # The hotfix order is visible in the result, not only in the source.
    omitted = actual["context_omitted"]
    assert omitted.get("topic_escalations", 0) >= len(context["topic_escalations"]) - 1
    assert len(actual.get("topic_escalations") or []) <= 1
    assert context == original


def test_only_the_oversized_instructions_case_differs_from_the_hotfix(monkeypatch):
    """The single intentional behaviour change: cut the tail instead of raising."""
    context = base()
    context["instructions"] = runtime.INSTRUCTIONS + "\n" + "y" * 30000
    monkeypatch.setenv("JARVIS_CONTEXT_TRIM", "v1")
    with pytest.raises(ValueError, match="Required context exceeds"):
        pinned_bound_context(HOTFIX_BASELINE)(deepcopy(context), reserved_bytes=256)
    result = runtime.bound_context(deepcopy(context), reserved_bytes=256)
    assert size(result) + 256 <= runtime.INNER_CONTEXT_BYTE_LIMIT
    # The cut is announced, and it keeps the fixed JSON contract at the head.
    assert result["instructions"].endswith(runtime.INSTRUCTIONS_TRUNCATION_NOTICE)
    assert result["instructions"].startswith(runtime.INSTRUCTIONS[:400])
    assert "只返回 JSON" in result["instructions"]
    # Bytes, not a row count, and not mixed into the "instructions" column.
    assert result["context_omitted"]["instructions_bytes"] > 0
    assert "instructions" not in result["context_omitted"]


def test_truncated_prompt_drops_the_rounds_k0_requests():
    """A cut prompt lost the K0 whitelist, so nothing it wrote may execute."""
    request = {"kind": "sandbox.exec", "params": {"argv": ["pwd"]}, "reason": "确认隔离执行可用"}
    text = json.dumps({"k0_requests": [request]})
    allowed = runtime.validate(text, set(), [], [], k0_allowed=True)
    assert allowed["k0_requests"] == [request] and "k0_requests_dropped" not in allowed
    dropped = runtime.validate(text, set(), [], [], k0_allowed=False)
    assert dropped["k0_requests"] == []
    assert dropped["k0_requests_dropped"] == [{"reason": "prompt_truncated"}]


def test_v1_default_unknown_and_shadow_byte_identity(monkeypatch, caplog):
    context = base()
    context["recalled"] = [row(str(i), 400) for i in range(10)]
    context["thoughts"] = [row(str(i), 400) for i in range(20)]
    expected = run(context, monkeypatch, "v1")
    monkeypatch.delenv("JARVIS_CONTEXT_TRIM")
    assert context_trim_mode() == "v1"
    assert json.dumps(runtime.bound_context(context)) == json.dumps(expected)
    assert json.dumps(run(context, monkeypatch, "unknown")) == json.dumps(expected)
    with caplog.at_level(logging.INFO, logger="inner_runtime"):
        result = run(context, monkeypatch, "shadow")
    assert json.dumps(result) == json.dumps(expected)
    assert "context_trim_shadow" in caplog.text
    assert context["instructions"] not in caplog.text


def test_v2_senses_yield_before_clock_and_waiting(monkeypatch):
    context = base()
    context["instructions"] = "x" * 12000
    clock = {"id": "clock", "payload": {"kind": "time"}}
    context["beliefs"] = [{"belief_id": "waiting", "statement": "x" * 100,
                           "attention": {"status": "awaiting_sir"}}]
    context["daemon_pending_senses"] = [row("sense", 300)]
    context["events"] = [clock, {"id": "sense", "text": "x" * 300,
                                 "payload": {"kind": "health"}}]
    result = run(context, monkeypatch, "v2")
    assert clock in result["events"]
    assert result["beliefs"] == context["beliefs"]
    assert result["daemon_pending_senses"] == context["daemon_pending_senses"]
    assert result["events"] == context["events"]
    assert "daemon_pending_senses" not in result.get("context_omitted", {})


def test_v2_refill_allows_new_pending_candidate(monkeypatch):
    context = base()
    context["recalled"] = [row(str(i), 300) for i in range(5)]
    context["thoughts"] = [row("large", 9000)]
    context["pending_memories"] = [{"origin_id": "new", "text": "public"}]
    context["relevance_candidates"] = [{"belief_id": "new", "pending": True}]
    result = run(context, monkeypatch, "v2")
    assert result["recalled"] == context["recalled"]


def test_v2_capability_budget_and_cached_projection(monkeypatch):
    import capabilities

    context = base()
    template = capabilities.fixture_catalog()[0]
    context["capabilities"] = [{**deepcopy(template), "id": f"cap-{i}"} for i in range(45)]
    context["cached_relevance"] = [{"capability_id": c["id"], "score": 0.2}
                                   for c in context["capabilities"]]
    context["thoughts"] = [row(str(i), 100) for i in range(30)]
    result = run(context, monkeypatch, "v2")
    budget = max(0, runtime.INNER_CONTEXT_BYTE_LIMIT - size(context["instructions"]) - 256 - 1600)
    assert size(result["capabilities"]) <= budget
    advertised = {c["id"] for c in result["capabilities"]}
    assert {r["capability_id"] for r in result["cached_relevance"]} <= advertised
    assert size(result) + 256 <= runtime.INNER_CONTEXT_BYTE_LIMIT
    assert context["capabilities"][0] == {**template, "id": "cap-0"}


@pytest.mark.skipif(os.environ.get("JARVIS_SERVER_GATE") != "1", reason="receipt integration runs in server gate")
class TestV2SenseReceiptIntegration:
    def test_omitted_senses_keep_delivery_budget(self, monkeypatch):
        # Reuse the existing real Wiring/SQLite receipt assertion without
        # copying its implementation or changing the pre-existing v1 test.
        from test_senses_waste import SenseWasteTests

        monkeypatch.setenv("JARVIS_CONTEXT_TRIM", "v2")
        case = SenseWasteTests("test_byte_budget_keeps_health_senses_first_and_counts_the_rest")
        case.setUp()
        try:
            health, routine = case.bulky_senses()
            raw = case.raw_context()
            first = raw["daemon_pending_senses"][0]
            context = base()
            context["daemon_pending_senses"] = [first]
            context["events"] = [event for event in raw["events"] if event["id"] == first["id"]]
            result = runtime.bound_context(context)
            assert result["daemon_pending_senses"] == [first]
            assert result["events"] == context["events"]
            case.wiring.finish_round(result["daemon_pending_senses"], success=False,
                                     error_type="InvalidOrUnavailableThought:Envelope fields")
            assert case.retry_row(first["id"])[0] == 1
            for identity in set(health + routine) - {first["id"]}:
                with case.wiring.connect() as db:
                    assert db.execute("SELECT 1 FROM sense_retry WHERE event_id=?", (identity,)).fetchone() is None
        finally:
            case.tearDown()
            case.doCleanups()


def density_fixture():
    context = base()
    context["instructions"] = "x" * 10000
    context["recalled"] = [row(str(i), 80) for i in range(8)]
    context["beliefs"] = [{"belief_id": str(i), "statement": "x" * 80} for i in range(45)]
    context["sir_memory"] = [row(str(i), 80) for i in range(8)]
    context["relevance_candidates"] = [{"belief_id": "large", "text": "x" * 4096}]
    return context


def test_density_retains_memories(monkeypatch):
    result = run(density_fixture(), monkeypatch, "v2")
    assert all(len(result[key]) >= 3 for key in ("recalled", "beliefs", "sir_memory"))
    assert size(result) + 256 <= 16000


def test_new_evidence_unit_hard(monkeypatch):
    context = base()
    context["instructions"] = "x" * 10000
    context["beliefs"] = [{"belief_id": "other", "statement": "small"},
                            {"belief_id": "linked", "statement": "x" * 1000}]
    context["relevance_candidates"] = [{"belief_id": "other", "text": "small"},
                                       {"belief_id": "linked", "text": "x" * 2000}]
    context["recalled"] = [row(str(i), 100) for i in range(30)]
    context["pending_memories"] = [{"origin_id": "other", "text": "small"},
                                    {"origin_id": "linked", "text": "x" * 100}]
    context["pending_observations"] = [
        {"id": "first", "source": "sir", "payload": {
            "kind": "conversation", "data": {"belief_id": "other"}}},
        {"id": "new", "source": "sir", "payload": {
            "kind": "conversation", "data": {"belief_id": "linked"}}}]
    context["thoughts"] = [row(str(i), 1000) for i in range(30)]
    result = run(context, monkeypatch, "v2")
    for key in ("beliefs", "relevance_candidates", "pending_memories", "pending_observations"):
        assert result[key] == context[key]


def test_identity_order_and_omitted(monkeypatch):
    context = {"instructions": "x" * 7000, "relevance_candidates": [
        {"belief_id": "same", "text": "x" * 300}],
        "beliefs": [{"belief_id": "same", "statement": "x" * 300}],
        "recalled": [row("huge", 20000)], "capabilities": []}
    result = run(context, monkeypatch, "v2")
    assert len(result["relevance_candidates"]) == len(result["beliefs"]) == 1
    assert result["context_omitted"]["recalled"] == 1


def test_shadow_bounded_and_write_failure_nonfatal(monkeypatch):
    import replay_quota
    replay_quota.CONTEXT_SHADOW_METRICS.clear()
    context = base()
    expected = run(context, monkeypatch, "v1")
    for _ in range(70):
        assert run(context, monkeypatch, "shadow") == expected
    assert len(replay_quota.CONTEXT_SHADOW_METRICS) == 64
    metrics = replay_quota.CONTEXT_SHADOW_METRICS[-1]
    assert all(key in metrics for key in ("v1_ms", "v2_ms", "v1_column_bytes", "v2_column_bytes"))
    def fail(*args, **kwargs):
        raise OSError("PRIVATE not logged")
    logger = logging.getLogger("inner_runtime")
    monkeypatch.setattr(logger, "info", fail)
    monkeypatch.setattr(logger, "warning", fail)
    assert run(context, monkeypatch, "shadow") == expected


def test_final_overflow_evicts_lowest_density_atomic_unit(monkeypatch):
    import replay_quota
    context = base()
    context["events"] = [{"id": "clock", "payload": {"kind": "time"}}]
    context["beliefs"] = [{"belief_id": "linked", "statement": "b" * 4500}]
    context["relevance_candidates"] = [{"belief_id": "linked", "text": "c" * 4500}]
    context["sir_memory"] = [row("valuable", 1000)]
    original = deepcopy(context)
    actual_size = replay_quota.size
    monkeypatch.setattr(replay_quota, "size", lambda value: 1 if isinstance(value, dict)
                        and ("statement" in value or "text" in value) else actual_size(value))
    result = run(context, monkeypatch, "v2")
    assert result["beliefs"] == result["relevance_candidates"] == []
    assert result["sir_memory"] == context["sir_memory"]
    assert result["events"] == context["events"]
    assert result["context_omitted"]["beliefs"] == 1
    assert result["context_omitted"]["relevance_candidates"] == 1
    assert size(result) + 256 <= 16000
    assert context == original


def test_final_overflow_preserves_hard_unit_before_optional(monkeypatch):
    import replay_quota
    context = base()
    context["beliefs"] = [{"belief_id": "waiting", "statement": "w" * 5000,
                           "attention": {"status": "awaiting_sir"}}]
    context["sir_memory"] = [row("optional", 5000)]
    actual_size = replay_quota.size
    monkeypatch.setattr(replay_quota, "size", lambda value: 1 if isinstance(value, dict)
                        and ("statement" in value or "text" in value) else actual_size(value))
    result = run(context, monkeypatch, "v2")
    assert result["beliefs"] == context["beliefs"]
    assert result["sir_memory"] == []
    assert size(result) + 256 <= 16000


def test_final_hard_overflow_returns_v1_and_numeric_metric(monkeypatch):
    import replay_quota
    context = base()
    context["beliefs"] = [{"belief_id": "waiting", "statement": "w" * 10000,
                           "attention": {"status": "awaiting_sir"}}]
    expected = run(context, monkeypatch, "v1")
    actual_size = replay_quota.size
    monkeypatch.setattr(replay_quota, "size", lambda value: 1 if isinstance(value, dict)
                        and "statement" in value else actual_size(value))
    replay_quota.CONTEXT_TRIM_FALLBACK_METRICS.clear()
    assert run(context, monkeypatch, "v2") == expected
    metric = replay_quota.CONTEXT_TRIM_FALLBACK_METRICS[-1]
    assert metric["v1_fallback"] == 1
    assert metric["v2_final_bytes"] + 256 > 16000
    assert all(isinstance(value, int) for value in metric.values())


def test_serialization_calls_bounded(monkeypatch):
    import replay_quota
    original = replay_quota.size
    counts = []
    for count in (100, 200):
        context = base()
        context["thoughts"] = [row(str(i), 80) for i in range(count)]
        calls = []
        def measured(value):
            calls.append(value)
            return original(value)
        with monkeypatch.context() as patch:
            patch.setattr(replay_quota, "size", measured)
            run(context, patch, "v2")
        # N rows, instructions twice, fixed/skeleton, final envelope.
        assert len(calls) <= count + 6
        counts.append(len(calls))
    assert counts[1] - counts[0] == 100


def test_v2_no_hard_floor_and_required_overflow(monkeypatch):
    context = base()
    context["recalled"] = [row("huge", 20000)]
    result = run(context, monkeypatch, "v2")
    assert result["recalled"] == []
    context["instructions"] = "x" * 17000
    for mode in ("v1", "v2", "shadow"):
        result = run(deepcopy(context), monkeypatch, mode)
        assert size(result) + 256 <= runtime.INNER_CONTEXT_BYTE_LIMIT


def test_hotfix_required_context_fixture_never_raises(monkeypatch):
    """The hotfix's required-item fixture fits under every trim switch."""
    from test_context_budget import ALGORITHM_LIMIT, stalled_context

    monkeypatch.setattr(runtime, "INNER_CONTEXT_BYTE_LIMIT", ALGORITHM_LIMIT)
    import replay_quota
    monkeypatch.setattr(replay_quota, "INNER_CONTEXT_BYTE_LIMIT", ALGORITHM_LIMIT)
    context = stalled_context()
    for mode in ("v1", "v2", "shadow"):
        result = run(deepcopy(context), monkeypatch, mode)
        assert size(result) + 256 <= ALGORITHM_LIMIT


def test_hotfix_fixture_under_v2_really_attempts_the_density_path(monkeypatch):
    """v2 must be measured through density_context, not skipped by a stale limit.

    rrel15 medium: density_context re-imported INNER_CONTEXT_BYTE_LIMIT into a
    local name, so patching it was shadowed. This fixture's perception catalog is
    indivisible and does not fit the algorithm limit, so the *designed* outcome is
    a ValueError there and the hotfix baseline behind it -- what the test nails is
    that density is actually reached (and that it is density, not silence, that
    decides), while test_density_context_reads_the_module_level_byte_limit pins
    the limit itself.
    """
    from test_context_budget import ALGORITHM_LIMIT, stalled_context

    import replay_quota

    monkeypatch.setattr(runtime, "INNER_CONTEXT_BYTE_LIMIT", ALGORITHM_LIMIT)
    monkeypatch.setattr(replay_quota, "INNER_CONTEXT_BYTE_LIMIT", ALGORITHM_LIMIT)
    attempts = []
    original = replay_quota.density_context

    def counted(context, **kwargs):
        attempts.append(1)
        return original(context, **kwargs)  # raises: the catalog is indivisible

    monkeypatch.setattr(replay_quota, "density_context", counted)
    result = run(stalled_context(), monkeypatch, "v2")
    assert attempts, "v2 never reached density_context"
    assert size(result) + 256 <= ALGORITHM_LIMIT


def test_density_context_reads_the_module_level_byte_limit(monkeypatch):
    """Patching replay_quota.INNER_CONTEXT_BYTE_LIMIT must change the outcome."""
    import replay_quota

    context = base()
    context["instructions"] = "x" * 2000
    context["thoughts"] = [row(str(i), 400) for i in range(20)]
    generous = replay_quota.density_context(deepcopy(context), reserved_bytes=256)
    assert size(generous) + 256 > 3500
    monkeypatch.setattr(replay_quota, "INNER_CONTEXT_BYTE_LIMIT", 3500)
    tight = replay_quota.density_context(deepcopy(context), reserved_bytes=256)
    assert size(tight) + 256 <= 3500
    assert len(tight["thoughts"]) < len(generous["thoughts"])


def test_contract_head_that_cannot_fit_fails_closed_instead_of_bare_prefix(monkeypatch):
    """rrel16j: never return a shortened prompt without its notice and JSON contract."""
    import inner_runtime as runtime
    monkeypatch.setattr(runtime, "INSTRUCTIONS_SCHEMA_CHARS", 10**9)
    view = {"instructions": "x" * (runtime.INNER_CONTEXT_BYTE_LIMIT * 2)}
    try:
        result = runtime.bound_context(view)
    except ValueError:
        return
    assert result["instructions"].endswith(runtime.INSTRUCTIONS_TRUNCATION_NOTICE)

