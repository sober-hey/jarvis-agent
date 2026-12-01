"""K1 review assignment regressions; temp registry/keys and fake model only."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

SRC = str(Path(__file__).resolve().parent.parent / "src")
if sys.path[:1] != [SRC]:
    sys.path.insert(0, SRC)
if "jarvis" in sys.modules and not hasattr(sys.modules["jarvis"], "__path__"):
    sys.modules.pop("jarvis", None)

from jarvis import k1_self_review as review
import sys as _sys
import pathlib as _pathlib
_src = str(_pathlib.Path(__file__).resolve().parents[1] / "src")
while _src in _sys.path:
    _sys.path.remove(_src)
_sys.path.insert(0, _src)
_j = _sys.modules.get("jarvis")
if _j is not None and not hasattr(_j, "__path__"):
    del _sys.modules["jarvis"]

from jarvis.k0.tasks import TaskRunner
from jarvis.k1_approval_outbox import gate_from_env
from model_registry import ModelRegistry


@pytest.fixture(autouse=True)
def _manifest_test_trust(monkeypatch) -> None:
    monkeypatch.setattr(review, "MODEL_VENDORS_PATH", Path(__file__).resolve().parents[1] / "deploy" / "model_vendors.json")
    monkeypatch.setattr(review, "MODEL_VENDORS_TRUST_ROOT", Path(__file__).resolve().parents[1])
    monkeypatch.setattr(review, "MODEL_VENDORS_OWNER_UID", os.getuid())


def test_no_review_assignment_defers_with_code(tmp_path: Path, caplog) -> None:
    ModelRegistry(tmp_path)
    gate = gate_from_env({
        "JARVIS_K1_MODE": "on", "JARVIS_DATA_ROOT": str(tmp_path),
        "JARVIS_THINKING_MODEL": "deepseek-thinking-fixture",
        "JARVIS_TASK_ENGINE_CONFIG": str(tmp_path / "missing.yaml"),
    })
    assert gate is not None
    view = TaskRunner(tmp_path / "k0", approval_gate=gate).submit({
        "job_id": "k0t-no-review-assignment", "kind": "sandbox.exec", "params": {"argv": ["pwd"]},
    })
    assert view["state"] == "deferred"
    assert view.get("error_code") == "no_review_model_assigned"
    assert "no_review_model_assigned" in caplog.text


def registry_fixture(tmp_path: Path, monkeypatch):
    import model_roster

    monkeypatch.setattr(model_roster, "KEY_DIRS", (tmp_path,))
    monkeypatch.setattr(model_roster, "KEY_FILE_HOSTS", {"*.key": "review.invalid"})
    registry = ModelRegistry(tmp_path)
    routes = {}
    for index, model_id in enumerate(("deepseek-thinking-fixture", "qwen-review-a", "glm-review-b")):
        key_path = tmp_path / (model_id + ".key")
        key_path.write_text("fixture-key-" + model_id, encoding="utf-8")
        key_path.chmod(0o600)
        registry.upsert(
            model_id, provider="test", name="Display " + model_id,
            task_types=["review"], quality_score=1.0 - index * 0.1,
            has_key=1, key_path=str(key_path),
        )
        routes[model_id] = {
            "base_url": "https://review.invalid/v1", "model": model_id,
            "api_mode": "chat_completions", "headers": {},
        }
    monkeypatch.setattr(model_roster, "model_route", lambda root, model_id: routes.get(model_id))
    monkeypatch.setattr(
        model_roster, "read_key_file",
        lambda path, _url: Path(path).read_text(encoding="utf-8"),
    )
    env = {"JARVIS_DATA_ROOT": str(tmp_path), "JARVIS_THINKING_MODEL": "deepseek-thinking-fixture"}
    return registry, routes, env


def test_registry_review_excludes_thinking_model(tmp_path: Path, monkeypatch) -> None:
    _registry, _routes, env = registry_fixture(tmp_path, monkeypatch)
    client = review.reviewer_from_env(env)
    assert client is not None
    assert client.candidates() == ("qwen-review-a", "glm-review-b")


def test_explicit_override_precedes_registry_ranking(tmp_path: Path, monkeypatch) -> None:
    _registry, _routes, env = registry_fixture(tmp_path, monkeypatch)
    env["JARVIS_K1_REVIEW_MODELS"] = "glm-review-b,qwen-review-a"
    client = review.reviewer_from_env(env)
    assert client is not None
    assert client.candidates() == ("glm-review-b", "qwen-review-a")


def test_unreadable_registry_key_is_skipped(tmp_path: Path, monkeypatch) -> None:
    registry, _routes, env = registry_fixture(tmp_path, monkeypatch)
    registry.upsert("qwen-review-a", key_path=str(tmp_path / "missing.key"))
    client = review.reviewer_from_env(env)
    assert client is not None
    assert client.candidates() == ("glm-review-b",)


def test_unknown_thinking_model_has_no_candidate(tmp_path: Path, monkeypatch) -> None:
    _registry, _routes, env = registry_fixture(tmp_path, monkeypatch)
    env.pop("JARVIS_THINKING_MODEL")
    env["JARVIS_TASK_ENGINE_CONFIG"] = str(tmp_path / "missing.yaml")
    assert review.reviewer_from_env(env) is None


def test_thinking_model_from_existing_engine_config(tmp_path: Path, monkeypatch) -> None:
    _registry, _routes, env = registry_fixture(tmp_path, monkeypatch)
    env.pop("JARVIS_THINKING_MODEL")
    config = tmp_path / "engine.yaml"
    config.write_text("model:\n  default: deepseek-thinking-fixture\n  provider: custom\n", encoding="utf-8")
    env["JARVIS_TASK_ENGINE_CONFIG"] = str(config)
    client = review.reviewer_from_env(env)
    assert client is not None
    assert client.candidates() == ("qwen-review-a", "glm-review-b")


def test_stale_thinking_model_mismatch_fails_closed(tmp_path: Path, monkeypatch) -> None:
    _registry, _routes, env = registry_fixture(tmp_path, monkeypatch)
    env["JARVIS_THOUGHT_CONFIG"] = str(tmp_path / "thought.json")
    env["JARVIS_THINKING_MODEL"] = "stale-shared-model"
    monkeypatch.setattr(
        "product_config.read_thought_config",
        lambda _path: ({"model": "deepseek-thinking-fixture", "provider": "test"}, tmp_path / "thought.key"),
    )

    from jarvis.k0.tasks.runner import _thinking_model_from

    assert _thinking_model_from(env) == ""
    assert review.reviewer_from_env(env) is None


def test_unreadable_thought_config_fails_closed(tmp_path: Path, monkeypatch) -> None:
    _registry, _routes, env = registry_fixture(tmp_path, monkeypatch)
    env["JARVIS_THOUGHT_CONFIG"] = str(tmp_path / "missing-thought.json")

    from jarvis.k0.tasks.runner import _thinking_model_from

    assert _thinking_model_from(env) == ""
    assert review.reviewer_from_env(env) is None


def _policy_fixture(tmp_path: Path, monkeypatch, *, redteam: str, fallback: str | None = None):
    """登记表只有出厂种子（无 review）；复核模型来自 CEO 策略 roles.redteam。"""
    import model_roster
    import company_policy

    monkeypatch.setattr(model_roster, "KEY_DIRS", (tmp_path,))
    registry = ModelRegistry(tmp_path)
    registry.upsert("seed-flash", provider="test", name="seed", task_types=["general"], has_key=1)
    routes = {}
    for model_id in ("deepseek-thinking-fixture", "qwen-review-a", "glm-review-b"):
        key_path = tmp_path / (model_id + ".key")
        key_path.write_text("fixture-key-" + model_id, encoding="utf-8")
        key_path.chmod(0o600)
        routes[model_id] = {
            "base_url": "https://review.invalid/v1", "model": model_id,
            "api_mode": "chat_completions", "headers": {}, "key_file": str(key_path),
        }

    class _Roster:
        models = {name: object() for name in routes}

    monkeypatch.setattr(model_roster, "model_route", lambda root, model_id: routes.get(model_id))
    monkeypatch.setattr(model_roster, "model_routes",
                        lambda root, model_id: [routes[model_id]] if model_id in routes else [])
    monkeypatch.setattr(model_roster, "load_existing", lambda root: _Roster())
    monkeypatch.setattr(model_roster, "read_key_file", lambda path, _url: Path(path).read_text(encoding="utf-8"))

    class _Policy:
        data = {"roles": {"redteam": {"model_id": redteam, "fallback_model_id": fallback}}}

    monkeypatch.setattr(company_policy, "load", lambda root, **_kw: _Policy())
    return {"JARVIS_DATA_ROOT": str(tmp_path), "JARVIS_THINKING_MODEL": "deepseek-thinking-fixture"}


def test_ceo_policy_redteam_role_supplies_reviewer_when_registry_has_none(tmp_path, monkeypatch) -> None:
    env = _policy_fixture(tmp_path, monkeypatch, redteam="qwen-review-a", fallback="glm-review-b")
    client = review.reviewer_from_env(env)
    assert client is not None
    assert client.candidates() == ("qwen-review-a", "glm-review-b")


def test_ceo_policy_reviewer_still_excludes_the_thinking_model(tmp_path, monkeypatch) -> None:
    # CEO 把复核派给与提出者相同的模型时，独立性规则照样把它剔掉（fail closed）。
    env = _policy_fixture(tmp_path, monkeypatch, redteam="deepseek-thinking-fixture")
    assert review.reviewer_from_env(env) is None


def test_ceo_policy_reviewer_without_route_key_fails_closed(tmp_path, monkeypatch) -> None:
    env = _policy_fixture(tmp_path, monkeypatch, redteam="not-in-roster")
    assert review.reviewer_from_env(env) is None


def test_registry_review_rows_take_precedence_over_policy(tmp_path, monkeypatch) -> None:
    _registry, _routes, env = registry_fixture(tmp_path, monkeypatch)
    import company_policy

    class _Policy:
        data = {"roles": {"redteam": {"model_id": "should-not-be-used"}}}

    monkeypatch.setattr(company_policy, "load", lambda root, **_kw: _Policy())
    client = review.reviewer_from_env(env)
    assert client is not None and "should-not-be-used" not in client.candidates()
