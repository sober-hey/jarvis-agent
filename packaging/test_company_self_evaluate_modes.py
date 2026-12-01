"""Offline self-checks: real defaults, empty roster, no models or credentials."""
import itertools
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

import ceo
import company_ledger
import company_model_selection
import company_policy
from test_company_self_evaluate_fixtures import MODES, offline_company_root, self_evaluate_offline
from test_company_off_compat import BASELINE, _baseline_module


@pytest.mark.parametrize("mode", MODES)
def test_actual_defaults_and_empty_roster(tmp_path, monkeypatch, mode, offline_company_root):
    if mode is None:
        monkeypatch.delenv("JARVIS_COMPANY_MODE", raising=False)
    else:
        monkeypatch.setenv("JARVIS_COMPANY_MODE", mode)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("JARVIS_COMPANY_ROOT", str(tmp_path))
    # No default_policy/candidates monkeypatch: a real empty offline roster.
    # Empty-roster self-check must not probe unrelated host CLI logins.
    def forbidden_cli_probe(*_args, **_kwargs):
        raise AssertionError("empty roster must short-circuit CLI readiness")
    monkeypatch.setattr(ceo, "cli_line_available", forbidden_cli_probe)
    assert company_model_selection.candidates(tmp_path) == []
    before = company_ledger.default_policy()
    report = company_ledger.self_evaluate()
    assert report["ok"] is True, report
    # CEO 自 2026-11-22 起由所有者钉死：任何模式下都一样，不再与冻结基线比较、
    # 也不再随公司口子清空。
    import ceo_pin
    assert company_ledger.role_setting(before, "ceo", "model_id") == ceo_pin.MODEL
    assert company_ledger.role_setting(before, "ceo", "fallback_model_id") == ceo_pin.FALLBACK_MODEL
    result = ceo.self_evaluate()
    assert result["ok"] is False
    assert result["status"] == "known_limitation"
    assert result["reason"] == "roster_no_available_models"
    assert result["checks"] == 0
    assert result["plan_validation"] == "not_checked"
    assert "roster_no_available_models" in " ".join(result["known_limitations"])
    assert company_ledger.default_policy() == before


@pytest.mark.parametrize("company_on", [False, True])
def test_ledger_self_evaluate_uses_shared_company_mode(monkeypatch, company_on):
    import company_policy

    # Opposite environment catches a duplicated mode parser in the self-check.
    monkeypatch.setenv("JARVIS_COMPANY_MODE", "off" if company_on else "on")
    monkeypatch.setattr(company_policy, "company_on", lambda environ=None: company_on, raising=False)
    report = company_ledger.self_evaluate()
    assert report["ok"] is True, report
    import ceo_pin
    # CEO 恒有身份（所有者钉），与公司口子无关；口子只影响别的岗位。
    assert company_ledger.role_setting(
        company_ledger.default_policy(), "ceo", "model_id") == ceo_pin.MODEL


@pytest.mark.parametrize("mode", MODES + [" on ", "true", "1", "enforce"])
def test_authoritative_company_mode_explicit_environment(monkeypatch, mode):
    resolver = getattr(company_policy, "company_on", None)
    assert callable(resolver), "company_policy must export the shared mode resolver"
    monkeypatch.setenv("JARVIS_COMPANY_MODE", "off" if str(mode).strip().lower() == "on" else "on")
    environ = {} if mode is None else {"JARVIS_COMPANY_MODE": mode}
    assert resolver(environ) is (str(mode).strip().lower() == "on")


@pytest.mark.parametrize("enabled", [False, True])
def test_ceo_uses_authoritative_company_mode(monkeypatch, self_evaluate_offline, enabled):
    monkeypatch.setenv("JARVIS_COMPANY_MODE", "off" if enabled else "on")
    monkeypatch.setattr(company_policy, "company_on", lambda environ=None: enabled, raising=False)
    # Freeze a blank assignment independently of default_policy's implementation.
    policy = company_ledger.default_policy()
    policy["roles"]["executor"]["model_id"] = ""
    monkeypatch.setattr(company_ledger, "default_policy", lambda: policy)
    result = ceo.self_evaluate()
    assert result["ok"] is enabled, result
    if not enabled:
        assert result["reason"] == "executor_unavailable"


@pytest.mark.parametrize("mode", MODES)
def test_ceo_does_not_mutate_shared_defaults(monkeypatch, self_evaluate_offline, mode):
    import copy
    monkeypatch.setenv("JARVIS_COMPANY_MODE", mode or "off")
    policy = company_ledger.default_policy()
    before = copy.deepcopy(policy)
    monkeypatch.setattr(company_ledger, "default_policy", lambda: policy)
    assert ceo.self_evaluate()["ok"] is True
    assert policy == before


def test_ledger_detects_off_assignment_drift(monkeypatch):
    monkeypatch.setenv("JARVIS_COMPANY_MODE", "off")
    real_defaults = company_policy.default_policy
    def drift():
        policy = real_defaults()
        policy["roles"]["ceo"].update(model_id="", fallback_model_id=None)
        return policy
    monkeypatch.setattr(company_policy, "default_policy", drift)
    result = company_ledger.self_evaluate()
    assert result["ok"] is False
    assert result["policy"] is False


@pytest.mark.parametrize("stage,reason", [
    ("roster", "roster_unavailable"), ("routes", "execution_routes_unavailable")])
def test_ceo_error_contract(monkeypatch, self_evaluate_offline, stage, reason):
    def broken(*_args, **_kwargs):
        raise RuntimeError("offline failure")
    if stage == "roster":
        monkeypatch.setattr(company_model_selection, "candidates", broken)
    else:
        monkeypatch.setattr(ceo, "execution_routes", broken)
    result = ceo.self_evaluate()
    assert result == {"ok": False, "checks": 0, "status": "error", "reason": reason,
                      "plan_validation": "not_checked", "known_limitations": []}


def test_offline_guard_rejects_host_roster_and_credentials(offline_company_root):
    import builtins
    import io
    import model_roster
    host = Path.home() / ".jarvis" / "loop-data"
    with pytest.raises(AssertionError, match="host roster"):
        model_roster.roster_path(host)
    # Derived from code constants before fixture redirects them, never a real read.
    from test_company_self_evaluate_fixtures import HOST_CREDENTIAL_PATHS
    for opener in (builtins.open, io.open, os.open):
        with pytest.raises(AssertionError, match="host data/credential"):
            opener(next(iter(HOST_CREDENTIAL_PATHS)), os.O_RDONLY if opener is os.open else "r")


def test_redteam_document_example_matches_pin():
    import json
    import re
    import redteam_pin
    doc = Path(__file__).resolve().parents[1] / "docs/reports/SELFDEV_ceo_redteam.md"
    chunks = []
    with doc.open() as handle:
        while batch := list(itertools.islice(handle, 40)):
            chunks.extend(batch)
    text = "".join(chunks)
    example = json.loads(text.split("```json\n", 1)[1].split("```", 1)[0])
    identity = redteam_pin.policy_identity()
    assert all(example["redteam"][field] == value for field, value in identity.items())
    documented_fallback_efforts = re.findall(
        rf"\b{re.escape(redteam_pin.FALLBACK_MODEL)}"
        r"(?:\s*@\s*DeepSeek\s*官方)?\s*/\s*([a-z]+)\b", text)
    assert documented_fallback_efforts, "document must state fallback effort"
    assert all(effort == redteam_pin.FALLBACK_EFFORT
               for effort in documented_fallback_efforts)
    documented_reserves = re.findall(r"备选预留\s*(\d+(?:\.\d+)?)\s*(?:s\b|秒)", text)
    assert documented_reserves, "document must state fallback reserve"
    assert all(float(reserve) == redteam_pin.FALLBACK_RESERVE_S
               for reserve in documented_reserves)
    assert "任何可读 fail" in text and "不切备选" in text
    for ignored in ("JARVIS_REDTEAM_TIMEOUT_SECONDS", "JARVIS_REDTEAM_TOTAL_SECONDS",
                    "JARVIS_REDTEAM_THINKING_MODEL"):
        assert ignored not in text, "pinned identities/deadlines are not configurable"


@pytest.mark.parametrize("name,filename,old,new,target", [
    # CEO 已由所有者钉死、不再参与"与冻结基线逐字相同"的比对，所以这条控制改成
    # 改 **worker** 的冻结默认值 —— 目标用例仍然会把它抓住。
    ("off_default", "company_policy.py",
     '"model_id": "" if company_on else "deepseek-v4-pro",',
     '"model_id": "" if company_on else "off-regression",',
     "test_company_r4_off_compat.py::test_off_default_role_consumers_equal_frozen"),
    ("old_self_evaluate", "company_ledger.py",
     'and (role_setting(policy, "ceo", "model_id") or "",\n'
     '             role_setting(policy, "ceo", "fallback_model_id") or "") == expected_ceo',
     'and not role_setting(policy, "ceo", "model_id")\n'
     '        and not role_setting(policy, "ceo", "fallback_model_id")',
     "test_company_self_evaluate_modes.py::test_actual_defaults_and_empty_roster[off]"),
    ("ceo_duplicate_parser", "ceo.py", 'company_on = company_policy.company_on()',
     'company_on = os.environ.get("JARVIS_COMPANY_MODE", "off").strip().lower() == "on"',
     "test_company_self_evaluate_modes.py::test_ceo_uses_authoritative_company_mode"),
    # 原来这条靠"CEO 未指派"来造循环模式，换钉后那个信号不存在了。
    # 改成"把 CEO 钉死检查写回空值"：自检必须因此报 policy=False。
    ("ledger_pin_check_removed", "company_ledger.py",
     "expected_ceo = (ceo_pin.MODEL, ceo_pin.FALLBACK_MODEL)",
     'expected_ceo = ("", "")',
     "test_company_self_evaluate_modes.py::test_actual_defaults_and_empty_roster[off]"),
    ("shared_policy_mutation", "ceo.py",
     'policy = json.loads(json.dumps(company_ledger.default_policy()))',
     'policy = company_ledger.default_policy()',
     "test_company_self_evaluate_modes.py::test_ceo_does_not_mutate_shared_defaults[on]"),
    ("empty_mapping_falls_to_env", "company_policy.py",
     'environ = os.environ if environ is None else environ', 'environ = environ or os.environ',
     "test_company_self_evaluate_modes.py::test_authoritative_company_mode_explicit_environment[None]"),
    ("missing_error_field", "ceo.py",
     '"reason": "roster_unavailable", "plan_validation": "not_checked",',
     '"reason": "roster_unavailable",',
     "test_company_self_evaluate_modes.py::test_ceo_error_contract[roster-roster_unavailable]"),
    ("m1_empty_routes", "ceo.py", 'if not routes:\n        return {"ok": False, "checks": 0, "status": "known_limitation",',
     'if False and not routes:\n        return {"ok": False, "checks": 0, "status": "known_limitation",',
     "test_ceo.py::test_self_evaluate_no_execution_route[on]"),
    ("m2_replaced_executor", "ceo.py",
     'if company_on and not executor:', 'if executor not in {model for model, _ in routes}:',
     "test_ceo.py::test_self_evaluate_preserves_unavailable_executor[off]"),
])
def test_regression_controls(tmp_path, name, filename, old, new, target):
    """Only disposable copies are mutated; prove green before red, retain raw output."""
    base = Path(__file__).parent
    checkout = tmp_path / "copy"
    copied = checkout / "packaging"
    shutil.copytree(base, copied, ignore=shutil.ignore_patterns(
        "__pycache__", "runtime", "vendor", "*.pyc"))
    frozen = checkout / "frozen"
    frozen.mkdir()
    with subprocess.Popen(["git", "show", f"{BASELINE}:packaging/company_policy.py"],
                          cwd=base.parent, stdout=subprocess.PIPE, text=True) as process:
        with (frozen / "company_policy.py").open("w") as output:
            while batch := list(itertools.islice(process.stdout, 40)):
                output.writelines(batch)
        assert process.wait() == 0
    source = copied / filename
    chunks = []
    with source.open() as handle:
        while batch := list(itertools.islice(handle, 40)):
            chunks.extend(batch)
    original = "".join(chunks)
    assert original.count(old) == 1
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(copied),
               JARVIS_FROZEN_SOURCE_DIR=str(frozen), JARVIS_COMPANY_MODE="off",
               JARVIS_DATA_ROOT=str(tmp_path / "data"), JARVIS_COMPANY_ROOT=str(tmp_path / "data"))
    command = [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:randomly",
               "-p", "no:cacheprovider", "-rf", str(copied / target)]
    baseline = subprocess.run(command, cwd=checkout, env=env,
                              capture_output=True, text=True, timeout=180)
    assert baseline.returncode == 0, baseline.stdout + baseline.stderr
    source.write_text(original.replace(old, new, 1))
    result = subprocess.run(command, cwd=checkout, env=env,
                            capture_output=True, text=True, timeout=180)
    evidence = Path(os.environ.get("JARVIS_NEGATIVE_EVIDENCE_DIR") or tmp_path / "negative")
    evidence.mkdir(parents=True, exist_ok=True)
    (evidence / (name + "-baseline.log")).write_text(baseline.stdout + baseline.stderr)
    (evidence / (name + ".log")).write_text(result.stdout + result.stderr)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "FAILED " in result.stdout
    assert ("IndexError" if name == "m1_empty_routes" else "AssertionError") in result.stdout
