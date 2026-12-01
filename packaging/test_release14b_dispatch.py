"""Offline release-14b dispatch evidence regressions and in-memory old-code controls."""
import socket
from types import SimpleNamespace

import pytest
from test_k0_outcome_ownership_r5 import insert, rig  # noqa: F401

import sys as _sys
import pathlib as _pathlib
_src = str(_pathlib.Path(__file__).resolve().parents[1] / "src")
while _src in _sys.path:
    _sys.path.remove(_src)
_sys.path.insert(0, _src)
_j = _sys.modules.get("jarvis")
if _j is not None and not hasattr(_j, "__path__"):
    del _sys.modules["jarvis"]

from jarvis.k0.tasks import runner as module


@pytest.fixture(autouse=True)
def no_external_io(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("dispatch accounting tests must remain offline")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(module.subprocess, "Popen", forbidden)


class NoCoercion:
    def __int__(self):
        raise AssertionError("attempts must not be coerced")

    def __bool__(self):
        raise AssertionError("attempts must not be truth-tested")


class IntSubclass(int):
    def __int__(self):
        raise AssertionError("attempts must not be coerced")


UNKNOWN_ATTEMPTS = [
    pytest.param(None, id="null"),
    pytest.param("", id="empty-string"),
    pytest.param("unknown", id="unparseable-string"),
    pytest.param("0", id="string-zero"),
    pytest.param("1", id="string-one"),
    pytest.param(0.0, id="float-zero"),
    pytest.param(0.5, id="fraction"),
    pytest.param(-0.5, id="negative-fraction"),
    pytest.param(float("nan"), id="nan"),
    pytest.param(float("inf"), id="infinity"),
    pytest.param(False, id="false"),
    pytest.param(True, id="true"),
    pytest.param([], id="empty-list"),
    pytest.param({}, id="empty-dict"),
    pytest.param([1], id="nonempty-list"),
    pytest.param(NoCoercion(), id="coercion-trap"),
    pytest.param(IntSubclass(0), id="int-subclass"),
]


@pytest.mark.parametrize("attempts", UNKNOWN_ATTEMPTS)
def test_noninteger_attempts_are_conservative(attempts):
    assert module._dispatch_evidence({"attempts": attempts, "started_ms": None}, []) is True


def test_missing_job_or_attempts_is_not_proof_of_nonexecution():
    assert module._dispatch_evidence(None, []) is True
    assert module._dispatch_evidence({"started_ms": None}, []) is True


@pytest.mark.parametrize("attempts,expected", [(0, False), (1, True), (-1, True), (2**100, True)])
def test_integer_attempts_preserve_dispatch_evidence(attempts, expected):
    assert module._dispatch_evidence({"attempts": attempts, "started_ms": None}, []) is expected


@pytest.mark.parametrize("job,events", [
    ({"attempts": 0, "started_ms": 0}, []),
    *[({"attempts": 0}, [{"event": marker + ".handler"}])
      for marker in ("start", "dispatch", "recover", "resume", "retry")],
    ({"attempts": 0}, [{"event": "transition", "payload": {"to": "RUNNING"}}]),
    ({"attempts": 0}, [{"event": "transition", "payload": {"state": "running"}}]),
])
def test_other_positive_dispatch_evidence_is_preserved(job, events):
    assert module._dispatch_evidence(job, events) is True


@pytest.mark.parametrize("state", ["REJECTED", "CANCELED"])
@pytest.mark.parametrize("attempts", UNKNOWN_ATTEMPTS)
def test_unknown_attempts_settle_owned_denial_as_unknown(rig, monkeypatch, state, attempts):
    runner, store = rig
    runner.approval_gate = None
    job = "release14b-dispatch"
    runner.submit({"job_id": job, "kind": "workspace.write",
                   "params": {"path": "never-written.txt", "content": "never executed"}})
    runner.journal.event(job, "submit", payload={"k1_review_ids": ["dispatch-review"]})
    insert(store, "dispatch-review", job, decision="deny", mode="on")
    assert runner.journal.transition(job, state, expect=("PENDING",), effect_applied=0)
    runner.approval_gate = SimpleNamespace(store=store)
    original_get = runner.journal.get

    def malformed_row(job_id):
        row = original_get(job_id)
        return {**row, "attempts": attempts} if row is not None else None

    # Inject malformed values at the read boundary, without altering the schema.
    monkeypatch.setattr(runner.journal, "get", malformed_row)
    assert runner.harvest_outcomes() == [job]
    assert store.self_reviews(job_id=job)[0]["outcome"] == "unknown"
    assert runner.harvest_outcomes() == []
    assert not (runner.workspace.root / "never-written.txt").exists()


@pytest.mark.parametrize("state", ["REJECTED", "CANCELED"])
def test_positive_zero_still_proves_denied(rig, state):
    runner, store = rig
    runner.approval_gate = None
    job = "release14b-positive-zero"
    runner.submit({"job_id": job, "kind": "workspace.write",
                   "params": {"path": "never-written.txt", "content": "never executed"}})
    runner.journal.event(job, "submit", payload={"k1_review_ids": ["zero-review"]})
    insert(store, "zero-review", job, decision="deny", mode="on")
    assert runner.journal.transition(job, state, expect=("PENDING",), effect_applied=0)
    runner.approval_gate = SimpleNamespace(store=store)
    assert runner.harvest_outcomes() == [job]
    assert store.self_reviews(job_id=job)[0]["outcome"] == "denied"


# Frozen release-14 function; compile/replace only in memory, never edit the source.
OLD_DISPATCH = '''\
def _dispatch_evidence(job, events):
    if job is None:
        return True
    if int(job.get("attempts") or 0) != 0 or job.get("started_ms") is not None:
        return True
    for event in events or ():
        name = str(event.get("event") or "").casefold()
        if any(marker in name for marker in DISPATCH_EVENT_MARKERS):
            return True
        payload = event.get("payload")
        if isinstance(payload, Mapping):
            target = str(payload.get("to") or payload.get("state") or "").upper()
            if target == STATE_RUNNING:
                return True
    return False
'''


@pytest.mark.parametrize("attempts", ["unknown", "0", 0.5, None])
@pytest.mark.parametrize("layer", ["predicate", "harvest"])
def test_release14_old_code_negative_control(rig, monkeypatch, attempts, layer):
    scope = dict(vars(module))
    exec(compile(OLD_DISPATCH, "<release14-dispatch-negative>", "exec"), scope)
    monkeypatch.setattr(module, "_dispatch_evidence", scope["_dispatch_evidence"])
    with pytest.raises((AssertionError, ValueError)) as caught:
        if layer == "predicate":
            test_noninteger_attempts_are_conservative(attempts)
        else:
            test_unknown_attempts_settle_owned_denial_as_unknown(
                rig, monkeypatch, "CANCELED", attempts)
    print(f"NEGATIVE {layer} attempts={attempts!r}: old code is RED: {caught.value}")
