from types import SimpleNamespace
import pytest
import sys as _sys
import pathlib as _pathlib
_src = str(_pathlib.Path(__file__).resolve().parents[1] / "src")
while _src in _sys.path:
    _sys.path.remove(_src)
_sys.path.insert(0, _src)
_j = _sys.modules.get("jarvis")
if _j is not None and not hasattr(_j, "__path__"):
    del _sys.modules["jarvis"]

from jarvis.k0.tasks.errors import TaskRejected
from jarvis.k0.tasks.handlers import root_exec


def test_root_broker_darwin_fail_closed(monkeypatch, tmp_path):
    monkeypatch.setattr(root_exec, 'sys', SimpleNamespace(platform='darwin'))
    monkeypatch.setenv('JARVIS_ROOT_EXEC_QUEUE', str(tmp_path))
    assert root_exec.available() is False
    with pytest.raises(TaskRejected, match='requires Linux'):
        root_exec.run(SimpleNamespace())
    assert list(tmp_path.iterdir()) == []
