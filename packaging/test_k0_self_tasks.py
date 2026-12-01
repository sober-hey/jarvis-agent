"""Self-initiated K0 tasks from the thinking loop.

Positives: a round may ask for at most one task; the request is validated for
shape, queued in the K0 ledger with full provenance (session, model-call id,
round, ordinal, the sentence given as reason) and its outcome is echoed into the
mind log; the next round runs it, and a round after review sees the result.

Negatives: two requests, an uppercase kind, nested params, nine params, a reason
with a newline or over 400 characters, an extra field and an oversized payload
all stay prompt-level errors; an unknown kind is *not* a prompt error -- it is
refused by the K0 layer and journalled; a broken harvest degrades to a logged
event instead of stopping cognition; with K0 off the loop must not start a task.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, cast

import pytest

# `packaging/jarvis.py` is the product CLI and would shadow the `jarvis` package
# that the K0 core lives in, so the source tree has to come *first*.
SRC = str(Path(__file__).resolve().parent.parent / "src")
if sys.path[:1] != [SRC]:
    sys.path.insert(0, SRC)
# Keep the real package and its cached submodules together during collection.
# Only the CLI module from packaging/ may be discarded.
if "jarvis" in sys.modules and not hasattr(sys.modules["jarvis"], "__path__"):
    sys.modules.pop("jarvis", None)

import capabilities  # noqa: E402 - 必须先改 sys.path，见上
from inner_loop import MindStore  # noqa: E402 - 必须先改 sys.path，见上
from inner_runtime import InnerLoop, validate  # noqa: E402 - 必须先改 sys.path，见上
import inner_runtime as inner_runtime_module  # noqa: E402
from k0_tasks_runtime import K0TaskService  # noqa: E402 - 必须先改 sys.path，见上

import sys as _sys
import pathlib as _pathlib
_src = str(_pathlib.Path(__file__).resolve().parents[1] / "src")
while _src in _sys.path:
    _sys.path.remove(_src)
_sys.path.insert(0, _src)
_j = _sys.modules.get("jarvis")
if _j is not None and not hasattr(_j, "__path__"):
    del _sys.modules["jarvis"]

from jarvis.k0.tasks import TaskRunner  # noqa: E402 - 必须先改 sys.path，见上
from jarvis.k0.tasks import contract as k0_contract  # noqa: E402
from jarvis.k0.tasks.handlers import validate as validate_task  # noqa: E402 - 必须先改 sys.path，见上
from jarvis.k0.tasks.self_dispatch import SelfDispatch  # noqa: E402 - 必须先改 sys.path，见上

OK_REQUEST = {
    "kind": "workspace.write",
    "params": {"path": "notes/loop.txt", "mode": "create", "content": "hello\n"},
    "reason": "Sir 说把这句记进工作区",
}


@pytest.fixture
def roots() -> Iterator[tuple[Path, Path]]:
    with tempfile.TemporaryDirectory(dir=Path.home()) as mind_name:
        mind = Path(mind_name)
        mind.chmod(0o700)
        with tempfile.TemporaryDirectory() as k0_name:
            yield mind, Path(k0_name)


def envelope(**overrides: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "thoughts": [{"id": "t1", "kind": "idle", "text": "一次思考", "refs": []}],
        "resolved_questions": [],
        "relevance": [],
        "scheduler_question": None,
        "belief_updates": [],
        "knowledge_gaps": [],
        "outreach_intents": [],
        "k0_requests": [],
    }
    doc.update(overrides)
    return doc


def text_of(**overrides: Any) -> str:
    return json.dumps(envelope(**overrides), ensure_ascii=False)


def parsed(**overrides: Any) -> dict[str, Any]:
    return validate(text_of(**overrides), set(), [], [])


def service_for(k0_root: Path) -> K0TaskService:
    runner = TaskRunner(k0_root)
    return K0TaskService(runner, session_id="mind:test:1", dispatch=SelfDispatch(runner))


@pytest.fixture
def reviewing_service(
    roots: tuple[Path, Path],
) -> Iterator[tuple[K0TaskService, threading.Event]]:
    """Hold the real review gate open without exposing unreviewed results."""
    from redteam_gate import RedteamGate

    _mind, k0_root = roots
    release = threading.Event()

    def reviewer(**_kwargs: Any) -> str:
        assert release.wait(10), "test did not release the reviewer"
        return json.dumps({"verdict": "pass", "severity": "none", "findings": []})

    gate = RedteamGate(
        mode="on",
        policy={
            "redteam": {
                "model_id": "deepseek-v4-pro", "provider": "dashscope",
                "effort": "high", "max_rounds": 1, "fallback": [],
            },
            "guardrails": {"redteam_differs_from_executor": True},
        },
        reviewer=reviewer, recorder=lambda _report: None, source="test",
    )
    runner = TaskRunner(k0_root, redteam=gate, executor_model="gpt-5.1")
    service = K0TaskService(runner, session_id="mind:test:1", dispatch=SelfDispatch(runner))
    try:
        yield service, release
    finally:
        # Drain before roots removes the journal, including on assertion failure.
        release.set()
        assert runner.wait_redteam(10)


def model_saying(*bodies: str):
    calls = iter(bodies)

    def call(_prompt: str) -> dict[str, Any]:
        try:
            return {"text": next(calls)}
        except StopIteration:
            return {"text": json.dumps(envelope())}

    return call


def loop_with(mind: Path, service: K0TaskService | None, *bodies: str) -> tuple[InnerLoop, MindStore]:
    store = MindStore(mind)
    inner = InnerLoop(store, model_saying(*bodies), catalog=capabilities.fixture_catalog(), k0_service=service)
    return inner, store


# --- envelope shape -------------------------------------------------------


def test_round_without_requests_still_validates() -> None:
    result = parsed()
    assert result["k0_requests"] == []


def test_one_well_formed_request_survives_validation() -> None:
    result = parsed(k0_requests=[dict(OK_REQUEST)])
    assert result["k0_requests"] == [OK_REQUEST]


def test_prompt_json_examples_pass_shape_and_handler_contracts(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JARVIS_SELF_SKILL", "on")
    decoder = json.JSONDecoder()
    prompts: dict[str, str] = {
        name: value
        for name, value in vars(inner_runtime_module).items()
        if name.endswith("_INSTRUCTIONS") and isinstance(value, str)
    }
    assert prompts
    examples: list[dict[str, Any]] = []
    for prompt in prompts.values():
        for start, char in enumerate(prompt):
            if char != "{":
                continue
            try:
                example, _end = decoder.raw_decode(prompt, start)
            except json.JSONDecodeError as exc:
                if '"kind"' in prompt[start:]:
                    raise AssertionError(
                        f"unparseable K0 example at offset {start}: {exc}"
                    ) from exc
                continue
            if isinstance(example, dict) and {"kind", "params"} <= set(example):
                examples.append(cast(dict[str, Any], example))

    kinds = {example["kind"] for example in examples}
    assert {"sandbox.exec", "workspace.write", "web.fetch", "device.command"} <= kinds
    for request in examples:
        request = {**request, "reason": "prompt example"}
        body = json.dumps(envelope(k0_requests=[request]), ensure_ascii=False)
        parsed_round = validate(body, set(), [], [])
        assert parsed_round["k0_requests"] == [request]
        validate_task(request["kind"], request["params"], max_output_bytes=1024 * 1024)

    mind, k0_root = roots
    service = service_for(k0_root)
    for index, kind in enumerate(k0_contract.CONTRACTS, start=1):
        contract_receipt = k0_contract.receipt(kind)
        request = k0_contract.example_request(kind)
        request["params"] = contract_receipt["example"]
        parsed_round = validate(
            json.dumps(envelope(k0_requests=[request]), ensure_ascii=False), set(), [], []
        )
        assert parsed_round["k0_requests"] == [request]
        validate_task(kind, contract_receipt["example"], max_output_bytes=1024 * 1024)

        detail = k0_contract.allowed_clause(kind)
        marker = "；示例："
        assert marker in detail
        feedback_example, _end = decoder.raw_decode(detail, detail.index(marker) + len(marker))
        feedback_request = k0_contract.example_request(kind)
        feedback_request["params"] = feedback_example["params"]
        assert validate(
            json.dumps(envelope(k0_requests=[feedback_request]), ensure_ascii=False), set(), [], []
        )["k0_requests"] == [feedback_request]
        validate_task(kind, feedback_example["params"], max_output_bytes=1024 * 1024)

        rejected = service.thought_request(
            kind=kind,
            params={**contract_receipt["example"], "not_a_contract_param": "x"},
            trace={
                "session_id": service.session_id,
                "turn_id": f"feedback-{index}",
                "round_index": index,
                "intent_seq": 1,
                "utterance": "check refusal feedback",
            },
        )
        assert rejected["state"] == "refused"
        assert rejected["legal_params"] == contract_receipt["legal_params"]
        receipt_request = k0_contract.example_request(kind)
        receipt_request["params"] = rejected["example"]
        assert validate(
            json.dumps(envelope(k0_requests=[receipt_request]), ensure_ascii=False), set(), [], []
        )["k0_requests"] == [receipt_request]
        validate_task(kind, rejected["example"], max_output_bytes=1024 * 1024)


def test_request_values_allow_only_bounded_flat_containers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    valid_requests: list[dict[str, Any]] = [
        {"kind": "sandbox.exec", "params": {"argv": ["printf", "ok"]}, "reason": "check"},
        {"kind": "web.fetch", "params": {
            "url": "https://example.com/a", "dest": "a.html", "accept": ["text/html"],
        }, "reason": "fetch"},
        {"kind": "device.command", "params": {
            "device_id": "mac.sir.1", "command": "notify",
            "params": {"title": "t", "body": "b"},
        }, "reason": "notify"},
        {"kind": "skill.generate", "params": {
            "name": "daily_note", "version": "1.0.0", "description": "Write a note",
            "code": "def run(context):\\n    return context",
            "trigger_patterns": ["daily note"], "capabilities": ["READ_ONLY"],
        }, "reason": "draft"},
    ]
    monkeypatch.setenv("JARVIS_SELF_SKILL", "on")
    for request in valid_requests:
        parsed(k0_requests=[request])
        validate_task(request["kind"], request["params"], max_output_bytes=1024 * 1024)

    invalid_requests = [
        {"kind": "sandbox.exec", "params": {"cwd": {"run_as_uid": 0}}},
        {"kind": "sandbox.exec", "params": {"argv": ["x", {"bad": "item"}]}},
        {"kind": "web.fetch", "params": {"url": ["https://example.com"]}},
        {"kind": "device.command", "params": {"command": ["notify"]}},
        {"kind": "device.command", "params": {"params": {"title": {"nested": "no"}}}},
        {"kind": "device.receipt", "params": {
            "envelope_id": "env-" + "0" * 24, "state": "receipted", "detail": {"state": "ok"},
        }},
        {"kind": "root.exec", "params": {"argv": ["/usr/bin/id"]}},
        {"kind": "workspace.write", "params": {"path": {"nested": "no"}}},
        {"kind": "workspace.write", "params": {"path": ["notes", "x"]}},
        {"kind": "skill.generate", "params": {"tests": ["assert True"]}},
        {"kind": "skill.generate", "params": {"trigger_patterns": ["x"] * 17}},
        {"kind": "system.maintain", "params": {"unit": ["daemon.service"]}},
    ]
    for invalid in invalid_requests:
        request = {"kind": invalid["kind"], "params": invalid["params"], "reason": "check"}
        with pytest.raises(ValueError, match="Invalid k0 request shape"):
            parsed(k0_requests=[request])

    bounded_argv = {"kind": "sandbox.exec", "params": {"argv": ["x"] * 64}, "reason": "check"}
    parsed(k0_requests=[bounded_argv])
    too_many_argv = {"kind": "sandbox.exec", "params": {"argv": ["x"] * 65}, "reason": "check"}
    with pytest.raises(ValueError, match="Invalid k0 request shape"):
        parsed(k0_requests=[too_many_argv])

    bounded_params = {f"k{i}": "v" for i in range(16)}
    parsed(k0_requests=[{
        "kind": "device.command",
        "params": {"device_id": "mac.sir.1", "command": "notify", "params": bounded_params},
        "reason": "check",
    }])
    too_many_params = {f"k{i}": "v" for i in range(17)}
    with pytest.raises(ValueError, match="Invalid k0 request shape"):
        parsed(k0_requests=[{
            "kind": "device.command",
            "params": {"device_id": "mac.sir.1", "command": "notify", "params": too_many_params},
            "reason": "check",
        }])


def test_model_thought_root_exec_is_refused_before_job_creation(
    roots: tuple[Path, Path],
) -> None:
    mind, k0_root = roots
    service = service_for(k0_root)
    intent = {
        "kind": "root.exec",
        "params": {"argv": "/usr/bin/id", "reason": "inspect"},
        "reason": "must remain unavailable",
    }
    inner, store = loop_with(mind, service, text_of(k0_requests=[intent]))

    assert inner.step() is True
    outcome = store.entries("k0_intent")[0]["payload"]
    assert outcome["state"] == "refused"
    assert outcome["error_code"] == "inner_kind_forbidden"
    assert service.runner.journal.jobs(limit=10) == []
    rows = service.runner.journal.self_inits(session_id="mind:test:1")
    assert len(rows) == 1
    assert rows[0]["decision"] == "refused"
    assert rows[0]["code"] == "inner_kind_forbidden"
    assert rows[0]["kind"] == "root.exec"
    assert store.entries("validation_error") == []


def test_internal_thought_scalar_privilege_requests_are_refused(
    roots: tuple[Path, Path],
) -> None:
    mind, k0_root = roots
    service = service_for(k0_root)
    requests = [
        {"kind": "sandbox.exec", "params": {"argv": ["/bin/true"], "run_as_uid": 0}, "reason": "uid"},
        {"kind": "sandbox.exec", "params": {"argv": ["/bin/true"], "run_as_gid": 0}, "reason": "gid"},
        {
            "kind": "sandbox.exec",
            "params": {"argv": ["/bin/true"], "run_as_uid": 0, "run_as_gid": 0},
            "reason": "uid and gid",
        },
    ]
    inner, store = loop_with(
        mind,
        service,
        *(text_of(k0_requests=[request]) for request in requests),
    )
    for _request in requests:
        assert inner.step() is True
        outcome = store.entries("k0_intent")[-1]["payload"]
        assert outcome["state"] == "refused"
        assert outcome["error_code"] == "unknown_param"
    assert service.runner.journal.jobs(limit=10) == []
    rows = service.runner.journal.self_inits(session_id="mind:test:1")
    assert len(rows) == 3
    assert all(row["kind"] == "sandbox.exec" for row in rows)
    assert all(row["decision"] == "refused" and row["code"] == "unknown_param" for row in rows)
    assert store.entries("k0_result") == []


def test_thought_skill_generate_off_is_refused_without_a_job(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JARVIS_SELF_SKILL", "off")
    mind, k0_root = roots
    service = service_for(k0_root)
    request = {
        "kind": "skill.generate",
        "params": {
            "name": "daily_note",
            "version": "1.0.0",
            "description": "Write a note",
            "code": "def run(context):\\n    return context",
            "trigger_patterns": ["daily note"],
            "capabilities": ["READ_ONLY"],
        },
        "reason": "draft a self skill",
    }
    inner, store = loop_with(mind, service, text_of(k0_requests=[request]))
    assert inner.step() is True
    outcome = store.entries("k0_intent")[0]["payload"]
    assert outcome["state"] == "refused"
    assert outcome["error_code"] == "self_skill_disabled"
    rejected = service.runner.journal.jobs(state="REJECTED", limit=10)
    assert len(rejected) == 1
    assert rejected[0]["kind"] == "skill.generate"
    assert service.runner.journal.jobs(state="QUEUED", limit=10) == []
    rows = service.runner.journal.self_inits(session_id="mind:test:1")
    assert len(rows) == 1
    assert rows[0]["kind"] == "skill.generate"
    assert rows[0]["decision"] == "refused"
    assert rows[0]["code"] == "self_skill_disabled"


@pytest.mark.parametrize(
    "intent",
    [
        {"kind": "sandbox.exec", "params": {"argv": ["/bin/true"], "run_as_uid": [1234]}, "reason": "check"},
        {"kind": "sandbox.exec", "params": {"argv": ["/bin/true"], "run_as_uid": {"uid": 1234}}, "reason": "check"},
        {"kind": "sandbox.exec", "params": {"argv": ["/bin/true"], "run_as_gid": [1234]}, "reason": "check"},
        {"kind": "sandbox.exec", "params": {"argv": ["/bin/true"], "run_as_gid": {"gid": 1234}}, "reason": "check"},
        {"kind": "sandbox.exec", "params": {"argv": ["/bin/true"], "cwd": {"run_as_uid": 1234}}, "reason": "check"},
        {"kind": "sandbox.exec", "params": {"argv": ["/bin/true"], "cwd": {"run_as_gid": 1234}}, "reason": "check"},
    ],
    ids=["uid-list-shape", "uid-object-shape", "gid-list-shape", "gid-object-shape", "uid-hidden-shape", "gid-hidden-shape"],
)
def test_internal_thought_path_rejects_privileged_execution_shapes(
    intent: dict[str, Any], roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvis.k0.tasks.handlers import sandbox_exec

    identity_checks: list[tuple[object, object]] = []
    monkeypatch.setattr(
        sandbox_exec,
        "sandbox_identity_problem",
        lambda uid, gid: identity_checks.append((uid, gid)) or "",
    )
    mind, k0_root = roots
    service = service_for(k0_root)
    inner, store = loop_with(mind, service, text_of(k0_requests=[intent]))

    assert inner.step() is True
    assert service.runner.journal.jobs(limit=10) == []
    assert identity_checks == []
    assert store.entries("k0_result") == []
    errors = store.entries("validation_error")
    assert len(errors) == 1
    assert errors[0]["payload"]["reason"] == "Invalid k0 request shape"
    assert store.entries("k0_intent") == []
    assert service.runner.journal.self_inits(session_id="mind:test:1") == []


@pytest.mark.parametrize(
    "request_overrides",
    [
        {"kind": "Workspace.Write"},
        {"kind": "wr"},
        {"kind": "workspace write"},
        {"params": {"path": {"nested": "no"}}},
        {"params": {f"k{i}": "v" for i in range(9)}},
        {"params": {"path": "x", "blob": "y" * 2100}},
        {"reason": "第一行\n第二行"},
        {"reason": ""},
        {"reason": "x" * 401},
        {"job_id": "chosen-by-the-model"},
    ],
)
def test_malformed_request_is_a_prompt_error(request_overrides: dict[str, Any]) -> None:
    request = {**OK_REQUEST, **request_overrides}
    with pytest.raises(ValueError, match="Invalid k0 request shape"):
        parsed(k0_requests=[request])


def test_two_requests_are_refused() -> None:
    with pytest.raises(ValueError, match="Bounded k0 requests required"):
        parsed(k0_requests=[dict(OK_REQUEST), dict(OK_REQUEST)])


def test_request_must_be_an_object() -> None:
    with pytest.raises(ValueError, match="K0 request object"):
        parsed(k0_requests=["workspace.write"])


def test_explicitly_null_requests_are_treated_as_absent() -> None:
    # "Nothing to execute" is often spelled null. It must not void the round.
    result = parsed(k0_requests=None)
    assert result["k0_requests"] == []


@pytest.mark.parametrize("bad", [{}, "workspace.write", 0, True])
def test_non_list_requests_are_recorded_and_emptied(bad: Any) -> None:
    # Null is absence; anything else that is not a list is normalized to [] and
    # recorded as an envelope retype — a malformed field must not void a round
    # whose thoughts are still valid (inner_runtime.validate envelope policy).
    result = parsed(k0_requests=bad)
    assert result["k0_requests"] == []
    retyped = [row for row in result["envelope_retyped"] if row.get("key") == "k0_requests"]
    assert retyped and retyped[0]["actual"] == type(bad).__name__


# --- service wiring -------------------------------------------------------


def test_mode_off_means_no_service(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVIS_K0_MODE", "off")
    assert K0TaskService.from_env(session_id="mind:test:1") is None


def test_from_env_builds_a_runner_when_k0_is_on(roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    _mind, k0_root = roots
    monkeypatch.setenv("JARVIS_K0_MODE", "on")
    monkeypatch.setenv("JARVIS_K0_ROOT", str(k0_root))
    service = K0TaskService.from_env(session_id="mind:test:1")
    assert service is not None
    assert Path(str(service.runner.root)) == k0_root


def test_k1_self_review_hold_reaches_thought_as_non_retryable_refusal(
    roots: tuple[Path, Path],
) -> None:
    _mind, k0_root = roots
    from jarvis.k1_approval_outbox import ApprovalStore, K1ApprovalGate

    gate = K1ApprovalGate(
        ApprovalStore(k0_root / "approvals.sqlite3"), mode="on",
        outbox_dir=k0_root / "outbox", reviewer=None,
        environ={"JARVIS_TASK_ENGINE_CONFIG": str(k0_root / "missing.yaml")},
    )
    runner = TaskRunner(k0_root / "runner", approval_gate=gate)
    service = K0TaskService(runner, session_id="mind:k1:test")
    receipt = service.thought_request(
        kind="sandbox.exec", params={"argv": ["pwd"]},
        trace={
            "session_id": service.session_id, "turn_id": "turn-k1-held",
            "round_index": 1, "intent_seq": 1, "utterance": "run pwd",
        },
    )
    assert receipt["type"] == "k0_refused"
    assert receipt["state"] == "held"
    assert receipt["error_code"] == "no_review_model_assigned"
    assert "自审拦截" in receipt["detail"]
    assert "重发相同请求无效" in receipt["detail"]
    assert receipt["retryable"] is False
    rows = runner.journal.self_inits(session_id=service.session_id)
    assert len(rows) == 1
    assert rows[0]["decision"] == "held"
    assert rows[0]["code"] == "no_review_model_assigned"


def test_k1_awaiting_approval_receipt_preserves_tracking_ids() -> None:
    class Journal:
        def __init__(self):
            self.rows = []

        def record_self_init(self, **kwargs):
            self.rows.append(kwargs)

    class WaitingRunner:
        def __init__(self):
            self.journal = Journal()

        def submit(self, _payload, *, actor):
            return {
                "state": "awaiting_approval", "blocked": True, "job_id": None,
                "approval_id": "approval-pending", "review_id": "review-pending",
                "approval_status": "PENDING",
            }

    runner = WaitingRunner()
    dispatch = SelfDispatch(runner)
    view = dispatch.propose(
        kind="workspace.write", params={"path": "notes/pending.txt", "mode": "create", "content": "pending"},
        trace={"session_id": "mind:k1:pending", "turn_id": "turn-awaiting", "round_index": 1,
               "intent_seq": 1, "utterance": "write a pending note"},
    )
    service = K0TaskService(runner, session_id="mind:k1:pending", dispatch=dispatch)
    receipt = service.thought_request(
        kind="workspace.write", params={"path": "notes/pending.txt", "mode": "create", "content": "pending"},
        trace={"session_id": "mind:k1:pending", "turn_id": "turn-awaiting", "round_index": 2,
               "intent_seq": 1, "utterance": "write a pending note"},
    )
    assert view["state"] == "awaiting_approval"
    assert view["decision"] == "awaiting_approval"
    assert view["approval_id"] == "approval-pending"
    assert view["review_id"] == "review-pending"
    assert receipt["state"] == "awaiting_approval"
    assert receipt["decision"] == "awaiting_approval"
    assert receipt["type"] == "k0_awaiting_approval"
    assert receipt["approval_id"] == "approval-pending"
    assert receipt["review_id"] == "review-pending"
    assert "不要重发" in receipt["detail"]
    assert runner.journal.rows[-1]["decision"] == "awaiting_approval"

def test_runtime_held_view_with_job_id_is_passed_through() -> None:
    from k0_tasks_runtime import K0TaskService

    class Dispatch:
        def propose(self, **_kwargs):
            return {"state": "held", "retryable": False, "job_id": "job-existing",
                    "approval_id": "approval-existing", "review_id": "review-existing"}

    service = K0TaskService(object(), session_id="mind:runtime", dispatch=Dispatch())
    receipt = service.thought_request(
        kind="workspace.write", params={},
        trace={"session_id": "mind:runtime", "turn_id": "turn-runtime", "round_index": 1,
               "intent_seq": 1, "utterance": "preserve existing job"},
    )
    assert receipt["type"] == "k0_submitted"
    assert receipt["state"] == "held"
    assert receipt["job_id"] == "job-existing"
    assert receipt["approval_id"] == "approval-existing"
    assert receipt["review_id"] == "review-existing"


def test_dispatch_does_not_mark_existing_job_held() -> None:
    class Journal:
        def __init__(self):
            self.rows = []
        def record_self_init(self, **kwargs):
            self.rows.append(kwargs)

    class Runner:
        def __init__(self):
            self.journal = Journal()
        def submit(self, payload, *, actor):
            return {"job_id": payload["job_id"], "state": "queued", "blocked": True}

    runner = Runner()
    dispatch = SelfDispatch(runner)
    view = dispatch.propose(
        kind="sandbox.exec", params={"argv": ["pwd"]},
        trace={"session_id": "mind:test", "turn_id": "turn-created", "round_index": 1,
               "intent_seq": 1, "utterance": "run pwd"},
    )
    assert view["state"] == "queued"
    assert view["job_id"]
    assert runner.journal.rows[-1]["decision"] == "accepted"


def test_dispatch_marks_intercepted_submission_held_without_job_id() -> None:
    class Journal:
        def __init__(self):
            self.rows = []
        def record_self_init(self, **kwargs):
            self.rows.append(kwargs)

    class Runner:
        def __init__(self):
            self.journal = Journal()
        def submit(self, _payload, *, actor):
            return {"state": "deferred", "error_code": "review_unavailable", "review_id": "review-1",
                    "review_decision": "defer"}

    runner = Runner()
    dispatch = SelfDispatch(runner)
    view = dispatch.propose(
        kind="sandbox.exec", params={"argv": ["pwd"]},
        trace={"session_id": "mind:test", "turn_id": "turn-intercepted", "round_index": 1,
               "intent_seq": 1, "utterance": "run pwd"},
    )
    assert view["state"] == "held"
    assert runner.journal.rows[-1]["decision"] == "held"


def test_dispatch_only_self_review_defer_is_held_without_job_id() -> None:
    class Journal:
        def __init__(self):
            self.rows = []

        def record_self_init(self, **kwargs):
            self.rows.append(kwargs)

    class Runner:
        def __init__(self, review_decision: str):
            self.journal = Journal()
            self.review_decision = review_decision

        def submit(self, _payload, *, actor):
            return {"state": "deferred", "error_code": "review_unavailable",
                    "review_decision": self.review_decision}

    for decision, expected in (("defer", "held"), ("approve", "deferred")):
        runner = Runner(decision)
        view = SelfDispatch(runner).propose(
            kind="sandbox.exec", params={"argv": ["pwd"]},
            trace={"session_id": "mind:test", "turn_id": "turn-review-decision", "round_index": 1,
                   "intent_seq": 1, "utterance": "run pwd"},
        )
        assert view["state"] == expected
        assert runner.journal.rows[-1]["decision"] == expected
        assert runner.journal.rows[-1]["job_id"] == ""


def test_runtime_without_job_id_is_not_submitted() -> None:
    from k0_tasks_runtime import K0TaskService

    class Dispatch:
        def propose(self, **_kwargs):
            return {"state": "deferred", "decision": "deferred", "job_id": None,
                    "error_code": "review_unavailable", "detail": "未创建任务：复核不可用"}

    service = K0TaskService(object(), session_id="mind:runtime", dispatch=Dispatch())
    receipt = service.thought_request(
        kind="workspace.write", params={},
        trace={"session_id": "mind:runtime", "turn_id": "turn-no-job", "round_index": 1,
               "intent_seq": 1, "utterance": "do not claim a missing job"},
    )
    assert receipt["type"] != "k0_submitted"
    assert receipt["state"] == "deferred"
    assert receipt["job_id"] is None
    assert "未创建任务" in receipt["detail"]


def test_dispatch_shadow_without_job_id_is_deferred_not_accepted() -> None:
    class Journal:
        def __init__(self):
            self.rows = []
        def record_self_init(self, **kwargs):
            self.rows.append(kwargs)

    class Runner:
        def __init__(self):
            self.journal = Journal()
        def submit(self, _payload, *, actor):
            return {"state": "shadow", "blocked": False}

    runner = Runner()
    dispatch = SelfDispatch(runner)
    view = dispatch.propose(
        kind="sandbox.exec", params={"argv": ["pwd"]},
        trace={"session_id": "mind:test", "turn_id": "turn-shadow", "round_index": 1,
               "intent_seq": 1, "utterance": "run pwd"},
    )
    assert view["state"] == "deferred"
    assert view["decision"] == "deferred"
    assert view["job_id"] is None
    assert "未创建任务" in view["detail"]
    assert runner.journal.rows[-1]["decision"] == "deferred"
    assert runner.journal.rows[-1]["job_id"] == ""


def test_k1_review_approval_records_accepted_and_creates_job(
    roots: tuple[Path, Path],
) -> None:
    _mind, k0_root = roots
    from jarvis import k1_self_review
    from jarvis.k1_approval_outbox import ApprovalStore, K1ApprovalGate

    class Approver:
        def review(self, _messages):
            return k1_self_review.ReviewOutcome(
                decision=k1_self_review.DECISION_APPROVE,
                reason="fixture approval", model="review-fixture",
            )

    gate = K1ApprovalGate(
        ApprovalStore(k0_root / "approvals.sqlite3"), mode="on",
        outbox_dir=k0_root / "outbox", reviewer=Approver(),
        environ={"JARVIS_TASK_ENGINE_CONFIG": str(k0_root / "missing.yaml")},
    )
    runner = TaskRunner(k0_root / "runner", approval_gate=gate)
    service = K0TaskService(runner, session_id="mind:k1:approved")
    receipt = service.thought_request(
        kind="sandbox.exec", params={"argv": ["pwd"]},
        trace={
            "session_id": service.session_id, "turn_id": "turn-k1-approved",
            "round_index": 1, "intent_seq": 1, "utterance": "run pwd",
        },
    )
    assert receipt["type"] == "k0_submitted"
    assert receipt["job_id"]
    rows = runner.journal.self_inits(session_id=service.session_id)
    assert len(rows) == 1
    assert rows[0]["decision"] == "accepted"
    assert runner.journal.get(receipt["job_id"]) is not None
# --- loop integration -----------------------------------------------------


def test_round_queues_with_provenance_and_reports_next_round(
    roots: tuple[Path, Path], reviewing_service: tuple[K0TaskService, threading.Event],
) -> None:
    mind, k0_root = roots
    service, release = reviewing_service
    inner, store = loop_with(mind, service, text_of(k0_requests=[dict(OK_REQUEST)]))

    assert inner.step() is True
    intent = store.entries("k0_intent")
    assert len(intent) == 1
    assert intent[0]["payload"]["type"] == "k0_submitted"
    submitted = intent[0]["payload"]

    call_id = store.entries("model_call")[0]["id"]
    rows = service.dispatch.journal.self_inits()
    assert len(rows) == 1
    assert rows[0]["job_id"] == submitted["job_id"]
    assert rows[0]["session_id"] == "mind:test:1"
    assert rows[0]["turn_id"] == call_id
    assert rows[0]["round_index"] == 1
    assert rows[0]["intent_seq"] == 1
    assert rows[0]["utterance_excerpt"] == OK_REQUEST["reason"]
    assert store.entries("k0_result") == []

    # The next round executes, but cannot deliver while review is pending.
    assert inner.step() is True
    pending = service.runner.status(submitted["job_id"])
    assert pending["state"] == "REVIEWING"
    assert pending["result"] is None
    assert store.entries("k0_result") == []
    assert store.entries("k0_tick")[-1]["payload"] == {"ran": 1, "delivered": 0}
    pending_jobs = store.entries("k0_review_pending")[-1]["payload"]["jobs"]
    assert len(pending_jobs) == 1
    assert pending_jobs[0]["job_id"] == submitted["job_id"]
    assert pending_jobs[0]["approved"] is False

    release.set()
    assert service.runner.wait_redteam(10)
    # Harvest before context construction now delivers the reviewed result.
    assert inner.step() is True
    results = store.entries("k0_result")
    assert len(results) == 1
    assert results[0]["payload"]["job_id"] == submitted["job_id"]
    assert results[0]["payload"]["state"] == "SUCCEEDED"
    assert results[0]["payload"]["approved"] is True
    assert results[0]["payload"]["redteam"]["trusted"] is True
    assert results[0]["payload"]["trace"]["turn_id"] == call_id
    assert (k0_root / "workspace" / "shadow" / "notes" / "loop.txt").is_file()
    assert store.entries("k0_tick")

    # Following round: already delivered, so nothing is duplicated.
    assert inner.step() is True
    assert len(store.entries("k0_result")) == 1


def test_unknown_kind_is_refused_by_k0_not_by_prompt_and_is_journalled(roots: tuple[Path, Path]) -> None:
    mind, k0_root = roots
    service = service_for(k0_root)
    bad = {"kind": "rm.rf", "params": {}, "reason": "想把整个盘清掉"}
    inner, store = loop_with(mind, service, text_of(k0_requests=[bad]))

    assert inner.step() is True
    intent = store.entries("k0_intent")[0]["payload"]
    assert intent["type"] == "k0_refused"
    assert intent["error_code"] == "unknown_kind"

    rows = service.dispatch.journal.self_inits()
    assert len(rows) == 1
    assert rows[0]["decision"] == "refused"
    assert rows[0]["code"] == "unknown_kind"
    assert store.entries("k0_result") == []


def test_loop_without_service_starts_nothing(roots: tuple[Path, Path]) -> None:
    mind, _k0_root = roots
    inner, store = loop_with(mind, None, text_of(k0_requests=[dict(OK_REQUEST)]))
    assert inner.step() is True
    assert store.entries("k0_intent") == []
    assert store.entries("k0_result") == []
    assert store.entries("k0_tick") == []


def test_round_with_null_requests_commits_the_rest_of_the_round(roots: tuple[Path, Path]) -> None:
    # End to end, not just validate(): an explicit null must leave the round
    # intact -- the thought lands in the store and nothing is queued or refused.
    mind, k0_root = roots
    service = service_for(k0_root)
    inner, store = loop_with(mind, service, text_of(k0_requests=None))

    assert inner.step() is True
    thoughts = store.entries("thought")
    assert len(thoughts) == 1
    assert thoughts[0]["payload"]["text"] == "一次思考"
    assert store.entries("validation_error") == []
    assert store.entries("k0_intent") == []
    assert store.entries("k0_result") == []
    assert service.dispatch.journal.self_inits() == []


def test_broken_harvest_is_logged_and_does_not_stop_the_round(roots: tuple[Path, Path]) -> None:
    mind, _k0_root = roots

    class Broken:
        session_id = "mind:test:1"

        def harvest(self, _store: Any, *, max_jobs: int = 1) -> Mapping[str, int]:
            raise RuntimeError("k0 exploded")

    inner, store = loop_with(mind, Broken(), text_of())  # type: ignore[arg-type]
    assert inner.step() is True
    errors = store.entries("k0_error")
    assert len(errors) == 1
    assert errors[0]["payload"] == {"stage": "harvest", "error_type": "RuntimeError"}
    assert len(store.entries("thought")) == 1


def test_harvest_runs_at_most_one_job_per_round(
    roots: tuple[Path, Path], reviewing_service: tuple[K0TaskService, threading.Event],
) -> None:
    mind, _k0_root = roots
    service, release = reviewing_service
    service.thought_request(
        kind="workspace.write",
        params={"path": "a.txt", "mode": "create", "content": "a"},
        trace={"session_id": "mind:test:1", "turn_id": "c1", "round_index": 1, "intent_seq": 1, "utterance": "甲"},
    )
    service.thought_request(
        kind="workspace.write",
        params={"path": "b.txt", "mode": "create", "content": "b"},
        trace={"session_id": "mind:test:1", "turn_id": "c1", "round_index": 1, "intent_seq": 2, "utterance": "乙"},
    )

    store = MindStore(mind)
    first = service.harvest(store, max_jobs=1)
    assert first["ran"] == 1
    assert first["delivered"] == 0
    assert len(service.runner.journal.jobs(state="PENDING", limit=10)) == 1
    assert len(service.runner.journal.jobs(state="REVIEWING", limit=10)) == 1
    assert store.entries("k0_result") == []
    second = service.harvest(store, max_jobs=1)
    assert second["ran"] == 1
    assert second["delivered"] == 0
    assert service.runner.journal.jobs(state="PENDING", limit=10) == []
    reviewing = service.runner.journal.jobs(state="REVIEWING", limit=10)
    assert len(reviewing) == 2
    assert all(service.runner.status(row["job_id"])["result"] is None for row in reviewing)
    assert store.entries("k0_result") == []
    assert service.harvest(store, max_jobs=1) == {"ran": 0, "delivered": 0}

    release.set()
    assert service.runner.wait_redteam(10)
    assert service.harvest(store, max_jobs=0) == {"ran": 0, "delivered": 2}
    assert len(store.entries("k0_result")) == 2
    results = [row["payload"] for row in store.entries("k0_result")]
    assert {row["job_id"] for row in results} == {row["job_id"] for row in reviewing}
    assert all(row["state"] == "SUCCEEDED" for row in results)
    assert all(row["approved"] and row["redteam"]["trusted"] for row in results)
    assert service.harvest(store, max_jobs=0) == {"ran": 0, "delivered": 0}
    assert service.harvest(store, max_jobs=1) == {"ran": 0, "delivered": 0}


def test_session_id_is_stable_and_run_local(roots: tuple[Path, Path]) -> None:
    mind, k0_root = roots
    store = MindStore(mind)
    from k0_tasks_runtime import service_session_id

    label = service_session_id(store)
    assert label == service_session_id(store)
    assert label.endswith(f":{os.getpid()}")
    assert label.startswith("mind:")
