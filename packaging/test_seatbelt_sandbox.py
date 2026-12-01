"""macOS Seatbelt K0 backend smoke and confinement tests."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import seatbelt_sandbox

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS only")


def test_echo_runs_under_seatbelt(tmp_path: Path) -> None:
    backend = seatbelt_sandbox.SeatbeltBackend()
    if not backend.available():
        pytest.skip("sandbox-exec unavailable")
    argv = backend.command(
        ["/bin/echo", "seatbelt-ok"],
        bind_dir=tmp_path,
        workdir=tmp_path,
        network=False,
        cpu_s=5,
        fsize_bytes=1024 * 1024,
    )
    result = subprocess.run(argv, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0
    assert result.stdout.strip() == "seatbelt-ok"


def test_writes_outside_the_job_dir_are_denied(tmp_path: Path) -> None:
    backend = seatbelt_sandbox.SeatbeltBackend()
    if not backend.available():
        pytest.skip("sandbox-exec unavailable")
    job = tmp_path / "job"
    job.mkdir()
    outside = tmp_path / "outside.txt"
    argv = backend.command(
        ["/bin/sh", "-c", f"echo bad > {outside}"],
        bind_dir=job,
        workdir=job,
        network=False,
        cpu_s=5,
        fsize_bytes=1024 * 1024,
    )
    result = subprocess.run(argv, capture_output=True, text=True, timeout=10)
    assert result.returncode != 0
    assert not outside.exists()


def test_process_ceiling_is_refused_instead_of_unbounded(tmp_path: Path) -> None:
    backend = seatbelt_sandbox.SeatbeltBackend()
    with pytest.raises(seatbelt_sandbox.SeatbeltUnavailable):
        backend.command(
            ["/bin/echo", "must-not-run"],
            bind_dir=tmp_path,
            workdir=tmp_path,
            network=False,
            procs=8,
        )


def test_memory_ceiling_is_refused_instead_of_unbounded(tmp_path: Path) -> None:
    backend = seatbelt_sandbox.SeatbeltBackend()
    with pytest.raises(seatbelt_sandbox.SeatbeltUnavailable):
        backend.command(
            ["/bin/echo", "must-not-run"],
            bind_dir=tmp_path,
            workdir=tmp_path,
            network=False,
            memory_mb=256,
        )
