"""Resident gateway security, listener and brain error contracts (no cloud)."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import voice_gateway as vg

TOKEN = "fixture-service-token-not-a-cloud-key"


def test_token_file_requires_exact_private_owned_regular_file(tmp_path):
    token_file = tmp_path / "gateway.token"
    token_file.write_text(TOKEN + "\n")
    token_file.chmod(0o600)
    assert vg.read_gateway_token(token_file) == TOKEN
    for mode in (0o644, 0o400, 0o700, 0o660):
        token_file.chmod(mode)
        with pytest.raises(PermissionError):
            vg.read_gateway_token(token_file)
    token_file.chmod(0o600)
    with patch.object(vg.os, "getuid", return_value=os.getuid() + 1):
        with pytest.raises(PermissionError):
            vg.read_gateway_token(token_file)
    link = tmp_path / "link"
    link.symlink_to(token_file)
    with pytest.raises((PermissionError, OSError)):
        vg.read_gateway_token(link)
    token_file.write_text(TOKEN + "\nsecond-line")
    with pytest.raises(ValueError):
        vg.read_gateway_token(token_file)


def test_en0_address_discovery_is_explicit_and_safe():
    with patch.object(vg.subprocess, "run", return_value=SimpleNamespace(stdout="192.168.1.5\n")):
        assert vg.configured_bind_hosts() == ("127.0.0.1", "100.64.0.1", "192.168.1.5")
    for address in ("0.0.0.0", "8.8.8.8", "not-an-address", ""):
        with patch.object(vg.subprocess, "run", return_value=SimpleNamespace(stdout=address)):
            assert vg.configured_bind_hosts() == (vg.HOST, vg.TAILSCALE_HOST)


def test_lan_requires_token_and_arbitrary_private_hosts_rejected():
    async def reply(text):
        return text

    with patch.object(vg, "en0_address", return_value="192.168.1.5"):
        with pytest.raises(ValueError):
            vg.VoiceGateway(None, reply, bind_hosts=("192.168.1.5",))
        vg.VoiceGateway(None, reply, bind_hosts=("192.168.1.5",), token=TOKEN)
        with pytest.raises(ValueError):
            vg.VoiceGateway(None, reply, bind_hosts=("192.168.99.99",), token=TOKEN)


def test_unavailable_optional_address_keeps_loopback_running():
    import asyncio

    async def check():
        async def reply(text):
            return text

        with patch.object(vg, "en0_address", return_value=vg.LAN_HOST):
            app = vg.VoiceGateway(None, reply, token=TOKEN, bind_hosts=(vg.HOST, vg.LAN_HOST))
        original_serve = vg.serve

        async def fake_serve(handler, host, port, **kwargs):
            if host == vg.LAN_HOST:
                raise OSError("fixture unavailable")
            return await original_serve(handler, host, port, **kwargs)

        with patch.object(vg, "serve", side_effect=fake_serve):
            async with app.serve(port=0) as server:
                assert server.sockets[0].getsockname()[0] == vg.HOST
                assert app.listening_hosts == (vg.HOST,)
        await app.close()

    asyncio.run(check())


@pytest.mark.parametrize(
    "state,status,code",
    [
        ("provider_rejected", 402, "brain_provider_rejected"),
        ("dispatched_unknown", None, "brain_outcome_unknown"),
    ],
)
def test_brain_result_error_reaches_socket_without_retry_or_tts(state, status, code):
    import asyncio
    import json

    from websockets.asyncio.client import connect

    class Speech:
        async def synthesize(self, text):
            raise AssertionError("must not synthesize a degraded answer")
            yield b""

    async def check():
        brain = vg.LauncherBrain({}, "FAKE-KEY", Path("/unopened-private-data"))
        response = {
            "ok": True,
            "text": "degraded",
            "generation_degraded": True,
            "model_request_state": state,
            "provider_status": status,
        }
        with (
            patch("chat_launcher.launch", return_value=response) as launch,
            patch("chat_launcher.timeline_identity", return_value="timeline-fixture"),
        ):
            app = vg.VoiceGateway(Speech(), brain)
            async with app.serve(port=0) as server:
                url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
                async with connect(url, proxy=None) as ws:
                    await ws.send(
                        json.dumps(
                            {
                                "type": "hello",
                                "device_id": "test",
                                "device_type": "mac",
                                "sample_rate": 16000,
                                "channels": 1,
                                "encoding": "pcm_s16le",
                                "state": {},
                            }
                        )
                    )
                    assert json.loads(await ws.recv())["type"] == "selected"
                    await ws.send(
                        json.dumps({"type": "text", "device_id": "test", "text": "hello"})
                    )
                    assert json.loads(await ws.recv())["role"] == "user"
                    error = json.loads(await asyncio.wait_for(ws.recv(), 3))
                    assert error["code"] == code
                    if state == "provider_rejected":
                        assert error["provider_status"] == 402
                    else:
                        assert "provider_status" not in error
            await app.close()
            assert launch.call_count == 1
            with pytest.raises(
                RuntimeError, match="brain_provider_rejected" if status else "brain_outcome_unknown"
            ):
                brain._reply("second independent fixture")

    asyncio.run(check())


# ---------------------------------------------------------------------------
# FailoverSpeech (VOICE-002): switch, stickiness, no replay, cooldown recovery,
# local back-pressure, empty output
# ---------------------------------------------------------------------------


class _FakeTTS:
    """Scripted TTS provider; each synthesize() call consumes one behaviour."""

    def __init__(self, name: str, *script: str, default: str = "ok") -> None:
        self.provider_name = name
        self.voice = f"{name}-voice"
        self.script = list(script)
        self.default = default
        self.calls = 0

    async def synthesize(self, text):
        self.calls += 1
        mode = self.script.pop(0) if self.script else self.default
        if mode == "fail":
            raise RuntimeError("vendor down")
        if mode == "busy":
            raise vg.SpeechBusyError()
        if mode == "empty":
            return
        if mode == "partial":
            yield f"{self.provider_name}-1".encode()
            raise RuntimeError("vendor dropped mid-sentence")
        yield f"{self.provider_name}-1".encode()
        yield f"{self.provider_name}-2".encode()


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _speak(speech, text="Sir"):
    import asyncio

    async def collect():
        return [chunk async for chunk in speech.synthesize(text)]

    return asyncio.run(collect())


def test_failover_switches_to_backup_when_primary_fails_before_audio():
    primary, backup = _FakeTTS("volcengine", "fail"), _FakeTTS("bailian")
    speech = vg.FailoverSpeech((primary, backup), clock=_Clock())
    assert _speak(speech) == [b"bailian-1", b"bailian-2"]
    assert speech.active is backup
    assert speech.active_name == "bailian"
    assert speech.voice == "bailian-voice"
    assert speech.failovers_total == 1


def test_failover_is_sticky_until_the_primary_cooldown_expires():
    clock = _Clock()
    primary, backup = _FakeTTS("volcengine", "fail"), _FakeTTS("bailian")
    speech = vg.FailoverSpeech((primary, backup), cooldown=300, clock=clock)
    _speak(speech)
    clock.now += 299
    assert _speak(speech) == [b"bailian-1", b"bailian-2"]
    assert primary.calls == 1  # not retried during the cooldown
    assert speech.failovers_total == 1


def test_failover_half_open_probe_switches_back_after_cooldown():
    clock = _Clock()
    primary, backup = _FakeTTS("volcengine", "fail"), _FakeTTS("bailian")
    speech = vg.FailoverSpeech((primary, backup), cooldown=300, clock=clock)
    _speak(speech)
    clock.now += 300
    assert _speak(speech) == [b"volcengine-1", b"volcengine-2"]
    assert speech.active is primary
    assert backup.calls == 1
    assert speech.failovers_total == 1  # recovery is not a failover


def test_failover_failed_probe_restarts_cooldown_and_stays_on_backup():
    clock = _Clock()
    primary, backup = _FakeTTS("volcengine", "fail", "fail"), _FakeTTS("bailian")
    speech = vg.FailoverSpeech((primary, backup), cooldown=300, clock=clock)
    _speak(speech)
    clock.now += 301
    assert _speak(speech) == [b"bailian-1", b"bailian-2"]  # probe failed, same sentence on backup
    assert primary.calls == 2
    assert speech.active is backup
    clock.now += 100
    _speak(speech)
    assert primary.calls == 2  # new cooldown started at the failed probe
    assert speech.failovers_total == 1


def test_failover_never_replays_a_sentence_that_already_started():
    import asyncio

    primary, backup = _FakeTTS("volcengine", "partial"), _FakeTTS("bailian")
    speech = vg.FailoverSpeech((primary, backup), clock=_Clock())
    received: list[bytes] = []

    async def collect():
        async for chunk in speech.synthesize("Sir"):
            received.append(chunk)

    with pytest.raises(RuntimeError, match="mid-sentence"):
        asyncio.run(collect())
    assert received == [b"volcengine-1"]
    assert backup.calls == 0
    assert speech.active is primary
    assert speech.failovers_total == 0


def test_local_backpressure_is_not_a_vendor_failure():
    primary, backup = _FakeTTS("bailian", "busy"), _FakeTTS("volcengine")
    speech = vg.FailoverSpeech((primary, backup), clock=_Clock())
    with pytest.raises(vg.SpeechBusyError):
        _speak(speech)
    assert backup.calls == 0
    assert speech.active is primary
    assert speech.failovers_total == 0
    assert vg.is_local_backpressure(RuntimeError("other")) is False


def test_bailian_inflight_bound_raises_speech_busy_backpressure():
    import asyncio
    import threading

    speech = vg.BailianSpeech()
    gate = threading.Event()

    def slow_call() -> dict:
        gate.wait(5)
        return {}

    async def scenario():
        blocked = [asyncio.create_task(speech._request(slow_call)) for _ in range(4)]
        await asyncio.sleep(0.05)
        with pytest.raises(vg.SpeechBusyError) as caught:
            await speech._request(lambda: {})
        gate.set()
        await asyncio.gather(*blocked)
        return caught.value

    error = asyncio.run(scenario())
    assert str(error) == "speech_busy"
    assert vg.is_local_backpressure(error)


def test_empty_output_counts_as_failure_and_moves_to_next_candidate():
    primary, backup = _FakeTTS("volcengine", "empty"), _FakeTTS("bailian")
    speech = vg.FailoverSpeech((primary, backup), clock=_Clock())
    assert _speak(speech) == [b"bailian-1", b"bailian-2"]
    assert speech.active is backup


def test_all_candidates_failing_raises_last_error_and_keeps_cursor():
    primary = _FakeTTS("volcengine", default="fail")
    backup = _FakeTTS("bailian", default="empty")
    speech = vg.FailoverSpeech((primary, backup), clock=_Clock())
    with pytest.raises(RuntimeError, match="tts_empty"):
        _speak(speech)
    assert speech.active is primary
    assert speech.failovers_total == 0


def test_failover_create_stream_follows_active_and_yields_to_primary_probe():
    clock = _Clock()

    class StreamingBackup(_FakeTTS):
        def create_stream(self):
            return "stream-object"

    primary = _FakeTTS("volcengine", "fail")
    backup = StreamingBackup("bailian")
    speech = vg.FailoverSpeech((primary, backup), cooldown=300, clock=clock)
    # Primary (Volcengine) has no PCM path: no factory, so speak() stays on MP3
    # without logging a spurious tts_fallback.
    assert getattr(speech, "create_stream", None) is None
    _speak(speech)
    factory = getattr(speech, "create_stream", None)
    assert factory is not None and factory() == "stream-object"
    clock.now += 300
    # Probe due: route through synthesize() so the primary is actually retried.
    assert getattr(speech, "create_stream", None) is None


def test_build_speech_wraps_primary_and_backup_in_failover(monkeypatch):
    class FakeVolc(_FakeTTS):
        def __init__(self, *, asr_fallback=None) -> None:
            super().__init__("volcengine")
            self.asr_fallback = asr_fallback

    class FakeBailian(_FakeTTS):
        def __init__(self, *, asr_fallback=None) -> None:
            super().__init__("bailian")
            self.asr_fallback = asr_fallback

    monkeypatch.setattr(vg, "VolcengineBailianSpeech", FakeVolc)
    monkeypatch.setattr(vg, "BailianSpeech", FakeBailian)
    speech = vg.build_speech("volcengine")
    assert isinstance(speech, vg.FailoverSpeech)
    assert speech.active_name == "volcengine"
    assert isinstance(vg.build_speech("volcengine", fallback=False), FakeVolc)


def test_build_speech_passes_asr_fallback_to_both_candidates(monkeypatch):
    seen = []

    class FakeVolc(_FakeTTS):
        def __init__(self, *, asr_fallback=None) -> None:
            super().__init__("volcengine")
            seen.append(asr_fallback)

    class FakeBailian(_FakeTTS):
        def __init__(self, *, asr_fallback=None) -> None:
            super().__init__("bailian")
            seen.append(asr_fallback)

    monkeypatch.setattr(vg, "VolcengineBailianSpeech", FakeVolc)
    monkeypatch.setattr(vg, "BailianSpeech", FakeBailian)
    marker = object()
    vg.build_speech("volcengine", asr_fallback=marker)
    assert seen == [marker, marker]


# ---------------------------------------------------------------------------
# Gateway visibility: provider_result through FailoverSpeech, status fields
# ---------------------------------------------------------------------------


async def _echo(text):
    return text


def test_provider_result_tracks_bailian_key_through_failover_wrapper(tmp_path):
    class KeyError_(RuntimeError):
        code = "invalid_key"

    bailian = vg.BailianSpeech()
    other = _FakeTTS("volcengine")
    speech = vg.FailoverSpeech((bailian, other), clock=_Clock())
    app = vg.VoiceGateway(speech, _echo, status_root=tmp_path)
    app.provider_result(KeyError_("invalid"))
    assert app.bailian_key_valid is False
    app.provider_result(None)
    assert app.bailian_key_valid is True
    speech._cursor = 1  # now serving from the non-Bailian backup
    app.provider_result(KeyError_("invalid"))
    assert app.bailian_key_valid is True


def test_local_asr_fallback_downgrades_the_cloud_key_state(tmp_path):
    """A local fallback proves the cloud call failed: the key is no longer "valid"."""

    class _Fallback:
        last_engine = "cloud"
        fallback_count = 0
        fallback_attempts = 0
        fallback_success = 0
        fallback_failures = 0
        affect_timeouts = 0
        affect_dropped = 0

    bailian = vg.BailianSpeech()
    app = vg.VoiceGateway(bailian, _echo, status_root=tmp_path)
    app.asr_fallback = _Fallback()
    app.provider_result(None)
    assert app.bailian_key_valid is True
    app.asr_fallback.last_engine = "local"
    app.provider_result(vg._ProviderError("asr_fallback_local"))
    assert app.bailian_key_valid is False


def test_gateway_status_exposes_tts_active_failovers_and_timbre(tmp_path):
    class Volc(_FakeTTS):
        timbre_applied = True

    primary, backup = Volc("volcengine", "fail"), _FakeTTS("bailian")
    speech = vg.FailoverSpeech((primary, backup), clock=_Clock())
    app = vg.VoiceGateway(speech, _echo, status_root=tmp_path)
    app.publish_status()
    status = vg.read_gateway_status(tmp_path)
    assert status["tts_active"] == "volcengine"
    assert status["tts_failovers"] == 0
    assert status["timbre_applied"] is True
    _speak(speech)
    app.publish_status()
    status = vg.read_gateway_status(tmp_path)
    assert status["tts_active"] == "bailian"
    assert status["tts_failovers"] == 1
    assert status["timbre_applied"] is False
    raw = (tmp_path / "gateway-status.json").read_text()
    assert "key" not in raw.replace("bailian_key_valid", "")


def test_preflight_logs_volcengine_key_reason_without_path(tmp_path, monkeypatch, caplog):
    import asyncio
    import logging

    import voice_volcengine as vv

    key_path = tmp_path / "volcengine.key"
    key_path.write_text("SECRET-FIXTURE-KEY\n")
    key_path.chmod(0o644)
    monkeypatch.setattr(vv, "DEFAULT_KEY_PATH", key_path)
    monkeypatch.setenv(vv.DEFAULT_KEY_ENV, "ENV-FIXTURE-KEY")
    monkeypatch.setenv(vv.FFMPEG_ENV, "/no/such/ffmpeg")
    vv.reset_ffmpeg_cache()
    try:
        with caplog.at_level(logging.INFO, logger="jarvis.voice_gateway"):
            asyncio.run(vg.preflight_volcengine())
    finally:
        vv.reset_ffmpeg_cache()
    assert "volcengine_key_unavailable reason=key_file_unsafe" in caplog.text
    assert "ffmpeg=missing" in caplog.text
    assert "timbre_fx mode=" in caplog.text
    for secret in ("SECRET-FIXTURE-KEY", "ENV-FIXTURE-KEY", str(tmp_path)):
        assert secret not in caplog.text


def test_speak_over_socket_fails_over_without_tts_fallback_noise(caplog):
    import asyncio
    import base64
    import json
    import logging

    from websockets.asyncio.client import connect

    primary, backup = _FakeTTS("volcengine", "fail"), _FakeTTS("bailian")
    speech = vg.FailoverSpeech((primary, backup), clock=_Clock())

    async def check():
        app = vg.VoiceGateway(speech, _echo)
        async with app.serve(port=0) as server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            async with connect(url, proxy=None) as ws:
                await ws.send(
                    json.dumps(
                        {
                            "type": "hello",
                            "device_id": "test",
                            "device_type": "mac",
                            "sample_rate": 16000,
                            "channels": 1,
                            "encoding": "pcm_s16le",
                            "state": {},
                        }
                    )
                )
                assert json.loads(await ws.recv())["type"] == "selected"
                await ws.send(json.dumps({"type": "text", "device_id": "test", "text": "hi"}))
                audio = b""
                while True:
                    message = json.loads(await asyncio.wait_for(ws.recv(), 3))
                    assert message.get("type") != "error", message
                    if message.get("type") == "audio":
                        if message["final"]:
                            break
                        audio += base64.b64decode(message["data"])
        await app.close()
        return audio

    with caplog.at_level(logging.INFO, logger="jarvis.voice_gateway"):
        audio = asyncio.run(check())
    assert audio == b"bailian-1bailian-2"
    assert "tts_failover from=volcengine to=bailian" in caplog.text
    assert "tts_fallback " not in caplog.text


# ---------------------------------------------------------------------------
# FailoverSpeech deadlines: half-open probe first-chunk deadline, caller
# deadline vs user interrupt, success committed before the first chunk.
# Hanging providers wait on an Event nobody sets, so outcomes never depend on
# how long anything took.
# ---------------------------------------------------------------------------


class _HangingTTS:
    """Never produces audio until released; records that it was cancelled."""

    def __init__(self, name: str = "volcengine") -> None:
        import asyncio

        self.provider_name = name
        self.voice = f"{name}-voice"
        self.calls = 0
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.hang = True

    async def synthesize(self, text):
        import asyncio

        self.calls += 1
        if not self.hang:
            yield f"{self.provider_name}-1".encode()
            return
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        yield b"never"


def _failed_over(primary, backup, clock, **kwargs):
    """A FailoverSpeech already serving from the backup, primary probe due."""
    speech = vg.FailoverSpeech((primary, backup), cooldown=300, clock=clock, **kwargs)
    speech._cursor = 1
    speech._primary_retry_at = clock.now
    return speech


def test_half_open_probe_has_a_first_chunk_deadline_then_uses_backup():
    import asyncio

    clock = _Clock()
    primary, backup = _HangingTTS(), _FakeTTS("bailian")
    speech = _failed_over(primary, backup, clock, probe_timeout=0.01)

    async def scenario():
        async with asyncio.timeout(10):  # safety net only; the probe deadline must fire
            return [chunk async for chunk in speech.synthesize("Sir")]

    assert asyncio.run(scenario()) == [b"bailian-1", b"bailian-2"]
    assert primary.calls == 1 and primary.cancelled.is_set()
    assert speech.active is backup
    assert speech._primary_retry_at == clock.now + 300  # failed probe restarts the cooldown
    clock.now += 100
    assert _speak(speech) == [b"bailian-1", b"bailian-2"]
    assert primary.calls == 1


def test_probe_deadline_comes_from_the_candidate_and_not_from_normal_sentences():
    import asyncio

    class Declared(_HangingTTS):
        probe_first_chunk_timeout = 0.01

    clock = _Clock()
    primary, backup = Declared(), _FakeTTS("bailian")
    # Default deadline far beyond the safety net: only the candidate's own value can fire.
    speech = _failed_over(primary, backup, clock, probe_timeout=3600)

    async def probe():
        async with asyncio.timeout(10):
            return [chunk async for chunk in speech.synthesize("Sir")]

    assert asyncio.run(probe()) == [b"bailian-1", b"bailian-2"]
    assert primary.cancelled.is_set()

    # Primary active (no probe): a first chunk slower than the probe deadline is fine.
    class Slow(_FakeTTS):
        async def synthesize(self, text):
            await asyncio.sleep(0.05)
            async for chunk in super().synthesize(text):
                yield chunk

    slow = Slow("volcengine")
    normal = vg.FailoverSpeech((slow, _FakeTTS("bailian")), clock=_Clock(), probe_timeout=0.001)
    assert _speak(normal) == [b"volcengine-1", b"volcengine-2"]
    assert normal.active is slow


def test_volcengine_probe_deadline_follows_timbre_mode():
    speech = object.__new__(vg.VolcengineBailianSpeech)
    speech._tts = SimpleNamespace(timbre_mode="jarvis")
    assert speech.probe_first_chunk_timeout == vg.PROBE_FIRST_CHUNK_TIMEOUT_BUFFERED
    assert 4 <= vg.PROBE_FIRST_CHUNK_TIMEOUT_BUFFERED <= 5
    speech._tts = SimpleNamespace(timbre_mode="none")
    assert speech.probe_first_chunk_timeout == vg.PROBE_FIRST_CHUNK_TIMEOUT == 3.0


def test_caller_deadline_before_audio_is_charged_to_the_vendor():
    import asyncio

    primary, backup = _HangingTTS(), _FakeTTS("bailian")
    speech = vg.FailoverSpeech((primary, backup), clock=_Clock())

    async def scenario():
        async with asyncio.timeout(10):
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.01):
                    async for _chunk in speech.synthesize("Sir", interrupted=lambda: False):
                        pass

    asyncio.run(scenario())
    assert primary.cancelled.is_set()
    # Charged: the primary is cooling down, so the next sentence goes straight to the backup.
    assert _speak(speech) == [b"bailian-1", b"bailian-2"]
    assert primary.calls == 1
    assert speech.active is backup
    assert speech.failovers_total == 1


@pytest.mark.parametrize("interrupted", [lambda: True, None])
def test_user_interrupt_before_audio_is_not_a_vendor_failure(interrupted):
    import asyncio

    primary, backup = _HangingTTS(), _FakeTTS("bailian")
    speech = vg.FailoverSpeech((primary, backup), clock=_Clock())

    async def scenario():
        async def consume():
            async for _chunk in speech.synthesize("Sir", interrupted=interrupted):
                pass

        task = asyncio.create_task(consume())
        await asyncio.wait_for(primary.started.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert primary.cancelled.is_set()
    primary.hang = False
    assert _speak(speech) == [b"volcengine-1"]  # still on the primary, no cooldown
    assert backup.calls == 0
    assert speech.failovers_total == 0


def test_successful_probe_switches_back_before_the_first_chunk_leaves():
    import asyncio

    clock = _Clock()
    primary, backup = _FakeTTS("volcengine"), _FakeTTS("bailian")
    speech = _failed_over(primary, backup, clock)

    async def first_chunk_then_abandon():
        iterator = speech.synthesize("Sir")
        chunk = await anext(iterator)
        # The consumer was interrupted after one chunk and never resumes.
        active = speech.active
        await iterator.aclose()
        return chunk, active

    assert asyncio.run(first_chunk_then_abandon()) == (b"volcengine-1", primary)
    clock.now += 1
    assert _speak(speech) == [b"volcengine-1", b"volcengine-2"]
    assert backup.calls == 0


def test_failover_switch_is_committed_even_if_the_sentence_is_interrupted():
    import asyncio

    primary, backup = _FakeTTS("volcengine", "fail"), _FakeTTS("bailian")
    speech = vg.FailoverSpeech((primary, backup), clock=_Clock())

    async def first_chunk_then_abandon():
        iterator = speech.synthesize("Sir")
        chunk = await anext(iterator)
        state = (speech.active, speech.failovers_total)
        await iterator.aclose()
        return chunk, state

    assert asyncio.run(first_chunk_then_abandon()) == (b"bailian-1", (backup, 1))
    assert _speak(speech) == [b"bailian-1", b"bailian-2"]
    assert primary.calls == 1


def _hello(device_id="test"):
    import json

    return json.dumps(
        {
            "type": "hello",
            "device_id": device_id,
            "device_type": "mac",
            "sample_rate": 16000,
            "channels": 1,
            "encoding": "pcm_s16le",
            "state": {},
        }
    )


def test_speak_deadline_charges_the_vendor_but_user_interrupt_does_not(monkeypatch):
    import asyncio
    import json

    from websockets.asyncio.client import connect

    async def check(deadline: float, interrupt: bool):
        monkeypatch.setattr(vg, "TTS_SYNTHESIS_TIMEOUT", deadline)
        primary, backup = _HangingTTS(), _FakeTTS("bailian")
        speech = vg.FailoverSpeech((primary, backup), clock=_Clock())
        app = vg.VoiceGateway(speech, _echo)
        async with asyncio.timeout(20), app.serve(port=0) as server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            async with connect(url, proxy=None) as ws:
                await ws.send(_hello())
                assert json.loads(await ws.recv())["type"] == "selected"
                await ws.send(json.dumps({"type": "text", "device_id": "test", "text": "hi"}))
                await primary.started.wait()
                if interrupt:
                    await ws.send(json.dumps({"type": "audio_commit", "device_id": "test"}))
                else:
                    while True:
                        message = json.loads(await ws.recv())
                        if message.get("type") == "error":
                            assert message["code"] == "tts_failed"
                            break
                await primary.cancelled.wait()
        await app.close()
        return speech

    timed_out = asyncio.run(check(0.05, interrupt=False))
    assert timed_out._primary_retry_at > 0  # charged: primary cooling down
    assert timed_out.active_name == "bailian"  # next sentence does not hang on it again
    interrupted = asyncio.run(check(3600, interrupt=True))
    assert interrupted._primary_retry_at == 0  # user interrupt is not a vendor fault
    assert interrupted.active_name == "volcengine"


# ---------------------------------------------------------------------------
# rebind: explicit opt-in LAN rediscovery, replacement and backoff
# ---------------------------------------------------------------------------


class _FakeServer:
    def __init__(self, host: str) -> None:
        self.host = host
        self.closed = False
        self.sockets: list[object] = []

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


def _lan_app(monkeypatch, *, allow_lan=True, platform="darwin", token=TOKEN):
    monkeypatch.setattr(vg.sys, "platform", platform)
    with patch.object(vg, "en0_address", return_value=None):
        app = vg.VoiceGateway(None, _echo, token=token, bind_hosts=(vg.HOST,), allow_lan=allow_lan)
    bound: list[str] = []

    async def fake_bind(host, port):
        bound.append(host)
        return _FakeServer(host)

    monkeypatch.setattr(app, "_bind", fake_bind)
    return app, bound


def test_rebind_discovers_a_lan_address_that_appeared_after_start(monkeypatch):
    import asyncio

    app, bound = _lan_app(monkeypatch)
    servers: dict = {vg.HOST: _FakeServer(vg.HOST)}
    with patch.object(vg, "en0_address", return_value="192.168.1.77"):
        asyncio.run(app.rebind_cycle(0, servers))
    assert app.bind_hosts == (vg.HOST, "192.168.1.77")
    assert app.listening_hosts == (vg.HOST, "192.168.1.77")
    assert bound == ["192.168.1.77"]


def test_rebind_replaces_a_stale_lan_address_instead_of_accumulating(monkeypatch):
    import asyncio

    app, bound = _lan_app(monkeypatch)
    servers: dict = {vg.HOST: _FakeServer(vg.HOST)}
    with patch.object(vg, "en0_address", return_value="192.168.1.77"):
        asyncio.run(app.rebind_cycle(0, servers))
    old = servers["192.168.1.77"]
    assert bound == ["192.168.1.77"]
    with patch.object(vg, "en0_address", return_value="192.168.1.88"):
        asyncio.run(app.rebind_cycle(0, servers))
    assert app.bind_hosts == (vg.HOST, "192.168.1.88")
    assert app.listening_hosts == (vg.HOST, "192.168.1.88")
    assert bound == ["192.168.1.77", "192.168.1.88"]
    assert old.closed is True
    assert "192.168.1.77" not in servers
    # Wi-Fi down (no address): nothing is torn down or added.
    with patch.object(vg, "en0_address", return_value=None):
        asyncio.run(app.rebind_cycle(0, servers))
    assert app.bind_hosts == (vg.HOST, "192.168.1.88")


@pytest.mark.parametrize(
    "allow_lan,platform,token",
    [(False, "darwin", TOKEN), (True, "linux", TOKEN), (True, "darwin", None)],
)
def test_rebind_lan_discovery_needs_opt_in_macos_and_token(monkeypatch, allow_lan, platform, token):
    import asyncio

    app, bound = _lan_app(monkeypatch, allow_lan=allow_lan, platform=platform, token=token)
    probe = patch.object(vg, "en0_address", return_value="192.168.1.77")
    with probe as en0:
        asyncio.run(app.rebind_cycle(0, {vg.HOST: _FakeServer(vg.HOST)}))
    assert en0.call_count == 0
    assert app.bind_hosts == (vg.HOST,)
    assert bound == []


def test_rebind_failures_back_off_exponentially(monkeypatch):
    import asyncio

    with patch.object(vg, "en0_address", return_value=vg.LAN_HOST):
        app = vg.VoiceGateway(None, _echo, token=TOKEN, bind_hosts=(vg.HOST, vg.LAN_HOST))
    app.listening_hosts = (vg.HOST,)
    attempts: list[float] = []
    now = [5000.0]
    monkeypatch.setattr(vg.time, "monotonic", lambda: now[0])

    async def failing_bind(host, port):
        attempts.append(now[0])
        raise OSError("address not available")

    monkeypatch.setattr(app, "_bind", failing_bind)
    servers: dict = {vg.HOST: _FakeServer(vg.HOST)}
    for _ in range(6):  # cycles every 10 s; retry delays grow 10 s -> 20 s -> 40 s
        asyncio.run(app.rebind_cycle(0, servers))
        now[0] += 10
    assert attempts == [5000.0, 5010.0, 5030.0]
    assert app._rebind_retry_at[vg.LAN_HOST] == 5030.0 + 40.0
