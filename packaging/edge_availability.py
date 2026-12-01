"""Read-only availability decisions for edge dependencies.

The macOS development host does not provide the Linux mihomo/egress runtime or
our headless-browser execution path.  Keep that fact explicit instead of
letting callers infer availability from an installed command or proxy variables.
"""
from __future__ import annotations

import platform
from typing import Any


_REASONS = {
    "mihomo": "unavailable_on_macos_no_managed_linux_egress_runtime",
    "headless_browser": "unavailable_on_macos_no_managed_headless_browser_runtime",
}


def status(*, system: str | None = None) -> dict[str, dict[str, Any]]:
    """Return conservative edge availability without starting a process or network call."""
    current = system or platform.system()
    unavailable = current == "Darwin"
    return {
        name: {
            "available": False,
            "status": "unavailable" if unavailable else "not_verified",
            "reason": reason if unavailable else "runtime_not_verified",
            "platform": current,
        }
        for name, reason in _REASONS.items()
    }


def self_evaluate() -> dict[str, object]:
    """Static declaration; never probes binaries, proxy state, or a browser."""
    return {
        "module": "edge_availability",
        "reads_from": ("platform.system",),
        "runtime_verified": False,
        "known_limitations": (
            "This is a conservative platform marker, not proof that a Linux deployment is configured.",
            "mihomo and headless-browser installation, proxy policy, TLS, and credentials are deployment work.",
        ),
    }
