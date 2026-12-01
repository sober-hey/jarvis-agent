"""Delegation bridge contract: dedupe, ack, cancel, trim, Chinese failure."""

from __future__ import annotations

import asyncio
import unittest

from duplex import DelegationAppended, DelegationCancelled, DelegationRequest
from duplex.delegation import FAILURE_TEXT, DelegationBridge


class FakeTransport:
    def __init__(self) -> None:
        self.bridge: DelegationBridge | None = None
        self.appends: list[tuple[str, str, str, str, bool]] = []
        self.cancelled: list[str] = []
        self.auto_ack = True

    async def append_delegation(
        self, event_id: str, delegation_id: str, content: str, status: str, *, spoken: bool
    ) -> None:
        self.appends.append((event_id, delegation_id, content, status, spoken))
        if self.auto_ack and self.bridge is not None:
            asyncio.get_running_loop().create_task(
                self.bridge.handle(
                    DelegationAppended(
                        client_event_id=event_id, delegation_id=delegation_id, ok=True
                    )
                )
            )

    async def cancel_delegation(self, delegation_id: str) -> None:
        self.cancelled.append(delegation_id)


def request(
    delegation_id: str = "d1", objective: str = "查天气", context: tuple[dict[str, str], ...] = ()
) -> DelegationRequest:
    return DelegationRequest(
        delegation_id=delegation_id, objective=objective, purpose="task", context=context
    )


async def wait_for(predicate, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


class DelegationBridgeTest(unittest.IsolatedAsyncioTestCase):
    async def test_result_is_spoken_completed(self) -> None:
        transport = FakeTransport()
        calls: list[str] = []

        async def runner(task, progress):
            calls.append(task.objective)
            await progress("先查一下", spoken=False)
            return "上海明天多云，二十到二十六度。"

        bridge = DelegationBridge(transport, runner)
        transport.bridge = bridge
        self.assertIsNone(
            await bridge.handle(request(context=({"role": "user", "content": "明天"},)))
        )
        await wait_for(lambda: any(item[3] == "completed" for item in transport.appends))
        completed = [item for item in transport.appends if item[3] == "completed"][0]
        self.assertEqual(completed[2], "上海明天多云，二十到二十六度。")
        self.assertTrue(completed[4])
        self.assertEqual(calls, ["查天气"])
        self.assertEqual(bridge.stats["completed"], 1)
        await bridge.close()

    async def test_runner_failure_is_chinese_and_failed(self) -> None:
        transport = FakeTransport()

        async def runner(task, progress):
            raise RuntimeError("tool blew up")

        bridge = DelegationBridge(transport, runner)
        transport.bridge = bridge
        await bridge.handle(request())
        await wait_for(lambda: any(item[3] == "failed" for item in transport.appends))
        failed = [item for item in transport.appends if item[3] == "failed"][0]
        self.assertEqual(failed[2], FAILURE_TEXT)
        self.assertTrue(failed[4])
        await bridge.close()

    async def test_deduplicates_same_id_and_signature(self) -> None:
        transport = FakeTransport()
        calls = 0

        async def runner(task, progress):
            nonlocal calls
            calls += 1
            return "好"

        bridge = DelegationBridge(transport, runner)
        transport.bridge = bridge
        await bridge.handle(request())
        await wait_for(lambda: bridge.stats["completed"] == 1)
        await bridge.handle(request())
        await asyncio.sleep(0.05)
        self.assertEqual(calls, 1)
        await bridge.close()

    async def test_same_id_different_signature_is_conflict(self) -> None:
        transport = FakeTransport()

        async def runner(task, progress):
            return "好"

        bridge = DelegationBridge(transport, runner)
        transport.bridge = bridge
        await bridge.handle(request(objective="查天气"))
        await wait_for(lambda: bridge.stats["completed"] == 1)
        await bridge.handle(request(objective="订机票"))
        self.assertEqual(bridge.conflict, "d1")
        await bridge.close()

    async def test_progress_is_trimmed_to_600_bytes(self) -> None:
        transport = FakeTransport()

        async def runner(task, progress):
            await progress("长" * 1000, spoken=False)
            return "好"

        bridge = DelegationBridge(transport, runner)
        transport.bridge = bridge
        await bridge.handle(request())
        await wait_for(lambda: any(item[3] == "in_progress" for item in transport.appends))
        progress_frame = [item for item in transport.appends if item[3] == "in_progress"][0]
        self.assertLessEqual(len(progress_frame[2].encode("utf-8")), 600)
        await bridge.close()

    async def test_cancel_stops_current_task(self) -> None:
        transport = FakeTransport()
        started = asyncio.Event()

        async def runner(task, progress):
            started.set()
            await asyncio.sleep(30)
            return "不该出现"

        bridge = DelegationBridge(transport, runner, cancel_grace=0.2)
        transport.bridge = bridge
        await bridge.handle(request())
        await asyncio.wait_for(started.wait(), timeout=1)
        await bridge.handle(DelegationCancelled(delegation_id="d1", reason="user"))
        self.assertEqual(bridge.stats["cancelled"], 1)
        await bridge.close()

    async def test_missing_ack_is_fatal(self) -> None:
        transport = FakeTransport()
        transport.auto_ack = False

        async def runner(task, progress):
            return "好"

        bridge = DelegationBridge(transport, runner, ack_timeout=0.1)
        transport.bridge = bridge
        await bridge.handle(request())
        await wait_for(lambda: bridge.fatal is not None)
        self.assertEqual(bridge.fatal, "delegation_ack_timeout")
        await bridge.close()


if __name__ == "__main__":
    unittest.main()
