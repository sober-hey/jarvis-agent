import importlib.util
import os
from pathlib import Path


def test_receiver_local_defaults_remain_under_base(monkeypatch, tmp_path):
    monkeypatch.setenv('JARVIS_BASE', str(tmp_path))
    for name in ('SENSES_ROOT', 'SENSES_LOG_DIR', 'SENSES_TOKEN_FILE', 'HERMES_HOME'):
        monkeypatch.delenv(name, raising=False)
    path = Path(__file__).resolve().parents[1] / 'scripts/senses_hub/track_receiver.py'
    spec = importlib.util.spec_from_file_location('receiver_local_fixture', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert Path(module.SENSES_ROOT).is_relative_to(tmp_path)
    assert module.SENSES_LOG_DIR.is_relative_to(tmp_path)
    assert module.TOKEN_FILE.is_relative_to(tmp_path)
    assert module.TRACK_HOST == '127.0.0.1'
