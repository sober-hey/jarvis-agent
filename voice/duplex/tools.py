"""Tool registry for the duplex layer: specs for MOSS, approvals for JARVIS.

The model may call a tool directly (``session.update.tools``) or hand a whole
task to the delegation bridge. Both paths must pass the same gate: risk level,
approval hook and idempotency key. This module owns that gate, not the tools.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from .base import ToolCall

NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
SYNC_BUDGET_S = 2.0
ASYNC_BUDGET_S = 120.0
Risk = Literal["low", "medium", "high"]
Mode = Literal["sync", "async_query", "async_effect"]


class ToolError(RuntimeError):
    pass


class ApprovalRequired(ToolError):
    pass


class ToolDenied(ToolError):
    pass


class ToolTimeout(ToolError):
    pass


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})
    mode: Mode = "sync"
    read_only: bool = True
    risk: Risk = "low"
    timeout_s: float | None = None

    def __post_init__(self) -> None:
        if not NAME.match(self.name):
            raise ValueError(f"invalid tool name: {self.name!r}")
        if not self.description.strip():
            raise ValueError("tool description must be non-empty")
        if self.mode == "async_query" and not self.read_only:
            raise ValueError("async_query requires read_only=true")
        if self.mode == "async_effect" and self.read_only:
            raise ValueError("async_effect requires read_only=false")
        if self.risk not in ("low", "medium", "high"):
            raise ValueError("risk must be low/medium/high")

    def for_model(self) -> dict[str, Any]:
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
            "execution_mode": self.mode,
            "read_only": self.read_only,
        }


@dataclass(frozen=True)
class ToolContext:
    turn_id: str = ""
    call_id: str = ""


@dataclass
class ToolResult:
    output: str
    cached: bool = False


Handler = Callable[[dict[str, Any], ToolContext], Awaitable[str]]
Approver = Callable[[ToolSpec, dict[str, Any], ToolContext], Awaitable[bool]]


class ToolRegistry:
    def __init__(self, *, approver: Approver | None = None, cache_size: int = 256) -> None:
        self.approver = approver
        self.cache_size = cache_size
        self._tools: dict[str, tuple[ToolSpec, Handler]] = {}
        self._cache: OrderedDict[str, str] = OrderedDict()

    def register(self, spec: ToolSpec, handler: Handler) -> None:
        if spec.name in self._tools:
            raise ValueError(f"tool already registered: {spec.name}")
        self._tools[spec.name] = (spec, handler)

    def specs(self) -> list[dict[str, Any]]:
        return [spec.for_model() for spec, _ in self._tools.values()]

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._tools))

    async def dispatch(self, call: ToolCall, context: ToolContext) -> ToolResult:
        if not call.name or call.name not in self._tools:
            raise ToolDenied(f"unknown_tool:{call.name}")
        spec, handler = self._tools[call.name]
        key = self._key(call, context)
        cached = self._cache.get(key)
        if cached is not None:
            return ToolResult(output=cached, cached=True)

        if spec.risk != "low":
            if self.approver is None:
                raise ApprovalRequired(f"approval_required:{spec.name}")
            if not await self.approver(spec, call.arguments, context):
                raise ToolDenied(f"denied:{spec.name}")

        budget = spec.timeout_s or (SYNC_BUDGET_S if spec.mode == "sync" else ASYNC_BUDGET_S)
        try:
            output = await asyncio.wait_for(handler(dict(call.arguments), context), timeout=budget)
        except TimeoutError:
            raise ToolTimeout(f"timeout:{spec.name}") from None
        text = (output or "").strip()
        self._remember(key, text)
        return ToolResult(output=text)

    def _remember(self, key: str, value: str) -> None:
        self._cache[key] = value
        self._cache.move_to_end(key)
        while len(self._cache) > self.cache_size:
            self._cache.popitem(last=False)

    @staticmethod
    def _key(call: ToolCall, context: ToolContext) -> str:
        payload = json.dumps(
            {"turn": context.turn_id, "name": call.name, "args": call.arguments},
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class ToolExecutor(Protocol):
    async def dispatch(self, call: ToolCall, context: ToolContext) -> ToolResult: ...
