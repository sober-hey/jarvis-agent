"""Standalone fake duplex gateway for client development (no MOSS key, no brain).

    python3 code/scripts/duplex_fake_gateway.py --port 8770 --token dev-token

Speaks the client contract's message set: hello, call_start, audio, playback_*,
duplex_decision, call_end. It answers with duplex_state, transcripts and a short
16 kHz PCM tone so the client can build UI/transport before the real backend is
wired. It is not a provider test and never touches JARVIS.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import math
import struct

import websockets


def tone(seconds: float = 0.4, rate: int = 16000) -> bytes:
    frames = int(seconds * rate)
    return b"".join(
        struct.pack("<h", int(1200 * math.sin(2 * math.pi * 440 * i / rate))) for i in range(frames)
    )


class FakeGateway:
    def __init__(self, token: str | None) -> None:
        self.token = token
        self.clients = 0

    async def handler(self, ws) -> None:
        if self.token is not None:
            headers = ws.request.headers.get_all("Authorization") if ws.request else []
            if headers != [f"Bearer {self.token}"]:
                await ws.close(1008, "unauthorized")
                return
        self.clients += 1
        frames = 0
        try:
            async for raw in ws:
                if isinstance(raw, bytes):
                    continue
                message = json.loads(raw)
                kind = message.get("type")
                if kind == "hello":
                    if "state" not in message:
                        await ws.send(json.dumps({"type": "error", "code": "invalid_control"}))
                        continue
                    await ws.send(json.dumps({"type": "selected"}))
                    await ws.send(json.dumps({"type": "duplex_state", "state": "listening"}))
                elif kind == "call_start":
                    await ws.send(
                        json.dumps(
                            {
                                "type": "duplex_hello",
                                "protocol": "duplex-v1.1",
                                "provider": "fake",
                                "server_version": "fake-2026.11.15-3",
                                "audio": {
                                    "format": "pcm_s16le",
                                    "sample_rate": 16000,
                                    "channels": 1,
                                    "chunk_id": True,
                                },
                                "states": [
                                    "connecting",
                                    "listening",
                                    "thinking",
                                    "speaking",
                                    "degraded_pending",
                                    "degraded",
                                    "ended",
                                ],
                                "features": {
                                    "playback_chunk_played": True,
                                    "playback_completed": True,
                                    "degraded_decision": True,
                                },
                            }
                        )
                    )
                    await ws.send(json.dumps({"type": "duplex_state", "state": "connecting"}))
                    await asyncio.sleep(0.05)
                    await ws.send(json.dumps({"type": "duplex_state", "state": "listening"}))
                elif kind == "test_start_fail":
                    await ws.send(
                        json.dumps(
                            {"type": "error", "code": "connect_failed:429", "retryable": True}
                        )
                    )
                elif kind == "test_request_error":
                    await ws.send(json.dumps({"type": "error", "code": "invalid_public_request"}))
                elif kind == "audio":
                    frames += 1
                    if frames % 50 == 0:
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "user_transcript",
                                    "text": "（假网关）我听到你了",
                                    "final": True,
                                }
                            )
                        )
                        await ws.send(json.dumps({"type": "duplex_state", "state": "thinking"}))
                        await asyncio.sleep(0.1)
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "assistant_transcript",
                                    "text": "（假网关）这是测试回复",
                                    "final": True,
                                }
                            )
                        )
                        await ws.send(json.dumps({"type": "duplex_state", "state": "speaking"}))
                        for index in range(4):
                            chunk = tone(0.1)
                            await ws.send(
                                json.dumps(
                                    {
                                        "type": "audio",
                                        "format": "pcm_s16le",
                                        "sample_rate": 16000,
                                        "channels": 1,
                                        "generation": 1,
                                        "chunk_id": f"fake-{index}",
                                        "data": base64.b64encode(chunk).decode(),
                                    }
                                )
                            )
                            await asyncio.sleep(0.05)
                        await ws.send(json.dumps({"type": "duplex_state", "state": "listening"}))
                elif kind == "playback_chunk_played":
                    continue
                elif kind == "test_degrade":
                    await ws.send(
                        json.dumps(
                            {
                                "type": "duplex_state",
                                "state": "degraded_pending",
                                "error": "fake_connection_lost",
                                "options": ["cascade", "end"],
                                "deadline_ms": 10000,
                            }
                        )
                    )
                elif kind == "duplex_decision":
                    if message.get("decision") == "cascade":
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "duplex_state",
                                    "state": "ended",
                                    "reason": "degraded_cascade",
                                }
                            )
                        )
                        await ws.send(
                            json.dumps(
                                {"type": "duplex_state", "state": "degraded", "mode": "cascade"}
                            )
                        )
                    else:
                        await ws.send(
                            json.dumps(
                                {"type": "duplex_state", "state": "ended", "reason": "degraded_end"}
                            )
                        )
                elif kind == "call_end":
                    await ws.send(
                        json.dumps({"type": "duplex_state", "state": "ended", "reason": "hangup"})
                    )
        except Exception:
            pass
        finally:
            self.clients -= 1


async def main_async(args: argparse.Namespace) -> None:
    gateway = FakeGateway(args.token)
    async with websockets.serve(gateway.handler, args.host, args.port):
        print(f"fake duplex gateway on ws://{args.host}:{args.port}", flush=True)
        await asyncio.Future()


def main() -> int:
    parser = argparse.ArgumentParser(description="Fake duplex gateway for client development")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--token", default=None)
    args = parser.parse_args()
    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
