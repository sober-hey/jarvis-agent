"""Offline prompt/execution regression; availability is memory-only."""

import json
import pytest
import ceo
import company_ledger as cl
import company_model_selection as selection
import redteam_pin
import company_runner as runner


@pytest.fixture
def routes(monkeypatch):
    monkeypatch.setattr(selection, "candidates", lambda root=None: [])
    monkeypatch.setattr(ceo, "cli_line_available", lambda provider, root=None: True, raising=False)
    policy = cl.default_policy()
    policy["models"]["allow"] = ["wb:worker", "codex:future-model", "future-model"]
    policy["providers"]["allow"] = ["workbuddy", "openai-codex"]
    return policy


def test_prompt_exposes_only_approved_available_cli_and_no_paths(routes, monkeypatch, tmp_path):
    text = ceo.build_messages("review", policy=routes, root=tmp_path)[0]["content"]
    for value in (
        "wb:worker",
        "codex:future-model",
        "future-model",
        "external_cli",
        "code",
        "tools",
    ):
        assert value in text
    assert "wb:unapproved" not in text
    for value in ("key_file", "api_key", "/etc/", "/opt/"):
        assert value not in text
    monkeypatch.setattr(ceo, "cli_line_available", lambda provider, root=None: False)
    text = ceo.build_messages("review", policy=routes, root=tmp_path)[0]["content"]
    assert "wb:worker" not in text
    assert "codex:future-model" not in text


def test_fake_ceo_can_select_visible_wb_for_executor(routes, tmp_path):
    def model(messages):
        assert "wb:worker" in messages[0]["content"]
        return ceo.RelayedText(
            json.dumps(
                {
                    "why_not_self": "needs tools",
                    "steps": [
                        {
                            "role": "worker",
                            "goal": "review",
                            "model_id": "wb:worker",
                            "provider": "workbuddy",
                            "effort": "medium",
                            "parallel_group": 0,
                            "moa": False,
                            "needs_redteam": True,
                        }
                    ],
                    "redteam": {
                        "model_id": redteam_pin.MODEL,
                        "provider": redteam_pin.PROVIDER,
                        "effort": redteam_pin.EFFORT,
                    },
                }
            ),
            relay_line=ceo.RELAY_LINE_DIRECT,
        )

    plan = ceo.plan("review", completer=model, policy=routes, root=tmp_path)
    assert ceo.validate_plan(plan, routes, root=tmp_path) == []
    executor = type("Executor", (), {"root": tmp_path, "policy": routes})()
    assert runner.CompanyService.step_violation(executor, plan["steps"][0]) == ""


def test_codex_alias_uses_policy_annotation_not_literal_model(routes):
    available = ceo.execution_routes(routes, [])
    assert ("future-model", "openai-codex") in available
    assert ("codex:future-model", "openai-codex") in available
    routes["models"]["allow"] = ["gpt-6-astra"]
    assert ("gpt-6-astra", "openai-codex") not in ceo.execution_routes(routes, [])
