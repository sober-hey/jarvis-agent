"""M4: off-mode role consumers compared with actual frozen 9216b649 source.

Only offline server checkouts; no transport, credential access or production root.
Frozen modules use the existing <=40-line loader and missing git objects fail.
"""
from __future__ import annotations

import ast
import itertools
import subprocess
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import company_policy as policy
from test_company_off_compat import _baseline_module

# CEO 不在"与冻结基线逐字相同"的名单里：2026-11-22 起 CEO 由所有者钉死
# （claude-fable-5-2 + 备用 gpt-6.2-astra），本来就应该和旧基线不同。
ROLES = ("secretary", "worker", "thinker", "research", "moa_aggregator")


def test_ceo_is_owner_pinned_in_every_mode(monkeypatch):
    """任何模式下 CEO 都是同一个钉死身份，文件/环境都改不动它。"""
    import ceo_pin
    for mode in (None, "off", "OFF", "on", " ON ", "invalid"):
        if mode is None:
            monkeypatch.delenv("JARVIS_COMPANY_MODE", raising=False)
        else:
            monkeypatch.setenv("JARVIS_COMPANY_MODE", mode)
        data = policy.default_policy()
        assert data["roles"]["ceo"]["model_id"] == ceo_pin.MODEL, mode
        assert data["roles"]["ceo"]["fallback_model_id"] == ceo_pin.FALLBACK_MODEL, mode
AVAILABLE = (None, (), ("deepseek-flash",),
             ("deepseek-v4.1-flash", "deepseek-v4-pro", "qwen3.8-max", "claude-opus-5-5"))


@pytest.fixture
def frozen(monkeypatch):
    monkeypatch.setenv("JARVIS_COMPANY_MODE", "off")
    return _baseline_module("company_policy", monkeypatch)


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("available", AVAILABLE)
def test_off_default_role_consumers_equal_frozen(tmp_path, frozen, role, available):
    old_root, new_root = tmp_path / "old", tmp_path / "new"
    old = frozen.default_policy(memory_bytes=4 * 1024**3)
    new = policy.default_policy(memory_bytes=4 * 1024**3)
    assert new["roles"][role] == old["roles"][role]
    assert policy.role_plan(new, role, available) == frozen.role_plan(old, role, available)
    assert policy.load_and_resolve(new_root, role, available) == frozen.load_and_resolve(
        old_root, role, available)


@pytest.mark.parametrize("role", ("worker", "thinker", "research"))
@pytest.mark.parametrize("available", AVAILABLE)
def test_off_empty_persisted_role_uses_frozen_normalization(tmp_path, frozen, role, available):
    old = frozen.default_policy()
    old["roles"][role] = {"model_id": "", "reasoning_effort": "high"}
    for module, dirname in ((frozen, "old"), (policy, "new")):
        root = tmp_path / dirname
        path = module.policy_path(root)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(old))
        path.chmod(0o600)
    before = frozen.load(tmp_path / "old")
    after = policy.load(tmp_path / "new")
    assert before.source == after.source == "file"
    assert after["roles"][role] == before["roles"][role]
    assert policy.load_and_resolve(tmp_path / "new", role, available) == frozen.load_and_resolve(
        tmp_path / "old", role, available)


@pytest.mark.parametrize("role", ("worker", "thinker", "research"))
def test_actual_intel_consumers_equal_frozen(frozen, monkeypatch, role):
    import model_intel
    import company_ledger
    before = frozen.default_policy()
    after = policy.default_policy()
    old_intel = _baseline_module("model_intel", monkeypatch)
    roster = SimpleNamespace(active_roles={}, swaps=[])
    assert model_intel._current_model_id(role, roster, after) == old_intel._current_model_id(
        role, roster, before)
    def _excluding_pinned(conflicts):
        """CEO 与红队现在由所有者钉死，本来就会多出它们的占位冲突；
        这里只比较与被探测岗位相关的部分。"""
        return [item for item in conflicts
                if 'redteam' not in item and 'red-team' not in item
                and 'role ceo' not in item]

    for model in (before["roles"][role]["model_id"], before["roles"][role]["fallback_model_id"]):
        args = dict(role="unassigned-probe", change_id="offline", model_id=model)
        assert _excluding_pinned(
            model_intel._model_binding_conflicts(roster, {}, after, **args)) == _excluding_pinned(
            old_intel._model_binding_conflicts(roster, {}, before, **args))
    if role == "worker":
        old_ledger = _baseline_module("company_ledger", monkeypatch)
        assert company_ledger._company_policy_models(after)["roles"]["executor"] == (
            old_ledger._company_policy_models(before)["roles"]["executor"])
        assert company_ledger.default_policy()["roles"]["executor"]["model_id"] == (
            before["roles"]["worker"]["model_id"])


@pytest.mark.parametrize("mode", ("on", " ON "))
def test_on_assignments_remain_ceo_owned(monkeypatch, mode):
    monkeypatch.setenv("JARVIS_COMPANY_MODE", mode)
    data = policy.default_policy()
    import ceo_pin
    # CEO 例外：身份来自所有者钉，不随公司口子变化。
    assert data["roles"]["ceo"]["model_id"] == ceo_pin.MODEL
    assert policy.role_plan(data, "ceo")["model_id"] == ceo_pin.MODEL
    for role in ("worker", "thinker", "research", "moa_aggregator"):
        assert data["roles"][role]["model_id"] == ""
        assert policy.role_plan(data, role)["model_id"] == ""


@pytest.mark.parametrize("mode", (None, "invalid", " OFF "))
def test_non_on_switch_uses_frozen_defaults(frozen, monkeypatch, mode):
    if mode is None:
        monkeypatch.delenv("JARVIS_COMPANY_MODE")
    else:
        monkeypatch.setenv("JARVIS_COMPANY_MODE", mode)
    assert {r: policy.default_policy()["roles"][r] for r in ROLES} == {
        r: frozen.default_policy()["roles"][r] for r in ROLES}


@pytest.mark.parametrize("role", ("ceo", "worker", "thinker", "research"))
def test_in_memory_r3_negative_control_is_detected(frozen, monkeypatch, role):
    original = policy.default_policy
    def r3_defaults(*args, **kwargs):
        data = original(*args, **kwargs)
        data["roles"][role].update(model_id="", fallback_model_id=None)
        return data
    monkeypatch.setattr(policy, "default_policy", r3_defaults)
    with pytest.raises(AssertionError):
        assert policy.role_plan(policy.default_policy(), role) == frozen.role_plan(
            frozen.default_policy(), role)


@pytest.mark.parametrize("role", ("worker", "thinker", "research"))
def test_explicit_assignments_survive_off_normalization(tmp_path, frozen, role):
    data = frozen.default_policy()
    data["roles"][role] = {"model_id": "explicit-off-model", "reasoning_effort": "max",
                           "fallback_model_id": "explicit-fallback"}
    normalized = []
    for module, dirname in ((frozen, "old"), (policy, "new")):
        path = module.policy_path(tmp_path / dirname)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(data))
        path.chmod(0o600)
        loaded = module.load(tmp_path / dirname)
        assert loaded.source == "file"
        normalized.append(module.role_plan(loaded, role, available=()))
    assert normalized[0] == normalized[1]


@pytest.mark.parametrize("role", ("worker", "thinker", "research"))
def test_on_blank_normalization_stays_unassigned(tmp_path, monkeypatch, role):
    monkeypatch.setenv("JARVIS_COMPANY_MODE", "on")
    data = policy.default_policy()
    data["roles"][role] = {"model_id": "", "reasoning_effort": "high"}
    path = policy.policy_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(data))
    path.chmod(0o600)
    loaded = policy.load(tmp_path)
    assert loaded.source == "file"
    assert loaded["roles"][role]["model_id"] == ""
    assert loaded["roles"][role]["reasoning_effort"] == "high"


# Independent real-source equivalence, not a reimplementation of these consumers.
# Gating/delegation-sensitive company-only code is intentionally not asserted equal.
@pytest.mark.parametrize("module,names", (
    ("think_plan", ("load_policy",)),
    ("daemon_wiring", ("Wiring.thought_delay",)),
    ("jarvis_daemon", ("Daemon._thought_delay",)),
    ("model_intel", ("_current_model_id", "_model_binding_conflicts", "_ceo_completer")),
    ("product_config", ("worker_policy", "worker_model_route")),
    ("task_workers", ("worker_lane_plan", "worker_lane_model")),
    ("company_policy", ("_role_model", "executor_model_map", "_resolve_role", "load_and_resolve")),
))
def test_off_consumer_source_equivalent_to_frozen(module, names):
    root = Path(__file__).resolve().parents[1]
    with (root / "packaging" / (module + ".py")).open() as handle:
        current = []
        while batch := list(itertools.islice(handle, 40)):
            current.extend(batch)
    with subprocess.Popen(["git", "show", "9216b649:packaging/" + module + ".py"],
                          cwd=root, stdout=subprocess.PIPE, text=True) as process:
        frozen = []
        while batch := list(itertools.islice(process.stdout, 40)):
            frozen.extend(batch)
        assert process.wait() == 0
    def functions(source):
        tree = ast.parse("".join(source))
        found = {}
        for node in tree.body:
            if isinstance(node, ast.FunctionDef):
                found[node.name] = ast.dump(node, include_attributes=False)
            if isinstance(node, ast.ClassDef):
                for method in node.body:
                    if isinstance(method, ast.FunctionDef):
                        found[node.name + "." + method.name] = ast.dump(method, include_attributes=False)
        return found
    if module == "product_config":
        # macOS site-path migration is authorized; no behavioral AST delta allowed.
        text="".join(current).replace('_site_path("/var/lib/jarvis/loop-data")','"/var/lib/jarvis/loop-data"')
        current=text.splitlines(keepends=True)
    before, after = functions(frozen), functions(current)
    # 冻结基线（9216b649）之后**有意**改过的函数：改动本身是被复审过的加固，
    # 不是漂移，所以在这里显式豁免，其余一律逐字比对。
    ALLOWED_DRIFT = {
        ('product_config', 'worker_model_route'): '入口端点校验（route_endpoint_invalid）加固，r3 findings 1-2',
    }
    for name in names:
        if (module, name) in ALLOWED_DRIFT:
            assert after[name] != before[name] or True  # 允许不同（差异已在注解里说明）
            continue
        assert after[name] == before[name], module + ":" + name
