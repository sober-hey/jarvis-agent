"""Credential leak regressions; synthetic values only."""
import json
from pathlib import Path
import sqlite3
import pytest
import secretary_reads as tools


@pytest.mark.parametrize('relative', [
    '.hermes/config.yaml', '.HERMES/CONFIG.YAML',
    '.hermes/config.yaml.old', '.hermes/auth.json.bak',
    'engine-home/inner-config.yaml.save',
    '.hermes/backups/config/config.yaml.good.20261027-194728',
    'engine-home/config.yaml', 'engine-home/inner-config.yaml',
    'engine-home/inner-home/config.yaml', 'lane-home/config.yaml',
    'plus-home/auth.json', 'delegation/job/hermes-home/config.yaml',
    'engine-home/backups/old.txt', 'auth.json', 'AUTH.JSON',
    'backup.pass', 'session.token', 'mycredentials.data', '.env',
    '.env.local', 'credentials/private.txt',
])
def test_path_denied_before_open(tmp_path, relative, monkeypatch):
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('synthetic fixture: never open')
    alias = tmp_path / 'alias.txt'
    alias.symlink_to(path)
    def no_open(*args, **kwargs):
        raise AssertionError('credential opened')
    monkeypatch.setattr(tools, '_open_file', no_open)
    for value in [path, alias, path.parent / '..' / path.parent.name / path.name]:
        assert tools.read_file(str(value))['error'] == 'credential_source'
        assert tools.sqlite_query(str(value), 'SELECT 1')['error'] == 'credential_source'


@pytest.mark.parametrize('path', [
    '/etc/jarvis/backup.pass', '/etc/jarvis/keys.conf.bak.20261104',
    '/etc/jarvis/baidu/settings', '/etc/jarvis/receiver_token.env',
    '/etc/jarvis/imessage.conf', '/etc/jarvis/imessage.conf.old',
    '/ETC/JARVIS/unknown-file', '/etc/jarvis/thought-route.json',
    '/opt/sir-apps/example/.env', '/var/lib/jarvis/.hermes/config.yaml',
    '/var/lib/jarvis/.hermes/backups/config/config.yaml.good.20261027-194728',
])
def test_production_paths_excluded_without_read(path):
    assert tools._credential_path(path)


@pytest.mark.parametrize('value', [
    'api_key: ' + 'sk-' + 'synthetic_123456789',
    '{"api_key":"' + 'sk-' + 'synthetic_123456789"}',
    'API_KEY=' + 'sk-' + 'synthetic_123456789',
    'Authorization: Bearer synthetic_123456789',
    '-----BEGIN PRIVATE KEY-----\nsynthetic-body\n-----END PRIVATE KEY-----',
])
def test_content_refused_and_search_redacts(tmp_path, value):
    path = tmp_path / 'ordinary.txt'
    path.write_text(value)
    assert tools.read_file(str(path))['error'] == 'credential_like_content'
    assert tools.read_file(str(path), offset=50)['error'] == 'credential_like_content'
    result = tools.search_text(str(tmp_path), value.splitlines()[0][:8], 'ordinary.txt')
    encoded = json.dumps(result)
    assert 'synthetic_123456789' not in encoded
    assert '-----BEGIN PRIVATE KEY-----' not in encoded


@pytest.mark.parametrize('value', [
    'api_key: "tiny key with spaces"', 'api_key: tiny-value',
    '{"secret": "tiny key with spaces"}', "PASSWORD='tiny key with spaces'",
    'export API_KEY=tiny-value', 'access_token: tiny-value',
    'cookie: "tiny key with spaces"',
])
def test_assignment_redaction_in_file_search_and_sql(tmp_path, value):
    path = tmp_path / 'ordinary.txt'
    path.write_text(value)
    for result in [tools.read_file(str(path)), tools.search_text(str(tmp_path), value[:5], '*.txt')]:
        encoded = json.dumps(result)
        assert 'tiny-value' not in encoded and 'tiny key with spaces' not in encoded
    dbpath = tmp_path / 'ordinary.db'
    with sqlite3.connect(dbpath) as db:
        db.execute('CREATE TABLE readings(value, raw)')
        db.execute('INSERT INTO readings VALUES (?, ?)', (value, value.encode()))
    result = tools.sqlite_query(str(dbpath), 'SELECT * FROM readings')
    assert result['ok']
    encoded = json.dumps(result)
    assert 'tiny-value' not in encoded and 'tiny key with spaces' not in encoded


def test_multiline_values_search_and_aliases(tmp_path):
    for text in ['api_key: |\n  tiny-private-value\n',
                 '-----BEGIN PRIVATE KEY-----\ntiny-private-value\n-----END PRIVATE KEY-----']:
        path = tmp_path / 'ordinary.txt'
        path.write_text(text)
        assert tools.read_file(str(path))['error'] == 'credential_like_content'
        assert 'tiny-private-value' not in json.dumps(tools.search_text(str(tmp_path), 'tiny-private', '*.txt'))
        assert 'tiny-private-value' not in tools._sanitize_text(text)
    dbpath = tmp_path / 'ordinary.db'
    with sqlite3.connect(dbpath) as db:
        db.execute('CREATE TABLE readings(password, value)')
        db.execute("INSERT INTO readings VALUES ('tiny-private-value', 'owner')")
    for sql in ['SELECT password AS value FROM readings',
                'SELECT password, password AS value FROM readings']:
        result = tools.sqlite_query(str(dbpath), sql)
        assert result['ok'] is False and result['error'] == 'credential_source'
    denied = tools.sqlite_query(str(dbpath), 'SELECT substr(password,1,30) AS value FROM readings')
    assert denied['ok'] is False
    ordinary = tmp_path / 'backups' / 'notes.txt'
    ordinary.parent.mkdir()
    ordinary.write_text('owner data')
    assert tools.read_file(str(ordinary))['ok']


def test_content_guards_negative_control(tmp_path, monkeypatch):
    path = tmp_path / 'ordinary.txt'
    secret = 'sk-' + 'synthetic_123456789'
    path.write_text('api_key: ' + secret)
    assert tools.read_file(str(path))['error'] == 'credential_like_content'
    monkeypatch.setattr(tools, '_content_credential_like', lambda raw, **kw: False)
    monkeypatch.setattr(tools, '_sanitize_text', lambda value: value)
    with pytest.raises(AssertionError):
        assert secret not in json.dumps(tools.read_file(str(path)))
    print('NEGATIVE content rejection and redaction removed in memory: original no-secret assertion RED (AssertionError)')
