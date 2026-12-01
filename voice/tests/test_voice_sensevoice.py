"""Tests for voice_sensevoice: tag parsing, the resident worker client, and
ASRFallback's cloud/local switch + optional concurrent affect supplement.

No real ``sherpa_onnx`` package or model is available in this sandbox: the
worker-protocol tests spawn a small fake worker (plain python3, same wire
protocol as sensevoice_worker.py, canned text instead of real recognition)
instead of the real one, exactly like test_voice_piper.py's fake worker.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest
import voice_sensevoice as vs

# ---------------------------------------------------------------------------
# parse_sensevoice_output: pure tag parsing, no sherpa_onnx import needed
# ---------------------------------------------------------------------------


def test_clean_text_has_no_tags_language_from_inline_tag():
    text, language, emotion, events = vs.parse_sensevoice_output(
        "<|zh|><|HAPPY|><|Speech|><|withitn|>你好，今天天气真好<|Laughter|>"
    )
    assert text == "你好，今天天气真好"
    assert "<|" not in text and "|>" not in text
    assert language == "zh"
    assert emotion == "happy"
    assert events == ["laughter"]


def test_separate_result_fields_preferred_over_inline_scan():
    # sherpa-onnx's own stream.result.lang/emotion/event are the normal path;
    # text itself should already be clean in that case.
    text, language, emotion, events = vs.parse_sensevoice_output(
        "你好世界", lang="<|en|>", emotion="<|SAD|>", event="<|Applause|>"
    )
    assert text == "你好世界"
    assert language == "en"
    assert emotion == "sad"
    assert events == ["applause"]


def test_unknown_markers_are_dropped_not_guessed():
    text, language, emotion, events = vs.parse_sensevoice_output(
        "<|zh|><|EMO_UNKNOWN|><|Event_UNK|>你好", lang="", emotion="", event=""
    )
    assert text == "你好"
    assert language == "zh"
    assert emotion is None
    assert events == []


def test_unrecognized_tag_is_dropped_from_text_but_not_reported():
    text, language, emotion, events = vs.parse_sensevoice_output("<|totally_unknown|>你好")
    assert text == "你好"
    assert emotion is None
    assert events == []


def test_itn_marker_never_counted_as_language_or_emotion():
    text, language, emotion, events = vs.parse_sensevoice_output("<|zh|><|withitn|>你好。")
    assert text == "你好。"
    assert language == "zh"
    assert emotion is None


def test_duplicate_events_are_deduplicated():
    text, _language, _emotion, events = vs.parse_sensevoice_output(
        "<|Laughter|>哈哈<|Laughter|>", event="<|Laughter|>"
    )
    assert events == ["laughter"]
    assert "<|" not in text


def test_plain_text_without_tags_is_unchanged():
    text, language, emotion, events = vs.parse_sensevoice_output("hello there")
    assert text == "hello there"
    assert language == ""
    assert emotion is None
    assert events == []


# ---------------------------------------------------------------------------
# read_asr_settings / probe_sensevoice_availability
# ---------------------------------------------------------------------------


def test_read_asr_settings_defaults_when_file_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(vs, "VOICE_CONFIG_PATH", tmp_path / "missing.json")
    settings = vs.read_asr_settings()
    assert settings["asr_fallback"] == "sensevoice"
    assert settings["asr_affect"] == "off"
    assert settings["fallback_timeout_seconds"] == vs.DEFAULT_FALLBACK_TIMEOUT


def test_read_asr_settings_parses_config_file(tmp_path, monkeypatch):
    config = tmp_path / "voice_config.json"
    config.write_text(
        '{"asr_fallback": "none", "asr_affect": "sensevoice", '
        '"asr_fallback_timeout_seconds": 5, "asr_model_dir": "/opt/models/sv"}',
        encoding="utf-8",
    )
    monkeypatch.setattr(vs, "VOICE_CONFIG_PATH", config)
    settings = vs.read_asr_settings()
    assert settings["asr_fallback"] == "none"
    assert settings["asr_affect"] == "sensevoice"
    assert settings["fallback_timeout_seconds"] == 5.0
    assert settings["model_dir"] == "/opt/models/sv"


def test_probe_unavailable_when_model_files_missing(tmp_path):
    ready, reason = vs.probe_sensevoice_availability(str(tmp_path / "nope"))
    assert ready is False
    assert reason == "model_missing"


def test_probe_unavailable_when_tokens_missing(tmp_path):
    (tmp_path / "model.int8.onnx").write_bytes(b"x")
    ready, reason = vs.probe_sensevoice_availability(str(tmp_path))
    assert ready is False
    assert reason == "tokens_missing"


# ---------------------------------------------------------------------------
# Fake sensevoice_worker.py: same wire protocol, canned text, env-driven misbehavior
# ---------------------------------------------------------------------------

_FAKE_WORKER_SOURCE = """
import argparse, json, os, struct, sys, time

def write_frame(header):
    header_bytes = json.dumps(header).encode("utf-8")
    out = sys.stdout.buffer
    out.write(struct.pack(">I", len(header_bytes)))
    out.write(header_bytes)
    out.flush()


def read_exact(stream, size):
    chunks = []
    remaining = size
    while remaining:
        chunk = stream.read(remaining)
        if not chunk:
            raise EOFError
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-dir", default=None)
    parser.parse_args()

    pid_file = os.environ.get("FAKE_WORKER_PID_FILE")
    if pid_file:
        with open(pid_file, "w") as fh:
            fh.write(str(os.getpid()))

    if os.environ.get("FAKE_WORKER_CRASH") == "1":
        sys.exit(2)

    ready_delay = float(os.environ.get("FAKE_WORKER_READY_DELAY", "0"))
    if ready_delay:
        time.sleep(ready_delay)

    if os.environ.get("FAKE_WORKER_BAD_READY") == "1":
        write_frame({"id": None, "ok": True, "ready": False})
        return 0

    write_frame({"id": None, "ok": True, "ready": True})

    delay = float(os.environ.get("FAKE_WORKER_DELAY", "0"))
    stdin = sys.stdin.buffer
    while True:
        try:
            length_bytes = read_exact(stdin, 4)
        except EOFError:
            return 0
        (length,) = struct.unpack(">I", length_bytes)
        header = json.loads(read_exact(stdin, length).decode("utf-8"))
        audio = read_exact(stdin, header["bytes"])
        request_id = header.get("id")
        if os.environ.get("FAKE_WORKER_HANG") == "1":
            time.sleep(3600)
        if delay:
            time.sleep(delay)
        if audio[:8] == b"__fail__":
            write_frame({"id": request_id, "ok": False, "code": "recognition_failed"})
            continue
        write_frame(
            {
                "id": request_id,
                "ok": True,
                "text": "\\u4f60\\u597d",
                "language": "zh",
                "emotion": "happy",
                "events": ["laughter"],
            }
        )


if __name__ == "__main__":
    raise SystemExit(main())
"""


@pytest.fixture
def fake_worker(tmp_path: Path) -> Path:
    path = tmp_path / "fake_sensevoice_worker.py"
    path.write_text(_FAKE_WORKER_SOURCE, encoding="utf-8")
    return path


def _pcm(seconds: float = 0.1) -> bytes:
    n = int(16000 * seconds)
    return (b"\x00\x00") * n


def _client(fake_worker: Path, **kwargs: object) -> vs.SenseVoiceWorkerClient:
    return vs.SenseVoiceWorkerClient(
        python=sys.executable,
        model_dir="unused-model-dir",
        worker_script=fake_worker,
        **kwargs,  # type: ignore[arg-type]
    )


def _pid_is_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def test_transcribe_pcm_round_trip_with_fake_worker(fake_worker: Path) -> None:
    client = _client(fake_worker)

    async def scenario() -> dict:
        return await client.transcribe_pcm(_pcm())

    result = asyncio.run(scenario())
    assert result["text"] == "你好"
    assert result["language"] == "zh"
    assert result["emotion"] == "happy"
    assert result["events"] == ["laughter"]


def test_rejects_invalid_audio_without_spawning_worker(fake_worker: Path) -> None:
    client = _client(fake_worker)

    async def scenario() -> None:
        await client.transcribe_pcm(b"\x00")  # odd length

    with pytest.raises(vs.SenseVoiceError) as caught:
        asyncio.run(scenario())
    assert caught.value.code == "invalid_audio"


def test_requests_are_serialized_not_concurrent(fake_worker: Path, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_WORKER_DELAY", "0.2")
    client = _client(fake_worker)

    async def scenario() -> float:
        started = time.monotonic()
        await asyncio.gather(
            client.transcribe_pcm(_pcm()),
            client.transcribe_pcm(_pcm()),
            client.transcribe_pcm(_pcm()),
        )
        return time.monotonic() - started

    elapsed = asyncio.run(scenario())
    assert elapsed >= 0.55, elapsed


def test_timeout_kills_and_reaps_the_worker(fake_worker: Path, tmp_path: Path, monkeypatch) -> None:
    pid_file = tmp_path / "worker.pid"
    monkeypatch.setenv("FAKE_WORKER_PID_FILE", str(pid_file))
    monkeypatch.setenv("FAKE_WORKER_HANG", "1")
    client = _client(fake_worker, request_timeout=0.3)

    async def scenario() -> int:
        with pytest.raises(vs.SenseVoiceError):
            await client.transcribe_pcm(_pcm())
        for _ in range(200):
            if pid_file.exists():
                break
            await asyncio.sleep(0.01)
        return int(pid_file.read_text().strip())

    pid = asyncio.run(scenario())
    assert _pid_is_gone(pid)


def test_crash_on_spawn_backs_off_then_recovers(fake_worker: Path, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_WORKER_CRASH", "1")
    client = _client(fake_worker)

    async def scenario() -> None:
        with pytest.raises(vs.SenseVoiceError):
            await client.transcribe_pcm(_pcm())
        retry_started = time.monotonic()
        with pytest.raises(vs.SenseVoiceError) as caught:
            await client.transcribe_pcm(_pcm())
        assert time.monotonic() - retry_started < 0.5
        assert caught.value.code == "worker_restart_backoff"
        await asyncio.sleep(2.1)

    asyncio.run(scenario())
    monkeypatch.delenv("FAKE_WORKER_CRASH", raising=False)

    async def recovers() -> dict:
        return await client.transcribe_pcm(_pcm())

    result = asyncio.run(recovers())
    assert result["text"] == "你好"


def test_worker_error_response_raises_sensevoice_error(fake_worker: Path) -> None:
    client = _client(fake_worker)

    async def scenario() -> None:
        await client.transcribe_pcm(b"__fail__".ljust(16, b"\x00"))

    with pytest.raises(vs.SenseVoiceError):
        asyncio.run(scenario())


# ---------------------------------------------------------------------------
# ASRFallback: cloud/local switch, affect supplement, disabled passthrough
# ---------------------------------------------------------------------------


class _FakeWorkerClient:
    """In-process stand-in for SenseVoiceWorkerClient (no subprocess needed)."""

    def __init__(self, *, result=None, error=None, delay: float = 0.0) -> None:
        self._result = result or {
            "text": "local-text",
            "language": "zh",
            "emotion": "sad",
            "events": ["bgm"],
        }
        self._error = error
        self.calls = 0
        self.delay = delay

    async def transcribe_pcm(self, pcm: bytes) -> dict:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self._error is not None:
            raise self._error
        return dict(self._result)

    async def aclose(self) -> None:
        return None


def test_disabled_fallback_is_pure_passthrough_no_local_call() -> None:
    client = _FakeWorkerClient()
    fallback = vs.ASRFallback(enabled=False, client=client, affect_enabled=False)

    async def cloud() -> dict:
        return {"text": "cloud-text", "emotion": None}

    result = asyncio.run(fallback.transcribe(b"pcm", cloud))
    assert result == {"text": "cloud-text", "emotion": None}
    assert client.calls == 0
    assert fallback.last_engine == "cloud"
    assert fallback.fallback_count == 0


def test_missing_client_forces_disabled_even_if_requested() -> None:
    fallback = vs.ASRFallback(enabled=True, client=None, affect_enabled=True)
    assert fallback.enabled is False
    assert fallback.affect_enabled is False


def test_cloud_success_never_calls_local_when_affect_off() -> None:
    client = _FakeWorkerClient()
    fallback = vs.ASRFallback(enabled=True, client=client, timeout=5.0)

    async def cloud() -> dict:
        return {"text": "cloud-text", "emotion": None}

    result = asyncio.run(fallback.transcribe(b"pcm", cloud))
    assert result == {"text": "cloud-text", "emotion": None}
    assert client.calls == 0
    assert fallback.last_engine == "cloud"


def test_cloud_failure_falls_back_to_local_and_counts_it() -> None:
    client = _FakeWorkerClient()
    fallback = vs.ASRFallback(enabled=True, client=client, timeout=5.0)

    async def cloud() -> dict:
        raise RuntimeError("cloud_down")

    result = asyncio.run(fallback.transcribe(b"pcm", cloud))
    assert result["text"] == "local-text"
    assert client.calls == 1
    assert fallback.last_engine == "local"
    assert fallback.fallback_count == 1


def test_cloud_timeout_falls_back_to_local() -> None:
    client = _FakeWorkerClient()
    fallback = vs.ASRFallback(enabled=True, client=client, timeout=0.05)

    async def cloud() -> dict:
        await asyncio.sleep(10)
        return {"text": "too-slow"}

    result = asyncio.run(fallback.transcribe(b"pcm", cloud))
    assert result["text"] == "local-text"
    assert fallback.last_engine == "local"
    assert fallback.fallback_count == 1


def test_cloud_and_local_both_fail_raises_original_cloud_error() -> None:
    client = _FakeWorkerClient(error=RuntimeError("local_down"))
    fallback = vs.ASRFallback(enabled=True, client=client, timeout=5.0)

    async def cloud() -> dict:
        raise RuntimeError("cloud_down")

    with pytest.raises(RuntimeError, match="cloud_down"):
        asyncio.run(fallback.transcribe(b"pcm", cloud))
    assert fallback.last_engine == "cloud"
    assert fallback.fallback_count == 0


def test_disabled_fallback_propagates_cloud_failure_unchanged() -> None:
    # Model/deps missing: ASRFallback must not add a timeout or alter the
    # exception that a cloud failure raises -- behavior identical to before
    # this feature existed.
    fallback = vs.ASRFallback(enabled=False, client=None)

    async def cloud() -> dict:
        raise RuntimeError("cloud_down_specific_message")

    with pytest.raises(RuntimeError, match="cloud_down_specific_message"):
        asyncio.run(fallback.transcribe(b"pcm", cloud))


def test_affect_supplement_merges_emotion_and_events_without_touching_text() -> None:
    client = _FakeWorkerClient(
        result={"text": "ignored", "language": "en", "emotion": "sad", "events": ["bgm"]}
    )
    fallback = vs.ASRFallback(enabled=False, client=client, affect_enabled=True)

    async def cloud() -> dict:
        return {"text": "cloud-text", "language": "zh", "emotion": None, "events": None}

    result = asyncio.run(fallback.transcribe(b"pcm", cloud))
    assert result["text"] == "cloud-text"  # never replaced by the local text
    assert result["language"] == "zh"  # never replaced either
    assert result["emotion"] == "sad"  # borrowed from local since cloud had none
    assert result["events"] == ["bgm"]
    assert client.calls == 1


def test_affect_supplement_never_overrides_a_known_cloud_emotion() -> None:
    client = _FakeWorkerClient(result={"text": "ignored", "emotion": "angry", "events": []})
    fallback = vs.ASRFallback(enabled=False, client=client, affect_enabled=True)

    async def cloud() -> dict:
        return {"text": "cloud-text", "emotion": "happy"}

    result = asyncio.run(fallback.transcribe(b"pcm", cloud))
    assert result["emotion"] == "happy"


def test_affect_supplement_failure_does_not_break_the_cloud_result() -> None:
    client = _FakeWorkerClient(error=RuntimeError("local_down"))
    fallback = vs.ASRFallback(enabled=False, client=client, affect_enabled=True)

    async def cloud() -> dict:
        return {"text": "cloud-text", "emotion": None}

    result = asyncio.run(fallback.transcribe(b"pcm", cloud))
    assert result == {"text": "cloud-text", "emotion": None}


def test_affect_supplement_runs_concurrently_with_cloud_not_after() -> None:
    # The local worker takes noticeably longer than the cloud call; if the
    # affect supplement were sequential (after cloud returns) the total
    # would be roughly cloud+local. Running them concurrently keeps the
    # total close to max(cloud, local), which this bounds deterministically
    # (strictly less than the sum) rather than asserting an exact duration.
    client = _FakeWorkerClient(delay=0.2)
    fallback = vs.ASRFallback(enabled=False, client=client, affect_enabled=True)

    async def cloud() -> dict:
        await asyncio.sleep(0.2)
        return {"text": "cloud-text", "emotion": None}

    async def scenario() -> float:
        started = time.monotonic()
        await fallback.transcribe(b"pcm", cloud)
        return time.monotonic() - started

    elapsed = asyncio.run(scenario())
    assert elapsed < 0.35, elapsed  # well under the 0.4s sequential sum


def test_fallback_decision_never_blocks_the_event_loop() -> None:
    # Deterministic, not timing-sensitive: a ticker task must keep advancing
    # while ASRFallback awaits a (slow, but cooperatively-async) cloud call
    # and local worker, proving neither is a blocking call on this thread.
    client = _FakeWorkerClient(delay=0.05)
    fallback = vs.ASRFallback(enabled=True, client=client, timeout=5.0)
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        for _ in range(10):
            await asyncio.sleep(0.01)
            ticks += 1

    async def cloud() -> dict:
        raise RuntimeError("cloud_down")

    async def scenario() -> None:
        await asyncio.gather(fallback.transcribe(b"pcm", cloud), ticker())

    asyncio.run(scenario())
    assert ticks == 10


# ---------------------------------------------------------------------------
# Regression guards for the two review findings: the affect timeout must stay a
# real bound, and a cancelled affect task must never abort the local fallback.
# ---------------------------------------------------------------------------


def test_affect_timeout_bounds_the_supplement_instead_of_blocking() -> None:
    """Without a bounded wait the local decode would delay the cloud answer."""
    client = _FakeWorkerClient(delay=2.0)
    fallback = vs.ASRFallback(enabled=False, client=client, affect_enabled=True, affect_timeout=0.1)

    async def cloud() -> dict:
        return {"text": "cloud-text", "emotion": None}

    started = time.monotonic()
    result = asyncio.run(fallback.transcribe(b"pcm", cloud))
    elapsed = time.monotonic() - started
    assert elapsed < 0.5, f"affect supplement blocked the cloud result for {elapsed:.2f}s"
    assert result["text"] == "cloud-text"
    assert result.get("emotion") is None  # dropped, never a half-applied result
    assert fallback.affect_timeouts == 1


def test_cancelled_affect_task_does_not_abort_the_local_fallback() -> None:
    """CancelledError is a BaseException; suppressing only Exception skips the fallback."""
    started = asyncio.Event()
    calls = {"affect": 0, "fallback": 0}

    class _TwoFace:
        async def transcribe_pcm(self, pcm: bytes) -> dict:
            if calls["affect"] == 0 and calls["fallback"] == 0:
                calls["affect"] += 1
                started.set()
                await asyncio.sleep(30.0)  # only a cancellation ends this
                return {"text": "never"}  # pragma: no cover
            calls["fallback"] += 1
            return {"text": "local-text", "emotion": "sad"}

        async def aclose(self) -> None:
            return None

    fallback = vs.ASRFallback(
        enabled=True, client=_TwoFace(), affect_enabled=True, affect_timeout=30.0, timeout=5.0
    )

    async def cloud() -> dict:
        # Let the affect supplement genuinely start, then fail the cloud call so
        # the fallback path has to cancel it.
        await asyncio.wait_for(started.wait(), timeout=5.0)
        raise RuntimeError("cloud_down")

    result = asyncio.run(asyncio.wait_for(fallback.transcribe(b"pcm", cloud), timeout=10.0))
    assert result["text"] == "local-text"
    assert fallback.last_engine == "local"
    assert fallback.fallback_success == 1
    assert calls == {"affect": 1, "fallback": 1}
