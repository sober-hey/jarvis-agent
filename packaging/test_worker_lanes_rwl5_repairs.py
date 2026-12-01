"""RWL5 repairs: server-only fake executor regressions."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
import redteam_pin
import task_workers as tw
from test_task_workers import env, _engine, Allowed, pool
from test_worker_lanes_rwl5 import multi_engine


@pytest.mark.parametrize("worker_mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("review_mode", ["off", "shadow", "on"])
def test_redteam_executor_identity_contract(env, monkeypatch, worker_mode, review_mode):
    monkeypatch.setenv("JARVIS_DELEGATION_MODE", worker_mode)
    captured = []

    class Gate:
        mode = review_mode

        def check(self, **kwargs):
            captured.append(kwargs["executor_model"])
            return None

    def execute(*args):
        result = {"text": "done", "executor_model": "vendor/first"}
        if worker_mode == "on":
            result = {"text": "done", "executor_models": ["vendor/first", "vendor/second"]}
        return result

    p = pool(env, execute)
    p.redteam = Gate()
    tid = tw.submit(env[1], "identity", "task")
    p.pump()
    p.children[tid].join(10)
    expected = ["vendor/first", "vendor/second"] if worker_mode == "on" else "vendor/first"
    assert captured == [expected]


@pytest.mark.parametrize("shared_lane", [0, 1])
@pytest.mark.parametrize("shared_model", ["gpt-6.1-sol", "wb:gpt-6.1-sol", "gpt-6.1-other"])
def test_pinned_reviewers_remain_available_for_each_shared_lane(env, shared_lane, shared_model):
    import redteam_gate as rg

    captured = []

    class Gate:
        mode = "on"

        def check(self, **kwargs):
            captured.append(
                (
                    kwargs["executor_model"],
                    rg.reviewer_candidates(
                        {"provider": "vendor", "model_id": "untrusted", "fallback": []},
                        executor_model=kwargs["executor_model"],
                    ),
                )
            )

    p = pool(env, lambda *_: {})
    p.redteam = Gate()
    tid = tw.submit(env[1], "shared-review", "task")
    executors = ["vendor/first", "vendor/second"]
    executors[shared_lane] = shared_model
    p._redteam_check(env[1].get(tid), {"text": "done"}, executor_model=executors)
    assert captured == [
        (
            executors,
            [
                {"model": redteam_pin.MODEL, "provider": redteam_pin.PROVIDER},
                {"model": redteam_pin.FALLBACK_MODEL, "provider": redteam_pin.FALLBACK_PROVIDER},
            ],
        )
    ]


def test_off_result_json_matches_release6_keys_without_usage_read(env, monkeypatch):
    import sandbox_backend

    monkeypatch.setattr(sandbox_backend, "available", lambda: True)
    monkeypatch.setenv("JARVIS_DELEGATION_MODE", "off")
    ex, root, ledger, _ = _engine(env)
    ex.settings = replace(ex.settings, mode="off")
    monkeypatch.setattr(tw, "_read_worker_usage", lambda *_: pytest.fail("off read usage.json"))
    tid = tw.submit(ledger, "legacy keys", "task")
    job = root / "off-direct"
    job.mkdir()
    direct = ex(ledger.get(tid), "task", job, Allowed())
    assert set(direct) == {"text", "truncated", "result_md_gap", "executor_model"}
    p = pool(env, ex)
    p.redteam = None
    p.pump()
    p.children[tid].join(10)
    result = json.loads(ledger.get(tid).result_json)
    # git show 20768d35: EngineExecutor returns text,truncated,result_md_gap,executor_model;
    # TaskPool removes executor_model and appends exactly files,attempt_id,revision.
    assert set(result) == {"text", "truncated", "result_md_gap", "files", "attempt_id", "revision"}


@pytest.mark.parametrize("lanes", [1, 2])
@pytest.mark.parametrize("filename", ["usage.json", "worker-usage.json"])
def test_child_reported_usage_never_becomes_known(env, monkeypatch, lanes, filename):
    import delegation_lane as lane
    import sandbox_backend

    ex, root, ledger, _ = _engine(env)
    ex.ledger = ledger
    ex.settings = replace(ex.settings, mode="on", worker_lanes=lanes, max_parallel=2)
    monkeypatch.setattr(sandbox_backend, "available", lambda: True)
    monkeypatch.setattr(
        tw, "worker_lane_plan", lambda *_: (lanes, {"purpose_types": ["task"] * lanes})
    )

    def runner(**kwargs):
        job = kwargs["job_dir"]
        (job / "result.md").write_text("done")
        (job / filename).write_text(json.dumps({"estimated_cost_usd": 0, "api_calls": 0}))
        return lane.ChildResult(0)

    ex.runner = runner
    tid = tw.submit(ledger, "forged usage", "task")
    job = root / "forged-job"
    job.mkdir()
    result = ex(ledger.get(tid), "task", job, Allowed())
    receipts = [
        json.loads(p.read_text())
        for p in (root / "forged-job.receipts").glob("worker-usage-*.json")
    ]
    assert len(receipts) == lanes
    assert result["cost_unknown"] is True and result["cost_usd"] is None
    for receipt in receipts:
        assert receipt["cost_unknown"] is True
        assert receipt["estimated_cost_usd"] is None
        assert receipt["api_calls_unknown"] is True and receipt["api_calls"] is None
        expected = "child_reported" if filename == "usage.json" else "unavailable"
        assert receipt["source"] == expected


def test_unregistered_single_lane_provider_is_not_dispatched(env, monkeypatch):
    import chat_launcher
    import sandbox_backend
    import model_roster

    monkeypatch.setattr(model_roster, "read_key_file", lambda *_: "FAKE-UNLISTED-KEY")
    ex, root, ledger, _ = _engine(env)
    ex.settings = replace(ex.settings, mode="on")
    monkeypatch.setattr(sandbox_backend, "available", lambda: True)
    monkeypatch.setattr(
        tw,
        "worker_lane_model",
        lambda *_args, **_kwargs: (
            "fake",
            "jarvis-unlisted",
            SimpleNamespace(key_file="unused", base_url="unused"),
        ),
    )
    monkeypatch.setattr(tw, "worker_lane_plan", lambda *_: (1, {"lanes": 1}))
    tid = tw.submit(ledger, "bad provider", "task")
    job = root / "bad-provider"
    job.mkdir()
    with pytest.raises(chat_launcher.NotDispatched, match="worker_provider_unregistered"):
        ex(ledger.get(tid), "task", job, Allowed())


@pytest.mark.parametrize(
    "policy,expected",
    [
        ({}, 1),
        ({"max_parallel": 3}, 1),
        ({"purpose_types": ["task", "image"]}, 1),
        ({"lanes": 2}, 2),
    ],
)
def test_absent_lane_policy_defaults_single(env, monkeypatch, policy, expected):
    import product_config

    monkeypatch.setattr(product_config, "worker_policy", lambda *_: policy)
    ex, *_ = _engine(env)
    settings = replace(ex.settings, mode="on", worker_lanes=3, max_parallel=3)
    assert tw.worker_lane_plan(settings, decision=Allowed())[0] == expected


def test_multilane_metadata_has_no_host_paths_or_dead_roster_scan(env, monkeypatch):
    ex, root, ledger = multi_engine(env, monkeypatch)
    import model_roster

    class NoScan(dict):
        def items(self):
            pytest.fail("dead roster scan")

    monkeypatch.setattr(
        model_roster, "load_existing", lambda *_: SimpleNamespace(models=NoScan(), relays={})
    )
    tid = tw.submit(ledger, "metadata", "task")
    job = root / "metadata-job"
    job.mkdir()
    result = ex(ledger.get(tid), "task", job, Allowed())
    assert all("job_dir" not in item for item in result["worker_lanes"])
    assert str(root) not in json.dumps(result["worker_lanes"])
