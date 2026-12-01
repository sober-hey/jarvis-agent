"""Restore one defect at a time; each focused contract must turn red (offline)."""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import pytest

BASE = Path(__file__).parent
CASES = [
    ('model', 'redteam_pin.py', "MODEL = 'deepseek-flash'", "MODEL = 'wrong-reviewer'", 'test_owner_pin_cannot_be_overridden'),
    # 原来 old 与 new 一样，等于"没变异"，控制永远不可能变红；改成真的改强度。
    ('effort', 'redteam_pin.py', "EFFORT = 'high'", "EFFORT = 'medium'", 'test_owner_pin_cannot_be_overridden'),
    ('endpoint', 'redteam_pin.py', "BASE_URL = 'https://api.deepseek.com/v1'", "BASE_URL = 'https://wrong.invalid/v1'", 'test_pinned_actual_http_request'),
    ('fallback_model', 'redteam_pin.py', "FALLBACK_MODEL = 'deepseek-v4-pro'", "FALLBACK_MODEL = 'wrong-backup'", 'test_owner_pin_cannot_be_overridden'),
    ('fallback_endpoint', 'redteam_pin.py', "FALLBACK_EFFORT = 'high'", "FALLBACK_EFFORT = 'low'", 'test_pinned_outage_preserves_mode_semantics'),
    ('ceo', 'ceo.py', '        # 模型/供应商白名单：', '        errors.append(prefix + ":reviewer_not_independent")\n        # 模型/供应商白名单：', 'test_ceo_allows_pinned_executor_and_keeps_roster'),
    ('body_override', 'redteam_gate.py', 'body.update(model=redteam_pin.MODEL, reasoning_effort=redteam_pin.EFFORT)', 'pass # restored extra_body override', 'test_pinned_actual_http_request'),
    ('policy_override', 'redteam_gate.py', 'values.update(redteam_pin.policy_identity())', 'pass # restored policy reviewer override', 'test_owner_pin_cannot_be_overridden'),
]


@pytest.mark.parametrize('name,filename,old,new,target', CASES, ids=[c[0] for c in CASES])
def test_restored_defect_is_detected(name, filename, old, new, target, tmp_path):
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
    assert old in original
    source.write_text(original.replace(old, new, 1))
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONPATH=str(copied),
               JARVIS_FROZEN_SOURCE_DIR=str(frozen))
    result = subprocess.run([sys.executable, '-B', '-m', 'pytest', '-q', '-p', 'no:randomly',
        '-p', 'no:cacheprovider', '-rf', str(copied / ('test_redteam_gate_pin.py::' + target))],
        cwd=checkout, env=env, capture_output=True, text=True, timeout=180)
    evidence = Path(os.environ.get('JARVIS_NEGATIVE_EVIDENCE_DIR', str(tmp_path / 'negative')))
    evidence.mkdir(parents=True, exist_ok=True)
    (evidence / (name + '.log')).write_text(result.stdout + result.stderr)
    assert result.returncode == 1, result.stdout + result.stderr
    assert 'failed' in result.stdout
