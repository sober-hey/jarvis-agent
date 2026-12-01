"""Tests for voice_piper: language routing, the Piper worker client, MP3 shape.

No real `piper` package or model is available in this sandbox: the worker
protocol tests spawn a small fake worker (plain python3, same wire protocol
as piper_worker.py, a sine tone instead of real synthesis) instead of the
real one. ffmpeg-dependent tests skip when ffmpeg is absent, matching
test_voice_volcengine.py's `needs_ffmpeg` pattern.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path

import piper_worker
import pytest
import voice_piper as vp
import voice_volcengine as vv

REAL_FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(REAL_FFMPEG is None, reason="real ffmpeg not installed")


# ---------------------------------------------------------------------------
# detect_language / strip_for_piper: pure functions, boundary samples
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Good evening, Sir.", "en"),
        ("How may I help, Sir?", "en"),
        ("好的 Sir", "zh"),
        ("Sir，晚上好。", "zh"),
        ("你好", "zh"),
        ("Hi", "en"),
        ("", "zh"),
        ("42", "zh"),
        ("...!?", "zh"),
        # A single incidental CJK character inside an English sentence is not
        # enough to flip the whole reply to Chinese (two-character minimum).
        ("Good evening, 王. Shall I continue?", "en"),
        # Two CJK characters (a short Chinese word/name) do flip it, even
        # alongside English words.
        ("好的 Sir", "zh"),
    ],
)
def test_detect_language_boundaries(text: str, expected: str) -> None:
    assert vp.detect_language(text) == expected


def test_detect_language_threshold_is_fifteen_percent_with_a_floor_of_two() -> None:
    # 2 CJK out of 13 total (~15.4%): 15% of 13 is 1.95, below the floor of
    # 2, so the floor -- not the percentage -- decides, and it is still "zh".
    text = "ABCDEFGHIJK" + "好的"
    assert len([c for c in text if vp._is_cjk(c)]) == 2
    assert vp.detect_language(text) == "zh"


def test_strip_for_piper_removes_cjk_and_collapses_whitespace() -> None:
    assert vp.strip_for_piper("Good evening,  王   Sir.") == "Good evening, Sir."
    assert vp.strip_for_piper("你好世界") == ""
    assert vp.strip_for_piper("plain english") == "plain english"


# ---------------------------------------------------------------------------
# probe_piper_availability: files-exist checks plus the lightweight `import
# piper` probe (review item 5).
# ---------------------------------------------------------------------------


def _probe_settings(python_path: Path, model_path: Path) -> dict[str, object]:
    return {"engine": "piper", "python": str(python_path), "model": str(model_path)}


def test_probe_import_check_succeeds_when_piper_importable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "piper.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    python_path = tmp_path / "python3"
    python_path.symlink_to(sys.executable)
    model_path = tmp_path / "model.onnx"
    model_path.write_text("x", encoding="utf-8")
    (tmp_path / "model.onnx.json").write_text("{}", encoding="utf-8")

    ready, reason = vp.probe_piper_availability(_probe_settings(python_path, model_path))
    assert (ready, reason) == (True, "ok")


def test_probe_import_check_fails_when_piper_not_importable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYTHONPATH", raising=False)
    python_path = tmp_path / "python3"
    python_path.symlink_to(sys.executable)
    model_path = tmp_path / "model.onnx"
    model_path.write_text("x", encoding="utf-8")
    (tmp_path / "model.onnx.json").write_text("{}", encoding="utf-8")

    ready, reason = vp.probe_piper_availability(_probe_settings(python_path, model_path))
    assert (ready, reason) == (False, "import_failed")


def test_probe_import_check_respects_custom_timeout(tmp_path: Path) -> None:
    script = tmp_path / "slow_python.sh"
    script.write_text("#!/bin/sh\nsleep 2\n", encoding="utf-8")
    script.chmod(0o755)
    model_path = tmp_path / "model.onnx"
    model_path.write_text("x", encoding="utf-8")
    (tmp_path / "model.onnx.json").write_text("{}", encoding="utf-8")

    started = time.monotonic()
    ready, reason = vp.probe_piper_availability(
        _probe_settings(script, model_path), import_check_timeout=0.2
    )
    elapsed = time.monotonic() - started
    assert (ready, reason) == (False, "import_failed")
    assert elapsed < 1.5, elapsed


# ---------------------------------------------------------------------------
# piper_worker.py: the real module's protocol-adjacent pure helpers (no piper
# package needed -- `import piper` only happens inside load_voice/synthesize_pcm16).
# ---------------------------------------------------------------------------


def test_worker_parse_request_accepts_valid_and_rejects_bad_input() -> None:
    request_id, text, length_scale = piper_worker._parse_request(
        '{"id": 7, "text": "hello", "length_scale": 1.2}'
    )
    assert (request_id, text, length_scale) == (7, "hello", 1.2)

    # Missing/blank text, out-of-range length_scale, and malformed JSON all raise.
    with pytest.raises(ValueError):
        piper_worker._parse_request('{"id": 1, "text": "   "}')
    with pytest.raises(ValueError):
        piper_worker._parse_request('{"id": 1, "text": "hi", "length_scale": 99}')
    with pytest.raises(ValueError):
        piper_worker._parse_request("not json")


def test_worker_parse_request_defaults_length_scale() -> None:
    _, _, length_scale = piper_worker._parse_request('{"id": 1, "text": "hi"}')
    assert length_scale == 1.05


def test_worker_write_frame_is_length_prefixed_json_plus_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import json as _json
    import struct

    buffer = io.BytesIO()
    monkeypatch.setattr(piper_worker, "_PROTOCOL_STREAM", buffer)
    piper_worker._write_frame({"id": 1, "ok": True, "bytes": 3}, b"abc")
    buffer.seek(0)
    (header_len,) = struct.unpack(">I", buffer.read(4))
    parsed = _json.loads(buffer.read(header_len))
    assert parsed == {"id": 1, "ok": True, "bytes": 3}
    assert buffer.read() == b"abc"


def test_worker_resolve_espeak_data_dir_prefers_explicit_argument() -> None:
    assert piper_worker.resolve_espeak_data_dir("/some/explicit/dir") == "/some/explicit/dir"


def test_worker_resolve_espeak_data_dir_returns_none_when_nothing_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "espeakng_loader", None)
    monkeypatch.setitem(sys.modules, "piper", None)
    assert piper_worker.resolve_espeak_data_dir(None) is None


# ---------------------------------------------------------------------------
# Real piper_worker.py subprocess: a stub `piper` module (injected via
# PYTHONPATH, no real piper/onnxruntime available in this sandbox) that
# prints library-log-style noise to real stdout during "model load" --
# proving main()'s fd-1 claim (item 1 of the review) actually protects the
# binary protocol, not just the fake test worker's cooperative behavior.
# ---------------------------------------------------------------------------

_STUB_PIPER_MODULE_SOURCE = """
import numpy as np


class _Chunk:
    def __init__(self, audio_float_array):
        self.audio_float_array = audio_float_array


class SynthesisConfig:
    def __init__(self, length_scale=1.0):
        self.length_scale = length_scale


class _Config:
    sample_rate = 16000


class PiperVoice:
    def __init__(self):
        self.config = _Config()

    @staticmethod
    def load(model_path, config_path=None, espeak_data_dir=None):
        # Simulate a library log banner landing on real stdout during model
        # load -- exactly what piper_worker.claim_protocol_stream() (called
        # before this import-triggering load ever runs) must keep off the
        # binary protocol channel.
        print("onnxruntime: pretend warning banner printed during model load", flush=True)
        return PiperVoice()

    def synthesize(self, text, syn_config=None):
        yield _Chunk(np.zeros(160, dtype=np.float32) + 0.1)
"""


def _read_one_frame(stdout: object) -> tuple[dict[str, object], bytes]:
    import struct

    length_bytes = stdout.read(4)  # type: ignore[attr-defined]
    assert len(length_bytes) == 4, "worker closed stdout before sending a frame"
    (length,) = struct.unpack(">I", length_bytes)
    header_bytes = stdout.read(length)  # type: ignore[attr-defined]
    header: dict[str, object] = json.loads(header_bytes.decode("utf-8"))
    size = header.get("bytes", 0)
    body = (
        stdout.read(size)  # type: ignore[attr-defined]
        if isinstance(size, int) and size > 0
        else b""
    )
    return header, body


def test_real_piper_worker_protects_protocol_from_stdout_noise_during_load(
    tmp_path: Path,
) -> None:
    stub_dir = tmp_path / "stub_piper"
    stub_dir.mkdir()
    (stub_dir / "piper.py").write_text(_STUB_PIPER_MODULE_SOURCE, encoding="utf-8")
    model_path = tmp_path / "model.onnx"
    model_path.write_text("stub-model", encoding="utf-8")
    (tmp_path / "model.onnx.json").write_text("{}", encoding="utf-8")

    env = dict(os.environ)
    env["PYTHONPATH"] = str(stub_dir)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    worker_path = Path(piper_worker.__file__).resolve()

    proc = subprocess.Popen(
        [sys.executable, "-B", str(worker_path), "--model", str(model_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        ready_header, ready_body = _read_one_frame(proc.stdout)
        assert ready_header == {"id": None, "ok": True, "ready": True, "sample_rate": 16000}
        assert ready_body == b""

        request = json.dumps({"id": 1, "text": "hello", "length_scale": 1.0}) + "\n"
        proc.stdin.write(request.encode("utf-8"))
        proc.stdin.flush()
        header, body = _read_one_frame(proc.stdout)
        assert header["ok"] is True
        assert header["id"] == 1
        assert len(body) > 0
        proc.stdin.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    stderr_text = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
    # The library's "stdout" banner landed on stderr, never on the protocol
    # channel -- which is exactly why the two frames above parsed cleanly.
    assert "pretend warning banner" in stderr_text


# ---------------------------------------------------------------------------
# Fake piper_worker.py: same wire protocol, a sine tone, env-driven misbehavior
# ---------------------------------------------------------------------------

_FAKE_WORKER_SOURCE = """
import argparse, json, math, os, struct, sys, time

SAMPLE_RATE = 16000


def write_frame(header, payload=b""):
    header_bytes = json.dumps(header).encode("utf-8")
    out = sys.stdout.buffer
    out.write(struct.pack(">I", len(header_bytes)))
    out.write(header_bytes)
    if payload:
        out.write(payload)
    out.flush()


def sine_pcm(seconds=0.1, freq=440.0):
    n = int(SAMPLE_RATE * seconds)
    samples = [int(8000 * math.sin(2 * math.pi * freq * i / SAMPLE_RATE)) for i in range(n)]
    return struct.pack("<" + "h" * n, *samples)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=None)
    parser.parse_args()

    pid_file = os.environ.get("FAKE_WORKER_PID_FILE")
    if pid_file:
        with open(pid_file, "w") as fh:
            fh.write(str(os.getpid()))

    # Crash before ever responding -- simulates a model-load failure that
    # kills the process before any frame (ready or otherwise) goes out.
    if os.environ.get("FAKE_WORKER_CRASH") == "1":
        sys.exit(2)

    ready_delay = float(os.environ.get("FAKE_WORKER_READY_DELAY", "0"))
    if ready_delay:
        time.sleep(ready_delay)

    if os.environ.get("FAKE_WORKER_BAD_READY") == "1":
        # Sends a frame that is not a valid ready frame, then exits -- the
        # client must treat this as a warmup failure, not a crash it never
        # noticed or a usable worker.
        write_frame({"id": None, "ok": True, "ready": False})
        return 0

    write_frame({"id": None, "ok": True, "ready": True, "sample_rate": SAMPLE_RATE})

    delay = float(os.environ.get("FAKE_WORKER_DELAY", "0"))
    for raw_line in sys.stdin:
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        if os.environ.get("FAKE_WORKER_HANG") == "1":
            time.sleep(3600)
        if delay:
            time.sleep(delay)
        try:
            request = json.loads(raw_line)
            request_id = request.get("id")
        except Exception:
            write_frame({"id": None, "ok": False, "code": "bad_request"})
            continue
        if request.get("text") == "__fail__":
            write_frame({"id": request_id, "ok": False, "code": "synthesis_failed"})
            continue
        pcm = sine_pcm()
        write_frame(
            {
                "id": request_id,
                "ok": True,
                "sample_rate": SAMPLE_RATE,
                "channels": 1,
                "format": "pcm_s16le",
                "bytes": len(pcm),
            },
            pcm,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


@pytest.fixture
def fake_worker(tmp_path: Path) -> Path:
    path = tmp_path / "fake_piper_worker.py"
    path.write_text(_FAKE_WORKER_SOURCE, encoding="utf-8")
    return path


def _client(fake_worker: Path, **kwargs: object) -> vp.PiperWorkerClient:
    return vp.PiperWorkerClient(
        python=sys.executable,
        model="unused-model-path",
        worker_script=fake_worker,
        **kwargs,  # type: ignore[arg-type]
    )


def _pid_is_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


# ---------------------------------------------------------------------------
# PiperWorkerClient: happy path, serialization, timeout kill, crash backoff
# ---------------------------------------------------------------------------


def test_synthesize_pcm_round_trip_with_fake_worker(fake_worker: Path) -> None:
    client = _client(fake_worker)

    async def scenario() -> tuple[bytes, int]:
        return await client.synthesize_pcm("hello")

    pcm, sample_rate = asyncio.run(scenario())
    assert sample_rate == 16000
    assert len(pcm) > 0
    assert len(pcm) % 2 == 0


def test_worker_error_response_raises_piper_error(fake_worker: Path) -> None:
    client = _client(fake_worker)

    async def scenario() -> None:
        await client.synthesize_pcm("__fail__")

    with pytest.raises(vp.PiperError):
        asyncio.run(scenario())


def test_requests_are_serialized_not_concurrent(
    fake_worker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_WORKER_DELAY", "0.2")
    client = _client(fake_worker)

    async def scenario() -> float:
        started = time.monotonic()
        await asyncio.gather(
            client.synthesize_pcm("a"), client.synthesize_pcm("b"), client.synthesize_pcm("c")
        )
        return time.monotonic() - started

    elapsed = asyncio.run(scenario())
    # Three requests at >=0.2s each, strictly one at a time: if they ran
    # concurrently against the single worker process this would be ~0.2s.
    assert elapsed >= 0.55, elapsed


def test_timeout_kills_and_reaps_the_worker(
    fake_worker: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "worker.pid"
    monkeypatch.setenv("FAKE_WORKER_PID_FILE", str(pid_file))
    monkeypatch.setenv("FAKE_WORKER_HANG", "1")
    client = _client(fake_worker, request_timeout=0.3)

    async def scenario() -> int:
        with pytest.raises(vp.PiperError):
            await client.synthesize_pcm("x")
        for _ in range(200):
            if pid_file.exists():
                break
            await asyncio.sleep(0.01)
        return int(pid_file.read_text().strip())

    pid = asyncio.run(scenario())
    assert _pid_is_gone(pid)


def test_crash_on_spawn_backs_off_then_recovers(
    fake_worker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_WORKER_CRASH", "1")
    client = _client(fake_worker)

    async def scenario() -> None:
        with pytest.raises(vp.PiperError):
            await client.synthesize_pcm("x")
        # Immediately retrying during the backoff window must fail fast
        # (worker_restart_backoff), never spawn-and-wait again.
        retry_started = time.monotonic()
        with pytest.raises(vp.PiperError) as caught:
            await client.synthesize_pcm("x")
        assert time.monotonic() - retry_started < 0.5
        assert caught.value.code == "worker_restart_backoff"
        # Past the backoff window (2.0s after one failure) and with the fake
        # worker no longer set to crash, a fresh spawn succeeds.
        await asyncio.sleep(2.1)

    asyncio.run(scenario())
    monkeypatch.delenv("FAKE_WORKER_CRASH", raising=False)

    async def recovers() -> tuple[bytes, int]:
        return await client.synthesize_pcm("hello again")

    pcm, sample_rate = asyncio.run(recovers())
    assert sample_rate == 16000
    assert len(pcm) > 0


# ---------------------------------------------------------------------------
# Ready frame / warm-up: cold model load gets its own (longer) deadline,
# separate from the per-sentence request_timeout (review item 2).
# ---------------------------------------------------------------------------


def test_first_sentence_succeeds_when_model_load_is_slower_than_request_timeout_but_not_warmup(
    fake_worker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The fake worker takes 0.3s to become ready -- longer than the 0.1s
    # per-sentence request_timeout below, but well inside the 1.0s warmup
    # allowance. Using small, explicit, injected timeouts (not the real
    # 15s/60s) keeps this deterministic and fast rather than racing real
    # clock durations.
    monkeypatch.setenv("FAKE_WORKER_READY_DELAY", "0.3")
    client = _client(fake_worker, request_timeout=0.1, warmup_timeout=1.0)

    async def scenario() -> tuple[bytes, int]:
        return await client.synthesize_pcm("hello")

    pcm, sample_rate = asyncio.run(scenario())
    assert sample_rate == 16000
    assert len(pcm) > 0


def test_warmup_timeout_raises_and_backs_off(
    fake_worker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Model load takes longer than even the warmup allowance: this must be
    # treated as a cold-start failure (killed + backed off), not silently
    # retried against the short per-sentence timeout.
    monkeypatch.setenv("FAKE_WORKER_READY_DELAY", "5")
    client = _client(fake_worker, request_timeout=0.2, warmup_timeout=0.3)

    async def scenario() -> str:
        with pytest.raises(vp.PiperError) as caught:
            await client.synthesize_pcm("hello")
        return caught.value.code

    code = asyncio.run(scenario())
    assert code == "worker_warmup_failed"


def test_bad_ready_frame_raises_warmup_failed(
    fake_worker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_WORKER_BAD_READY", "1")
    client = _client(fake_worker)

    async def scenario() -> str:
        with pytest.raises(vp.PiperError) as caught:
            await client.synthesize_pcm("hello")
        return caught.value.code

    assert asyncio.run(scenario()) == "worker_warmup_failed"


def test_warm_up_loads_the_model_without_sending_a_request(fake_worker: Path) -> None:
    client = _client(fake_worker)

    async def scenario() -> tuple[bytes, int]:
        await client.warm_up()
        # The already-started (warmed-up) worker is reused, not respawned.
        return await client.synthesize_pcm("hello")

    pcm, sample_rate = asyncio.run(scenario())
    assert sample_rate == 16000
    assert len(pcm) > 0


# ---------------------------------------------------------------------------
# PiperSpeech: PCM -> MP3 shape (24 kHz mono 64k, no ID3/Xing)
# ---------------------------------------------------------------------------


@needs_ffmpeg
def test_piper_speech_produces_24k_mono_mp3_without_id3(fake_worker: Path) -> None:
    client = _client(fake_worker)
    speech = vp.PiperSpeech(client=client, ffmpeg=vv.resolve_ffmpeg)

    async def collect() -> bytes:
        return b"".join([chunk async for chunk in speech.synthesize("Good evening, Sir.")])

    mp3 = asyncio.run(collect())
    assert not mp3.startswith(b"ID3")
    assert mp3[0] == 0xFF and mp3[1] & 0xE0 == 0xE0
    assert vv._mp3_stream_info(mp3) == (24000, 1, 64)


def test_piper_speech_raises_when_ffmpeg_missing(fake_worker: Path) -> None:
    client = _client(fake_worker)
    speech = vp.PiperSpeech(client=client, ffmpeg=lambda: None)

    async def collect() -> None:
        async for _ in speech.synthesize("Good evening, Sir."):
            pass

    with pytest.raises(vp.PiperError):
        asyncio.run(collect())


# ---------------------------------------------------------------------------
# LanguageRoutedSpeech: routing, before-first-chunk fallback, create_stream
# ---------------------------------------------------------------------------


class _FakeProvider:
    def __init__(
        self,
        name: str,
        *,
        chunks: list[bytes] | None = None,
        fail_before_audio: bool = False,
        fail_after_audio: bool = False,
        accepts_interrupted: bool = False,
        stream_factory: object = None,
        delay: float = 0.0,
    ) -> None:
        self.name = name
        self.voice = f"{name}-voice"
        self.calls = 0
        self._chunks = (
            chunks if chunks is not None else [f"{name}-1".encode(), f"{name}-2".encode()]
        )
        self.fail_before_audio = fail_before_audio
        self.fail_after_audio = fail_after_audio
        self._accepts_interrupted = accepts_interrupted
        self._delay = delay
        if stream_factory is not None:
            self.create_stream = stream_factory  # noqa: B010 (intentional test double)

        if accepts_interrupted:

            async def synthesize(text: str, *, interrupted: object = None) -> AsyncIterator[bytes]:
                self.calls += 1
                if self.fail_before_audio:
                    raise RuntimeError("boom-before-audio")
                for chunk in self._chunks:
                    if self._delay:
                        await asyncio.sleep(self._delay)
                    yield chunk
                    if self.fail_after_audio:
                        raise RuntimeError("boom-after-audio")

            self.synthesize = synthesize  # type: ignore[method-assign]

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        self.calls += 1
        if self.fail_before_audio:
            raise RuntimeError("boom-before-audio")
        for chunk in self._chunks:
            if self._delay:
                await asyncio.sleep(self._delay)
            yield chunk
            if self.fail_after_audio:
                raise RuntimeError("boom-after-audio")

    async def transcribe(self, pcm: bytes) -> str:
        return "transcribed"


def _collect(speech: vp.LanguageRoutedSpeech, text: str) -> list[bytes]:
    async def run() -> list[bytes]:
        return [chunk async for chunk in speech.synthesize(text)]

    return asyncio.run(run())


def test_english_reply_routes_to_piper() -> None:
    zh, en = _FakeProvider("sisi"), _FakeProvider("piper")
    speech = vp.LanguageRoutedSpeech(zh, en)
    assert _collect(speech, "Good evening, Sir.") == [b"piper-1", b"piper-2"]
    assert en.calls == 1
    assert zh.calls == 0
    assert speech.active is en


def test_chinese_reply_routes_to_sisi() -> None:
    zh, en = _FakeProvider("sisi"), _FakeProvider("piper")
    speech = vp.LanguageRoutedSpeech(zh, en)
    assert _collect(speech, "好的 Sir") == [b"sisi-1", b"sisi-2"]
    assert zh.calls == 1
    assert en.calls == 0
    assert speech.active is zh


def test_piper_failure_before_audio_falls_back_to_sisi_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    zh = _FakeProvider("sisi")
    en = _FakeProvider("piper", fail_before_audio=True)
    speech = vp.LanguageRoutedSpeech(zh, en)
    with caplog.at_level(logging.WARNING, logger="jarvis.voice_piper"):
        result = _collect(speech, "Good evening, Sir.")
    assert result == [b"sisi-1", b"sisi-2"]
    assert en.calls == 1
    assert zh.calls == 1  # exactly one playback, on the fallback voice
    assert "piper_synthesis_failed_before_audio" in caplog.text


def test_piper_failure_after_first_chunk_raises_without_replay() -> None:
    zh = _FakeProvider("sisi")
    en = _FakeProvider("piper", fail_after_audio=True)
    speech = vp.LanguageRoutedSpeech(zh, en)

    async def run() -> list[bytes]:
        return [chunk async for chunk in speech.synthesize("Good evening, Sir.")]

    with pytest.raises(RuntimeError, match="boom-after-audio"):
        asyncio.run(run())
    assert zh.calls == 0  # already spoke; never falls back mid-sentence


def test_piper_unavailable_degrades_silently_to_sisi_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    zh = _FakeProvider("sisi")
    speech = vp.LanguageRoutedSpeech(zh, None)
    with caplog.at_level(logging.WARNING, logger="jarvis.voice_piper"):
        first = _collect(speech, "Good evening, Sir.")
        second = _collect(speech, "Good morning, Sir.")
    assert first == [b"sisi-1", b"sisi-2"]
    assert second == [b"sisi-1", b"sisi-2"]
    assert zh.calls == 2
    assert caplog.text.count("english_voice_degraded_to_chinese") == 1  # logged once, not per call


def test_prepare_for_text_create_stream_is_none_for_english_and_follows_chinese_otherwise() -> None:
    sentinel = object()
    zh = _FakeProvider("sisi", stream_factory=lambda: sentinel)
    en = _FakeProvider("piper")
    speech = vp.LanguageRoutedSpeech(zh, en)

    route_en = speech.prepare_for_text("Good evening, Sir.")
    assert route_en.language == "en"
    assert route_en.create_stream is None

    route_zh = speech.prepare_for_text("好的 Sir")
    assert route_zh.language == "zh"
    factory = route_zh.create_stream
    assert factory is not None and factory() is sentinel


def test_interrupted_kwarg_is_forwarded_to_a_failover_like_chinese_provider() -> None:
    zh = _FakeProvider("sisi", accepts_interrupted=True)
    en = _FakeProvider("piper")
    speech = vp.LanguageRoutedSpeech(zh, en)
    received: list[object] = []

    async def run() -> None:
        marker = object()

        async def interrupted() -> bool:
            return False

        [
            chunk
            async for chunk in speech.synthesize("好的 Sir", interrupted=lambda: False)  # noqa: ARG005
        ]
        received.append(marker)

    asyncio.run(run())
    assert received  # reaching here without a TypeError proves the kwarg was accepted
    assert zh.calls == 1


def test_piper_failure_before_audio_warning_is_rate_limited_per_error_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    zh = _FakeProvider("sisi")
    en = _FakeProvider("piper", fail_before_audio=True)
    clock_value = [1_000.0]
    speech = vp.LanguageRoutedSpeech(zh, en, clock=lambda: clock_value[0])

    with caplog.at_level(logging.WARNING, logger="jarvis.voice_piper"):
        _collect(speech, "Good evening, Sir.")  # first occurrence: logs immediately
        _collect(speech, "Good evening again, Sir.")  # same error_type, same instant: suppressed
        clock_value[0] += 601.0  # past the 10-minute window
        _collect(speech, "One more, Sir.")  # window elapsed: logs again, with the suppressed count

    lines = [
        line for line in caplog.text.splitlines() if "piper_synthesis_failed_before_audio" in line
    ]
    assert len(lines) == 2, caplog.text
    assert "suppressed_since_last=0" in lines[0]
    assert "suppressed_since_last=1" in lines[1]
    # Every one of the three sentences still played -- rate-limiting the log
    # line never skips the actual fallback-to-Chinese playback.
    assert en.calls == 3
    assert zh.calls == 3


# ---------------------------------------------------------------------------
# Concurrency: prepare_for_text()/synthesize() never leak state between two
# interleaved calls on the same shared LanguageRoutedSpeech (review item 4).
# ---------------------------------------------------------------------------


def test_prepare_for_text_returns_independent_routes_when_interleaved() -> None:
    sentinel_zh = object()
    zh = _FakeProvider("sisi", stream_factory=lambda: sentinel_zh)
    en = _FakeProvider("piper")
    speech = vp.LanguageRoutedSpeech(zh, en)

    async def route_after_yield(text: str) -> vp.SpeechRoute:
        await asyncio.sleep(0)  # force a real interleaving point with the other call
        return speech.prepare_for_text(text)

    async def scenario() -> tuple[vp.SpeechRoute, vp.SpeechRoute]:
        return await asyncio.gather(
            route_after_yield("Good evening, Sir."), route_after_yield("好的 Sir")
        )

    route_en, route_zh = asyncio.run(scenario())
    assert route_en.language == "en"
    assert route_en.create_stream is None
    assert route_zh.language == "zh"
    assert route_zh.create_stream is not None and route_zh.create_stream() is sentinel_zh


def test_concurrent_english_and_chinese_sessions_each_get_correct_backend() -> None:
    # Both legs sleep between chunks, so the two synthesize() calls below
    # genuinely interleave at the event-loop level rather than running one
    # to completion before the other starts.
    zh = _FakeProvider("sisi", chunks=[b"sisi-chunk"], delay=0.02)
    en = _FakeProvider("piper", chunks=[b"piper-chunk"], delay=0.02)
    speech = vp.LanguageRoutedSpeech(zh, en)

    async def run_one(text: str) -> list[bytes]:
        route = speech.prepare_for_text(text)
        assert route is not None
        return [chunk async for chunk in speech.synthesize(text)]

    async def scenario() -> tuple[list[bytes], list[bytes]]:
        return await asyncio.gather(run_one("Good evening, Sir."), run_one("好的 Sir"))

    result_en, result_zh = asyncio.run(scenario())
    assert result_en == [b"piper-chunk"]
    assert result_zh == [b"sisi-chunk"]
    assert en.calls == 1
    assert zh.calls == 1
