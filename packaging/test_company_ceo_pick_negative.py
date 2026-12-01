"""Bounded offline source-reversion negative controls, isolated subprocesses."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import pytest

BASE = Path(__file__).parent
CASES = [
    ('executor_policy_allowlist', 'company_runner.py',
     'if not any(name == model for name, _ in routes):',
     'if model not in company_ledger.allowed_models(self.policy):',
     'test_company_runner.py::test_company_task_completes_through_the_default_gate'),

    ('query_reselect', 'ceo.py', 'if not inventory:\n        return set()',
     'if not inventory:\n        return {ceo_model(policy)}', 'test_company_rcp1_repairs.py::test_read_query_empty_and_explicit_root_do_not_select_or_audit'),
    ('query_root', 'ceo.py', 'inventory = company_model_selection.candidates(root)',
     'inventory = company_model_selection.candidates(None)', 'test_company_rcp1_repairs.py::test_read_query_empty_and_explicit_root_do_not_select_or_audit'),
    ('provider_ambiguity', 'ceo.py', 'errors.append(prefix + ":provider_ambiguous")',
     'pass # restored ambiguity bypass', 'test_company_rcp1_repairs.py::test_provider_ambiguity_strip_and_unique_fill'),
    ('model_strip', 'ceo.py', 'model_id = model_id.strip()',
     'model_id = model_id', 'test_company_rcp1_repairs.py::test_provider_ambiguity_strip_and_unique_fill'),
    ('unknown_currency', 'company_model_selection.py', "else price.get('currency')",
     "else 'CNY'", 'test_company_rcp1_repairs.py::test_unknown_price_currency_is_not_cny'),
    ('acceptance_reselect', 'ceo.py', 'model = selected_model or ceo_model(policy, key_available=key_available, root=root)',
     'model = ceo_model(policy, key_available=key_available, root=root)',
     'test_company_rcp1_repairs.py::test_dispatch_selection_once_and_acceptance_reuses_selected'),

    ('policy_assignment', 'company_policy.py', '"model_id": "" if company_on else "deepseek-v4-pro",',
     '"model_id": "fixed-regression" if company_on else "deepseek-v4-pro",',
     'test_company_ceo_pick.py::test_default_role_models_unassigned_except_secretary'),
    ('candidate_prompt', 'ceo.py', 'company_model_selection.summary(company_model_selection.candidates(root))', '[]',
     'test_company_ceo_pick.py::test_prompt_safe_roster_candidates'),
    ('roster_validation', 'ceo.py', 'elif model_id.strip() not in allowed_models:', 'elif False:',
     'test_company_ceo_pick.py::test_plan_only_available_roster_entries'),
    ('empty_roster', 'company_model_selection.py', "if not rows:\n        raise ValueError('roster_no_available_models')", "if not rows:\n        return 'fixed-regression'",
     'test_company_ceo_pick.py::test_empty_roster_fail_closed'),
    ('bootstrap_audit', 'company_model_selection.py', "'ceo_model_selected'", "'audit_removed'",
     'test_company_ceo_pick.py::test_ceo_bootstrap_audited'),
    ('roster_no_appointments', 'model_roster.py', 'active_roles={}, updated_at=stamp',
     'active_roles={"ceo": next(iter(models))}, updated_at=stamp',
     'test_company_ceo_pick.py::test_default_roster_does_not_assign_roles'),
    # 锚点要带上前一行，否则会同时命中 FALLBACK_EFFORT = 'high'（count==2）
    ('off_redteam', 'redteam_pin.py', "PROVIDER = 'deepseek-official'\nEFFORT = 'high'",
     "PROVIDER = 'deepseek-official'\nEFFORT = 'low'",
     'test_redteam_gate_pin.py::test_owner_pin_cannot_be_overridden'),
    ('off_cadence', 'company_policy.py', '"min_interval_s": 900,', '"min_interval_s": 1800,',
     'test_company_off_compat.py::test_company_off_real_daemon_cadence_matches_9216b649'),
]


@pytest.mark.parametrize('name,filename,old,new,target', CASES, ids=[c[0] for c in CASES])
def test_removed_fix_is_detected(name, filename, old, new, target, tmp_path):
    # Only mutate a disposable source copy. SIGKILL cannot poison the checkout.
    checkout = tmp_path / 'copy'
    copied = checkout / 'packaging'
    shutil.copytree(BASE, copied, ignore=shutil.ignore_patterns('__pycache__', 'runtime', 'vendor', '*.pyc'))
    # Export only the frozen sources needed by the compatibility consumer.
    frozen = checkout / 'frozen'
    frozen.mkdir()
    for module in ('company_policy', 'redteam_gate', 'task_workers', 'jarvis_daemon', 'daemon_wiring'):
        source = subprocess.check_output(['git', 'show',
            f'9216b649:packaging/{module}.py'], cwd=BASE.parent)
        (frozen / (module + '.py')).write_bytes(source)
    source = copied / filename
    original = source.read_text()
    assert original.count(old) == 1, 'mutation must match exactly one source site'
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONPATH=str(copied),
               JARVIS_FROZEN_SOURCE_DIR=str(frozen))
    targets = [str(copied / target)]
    if name == 'executor_policy_allowlist':
        # Keep the original default-gate case and add a discriminating roster/
        # policy disagreement: the happy path alone accepts both implementations.
        targets.append(str(copied / 'test_company_ceo_pick.py') +
                       '::test_executor_uses_available_roster_not_policy_allowlist')
    command = [sys.executable, '-B', '-m', 'pytest', '-q', '-p', 'no:randomly',
               '-p', 'no:cacheprovider', '-rf', *targets]
    if name in {'executor_policy_allowlist', 'policy_assignment'}:
        baseline = subprocess.run(command, cwd=checkout, env=env,
                                  capture_output=True, text=True, timeout=180)
        assert baseline.returncode == 0, baseline.stdout + baseline.stderr
    source.write_text(original.replace(old, new, 1))
    result = subprocess.run(command, cwd=checkout, env=env,
                            capture_output=True, text=True, timeout=180)
    evidence = Path(os.environ.get('JARVIS_NEGATIVE_EVIDENCE_DIR', str(tmp_path / 'negative')))
    evidence.mkdir(parents=True, exist_ok=True)
    (evidence / (name + '.log')).write_text(result.stdout + result.stderr)
    if name in {'executor_policy_allowlist', 'policy_assignment'}:
        (evidence / (name + '-baseline.log')).write_text(baseline.stdout + baseline.stderr)
        expected = ('test_executor_uses_available_roster_not_policy_allowlist'
                    if name == 'executor_policy_allowlist'
                    else 'test_default_role_models_unassigned_except_secretary')
        assert any(line.startswith('FAILED ') and expected in line
                   for line in result.stdout.splitlines()), result.stdout + result.stderr
    assert result.returncode == 1, result.stdout + result.stderr
    assert 'failed' in result.stdout
