"""R5: only a single-use mail-bridge credential can release review suppression.

All keys, state, and socket targets below are disposable test fixtures.
"""
import copy
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

import k1_approval_bridge as bridge
import mail_bridge as mail

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def ingress(tmp_path, monkeypatch):
    monkeypatch.setenv('JARVIS_SIR_EMAIL', 'sir@example.invalid')
    monkeypatch.setenv('JARVIS_REDTEAM_RECEIPT_KEY', str(tmp_path / 'fixture.key'))
    monkeypatch.setattr(mail, 'STATE', tmp_path / 'mail-state.json')
    monkeypatch.setenv('JARVIS_TASK_LEDGER_DB', str(tmp_path / 'task-ledger.db'))
    monkeypatch.setattr(mail, 'task_pending', lambda entry: False)
    calls = []
    runner = SimpleNamespace(journal=SimpleNamespace(resolve_review=lambda *a, **kw:
        calls.append((a, kw)) or {'resolved': True}))
    return runner, calls


def request():
    return {'type': 'chat', 'channel': 'email', 'from': 'sir@example.invalid',
            'text': '解除审查 original 已知执行过，允许重新提交',
            'message_id': '<r5@example.invalid>'}


def signed_request(monkeypatch, *, sender='sir@example.invalid', text=None, message_id=None):
    msg = EmailMessage()
    msg['From'] = sender
    msg['Subject'] = 'review resolution'
    msg['Message-ID'] = message_id or '<r5@example.invalid>'
    msg.set_content(text or request()['text'])
    monkeypatch.setattr(mail, 'fetch_new', lambda *_: [
        {'uid': 5, 'from': sender, 'msg': msg}])
    payloads = []
    mail.inbound({'MAIL_FROM': 'jarvis@example.invalid', 'MAIL_TO': 'sir@example.invalid'},
        {'uidvalidity': '123'}, sender=lambda *_: None,
        call=lambda payload: payloads.append(payload) or {'reply': 'received'})
    return payloads


def resolve(payload, runner, uid=None):
    return bridge.review_resolution_for_email(payload, runner=runner,
        peer_uid=os.geteuid() if uid is None else uid)


def test_same_uid_forged_email_cannot_release_review(ingress):
    runner, calls = ingress
    result = resolve(request(), runner)
    assert result['error'] == 'review_resolution_forbidden'
    assert calls == []


def test_fabricated_credential_is_rejected(ingress):
    runner, calls = ingress
    payload = request()
    payload['review_mail_credential'] = {'signature': '0' * 64, 'nonce': 'a' * 32}
    assert resolve(payload, runner)['error'] == 'review_resolution_forbidden'
    assert not calls


def test_mail_credential_is_single_use_across_concurrent_consumers(ingress, monkeypatch):
    runner, calls = ingress
    payload, = signed_request(monkeypatch)
    assert 'review_mail_credential' in payload
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: resolve(copy.deepcopy(payload), runner), range(6)))
    assert sum('review_resolution' in item for item in results) == 1
    assert sum(item.get('error') == 'review_resolution_forbidden' for item in results) == 5
    assert len(calls) == 1
    assert calls[0][1]['actor'] == 'sir'


def test_credential_consumption_is_atomic_across_processes(ingress, monkeypatch):
    _, calls = ingress
    payload, = signed_request(monkeypatch)
    child = (
        'import json,os,sys; from types import SimpleNamespace; '
        'from k1_approval_bridge import review_resolution_for_email; '
        'runner=SimpleNamespace(journal=SimpleNamespace('
        'resolve_review=lambda *a,**kw: {"resolved":True})); '
        'print(json.dumps(review_resolution_for_email(json.loads(sys.argv[1]),'
        'runner=runner,peer_uid=os.geteuid())))'
    )
    env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1',
           'PYTHONPATH': os.pathsep.join((str(ROOT / 'packaging'), str(ROOT / 'src'),
                                       os.environ.get('PYTHONPATH', '')))}
    processes = [subprocess.Popen([sys.executable, '-c', child, json.dumps(payload)],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(4)]
    results = []
    try:
        for process in processes:
            output, error = process.communicate(timeout=30)
            assert process.returncode == 0, error
            results.append(json.loads(output))
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.communicate()
    assert sum('review_resolution' in item for item in results) == 1
    assert sum(item.get('error') == 'review_resolution_forbidden' for item in results) == 3
    assert not calls  # journal substitutes live only in the child processes


def test_journal_failure_does_not_revive_consumed_permission(ingress, monkeypatch):
    runner, calls = ingress
    payload, = signed_request(monkeypatch)
    def fail(*args, **kwargs):
        raise OSError('fixture journal failure')
    runner.journal.resolve_review = fail
    assert resolve(payload, runner)['error'] == 'review_resolution_failed'
    assert resolve(payload, runner)['error'] == 'review_resolution_forbidden'
    assert not calls


def test_real_socket_dispatch_requires_mail_proof(ingress, monkeypatch, tmp_path):
    from jarvis_socket import JarvisSocketServer
    runner, calls = ingress
    server = JarvisSocketServer(db_path=tmp_path / 'mind.db',
        inbox_path=tmp_path / 'inbox.db', k0_service=SimpleNamespace(runner=runner))
    assert server.handle_request(request(), peer_uid=os.geteuid())['error'] == 'review_resolution_forbidden'
    payload, = signed_request(monkeypatch)
    result = server.handle_request(payload, peer_uid=os.geteuid())
    assert result['review_resolution']['resolved'] is True
    assert len(calls) == 1


def test_new_credential_for_same_imap_message_cannot_replay(ingress, monkeypatch):
    runner, calls = ingress
    first, = signed_request(monkeypatch)
    second, = signed_request(monkeypatch)
    assert resolve(first, runner)['review_resolution']['resolved']
    assert resolve(second, runner)['error'] == 'review_resolution_forbidden'
    assert len(calls) == 1


@pytest.mark.parametrize('field,value', [
    ('text', '解除审查 other 改写原因'), ('from', 'other@example.invalid'),
    ('message_id', '<other@example.invalid>'), ('channel', 'imessage')])
def test_signed_mail_is_bound_to_request(ingress, monkeypatch, field, value):
    runner, calls = ingress
    payload, = signed_request(monkeypatch)
    altered = copy.deepcopy(payload)
    altered[field] = value
    assert resolve(altered, runner)['error'] == 'review_resolution_forbidden'
    assert not calls
    assert resolve(payload, runner)['review_resolution']['resolved']


def test_nonregistered_sender_is_never_signed_or_forwarded(ingress, monkeypatch):
    runner, calls = ingress
    assert signed_request(monkeypatch, sender='attacker@example.invalid') == []
    assert not calls


def test_sender_header_must_match_the_registered_sender(ingress, monkeypatch):
    msg = EmailMessage()
    msg['From'] = 'attacker@example.invalid'
    msg.set_content(request()['text'])
    monkeypatch.setattr(mail, 'fetch_new', lambda *_: [
        {'uid': 1, 'from': 'sir@example.invalid', 'msg': msg}])
    forwarded = []
    mail.inbound({'MAIL_FROM': 'jarvis@example.invalid', 'MAIL_TO': 'sir@example.invalid'},
        {}, sender=lambda *_: None,
        call=lambda payload: forwarded.append(payload) or {'reply': 'received'})
    assert forwarded == []


def test_leading_whitespace_command_is_not_wrapped_as_a_prompt(ingress, monkeypatch):
    runner, calls = ingress
    # Do not let strip_quoted's current incidental trimming hide the routing bug.
    monkeypatch.setattr(mail, 'strip_quoted', lambda text: text)
    payload, = signed_request(monkeypatch, text=' \t' + request()['text'])
    assert payload['text'].strip() == request()['text']
    assert 'review_mail_credential' in payload
    assert resolve(payload, runner)['review_resolution']['resolved']
    assert len(calls) == 1


def test_expired_credential_is_rejected(ingress, monkeypatch):
    runner, calls = ingress
    with monkeypatch.context() as clock:
        clock.setattr(bridge.time, 'time', lambda: 1000)
        payload, = signed_request(monkeypatch)
    assert resolve(payload, runner)['error'] == 'review_resolution_forbidden'
    assert not calls


def test_other_uid_cannot_consume_a_valid_credential(ingress, monkeypatch):
    runner, calls = ingress
    payload, = signed_request(monkeypatch)
    assert resolve(payload, runner, uid=os.geteuid() + 1)['error'] == 'review_resolution_forbidden'
    assert not calls
    assert resolve(payload, runner)['review_resolution']['resolved']


def test_consume_failure_never_reaches_journal(ingress, monkeypatch):
    runner, calls = ingress
    payload, = signed_request(monkeypatch)
    monkeypatch.setattr(bridge.os, 'fsync', lambda *_: (_ for _ in ()).throw(OSError('fixture')))
    assert resolve(payload, runner)['error'] == 'review_resolution_forbidden'
    assert not calls


def test_cli_only_generates_mail_text_without_configuration_or_socket(ingress, tmp_path):
    _, calls = ingress
    env = {**os.environ, 'JARVIS_SOCKET': str(tmp_path / 'unused.sock')}
    env.pop('JARVIS_SIR_EMAIL', None)
    result = subprocess.run([sys.executable, str(ROOT / 'scripts/resolve_review.py'),
        'original', '--reason', '确认允许重做'], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == '解除审查 original 确认允许重做'
    applied = subprocess.run([sys.executable, str(ROOT / 'scripts/resolve_review.py'),
        'original', '--reason', '确认允许重做', '--apply'], env=env, capture_output=True, text=True)
    assert applied.returncode != 0
    assert not (tmp_path / 'unused.sock').exists()
    assert not calls
