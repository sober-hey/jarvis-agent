"""Self-awareness seam: K0 receipts, 24h checkup, topic stagnation, shelving.

Positives: a refusal names the kind's legal params and a minimal example; the
next round's context contains both; three identical refusals in a row produce an
explicit repair line; an argv request is accepted; the checkup reports real
numbers and renders "—" for absent sources; a repeated topic escalates once it
crosses the threshold; shelving removes it for 24h.

Negatives: two refusals are not a streak; an unchanged checkup is not re-sent;
a topic with a successful action is not escalated; the contract table and the
handlers' PARAM_KEYS cannot drift apart.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

SRC = str(Path(__file__).resolve().parent.parent / "src")
if sys.path[:1] != [SRC]:
    sys.path.insert(0, SRC)
# Keep the real package and its cached submodules together during collection.
# Only the CLI module from packaging/ may be discarded.
if "jarvis" in sys.modules and not hasattr(sys.modules["jarvis"], "__path__"):
    sys.modules.pop("jarvis", None)

import capabilities  # noqa: E402
import mind_governance  # noqa: E402
from dlc_port import adapter  # noqa: E402
from inner_loop import MindStore  # noqa: E402
from inner_runtime import K0_EXECUTION_NOTE, InnerLoop, K0_REQUESTS_INSTRUCTIONS, validate  # noqa: E402
from k0_tasks_runtime import K0TaskService  # noqa: E402

import sys as _sys
import pathlib as _pathlib
_src = str(_pathlib.Path(__file__).resolve().parents[1] / "src")
while _src in _sys.path:
    _sys.path.remove(_src)
_sys.path.insert(0, _src)
_j = _sys.modules.get("jarvis")
if _j is not None and not hasattr(_j, "__path__"):
    del _sys.modules["jarvis"]

from jarvis.k0.tasks import TaskRunner  # noqa: E402
from jarvis.k0.tasks import contract  # noqa: E402
from jarvis.k0.tasks.handlers import registry as handler_registry  # noqa: E402
from jarvis.k0.tasks.self_dispatch import SelfDispatch  # noqa: E402

GAP = "gap:2ce5a44131c5f0572ccaceba"
# 无法从账本判定来源时，搁置 reason 必须写明的否定声明（见 apply_shelves）。
DECL = "非 Sir 请求、非告警"


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    mind_governance.reset_cache()
    yield
    mind_governance.reset_cache()


@pytest.fixture(autouse=True)
def _governance_paths_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """这组用例钉的是 dlc 治理路径（rdp5+）本身的行为，统一把开关打开。

    开关默认 ``off`` 时走的是 rdp4 老路；"off 等于生产基线"由
    ``test_dlc_port.py::test_governance_off_matches_production`` 单独钉住，
    这里每条用例各写一遍 setenv 只是噪声。
    """
    monkeypatch.setenv("JARVIS_DLC_GAP_FILTER", "on")


@pytest.fixture
def roots() -> Iterator[tuple[Path, Path]]:
    with tempfile.TemporaryDirectory(dir=Path.home()) as mind_name:
        mind = Path(mind_name)
        mind.chmod(0o700)
        with tempfile.TemporaryDirectory() as k0_name:
            yield mind, Path(k0_name)


def service_for(k0_root: Path) -> K0TaskService:
    runner = TaskRunner(k0_root)
    return K0TaskService(runner, session_id="mind:test:1", dispatch=SelfDispatch(runner))


def envelope(**overrides: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "thoughts": [
            {
                "id": "t1",
                "kind": "plan",
                "text": "召回 超时 又一次，先发一个最小探针",
                "refs": [],
            }
        ],
        "resolved_questions": [],
        "relevance": [],
        "scheduler_question": None,
        "belief_updates": [],
        "knowledge_gaps": [],
        "outreach_intents": [],
        "k0_requests": [],
        "shelve_topics": [],
    }
    doc.update(overrides)
    return doc


def text_of(**overrides: Any) -> str:
    return json.dumps(envelope(**overrides), ensure_ascii=False)


def loop_with(mind: Path, service: K0TaskService | None, *bodies: str) -> InnerLoop:
    calls = iter(bodies)

    def call(_prompt: str) -> dict[str, Any]:
        try:
            return {"text": next(calls)}
        except StopIteration:
            return {"text": json.dumps(envelope())}

    return InnerLoop(
        MindStore(mind), call, catalog=capabilities.fixture_catalog(), k0_service=service
    )


# --------------------------------------------------------------- contract


def test_contract_matches_every_handler_param_set() -> None:
    # registry() maps kind -> KindSpec; the modules (and their PARAM_KEYS) are
    # the source of truth this table must not drift away from.
    from jarvis.k0.tasks.handlers import _IMPLEMENTATIONS

    modules = {kind: module.PARAM_KEYS for kind, module in _IMPLEMENTATIONS.items()}
    assert contract.validate_table(modules) == []


def test_every_kind_explains_legal_params_and_one_example() -> None:
    for kind in contract.CONTRACTS:
        assert contract.legal_params(kind)
        assert contract.example(kind)
        clause = contract.allowed_clause(kind)
        assert "合法参数" in clause and "示例" in clause
    # The model-facing prompt must carry the same four actionable kinds and the
    # argv shape it previously guessed wrong.
    for kind in ("sandbox.exec", "workspace.write", "web.fetch", "device.command"):
        assert kind in K0_REQUESTS_INSTRUCTIONS
    note = "K0执行通道：k0_requests申请sandbox.exec读文件/跑命令/提交git、workspace.write写文件；见k0_feedback。"
    assert K0_EXECUTION_NOTE == note
    assert K0_REQUESTS_INSTRUCTIONS.startswith(note)
    assert len(note.encode("utf-8")) <= 200
    assert '"argv":["pwd"]' in K0_REQUESTS_INSTRUCTIONS
    assert contract.SYSTEM_ONLY_PARAMS == {"sandbox.exec": frozenset({"run_as_uid", "run_as_gid"})}
    assert contract.legal_params("sandbox.exec") == [
        "argv", "cwd", "stdin", "cpu_s", "memory_mb", "procs", "note"
    ]
    assert "run_as_uid" not in K0_REQUESTS_INSTRUCTIONS
    assert "run_as_gid" not in K0_REQUESTS_INSTRUCTIONS
    assert "jarvisvendor" not in K0_REQUESTS_INSTRUCTIONS
    assert "root.exec" not in contract.allowed_clause("not.a.kind")
    assert "skill.generate" not in contract.allowed_clause("not.a.kind")
    assert "/usr/bin/id" not in contract.allowed_clause("not.a.kind")
    assert "daily_note" not in contract.allowed_clause("not.a.kind")
    assert "root.exec" not in K0_REQUESTS_INSTRUCTIONS
    assert "skill.generate" not in K0_REQUESTS_INSTRUCTIONS
    assert "4294967294" not in contract.allowed_clause("sandbox.exec")
    assert "禁止 0" not in contract.allowed_clause("sandbox.exec")
    assert "run_as_gid" not in contract.allowed_clause("sandbox.exec")
    assert "docs/k0" not in K0_REQUESTS_INSTRUCTIONS


def test_skill_generate_is_prompt_gated_but_available_to_inner_thoughts(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from inner_runtime import self_skill_prompt_suffix

    assert contract.SYSTEM_ONLY_KINDS == frozenset({"root.exec"})
    assert contract.PROMPT_HIDDEN_KINDS == frozenset({"skill.generate"})
    assert "skill.generate" not in K0_REQUESTS_INSTRUCTIONS
    assert "skill.generate" in self_skill_prompt_suffix({"JARVIS_SELF_SKILL": "shadow"})

    _mind, k0_root = roots
    monkeypatch.setenv("JARVIS_SELF_SKILL", "shadow")
    service = service_for(k0_root)
    outcome = service.thought_request(
        kind="skill.generate",
        params={
            "name": "small-skill",
            "version": "1.0.0",
            "description": "A small pure function",
            "code": "def run(value):\n    return value\n",
            "tests": "",
        },
        trace={
            "session_id": "mind:test:1",
            "turn_id": "call-skill",
            "round_index": 1,
            "intent_seq": 1,
            "utterance": "起草一个小技能",
        },
    )
    assert outcome["type"] == "k0_submitted"
    assert outcome["kind"] == "skill.generate"
    assert service.runner.journal.get(outcome["job_id"])["kind"] == "skill.generate"


# ----------------------------------------------------------- k0 receipts


def test_refusal_receipt_names_argv_and_example(roots: tuple[Path, Path]) -> None:
    mind, k0_root = roots
    service = service_for(k0_root)
    outcome = service.thought_request(
        kind="sandbox.exec",
        params={"cmd": "pwd"},
        trace={
            "session_id": "mind:test:1",
            "turn_id": "call-1",
            "round_index": 1,
            "intent_seq": 1,
            "utterance": "跑一条 pwd",
        },
    )
    assert outcome["state"] == "refused"
    assert outcome["error_code"] == "unknown_param"
    assert "argv" in outcome["detail"]
    assert "argv" in outcome["legal_params"]
    assert outcome["example"] == {"argv": ["pwd"]}


def test_root_exec_is_refused_to_internal_thoughts_without_a_demo(roots: tuple[Path, Path]) -> None:
    mind, k0_root = roots
    service = service_for(k0_root)
    inner = loop_with(mind, service)
    outcomes = inner.submit_k0_requests(
        [{"kind": "root.exec", "params": {"argv": ["/usr/bin/id"], "reason": "核验当前执行身份"},
          "reason": "阻止内部越权", "thought_id": "t1"}],
        call={"id": "call-root"},
        round_number=1,
    )
    outcome = outcomes[0]
    assert outcome["state"] == "refused"
    assert outcome["error_code"] == "inner_kind_forbidden"
    assert "root.exec" not in outcome.get("detail", "")
    assert "legal_params" not in outcome
    assert "example" not in outcome
    journal_rows = service.runner.journal.self_inits(session_id="mind:test:1")
    assert len(journal_rows) == 1
    assert journal_rows[0]["kind"] == "root.exec"
    assert service.runner.journal.jobs(limit=10) == []
    assert journal_rows[0]["params"] == {"argv": ["/usr/bin/id"], "reason": "核验当前执行身份"}
    feedback_blob = json.dumps(mind_governance.k0_feedback(inner.store), ensure_ascii=False)
    assert "root.exec" not in feedback_blob
    assert "argv" not in feedback_blob
    assert "/usr/bin/id" not in feedback_blob
    assert "核验当前执行身份" not in feedback_blob


def test_internal_thoughts_cannot_select_sandbox_identity(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvis.k0.tasks.handlers import sandbox_exec

    monkeypatch.setattr(sandbox_exec, "sandbox_identity_problem", lambda _uid, _gid: "")
    mind, k0_root = roots
    service = service_for(k0_root)
    inner = loop_with(mind, service)
    outcomes = inner.submit_k0_requests(
        [{"kind": "sandbox.exec", "params": {
            "argv": ["/bin/true"], "run_as_uid": 1234, "run_as_gid": 1234,
        }, "reason": "请求改变执行身份"}],
        call={"id": "call-identity"},
        round_number=1,
    )
    outcome = outcomes[0]
    assert outcome["state"] == "refused"
    assert outcome["error_code"] == "unknown_param"
    blocked_terms = ("run_as_uid", "run_as_gid", "jarvisvendor")
    assert all(term not in outcome.get("detail", "") for term in blocked_terms)
    assert outcome["legal_params"] == [
        "argv", "cwd", "stdin", "cpu_s", "memory_mb", "procs", "note"
    ]
    feedback = mind_governance.k0_feedback(inner.store)
    assert feedback is not None
    request = feedback["requests"][-1]
    feedback_blob = json.dumps(feedback, ensure_ascii=False)
    assert all(term not in feedback_blob for term in blocked_terms)
    assert request["legal_params"] == [
        "argv", "cwd", "stdin", "cpu_s", "memory_mb", "procs", "note"
    ]


def test_argv_request_is_accepted(roots: tuple[Path, Path]) -> None:
    mind, k0_root = roots
    service = service_for(k0_root)
    outcome = service.thought_request(
        kind="sandbox.exec",
        params={"argv": ["pwd"]},
        trace={
            "session_id": "mind:test:1",
            "turn_id": "call-1",
            "round_index": 1,
            "intent_seq": 1,
            "utterance": "跑一条 pwd",
        },
    )
    assert outcome["type"] == "k0_submitted"
    assert outcome["kind"] == "sandbox.exec"
    assert outcome["job_id"]


def test_next_round_context_contains_refusal_argv_and_example(roots: tuple[Path, Path]) -> None:
    mind, k0_root = roots
    service = service_for(k0_root)
    receipt = service.thought_request(
        kind="sandbox.exec",
        params={"cmd": "pwd"},
        trace={
            "session_id": "mind:test:1",
            "turn_id": "call-1",
            "round_index": 1,
            "intent_seq": 1,
            "utterance": "跑一条 pwd",
        },
    )
    store = MindStore(mind)
    store.append("k0_intent", dict(receipt), source="k0")
    inner = loop_with(mind, service)
    context = inner.context()
    blob = json.dumps(context, ensure_ascii=False)
    assert "k0_feedback" in context
    assert "argv" in blob
    assert "sandbox.exec" in blob


def test_three_refusals_escalate_to_repair(roots: tuple[Path, Path]) -> None:
    mind, k0_root = roots
    store = MindStore(mind)
    for index in range(3):
        store.append(
            "k0_intent",
            {
                "type": "k0_refused",
                "kind": "sandbox.exec",
                "state": "refused",
                "error_code": "unknown_param",
                "detail": "unsupported params: ['cmd']；合法参数：argv(必填:字符串数组)",
                "legal_params": ["argv", "cwd", "stdin", "cpu_s", "memory_mb", "procs", "note"],
                "example": {"argv": ["pwd"]},
                "round_index": index,
            },
            source="k0",
        )
    feedback = mind_governance.k0_feedback(store)
    assert feedback["repair"]["streak"] == 3
    assert "argv" in feedback["repair"]["message"]
    assert "正确写法" in feedback["repair"]["message"]


def test_two_refusals_do_not_escalate(roots: tuple[Path, Path]) -> None:
    mind, _k0 = roots
    store = MindStore(mind)
    for index in range(2):
        store.append(
            "k0_intent",
            {
                "type": "k0_refused",
                "kind": "sandbox.exec",
                "state": "refused",
                "error_code": "unknown_param",
                "detail": "unsupported params: ['cmd']",
                "round_index": index,
            },
            source="k0",
        )
    assert "repair" not in mind_governance.k0_feedback(store)


# --------------------------------------------------------------- checkup


def _trace(root: Path, rows: list[dict[str, Any]]) -> None:
    folder = root / "turn-traces"
    folder.mkdir(exist_ok=True)
    (folder / "current.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )


def _daemon(root: Path, pending: int, failed: int) -> None:
    db = sqlite3.connect(root / "daemon.db")
    try:
        db.execute(
            "CREATE TABLE sense_retry(event_id TEXT PRIMARY KEY, failures INTEGER, "
            "next_at REAL, state TEXT, reason TEXT)"
        )
        for index in range(pending):
            db.execute(
                "INSERT INTO sense_retry VALUES(?,?,?,?,?)",
                (f"e{index}", 3 if index < failed else 0, 0.0, "pending", "ModelOutcomeUnknown"),
            )
        db.commit()
    finally:
        db.close()


def test_checkup_fields_render_and_dash(roots: tuple[Path, Path]) -> None:
    mind, _k0 = roots
    now = datetime.now(UTC)
    _trace(
        mind,
        [
            {
                "phase": "inner",
                "ts": (now - timedelta(minutes=5)).isoformat(),
                "usage": {"total_tokens": 1000},
            },
            {
                "phase": "inner",
                "ts": (now - timedelta(minutes=3)).isoformat(),
                "usage": {"total_tokens": 2000},
            },
            {
                "phase": "chat",
                "ts": (now - timedelta(minutes=2)).isoformat(),
                "usage": {"total_tokens": 9999},
            },
            {
                "phase": "inner",
                "ts": (now - timedelta(hours=25)).isoformat(),
                "usage": {"total_tokens": 8888},
            },
        ],
    )
    _daemon(mind, 7, 4)
    store = MindStore(mind)
    store.append("thought", {"kind": "inference", "text": "召回 超时"}, source="test")
    store.append("thought", {"kind": "review", "text": "执行 通道 空白"}, source="test")
    store.append(
        "k0_intent",
        {"type": "k0_refused", "state": "refused", "kind": "sandbox.exec", "error_code": "unknown_param"},
        source="k0",
    )
    store.append(
        "k0_result",
        {"type": "k0_result", "kind": "workspace.write", "state": "SUCCEEDED"},
        source="k0",
    )
    store.append(
        "recall",
        {"diagnostics": {"status": "timeout", "channels": {}}},
        source="curiosity",
    )
    summary = mind_governance.collect_checkup(mind, store, now=now)
    assert summary["calls"] == 2
    assert summary["tokens"] == 3000
    assert summary["thoughts"] == {"inference": 1, "review": 1}
    assert summary["actions"] == 1
    assert summary["refusals"] == {"unknown_param": 1}
    assert summary["sense_pending"] == 7
    assert summary["sense_failed"] == 4
    assert summary["recall_timeouts"] == 1
    text = mind_governance.render_checkup(summary)
    assert len(text) <= mind_governance.CHECKUP_CHARS
    assert "0.3万token" in text
    assert "待7/失败≥3 4" in text


def test_checkup_dashes_when_sources_are_absent(roots: tuple[Path, Path]) -> None:
    mind, _k0 = roots
    store = MindStore(mind)
    summary = mind_governance.collect_checkup(mind, store)
    assert summary["calls"] is None and summary["tokens"] is None
    assert summary["sense_pending"] is None and summary["sense_failed"] is None
    text = mind_governance.render_checkup(summary)
    assert "—" in text
    assert len(text) <= mind_governance.CHECKUP_CHARS


def test_unchanged_checkup_is_not_repeated(roots: tuple[Path, Path]) -> None:
    mind, _k0 = roots
    now = datetime.now(UTC)
    _trace(
        mind,
        [{"phase": "inner", "ts": (now - timedelta(minutes=1)).isoformat(), "usage": {"total_tokens": 1000}}],
    )
    store = MindStore(mind)
    summary = mind_governance.collect_checkup(mind, store, now=now)
    first = mind_governance.checkup_due(mind, summary, now=now)
    assert first is not None
    assert mind_governance.checkup_due(mind, summary, now=now + timedelta(minutes=1)) is None
    changed = dict(summary)
    changed["tokens"] = 9000
    assert mind_governance.checkup_due(mind, changed, now=now + timedelta(minutes=20)) is not None


def test_view_skips_checkup_when_no_source_exists(roots: tuple[Path, Path]) -> None:
    mind, _k0 = roots
    store = MindStore(mind)
    assert mind_governance.view(store, now=datetime.now(UTC)) == {}


# ---------------------------------------------------------------- topics


TOPIC_TEXTS = (
    "这轮召回又超时了，词法通道空着，重试也失败",
    "本轮召回还是超时，诊断里只剩语义通道按时回来",
    "召回再次超时，上下文被削掉一角，重试标记为失败",
    "又一次召回超时，词法那段没回来，语义倒是通的",
)


def _bulk(
    store: MindStore,
    rows: list[tuple[str, dict[str, Any], list[str]]],
    *,
    stamp: datetime | None = None,
) -> None:
    """Insert many entries in one transaction (fixtures, not production)."""
    when = (stamp or datetime.now(UTC)).isoformat()
    with store.connection() as db:
        db.executemany(
            "INSERT INTO entries(id,category,created_at,source,payload,refs) VALUES(?,?,?,?,?,?)",
            [
                (
                    uuid.uuid4().hex,
                    category,
                    when,
                    "test",
                    json.dumps(payload, ensure_ascii=False),
                    json.dumps(refs),
                )
                for category, payload, refs in rows
            ],
        )


def test_view_injects_checkup_only_once_per_window(roots: tuple[Path, Path]) -> None:
    """Three rounds in a row, one injection: the gate runs every round.

    The old code cached ``checkup_due``'s *result*, so the first "deliver"
    decision was replayed on every round for the whole 10-minute TTL.
    """
    mind, _k0 = roots
    now = datetime.now(UTC)
    _trace(
        mind,
        [
            {
                "phase": "inner",
                "ts": (now - timedelta(minutes=1)).isoformat(),
                "usage": {"total_tokens": 1000},
            }
        ],
    )
    store = MindStore(mind)
    seen = []
    for _round in range(3):
        seen.append("self_checkup" in mind_governance.view(store, now=now))
    assert seen == [True, False, False]


def test_a_single_refusal_carries_structured_legal_params(roots: tuple[Path, Path]) -> None:
    """One refusal, not three, already tells the model what to send."""
    mind, k0_root = roots
    service = service_for(k0_root)
    receipt = service.thought_request(
        kind="sandbox.exec",
        params={"cmd": "pwd", "exec_command_with_timeout_seconds": 30, "n" * 180: 1},
        trace={
            "session_id": "mind:test:1",
            "turn_id": "call-9",
            "round_index": 2,
            "intent_seq": 7,
            "utterance": "我想在沙箱里跑一下 pwd 看看当前目录",
        },
    )
    store = MindStore(mind)
    store.append("k0_intent", dict(receipt), source="k0")
    feedback = mind_governance.k0_feedback(store)
    request = feedback["requests"][-1]
    # Structured contract survives even though the detail is truncated.
    assert request["legal_params"] == ["argv", "cwd", "stdin", "cpu_s", "memory_mb", "procs", "note"]
    assert request["example"] == {"argv": ["pwd"]}
    assert len(request["detail"]) <= 200
    # The 180-char bogus key is capped inside the detail, so the contract clause
    # (which the handler now writes first) is still what the model reads.
    assert "合法参数" in request["detail"] and "argv" in request["detail"]
    assert request["detail"].startswith("合法参数")  # contract first, keys capped
    assert request["turn_id"] == "call-9" and request["round_index"] == 2
    assert request.get("job_id") is None  # refusals carry no job
    assert "repair" not in feedback  # one refusal is not a streak


def test_feedback_never_attributes_an_old_success_to_this_round(roots: tuple[Path, Path]) -> None:
    """A stale SUCCEEDED for the same kind must not read as the current outcome."""
    mind, _k0 = roots
    store = MindStore(mind)
    store.append(
        "k0_result",
        {"type": "k0_result", "kind": "sandbox.exec", "state": "SUCCEEDED", "job_id": "job-old"},
        source="k0",
    )
    store.append(
        "k0_intent",
        {
            "type": "k0_refused",
            "kind": "sandbox.exec",
            "state": "refused",
            "error_code": "unknown_param",
            "detail": "unsupported params: ['cmd']",
            "turn_id": "call-new",
            "round_index": 4,
            "job_id": None,
        },
        source="k0",
    )
    feedback = mind_governance.k0_feedback(store)
    assert feedback["requests"][-1]["kind"] == "sandbox.exec"
    assert feedback["requests"][-1]["state"] == "refused"
    # The old success is not in `results` (no matching job_id / turn).
    assert all(row.get("job_id") != "job-old" for row in feedback["results"])


def test_held_self_review_receipt_is_visible_to_next_thought(
    roots: tuple[Path, Path],
) -> None:
    mind, _k0 = roots
    store = MindStore(mind)
    store.append(
        "k0_intent",
        {
            "type": "k0_refused", "state": "held", "kind": "sandbox.exec",
            "error_code": "no_review_model_assigned",
            "detail": "自审拦截，未分配复核模型。重发相同请求无效。",
            "turn_id": "turn-held", "round_index": 7, "job_id": None,
            "retryable": False,
        },
        source="k0",
    )
    feedback = mind_governance.k0_feedback(store)
    assert feedback is not None
    request = feedback["requests"][-1]
    assert request["error_code"] == "no_review_model_assigned"
    assert request["detail"].startswith("自审拦截")
    assert request["state"] == "held"


def test_feedback_reports_only_the_current_turns_requests(roots: tuple[Path, Path]) -> None:
    mind, _k0 = roots
    store = MindStore(mind)
    store.append(
        "k0_intent",
        {"state": "refused", "kind": "web.fetch", "error_code": "unknown_param", "turn_id": "turn-a"},
        source="k0",
    )
    store.append(
        "k0_intent",
        {"state": "refused", "kind": "sandbox.exec", "error_code": "unknown_param", "turn_id": "turn-b"},
        source="k0",
    )
    feedback = mind_governance.k0_feedback(store)
    assert feedback["turn"]["turn_id"] == "turn-b"
    assert [row["kind"] for row in feedback["requests"]] == ["sandbox.exec"]


def test_feedback_stops_replaying_after_the_window(roots: tuple[Path, Path]) -> None:
    """An old refusal must not be replayed every round forever."""
    mind, _k0 = roots
    store = MindStore(mind)
    store.append(
        "k0_intent",
        {"state": "refused", "kind": "sandbox.exec", "error_code": "unknown_param"},
        source="k0",
    )
    fresh = mind_governance.k0_feedback(store, now=datetime.now(UTC))
    assert fresh and fresh["requests"]
    later = datetime.now(UTC) + mind_governance.K0_FEEDBACK_WINDOW + timedelta(minutes=1)
    assert mind_governance.k0_feedback(store, now=later) is None


def test_correlated_result_is_reported_for_its_own_request(roots: tuple[Path, Path]) -> None:
    mind, _k0 = roots
    store = MindStore(mind)
    store.append(
        "k0_intent",
        {"state": "submitted", "kind": "sandbox.exec", "job_id": "job-1", "turn_id": "turn-a"},
        source="k0",
    )
    store.append(
        "k0_result",
        {"state": "SUCCEEDED", "kind": "sandbox.exec", "job_id": "job-1", "turn_id": "turn-a"},
        source="k0",
    )
    store.append(
        "k0_intent",
        {"state": "submitted", "kind": "web.fetch", "job_id": "job-2", "turn_id": "turn-b"},
        source="k0",
    )
    feedback = mind_governance.k0_feedback(store)
    assert feedback["turn"]["turn_id"] == "turn-b"
    assert feedback["results"] == []  # job-1's success is not turn-b's outcome


def test_concurrent_shelves_do_not_overwrite_each_other(roots: tuple[Path, Path]) -> None:
    """Whole-file state writes must be serialized across writers."""
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    busy = "0123456789abcdef"
    # Three, not six: view() shows TOPIC_VIEW_SLOTS and apply_shelves only takes
    # what was shown, so a single round can park at most three topics. Three
    # concurrent writers still race the same whole-file read-modify-write.
    gaps = ["gap:" + (busy[index] * 22) for index in range(3)]
    rows = [
        ("thought", {"kind": "idle", "text": f"话题 {gap} 又出现 {index}"}, [gap])
        for gap in gaps
        for index in range(mind_governance.TOPIC_THRESHOLD)
    ]
    _bulk(store, rows)
    assert {t["topic"] for t in mind_governance.topic_report(store, now=now)} == set(gaps)
    from concurrent.futures import ThreadPoolExecutor

    def park(gap: str) -> list[dict[str, Any]]:
        return mind_governance.apply_shelves(
            store, [{"topic": gap, "reason": f"{gap} 先放一天；{DECL}"}], now=now
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(park, gaps))
    assert sum(1 for applied in results if applied) == len(gaps)
    state = mind_governance.load_state(mind)
    assert set(state["topics"]) == set(gaps)
    assert len(store.entries("topic_shelved")) == len(gaps)
    assert not list(mind.glob("*.tmp"))


def _seed_topic(store: MindStore, count: int, *, refs: list[str] | None = None) -> None:
    for index in range(count):
        store.append(
            "thought",
            {"kind": "idle", "text": TOPIC_TEXTS[index % len(TOPIC_TEXTS)] + f"（第{index}次）"},
            source="test",
            refs=refs or [],
        )


def test_repeated_keyword_topic_escalates(roots: tuple[Path, Path]) -> None:
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    _seed_topic(store, mind_governance.TOPIC_THRESHOLD + 2)
    topics = mind_governance.topic_report(store, now=now)
    assert topics, "a repeated topic must surface"
    top = topics[0]
    assert top["count"] >= mind_governance.TOPIC_THRESHOLD
    assert "召回" in top["label"] and "超时" in top["label"]
    assert "已出现" in top["instruction"] and "shelve_topics" in top["instruction"]


def test_below_threshold_topic_is_silent(roots: tuple[Path, Path]) -> None:
    """Negative guard for the escalation threshold itself."""
    mind, _k0 = roots
    store = MindStore(mind)
    _seed_topic(store, mind_governance.TOPIC_THRESHOLD - 1)
    assert mind_governance.topic_report(store, now=datetime.now(UTC)) == []


def test_repeated_gap_topic_escalates_and_only_success_suppresses(roots: tuple[Path, Path]) -> None:
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    _seed_topic(store, mind_governance.TOPIC_THRESHOLD, refs=[GAP])
    topics = mind_governance.topic_report(store, now=now)
    assert [t["topic"] for t in topics] == [GAP]
    # Negative control: an *intent* is not progress. Writing one intent used to
    # silence the escalation while its text promised it checked for success.
    store.append("action", {"state": "intent"}, source="test", refs=[GAP])
    assert [t["topic"] for t in mind_governance.topic_report(store, now=now)] == [GAP]
    store.append("action", {"state": "failed"}, source="test", refs=[GAP])
    assert [t["topic"] for t in mind_governance.topic_report(store, now=now)] == [GAP]
    # A successful result that carries the topic ref is progress.
    store.append("k0_result", {"state": "SUCCEEDED", "kind": "sandbox.exec"}, source="k0", refs=[GAP])
    assert mind_governance.topic_report(store, now=now) == []


def test_bare_and_prefixed_belief_refs_are_the_same_topic(roots: tuple[Path, Path]) -> None:
    """A belief cited bare and with its prefix must not split into two topics.

    Both spellings reach the same belief, but neither used to reach the agenda:
    ``_gap_topics`` skipped every non-gap ref and keyword topics skip ref'd
    thoughts, so a belief-cited stagnation was invisible in both paths.
    """
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    belief = "ab12" * 8
    for index in range(mind_governance.TOPIC_THRESHOLD):
        ref = belief if index % 2 else "belief:" + belief
        store.append(
            "thought",
            {"kind": "idle", "text": f"同一件事又挂在这里（{index}）"},
            source="test",
            refs=[ref],
        )
    topics = mind_governance.topic_report(store, now=now)
    assert [t["topic"] for t in topics] == ["belief:" + belief]
    assert topics[0]["count"] == mind_governance.TOPIC_THRESHOLD


def test_shelving_expires_back_onto_the_agenda_after_24h(roots: tuple[Path, Path]) -> None:
    """Real 24h must restore the topic with no new thoughts in between.

    The old test moved ``shelved_until`` into the past instead of moving the
    clock, which kept the seeded thoughts inside the 24h window and hid the bug:
    in production the thoughts slide out of the window while parked, so an
    expired topic simply disappeared.
    """
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    _seed_topic(store, mind_governance.TOPIC_THRESHOLD + 1, refs=[GAP])
    topic = mind_governance.topic_report(store, now=now)[0]
    applied = mind_governance.apply_shelves(
        store, [{"topic": topic["topic"], "reason": f"证据源不可达，不再重复；{DECL}"}], now=now
    )
    assert applied and applied[0]["topic"] == GAP
    assert mind_governance.topic_report(store, now=now + timedelta(hours=1)) == []
    # No new thoughts, clock past both the shelve and the 24h window.
    later = now + timedelta(hours=25)
    again = mind_governance.topic_report(store, now=later)
    assert [t["topic"] for t in again] == [GAP]
    assert again[0]["recovered"] is True
    assert again[0]["count"] == mind_governance.TOPIC_THRESHOLD + 1


def test_shelve_rejects_a_topic_that_is_not_escalated(roots: tuple[Path, Path]) -> None:
    """The model cannot park a fingerprint it was never shown."""
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    _seed_topic(store, mind_governance.TOPIC_THRESHOLD, refs=[GAP])
    applied = mind_governance.apply_shelves(
        store, [{"topic": "gap:" + "f" * 22, "reason": "随便写一个"}], now=now
    )
    assert applied == []
    rejected = store.entries("topic_shelve_rejected", 1)
    assert rejected and rejected[-1]["payload"]["why"] == "not_escalated"
    assert mind_governance.load_state(mind)["topics"] == {}


def test_shelve_cannot_renew_inside_its_own_window(roots: tuple[Path, Path]) -> None:
    """Calling shelve again while parked must not extend the deadline."""
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    _seed_topic(store, mind_governance.TOPIC_THRESHOLD, refs=[GAP])
    first = mind_governance.apply_shelves(
        store, [{"topic": GAP, "reason": f"先放一天；{DECL}"}], now=now
    )
    assert first
    deadline = mind_governance.load_state(mind)["topics"][GAP]["shelved_until"]
    second = mind_governance.apply_shelves(
        store, [{"topic": GAP, "reason": "再续一天"}], now=now + timedelta(hours=12)
    )
    assert second == []
    assert mind_governance.load_state(mind)["topics"][GAP]["shelved_until"] == deadline
    assert store.entries("topic_shelve_rejected", 1)[-1]["payload"]["why"] == "already_shelved"


def test_protected_topics_cannot_be_shelved(roots: tuple[Path, Path]) -> None:
    """Sir's requests, security alerts and server faults stay on the agenda."""
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    texts = (
        "Sir 明确要求明天之前把这件事做完，不能再拖",
        "安全告警：证书快过期了，必须换掉",
        "服务器又挂了，502 一直回，得先恢复服务",
    )
    for text in texts:
        for index in range(mind_governance.TOPIC_THRESHOLD):
            store.append(
                "thought", {"kind": "idle", "text": f"{text}（{index}）"}, source="test"
            )
    topics = mind_governance.topic_report(store, now=now)
    assert topics, "protected topics still escalate (protection is about shelving)"
    applied = mind_governance.apply_shelves(
        store, [{"topic": t["topic"], "reason": "先放一天"} for t in topics[:2]], now=now
    )
    assert applied == []
    reasons = {row["payload"]["why"] for row in store.entries("topic_shelve_rejected")}
    assert reasons == {"protected"}


def test_cumulative_shelving_hits_the_cap_and_forces_the_topic_back(
    roots: tuple[Path, Path]
) -> None:
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    _seed_topic(store, mind_governance.TOPIC_THRESHOLD + 1, refs=[GAP])
    clock = now
    for _round in range(mind_governance.SHELVE_MAX_TOTAL_HOURS // mind_governance.SHELVE_HOURS):
        assert mind_governance.apply_shelves(
            store, [{"topic": GAP, "reason": f"还是没做完；{DECL}"}], now=clock
        )
        clock += timedelta(hours=mind_governance.SHELVE_HOURS + 1)
        assert mind_governance.topic_report(store, now=clock), "expired shelve returns"
    assert mind_governance.apply_shelves(
        store, [{"topic": GAP, "reason": "再放一天"}], now=clock
    ) == []
    assert store.entries("topic_shelve_rejected", 1)[-1]["payload"]["why"] == "cumulative_cap"
    # Forced back onto the agenda, and the checkup names it.
    forced = mind_governance.topic_report(store, now=clock)
    assert [t["topic"] for t in forced] == [GAP]
    assert forced[0]["shelve_capped"] is True
    summary = mind_governance.collect_checkup(mind, store, now=clock)
    assert summary["shelve_capped"] == 1
    assert "搁置超限 1" in mind_governance.render_checkup(summary)


def test_topic_cap_after_filters_does_not_starve_the_ninth_topic(roots: tuple[Path, Path]) -> None:
    """Eight louder, already-resolved topics must not hide the ninth.

    The old order sliced to the eight most frequent topics *before* checking
    progress/shelving, so the ninth (over threshold, no progress) never got
    checked at all.
    """
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    busy = "0123456789abcdef"
    rows: list[tuple[str, dict[str, Any], list[str]]] = []
    for index in range(8):
        gap = "gap:" + (busy[index] * 22)
        for round_index in range(mind_governance.TOPIC_THRESHOLD + 5):
            rows.append(
                ("thought", {"kind": "idle", "text": f"老话题 {index} 第 {round_index} 次出现"}, [gap])
            )
        rows.append(("k0_result", {"state": "SUCCEEDED", "kind": "web.fetch"}, [gap]))
    for round_index in range(mind_governance.TOPIC_THRESHOLD):
        rows.append(
            (
                "thought",
                {"kind": "idle", "text": f"第九个话题没人管 第 {round_index} 次"},
                ["gap:" + "a" * 22],
            )
        )
    _bulk(store, rows)
    topics = mind_governance.topic_report(store, now=now)
    assert [t["topic"] for t in topics] == ["gap:" + "a" * 22]


def test_envelope_accepts_and_validates_shelve_topics() -> None:
    parsed = validate(text_of(), set(), [], [])
    assert parsed["shelve_topics"] == []
    parsed = validate(
        text_of(shelve_topics=[{"topic": GAP, "reason": "证据源不可达，先搁置一天"}]),
        set(),
        [],
        [],
    )
    assert parsed["shelve_topics"][0]["topic"] == GAP
    with pytest.raises(ValueError):
        validate(text_of(shelve_topics=[{"topic": GAP}]), set(), [], [])


# -------------------------------------- 红队 r2：到期恢复名额 / 搁置来源判定


def test_expired_recovery_keeps_its_slot_under_the_cap(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cap=1, one expired shelf + one louder newcomer: the recovery must appear.

    Negative control for the ordering itself: before this, expired topics were
    appended *after* the fresh escalations and the shared cap sliced them off —
    the same slice, every round, so the model was never told the parked topic
    had come back. The newcomer is escalated too; it only loses the single slot.
    """
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    _seed_topic(store, mind_governance.TOPIC_THRESHOLD + 1, refs=[GAP])
    topic = mind_governance.topic_report(store, now=now)[0]
    assert mind_governance.apply_shelves(
        store, [{"topic": topic["topic"], "reason": f"外部数据源还没恢复；{DECL}"}], now=now
    )
    later = now + timedelta(hours=25)
    other = "gap:" + "b" * 22
    _bulk(
        store,
        [
            ("thought", {"kind": "idle", "text": f"另一件事又出现（{index}）"}, [other])
            for index in range(mind_governance.TOPIC_THRESHOLD + 5)
        ],
        stamp=later,
    )
    monkeypatch.setattr(mind_governance, "TOPIC_ESCALATION_LIMIT", 1)
    only = mind_governance.topic_report(store, now=later)
    assert [t["topic"] for t in only] == [GAP]
    assert only[0]["recovered"] is True
    monkeypatch.setattr(mind_governance, "TOPIC_ESCALATION_LIMIT", 2)
    both = mind_governance.topic_report(store, now=later)
    assert [t["topic"] for t in both] == [GAP, other]


def test_sir_message_origin_blocks_shelving_even_without_keywords(
    roots: tuple[Path, Path]
) -> None:
    """No protected keyword anywhere, but the ref points at Sir's own words."""
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    event = store.ingest(
        "conversation",
        {"text": "这件事按周报格式整理好", "speaker": "sir"},
        source="senses:imessage",
    )
    for index in range(mind_governance.TOPIC_THRESHOLD):
        store.append(
            "thought",
            {"kind": "idle", "text": f"那条记录一直挂在原处（{index}）"},
            source="test",
            refs=[GAP, event["id"]],
        )
    topics = mind_governance.topic_report(store, now=now)
    assert [t["topic"] for t in topics] == [GAP]
    assert topics[0]["protected_by"] == "sir_message"
    # Even with the declaration, a structural Sir origin wins: 保护不能被自述绕过。
    assert mind_governance.apply_shelves(
        store, [{"topic": GAP, "reason": f"先放一天；{DECL}"}], now=now
    ) == []
    rejected = store.entries("topic_shelve_rejected")[-1]["payload"]
    assert rejected["why"] == "protected"
    assert rejected["protected_by"] == "sir_message"
    assert mind_governance.load_state(mind)["topics"] == {}


def test_alert_and_k0_origins_block_shelving_and_a_plain_event_does_not(
    roots: tuple[Path, Path]
) -> None:
    """Alert and K0-fault provenance protect; a clock event must not over-protect."""
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    alert = store.append(
        "health_alert",
        {"severity": "critical", "metric": "spo2", "message": "血氧偏低"},
        source="health_alert_manager",
    )
    fault = store.append(
        "k0_result",
        {"kind": "system.maintain", "state": "FAILED", "error_code": "sysmaint_failed"},
        source="k0",
    )
    clock = store.ingest("time", {"text": "整点"}, source="clock")
    alert_topic, fault_topic, plain_topic = (f"gap:{digit}" + digit * 21 for digit in "123")
    rows: list[tuple[str, dict[str, Any], list[str]]] = []
    for fingerprint, ref in (
        (alert_topic, alert["id"]),
        (fault_topic, fault["id"]),
        (plain_topic, clock["id"]),
    ):
        for index in range(mind_governance.TOPIC_THRESHOLD):
            rows.append(
                ("thought", {"kind": "idle", "text": f"这件事又绕回来（{index}）"}, [fingerprint, ref])
            )
    _bulk(store, rows)
    topics = {t["topic"]: t for t in mind_governance.topic_report(store, now=now)}
    assert set(topics) == {alert_topic, fault_topic, plain_topic}
    assert topics[alert_topic]["protected_by"] == "alert"
    assert topics[fault_topic]["protected_by"] == "k0_fault"
    assert "protected_by" not in topics[plain_topic]
    assert mind_governance.apply_shelves(
        store,
        [
            {"topic": alert_topic, "reason": f"先放一天；{DECL}"},
            {"topic": fault_topic, "reason": f"先放一天；{DECL}"},
        ],
        now=now,
    ) == []
    rejected = {
        row["payload"]["topic"]: row["payload"]["protected_by"]
        for row in store.entries("topic_shelve_rejected")
    }
    assert rejected == {alert_topic: "alert", fault_topic: "k0_fault"}
    assert mind_governance.apply_shelves(
        store, [{"topic": plain_topic, "reason": f"旧记录，不再追；{DECL}"}], now=now
    )


def test_shelve_without_provenance_requires_declaration_and_is_audited(
    roots: tuple[Path, Path]
) -> None:
    """No refs, no keywords: the park is only allowed with an audited 自述."""
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    for index in range(mind_governance.TOPIC_THRESHOLD):
        store.append(
            "thought", {"kind": "idle", "text": f"本地索引又慢了一拍（{index}）"}, source="test"
        )
    topics = mind_governance.topic_report(store, now=now)
    assert topics and "protected_by" not in topics[0]
    assert "非 Sir 请求" in topics[0]["instruction"]
    fingerprint = topics[0]["topic"]
    assert mind_governance.apply_shelves(
        store, [{"topic": fingerprint, "reason": "素材要等外部恢复"}], now=now
    ) == []
    rejected = store.entries("topic_shelve_rejected")[-1]["payload"]
    assert rejected["why"] == "unverified_origin"
    assert "非 Sir 请求" in rejected["detail"]
    assert mind_governance.load_state(mind)["topics"] == {}
    assert store.entries("topic_shelve_audit") == []
    # The refusal is visible in the next round, with what to write instead.
    again = mind_governance.topic_report(store, now=now)[0]
    assert "上次搁置被拒（unverified_origin" in again["instruction"]
    assert "非 Sir 请求" in again["instruction"]
    # The declaration is what lets an unprovenanced park through — and it is audited.
    applied = mind_governance.apply_shelves(
        store, [{"topic": fingerprint, "reason": f"素材要等外部恢复；{DECL}"}], now=now
    )
    assert applied and applied[0]["origin"] == "declared"
    audit = store.entries("topic_shelve_audit")
    assert audit and audit[-1]["payload"]["why"] == "no_structural_origin"
    assert audit[-1]["payload"]["origin"] == "declared"
    assert "非 Sir 请求" in audit[-1]["payload"]["reason"]


# ------------------------ 红队 r3：恢复位挤占展示位 / 来源保护被截断


def _seed_ref_topic(
    store: MindStore,
    fingerprint: str,
    *,
    text: str,
    count: int | None = None,
    extra: list[str] | None = None,
    stamp: datetime | None = None,
) -> None:
    """One gap-ref topic with a text of its own (so overlaps are controllable)."""
    _bulk(
        store,
        [
            (
                "thought",
                {"kind": "idle", "text": f"{text}（第{index}次）"},
                [fingerprint, *(extra or [])],
            )
            for index in range(count or mind_governance.TOPIC_THRESHOLD)
        ],
        stamp=stamp,
    )


def test_sir_request_stays_visible_behind_three_expired_recoveries(
    roots: tuple[Path, Path],
) -> None:
    """Three expired parks + one Sir request, view=3: the Sir request is shown.

    Negative control for the ordering: the old ``[*recovered, *out]`` put all
    three recoveries in front of ``out``, so ``escalations[:3]`` — and therefore
    ``view()`` — held three parked topics and the Sir request was never shown.
    The parked topics are seeded *louder* than the Sir one, so only the
    protection band (not the count) can lift it back to the front.
    """
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    parked = {
        "gap:" + digit + digit * 21: f"外部素材还没到，{digit} 号记录先放着" for digit in "abc"
    }
    for fingerprint, text in parked.items():
        _seed_ref_topic(store, fingerprint, text=text, count=mind_governance.TOPIC_THRESHOLD + 5)
    assert set(t["topic"] for t in mind_governance.topic_report(store, now=now)) == set(parked)
    items = [{"topic": fp, "reason": f"素材在等外部恢复；{DECL}"} for fp in parked]
    assert mind_governance.apply_shelves(store, items[:2], now=now)
    assert mind_governance.apply_shelves(store, items[2:], now=now)
    assert set(mind_governance.load_state(mind)["topics"]) == set(parked)

    later = now + timedelta(hours=25)
    sir = store.ingest(
        "conversation", {"text": "把归档的先后次序理一遍", "speaker": "sir"}, source="senses:imessage"
    )
    sir_topic = "gap:" + "d" * 22
    _seed_ref_topic(store, sir_topic, text="归档次序再核对", extra=[sir["id"]], stamp=later)

    report = mind_governance.topic_report(store, now=later)
    assert {t["topic"] for t in report} == {sir_topic, *parked}
    assert report[0]["topic"] == sir_topic, "受保护的 Sir 请求必须排在到期恢复之前"
    assert report[0]["protected_by"] == "sir_message"

    context = mind_governance.view(store, now=later, include_checkup=False)
    shown = [t["topic"] for t in context["topic_escalations"]]
    assert len(shown) == mind_governance.TOPIC_VIEW_SLOTS
    assert shown[0] == sir_topic
    assert sir_topic in shown, "三条到期恢复不能占满 view 的展示位"
    assert len([fp for fp in shown if fp in parked]) <= mind_governance.RECOVERY_SLOT_LIMIT


def test_recovery_notice_is_delivered_once_and_then_demoted(
    roots: tuple[Path, Path],
) -> None:
    """An expired shelf is announced once; the next round it is an ordinary entry.

    Negative control: with the record never stamped, the same state row was
    "recovered" in every round and stayed ahead of the live agenda forever — the
    unbounded front slot the review describes.
    """
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    parked = "gap:" + "e" * 22
    _seed_ref_topic(store, parked, text="外部索引还没对齐")
    assert mind_governance.apply_shelves(
        store, [{"topic": parked, "reason": f"等外部对齐；{DECL}"}], now=now
    )
    later = now + timedelta(hours=25)
    other = "gap:" + "f" * 22
    _seed_ref_topic(store, other, text="本地小事先放一边", count=mind_governance.TOPIC_THRESHOLD + 6, stamp=later)

    first = mind_governance.view(store, now=later, include_checkup=False)
    order = [t["topic"] for t in first["topic_escalations"]]
    assert order[:2] == [parked, other], "恢复通知排在当轮新升级之前"
    assert first["topic_escalations"][0]["recovered"] is True
    assert mind_governance.load_state(mind)["topics"][parked]["recovery_notice_at"]

    second = mind_governance.view(store, now=later + timedelta(minutes=1), include_checkup=False)
    again = [t["topic"] for t in second["topic_escalations"]]
    assert again[0] == other, "公布过一次的恢复不再排第一"
    assert parked in again, "它仍在议程上，只是不再占恢复位"
    assert second["topic_escalations"][1]["recovery_repeat"] is True


def test_sir_ref_sorting_past_the_old_cap_still_protects(roots: tuple[Path, Path]) -> None:
    """240 unrelated refs must not truncate the Sir id out of the lookup.

    The old budget sorted every id and sliced at 240; the Sir row's id here sorts
    last, so it was dropped and its topic became parkable with a declaration.
    """
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    sir_id = "f" * 32
    with store.connection() as db:
        db.execute(
            "INSERT INTO entries(id,category,created_at,source,payload,refs) VALUES(?,?,?,?,?,?)",
            (
                sir_id,
                "event",
                now.isoformat(),
                "senses:imessage",
                json.dumps(
                    {"kind": "conversation", "data": {"text": "归档次序按这个来", "speaker": "sir"}},
                    ensure_ascii=False,
                ),
                "[]",
            ),
        )
    junk = [f"{index:032x}" for index in range(260)]  # 全部排在 "ff…" 之前
    protected = "gap:" + "1" * 22
    plain = "gap:" + "2" * 22
    _seed_ref_topic(store, protected, text="次序一直没定", extra=[*junk, sir_id])
    _seed_ref_topic(store, plain, text="缓存占位没清", extra=junk)

    topics = {t["topic"]: t for t in mind_governance.topic_report(store, now=now)}
    assert topics[protected]["protected_by"] == "sir_message"
    assert "protected_by" not in topics[plain], "无 Sir 引用的话题不该被顺带保护"
    assert mind_governance.apply_shelves(
        store, [{"topic": protected, "reason": f"先放一天；{DECL}"}], now=now
    ) == []
    assert store.entries("topic_shelve_rejected")[-1]["payload"]["protected_by"] == "sir_message"
    assert mind_governance.apply_shelves(
        store, [{"topic": plain, "reason": f"旧记录；{DECL}"}], now=now
    )


def _inherit_seed(store: MindStore, now: datetime, category: str, gap_id: str) -> dict:
    sir = store.ingest(
        "conversation",
        {"text": "归档顺序按这个来，别乱动", "speaker": "sir"},
        source="senses:imessage",
    )
    _bulk(
        store,
        [
            (
                category,
                {
                    "belief_id": gap_id,
                    "subject": "JARVIS",
                    "attribute": "缓存占位的清理窗口",
                    "importance": 0.8,
                    "reason": "查不清",
                    "origin_refs": [sir["id"]],
                },
                [],
            )
        ],
        stamp=now,
    )
    return sir


def test_a_gap_found_only_in_gap_retired_still_passes_on_its_origin(
    roots: tuple[Path, Path],
) -> None:
    """rdp6 low：退役行也是来源链的一环，只存在于 gap_retired 时仍要继承。"""
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    gap_id = "gap:" + "fedcba9876543210fedcba98"
    _inherit_seed(store, now, "gap_retired", gap_id)
    assert store.entries("knowledge_gap") == []
    _seed_ref_topic(store, gap_id, text="缓存占位没清，先记一笔", extra=[])
    topics = {t["topic"]: t for t in mind_governance.topic_report(store, now=now)}
    assert topics[gap_id].get("protected_by") == "sir_message"


def test_real_gap_ids_past_the_budget_fail_closed(roots: tuple[Path, Path]) -> None:
    """rdp6：真实 id 超预算时，查不完的缺口来源不明，不能当成没有来源。

    预算是全程共用的：超预算时即使缺口排在最前，它引用的 Sir 行也没有余量可查，
    所以前缀优先改变不了结果。这里钉住的是结果本身。
    """
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    gap_id = "gap:" + "0123456789abcdef01234567"
    _inherit_seed(store, now, "knowledge_gap", gap_id)
    bare = [f"{index:032x}" for index in range(300)]
    _bulk(
        store,
        [
            (
                "knowledge_gap",
                {"belief_id": identity, "subject": "JARVIS", "attribute": "占位", "importance": 0.5},
                [],
            )
            for identity in bare
        ],
        stamp=now,
    )
    _origins, unknown, _known = mind_governance._non_entry_origins(store, [*bare, gap_id])
    assert gap_id in unknown, "没查完的缺口被当成了没有来源"


def test_fake_hex_refs_cannot_crowd_out_an_inherited_sir_gap(
    roots: tuple[Path, Path],
) -> None:
    """rdp6 medium #2：300 个假裸 hex 不许把继承 Sir 来源的缺口 id 挤出预算。

    裸 hex 按字典序全排在 ``gap:`` 之前；第 0 层预算按切片取，旧代码把这条缺口
    挤进 ``over`` 后只算 ``missing``（话题路径不给保护），模型写一串假 id 就能
    把 Sir 交办的事变回可搁置。这里先做存在性探测：假 id 不占预算，真缺口照查，
    继承来的 ``sir_message`` 必须落到话题上。
    """
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    sir = store.ingest(
        "conversation",
        {"text": "归档顺序按这个来，别乱动", "speaker": "sir"},
        source="senses:imessage",
    )
    gap_id = "gap:" + "0123456789abcdef01234567"
    _bulk(
        store,
        [
            (
                "knowledge_gap",
                {
                    "belief_id": gap_id,
                    "subject": "JARVIS",
                    "attribute": "缓存占位的清理窗口",
                    "importance": 0.8,
                    "reason": "查不清",
                    "origin_refs": [sir["id"]],
                },
                [],
            )
        ],
        stamp=now,
    )
    junk = [f"{index:032x}" for index in range(300)]  # 全部排在 "gap:" 之前
    # 话题文本故意不共享 Sir 那句的词：保护只能来自引用链，不能来自文本兜底
    # （否则负控只剩标签差异，看不出继承链断没断）。
    _seed_ref_topic(store, gap_id, text="缓存占位没清，先记一笔", extra=junk)

    topics = {t["topic"]: t for t in mind_governance.topic_report(store, now=now)}
    assert topics[gap_id].get("protected_by") == "sir_message", (
        f"假 id 挤掉了继承来的 Sir 保护：{topics[gap_id].get('protected_by')!r}"
    )
    assert mind_governance.apply_shelves(
        store, [{"topic": gap_id, "reason": f"先放一天；{DECL}"}], now=now
    ) == []


def test_real_gap_refs_past_the_budget_are_unknown(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """rdp6 medium #2：账本里**存在**的缺口 id 超预算也算来源不明，不是"没有"。

    存在性探测只回答"这个 id 在不在账本里"。真缺口因为排在预算之外没被查过，
    就不能当 ``missing`` 放给话题路径——否则模型只要引 257 条**真**缺口就能把
    Sir 的保护甩掉（假 id 那条路已经由 ``test_fake_hex_refs_...`` 卡住）。
    """
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    monkeypatch.setattr(mind_governance, "NON_ENTRY_ORIGIN_BUDGET", 2)
    ids = ["gap:" + digit * 24 for digit in "abc"]
    _bulk(
        store,
        [
            (
                "knowledge_gap",
                {
                    "belief_id": gid,
                    "subject": "JARVIS",
                    "attribute": f"缓存占位第 {index} 件",
                    "importance": 0.8,
                    "reason": "查不清",
                },
                [],
            )
            for index, gid in enumerate(ids)
        ],
        stamp=now,
    )
    _seed_ref_topic(store, ids[0], text="缓存占位没清，先记一笔", extra=ids[1:])

    topics = {t["topic"]: t for t in mind_governance.topic_report(store, now=now)}
    assert topics[ids[0]].get("protected_by") == "unknown_origin", (
        f"超预算的真缺口被当成「没有来源」：{topics[ids[0]].get('protected_by')!r}"
    )
    assert mind_governance.apply_shelves(
        store, [{"topic": ids[0], "reason": f"先放一天；{DECL}"}], now=now
    ) == []


def test_origin_probe_failure_is_unknown_not_missing(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """rdp6 medium #2：存在性探测失败 = 来源不明，不能落到 ``missing``。

    探测失败时不知道这些 id 在不在账本里。按 ``missing`` 处理等于"账本里没有它、
    所以没有来源"，一条继承 Sir 来源的缺口会因此变成可搁置。
    """
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    sir = store.ingest(
        "conversation", {"text": "归档顺序按这个来，别乱动", "speaker": "sir"}, source="senses:imessage"
    )
    gap_id = "gap:" + "9" * 24
    _bulk(
        store,
        [
            (
                "knowledge_gap",
                {
                    "belief_id": gap_id,
                    "subject": "JARVIS",
                    "attribute": "缓存占位的清理窗口",
                    "importance": 0.8,
                    "reason": "查不清",
                    "origin_refs": [sir["id"]],
                },
                [],
            )
        ],
        stamp=now,
    )
    _seed_ref_topic(store, gap_id, text="缓存占位没清，先记一笔")
    monkeypatch.setattr(
        mind_governance, "_existing_non_entry_ids", lambda _store, _wanted: (set(), set(), True)
    )

    topics = {t["topic"]: t for t in mind_governance.topic_report(store, now=now)}
    assert topics[gap_id].get("protected_by") == "unknown_origin", (
        f"探测失败被当成「账本里没有」：{topics[gap_id].get('protected_by')!r}"
    )


def test_topic_resolves_a_belief_prefixed_ref(
    roots: tuple[Path, Path],
) -> None:
    """rdp6 顺手修：念头写 ``belief:<hex>`` 时，话题级来源也要解析出来。

    来源表的键是规范化后的裸 hex；``_member_refs`` 原来原样返回 ``belief:`` 前缀，
    查表永远落空——同样的引用在 ``belief_origin`` 里能认出来，在话题里却认不出来。
    """
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    sir = store.ingest(
        "conversation", {"text": "归档顺序按这个来，别乱动", "speaker": "sir"}, source="senses:imessage"
    )
    belief = "d" * 32
    _bulk(
        store,
        [
            (
                "knowledge_gap",
                {
                    "belief_id": belief,
                    "subject": "JARVIS",
                    "attribute": "缓存占位的清理窗口",
                    "importance": 0.8,
                    "reason": "查不清",
                    "origin_refs": [sir["id"]],
                },
                [],
            )
        ],
        stamp=now,
    )
    _seed_ref_topic(store, "belief:" + belief, text="缓存占位没清，先记一笔")

    topics = {t["topic"]: t for t in mind_governance.topic_report(store, now=now)}
    assert topics["belief:" + belief].get("protected_by") == "sir_message", (
        f"belief: 前缀的话题引用没解析出来：{topics['belief:' + belief].get('protected_by')!r}"
    )


def test_unresolvable_origin_fails_closed(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ref the lookup could not resolve protects the topic instead of clearing it."""
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    monkeypatch.setattr(mind_governance, "ORIGIN_REF_BUDGET", 2)
    topic = "gap:" + "3" * 22
    _seed_ref_topic(
        store, topic, text="次序还没定", extra=["a" * 32, "b" * 32, "c" * 32, "d" * 32]
    )
    report = mind_governance.topic_report(store, now=now)
    assert [t["topic"] for t in report] == [topic]
    assert report[0]["protected_by"] == "unknown_origin"
    assert mind_governance.apply_shelves(
        store, [{"topic": topic, "reason": f"先放一天；{DECL}"}], now=now
    ) == []
    rejected = store.entries("topic_shelve_rejected")[-1]["payload"]
    assert rejected["why"] == "protected" and rejected["protected_by"] == "unknown_origin"


def test_sir_text_overlap_protects_a_topic_that_cites_nothing(
    roots: tuple[Path, Path],
) -> None:
    """No ref to Sir's row at all: the server's own text check still protects.

    Negative control: the same shape without the shared words is parkable, so the
    refusal comes from the overlap and not from an unconditional 拒绝.
    """
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    store.ingest(
        "conversation",
        {"text": "下周把归档顺序理成周报格式", "speaker": "sir"},
        source="senses:imessage",
    )
    hard = "gap:" + "4" * 22
    soft = "gap:" + "5" * 22
    _seed_ref_topic(store, hard, text="归档顺序和周报格式还没对齐")
    _seed_ref_topic(store, soft, text="本地缓存偶尔多占一点空间")

    topics = {t["topic"]: t for t in mind_governance.topic_report(store, now=now)}
    assert topics[hard]["protected_by"] == "sir_text"
    assert "protected_by" not in topics[soft]
    assert mind_governance.apply_shelves(
        store, [{"topic": hard, "reason": f"先放一天；{DECL}"}], now=now
    ) == []
    rejected = store.entries("topic_shelve_rejected")[-1]["payload"]
    assert rejected["why"] == "protected" and rejected["protected_by"] == "sir_text"
    assert mind_governance.apply_shelves(
        store, [{"topic": soft, "reason": f"旧记录；{DECL}"}], now=now
    )


def test_shelve_rejects_a_topic_the_model_was_never_shown(roots: tuple[Path, Path]) -> None:
    """The gate's whitelist is the three topics view() emitted, not all eight."""
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    gaps = ["gap:" + digit * 22 for digit in "45678"]
    for index, gap in enumerate(gaps):
        _seed_ref_topic(
            store,
            gap,
            text=f"第 {index} 件本地琐事",
            count=mind_governance.TOPIC_THRESHOLD + (5 - index),
        )
    report = mind_governance.topic_report(store, now=now)
    assert [t["topic"] for t in report] == gaps
    context = mind_governance.view(store, now=now, include_checkup=False)
    shown = [t["topic"] for t in context["topic_escalations"]]
    assert shown == gaps[: mind_governance.TOPIC_VIEW_SLOTS]

    hidden = gaps[-1]
    assert mind_governance.apply_shelves(
        store, [{"topic": hidden, "reason": f"没显示过；{DECL}"}], now=now
    ) == []
    assert store.entries("topic_shelve_rejected")[-1]["payload"]["why"] == "not_escalated"
    assert mind_governance.apply_shelves(
        store, [{"topic": shown[-1], "reason": f"显示过；{DECL}"}], now=now
    ), "同一轮里被展示过的话题必须仍可搁置"


def test_gap_ref_wins_over_an_entry_id_written_first(roots: tuple[Path, Path]) -> None:
    """refs like [event_id, gap:…] name the gap topic, not ``belief:<event_id>``."""
    mind, _k0 = roots
    now = datetime.now(UTC)
    store = MindStore(mind)
    clock = store.ingest("time", {"text": "整点"}, source="clock")
    for index in range(mind_governance.TOPIC_THRESHOLD):
        store.append(
            "thought",
            {"kind": "idle", "text": f"同一件事又挂住（{index}）"},
            source="test",
            refs=[clock["id"], GAP],
        )
    assert [t["topic"] for t in mind_governance.topic_report(store, now=now)] == [GAP]
    assert mind_governance._ref_topic([clock["id"]]) == "belief:" + clock["id"]


# ------------------------------------------------------------- belief_origin
#
# dlc-port 的顿悟闸用它判"这条缺口是谁的事"。它必须只读账本行，不能读模型的自述：
# 来源判错的方向只有一个——把 Sir 的事当成能自己关掉的事。


def test_belief_origin_reads_only_the_rows_a_belief_cites(roots: tuple[Path, Path]) -> None:
    """Sir 的消息 / 告警 / K0 失败各有各的标签；时钟事件不算来源。"""
    mind, _k0 = roots
    store = MindStore(mind)
    sir_event = store.ingest(
        "conversation", {"text": "磁盘的事按我说的节奏盯", "speaker": "sir"}, source="senses:imessage"
    )
    alert = store.append(
        "health_alert", {"severity": "critical", "message": "血氧偏低"}, source="health_alert_manager"
    )
    fault = store.append(
        "k0_result", {"kind": "system.maintain", "state": "FAILED", "error_code": "sysmaint_failed"}, source="k0"
    )
    clock = store.ingest("time", {"text": "整点"}, source="clock")
    gap = {"belief_id": "gap:" + "b" * 32, "subject": "Sir", "attribute": "磁盘占用到底是多少", "source": "gap"}

    assert mind_governance.belief_origin(store, {**gap, "origin_refs": [sir_event["id"]]}) == "sir_message"
    assert mind_governance.belief_origin(store, {**gap, "origin_ids": [alert["id"]]}) == "alert"
    assert mind_governance.belief_origin(store, {**gap, "refs": [fault["id"]]}) == "k0_fault"
    # 同一个 belief 也可能把来源写在 payload 里（belief_versions 的形状）。
    assert (
        mind_governance.belief_origin(store, {**gap, "payload": {"origin_refs": [sir_event["id"]]}})
        == "sir_message"
    )
    # Sir 优先：一条 Sir 消息和一条告警同时被点名，按更重的那个算。
    assert (
        mind_governance.belief_origin(store, {**gap, "origin_refs": [alert["id"], sir_event["id"]]})
        == "sir_message"
    )
    # 时钟事件不是来源；什么都没点名也没有来源。
    assert mind_governance.belief_origin(store, {**gap, "refs": [clock["id"]]}) is None
    assert mind_governance.belief_origin(store, gap) is None
    # 32 位 hex 但账本里没有那行：核不出来就是**来源不明**，不是"没来源"。
    # 原来这条断言写的是 ``is None``——把失败开放固化成了规格：模型写错一个 id，
    # 或引用的行已被清理，Sir 来源就凭空消失，缺口变成能自动关的（rdp3 medium #3）。
    assert mind_governance.belief_origin(store, {**gap, "origin_refs": ["c" * 32]}) == "unknown_origin"


def test_belief_origin_labels_only_ever_add_protection(roots: tuple[Path, Path]) -> None:
    """模型自述的来源标签只能**加**保护，不能把 Sir 的事洗成自己的事。

    普通 ``self_report`` 是"我自己的判断"，不是 Sir 的原话——它不映射 sir_message，
    否则每一条自述都变成碰不得的红线，闸就废了。
    """
    mind, _k0 = roots
    store = MindStore(mind)

    assert mind_governance.belief_origin(store, {"source": "self_report", "attribute": "磁盘占用到底是多少"}) is None
    assert (
        mind_governance.belief_origin(
            store, {"source": "self_report", "payload": {"origin": "sir_message"}, "attribute": "磁盘占用到底是多少"}
        )
        == "sir_message"
    ), "自述写的来源标签必须能加保护"
    assert (
        mind_governance.belief_origin(store, {"source": "observed", "payload": {"origin": "k0_alert"}}) == "k0_alert"
    )
    assert mind_governance.belief_origin(store, {"source": "self_report", "payload": {"origin": "瞎写的"}}) is None


def test_a_self_reported_label_cannot_outrank_a_sir_ref(roots: tuple[Path, Path]) -> None:
    """自述标签只许**加**保护，不许盖掉已解析出的 Sir/告警来源（rdp3 high #1 第二半）。

    现场两种情况：

    * ``origin=k0_alert`` 写在信念里，refs 却指向 Sir 的消息——原来自述最先返回，
      于是结构化来源里最重的那个被短路，缺口变成可自动关闭的；
    * ``origin=sir_message`` 写在信念里，refs 里有一条核不出来——原来"自述=已确认"，
      核不出来这件事被洗掉。
    """
    mind, _k0 = roots
    store = MindStore(mind)
    sir_event = store.ingest(
        "conversation", {"text": "磁盘的事按我说的节奏盯", "speaker": "sir"}, source="senses:imessage"
    )
    alert = store.append(
        "health_alert", {"severity": "critical", "message": "血氧偏低"}, source="health_alert_manager"
    )

    # 1) 自述 k0_alert 不盖掉 Sir 的消息，也不盖掉告警。
    assert (
        mind_governance.belief_origin(
            store, {"source": "gap", "payload": {"origin": "k0_alert"}, "origin_refs": [sir_event["id"]]}
        )
        == "sir_message"
    )
    assert (
        mind_governance.belief_origin(
            store, {"source": "gap", "payload": {"origin": "k0_fault"}, "origin_refs": [alert["id"]]}
        )
        == "alert"
    )
    # 2) 自述 sir_message + 一条核不出来的引用 = unknown_origin，不是"已确认的 Sir"。
    assert (
        mind_governance.belief_origin(
            store,
            {"source": "gap", "payload": {"origin": "sir_message"}, "origin_refs": ["e" * 32]},
        )
        == "unknown_origin"
    )
    # 3) K0 行的结构化来源 + 一条核不出来的引用：同样先落 unknown_origin（fail closed）。
    fault = store.append(
        "k0_result", {"kind": "system.maintain", "state": "FAILED", "error_code": "sysmaint_failed"}, source="k0"
    )
    assert (
        mind_governance.belief_origin(store, {"source": "gap", "refs": [fault["id"], "f" * 32]})
        == "unknown_origin"
    )
    # 4) 没有核不出来的引用时，K0 两档照旧判出来（自述与证据合并取最强）。
    assert mind_governance.belief_origin(store, {"source": "gap", "refs": [fault["id"]]}) == "k0_fault"
    assert (
        mind_governance.belief_origin(store, {"source": "gap", "payload": {"origin": "k0_alert"}})
        == "k0_alert"
    )


def test_k0_and_unresolved_refs_are_protected_end_to_end(
    roots: tuple[Path, Path],
) -> None:
    """``belief_origin`` 判出来的标签**经 ``gap_protection`` 之后仍然受保护**（rdp3 high #1）。

    上一轮只断言了标签判得对，没有断言它进了保护表：``k0_alert`` / ``k0_fault`` 不在
    ``_ORIGIN_PROTECTION`` 里的时候，判出\"这是 K0 告警\"反倒退回文本正则，通常判成
    不受保护——保护被取消。这里把两段接起来跑，并覆盖\"K0 行 + 一条核不出来的引用\"。
    """
    mind, _k0 = roots
    store = MindStore(mind)
    sir_event = store.ingest(
        "conversation", {"text": "磁盘的事按我说的节奏盯", "speaker": "sir"}, source="senses:imessage"
    )
    alert = store.append(
        "health_alert", {"severity": "critical", "message": "血氧偏低"}, source="health_alert_manager"
    )
    fault = store.append(
        "k0_result", {"kind": "system.maintain", "state": "FAILED", "error_code": "sysmaint_failed"}, source="k0"
    )
    attribute = "磁盘占用到底是多少"

    def protection(belief: dict) -> str | None:
        origin = mind_governance.belief_origin(store, {"source": "gap", **belief})
        # 用 origin 判出来的**那个**标签去问保护表——短路点就在这一步。
        return adapter.gap_protection(attribute, origin=origin)

    # 1) 自述 k0_alert 盖不掉已解析出的 Sir 消息：判词是 Sir，保护是 Sir 请求。
    assert protection({"payload": {"origin": "k0_alert"}, "origin_refs": [sir_event["id"]]}) == "sir_request"
    # 2) 告警行照旧。
    assert protection({"refs": [alert["id"]]}) == "sir_alert"
    # 3) K0 两档真的受保护。
    assert protection({"refs": [fault["id"]]}) == "sir_fault"
    assert protection({"payload": {"origin": "k0_alert"}}) in {"sir_alert", "sir_request"}
    # 4) K0 行 + 一条核不出来的引用：belief_origin 落 unknown_origin，保护仍然成立。
    origin = mind_governance.belief_origin(store, {"source": "gap", "refs": [fault["id"], "f" * 32]})
    assert origin == "unknown_origin"
    assert adapter.gap_protection(attribute, origin=origin) == "sir_unverified"
    # 负控：来源干净且正文无关键词时不受保护，闸没有退化成\"什么都不关\"。
    assert protection({"refs": []}) is None


def test_belief_origin_labels_map_to_gap_protection() -> None:
    """``belief_origin`` 给出的每个标签，``gap_protection`` 都必须认得（rdp3 high #1）。

    现场：``k0_alert`` / ``k0_fault`` 不在 ``_ORIGIN_PROTECTION`` 里，结构化来源判出
    "这是 K0 告警"之后反倒退回文本正则，通常判为**不受保护**——保护与口径相反，
    K0 拦下的安全类拒绝、跑失败的维护动作都可能被自动关闭。
    """
    assert adapter.gap_protection("磁盘占用到底是多少", origin="sir_message") == "sir_request"
    assert adapter.gap_protection("磁盘占用到底是多少", origin="alert") == "sir_alert"
    assert adapter.gap_protection("磁盘占用到底是多少", origin="k0_alert") == "sir_alert"
    assert adapter.gap_protection("磁盘占用到底是多少", origin="k0_fault") == "sir_fault"
    assert adapter.gap_protection("磁盘占用到底是多少", origin="unknown_origin") == "sir_unverified"
    # 负控：口径之外的东西不许被当成保护（否则闸会退化成"什么都不关"）。
    assert adapter.gap_protection("磁盘占用到底是多少", origin="self_report") is None
    assert adapter.gap_protection("磁盘占用到底是多少", origin="") is None


def test_belief_origin_fails_closed_when_refs_are_past_the_budget(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """核不出来 ≠ 没有来源：超出解析预算、查询失败都必须报 unknown_origin。"""
    mind, _k0 = roots
    store = MindStore(mind)
    sir_event = store.ingest(
        "conversation", {"text": "磁盘的事按我说的节奏盯", "speaker": "sir"}, source="senses:imessage"
    )
    # "0"*32 排在最前，预算 1 会把它留下、把 Sir 的 id 挤出去。
    belief = {"source": "gap", "origin_refs": ["0" * 32, sir_event["id"]]}
    assert mind_governance.belief_origin(store, belief) == "sir_message", "前提：预算内能核出来"
    with monkeypatch.context() as patch:
        patch.setattr(mind_governance, "ORIGIN_REF_BUDGET", 1)
        assert mind_governance.belief_origin(store, belief) == "unknown_origin"

    # 查询挂了同样不许当作"没有来源"。
    class BrokenConnection:
        def __enter__(self) -> None:
            raise sqlite3.OperationalError("database is locked")

        def __exit__(self, *_: object) -> bool:
            return False

    with monkeypatch.context() as patch:
        patch.setattr(store, "connection", lambda: BrokenConnection())
        assert (
            mind_governance.belief_origin(store, {"source": "gap", "origin_refs": [sir_event["id"]]})
            == "unknown_origin"
        )


