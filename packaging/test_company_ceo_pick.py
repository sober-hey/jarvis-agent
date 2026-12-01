"""CEO assignments are roster-bound; no hidden role model defaults."""
import ast
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import ceo
import company_policy
import company_ledger
import model_roster


def test_default_role_models_unassigned_except_secretary(monkeypatch):
    # M4: unassigned roles are the explicit company-on contract only.
    monkeypatch.setenv("JARVIS_COMPANY_MODE", "on")
    policy = company_policy.default_policy()
    for role, entry in policy['roles'].items():
        if role == 'secretary':
            assert entry['model_id'] == 'deepseek-flash'
            assert entry['reasoning_effort'] == 'low'
        elif role == 'ceo':
            # CEO 身份由所有者钉死，不再是"未指派"岗位。
            assert entry['model_id'] == 'claude-fable-5-2'
        elif role == 'redteam':
            # 2026-11-22 起红队由所有者钉死（型号/强度/线路都不可改）。
            assert entry['model_id'] == company_ledger.DEFAULT_REDTEAM_MODEL
            assert entry['reasoning_effort'] == 'high'
            assert not entry.get('fallback_model_id')
        else:
            assert not entry.get('model_id'), role
            assert not entry.get('fallback_model_id'), role
    assert policy['redteam']['model_id'] == company_ledger.DEFAULT_REDTEAM_MODEL
    source = ast.parse(Path(company_policy.__file__).read_text())
    default = next(n for n in source.body if isinstance(n, ast.FunctionDef) and n.name == 'default_policy')
    # Inspect the active on branch; frozen off defaults legitimately retain names.
    class CompanyOnBranch(ast.NodeTransformer):
        def visit_IfExp(self, node):
            if isinstance(node.test, ast.Name) and node.test.id == 'company_on':
                return self.visit(node.body)
            return self.generic_visit(node)
    default = CompanyOnBranch().visit(copy.deepcopy(default))
    for node in ast.walk(default):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert node.value not in {'claude-opus-5-5', 'deepseek-v4-pro', 'deepseek-v4.1-flash', 'glm-5.3', 'qwen3.8-flash', 'qwen3.8-max'}


@pytest.fixture
def roster(monkeypatch):
    entries = {
        name: SimpleNamespace(id=name, relay='fixture-line', capabilities=('chat', 'reasoning'),
                              price={'input': 1.0, 'output': 2.0}, disabled='',
                              key_file='/untrusted/private/fake.key', base_url='https://fixture.invalid',
                              model=name)
        for name in ('fixture-alpha', 'other-beta', 'claude-fable-5-2')
    }
    obj = SimpleNamespace(models=entries, relays={}, disabled={})
    monkeypatch.setattr(model_roster, 'load_existing', lambda root: obj)
    monkeypatch.setattr(model_roster, '_entry_disabled', lambda roster, entry: bool(entry.disabled))
    monkeypatch.setattr(model_roster, 'key_file_problem', lambda *args: '')
    return obj


def test_prompt_safe_roster_candidates(roster, tmp_path):
    text = json.dumps(ceo.build_messages('task', policy=company_policy.default_policy(), root=tmp_path), ensure_ascii=False)
    for token in ('fixture-alpha', 'other-beta', 'fixture-line', 'reasoning', 'price', 'benchmark', '未知'):
        assert token in text
    assert 'key_file' not in text
    assert '/untrusted/private' not in text


def plan(model='fixture-alpha'):
    return {'steps': [{'role': 'worker', 'goal': 'read', 'model_id': model, 'provider': 'fixture-line',
                      'effort': 'medium', 'moa': False, 'parallel_group': 0, 'needs_redteam': True}],
            'redteam': {'model_id': company_ledger.DEFAULT_REDTEAM_MODEL,
                        'effort': 'high'}, 'why_not_self': 'delegate'}


def test_plan_only_available_roster_entries(roster, tmp_path):
    policy = company_policy.default_policy()
    assert not ceo.validate_plan(plan(), policy, root=tmp_path)
    assert 'step[0]:model_not_available' in ceo.validate_plan(plan('invented'), policy, root=tmp_path)
    roster.models['fixture-alpha'].disabled = 'disabled'
    assert 'step[0]:model_not_available' in ceo.validate_plan(plan(), policy, root=tmp_path)


def test_empty_roster_fail_closed(roster, tmp_path, monkeypatch):
    roster.models.clear()
    monkeypatch.setenv('JARVIS_DATA_ROOT', str(tmp_path))
    with pytest.raises(ValueError, match='roster_no_available_models'):
        ceo.ceo_model(company_policy.default_policy(), root=tmp_path)
    assert 'roster_no_available_models' in ceo.validate_plan(plan(), company_policy.default_policy(), root=tmp_path)


def test_ceo_bootstrap_audited(roster, tmp_path, monkeypatch):
    """CEO 身份由所有者钉死，bootstrap 只负责"确认这个身份可用 + 留审计痕迹"。"""
    import ceo_pin
    monkeypatch.setenv("JARVIS_COMPANY_MODE", "on")
    assert ceo.ceo_model(company_policy.default_policy(), root=tmp_path) == ceo_pin.MODEL
    import sqlite3
    dbpath = company_ledger.CompanyLedger(root=tmp_path).path
    with sqlite3.connect(dbpath) as db:
        log = str(db.execute('SELECT kind, detail_json FROM decisions').fetchall())
    assert 'ceo_model_selected' in log
    assert ceo_pin.MODEL in log
    assert 'key_file' not in log


def test_executor_uses_available_roster_not_policy_allowlist(roster, tmp_path, monkeypatch):
    """A usable roster route must survive an obsolete static policy allowlist."""
    import company_runner
    monkeypatch.setenv('JARVIS_COMPANY_MODE', 'on')
    policy = company_ledger.default_policy()
    step = plan()['steps'][0]
    assert step['model_id'] not in company_ledger.allowed_models(policy)
    service = SimpleNamespace(policy=policy, root=tmp_path)
    assert company_runner.CompanyService.step_violation(service, step) == ''
    # A policy-listed but unavailable identity must still be rejected.
    policy['models']['allow'].append('unavailable-fixture')
    unavailable = dict(step, model_id='unavailable-fixture')
    assert company_runner.CompanyService.step_violation(service, unavailable) == 'model_not_allowed'


def test_default_roster_does_not_assign_roles():
    assert model_roster.default_roster().models
    assert model_roster.default_roster().active_roles == {}
