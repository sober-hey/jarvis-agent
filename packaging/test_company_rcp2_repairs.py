"""rcp2: external executors are not HTTP roster entries; acceptance is bound."""

from types import SimpleNamespace
import json
import pytest
import ceo
import redteam_pin
import company_ledger as cl
import company_runner
import company_policy


@pytest.fixture(autouse=True)
def offline_workbuddy_binary(tmp_path, monkeypatch):
    import wb_pool

    binary = tmp_path / "offline-workbuddy"
    binary.write_text("#!/bin/sh\nexit 99\n")
    binary.chmod(0o700)
    monkeypatch.setattr(wb_pool, "DEFAULT_BIN", str(binary))


@pytest.mark.parametrize(
    "model,provider",
    [
        ("wb:deepseek-v4.1-flash", "workbuddy"),
        ("wb:space-bunny", "workbuddy"),
        ("codex:gpt-6-astra", "openai-codex"),
        ("gpt-6-astra", "openai-codex"),
    ],
)
def test_external_cli_routes_without_mock_roster(tmp_path, monkeypatch, model, provider):
    if provider == "openai-codex":
        import codex_line

        # Discover a local fake binary and read real readiness/quota state. An
        # approved model alone is not an available executor; never launch a CLI.
        binary = tmp_path / "offline-codex"
        binary.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
        binary.chmod(0o700)
        monkeypatch.setenv("JARVIS_CODEX_BIN", str(binary))
        assert codex_line.codex_bin() == str(binary)
        assert not ceo.cli_line_available(provider, root=tmp_path)
        codex_line.state_path(tmp_path).write_text(
            json.dumps({"state": "available"}), encoding="utf-8"
        )
        assert ceo.cli_line_available(provider, root=tmp_path)
    policy = cl.default_policy()
    step = {
        "role": "worker",
        "goal": "offline review",
        "model_id": model,
        "provider": provider,
        "effort": "medium",
        "parallel_group": 0,
        "moa": False,
        "needs_redteam": True,
    }
    plan = {
        "why_not_self": "delegate",
        "steps": [step],
        "redteam": {
            "model_id": redteam_pin.MODEL,
            "provider": redteam_pin.PROVIDER,
            "effort": redteam_pin.EFFORT,
        },
    }
    assert ceo.validate_plan(plan, policy, root=tmp_path) == []
    executor = SimpleNamespace(root=tmp_path, policy=policy)
    assert company_runner.CompanyService.step_violation(executor, step) == ""


def test_external_cli_still_obeys_frozen_policy_allowlist():
    policy = cl.default_policy()
    policy["models"]["allow"] = ["wb:space-bunny"]
    routes = ceo.execution_routes(policy, [])
    assert ("wb:space-bunny", "workbuddy") in routes
    assert ("wb:invented", "workbuddy") not in routes
    assert ("wb:space-bunny", "openai-codex") not in routes


def test_unassigned_ceo_is_not_whole_roster(monkeypatch):
    import company_model_selection as selection

    monkeypatch.setattr(
        selection, "candidates", lambda root=None: [{"id": "worker", "line": "direct"}]
    )
    assert ceo.ceo_models(cl.default_policy()) == set()
