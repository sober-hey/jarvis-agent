"""Guard the *call site*: `_start_k0_executor` must bind the core package itself.

`test_k0_daemon_import_path.py` proves the helper works when called directly.
It does not notice if the call is deleted from `_start_k0_executor`, which is the
production path — that is what this test covers: run the executor start-up with
`packaging/` first on sys.path and `src/` absent (as under systemd), and require
that a real `jarvis.k0.service` ends up wired.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

PROBE = r"""
import os, sys, threading
sys.path[:] = [p for p in sys.path if not p.rstrip("/").endswith("/src")]
sys.path.insert(0, {packaging!r})
os.environ["JARVIS_K0_MODE"] = "shadow"
os.environ["JARVIS_K0_ROOT"] = {root!r}
import daemon_wiring


class Dummy:
    _k0_loop = daemon_wiring.Wiring._k0_loop

    def __init__(self):
        self.k0_service = None
        self._k0_stop = threading.Event()
        self._k0_thread = None
        self.entries = []

    def log(self, event, **fields):
        self.entries.append((event, fields))


dummy = Dummy()
started = daemon_wiring.Wiring._start_k0_executor(dummy)
dummy._k0_stop.set()
if dummy._k0_thread is not None:
    dummy._k0_thread.join(3)
service = dummy.k0_service
print("service", type(service).__module__ if service is not None else None)
print("mode", os.environ["JARVIS_K0_MODE"])
print("entries", dummy.entries)
"""


def test_start_executor_binds_core_package_on_production_sys_path(tmp_path: Path) -> None:
    root = tmp_path / "k0root"
    root.mkdir()
    code = PROBE.format(packaging=str(REPO / "packaging"), root=str(root))
    done = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(REPO / "packaging"),
    )
    assert done.returncode == 0, done.stderr[-1500:]
    lines = done.stdout.strip().splitlines()
    assert "service jarvis.k0.service" in lines, done.stdout + done.stderr[-800:]
    assert "mode shadow" in lines, done.stdout
