"""Handler registry: kind name → implementation module.

Every module exposes ``validate(params)`` (refusals that happen before queuing)
and ``run(context) -> Outcome``. The registry is keyed by the same names as
:data:`jarvis.k0.tasks.kinds.KINDS`; the import-time assertion below keeps the
two from drifting apart.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..errors import TaskRejected
from ..kinds import KINDS, KindSpec
from . import (
    device_agent,
    device_command,
    device_receipt,
    root_exec,
    sandbox_exec,
    skill_generate,
    skill_read,
    system_maintain,
    web_fetch,
    workspace_write,
)

_IMPLEMENTATIONS: dict[str, Any] = {
    "workspace.write": workspace_write,
    "sandbox.exec": sandbox_exec,
    "web.fetch": web_fetch,
    "device.command": device_command,
    "device.receipt": device_receipt,
    "system.maintain": system_maintain,
    "skill.read": skill_read,
    "device.agent": device_agent,
    "root.exec": root_exec,
    "skill.generate": skill_generate,
}


def registry() -> dict[str, KindSpec]:
    """Kinds that have both a spec and an implementation."""

    return {name: KINDS[name] for name in _IMPLEMENTATIONS}


def module_for(kind: str) -> Any:
    module = _IMPLEMENTATIONS.get(kind)
    if module is None:
        raise TaskRejected("unknown_kind", kind)
    return module


def validate(kind: str, params: Mapping[str, Any], *, max_output_bytes: int) -> None:
    module_for(kind).validate(params, max_output_bytes=max_output_bytes)


def run(request: Any, context: Any) -> Any:
    return module_for(request.kind).run(context)


_MISSING = sorted(set(KINDS) - set(_IMPLEMENTATIONS))
_EXTRA = sorted(set(_IMPLEMENTATIONS) - set(KINDS))
if _MISSING or _EXTRA:  # pragma: no cover - import-time contract check
    raise RuntimeError(f"kinds/handlers mismatch: missing={_MISSING} extra={_EXTRA}")

__all__ = ["module_for", "registry", "run", "validate"]
