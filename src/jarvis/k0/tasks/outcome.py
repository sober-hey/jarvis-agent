"""Handler return value, kept in its own module to avoid an import cycle.

``runner`` imports the handler package at module load, and every handler needs
:class:`Outcome`, so the dataclass cannot live in ``runner`` itself.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Outcome:
    """What a handler produces on success."""

    result: dict[str, Any] = field(default_factory=dict)
    output_bytes: int = 0
    effect_applied: bool = True


__all__ = ["Outcome"]
