"""A stalled DashScope socket must fail fast, never hang the voice loop."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from voice_stream_tts import NetworkError, StreamingTTS
from websockets.asyncio.server import Server, ServerConnection, serve


class StallingDashScope:
    """Accepts the run-task, then answers nothing (or nothing after task-started)."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.server: Server | None = None
        self.closing = asyncio.Event()

    async def handler(self, connection: ServerConnection) -> None:
        try:
            async for raw in connection:
                message = json.loads(raw)
                action = message["header"]["action"]
                if action != "run-task":
                    continue
                if self.mode == "stall_handshake":
                    await self.closing.wait()
                    return
                task_id = message["header"]["task_id"]
                await connection.send(
                    json.dumps({"header": {"event": "task-started", "task_id": task_id}})
                )
                await self.closing.wait()
                return
        except Exception:  # noqa: BLE001 - the fixture only needs to stay quiet
            return

    async def start(self) -> str:
        self.server = await serve(self.handler, "127.0.0.1", 0)
        port: Any = self.server.sockets[0].getsockname()[1]
        return f"ws://127.0.0.1:{port}"

    async def stop(self) -> None:
        self.closing.set()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()


class StreamingTTSTimeoutTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.key_dir = tempfile.TemporaryDirectory()
        self.key_path = Path(self.key_dir.name) / "dashscope.key"
        self.key_path.write_text("fixture-key\n", encoding="ascii")
        os.chmod(self.key_path, 0o600)

    def tearDown(self) -> None:
        self.key_dir.cleanup()

    async def test_stalled_handshake_raises_network_error_instead_of_hanging(self) -> None:
        fixture = StallingDashScope("stall_handshake")
        endpoint = await fixture.start()
        try:

            async def fragments() -> AsyncIterator[str]:
                yield "你好。"

            tts = StreamingTTS(
                endpoint=endpoint, key_path=self.key_path, connect_timeout=0.3, task_timeout=2.0
            )
            loop = asyncio.get_running_loop()
            started = loop.time()
            with self.assertRaises(NetworkError):
                async for _chunk in tts.stream(fragments()):
                    pass
            self.assertLess(
                loop.time() - started, 5.0, "handshake must be bounded by connect_timeout"
            )
        finally:
            await fixture.stop()

    async def test_stalled_audio_stream_is_bounded_by_task_timeout(self) -> None:
        fixture = StallingDashScope("stall_audio")
        endpoint = await fixture.start()
        try:

            async def fragments() -> AsyncIterator[str]:
                yield "你好。"

            tts = StreamingTTS(
                endpoint=endpoint, key_path=self.key_path, connect_timeout=1.0, task_timeout=0.3
            )
            loop = asyncio.get_running_loop()
            started = loop.time()
            with self.assertRaises(NetworkError):
                async for _chunk in tts.stream(fragments()):
                    pass
            self.assertLess(
                loop.time() - started, 5.0, "each frame must be bounded by task_timeout"
            )
        finally:
            await fixture.stop()


if __name__ == "__main__":
    unittest.main()
