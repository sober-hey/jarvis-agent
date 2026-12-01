"""Task-layer exceptions.

Three failure shapes matter to the ledger and must not be conflated:

``TaskRejected``
    The task never ran. Raised while validating a request or while a handler
    proves the request is not admissible (bad path, undeclared network,
    disallowed content type). Nothing outside the ledger changed.

``TaskFailure``
    The task ran and failed. ``effect_applied`` says whether a side effect may
    already exist, which drives reconciliation instead of a retry.

``Canceled``
    A cancel was requested and observed at a checkpoint.
"""

from __future__ import annotations

from typing import Any


class K0TaskError(Exception):
    """Base class for task-layer errors carrying a stable machine code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


class TaskRejected(K0TaskError):
    """Request refused before any effect; nothing ran."""


class TaskFailure(K0TaskError):
    """Execution failed; the effect may or may not have landed."""

    def __init__(
        self,
        code: str,
        detail: str = "",
        *,
        effect_applied: bool = False,
        result: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code, detail)
        self.effect_applied = effect_applied
        self.result = result


class Canceled(K0TaskError):
    """Cancellation observed at a checkpoint."""

    def __init__(self, detail: str = "cancel requested") -> None:
        super().__init__("canceled", detail)
