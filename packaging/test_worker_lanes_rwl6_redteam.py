"""RWL6 medium5: real RedteamGate, signed receipts and TaskPool JSON.

Server-only regressions. Only reviewer transport and worker output are fake;
Gate.check/review, signing, verification, JSONL recording and pool persistence
are real. All keys and records live below the pytest temporary directory.
"""

import json

import pytest
import redteam_gate as rg
import redteam_pin
import task_workers as tw
from test_task_workers import env, pool
from test_worker_lanes_rwl5 import multi_engine


LANE_MODELS = ["vendor/first", "vendor/second"]
LEGACY_REVIEWER = "independent-reviewer"
PINNED_REVIEWER = redteam_pin.MODEL
# reviewer_chain records the configured outage candidates, not just models
# actually called; a successful primary leaves the official fallback uncalled.
PINNED_CHAIN = [PINNED_REVIEWER, redteam_pin.FALLBACK_MODEL]
TEXT = "lane one: alpha; lane two: beta"


@pytest.fixture
def isolated_redteam(env, monkeypatch):
    root, _ = env
    values = {
        "JARVIS_DELEGATION_MODE": "on",
        "JARVIS_REDTEAM_MODE": "on",
        "JARVIS_REDTEAM_RECEIPT_KEY": str(root / "keys" / "redteam.key"),
        "JARVIS_COMPANY_ROOT": str(root / "company"),
        "JARVIS_REDTEAM_RECORD": str(root / "redteam.jsonl"),
        "JARVIS_REDTEAM_RECEIPT_MAX_AGE_SECONDS": "3600",
    }
    # TaskPool's second verification uses os.environ, not gate.environ.
    # Both verifiers must therefore resolve the same temporary signing key.
    for name, value in values.items():
        monkeypatch.setenv(name, value)

    def no_default_reviewer(*args, **kwargs):
        pytest.fail("real reviewer transport must never be constructed")

    monkeypatch.setattr(rg, "_default_reviewer", no_default_reviewer)
    return values


def _gate(root, values, primary, *, independent=True):
    other = "second" if primary == "first" else "first"
    fallback = [{"provider": "vendor", "model": other}]
    if independent:
        fallback.append({"provider": "vendor", "model": LEGACY_REVIEWER})
    calls = []

    def reviewer(*, model, provider, messages, effort=rg.DEFAULT_EFFORT):
        calls.append({"model": model, "provider": provider, "messages": messages, "effort": effort})
        return json.dumps(
            {
                "verdict": "pass",
                "severity": "none",
                "findings": [],
                "reason": "offline reviewer response",
            }
        )

    path = root / "redteam.jsonl"
    # Deliberately stale policy: neither worker exclusion nor an operator's
    # independent-reviewer fallback may replace the owner's fixed primary.
    gate = rg.RedteamGate(
        mode="on",
        policy={
            "redteam": {
                "provider": "vendor",
                "model_id": primary,
                "fallback": fallback,
                "max_rounds": 1,
            },
            "guardrails": {"redteam_differs_from_executor": True},
        },
        reviewer=reviewer,
        recorder=rg.jsonl_recorder(path),
        source="rwl6-medium5",
        environ=values,
    )
    assert type(gate) is rg.RedteamGate
    return gate, calls, path


def _artifact():
    # No job files: this is the exact artifact assembled by _redteam_check.
    return {"text": TEXT, "files": [], "truncated": False}


def _assert_verified(report, values, *, task_id, attempt, executor_models=None):
    assert report["hash_alg"] == "hmac-sha256"
    assert report["receipt_hmac"] and report["nonce"]
    assert report["receipt_verified"] is True
    assert report["receipt_problem"] == ""
    assert report["job_id"] == task_id
    assert report["attempt"] == attempt
    expected = LANE_MODELS if executor_models is None else executor_models
    assert report["executor_models"] == expected
    assert report["executor_model"] == ",".join(expected)
    assert isinstance(report["executor_models"], list)
    assert report["executor_model_known"] is True
    # Serialize first, then reverify the actual round-tripped report. A fake
    # gate or a pre-serialization verification cannot satisfy this assertion.
    restored = json.loads(json.dumps(report, ensure_ascii=False, allow_nan=False))
    verified = rg.verify_delivery_receipt(
        restored,
        job_id=task_id,
        attempt=attempt,
        artifact=_artifact(),
        round_no=1,
        environ=values,
    )
    assert verified["valid"] is True, verified
    assert verified["artifact_bound"] is True
    assert verified["fields"]["job_id"] == task_id
    assert verified["fields"]["attempt"] == attempt
    return restored


def _assert_record(path, report):
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(entries) == 1
    entry = entries[0]
    assert report["recorded"] is True
    assert entry["review_id"] == report["review_id"]
    assert entry["receipt_hmac"] == report["receipt_hmac"]
    assert entry["executor_model"] == report["executor_model"]
    # JSONL stores the canonical comma-joined lane identities, not the
    # report-only executor_models array; keep both views tied to the report.
    assert entry["executor_model"] == ",".join(report["executor_models"])
    assert entry["executor_model_known"] is True
    assert entry["job_id"] == report["job_id"]
    assert entry["attempt"] == report["attempt"]
    assert entry["source"] == "rwl6-medium5"
    assert json.loads(json.dumps(entry, allow_nan=False)) == entry


@pytest.mark.parametrize("primary", ["first", "second"])
def test_real_gate_check_signs_lane_list_and_uses_owner_pin(
    env,
    isolated_redteam,
    primary,
):
    root, ledger = env
    gate, calls, path = _gate(root, isolated_redteam, primary)
    p = pool(env, lambda *_: {}, redteam=gate)
    tid = tw.submit(ledger, "review lane output", "combine alpha and beta")
    result = {"text": TEXT, "files": [], "attempt_id": "rwl6-direct-attempt"}

    decision = p._redteam_check(ledger.get(tid), result, executor_model=list(LANE_MODELS))

    assert decision["mode"] == "on"
    assert decision["blocked"] is False
    assert decision["receipt"]["valid"] is True
    assert [(call["provider"], call["model"], call["effort"]) for call in calls] == [
        (redteam_pin.PROVIDER, PINNED_REVIEWER, redteam_pin.EFFORT)
    ]
    report = decision["report"]
    assert report["verdict"] == "pass"
    assert report["reviewer_model"] == PINNED_REVIEWER
    assert report["reviewer_chain"] == PINNED_CHAIN
    # The routing invariant is the owner pin, not reviewer/worker inequality.
    restored = _assert_verified(report, isolated_redteam, task_id=tid, attempt=result["attempt_id"])
    assert json.loads(json.dumps(decision, allow_nan=False))["report"] == restored
    _assert_record(path, report)

    # Negative controls use the real verifier: signature and delivery bindings
    # must still matter after carrying a multi-model executor through the gate.
    forged = {**restored, "reviewer_model": "first"}
    checked = rg.verify_delivery_receipt(
        forged,
        job_id=tid,
        attempt=result["attempt_id"],
        artifact=_artifact(),
        environ=isolated_redteam,
    )
    assert checked["valid"] is False
    assert checked["reason"] == "bad_signature"
    for changed in (
        {"job_id": "another-task"},
        {"attempt": "another-attempt"},
        {"artifact": {**_artifact(), "text": "changed output"}},
    ):
        args = {
            "job_id": tid,
            "attempt": result["attempt_id"],
            "artifact": _artifact(),
            "environ": isolated_redteam,
        }
        args.update(changed)
        assert rg.verify_delivery_receipt(restored, **args)["valid"] is False


@pytest.mark.parametrize("primary", ["first", "second"])
def test_real_gate_keeps_pin_when_reviewer_is_either_worker_lane(
    env,
    isolated_redteam,
    primary,
):
    root, ledger = env
    gate, calls, path = _gate(root, isolated_redteam, primary, independent=False)
    p = pool(env, lambda *_: {}, redteam=gate)
    tid = tw.submit(ledger, "review conflict", "combine alpha and beta")
    result = {"text": TEXT, "files": [], "attempt_id": "rwl6-conflict-attempt"}
    models = list(LANE_MODELS)
    index = 0 if primary == "first" else 1
    models[index] = redteam_pin.PROVIDER + "/" + PINNED_REVIEWER

    decision = p._redteam_check(ledger.get(tid), result, executor_model=models)

    # New owner contract explicitly allows every execution model, including
    # the pinned reviewer itself; no independent candidate is required.
    assert [(call["provider"], call["model"], call["effort"]) for call in calls] == [
        (redteam_pin.PROVIDER, PINNED_REVIEWER, redteam_pin.EFFORT)
    ]
    assert rg.same_model(calls[0]["model"], models[index])
    assert decision["blocked"] is False
    assert decision["report"]["verdict"] == "pass"
    assert decision["report"]["reviewer_model"] == PINNED_REVIEWER
    assert decision["report"]["reviewer_chain"] == PINNED_CHAIN
    assert decision["receipt"]["valid"] is True
    _assert_verified(
        decision["report"],
        isolated_redteam,
        task_id=tid,
        attempt=result["attempt_id"],
        executor_models=models,
    )
    assert json.loads(json.dumps(decision, allow_nan=False))["blocked"] is False
    _assert_record(path, decision["report"])


@pytest.mark.parametrize("primary", ["first", "second"])
def test_pool_persists_real_gate_report_and_verifiable_lane_receipt(
    env,
    isolated_redteam,
    monkeypatch,
    primary,
):
    root, ledger = env
    gate, calls, path = _gate(root, isolated_redteam, primary)

    def execute(*args):
        return {"text": TEXT, "executor_models": list(LANE_MODELS)}

    p = pool(env, execute, redteam=gate)
    monkeypatch.setattr(tw, "deliver", lambda *args, **kwargs: "delivered")
    checked_models = []
    decisions = []
    real_check = p._redteam_check

    def observe_check(task, result, *, executor_model=""):
        # A spy only: never replace Gate.check or the TaskPool check result.
        checked_models.append(executor_model)
        decision = real_check(task, result, executor_model=executor_model)
        decisions.append(decision)
        return decision

    monkeypatch.setattr(p, "_redteam_check", observe_check)
    tid = tw.submit(ledger, "persist lane review", "combine alpha and beta")
    p.pump()
    assert tid in p.children
    p.children[tid].join(10)
    assert not p.children[tid].is_alive(), "pool child did not finish"

    task = ledger.get(tid)
    assert task.state == "done", (task.state, task.error, task.result_json)
    assert not task.error
    assert checked_models == [LANE_MODELS]
    assert isinstance(checked_models[0], list)
    assert [(call["provider"], call["model"], call["effort"]) for call in calls] == [
        (redteam_pin.PROVIDER, PINNED_REVIEWER, redteam_pin.EFFORT)
    ]
    assert len(decisions) == 1
    assert decisions[0]["blocked"] is False
    assert decisions[0]["receipt"]["valid"] is True
    persisted = json.loads(task.result_json)
    assert persisted["text"] == TEXT
    assert "executor_model" not in persisted
    assert "executor_models" not in persisted
    assert persisted["redteam"] == decisions[0]["report"]
    report = persisted["redteam"]
    assert report["verdict"] == "pass"
    assert report["reviewer_chain"] == PINNED_CHAIN
    assert report["reviewer_model"] == PINNED_REVIEWER
    _assert_verified(report, isolated_redteam, task_id=tid, attempt=persisted["attempt_id"])
    assert json.loads(json.dumps(persisted, allow_nan=False)) == persisted
    _assert_record(path, report)


def test_actual_multilane_executor_reaches_real_gate(env, isolated_redteam, monkeypatch):
    import delegation_lane as lane

    ex, root, ledger = multi_engine(env, monkeypatch)
    import model_roster
    from types import SimpleNamespace

    route = SimpleNamespace(
        key_file="synthetic-only", base_url="https://example.invalid/v1", relay="deepseek"
    )
    monkeypatch.setattr(
        model_roster,
        "load_existing",
        lambda *a: SimpleNamespace(models={}, relays={"deepseek": SimpleNamespace(disabled=False)}),
    )
    monkeypatch.setattr(model_roster, "key_file_problem", lambda *a: "")
    monkeypatch.setattr(model_roster, "read_key_file", lambda *a: "FAKE-LANE")
    monkeypatch.setattr(
        tw,
        "worker_lane_model",
        lambda policy, purpose, *a, **kw: (
            "first" if purpose == "task" else "second",
            "jarvis-deepseek",
            route,
        ),
    )
    real_plan = tw.worker_lane_plan

    def plan(*args, **kwargs):
        count, policy = real_plan(*args, **kwargs)
        return count, {
            **policy,
            "purpose_types": ["task", "research"],
            "models": {**policy.get("models", {}), "research": "second"},
        }

    monkeypatch.setattr(tw, "worker_lane_plan", plan)
    # Both lane identities share a provider but have different models.
    expected = ["jarvis-deepseek/first", "jarvis-deepseek/second"]
    calls = []

    def reviewer(**kwargs):
        calls.append((kwargs["provider"], kwargs["model"], kwargs["effort"]))
        return json.dumps({"verdict": "pass", "severity": "none", "findings": []})

    gate = rg.RedteamGate(
        mode="on",
        policy={
            "redteam": {
                "provider": "jarvis-deepseek",
                "model_id": "first",
                "fallback": [
                    {"provider": "jarvis-deepseek", "model": "second"},
                    {"provider": "jarvis-deepseek", "model": LEGACY_REVIEWER},
                ],
                "max_rounds": 1,
            },
            "guardrails": {"redteam_differs_from_executor": True},
        },
        reviewer=reviewer,
        recorder=rg.jsonl_recorder(root / "redteam.jsonl"),
        environ=isolated_redteam,
    )
    seen = []

    def runner(*, argv, env, job_dir, timeout):
        seen.append(json.loads((job_dir / "task.json").read_text())["model"])
        (job_dir / "result.md").write_text("offline lane result")
        (job_dir / "usage.json").write_text(json.dumps({"api_calls": 1, "estimated_cost_usd": 999}))
        return lane.ChildResult(0)

    ex.runner = runner
    execution_errors = []
    real_execute = ex._execute

    def capture(*args, **kwargs):
        try:
            return real_execute(*args, **kwargs)
        except Exception:
            import traceback

            execution_errors.append(traceback.format_exc())
            raise

    monkeypatch.setattr(ex, "_execute", capture)
    p = pool((root, ledger), ex, redteam=gate)
    monkeypatch.setattr(tw, "deliver", lambda *args, **kwargs: "delivered")
    tid = tw.submit(ledger, "actual fanout", "research task")
    p.pump()
    p.children[tid].join(15)
    task = ledger.get(tid)
    assert task.state == "done", (
        task.error,
        task.result_json,
        ledger.attempts(tid),
        execution_errors,
    )
    assert sorted(seen) == ["first", "second"]
    assert calls == [(redteam_pin.PROVIDER, PINNED_REVIEWER, redteam_pin.EFFORT)]
    result = json.loads(task.result_json)
    report = result["redteam"]
    assert report["executor_models"] == expected
    assert report["reviewer_model"] == PINNED_REVIEWER
    assert report["reviewer_chain"] == PINNED_CHAIN
    assert report["receipt_verified"] is True
    check = rg.verify_delivery_receipt(
        report,
        job_id=tid,
        attempt=result["attempt_id"],
        artifact={"text": result["text"], "files": [], "truncated": False},
        environ=isolated_redteam,
    )
    assert check["valid"] is True
    receipts = list((root / "tasks" / tid).glob("*.receipts/worker-usage-*.json"))
    assert len(receipts) == 2
    assert all(json.loads(path.read_text())["source"] == "child_reported" for path in receipts)
    assert json.loads(json.dumps(result, allow_nan=False)) == result
