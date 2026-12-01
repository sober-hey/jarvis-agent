"""One place that decides which OS sandbox wraps a child process.

macOS is the only deployment platform, so Seatbelt (``sandbox-exec``) is the
backend: whole host read-only, only the named directories writable, network off
unless asked for.  Linux/bwrap used to be hardcoded in the delegation lane, the
MoA reviewer, ``wb_sandbox`` and ``self_skill``; on macOS those callers
therefore failed closed and the features were dead.  Everything goes through
this module now, so adding a platform means adding exactly one branch here.

Nothing here ever returns an unsandboxed argv: if no backend can promise the
isolation, :func:`wrap` raises and the caller refuses to run.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

import mac_sandbox


class SandboxUnavailable(RuntimeError):
    """No backend on this platform can promise the requested isolation."""


def name() -> str:
    return "seatbelt"


def _executable() -> Path:
    return Path(str(getattr(mac_sandbox, "SANDBOX_EXEC", "/usr/bin/sandbox-exec")))


def available() -> bool:
    if sys.platform != "darwin":
        return False
    executable = _executable()
    return executable.is_file() and os.access(executable, os.X_OK)


def is_wrapped(argv: Sequence[str]) -> bool:
    """True when ``argv`` 头是本平台的沙箱包装器。

    原来只比 macOS 的 ``sandbox-exec`` —— 生产是 Linux（bwrap），于是**真实**的
    bwrap argv 也被判成"没包住"，`redteam_gate._sandbox_argv` 直接
    ReviewUnavailable("moa_sandbox_not_wrapped")：Linux 上 MoA 评审整条路 fail-closed
    （2026-11-25 由 test_f_linux_exact_bwrap_path_is_accepted 暴露）。
    """
    if not argv:
        return False
    name = Path(str(argv[0])).name
    if sys.platform.startswith("linux"):
        # linux_sandbox 已并入本模块（code 树删掉了那个文件），bwrap 可执行名固定。
        return name in {"bwrap", "bubblewrap"}
    return name == _executable().name


def wrap(
    argv: Sequence[str],
    *,
    writable: Iterable[str | os.PathLike[str]] = (),
    network: bool = True,
    chdir: str | os.PathLike[str] | None = None,
    wall_clock: float | None = None,
    allow_read: Iterable[str | os.PathLike[str]] = (),
) -> list[str]:
    """``argv`` running under Seatbelt with only ``writable`` writable."""
    if not available():
        raise SandboxUnavailable(
            "no sandbox backend on this platform; refusing to run unsandboxed"
        )
    return mac_sandbox.wrap(
        list(argv),
        writable=writable,
        network=network,
        chdir=chdir,
        wall_clock=wall_clock,
        allow_read=allow_read,
    )


def self_evaluate() -> dict[str, object]:
    """Report whether this host can actually isolate a child (used by the registry)."""
    executable = _executable()
    return {
        "backend": name(),
        "available": available(),
        "executable": str(executable),
        "executable_present": executable.is_file(),
        "platform": sys.platform,
    }
