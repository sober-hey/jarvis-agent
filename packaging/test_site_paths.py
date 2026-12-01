import os
from pathlib import Path
from unittest.mock import patch

import pytest
import site_paths


def test_server_defaults_preserved():
    for path in ('/var/lib/jarvis/loop-data', '/etc/jarvis/api.key', '/opt/jarvis/.venv/bin/python',
                 '/var/lib/jarvisdev', '/var/lib/jarvis-watch', '/var/tmp/a', '/srv/jarvis.git'):
        assert site_paths.site_path(path, {}) == path


def test_local_layout_and_boundary():
    base = '/Volumes/disk with spaces/jarvis'
    env = {'JARVIS_BASE': base}
    for old, relative in site_paths._LAYOUT:
        assert site_paths.site_path(old, env) == str(Path(base) / relative)
        assert site_paths.site_path(old + '/child', env) == str(Path(base) / relative / 'child')
    assert site_paths.site_path('/usr/bin/python3.11', env) == base + '/code/.venv/bin/python'
    assert site_paths.site_path('/etc/jarvis-other', env) == '/etc/jarvis-other'
    assert site_paths.site_path('/unrelated', env) == '/unrelated'


@pytest.mark.parametrize('base', ['relative/path', '/safe/../escape'])
def test_invalid_base_rejected(base):
    with pytest.raises(ValueError):
        site_paths.site_path('/var/lib/jarvis', {'JARVIS_BASE': base})


def test_engine_home_not_repurposed():
    assert site_paths.site_path('/var/lib/jarvis', {'JARVIS_HOME': '/engine'}) == '/var/lib/jarvis'


def test_existing_data_root_override():
    import codex_line
    assert codex_line.default_data_root({'JARVIS_DATA_ROOT': '/explicit'}) == Path('/explicit')


def test_self_evaluate_no_io():
    assert site_paths.self_evaluate()['ok']
