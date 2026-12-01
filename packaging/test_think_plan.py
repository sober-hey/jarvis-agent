"""CEO 思考日程（JARVIS_THINK_PLAN）的接线闸门。

覆盖三件不能靠"看着像对"的事：
* off 时提示词逐字节不变、调度仍是固定 15s/300s（默认出厂行为）；
* on 时节律只来自"事件 / 模型 next_wake_in_s / 策略窗口 / 待办到期"，
  且无事可做时绝不调模型（只记 think_skipped）；
* 议程/关注清单/待办真的落到 mind.db，三轮无证据自动搁置，有证据再开。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

import pytest

import inner_runtime
import think_plan
from context_limits import INNER_CONTEXT_BYTE_LIMIT
from inner_loop import MindStore
from inner_runtime import (
    INSTRUCTIONS,
    PLAN_INSTRUCTIONS,
    InnerLoop,
    validate,
)

FIXTURE = json.loads(Path(__file__).with_name("test_validation_response_fixture.json").read_text())


def _store(temp: str) -> MindStore:
    root = Path(temp)
    root.chmod(0o700)
    return MindStore(root)


def _catalog() -> list[dict]:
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
        for n in range(1, 4)
    ]


def _plan_loop(store: MindStore, raw: dict, *, policy: think_plan.ThinkPolicy | None = None):
    model = lambda _: {"text": json.dumps(raw)}  # noqa: E731
    loop = InnerLoop(
        store,
        model,
        catalog=_catalog(),
        max_rounds=1,
        executor=lambda _: {},
        think_plan=True,
        plan_policy=policy or think_plan.ThinkPolicy(),
        plan_now=lambda: 1_800_000_000.0,
    )
    return loop


def _seed_sir(store: MindStore, text: str = "synthetic sir") -> str:
    """Real ledger event so step()'s own context can cite it."""
    return str(store.ingest("conversation", {"text": text}, source="sir")["id"])


def _plan_response(*, todo: dict | None = None, refs: list[str] | None = None) -> dict:
    raw = deepcopy(FIXTURE["response"])
    raw["thoughts"] = [
        {
            "id": "t1",
            "kind": "plan",
            "text": "把服务器暴露面重新盘一遍",
            "refs": list(refs or FIXTURE["allowed_refs"][:1]),
        }
    ]
    raw["relevance"] = []
    raw["resolved_questions"] = []
    raw["belief_updates"] = []
    raw["knowledge_gaps"] = []
    raw["outreach_intents"] = []
    raw["k0_requests"] = []
    if todo is not None:
        raw["thoughts"][0]["todo"] = todo
    return raw


# --------------------------------------------------------------------------- #
# policy / agenda / precheck
# --------------------------------------------------------------------------- #


def test_policy_defaults_and_file_override(tmp_path: Path) -> None:
    default = think_plan.load_policy(tmp_path)
    assert (default.min_interval_s, default.max_interval_s) == (60.0, 7200.0)
    assert {item.kind for item in default.agenda} == {
        "sir",
        "security",
        "evolution",
        "maintenance",
    }

    company = tmp_path / "company"
    company.mkdir()
    (company / "policy.json").write_text(
        json.dumps(
            {
                "think": {
                    "min_interval_s": 30,
                    "max_interval_s": 900,
                    "next_wake_at": "2027-01-01T00:00:00Z",
                    "reason": "sir 出差",
                    "agenda": [
                        {"topic": "只有一条", "kind": "security", "priority": 0.7},
                        {"topic": "", "kind": "sir"},
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    loaded = think_plan.load_policy(tmp_path)
    assert (loaded.min_interval_s, loaded.max_interval_s) == (30.0, 900.0)
    assert [item.topic for item in loaded.agenda] == ["只有一条"]
    assert loaded.reason == "sir 出差"
    assert loaded.next_wake_at == datetime(2027, 1, 1, tzinfo=UTC).timestamp()

    (company / "policy.json").write_text("{not json", encoding="utf-8")
    broken = think_plan.load_policy(tmp_path)
    assert broken.source == "default"
    assert broken.max_interval_s == 7200.0


def test_off_flag_is_strict() -> None:
    assert think_plan.enabled({}) is False
    for value in ("off", "", "on-but-not", "0"):
        assert think_plan.enabled({"JARVIS_THINK_PLAN": value}) is False
    for value in ("on", "ON", "1", "true"):
        assert think_plan.enabled({"JARVIS_THINK_PLAN": value}) is True


def test_clamp_into_policy_window() -> None:
    policy = think_plan.ThinkPolicy(min_interval_s=30.0, max_interval_s=600.0)
    assert think_plan.clamp_seconds(5, policy) == 30.0
    assert think_plan.clamp_seconds(60, policy) == 60.0
    assert think_plan.clamp_seconds(99999, policy) == 600.0
    assert think_plan.clamp_seconds(None, policy) == 600.0


def test_agenda_view_hides_only_expired_never_parked() -> None:
    """Parked/closed watch-list state must not remove a CEO agenda item.

    Red-team r1: after three evidence-free rounds the whole default agenda went
    parked, ``agenda_view``/``due_agenda`` returned nothing, and agenda-driven
    wake-ups disappeared for good.
    """
    policy = think_plan.ThinkPolicy(
        agenda=(
            think_plan.AgendaItem("过期", "sir", 1.0, until=100.0),
            think_plan.AgendaItem("搁置", "security", 0.9),
            think_plan.AgendaItem("在办", "evolution", 0.5),
        )
    )
    topics = {
        "搁置": think_plan.Topic("搁置", status="parked"),
        "在办": think_plan.Topic("在办", status="closed"),
    }
    view = think_plan.agenda_view(policy, topics, now=200.0)
    assert [row["topic"] for row in view] == ["搁置", "在办"]
    # The per-kind period is clamped into the policy window (default 2 h max).
    assert view[0]["period_s"] == policy.max_interval_s


def test_agenda_due_ignores_watch_list_status() -> None:
    policy = think_plan.ThinkPolicy(max_interval_s=600.0)
    agenda = [item.topic for item in policy.agenda]
    parked = {name: think_plan.Topic(name, status="parked") for name in agenda}
    due = think_plan.due_agenda(
        policy, {name: 1_000.0 for name in agenda}, parked, now=1_000.0 + 601.0
    )
    assert {item.topic for item in due} == set(agenda)


def test_precheck_reasons() -> None:
    policy = think_plan.ThinkPolicy(max_interval_s=600.0)
    stale = think_plan.precheck(
        policy,
        now=10_000.0,
        event=False,
        topics={},
        last_run={},
    )
    assert stale is not None and stale.reason == "agenda"

    fresh = {item.topic: 10_000.0 for item in policy.agenda}
    assert (
        think_plan.precheck(policy, now=10_000.0, event=False, last_run=fresh) is None
    )
    assert think_plan.precheck(policy, now=10_000.0, event=True, last_run=fresh).reason == "event"
    assert (
        think_plan.precheck(
            policy, now=10_000.0, event=False, due_todo_ids=[7], last_run=fresh
        ).reason
        == "todo"
    )
    assert (
        think_plan.precheck(
            policy, now=10_000.0, event=False, continue_topic="深挖 A", last_run=fresh
        ).reason
        == "continue"
    )


def test_topic_parks_after_three_dry_rounds_then_reopens() -> None:
    with tempfile.TemporaryDirectory(prefix="jarvis-think-plan-", dir=Path.home()) as temp:
        store = _store(temp)
        topics = {"服务器安全": think_plan.Topic("服务器安全")}
        for round_number in (1, 2, 3):
            topics = think_plan.refresh_topics(
                store, topics, ["服务器安全"], round_number=round_number
            )
        assert topics["服务器安全"].status == "parked"
        assert topics["服务器安全"].no_evidence_rounds == 3
        assert think_plan.load_topics(store)["服务器安全"].status == "parked"

        store.ingest("conversation", {"text": "服务器安全出现新告警"}, source="sir")
        reopened, _ = think_plan.rescan_parked(store, topics, {}, round_number=4)
        assert reopened["服务器安全"].status == "open"
        assert reopened["服务器安全"].no_evidence_rounds == 0


def test_model_can_park_and_close_topics() -> None:
    with tempfile.TemporaryDirectory(prefix="jarvis-think-plan-", dir=Path.home()) as temp:
        store = _store(temp)
        topics = {"A": think_plan.Topic("A")}
        topics = think_plan.apply_topic_updates(
            store,
            [{"topic": "A", "action": "park"}, {"topic": "B", "action": "close"}],
            topics,
            round_number=1,
        )
        assert topics["A"].status == "parked"
        # park/close of an unknown name is a no-op, never a new row: otherwise
        # the model could grow the watch list without the open-path cap.
        assert "B" not in topics
        topics = think_plan.apply_topic_updates(
            store, [{"topic": "A", "action": "close"}], topics, round_number=2
        )
        assert topics["A"].status == "closed"


def test_topic_list_is_capped_and_evicts_the_oldest() -> None:
    with tempfile.TemporaryDirectory(prefix="jarvis-think-plan-", dir=Path.home()) as temp:
        store = _store(temp)
        full = {
            f"topic-{n:02d}": think_plan.Topic(f"topic-{n:02d}", updated_round=n)
            for n in range(think_plan.MAX_TOPICS)
        }
        updates = [{"topic": f"new-{n}", "action": "open"} for n in range(8)]
        topics = think_plan.apply_topic_updates(
            store, updates, full, round_number=99, agenda_topics=("topic-01",)
        )
        active = [row for row in topics.values() if row.status != "closed"]
        assert len(active) == think_plan.MAX_TOPICS
        assert topics["new-0"].status == "open"
        # One eviction per round: the remaining seven opens are dropped, so a
        # model cannot grow the list by writing four new names every round.
        assert "new-1" not in topics
        # The evicted victim is the least recently touched unprotected topic.
        assert topics["topic-00"].status == "closed"
        assert topics["topic-01"].status == "open"


def test_keywords_are_extracted_from_a_long_default_topic() -> None:
    item = next(row for row in think_plan.DEFAULT_AGENDA if row.kind == "security")
    words = think_plan.item_keywords(item)
    assert 2 <= len(words) <= 4
    assert "服务器安全" in words
    assert item.topic not in words  # not the whole sentence


def test_evidence_matches_a_keyword_inside_the_default_sentence() -> None:
    with tempfile.TemporaryDirectory(prefix="jarvis-think-plan-", dir=Path.home()) as temp:
        store = _store(temp)
        item = next(row for row in think_plan.DEFAULT_AGENDA if row.kind == "security")
        before = think_plan.latest_seq(store)
        store.ingest("conversation", {"text": "服务器安全又出现新告警"}, source="sir")
        assert think_plan.evidence_since(
            store, item.topic, before, keywords=think_plan.item_keywords(item)
        )
        # Regression proof for the old behaviour: the whole sentence never occurs.
        assert (
            think_plan.evidence_since(store, item.topic, before, keywords=(item.topic,)) is None
        )


def test_parked_topic_reopens_on_its_period_even_without_evidence() -> None:
    policy = think_plan.ThinkPolicy(min_interval_s=60.0, max_interval_s=600.0)
    with tempfile.TemporaryDirectory(prefix="jarvis-think-plan-", dir=Path.home()) as temp:
        store = _store(temp)
        topics = {
            "自造话题": think_plan.Topic(
                "自造话题", status="parked", parked_at=1_000.0, kind="maintenance"
            )
        }
        early, _ = think_plan.rescan_parked(
            store, topics, {}, policy=policy, now=1_500.0, round_number=4
        )
        assert early["自造话题"].status == "parked"
        # reopen_interval("maintenance") is clamped to the 600 s policy ceiling.
        late, _ = think_plan.rescan_parked(
            store, topics, {}, policy=policy, now=1_000.0 + 601.0, round_number=5
        )
        assert late["自造话题"].status == "open"
        assert think_plan.load_topics(store)["自造话题"].status == "open"


# --------------------------------------------------------------------------- #
# prompt / validation
# --------------------------------------------------------------------------- #


def test_off_instructions_byte_identical() -> None:
    with tempfile.TemporaryDirectory(prefix="jarvis-think-plan-", dir=Path.home()) as temp:
        store = _store(temp)
        loop = InnerLoop(store, lambda _: {"text": "{}"}, catalog=_catalog(), max_rounds=1)
        from curiosity import INSTRUCTIONS as CURIOSITY_INSTRUCTIONS

        assert loop._instructions(CURIOSITY_INSTRUCTIONS) == INSTRUCTIONS + "\n" + CURIOSITY_INSTRUCTIONS
        assert PLAN_INSTRUCTIONS not in loop._instructions(CURIOSITY_INSTRUCTIONS)
        assert "think_plan" not in loop.context(bounded=False)


def test_on_instructions_fit_the_shared_budget() -> None:
    with tempfile.TemporaryDirectory(prefix="jarvis-think-plan-", dir=Path.home()) as temp:
        store = _store(temp)
        raw = deepcopy(FIXTURE["response"])
        raw["relevance"] = raw["relevance"][:1]
        loop = _plan_loop(store, raw)
        context = loop.context(bounded=False)
        size = len(json.dumps(context, ensure_ascii=False).encode("utf-8"))
        assert PLAN_INSTRUCTIONS in context["instructions"]
        assert "next_wake_in_s" in context["instructions"]
        assert context["think_plan"]["agenda"], "agenda must be presented"
        assert size < INNER_CONTEXT_BYTE_LIMIT


def test_validate_keeps_plan_fields_only_when_enabled() -> None:
    payload = deepcopy(FIXTURE["response"])
    payload.update(
        {
            "next_wake_in_s": 900,
            "continue_topic": " 服务器安全 ",
            "topic_updates": [{"topic": "服务器安全", "action": "park"}],
        }
    )
    text = json.dumps(payload, ensure_ascii=False)
    refs = set(FIXTURE["allowed_refs"])
    off = validate(text, refs, _catalog(), [])
    assert "next_wake_in_s" not in off and "continue_topic" not in off
    assert off.get("envelope_dropped") == ["continue_topic", "next_wake_in_s", "topic_updates"]

    on = validate(text, refs, _catalog(), [], allow_plan=True)
    assert on["next_wake_in_s"] == 900
    assert on["continue_topic"] == "服务器安全"
    assert on["topic_updates"] == [{"topic": "服务器安全", "action": "park"}]

    bad = deepcopy(payload)
    bad["next_wake_in_s"] = "soon"
    bad["topic_updates"] = [{"topic": "A", "action": "explode"}]
    normalized = validate(json.dumps(bad), refs, _catalog(), [], allow_plan=True)
    assert normalized["next_wake_in_s"] is None
    assert normalized["topic_updates"] == []


# --------------------------------------------------------------------------- #
# plan thoughts / todos / round ledger
# --------------------------------------------------------------------------- #


def test_plan_without_action_is_counted_not_dropped() -> None:
    with tempfile.TemporaryDirectory(prefix="jarvis-think-plan-", dir=Path.home()) as temp:
        store = _store(temp)
        loop = _plan_loop(store, _plan_response(refs=[_seed_sir(store)]))
        loop.step()
        errors = store.entries("validation_error")
        assert not errors, errors[0]["payload"]["reason"]
        rows = store.entries(think_plan.PLAN_NO_ACTION_CATEGORY)
        assert len(rows) == 1
        assert rows[0]["payload"]["thought_id"] == "t1"
        assert store.entries("thought"), "the plan thought itself must still be stored"


def test_plan_thought_todo_is_written_and_due() -> None:
    due = "2027-02-01T03:00:00Z"
    with tempfile.TemporaryDirectory(prefix="jarvis-think-plan-", dir=Path.home()) as temp:
        store = _store(temp)
        refs = [_seed_sir(store)]
        loop = _plan_loop(store, _plan_response(todo={"trigger": "复查端口", "due": due}, refs=refs))
        loop.step()
        assert not store.entries(think_plan.PLAN_NO_ACTION_CATEGORY)
        rows = think_plan.due_todos(store, now=datetime(2027, 2, 2, tzinfo=UTC).timestamp())
        assert [row["trigger"] for row in rows] == ["复查端口"]
        assert think_plan.due_todos(store, now=1_800_000_000.0) == []


def test_round_records_next_wake_and_continuation() -> None:
    raw = _plan_response()
    raw["next_wake_in_s"] = 540
    raw["continue_topic"] = "服务器安全"
    maintenance = next(item.topic for item in think_plan.DEFAULT_AGENDA if item.kind == "maintenance")
    raw["topic_updates"] = [{"topic": maintenance, "action": "park"}]
    with tempfile.TemporaryDirectory(prefix="jarvis-think-plan-", dir=Path.home()) as temp:
        store = _store(temp)
        raw["thoughts"][0]["refs"] = [_seed_sir(store)]
        loop = _plan_loop(store, raw)
        loop.step()
        assert loop.last_next_wake_in_s == 540
        assert loop.last_continue_topic == "服务器安全"
        rounds = store.entries(think_plan.ROUND_CATEGORY)
        assert len(rounds) == 1
        assert rounds[0]["payload"]["next_wake_in_s"] == 540
        assert rounds[0]["payload"]["continue_topic"] == "服务器安全"
        assert any("服务器安全" in topic for topic in rounds[0]["payload"]["topics"])
        assert think_plan.load_topics(store)[maintenance].status == "parked"


# --------------------------------------------------------------------------- #
# daemon wiring: off unchanged, skip, event wake, clamp, todo wake, summary
# --------------------------------------------------------------------------- #


@pytest.fixture()
def acceptance_root(monkeypatch):
    # 2026-11-16 自查：验收模式要求数据根是 `<base>/t/acceptance-<名>`；
    # 用 JARVIS_ACCEPTANCE_BASE 把地基指到本夹具的临时目录（生产不设该变量）。
    with tempfile.TemporaryDirectory(prefix="jarvis-acceptance-thinkplan-", dir="/tmp") as temp:
        # acceptance=True 的生产约定：root 必须在 <BASE>/t/acceptance-* 下（validate_root 会校验）。
        _acc_base = Path(temp).resolve() / "acc"
        _acc_t = _acc_base / "t"
        _acc_t.mkdir(parents=True, exist_ok=True)
        _acc_t.chmod(0o700)
        os.environ["JARVIS_ACCEPTANCE_BASE"] = str(_acc_base)
        root = _acc_t / "acceptance-think_plan"
        root.mkdir(mode=0o700, exist_ok=True)
        yield root


def _wiring(root: Path, clock):
    import daemon_wiring

    return daemon_wiring.Wiring.create(root, fixture=True, acceptance=True, clock=clock)


@pytest.fixture()
def now() -> float:
    return datetime(2026, 10, 16, 23, 29, tzinfo=UTC).timestamp()


def test_off_keeps_fixed_cadence(acceptance_root: Path, monkeypatch, now: float) -> None:
    monkeypatch.delenv("JARVIS_THINK_PLAN", raising=False)
    root = acceptance_root
    wiring = _wiring(root, lambda: now)

    from jarvis_daemon import ACTIVE_SECONDS, IDLE_SECONDS

    assert wiring.think_plan_enabled is False
    status = wiring.budget_status()
    # Value-for-value equality with the pre-plan formula, not a loose bound.
    assert wiring.thought_delay(True) == max(
        ACTIVE_SECONDS, float(status["wait_seconds"]), float(status["interval_seconds"])
    )
    assert wiring.thought_delay(False) == max(
        IDLE_SECONDS, float(status["wait_seconds"]), float(status["interval_seconds"])
    )


def test_think_skips_model_when_nothing_due(acceptance_root: Path, monkeypatch, now: float) -> None:
    monkeypatch.setenv("JARVIS_THINK_PLAN", "on")
    root = acceptance_root
    wiring = _wiring(root, lambda: now)
    # Pretend every agenda topic just ran; no event, no todo, no continuation.
    wiring._plan_last_run = {item.topic: now for item in wiring.think_plan_policy.agenda}
    before = wiring.mind.store.count("model_call")

    assert wiring.think() is True
    assert wiring.mind.store.count("model_call") == before
    skipped = wiring.mind.store.entries("think_skipped")
    assert len(skipped) == 1 and skipped[0]["payload"]["reason"] == "nothing_due"
    assert wiring._plan_skip is True
    assert wiring.thought_delay(False) >= wiring.think_plan_policy.min_interval_s


def test_event_wakes_immediately_and_runs_a_round(
    acceptance_root: Path, monkeypatch, now: float
) -> None:
    monkeypatch.setenv("JARVIS_THINK_PLAN", "on")
    root = acceptance_root
    wiring = _wiring(root, lambda: now)
    from jarvis_daemon import ACTIVE_SECONDS, IDLE_SECONDS

    wiring.thought_delay(False)  # a normal planned sleep, normally IDLE_SECONDS
    assert wiring.thought_delay(True) <= max(ACTIVE_SECONDS, IDLE_SECONDS)

    before = wiring.mind.store.count("model_call")
    assert wiring.think() is True
    assert wiring.mind.store.count("model_call") > before
    assert wiring.mind.store.entries("think_skipped") == []
    assert wiring.mind.store.entries("think_round")


def test_next_wake_is_clamped(acceptance_root: Path, monkeypatch, now: float) -> None:
    monkeypatch.setenv("JARVIS_THINK_PLAN", "on")
    root = acceptance_root
    wiring = _wiring(root, lambda: now)
    policy = wiring.think_plan_policy

    # The model's wake is stored as an absolute instant: a relative delay
    # re-added on every tick would never expire (red-team r1).
    wiring.mind.last_next_wake_at = now + 1.0
    assert wiring.thought_delay(False) == policy.min_interval_s
    wiring.mind.last_next_wake_at = now + 10**9
    assert wiring.thought_delay(False) == policy.max_interval_s
    # A stale wake (relative seconds from an old round) is not a schedule.
    wiring.mind.last_next_wake_at = now - 1.0
    assert wiring.thought_delay(False) >= policy.min_interval_s


def test_todo_due_wakes_and_is_consumed(acceptance_root: Path, monkeypatch, now: float) -> None:
    monkeypatch.setenv("JARVIS_THINK_PLAN", "on")
    root = acceptance_root
    wiring = _wiring(root, lambda: now)
    wiring._plan_last_run = {item.topic: now for item in wiring.think_plan_policy.agenda}
    identity = think_plan.add_todo(
        wiring.mind.store, trigger="到期复查", due_at=now - 1, now=now - 600
    )
    # 到期待办只买到一轮；完成必须由模型点名（red-team r3：成功轮次不再顺手
    # 把全部到期待办标 done，未点名的保持 open 见 r3 测试）。
    _rewrite_model(wiring, lambda body: body.__setitem__("completed_todo_ids", [identity]))

    assert wiring.think() is True
    with wiring.mind.store.connection() as db:
        state = db.execute(
            f"SELECT state FROM {think_plan.TODO_TABLE} WHERE id=?", (identity,)
        ).fetchone()[0]
    assert state == "done"
    assert wiring.mind.store.count("model_call") >= 1


def test_summary_for_ceo_reports_the_window(acceptance_root: Path, monkeypatch, now: float) -> None:
    monkeypatch.setenv("JARVIS_THINK_PLAN", "on")
    root = acceptance_root
    wiring = _wiring(root, lambda: now)
    think_plan.add_todo(wiring.mind.store, trigger="复查", due_at=now + 60, now=now)
    wiring.mind.store.append(
        "think_skipped", {"reason": "nothing_due"}, source="think-plan"
    )
    wiring.mind.store.append(
        "think_skipped", {"reason": "nothing_due", "count": 4}, source="think-plan"
    )

    summary = think_plan.summary_for_ceo(root, hours=24, now=now)
    assert summary["skipped"] >= 5  # aggregated rows still sum their counts
    assert summary["actions"]["todos"] >= 1
    assert summary["policy"]["min_interval_s"] == 60.0
    assert "spend" in summary and "topics" in summary


def test_wiring_gate_uses_the_module_spellings(acceptance_root: Path, monkeypatch, now: float) -> None:
    """The env gate in Wiring must accept exactly what think_plan.enabled does.

    Wiring cannot import think_plan while off, so the spelling set is duplicated
    in one condition; this keeps the two from drifting.
    """
    for index, (value, expected) in enumerate(
        (("on", True), ("ON", True), ("1", True), ("off", False), ("0", False))
    ):
        monkeypatch.setenv("JARVIS_THINK_PLAN", value)
        assert think_plan.enabled() is expected
        # 必须是 <BASE>/t 的**直接子目录**（validate_root 要求 relative 只有一段），
        # 所以在 t 下开兄弟目录，而不是在 fixture 给的 root 里再套一层。
        root = acceptance_root.parent / f"acceptance-gate-{index}"
        root.mkdir(mode=0o700)
        assert _wiring(root, lambda: now).think_plan_enabled is expected, value


# --------------------------------------------------------------------------- #
# red-team r1 regressions
# --------------------------------------------------------------------------- #


def _policy_file(root: Path, section: dict) -> None:
    company = root / "company"
    company.mkdir(exist_ok=True)
    (company / "policy.json").write_text(json.dumps({"think": section}), encoding="utf-8")


def test_expired_next_wake_at_fires_once(acceptance_root: Path, monkeypatch, now: float) -> None:
    """HIGH r1: an already-past next_wake_at must wake once, not every tick."""
    monkeypatch.setenv("JARVIS_THINK_PLAN", "on")
    root = acceptance_root
    stale = now - 300.0
    _policy_file(root, {"next_wake_at": datetime.fromtimestamp(stale, UTC).isoformat()})
    wiring = _wiring(root, lambda: now)
    assert wiring.think_plan_policy.next_wake_at == pytest.approx(stale)
    wiring._plan_last_run = {item.topic: now for item in wiring.think_plan_policy.agenda}
    before = wiring.mind.store.count("model_call")

    assert wiring.think() is True
    first = wiring.mind.store.count("model_call")
    assert first > before, "the stale wake time must still buy exactly one round"
    assert wiring._plan_consumed_wake_at == pytest.approx(stale)

    for _ in range(3):
        assert wiring.think() is True
    assert wiring.mind.store.count("model_call") == first, "the same instant woke twice"
    assert wiring.mind.store.entries("think_skipped"), "later ticks must be cheap skips"


def test_expired_next_wake_at_never_pins_the_delay_to_the_floor(
    acceptance_root: Path, monkeypatch, now: float
) -> None:
    monkeypatch.setenv("JARVIS_THINK_PLAN", "on")
    root = acceptance_root
    _policy_file(
        root, {"next_wake_at": datetime.fromtimestamp(now - 3600.0, UTC).isoformat()}
    )
    wiring = _wiring(root, lambda: now)
    policy = wiring.think_plan_policy
    wiring._plan_last_run = {item.topic: now for item in policy.agenda}
    status = wiring.budget_status()
    expected = max(
        policy.max_interval_s,
        float(status["wait_seconds"]),
        float(status["interval_seconds"]),
    )
    assert wiring.thought_delay(False) == pytest.approx(expected)
    assert wiring.thought_delay(False) > policy.min_interval_s


def test_default_agenda_survives_dry_rounds() -> None:
    """HIGH r1: four evidence-free rounds must not bury the schedule."""
    policy = think_plan.ThinkPolicy()
    agenda = [item.topic for item in policy.agenda]
    with tempfile.TemporaryDirectory(prefix="jarvis-think-plan-", dir=Path.home()) as temp:
        store = _store(temp)
        for round_number in range(1, 5):
            ref = _seed_sir(store, f"round {round_number}")
            raw = _plan_response(refs=[ref])
            loop = InnerLoop(
                store,
                lambda _: {"text": json.dumps(raw)},
                catalog=_catalog(),
                max_rounds=round_number + 1,
                executor=lambda _: {},
                think_plan=True,
                plan_policy=policy,
                plan_now=lambda: 1_800_000_000.0,
            )
            assert loop.step() is True
        for item in policy.agenda:
            assert (
                think_plan.evidence_since(
                    store, item.topic, 0, keywords=think_plan.item_keywords(item)
                )
                is None
            ), f"dry-round setup found evidence for {item.topic}"
        rounds = store.entries(think_plan.ROUND_CATEGORY)
        assert len(rounds) == 4
        for row in rounds:
            assert set(agenda) <= set(row["payload"]["topics"])
        topics = think_plan.load_topics(store)
        assert not [state for state in topics.values() if state.status == "parked"]
        due = think_plan.due_agenda(
            policy,
            {name: 1_800_000_000.0 for name in agenda},
            topics,
            now=1_800_000_000.0 + policy.max_interval_s + 1,
        )
        assert {item.topic for item in due} == set(agenda)


def test_todo_stays_open_when_the_round_fails(acceptance_root: Path, monkeypatch, now: float) -> None:
    """MEDIUM r1: a validation-failing round must not consume the todo."""
    monkeypatch.setenv("JARVIS_THINK_PLAN", "on")
    root = acceptance_root
    wiring = _wiring(root, lambda: now)
    wiring._plan_last_run = {item.topic: now for item in wiring.think_plan_policy.agenda}
    identity = think_plan.add_todo(
        wiring.mind.store, trigger="到期复查", due_at=now - 1, now=now - 600
    )

    def invalid(*args: object, **kwargs: object) -> object:
        raise ValueError("Invalid thoughts")

    # Fail AFTER the model call is on the ledger, exactly like a model that
    # answered in prose: the round happened, but nothing was applied.
    monkeypatch.setattr(inner_runtime, "validate", invalid)

    # A validation-failing round is reported as a failure (False) by design;
    # what matters here is that it must not consume the todo.
    assert wiring.think() is False
    assert wiring.mind.store.entries("validation_error")
    with wiring.mind.store.connection() as db:
        state = db.execute(
            f"SELECT state FROM {think_plan.TODO_TABLE} WHERE id=?", (identity,)
        ).fetchone()[0]
    assert state == "open", "a failed round consumed the todo"
    # The failed round recorded one attempt (r3): the todo stays due, but the
    # retry backoff holds the next wake back so a broken round cannot call the
    # model every tick.
    assert think_plan.todo_attempts(wiring.mind.store)[identity][0] == 1
    assert wiring._plan_due_todo_ids == []


def test_skip_sleeps_until_the_next_due_moment(acceptance_root: Path, monkeypatch, now: float) -> None:
    """MEDIUM r1: an idle tick must not sleep on min_interval_s and re-check."""
    monkeypatch.setenv("JARVIS_THINK_PLAN", "on")
    root = acceptance_root
    wiring = _wiring(root, lambda: now)
    policy = wiring.think_plan_policy
    wiring._plan_last_run = {item.topic: now for item in policy.agenda}

    assert wiring.think() is True  # nothing due -> skip
    assert wiring._plan_skip is True
    # Unit-level: the earliest candidate is the policy ceiling, not the floor.
    assert think_plan.next_event_delay(policy, wiring._plan_last_run, now=now) == (
        policy.max_interval_s
    )
    assert think_plan.next_event_delay(
        policy, wiring._plan_last_run, now=now, todo_at=now + 300.0
    ) == pytest.approx(300.0)

    think_plan.add_todo(wiring.mind.store, trigger="稍后", due_at=now + 300.0, now=now)
    status = wiring.budget_status()
    expected = max(300.0, float(status["wait_seconds"]), float(status["interval_seconds"]))
    assert wiring.thought_delay(False) == pytest.approx(expected)
    assert wiring.thought_delay(False) > policy.min_interval_s


def test_skipped_ticks_are_aggregated(acceptance_root: Path, monkeypatch, now: float) -> None:
    """MEDIUM r1: idle ticks must not append one mind row each."""
    monkeypatch.setenv("JARVIS_THINK_PLAN", "on")
    root = acceptance_root
    clock = [now]
    wiring = _wiring(root, lambda: clock[0])
    wiring._plan_last_run = {item.topic: now for item in wiring.think_plan_policy.agenda}

    for minute in range(5):
        clock[0] = now + minute * 60.0
        assert wiring.think() is True
    rows = wiring.mind.store.entries("think_skipped")
    # The first idle tick opens the window with one row; the four after it are
    # only counted in memory, not written (one write per tick was the bug).
    assert len(rows) == 1, [row["payload"] for row in rows]
    assert rows[0]["payload"]["count"] == 1

    # When the window elapses the accumulated ticks are flushed as one delta.
    clock[0] = now + think_plan.SKIP_LEDGER_INTERVAL_S + 1.0
    assert wiring.think() is True
    rows = wiring.mind.store.entries("think_skipped")
    assert len(rows) == 2, [row["payload"] for row in rows]
    assert rows[1]["payload"]["count"] == 5  # four pending + this tick


def test_precheck_failures_back_off(acceptance_root: Path, monkeypatch, now: float) -> None:
    """LOW r1: a broken precheck must not call the model every tick."""
    monkeypatch.setenv("JARVIS_THINK_PLAN", "on")
    root = acceptance_root
    clock = [now]
    wiring = _wiring(root, lambda: clock[0])

    def boom():
        raise RuntimeError("precheck exploded")

    wiring._plan_precheck = boom
    before = wiring.mind.store.count("model_call")
    assert wiring.think() is True
    first = wiring.mind.store.count("model_call")
    assert first > before, "the first failure still buys one round"

    for minute in range(3):
        clock[0] = now + minute * 60.0
        assert wiring.think() is True
    assert wiring.mind.store.count("model_call") == first
    assert wiring._plan_precheck_failures >= 1
    assert wiring.mind.store.entries("think_skipped")


def test_off_never_reads_the_policy_file(acceptance_root: Path, monkeypatch, now: float) -> None:
    """LOW r1: off must not import/consult the plan module at all."""
    monkeypatch.delenv("JARVIS_THINK_PLAN", raising=False)

    def no_policy(*args, **kwargs):
        raise AssertionError("policy.json read while JARVIS_THINK_PLAN is off")

    monkeypatch.setattr(think_plan, "load_policy", no_policy)
    wiring = _wiring(acceptance_root, lambda: now)
    assert wiring.think_plan_enabled is False
    assert wiring.mind.think_plan_enabled is False
    from jarvis_daemon import ACTIVE_SECONDS, IDLE_SECONDS

    status = wiring.budget_status()
    assert wiring.thought_delay(True) == max(
        ACTIVE_SECONDS, float(status["wait_seconds"]), float(status["interval_seconds"])
    )
    assert wiring.thought_delay(False) == max(
        IDLE_SECONDS, float(status["wait_seconds"]), float(status["interval_seconds"])
    )


# --------------------------------------------------------------------------- #
# k0 acceptance / query plans
# --------------------------------------------------------------------------- #


class _FakeK0:
    session_id = "synthetic-session"

    def __init__(self, outcome: dict) -> None:
        self.outcome = outcome
        self.calls: list[dict] = []

    def thought_request(self, *, kind, params, trace):
        self.calls.append({"kind": kind, "params": params, "trace": trace})
        return dict(self.outcome)


def _k0_loop(store: MindStore, raw: dict, outcome: dict) -> tuple[InnerLoop, _FakeK0]:
    service = _FakeK0(outcome)
    loop = InnerLoop(
        store,
        lambda _: {"text": json.dumps(raw)},
        catalog=_catalog(),
        max_rounds=1,
        executor=lambda _: {},
        think_plan=True,
        plan_policy=think_plan.ThinkPolicy(),
        plan_now=lambda: 1_800_000_000.0,
        k0_service=service,
    )
    return loop, service


def test_refused_k0_request_does_not_cover_a_plan() -> None:
    """MEDIUM r1: only an accepted request counts as an action."""
    raw = _plan_response()
    raw["k0_requests"] = [
        {"kind": "sandbox.exec", "params": {"command": "id"}, "reason": "看看权限"}
    ]
    with tempfile.TemporaryDirectory(prefix="jarvis-think-plan-", dir=Path.home()) as temp:
        store = _store(temp)
        raw["thoughts"][0]["refs"] = [_seed_sir(store)]
        loop, service = _k0_loop(
            store, raw, {"type": "k0_refused", "state": "refused", "error_code": "risk"}
        )
        assert loop.step() is True
        assert service.calls, "the request must still be offered to K0"
        assert store.entries(think_plan.PLAN_NO_ACTION_CATEGORY), "a refusal is not an action"
        payload = store.entries(think_plan.ROUND_CATEGORY)[-1]["payload"]
        assert payload["k0_requests"] == 1 and payload["k0_accepted"] == 0


def test_accepted_k0_request_covers_its_named_plan() -> None:
    raw = _plan_response()
    raw["k0_requests"] = [
        {"kind": "sandbox.exec", "params": {"command": "id"}, "reason": "看看权限"}
    ]
    with tempfile.TemporaryDirectory(prefix="jarvis-think-plan-", dir=Path.home()) as temp:
        store = _store(temp)
        raw["thoughts"][0]["refs"] = [_seed_sir(store)]
        loop, _ = _k0_loop(store, raw, {"type": "k0_submitted", "state": "queued"})
        assert loop.step() is True
        assert not store.entries(think_plan.PLAN_NO_ACTION_CATEGORY)
        payload = store.entries(think_plan.ROUND_CATEGORY)[-1]["payload"]
        assert payload["k0_accepted"] == 1
        assert loop.last_next_wake_at is not None  # come back for the result


def test_two_plans_need_thought_id_to_share_one_request() -> None:
    raw = _plan_response()
    raw["thoughts"] = [
        {"id": "t1", "kind": "plan", "text": "A", "refs": []},
        {"id": "t2", "kind": "plan", "text": "B", "refs": []},
    ]
    raw["k0_requests"] = [
        {
            "kind": "sandbox.exec",
            "params": {"command": "id"},
            "reason": "看看权限",
            "thought_id": "t2",
        }
    ]
    with tempfile.TemporaryDirectory(prefix="jarvis-think-plan-", dir=Path.home()) as temp:
        store = _store(temp)
        ref = _seed_sir(store)
        raw["thoughts"][0]["refs"] = [ref]
        raw["thoughts"][1]["refs"] = [ref]
        loop, _ = _k0_loop(store, raw, {"type": "k0_submitted", "state": "queued"})
        assert loop.step() is True
        rows = store.entries(think_plan.PLAN_NO_ACTION_CATEGORY)
        assert [row["payload"]["thought_id"] for row in rows] == ["t1"]


def test_summary_queries_do_not_full_scan() -> None:
    with tempfile.TemporaryDirectory(prefix="jarvis-think-plan-", dir=Path.home()) as temp:
        store = _store(temp)
        store.append("model_call", {"phase": "thought"}, source="mind")
        store.append("think_skipped", {"reason": "nothing_due", "count": 3}, source="think-plan")
        cutoff = datetime.fromtimestamp(0, UTC).isoformat()
        with store.connection() as db:
            plan = " ".join(
                str(row[-1]) for row in db.execute("EXPLAIN QUERY PLAN " + think_plan.ROUNDS_WINDOW_SQL, (0, cutoff))
            )
        assert "entries_thought_v1" in plan or "entries_category_seq" in plan, plan
        assert not plan.startswith("SCAN entries"), plan


def test_seq_floor_matches_the_time_window() -> None:
    with tempfile.TemporaryDirectory(prefix="jarvis-think-plan-", dir=Path.home()) as temp:
        store = _store(temp)
        ids = [
            store.append("model_call", {"phase": "thought", "n": n}, source="mind")["id"]
            for n in range(5)
        ]
        with store.connection() as db:
            rows = [
                db.execute("SELECT seq,created_at FROM entries WHERE id=?", (identity,)).fetchone()
                for identity in ids
            ]
        cutoff = str(rows[3][1])
        with store.connection() as db:
            floor = think_plan._seq_floor(db, cutoff)
        assert floor == int(rows[3][0])


# --------------------------------------------------------------------------- #
# red-team r2 regressions
# --------------------------------------------------------------------------- #


def test_precheck_treats_the_model_wake_as_a_trigger() -> None:
    """HIGH r2: 模型自定的醒来时刻本身就是触发源，不只是 delay。"""
    policy = think_plan.ThinkPolicy(max_interval_s=600.0)
    fresh = {item.topic: 10_000.0 for item in policy.agenda}

    due = think_plan.precheck(
        policy, now=10_000.0, event=False, last_run=fresh, model_wake_at=9_999.0
    )
    assert due is not None and due.reason == "model_wake"
    assert due.wake_at == pytest.approx(9_999.0)
    assert due.topics == ()

    assert (
        think_plan.precheck(
            policy, now=10_000.0, event=False, last_run=fresh, model_wake_at=10_001.0
        )
        is None
    ), "a wake in the future must not fire early"
    assert (
        think_plan.precheck(
            policy,
            now=10_000.0,
            event=False,
            last_run=fresh,
            model_wake_at=9_999.0,
            wake_not_before=10_060.0,
        )
        is None
    ), "a failed wake round must cool down before it is retried"
    assert (
        think_plan.next_event_delay(
            policy, fresh, now=10_000.0, model_wake_at=10_300.0
        )
        == pytest.approx(300.0)
    )


def test_new_model_wake_survives_consuming_the_old_one() -> None:
    """消费旧醒点不能顺手抹掉本轮刚写下的新醒点。"""
    with tempfile.TemporaryDirectory(prefix="jarvis-think-plan-", dir=Path.home()) as temp:
        store = _store(temp)
        assert think_plan.model_wake_at(store) is None
        think_plan.record_model_wake(store, 100.0, round_number=1)
        assert think_plan.model_wake_at(store) == pytest.approx(100.0)
        # No change -> no extra ledger row.
        before = len(store.entries(think_plan.MODEL_WAKE_CATEGORY))
        think_plan.record_model_wake(store, 100.0, round_number=1)
        assert len(store.entries(think_plan.MODEL_WAKE_CATEGORY)) == before

        # The applied round asked for a NEW wake: the old consumption must not
        # clear it.
        think_plan.record_model_wake(store, 200.0, round_number=2)
        assert think_plan.clear_model_wake(store, 100.0) is False
        assert think_plan.model_wake_at(store) == pytest.approx(200.0)
        assert think_plan.clear_model_wake(store, 200.0) is True
        assert think_plan.model_wake_at(store) is None


def test_model_wake_runs_one_round_when_nothing_else_is_due(
    acceptance_root: Path, monkeypatch, now: float
) -> None:
    """HIGH r2: next_wake_in_s 到期必须真的换来一轮，且只醒一次。"""
    monkeypatch.setenv("JARVIS_THINK_PLAN", "on")
    root = acceptance_root
    clock = [now]
    wiring = _wiring(root, lambda: clock[0])
    policy = wiring.think_plan_policy
    wiring._plan_last_run = {item.topic: now for item in policy.agenda}
    target = now + 300.0
    wiring.mind.last_next_wake_at = target
    think_plan.record_model_wake(wiring.mind.store, target, round_number=1)
    wiring._plan_model_wake_at = target

    # Nothing due now: a cheap skip, but the sleep must end at the model's
    # target instead of the 2 h policy ceiling.
    before = wiring.mind.store.count("model_call")
    status = wiring.budget_status()
    assert wiring.think() is True
    assert wiring.mind.store.count("model_call") == before
    assert wiring.thought_delay(False) == pytest.approx(
        max(300.0, float(status["wait_seconds"]), float(status["interval_seconds"]))
    )

    # The target arrives: exactly one round, with no agenda item due, no event
    # and no todo anywhere.
    clock[0] = target
    decision = wiring._plan_precheck()
    assert decision is not None and decision["reason"] == "model_wake"
    assert wiring.think() is True
    assert wiring.mind.store.count("model_call") > before
    assert wiring.mind.store.entries("think_round"), "the model wake bought no round"

    after = wiring.mind.store.count("model_call")
    for _ in range(3):
        assert wiring.think() is True
    assert wiring.mind.store.count("model_call") == after, "the same model wake woke twice"
    assert think_plan.model_wake_at(wiring.mind.store) is None


def test_model_wake_survives_a_restart(acceptance_root: Path, monkeypatch, now: float) -> None:
    """HIGH r2: 醒点落 mind.db；新进程仍按同一绝对时刻醒。"""
    monkeypatch.setenv("JARVIS_THINK_PLAN", "on")
    root = acceptance_root
    clock = [now]
    wiring = _wiring(root, lambda: clock[0])
    target = now + 900.0
    think_plan.record_model_wake(wiring.mind.store, target, round_number=1)

    restarted = _wiring(root, lambda: clock[0])
    assert restarted._plan_model_wake_at == pytest.approx(target)
    restarted._plan_last_run = {
        item.topic: now for item in restarted.think_plan_policy.agenda
    }
    assert restarted.think() is True  # nothing due -> skip
    assert restarted.thought_delay(False) == pytest.approx(900.0)
    clock[0] = target
    decision = restarted._plan_precheck()
    assert decision is not None and decision["reason"] == "model_wake"
    assert restarted.think() is True
    assert restarted.mind.store.entries("think_round"), "the restored wake bought no round"


def test_policy_wake_is_not_consumed_by_a_failed_round(
    acceptance_root: Path, monkeypatch, now: float
) -> None:
    """MEDIUM(h) r2: 唤醒只在轮次落地后消费；失败保留并退避重试。"""
    monkeypatch.setenv("JARVIS_THINK_PLAN", "on")
    root = acceptance_root
    clock = [now]
    stale = now - 300.0
    _policy_file(root, {"next_wake_at": datetime.fromtimestamp(stale, UTC).isoformat()})
    wiring = _wiring(root, lambda: clock[0])
    wiring._plan_last_run = {item.topic: now for item in wiring.think_plan_policy.agenda}

    real_validate = inner_runtime.validate
    state = {"fail": True}

    def maybe_invalid(*args: object, **kwargs: object) -> object:
        if state["fail"]:
            raise ValueError("Invalid thoughts")
        return real_validate(*args, **kwargs)

    monkeypatch.setattr(inner_runtime, "validate", maybe_invalid)

    before = wiring.mind.store.count("model_call")
    assert wiring.think() is False
    assert wiring.mind.store.entries("validation_error")
    after_failure = wiring.mind.store.count("model_call")
    assert after_failure > before, "the wake must still buy the failing attempt"
    assert wiring._plan_consumed_wake_at is None, "a failed round consumed the CEO wake"
    assert think_plan.consumed_wake_at(wiring.mind.store) is None
    assert wiring._plan_pending_wake is not None
    assert wiring._plan_wake_retry_at > clock[0]

    # Inside the backoff the same instant must not call the model again.
    clock[0] = now + 1.0
    assert wiring.think() is True
    assert wiring.mind.store.count("model_call") == after_failure
    assert wiring._plan_wake_failures == 1
    with wiring.connect() as db:
        retry_rows = db.execute(
            "SELECT count(*) FROM log WHERE event='think_plan_wake_retry'"
        ).fetchone()
    assert int(retry_rows[0]) == 1

    # After the backoff, the same wake is retried and only then consumed.
    state["fail"] = False
    clock[0] = wiring._plan_wake_retry_at + 1.0
    assert wiring.think() is True
    assert wiring._plan_consumed_wake_at == pytest.approx(stale)
    assert think_plan.consumed_wake_at(wiring.mind.store) == pytest.approx(stale)
    assert wiring._plan_pending_wake is None
    assert wiring._plan_wake_retry_at == 0.0

    # And the once-only record still holds: no second round for that instant.
    calls = wiring.mind.store.count("model_call")
    for _ in range(2):
        assert wiring.think() is True
    assert wiring.mind.store.count("model_call") == calls


def test_parked_rescans_are_rate_limited_and_ignore_unrelated_rows(monkeypatch) -> None:
    """MEDIUM r2/r3: 搁置扫描既受速率限制，也不是每个话题各扫一次。"""
    with tempfile.TemporaryDirectory(prefix="jarvis-think-plan-", dir=Path.home()) as temp:
        store = _store(temp)
        topics = {
            "服务器安全": think_plan.Topic(
                "服务器安全", status="parked", parked_at=1_000.0
            ),
            "自造话题": think_plan.Topic("自造话题", status="parked", parked_at=1_000.0),
        }
        scans: list[list[str]] = []
        real = think_plan.evidence_rows

        def counting(
            s: MindStore, probes: object, *, after_seq: int, limit: int = think_plan.EVIDENCE_SCAN_ROWS
        ) -> list[tuple[int, str]]:
            scans.append(sorted(str(probe) for probe in probes))  # type: ignore[union-attr]
            return real(s, probes, after_seq=after_seq, limit=limit)  # type: ignore[arg-type]

        monkeypatch.setattr(think_plan, "evidence_rows", counting)
        cursors: dict[str, dict[str, float]] = {}
        # One older evidence row so the watermark is above zero and the first
        # pass really has a window to look at.
        store.ingest("conversation", {"text": "初始场景记录"}, source="sir")

        # First tick after start: ONE batched scan carries both topics'
        # keywords. One query per topic was the r3 medium.
        topics, cursors = think_plan.rescan_parked(
            store, topics, cursors, round_number=1, now=1_000.0
        )
        assert scans == [["服务器安全", "自造话题"]]

        # 500 unrelated rows in thought / model_call, then wait past the scan
        # interval: the evidence watermark does not move, so no parked topic is
        # scanned even though the rate limit alone would now allow it.
        scans.clear()
        for n in range(250):
            store.append("thought", {"text": f"unrelated {n}"}, source="mind")
            store.append("model_call", {"phase": "thought"}, source="mind")
        topics, cursors = think_plan.rescan_parked(
            store, topics, cursors, round_number=2, now=1_601.0
        )
        assert scans == [], "unrelated ledger traffic re-ran the evidence scan"

        # A non-matching evidence row lands: the once-per-interval scan runs
        # (701 s after the first one) and refreshes the cursor time.
        store.ingest("conversation", {"text": "磁盘空间巡检正常"}, source="sir")
        topics, cursors = think_plan.rescan_parked(
            store, topics, cursors, round_number=3, now=1_700.0
        )
        assert scans == [["服务器安全", "自造话题"]]
        assert topics["服务器安全"].status == "parked"

        # Matching evidence lands 50 s later: the rate limit holds and the
        # cursor does not jump over the new row.
        scans.clear()
        store.ingest("conversation", {"text": "服务器安全出现新告警"}, source="sir")
        topics, cursors = think_plan.rescan_parked(
            store, topics, cursors, round_number=4, now=1_750.0
        )
        assert scans == [], "the scan interval was ignored"
        assert topics["服务器安全"].status == "parked"

        # After the interval each parked topic gets its one scan; only the one
        # with matching evidence reopens.
        scans.clear()
        topics, cursors = think_plan.rescan_parked(
            store,
            topics,
            cursors,
            round_number=5,
            now=1_700.0 + think_plan.PARKED_SCAN_INTERVAL_S + 1.0,
        )
        assert scans == [["服务器安全", "自造话题"]]
        assert topics["服务器安全"].status == "open"
        assert topics["自造话题"].status == "parked"
        assert think_plan.load_topics(store)["服务器安全"].status == "open"


# --------------------------------------------------------------------------- #
# red-team r3: 醒点边界 / 待办只能被点名完成 / 中断退避 / 扫描游标与批量证据
# --------------------------------------------------------------------------- #


def _rewrite_model(wiring: object, mutate) -> None:  # type: ignore[no-untyped-def]
    """Wrap the fixture model so a test can edit one round's JSON reply."""
    original = wiring.raw_model  # type: ignore[attr-defined]

    def wrapped(prompt: str):
        out = original(prompt)
        text = out.get("text") if isinstance(out, dict) else None
        if not isinstance(text, str) or not text.startswith("{"):
            return out
        body = json.loads(text)
        mutate(body)
        return {**out, "text": json.dumps(body, ensure_ascii=False)}

    wiring.raw_model = wrapped  # type: ignore[attr-defined]


def _todo_state(wiring_or_store: object, identity: int) -> str | None:  # type: ignore[no-untyped-def]
    owner = getattr(wiring_or_store, "mind", wiring_or_store)
    store = getattr(owner, "store", owner)
    with store.connection() as db:
        row = db.execute(
            f"SELECT state FROM {think_plan.TODO_TABLE} WHERE id=?", (identity,)
        ).fetchone()
    return None if row is None else str(row[0])


def test_sub_second_model_wake_is_rejected_and_cannot_refire(
    acceptance_root: Path, monkeypatch, now: float
) -> None:
    """HIGH r3: 0 秒醒点被拒；同一过期醒点只买到一轮，不会每 tick 再醒。"""
    monkeypatch.setenv("JARVIS_THINK_PLAN", "on")
    root = acceptance_root
    clock = [now]
    wiring = _wiring(root, lambda: clock[0])
    wiring._plan_last_run = {item.topic: now for item in wiring.think_plan_policy.agenda}
    target = now - 1.0
    wiring.mind.last_next_wake_at = target
    wiring._plan_model_wake_at = target
    think_plan.record_model_wake(wiring.mind.store, target, round_number=1)
    seen = {"rounds": 0}

    def zero_wake(body: dict) -> None:
        seen["rounds"] += 1
        body["next_wake_in_s"] = 0

    _rewrite_model(wiring, zero_wake)

    before = wiring.mind.store.count("model_call")
    assert wiring.think() is True
    assert seen["rounds"] >= 1, "the expired model wake did not buy a round"
    assert wiring.mind.store.count("model_call") > before
    rounds = wiring.mind.store.entries(think_plan.ROUND_CATEGORY)
    assert rounds, "the round never applied its plan"
    assert rounds[-1]["payload"]["next_wake_in_s"] is None, "a 0 s wake was scheduled"
    assert think_plan.model_wake_at(wiring.mind.store) is None
    assert wiring._plan_model_wake_at is None
    assert wiring.mind.last_next_wake_at is None

    # A moving clock is what turns an expired write into a model call every
    # tick: the next round would write "now" again, the clear of the old
    # instant would mismatch, and the new instant would already be expired.
    calls = wiring.mind.store.count("model_call")
    for _ in range(3):
        clock[0] += 1.0
        assert wiring.think() is True
    assert wiring.mind.store.count("model_call") == calls, "the same wake fired again"


def test_expired_wake_written_by_a_slow_round_is_consumed_once(
    acceptance_root: Path, monkeypatch, now: float
) -> None:
    """HIGH r3: 轮次自己写的醒点在提交时已过期，也必须一次性消费。"""
    monkeypatch.setenv("JARVIS_THINK_PLAN", "on")
    root = acceptance_root
    clock = [now]
    wiring = _wiring(root, lambda: clock[0])
    wiring._plan_last_run = {item.topic: now for item in wiring.think_plan_policy.agenda}
    _rewrite_model(wiring, lambda body: body.__setitem__("next_wake_in_s", 60))

    real_refresh = think_plan.refresh_topics

    def slow_refresh(*args: object, **kwargs: object):
        out = real_refresh(*args, **kwargs)  # type: ignore[arg-type]
        # A topic/evidence pass that outlives the 60 s wake it just wrote: the
        # round is not woken by this wake, so only commit-time consumption can
        # retire it (clear_model_wake would see a mismatch).
        clock[0] += 600.0
        return out

    monkeypatch.setattr(think_plan, "refresh_topics", slow_refresh)
    wiring._plan_event_wake = True  # an event, not a wake, started this round

    calls = wiring.mind.store.count("model_call")
    assert wiring.think() is True
    assert wiring.mind.store.count("model_call") == calls + 1
    assert think_plan.model_wake_at(wiring.mind.store) is None, "an expired wake survived its round"
    assert wiring._plan_model_wake_at is None
    assert wiring.mind.last_next_wake_at is None

    for _ in range(2):
        clock[0] += 1.0
        assert wiring.think() is True
    assert wiring.mind.store.count("model_call") == calls + 1


def test_due_todo_stays_open_unless_the_round_names_it(
    acceptance_root: Path, monkeypatch, now: float
) -> None:
    """MEDIUM r3: 成功轮次不再顺手把到期待办全部标 done。"""
    monkeypatch.setenv("JARVIS_THINK_PLAN", "on")
    root = acceptance_root
    clock = [now]
    wiring = _wiring(root, lambda: clock[0])
    wiring._plan_last_run = {item.topic: now for item in wiring.think_plan_policy.agenda}
    identity = think_plan.add_todo(
        wiring.mind.store, trigger="到期复查", due_at=now - 1, now=now - 600
    )
    policy = wiring.think_plan_policy

    assert wiring.think() is True
    assert wiring.mind.store.entries(think_plan.ROUND_CATEGORY), "no round ran"
    assert _todo_state(wiring, identity) == "open", "an unnamed todo was consumed"
    attempts = think_plan.todo_attempts(wiring.mind.store)
    assert attempts[identity][0] == 1
    rounds = wiring.mind.store.entries(think_plan.ROUND_CATEGORY)
    assert rounds[-1]["payload"]["todos_due"] == 1
    assert rounds[-1]["payload"]["todos_done"] == 0

    # The overdue row must not wake the model again on the next tick.
    calls = wiring.mind.store.count("model_call")
    assert wiring.think() is True
    assert wiring.mind.store.count("model_call") == calls

    # After the backoff it is due again -- and still only done when named.
    clock[0] = now + think_plan.todo_retry_delay(policy.min_interval_s, 1) + 1.0
    decision = wiring._plan_precheck()
    assert decision is not None and decision["reason"] == "todo"
    _rewrite_model(wiring, lambda body: body.__setitem__("completed_todo_ids", [identity]))
    assert wiring.think() is True
    assert _todo_state(wiring, identity) == "done"


def _run_plan_thought_with_k0(outcome_type: str) -> tuple[str | None, list[int]]:
    """One plan round whose single plan thought names the due todo."""
    with tempfile.TemporaryDirectory(prefix="jarvis-think-plan-", dir=Path.home()) as temp:
        store = _store(temp)
        refs = [_seed_sir(store)]
        now = 1_800_000_000.0
        identity = think_plan.add_todo(
            store, trigger="复查端口", due_at=now - 60, now=now - 600
        )
        raw = _plan_response(refs=refs)
        raw["thoughts"][0]["todo_id"] = identity
        raw["k0_requests"] = [
            {"kind": "audit", "params": {}, "reason": "复查端口", "thought_id": "t1"}
        ]
        loop = _plan_loop(store, raw)
        loop.submit_k0_requests = lambda requests, *, call, round_number: [  # type: ignore[method-assign]
            {"type": outcome_type, "thought_id": "t1"}
        ]
        loop.step()
        return _todo_state(store, identity), list(loop.last_completed_todo_ids)


def test_plan_thought_todo_id_is_done_only_when_its_action_is_accepted() -> None:
    """MEDIUM r3: todo_id + 被受理的 k0 才算完成，被拒的不算。

    The InnerLoop only *decides* (``last_completed_todo_ids``); the daemon's
    ``_plan_todo_settle`` writes the state, and its own test covers that.
    """
    _, completed = _run_plan_thought_with_k0("k0_submitted")
    assert completed == [1]

    _, completed = _run_plan_thought_with_k0("k0_refused")
    assert completed == [], "a refused k0 request still completed the todo"


def test_wake_interrupted_before_the_model_call_backs_off(
    acceptance_root: Path, monkeypatch, now: float
) -> None:
    """MEDIUM r3: 唤醒后没发出 model_call 的中断也按指数退避重试。"""
    monkeypatch.setenv("JARVIS_THINK_PLAN", "on")
    root = acceptance_root
    clock = [now]
    wiring = _wiring(root, lambda: clock[0])
    wiring._plan_last_run = {item.topic: now for item in wiring.think_plan_policy.agenda}
    target = now - 1.0
    wiring.mind.last_next_wake_at = target
    wiring._plan_model_wake_at = target
    think_plan.record_model_wake(wiring.mind.store, target, round_number=1)
    wiring.mind.interrupt_event = threading.Event()
    wiring.mind.interrupt_event.set()

    before = wiring.mind.store.count("model_call")
    assert wiring.think() is True
    assert wiring.mind.store.count("model_call") == before
    assert wiring._plan_pending_wake is not None, "the wake was dropped by an interrupt"
    assert float(wiring._plan_pending_wake["at"]) == pytest.approx(target)  # type: ignore[arg-type]
    assert wiring._plan_wake_failures == 1
    assert wiring._plan_wake_retry_at > clock[0]

    # Inside the backoff the same instant must not call the model: without the
    # fix, the very next tick fired it again.
    wiring.mind.interrupt_event.clear()
    clock[0] += 1.0
    assert wiring.think() is True
    assert wiring.mind.store.count("model_call") == before
    assert wiring._plan_wake_failures == 1

    # After the backoff the wake is retried and consumed as usual.
    clock[0] = wiring._plan_wake_retry_at + 1.0
    assert wiring.think() is True
    assert wiring.mind.store.count("model_call") > before
    assert wiring._plan_pending_wake is None
    assert think_plan.model_wake_at(wiring.mind.store) is None


def test_topic_scan_cursor_cannot_skip_rows_written_during_the_scan(monkeypatch) -> None:
    """LOW r3: 游标只推进到扫描前的水位，并发写入的证据不会被永久跳过。"""
    with tempfile.TemporaryDirectory(prefix="jarvis-think-plan-", dir=Path.home()) as temp:
        store = _store(temp)
        topic = "服务器安全"
        state = think_plan.Topic(topic, status="open")
        real = think_plan.evidence_since
        late: dict[str, int] = {}

        def racing(s: MindStore, name: str, after: int, **kwargs: object) -> int | None:
            out = real(s, name, after, **kwargs)  # type: ignore[arg-type]
            if name == topic and "seq" not in late:
                # A writer lands evidence between the query and the cursor
                # write; the old cursor used the post-query global seq and
                # swallowed this row for good.
                s.ingest("conversation", {"text": f"{topic} 迟到告警"}, source="sir")
                late["seq"] = int(s.latest_seq())
            return out

        monkeypatch.setattr(think_plan, "evidence_since", racing)
        topics = think_plan.refresh_topics(
            store, {topic: state}, [topic], round_number=1, now=1_000.0
        )
        assert late["seq"] > 0
        assert topics[topic].scanned_seq < late["seq"], "the cursor jumped over a late row"
        # And the next scan really sees it.
        found = think_plan.evidence_since(
            store, topic, topics[topic].scanned_seq, keywords=(topic,)
        )
        assert found is not None


def test_model_error_keeps_the_todo_open_but_backs_off(
    acceptance_root: Path, monkeypatch, now: float
) -> None:
    """MEDIUM r3: 提供方失败不等于待办完成（只记一次尝试，退避由冷却表管）。"""
    monkeypatch.setenv("JARVIS_THINK_PLAN", "on")
    root = acceptance_root
    clock = [now]
    wiring = _wiring(root, lambda: clock[0])
    wiring._plan_last_run = {item.topic: now for item in wiring.think_plan_policy.agenda}
    identity = think_plan.add_todo(
        wiring.mind.store, trigger="到期复查", due_at=now - 1, now=now - 600
    )

    def boom(prompt: str):
        raise RuntimeError("provider down")

    wiring.raw_model = boom
    # The failed call is swallowed into a failed round by the mind (not raised
    # out of think()); what matters is the todo bookkeeping.
    assert wiring.think() in (True, False)
    assert _todo_state(wiring, identity) == "open", "a provider failure consumed the todo"
    attempts = think_plan.todo_attempts(wiring.mind.store)
    assert attempts[identity][0] == 1
    assert 0.0 < attempts[identity][1] <= clock[0] + 1.0
