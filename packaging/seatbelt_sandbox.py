"""macOS Seatbelt backend for the K0 ``sandbox.exec`` handler.

The handler only needs the small duck-typed contract documented in
``jarvis.k0.tasks.handlers.sandbox_exec``.  This adapter reuses
``packaging.mac_sandbox`` (the same profile already used by the delegation and
company workers) instead of inventing a second Seatbelt profile.

Limits: Seatbelt gives file/network confinement; CPU seconds are enforced by
the child-side ``alarm`` in ``mac_sandbox.wrap``. File-size (``RLIMIT_FSIZE``)
is applied by a tiny trampoline before it execs the sandboxed command.
``RLIMIT_AS`` and ``RLIMIT_NPROC`` are not implemented: macOS commonly maps
more virtual address space than a useful job ceiling before the trampoline can
exec, and counts process limits per real uid. Requests for either unsupported
ceiling are refused (fail closed), never silently unbounded.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import mac_sandbox

#: Sets the two ceilings Seatbelt itself cannot express, then execs the
#: sandboxed command so the limits are inherited. Values arrive through argv
#: (never string interpolation of a job's payload) and 0 means "leave alone".
_RLIMIT_TRAMPOLINE = (
    "import os, resource, sys\n"
    "requested = int(sys.argv[1])\n"
    "command = sys.argv[2:]\n"
    "soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)\n"
    "if hard != resource.RLIM_INFINITY:\n"
    "    requested = min(requested, hard)\n"
    "if soft != resource.RLIM_INFINITY:\n"
    "    soft = min(soft, requested)\n"
    "else:\n"
    "    soft = requested\n"
    "resource.setrlimit(resource.RLIMIT_FSIZE, (soft, requested))\n"
    "os.execv(command[0], command)\n"
)


class SeatbeltUnavailable(RuntimeError):
    """Seatbelt cannot promise the requested isolation."""


@dataclass(frozen=True)
class SeatbeltBackend:
    name: str = "seatbelt"

    def available(self) -> bool:
        return (
            sys.platform == "darwin"
            and Path(mac_sandbox.SANDBOX_EXEC).is_file()
            and os.access(mac_sandbox.SANDBOX_EXEC, os.X_OK)
        )

    def privilege_mode(self, run_as_uid: int | None) -> str:
        if run_as_uid is None:
            return "already-nonroot" if os.geteuid() != 0 else "setpriv"
        if os.geteuid() == 0:
            raise SeatbeltUnavailable("seatbelt cannot drop root to another uid")
        if int(run_as_uid) != os.geteuid():
            raise SeatbeltUnavailable("seatbelt cannot switch uid")
        return "already-nonroot"

    def command(
        self,
        argv: Sequence[str],
        *,
        bind_dir: str | Path,
        workdir: str | Path,
        network: bool,
        cpu_s: int | None = None,
        memory_mb: int | None = None,
        procs: int | None = None,
        fsize_bytes: int | None = None,
        run_as_uid: int | None = None,
        run_as_gid: int | None = None,
        **_: Any,
    ) -> list[str]:
        if run_as_uid is not None or run_as_gid is not None:
            raise SeatbeltUnavailable("seatbelt backend does not implement uid/gid switching")
        if procs is not None:
            # Fail closed instead of silently advertising a ceiling we cannot keep:
            # macOS counts RLIMIT_NPROC per real uid, so capping it for one job
            # also caps every other process the operator is running.
            raise SeatbeltUnavailable("seatbelt cannot enforce a per-job process ceiling")
        if memory_mb is not None and int(memory_mb) > 0:
            raise SeatbeltUnavailable("seatbelt cannot enforce an address-space ceiling on macOS")
        wrapped = mac_sandbox.wrap(
            list(argv),
            writable=[Path(bind_dir)],
            network=network,
            chdir=Path(workdir),
            wall_clock=float(cpu_s) if cpu_s is not None else None,
        )
        file_size = int(fsize_bytes) if fsize_bytes is not None else 0
        if file_size <= 0:
            return wrapped
        return [sys.executable, "-c", _RLIMIT_TRAMPOLINE, str(file_size), *wrapped]


def self_evaluate() -> dict[str, object]:
    """Report whether this host can run the K0 seatbelt backend (used by the registry)."""
    backend = SeatbeltBackend()
    return {
        "backend": backend.name,
        "available": backend.available(),
        "platform": sys.platform,
        "rlimits": ["RLIMIT_FSIZE"],
        "refuses": [
            "per-job process ceiling (macOS counts RLIMIT_NPROC per uid)",
            "address-space ceiling (RLIMIT_AS is not reliably enforceable on macOS)",
        ],
    }
