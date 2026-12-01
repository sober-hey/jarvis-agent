"""RWL2 regressions: fake runner, temporary credentials, no model requests."""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import task_workers as tw
from test_task_workers import env, _engine, Allowed


def _lane_sandbox_ready() -> bool:
    """lane 起进程前必须能进沙箱（Linux bwrap / macOS Seatbelt）。本机没有就跳过整档。"""
    try:
        import delegation_lane as lane

        return bool(lane.sandbox_available())
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(
    not _lane_sandbox_ready(),
    reason="本机没有可用沙箱（linux bwrap / macOS Seatbelt），lane 起不来",
)


@pytest.mark.parametrize("lanes", [1, 2])
@pytest.mark.parametrize("credential_state", ["available", "missing", "conflict"])
def test_worker_capability_credentials(env, monkeypatch, lanes, credential_state):
    import model_roster
    import product_config
    import sandbox_backend
    import delegation_lane as lane

    root, ledger = env
    ex, _, _, _ = _engine(env)
    ex.settings = replace(ex.settings, mode="on", worker_lanes=lanes, max_parallel=lanes)
    monkeypatch.setattr(sandbox_backend, "available", lambda: True)
    monkeypatch.setattr(
        tw,
        "worker_lane_plan",
        lambda *a: (lanes, {"lanes": lanes, "purpose_types": ["task"] * lanes}),
    )
    primary_file = root / "primary.key"
    primary_file.write_text("PRIMARY-SENTINEL")
    aux_file = root / "aux.key"
    aux_file.write_text("AUX-SENTINEL")
    media_file = root / "media.key"
    media_file.write_text("MEDIA-SENTINEL")
    base = "https://example.invalid/v1"
    primary = SimpleNamespace(key_file=str(primary_file), base_url=base, relay="deepseek")
    auxiliary = SimpleNamespace(
        key_file=str(aux_file), base_url=base, relay="openai", capabilities=("vision",)
    )
    provider = "jarvis-deepseek"
    aux_provider = "jarvis-openai"
    # Existing provider allowlist determines env names; no model id is special.
    aux_provider = next(
        p for p in tw.WORKER_PROVIDER_KEYS if p not in (provider, "jarvis-dashscope")
    )
    aux_key_name = tw.WORKER_PROVIDER_KEYS[aux_provider]
    monkeypatch.setattr(
        tw, "worker_lane_model", lambda *a, **kw: ("selected-main", provider, primary)
    )
    aux_cfg = {
        "vision": {
            "model": "selected-vision",
            "provider": aux_provider,
            "key_env": aux_key_name,
            "base_url": base,
        }
    }
    monkeypatch.setattr(product_config, "engine_auxiliary", lambda **kw: aux_cfg)
    monkeypatch.setattr(product_config, "engine_aux_key_env", lambda *a, **kw: {})
    monkeypatch.setattr(
        product_config,
        "worker_model_route",
        lambda *a, **kw: ("selected-vision", aux_provider, auxiliary),
    )
    monkeypatch.setattr(model_roster, "key_file_problem", lambda *a: "")
    media_route = SimpleNamespace(
        key_file=str(media_file),
        base_url=base,
        relay="dashscope",
        disabled=False,
        capabilities=("image", "video"),
    )
    monkeypatch.setattr(
        model_roster,
        "load_existing",
        lambda *a: SimpleNamespace(
            models={"selected-media": media_route},
            relays={
                "deepseek": SimpleNamespace(disabled=False),
                "dashscope": SimpleNamespace(disabled=False),
            },
        ),
    )
    monkeypatch.setattr(product_config, "media_mode_on", lambda *_args, **_kwargs: True)
    monkeypatch.setenv(product_config.MEDIA_KEY_FILE_ENV, str(media_file))
    reads = []

    def read_key(path, endpoint):
        reads.append((path, endpoint))
        if credential_state == "missing" and path in (str(aux_file), str(media_file)):
            raise OSError("synthetic unavailable")
        return Path(path).read_text()

    monkeypatch.setattr(model_roster, "read_key_file", read_key)
    monkeypatch.setattr(product_config, "media_plugin_dirs", lambda: ())

    def media_keys():
        return (
            {}
            if credential_state == "missing"
            else {"JARVIS_DASHSCOPE_KEY": media_file.read_text()}
        )

    monkeypatch.setattr(product_config, "media_key_env", media_keys)
    if credential_state == "conflict":
        aux_provider = provider
        auxiliary.relay = "deepseek"
        aux_cfg["vision"].update(provider=provider, key_env=tw.WORKER_PROVIDER_KEYS[provider])
    seen = []

    def runner(**kwargs):
        job = kwargs["job_dir"]
        payload = json.loads((job / "task.json").read_text())
        cfg = (
            __import__("chat_launcher")
            ._render_config_module()
            ._load_yaml((job / "hermes-home/config.yaml").read_text())
        )
        seen.append((kwargs["env"], payload, cfg))
        (job / "result.md").write_text("finished")
        (job / "usage.json").write_text(json.dumps({"estimated_cost_usd": 0.01, "api_calls": 1}))
        return lane.ChildResult(0)

    ex.runner = runner
    tid = tw.submit(ledger, "credential-regression", "image and video task")
    job = root / "credential-job"
    job.mkdir()
    ex(ledger.get(tid), "brief", job, Allowed())
    assert len(seen) == lanes
    assert (str(primary_file), base) in reads
    assert (str(aux_file), base) in reads
    for child_env, payload, cfg in seen:
        assert child_env[tw.WORKER_PROVIDER_KEYS[provider]] == "PRIMARY-SENTINEL"
        tools = payload["toolsets"].split(",")
        if credential_state == "available":
            assert child_env[aux_key_name] == "AUX-SENTINEL"
            assert child_env["JARVIS_DASHSCOPE_KEY"] == "MEDIA-SENTINEL"
            assert "vision" in tools and "image_gen" in tools and "video_gen" in tools
            assert cfg["auxiliary"]["vision"]["model"] == "selected-vision"
        else:
            assert "vision" not in tools
            assert "vision" not in cfg["auxiliary"]
            assert any(x["capability"] == "vision" for x in payload["disabled_capabilities"])
        if credential_state == "missing":
            assert "image_gen" not in tools and "video_gen" not in tools
            assert "JARVIS_DASHSCOPE_KEY" not in child_env
        persisted = json.dumps(payload) + json.dumps(cfg)
        assert all(
            s not in persisted for s in ("PRIMARY-SENTINEL", "AUX-SENTINEL", "MEDIA-SENTINEL")
        )


@pytest.mark.parametrize("raises", [True, False])
def test_multi_lane_missing_usage_reports_unknown_without_blocking(env, monkeypatch, raises):
    import delegation_lane as lane
    import sandbox_backend

    root, ledger = env
    ex, _, _, _ = _engine(env)
    ex.settings = replace(
        ex.settings,
        mode="on",
        worker_lanes=2,
        max_parallel=2,
        per_task_cost_usd=0.4,
        max_iterations=8,
    )
    (root / "company").mkdir()
    (root / "company" / "policy.json").write_text(json.dumps({"roles": {"worker": {"lanes": 2}}}))
    monkeypatch.setattr(sandbox_backend, "available", lambda: True)

    def runner(**kwargs):
        if raises:
            raise RuntimeError("synthetic runner failure")
        (kwargs["job_dir"] / "result.md").write_text("valid output, usage unavailable")
        return lane.ChildResult(0)

    ex.runner = runner
    tid = tw.submit(ledger, "missing-multi-usage", "research task")
    job = root / "missing-multi-job"
    job.mkdir()
    result = ex(ledger.get(tid), "brief", job, Allowed())
    receipts = [
        json.loads(p.read_text())
        for p in (root / "missing-multi-job.receipts").glob("worker-usage-*.json")
    ]
    assert len(receipts) == 2
    assert all(r["estimated_cost_usd"] is None for r in receipts)
    assert all(r["api_calls"] is None for r in receipts)
    assert all(r["cost_unknown"] and r["api_calls_unknown"] for r in receipts)
    assert all(r["status"] == ("failed" if raises else "done") for r in receipts)
    assert result["cost_usd"] is None
    assert result["api_calls"] is None
    assert result["cost_unknown"] is True
    assert result["api_calls_unknown"] is True
    assert result["worker_lanes_complete"] is (not raises)
    summary = json.loads((job / "worker-lanes.json").read_text())
    assert bool(summary["failures"]) is raises
    if raises:
        assert result["text"] == ""


def test_missing_auxiliary_route_disables_vision(tmp_path, monkeypatch):
    import product_config

    monkeypatch.setattr(product_config, "engine_aux_active_slots", lambda *a, **kw: ())
    cfg = {"auxiliary": {}}
    keys, tools, disabled = tw._worker_capabilities(cfg, ["web", "vision"], {}, root=tmp_path)
    assert tools == ["web"]
    assert disabled == [{"capability": "vision", "reason": "route_unavailable"}]
    assert keys == {}


def test_preflight_exception_has_unknown_receipt(env, monkeypatch):
    import sandbox_backend
    import chat_launcher

    root, ledger = env
    ex, _, _, calls = _engine(env)
    monkeypatch.setattr(sandbox_backend, "available", lambda: False)
    ex.settings = replace(ex.settings, mode="on")
    tid = tw.submit(ledger, "preflight-failure", "research task")
    job = root / "preflight-job"
    job.mkdir()
    with pytest.raises(chat_launcher.NotDispatched):
        ex(ledger.get(tid), "brief", job, Allowed())
    assert calls == []
    receipt = json.loads(
        next((root / "preflight-job.receipts").glob("worker-usage-*.json")).read_text()
    )
    assert receipt["status"] == "preflight_failed"
    assert receipt["estimated_cost_usd"] == 0.0
    assert receipt["cost_unknown"] is False
    assert receipt["api_calls"] == 0 and receipt["api_calls_unknown"] is False


def test_worker_cost_pause_does_not_reduce_lanes_or_tools(env, monkeypatch):
    import cost_ledger
    import sandbox_backend

    root, ledger = env
    ex, _, _, calls = _engine(env)
    ex.settings = replace(
        ex.settings, mode="on", worker_lanes=2, max_parallel=2, per_task_cost_usd=0
    )
    (root / "company").mkdir()
    (root / "company" / "policy.json").write_text(json.dumps({"roles": {"worker": {"lanes": 2}}}))
    monkeypatch.setattr(sandbox_backend, "available", lambda: True)
    ledger_day = cost_ledger.DayLedger(day="2026-11-02", total_cny=999)
    denied = cost_ledger.decide(ledger_day, mode="on", cap_cny=1)
    assert denied.allows("delegation") is False
    tid = tw.submit(ledger, "cost-pause-worker", "research task")
    job = root / "pause-job"
    job.mkdir()
    result = ex(ledger.get(tid), "brief", job, denied)
    assert len(calls) == 2
    assert result["worker_lanes_complete"] is True
    assert result["cost_usd"] is None
    assert result["cost_unknown"] is True
    assert result["api_calls"] is None
    assert result["api_calls_unknown"] is True
    effective = tw.worker_decision(denied)
    assert effective.allows("image") and effective.allows("video")
    assert effective.allows("delegation")
    assert "delegation" in tw.step_toolsets({}, effective)
    # Helpers do not recursively delegate, regardless of monetary policy.
    assert all(
        "web" in json.loads((c["job_dir"] / "task.json").read_text())["toolsets"] for c in calls
    )
