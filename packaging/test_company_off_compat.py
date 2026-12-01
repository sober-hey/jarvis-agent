"""COMPANY=off compatibility against real consumers at frozen 9216b649.

This is not a test of a reimplemented scheduler or a fabricated routing helper.
Both arms execute task_workers.default_redteam -> RedteamGate.check -> review,
and Wiring.create -> Daemon._thought_delay -> Wiring.thought_delay -> the real
SQLite budget/cost-cap consumers. Only the reviewer transport is replaced;
clock/nonce inputs are fixed and the deadline seam is observed while delegating
unchanged to its original implementation in each arm. No policy loader,
candidate selector, budget method, or cadence function is mocked.

Baseline sources: company_policy.py, redteam_gate.py, daemon_wiring.py and
jarvis_daemon.py at 9216b649. COMPANY=off is NOT REDTEAM=off, nor does
it imply THINK_PLAN=off. Those independent switches are covered separately.
No model requests or production files are needed. Run only in an offline test
checkout; all mutable data is created below pytest's isolated temporary root.
"""

from __future__ import annotations

import importlib
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import types
import tempfile

import pytest
import redteam_pin as pin

BASELINE = "9216b649f98b5cff71b2f7d17146b833ba05f369"
REPO = Path(__file__).resolve().parents[1]
NOW = 1793664000.0  # Frozen clock; no wall-clock-dependent budget comparison.


def _baseline_module(name, monkeypatch):
    """Load the actual frozen module, reading its source in <=40-line batches.

    A missing git object is a failure, never a skip or a fallback to HEAD.
    __file__ remains the real packaging path so sibling imports match production.
    """
    exported = os.environ.get("JARVIS_FROZEN_SOURCE_DIR")
    if exported:
        # Source-export seam for negative subprocess copies; never shares .git.
        module_name = f"_company_off_9216b649_{name}"
        module = types.ModuleType(module_name)
        module.__file__ = str(REPO / "packaging" / f"{name}.py")
        monkeypatch.setitem(sys.modules, module_name, module)
        chunks = []
        with (Path(exported) / f"{name}.py").open() as handle:
            while batch := list(itertools.islice(handle, 40)):
                chunks.extend(batch)
        exec(compile("".join(chunks), module.__file__, "exec"), module.__dict__)
        return module
    command = ["git", "show", f"{BASELINE}:packaging/{name}.py"]
    with subprocess.Popen(
        command, cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True,
    ) as process:
        assert process.stdout is not None
        chunks = []
        while batch := list(itertools.islice(process.stdout, 40)):
            chunks.extend(batch)
        assert process.stderr is not None
        error = process.stderr.read()
        assert process.wait() == 0, error
    module_name = f"_company_off_9216b649_{name}"
    module = types.ModuleType(module_name)
    module.__file__ = str(REPO / "packaging" / f"{name}.py")
    monkeypatch.setitem(sys.modules, module_name, module)
    # Export frozen bytes outside the checkout; never overwrite repository source.
    with tempfile.TemporaryDirectory(prefix="company-off-9216b649-") as directory:
        source = Path(directory) / f"{name}.py"
        source.write_text("".join(chunks))
        exec(compile("".join(chunks), str(source), "exec"), module.__dict__)
    return module


@pytest.fixture
def offline_env(monkeypatch, tmp_path):
    import tempfile
    # 不用硬编码宿主路径：product_home 支持用 JARVIS_ACCEPTANCE_BASE 覆盖验收地基，
    # 但要求 BASE/t 存在且属主非共享。AF_UNIX 还有 104 字节上限，所以用短前缀。
    _base = Path(tempfile.mkdtemp(prefix="acc-", dir=Path(tempfile.gettempdir())))
    _parent = _base / "t"
    _parent.mkdir()
    _parent.chmod(0o700)
    tmp_root = tempfile.TemporaryDirectory(prefix="r-", dir=_parent)
    tmp_path = Path(tmp_root.name)
    # Remove inherited runtime switches/paths rather than silently using host
    # routing, credentials, independent scheduling, or integration settings.
    for name in tuple(os.environ):
        if name.startswith("JARVIS_") and name != "JARVIS_FROZEN_SOURCE_DIR":
            monkeypatch.delenv(name)
    monkeypatch.setenv("JARVIS_ACCEPTANCE_BASE", str(_base))
    monkeypatch.setenv("JARVIS_COMPANY_MODE", "off")
    monkeypatch.setenv("JARVIS_THINK_PLAN", "off")
    monkeypatch.setenv("JARVIS_THINK_SCHEDULE", "off")
    monkeypatch.setenv("JARVIS_COST_CAP_MODE", "off")
    monkeypatch.setenv("JARVIS_REDTEAM_MODE", "shadow")
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JARVIS_REDTEAM_POLICY", str(tmp_path / "company/policy.json"))
    monkeypatch.setenv("JARVIS_REDTEAM_RECORD", str(tmp_path / "reviews.jsonl"))
    monkeypatch.setenv("JARVIS_REDTEAM_RECEIPT_KEY", str(tmp_path / "offline-receipt.key"))
    try:
        yield tmp_path
    finally:
        tmp_root.cleanup()


@pytest.fixture
def consumers(offline_env, monkeypatch):
    names = ("company_policy", "redteam_gate", "task_workers", "jarvis_daemon", "daemon_wiring")
    current = {name: importlib.import_module(name) for name in names}
    frozen = {name: _baseline_module(name, monkeypatch) for name in names}
    return current, frozen


def _write_policy(root, data):
    directory = root / "company"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    (directory / "policy.json").write_text(json.dumps(data), encoding="utf-8")


def _observe_deadlines(gate_module, patch):
    """Record the real deadline seam without replacing either arm's scheduler."""
    deadlines = []
    original = gate_module._call_with_deadline

    def observed(call, *, timeout_s, **kwargs):
        deadlines.append(timeout_s)
        return original(call, timeout_s=timeout_s, **kwargs)

    # Module-local clock proxy: do not freeze Python's shared time module or
    # queue/thread timeout machinery. Both real review arms get identical time.
    patch.setattr(gate_module, "time", types.SimpleNamespace(
        monotonic=lambda: NOW, time=lambda: NOW,
    ))
    patch.setattr(gate_module, "_call_with_deadline", observed)
    return deadlines


def _redteam_observation(modules, monkeypatch, *, executor, unavailable,
                         verdict="pass"):
    """Start at the existing COMPANY=off task delivery gate factory."""
    gate_module = modules["redteam_gate"]
    calls, records = [], []

    def transport(*, model, provider, messages, effort):
        calls.append({"model": model, "provider": provider,
                      "effort": effort, "messages": messages})
        if model in unavailable:
            raise gate_module.ReviewUnavailable("offline_candidate_unavailable")
        return json.dumps({"verdict": verdict,
                           "severity": "none" if verdict == "pass" else "high",
                           "findings": [], "reason": "offline transport response"})

    # task_workers performs its real sibling import; bind only the module arm,
    # not its factory, file loader, normaliser, reviewer selector, or review().
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "redteam_gate", gate_module)
        patch.setattr(gate_module.secrets, "token_hex", lambda n: "fixed_offline_nonce")
        deadlines = _observe_deadlines(gate_module, patch)
        gate = modules["task_workers"].default_redteam(source="company_off_compat")
        assert gate is not None
        assert isinstance(gate, gate_module.RedteamGate)
        gate.reviewer, gate.recorder = transport, records.append
        result = gate.check(task_brief="Check the documented arithmetic result",
                            artifact="The result is four.", executor_model=executor)
    assert calls, "The real review path must reach the transport seam"
    assert len(records) == 1, "The real report finalizer must reach its recorder"
    report = result["report"]
    assert report["verdict"] == verdict, report
    assert result["blocked"] is False
    assert records[0]["reviewer_model"] == calls[-1]["model"]
    fields = ("reviewer_model", "reviewer_provider", "effort", "thinking_model",
              "executor_models", "verdict", "mode", "attempts", "total_budget_s")
    return calls, {key: report[key] for key in fields}, deadlines


@pytest.mark.parametrize(
    "executor,unavailable,expected_models,expected_providers",
    [
        ("gpt-5.1", (), ["deepseek-v4-pro"], ["dashscope"]),
        ("deepseek-v4-pro", (), ["qwen3.8-max"], ["dashscope"]),
        ("", (), ["qwen3.8-max"], ["dashscope"]),
        ("gpt-6.1-sol", (), ["deepseek-v4-pro"], ["dashscope"]),
        ("deepseek-flash", (), ["deepseek-v4-pro"], ["dashscope"]),
        ("gpt-5.1", ("deepseek-v4-pro",),
         ["deepseek-v4-pro", "qwen3.8-max"], ["dashscope", "dashscope"]),
    ],
)
@pytest.mark.parametrize("verdict", ["pass", "fail"])
def test_company_off_missing_policy_preserves_real_redteam_consumption(
    consumers, offline_env, monkeypatch, executor, unavailable,
    expected_models, expected_providers, verdict,
):
    current, frozen = consumers
    assert not (offline_env / "company/policy.json").exists()
    # Actually execute the git-loaded 9216b649 consumers. The old arm retains
    # multi-candidate routing and executor/family avoidance, not the new pin.
    old_calls, old_report, old_deadlines = _redteam_observation(
        frozen, monkeypatch, executor=executor, unavailable=unavailable,
        verdict=verdict,
    )
    assert [call["model"] for call in old_calls] == expected_models
    assert [call["provider"] for call in old_calls] == expected_providers
    assert [call["effort"] for call in old_calls] == ["high"] * len(old_calls)
    # Equivalent outage by candidate position, not by obsolete model spelling.
    new_unavailable = (pin.MODEL,) if unavailable else ()
    calls, report, deadlines = _redteam_observation(
        current, monkeypatch, executor=executor, unavailable=new_unavailable,
        verdict=verdict,
    )
    models = [pin.MODEL, pin.FALLBACK_MODEL] if unavailable else [pin.MODEL]
    providers = [pin.PROVIDER, pin.FALLBACK_PROVIDER] if unavailable else [pin.PROVIDER]
    efforts = ["high", "high"] if unavailable else ["high"]
    assert [call["model"] for call in calls] == models
    assert [call["provider"] for call in calls] == providers
    assert [call["effort"] for call in calls] == efforts
    for arm_calls, arm_report, arm_efforts in (
        (old_calls, old_report, ["high"] * len(old_calls)),
        (calls, report, efforts),
    ):
        assert arm_report["reviewer_model"] == arm_calls[-1]["model"]
        assert arm_report["reviewer_provider"] == arm_calls[-1]["provider"]
        assert arm_report["effort"] == arm_efforts[-1]
        assert arm_report["executor_models"] == ([executor] if executor else [])
        assert arm_report["thinking_model"] == "deepseek-flash"
        assert arm_report["mode"] == "shadow"
        assert arm_report["attempts"] == [
            {"model": call["model"], "provider": call["provider"],
             "unavailable": "offline_candidate_unavailable"}
            for call in arm_calls[:-1]
        ]
    # A valid fail judgement is final: no extra fallback request in either arm.
    assert len(calls) == len(old_calls) == len(expected_models)
    for old_call, call, effort in zip(old_calls, calls, efforts):
        # Only the pinned effort instruction may differ; compare every role and
        # every content byte, including task/artifact, nonce and executor text.
        expected_messages = [dict(message) for message in old_call["messages"]]
        assert sum(message["content"].count("思考强度=high（")
                   for message in expected_messages) == 1
        expected_messages = [
            {**message, "content": message["content"].replace(
                "思考强度=high（", f"思考强度={effort}（", 1)}
            for message in expected_messages
        ]
        assert call["messages"][1:] == expected_messages[1:]
        import redteam_gate as active_rg,ceo
        expected_system=active_rg.build_messages("b","a",executor_model=executor,effort=effort)[0]["content"]
        assert call["messages"][0] == {"role":"system","content":expected_system}
        assert ceo.PROCESS_REVIEW_POLICY in expected_system
    identity = {"reviewer_model", "reviewer_provider", "effort", "total_budget_s"}
    def non_identity(value):
        return {key: ([{k: v for k, v in attempt.items()
                        if k not in {"model", "provider"}} for attempt in item]
                      if key == "attempts" else item)
                for key, item in value.items() if key not in identity}
    assert non_identity(report) == non_identity(old_report)
    # R3 owner-authorized budget delta; frozen routing/source stays unchanged.
    assert old_report["total_budget_s"] == 60.0
    assert report["total_budget_s"] == pin.TOTAL_TIMEOUT_S
    assert old_deadlines == [40.0] * len(old_calls)
    assert deadlines == [pin.CANDIDATE_TIMEOUT_S] * len(calls)


def test_company_off_explicit_redteam_file_and_hot_reload_remain_authoritative(
    consumers, offline_env, monkeypatch,
):
    current, frozen = consumers
    observations = []
    for label, modules in (("baseline", frozen), ("current", current)):
        rg = modules["redteam_gate"]
        with monkeypatch.context() as patch:
            patch.setitem(sys.modules, "redteam_gate", rg)
            deadlines = _observe_deadlines(rg, patch)
            _write_policy(offline_env, {"redteam": {
                "model_id": "qwen3.8-max", "effort": "low",
                "timeout_s": 7, "max_rounds": 1,
            }})
            gate = modules["task_workers"].default_redteam(source="company_off_compat")
            assert isinstance(gate, rg.RedteamGate)
            calls, records = [], []

            def transport(**kwargs):
                calls.append(kwargs)
                return json.dumps({"verdict": "fail", "severity": "high",
                                   "findings": [], "reason": "offline judgement"})

            gate.reviewer, gate.recorder = transport, records.append
            arm_observations = []
            for model, effort, timeout, rounds in (
                ("qwen3.8-max", "low", 20.0, 2),
                ("glm-5.3", "high", 100.0, 3),
            ):
                # Reuse the SAME gate: rewriting a file must hot-reload only
                # non-identity/non-budget knobs on HEAD; routing/budget are pinned.
                _write_policy(offline_env, {"redteam": {
                    "model_id": model, "provider": "dashscope", "effort": effort,
                    "fallback": [{"model": "qwen3.8-max", "provider": "dashscope"}],
                    "timeout_s": timeout, "total_timeout_s": 60, "max_rounds": rounds,
                }})
                before = len(calls)
                result = gate.check(task_brief="Review result", artifact="Four.",
                                    executor_model="gpt-6.1-sol")
                assert result["report"]["verdict"] == "fail"
                assert result["blocked"] is False
                assert len(calls) == before + 1, "A normal fail must not fallback"
                steps = []

                def run_step(round_no, findings):
                    steps.append(round_no)
                    return "Four."

                loop_result = gate.loop(run_step, executor_model="gpt-6.1-sol")
                assert loop_result["status"] == "exhausted"
                assert loop_result["rounds"] == loop_result["max_rounds"] == rounds
                assert steps == list(range(1, rounds + 1))
                assert len(calls) == before + 1 + rounds
                expected_identity = ((model, "dashscope", effort) if label == "baseline"
                                     else (pin.MODEL, pin.PROVIDER, "high"))
                for call in calls[before:]:
                    assert (call["model"], call["provider"], call["effort"]) == expected_identity
                for report in records[before:]:
                    assert report["verdict"] == "fail"
                    assert report["attempts"] == []
                    assert report["mode"] == "shadow"
                    # loop's final exhaustion summary predates per-check identity;
                    # assert complete check receipts rather than inventing fields.
                    if "executor_models" in report:
                        assert report["executor_models"] == ["gpt-6.1-sol"]
                        assert report["total_budget_s"] == (
                            60.0 if label == "baseline" else pin.TOTAL_TIMEOUT_S)
                assert result["report"]["executor_models"] == ["gpt-6.1-sol"]
                assert result["report"]["total_budget_s"] == (60.0 if label == "baseline" else pin.TOTAL_TIMEOUT_S)
                expected_timeout = (min(timeout, 60.0) if label == "baseline"
                                    else pin.CANDIDATE_TIMEOUT_S)
                # 钉死的是 total=420 / primary=240；策略文件热加载也压不动它。
                assert deadlines[before:] == [expected_timeout] * (1 + rounds)
                arm_observations.append((loop_result["rounds"],
                                         result["report"]["total_budget_s"],
                                         result["report"]["executor_models"],
                                         result["report"]["mode"]))
            assert len(records) == len(calls) == len(deadlines)
            observations.append(arm_observations)
    assert [(rounds, executors, mode) for rounds, _, executors, mode in observations[0]] == [
        (rounds, executors, mode) for rounds, _, executors, mode in observations[1]
    ]


@pytest.mark.parametrize("plan_enabled", [False, True])
@pytest.mark.parametrize("backoff_seconds", [0.0, 480.0])
def test_company_off_real_daemon_cadence_matches_9216b649(
    consumers, offline_env, monkeypatch, plan_enabled, backoff_seconds,
):
    current, frozen = consumers
    monkeypatch.setenv("JARVIS_THINK_PLAN", "on" if plan_enabled else "off")
    observed = []
    # acceptance=True 的生产约定：数据根必须是 <BASE>/t/acceptance-*，且 <BASE>/t 私有。
    # 这个用例之前直接在 tmp 下建 data/，于是 validate_root 抛
    # "Acceptance BASE requires an existing t directory"（4 个参数化组合全红）。
    acc_base = offline_env / "acc"
    acc_t = acc_base / "t"
    acc_t.mkdir(parents=True, exist_ok=True)
    acc_t.chmod(0o700)
    monkeypatch.setenv("JARVIS_ACCEPTANCE_BASE", str(acc_base))
    for label, modules in (("baseline", frozen), ("current", current)):
        root = acc_t / f"acceptance-{label}"
        root.mkdir(mode=0o700, exist_ok=True)
        # Feed each arm its own real default policy: a change to the think
        # defaults cannot hide behind both arms receiving the same fixture.
        policy = modules["company_policy"].default_policy(memory_bytes=8 * 1024**3)
        _write_policy(root, policy)
        with monkeypatch.context() as patch:
            patch.setenv("JARVIS_DATA_ROOT", str(root))
            patch.setitem(sys.modules, "jarvis_daemon", modules["jarvis_daemon"])
            # Both Wiring versions re-enter a product-only launcher after validating
            # acceptance. Adapt root materialisation only; keep validation real.
            launcher=modules["daemon_wiring"].launcher
            real_validate=launcher.chat.home.validate_root
            def validate_acceptance(path,**kwargs):
                if Path(path)==root:kwargs["validation_mode"]="acceptance"
                return real_validate(path,**kwargs)
            patch.setattr(launcher.chat.home,"validate_root",validate_acceptance)
            import inner_loop
            patch.setattr(inner_loop.product_home,"validate_root",validate_acceptance)
            def prepare_acceptance(path):
                home=launcher.chat.home
                path=home.validate_root(path,validation_mode="acceptance")
                home.make_private(path)
                for name in home.NAMES:home.make_private(path/name)
                return home.validate_root(path,validation_mode="acceptance")
            patch.setattr(launcher,"prepare_root",prepare_acceptance)
            wiring = modules["daemon_wiring"].Wiring.create(
                root, fixture=True, acceptance=True, clock=lambda: NOW,
            )
            try:
                assert wiring.think_plan_enabled is plan_enabled
                if backoff_seconds:
                    # Use the actual persistent backoff input, never replace
                    # budget_status or thought_delay with a fake function.
                    with wiring.connect() as db:
                        db.execute(
                            "INSERT OR REPLACE INTO model_failure_backoff "
                            "(singleton,failures,next_at) VALUES(1,1,?)",
                            (NOW + backoff_seconds,),
                        )
                daemon = modules["jarvis_daemon"].Daemon(
                    wiring, clock=lambda: NOW, wall_clock=lambda: NOW,
                )
                assert daemon._schedule() is None
                active = daemon._thought_delay(True)
                idle = daemon._thought_delay(False)
                status = wiring.budget_status()
                assert status["interval_seconds"] == 15.0
                assert status["wait_seconds"] == backoff_seconds
                observed.append((active, idle, policy["think"]))
                if not plan_enabled:
                    assert active == max(15.0, backoff_seconds)
                    assert idle == max(300.0, backoff_seconds)
                else:
                    assert wiring.think_plan_policy.min_interval_s == 900.0
                    assert wiring.think_plan_policy.max_interval_s == 3600.0
                    assert active == max(15.0, backoff_seconds)
                    assert 900.0 <= idle <= 3600.0
            finally:
                wiring.close_integrations()
    assert observed[1] == observed[0]


def test_redteam_off_is_independent_and_does_not_construct_a_gate(
    consumers, offline_env, monkeypatch,
):
    current, frozen = consumers
    monkeypatch.setenv("JARVIS_REDTEAM_MODE", "off")
    for modules in (frozen, current):
        with monkeypatch.context() as patch:
            patch.setitem(sys.modules, "redteam_gate", modules["redteam_gate"])
            assert modules["task_workers"].default_redteam() is None
            assert modules["redteam_gate"].RedteamGate.from_env(dict(os.environ)) is None
    assert not (offline_env / "company/policy.json").exists()
    assert not (offline_env / "reviews.jsonl").exists()
