"""R4 medium1: Sir releases semantic replay, never same-id idempotency.

All execution is isolated to tmp_path; no model, production store or mail send.
"""
import itertools
import json
import os
import secrets
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import sys as _sys
import pathlib as _pathlib
_src = str(_pathlib.Path(__file__).resolve().parents[1] / "src")
while _src in _sys.path:
    _sys.path.remove(_src)
_sys.path.insert(0, _src)
_j = _sys.modules.get("jarvis")
if _j is not None and not hasattr(_j, "__path__"):
    del _sys.modules["jarvis"]

from jarvis.k0.tasks.runner import TaskRunner
from jarvis.k0.tasks.errors import TaskRejected
from jarvis_socket import JarvisSocketServer


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv('JARVIS_REDTEAM_MODE', 'off')
    monkeypatch.setenv('JARVIS_SIR_EMAIL', 'sir@example.invalid')
    # Never fall back to a service key, including concurrent credential issuance.
    key = tmp_path / 'review-mail-fixture.key'
    key.write_text(secrets.token_hex(32), encoding='ascii')
    key.chmod(0o600)
    monkeypatch.setenv('JARVIS_REDTEAM_RECEIPT_KEY', str(key))
    runner = TaskRunner(tmp_path / 'k0')
    target = runner.root / 'workspace' / 'shadow' / 'resolve.txt'
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('before execution', encoding='utf-8')
    request = {'job_id': 'resolve-original', 'kind': 'workspace.write',
               'params': {'path': 'resolve.txt', 'mode': 'overwrite', 'content': 'executed once'}}
    view = runner.submit(request)
    assert runner.run(view['job_id'])['state'] == 'SUCCEEDED'
    assert target.read_text(encoding='utf-8') == 'executed once'
    # Simulate exhausted review after a real isolated write, never a model call.
    assert runner.journal.transition(view['job_id'], 'UNKNOWN', expect=('SUCCEEDED',),
        event='redteam.worker_error', effect_applied=1,
        error_code='review_worker_errors_exhausted',
        result_json=json.dumps({'summary': 'executed but never accepted'}))
    server = JarvisSocketServer(db_path=tmp_path / 'mind.db',
        inbox_path=tmp_path / 'inbox.db', k0_service=SimpleNamespace(runner=runner))
    yield runner, request, server
    assert runner.wait_redteam(5)


_MAIL_UIDS = itertools.count(1)


def email_request(*, sender='sir@example.invalid', text=None, authenticated=True):
    request = {'type': 'chat', 'channel': 'email', 'from': sender,
        'text': text or '解除审查 resolve-original 已知已经执行，确认允许重新提交',
        'message_id': '<resolve-test@example.invalid>'}
    if authenticated:
        from k1_approval_bridge import issue_review_mail_credential
        request['review_mail_credential'] = issue_review_mail_credential(request,
            allowed_sender='sir@example.invalid', uidvalidity='manual-resolve-fixture',
            mail_uid=next(_MAIL_UIDS))
    return request


def email(server, *, sender='sir@example.invalid', uid=None, text=None):
    # A stranger is a forged socket request, never an admitted mail delivery.
    request = email_request(sender=sender, text=text,
                            authenticated=sender == 'sir@example.invalid')
    return server.handle_request(request, peer_uid=os.geteuid() if uid is None else uid)


def resolved_events(runner):
    return [e for e in runner.journal.events('resolve-original')
            if e['event'] == 'redteam.review_resolved']


def test_block_before_resolve_then_same_request_new_job_executes(rig):
    runner, request, server = rig
    original = runner.journal.get(request['job_id'])
    assert runner.submit({**request, 'job_id': 'resolve-new'})['job_id'] == request['job_id']
    assert runner.journal.get('resolve-new') is None
    response = email(server)
    assert response.get('review_resolution', {}).get('resolved') is True, response
    events = resolved_events(runner)
    assert len(events) == 1
    assert events[0]['actor'] == 'sir'
    assert events[0]['payload']['reason'] == '已知已经执行，确认允许重新提交'
    assert events[0]['payload']['source'] == 'email'
    assert events[0]['payload']['message_id'] == '<resolve-test@example.invalid>'
    assert runner.journal.get(request['job_id']) == original  # no state/result rewrite
    assert runner.submit(request)['job_id'] == request['job_id']
    assert runner.run(request['job_id'])['state'] == 'UNKNOWN'
    with pytest.raises(TaskRejected, match='already exists'):
        runner.submit({**request, 'params': {'path': 'different.txt', 'content': 'changed'}})
    assert runner.submit({**request, 'job_id': 'resolve-new'})['job_id'] == 'resolve-new'
    result = runner.run('resolve-new')
    assert result['state'] == 'SUCCEEDED', result
    repeated = email(server)
    assert repeated['review_resolution']['resolved'] is True
    assert len(resolved_events(runner)) == 1  # fresh confirmation is idempotent too


@pytest.mark.parametrize('sender,uid', [('stranger@example.invalid', None),
    ('sir@example.invalid', -1)])
def test_non_sir_or_untrusted_peer_cannot_resolve(rig, sender, uid):
    runner, request, server = rig
    response = email(server, sender=sender, uid=uid)
    assert response.get('error') == 'review_resolution_forbidden', response
    assert not resolved_events(runner)
    assert runner.submit({**request, 'job_id': 'resolve-new'})['job_id'] == request['job_id']


@pytest.mark.parametrize('forged_credential', [False, True])
def test_same_uid_claimed_sender_without_valid_credential_is_forbidden(rig, forged_credential):
    runner, original, server = rig
    request = email_request(authenticated=False)
    request.update(actor='sir', company_ok=True)
    if forged_credential:
        request['review_mail_credential'] = {'signature': '0' * 64, 'nonce': 'a' * 64}
    response = server.handle_request(request, peer_uid=os.geteuid())
    assert response.get('error') == 'review_resolution_forbidden', response
    assert not resolved_events(runner)
    assert runner.submit({**original, 'job_id': 'resolve-new'})['job_id'] == original['job_id']


def test_consumed_mail_credential_cannot_be_replayed(rig):
    runner, _, server = rig
    request = email_request()
    assert server.handle_request(request, peer_uid=os.geteuid())['review_resolution']['resolved'] is True
    response = server.handle_request(request, peer_uid=os.geteuid())
    assert response.get('error') == 'review_resolution_forbidden', response
    assert len(resolved_events(runner)) == 1


def test_missing_peer_is_not_sir(rig):
    runner, _, server = rig
    response = server.handle_request(email_request(text='解除审查 resolve-original 重新做'))
    assert response.get('error') == 'review_resolution_forbidden'
    assert not resolved_events(runner)


def test_plain_chat_and_quoted_command_cannot_authorize(rig):
    runner, _, server = rig
    response = server.handle_request({'type': 'chat', 'channel': 'web', 'actor': 'sir',
        'from': 'sir@example.invalid', 'text': '解除审查 resolve-original retry'},
        peer_uid=os.geteuid())
    assert response.get('error') == 'review_resolution_forbidden'
    response = email(server, text='解除审查 resolve-original retry\n> 解除审查 other quoted')
    assert response.get('error') == 'invalid_review_resolution'
    assert not resolved_events(runner)


def test_journal_dry_run_and_actor_guard(rig):
    runner, _, _ = rig
    with pytest.raises(TaskRejected):
        runner.journal.resolve_review('resolve-original', actor='model', reason='retry', apply=True)
    preview = runner.journal.resolve_review('resolve-original', actor='sir', reason='retry')
    assert preview['dry_run'] is True
    assert not resolved_events(runner)


def test_only_unresolved_executed_unknown_can_be_resolved(rig):
    runner, request, server = rig
    runner.submit({**request, 'job_id': 'pending-other',
                   'params': {'path': 'pending.txt', 'content': 'not run'}})
    for jid in ('pending-other', 'missing-job'):
        response = email(server, text=f'解除审查 {jid} 重新做')
        assert response.get('error') == 'review_resolution_not_eligible', response
    response = email(server, text='解除审查 resolve-original')
    assert response.get('error') == 'invalid_review_resolution'
    assert not resolved_events(runner)


@pytest.mark.parametrize('effect,error', [(0, 'review_worker_errors_exhausted'),
    (1, 'execution_unknown')])
def test_other_unknown_jobs_remain_ineligible(rig, effect, error):
    runner, _, server = rig
    assert runner.journal.transition('resolve-original', 'UNKNOWN', expect=('UNKNOWN',),
        event='test.other_unknown', effect_applied=effect, error_code=error)
    response = email(server)
    assert response.get('error') == 'review_resolution_not_eligible'
    assert not resolved_events(runner)


def test_concurrent_confirmations_append_exactly_one_resolution(rig):
    from concurrent.futures import ThreadPoolExecutor
    runner, _, server = rig
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(lambda _: email(server), range(4)))
    assert all(r['review_resolution']['resolved'] for r in responses)
    assert len(resolved_events(runner)) == 1


def test_cli_default_prints_only_mail_line_never_connects_or_writes(tmp_path, rig):
    runner, _, _ = rig
    before = runner.journal.events('resolve-original')
    env = {**os.environ, 'JARVIS_SOCKET': str(tmp_path / 'does-not-exist.sock'),
           'JARVIS_SIR_EMAIL': 'sir@example.invalid', 'PYTHONDONTWRITEBYTECODE': '1'}
    result = subprocess.run([sys.executable, str(ROOT / 'scripts/resolve_review.py'),
        'resolve-original', '--reason', '确认重新做'], env=env, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout == '解除审查 resolve-original 确认重新做\n'
    assert result.stderr == ''
    assert runner.journal.events('resolve-original') == before
    assert not (tmp_path / 'does-not-exist.sock').exists()


def test_real_mail_transport_resolves_and_replies_without_model(rig, tmp_path, monkeypatch):
    from email.message import EmailMessage
    import mail_bridge as mail
    runner, _, server = rig
    monkeypatch.setattr(mail, 'DATA', tmp_path)
    monkeypatch.setattr(mail, 'STATE', tmp_path / 'mail-state.json')
    message = EmailMessage()
    message['From'] = 'sir@example.invalid'
    message['Message-ID'] = '<transport@example.invalid>'
    message['Subject'] = '解除上次审查'
    message.set_content('解除审查 resolve-original 已知执行过，允许重做')
    monkeypatch.setattr(mail, 'fetch_new', lambda *_: [
        {'uid': 1, 'from': 'sir@example.invalid', 'msg': message}])
    sent = []
    state = {}
    mail.inbound({'MAIL_FROM': 'jarvis@example.invalid', 'MAIL_TO': 'sir@example.invalid'},
        state, sender=lambda message, _: sent.append(message),
        call=lambda payload: server.handle_request(payload, peer_uid=os.geteuid()))
    assert len(resolved_events(runner)) == 1
    assert len(sent) == 1
    assert '跨任务去重' in sent[0].get_content()
    assert state['pending'] == {}


def test_cli_apply_is_rejected_even_with_live_daemon_socket(rig, tmp_path, monkeypatch):
    runner, _, server = rig
    before = runner.journal.events('resolve-original')
    server.socket_path = tmp_path / 'resolve.sock'
    monkeypatch.setenv('JARVIS_SOCKET', str(server.socket_path))
    socket_calls = []
    handle_request = server.handle_request

    def record_request(*args, **kwargs):
        socket_calls.append(args)
        return handle_request(*args, **kwargs)

    monkeypatch.setattr(server, 'handle_request', record_request)
    server.start()
    try:
        result = subprocess.run([sys.executable, str(ROOT / 'scripts/resolve_review.py'),
            'resolve-original', '--reason', 'CLI确认重新做', '--apply'],
            text=True, capture_output=True)
        assert result.returncode == 2, result.stderr + result.stdout
        assert result.stdout == ''
        assert 'unrecognized arguments: --apply' in result.stderr
        assert socket_calls == []
        assert runner.journal.events('resolve-original') == before
        assert not resolved_events(runner)
    finally:
        server.stop()
