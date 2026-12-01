"""Production import order: packaging/ first on sys.path, src/ absent (as under systemd)."""

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

PROBE = r"""
import sys
sys.path[:] = [p for p in sys.path if not p.rstrip("/").endswith("/src")]
sys.path.insert(0, {packaging!r})
import daemon_wiring
daemon_wiring.Wiring._bind_core_package()
from jarvis.mode import mode
from jarvis.k0.service import K0Service
print("ok", mode({{}}), K0Service.__module__)
"""


def run(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-B", "-c", code],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(REPO / "packaging"),
    )


def test_k0_imports_resolve_from_packaging_first_path() -> None:
    done = run(PROBE.format(packaging=str(REPO / "packaging")))
    assert done.returncode == 0, done.stderr[-800:]
    assert done.stdout.split() == ["ok", "off", "jarvis.k0.service"]


def test_without_binding_the_cli_module_shadows_the_package() -> None:
    probe = PROBE.format(packaging=str(REPO / "packaging")).replace(
        "daemon_wiring.Wiring._bind_core_package()\n", ""
    )
    done = run(probe)
    assert done.returncode != 0
    assert "is not a package" in done.stderr
