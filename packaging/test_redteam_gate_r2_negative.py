"""R2 negative controls mutate memory only, never tracked source."""
import traceback
import os
from pathlib import Path
import pytest
import redteam_gate as rg
import redteam_pin as pin
import test_redteam_gate_r2 as contracts


@pytest.fixture(autouse=True)
def isolated_evidence(monkeypatch, tmp_path):
    if not os.environ.get('JARVIS_NEGATIVE_EVIDENCE_DIR'):
        monkeypatch.setenv('JARVIS_NEGATIVE_EVIDENCE_DIR', str(tmp_path / 'negative'))


def record(name, contract):
    with pytest.raises(AssertionError) as failure:
        contract()
    path = Path(os.environ['JARVIS_NEGATIVE_EVIDENCE_DIR'])
    path.mkdir(parents=True, exist_ok=True)
    (path / (name + '.log')).write_text(''.join(traceback.format_exception(failure.type, failure.value, failure.tb)))


def test_restoring_shared_executor_rejection_turns_contract_red(monkeypatch):
    monkeypatch.setattr(rg, 'reviewer_candidates', lambda *a, **k: [])
    record('r2-shared-executor', lambda: contracts.test_same_executor_is_allowed('gpt-6.1-sol'))


def test_restoring_missing_fallback_turns_contract_red(monkeypatch):
    monkeypatch.setattr(rg, 'reviewer_candidates', lambda *a, **k: [
        {'model': pin.MODEL, 'provider': pin.PROVIDER}])
    record('r2-missing-backup', lambda: contracts.test_primary_unavailable_uses_only_official_flash('http_503'))


def test_wrong_fallback_effort_turns_contract_red(monkeypatch):
    monkeypatch.setattr(pin, 'FALLBACK_EFFORT', 'low')
    record('r2-backup-effort', lambda: contracts.test_primary_unavailable_uses_only_official_flash('http_503'))


def test_removed_timeout_reservation_turns_contract_red(monkeypatch):
    """把备用预留抹成 0：备线就拿不到业主承诺的 90 秒 —— 契约必须变红。"""
    # 调用方 policy 压不动钉死的预算，只能改钉本身（这正是本控制要模拟的"有人动了钉"）。
    monkeypatch.setattr(pin, 'FALLBACK_RESERVE_S', 0.0)
    monkeypatch.setattr(pin, 'TOTAL_TIMEOUT_S', 150.0)

    def contract():
        clock, calls = [0.0], []
        monkeypatch.setattr(rg.time, 'monotonic', lambda: clock[0])
        def dispatch(call, *, timeout_s, **kwargs):
            calls.append(timeout_s)
            if len(calls) == 1:
                clock[0] += timeout_s
                raise rg.ReviewUnavailable('deadline_exceeded')
            return contracts.PASS
        monkeypatch.setattr(rg, '_call_with_deadline', dispatch)
        rg.review('review', 'ordinary artifact', policy={'total_timeout_s': 150}, sign=False)
        assert len(calls) == 2, (
            f'预留被抹掉后主选吃掉全部预算，备线根本没被调用：{calls}')
        assert calls[1] >= 90.0, f'fallback budget {calls[1]} < 90 seconds'

    record('r2-time-reserve', contract)


def test_wrong_official_endpoint_turns_contract_red(monkeypatch):
    monkeypatch.setattr(pin, 'FALLBACK_BASE_URL', 'https://wrong.invalid/v1')
    record('r2-backup-endpoint', lambda: contracts.test_transport_pins_both_routes(
        monkeypatch, pin.FALLBACK_MODEL))
