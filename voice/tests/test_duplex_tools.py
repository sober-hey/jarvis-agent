"""Tool registry contract: specs, approval gate, idempotency, timeout."""

from __future__ import annotations

import asyncio
import unittest

from duplex import ToolCall
from duplex.tools import (
    ApprovalRequired,
    ToolContext,
    ToolDenied,
    ToolRegistry,
    ToolSpec,
    ToolTimeout,
)


async def ok_handler(arguments, context):
    return f"done:{arguments.get('x', '')}"


class ToolSpecTest(unittest.TestCase):
    def test_rejects_bad_name(self) -> None:
        with self.assertRaises(ValueError):
            ToolSpec(name="get-order", description="x")

    def test_async_query_must_be_read_only(self) -> None:
        with self.assertRaises(ValueError):
            ToolSpec(name="q", description="x", mode="async_query", read_only=False)

    def test_async_effect_must_not_be_read_only(self) -> None:
        with self.assertRaises(ValueError):
            ToolSpec(name="do", description="x", mode="async_effect", read_only=True)

    def test_spec_shape_matches_moss(self) -> None:
        spec = ToolSpec(name="get_status", description="查询状态")
        payload = spec.for_model()
        self.assertEqual(payload["type"], "function")
        self.assertEqual(payload["execution_mode"], "sync")
        self.assertTrue(payload["read_only"])


class ToolRegistryTest(unittest.IsolatedAsyncioTestCase):
    async def test_dispatch_and_idempotency(self) -> None:
        calls = 0

        async def handler(arguments, context):
            nonlocal calls
            calls += 1
            return "ok"

        registry = ToolRegistry()
        registry.register(ToolSpec(name="ping", description="ping"), handler)
        call = ToolCall(name="ping", arguments={"x": 1})
        first = await registry.dispatch(call, ToolContext(turn_id="t1"))
        second = await registry.dispatch(call, ToolContext(turn_id="t1"))
        self.assertEqual(first.output, "ok")
        self.assertTrue(second.cached)
        self.assertEqual(calls, 1)

    async def test_medium_risk_requires_approval(self) -> None:
        registry = ToolRegistry()
        registry.register(
            ToolSpec(name="write_file", description="写文件", risk="medium"), ok_handler
        )
        with self.assertRaises(ApprovalRequired):
            await registry.dispatch(
                ToolCall(name="write_file", arguments={"x": 1}), ToolContext(turn_id="t")
            )

    async def test_approval_denied(self) -> None:
        async def deny(spec, arguments, context):
            return False

        registry = ToolRegistry(approver=deny)
        registry.register(
            ToolSpec(name="write_file", description="写文件", risk="high"), ok_handler
        )
        with self.assertRaises(ToolDenied):
            await registry.dispatch(
                ToolCall(name="write_file", arguments={}), ToolContext(turn_id="t")
            )

    async def test_approval_granted(self) -> None:
        async def allow(spec, arguments, context):
            return True

        registry = ToolRegistry(approver=allow)
        registry.register(
            ToolSpec(name="write_file", description="写文件", risk="medium"), ok_handler
        )
        result = await registry.dispatch(
            ToolCall(name="write_file", arguments={"x": 2}), ToolContext(turn_id="t")
        )
        self.assertEqual(result.output, "done:2")

    async def test_timeout(self) -> None:
        async def slow(arguments, context):
            await asyncio.sleep(0.2)
            return "late"

        registry = ToolRegistry()
        registry.register(ToolSpec(name="slow", description="慢", timeout_s=0.05), slow)
        with self.assertRaises(ToolTimeout):
            await registry.dispatch(ToolCall(name="slow", arguments={}), ToolContext(turn_id="t"))

    async def test_unknown_tool(self) -> None:
        with self.assertRaises(ToolDenied):
            await ToolRegistry().dispatch(
                ToolCall(name="nope", arguments={}), ToolContext(turn_id="t")
            )

    def test_specs_roundtrip(self) -> None:
        registry = ToolRegistry()
        registry.register(ToolSpec(name="a", description="a"), ok_handler)
        self.assertEqual([item["name"] for item in registry.specs()], ["a"])


if __name__ == "__main__":
    unittest.main()
