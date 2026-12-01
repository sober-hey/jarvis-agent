"""``JARVIS_K0_MODE`` switch: ``off`` (default) / ``shadow`` / ``on``.

``off``     no executor is started and every write path refuses to run.
``shadow``  the full pipeline runs and persists, but artifacts go to the
            ``shadow/`` sub-directory of the K0 workspace and are never
            announced outside it.
``on``      the same pipeline with artifacts published into the K0 workspace
            root (still never outside ``$JARVIS_K0_ROOT``).

Unknown or malformed values fail closed to ``off``: a typo must never be the
difference between "shadow" and "live".
"""

from __future__ import annotations

import os
from collections.abc import Mapping

VALID_MODES: tuple[str, ...] = ("off", "shadow", "on")
ENV_NAME = "JARVIS_K0_MODE"


class K0ModeError(RuntimeError):
    """Raised when a caller asks for work that the current mode forbids."""


def mode(environ: Mapping[str, str] | None = None) -> str:
    """Return the effective mode; unknown values collapse to ``off``."""
    source = os.environ if environ is None else environ
    raw = source.get(ENV_NAME, "off")
    if not isinstance(raw, str):
        return "off"
    # Exact match only: "ON" or " on " is a typo, and a typo must never turn
    # the executor on. Unknown values fail closed to "off".
    return raw if raw in VALID_MODES else "off"


def mode_or_off() -> str:
    return mode()


def enabled(environ: Mapping[str, str] | None = None) -> bool:
    return mode(environ) in ("shadow", "on")


def require_enabled(environ: Mapping[str, str] | None = None) -> str:
    value = mode(environ)
    if value == "off":
        raise K0ModeError("K0 is disabled (JARVIS_K0_MODE=off)")
    return value


def artifact_prefix(value: str | None = None) -> str:
    """Relative prefix inside the K0 workspace for published artifacts."""
    current = mode() if value is None else value
    return "shadow" if current == "shadow" else ""
