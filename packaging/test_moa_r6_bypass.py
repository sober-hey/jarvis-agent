"""rmoa6: child engines never run preset MoA; no real model or subprocess calls."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import chat_launcher
import delegation_lane as lane
import sandbox_backend
import product_config
import task_workers as tw


@pytest.fixture
def child(tmp_path, monkeypatch):
    template = tmp_path / "template"
    template.mkdir()
    config = template / "config.yaml"
    config.write_text(
        json.dumps(
            {
                "model": {"default": "template-worker", "provider": "template-provider"},
                "moa": {"default_preset": "jarvis", "presets": {"jarvis": {"test": True}}},
            }
        )
    )
    monkeypatch.setenv("JARVIS_TASK_ENGINE_CONFIG", str(config))
    monkeypatch.setattr(sandbox_backend, "available", lambda: True)
    monkeypatch.setattr(lane, "load_key_env", lambda _settings: {})
    monkeypatch.setattr(product_config, "media_key_env", lambda: {})
    monkeypatch.setattr(product_config, "media_plugin_dirs", lambda: ())
    monkeypatch.setattr(
        product_config,
        "step_engine_route",
        lambda provider, model, root=None: (model, provider, None),
    )
    monkeypatch.setattr(lane, "build_child_env", lambda *_args: {})
    monkeypatch.setattr(lane, "build_bwrap_argv", lambda *_args: ["fake-child"])
    settings = lane.Settings(
        engine_home=template,
        engine_root=tmp_path / "engine",
        key_files={},
        model="settings-worker",
        provider="settings-provider",
        reasoning="medium",
    )
    calls = []

    def runner(**kwargs):
        calls.append(kwargs)
        (kwargs["job_dir"] / "result.md").write_text("single-model result")
        return lane.ChildResult(0)

    executor = tw.EngineExecutor(settings, runner)
    job = tmp_path / "job"
    job.mkdir()
    decision = SimpleNamespace(allows=lambda *_args: True)

    def invoke(brief="ordinary task", step=None):
        metadata = {} if step is None else {"company_step": step}
        task = SimpleNamespace(
            task_id="rmoa6-child",
            title="child task",
            brief=brief,
            delivery_json=json.dumps(metadata),
            revision=1,
        )
        return executor(task, "prompt", job, decision)

    return SimpleNamespace(invoke=invoke, calls=calls, config=config, job=job, executor=executor)


@pytest.mark.parametrize("brief", ["ordinary task", "[moa] hard task", "provider=moa hard task"])
def test_non_company_brief_cannot_enable_preset(child, brief):
    result = child.invoke(brief)
    payload = json.loads((child.job / "task.json").read_text())
    assert (payload["provider"], payload["model"]) == ("template-provider", "template-worker")
    assert payload["reasoning"] == "medium"
    assert result["executor_model"] == "template-provider/template-worker"
    assert len(child.calls) == 1


@pytest.mark.parametrize("brief", ["ordinary task", "[moa] hard task", "provider=moa hard task"])
@pytest.mark.parametrize("moa", [False, True])
def test_company_legacy_flag_cannot_enable_preset(child, brief, moa):
    result = child.invoke(
        brief,
        {"model_id": "named-worker", "provider": "named-provider", "effort": "high", "moa": moa},
    )
    payload = json.loads((child.job / "task.json").read_text())
    assert (payload["provider"], payload["model"]) == ("named-provider", "named-worker")
    assert payload["reasoning"] == "high"
    assert result["executor_model"] == "named-provider/named-worker"
    assert len(child.calls) == 1


def test_child_config_has_no_preset_definitions(child):
    child.invoke("[moa] hard task")
    render = chat_launcher._render_config_module()
    staged = render._load_yaml((child.job / "hermes-home/config.yaml").read_text())
    assert "moa" not in staged


@pytest.mark.parametrize("source", ["step", "template", "settings"])
def test_explicit_moa_provider_is_not_dispatched(child, source):
    step = None
    if source == "step":
        step = {"model_id": "jarvis", "provider": "moa"}
    elif source == "template":
        child.config.write_text(json.dumps({"model": {"default": "jarvis", "provider": "moa"}}))
    else:
        child.config.write_text(json.dumps({}))
        child.executor.settings = lane.Settings(
            engine_home=child.config.parent, key_files={}, model="jarvis", provider="moa"
        )
    with pytest.raises(chat_launcher.NotDispatched, match="child_engine_preset_moa_disabled"):
        child.invoke(step=step)
    assert child.calls == []
    assert not (child.job / "task.json").exists()


@pytest.mark.parametrize("provider", ["named-provider", "openai-codex", "workbuddy"])
@pytest.mark.parametrize("spec", [{}, {"references": ["ref-a", "ref-b", "ref-c"]}])
def test_structured_moa_requires_ceo_orchestrator(child, monkeypatch, provider, spec):
    def forbidden(*_args, **_kwargs):
        pytest.fail("structured MoA reached a child executor or configuration loader")

    monkeypatch.setattr(tw, "run_codex_step", forbidden)
    monkeypatch.setattr(tw, "run_workbuddy_step", forbidden)
    monkeypatch.setattr(chat_launcher, "_render_config_module", forbidden)
    with pytest.raises(chat_launcher.NotDispatched, match="company_step_moa_needs_orchestrator"):
        child.invoke(
            "[moa] hard task", {"model_id": "named-worker", "provider": provider, "moa": spec}
        )
    assert child.calls == []
    assert not (child.job / "task.json").exists()
