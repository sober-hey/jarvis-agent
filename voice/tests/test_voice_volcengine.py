"""Offline tests for the default production TTS adapter.

Covers the two areas the audit (docs/reports/AUDIT_COWORK_20261023/06_voice.md
VOICE-003) found with zero coverage: credential reading (`_read_key`) and the
`timbre_fx` metallic post-process (`_run_timbre`/`apply_jarvis_timbre`,
`_read_timbre_mode`, ffmpeg resolution, `_synthesize_segment` wiring). A small
`_build`/`_parse` frame round-trip is included too since the protocol layer had
no coverage either. Never opens a real socket, reads a real credential or calls
a real vendor. Tests needing the real ffmpeg binary skip when it is absent.
"""

from __future__ import annotations

import array
import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
import voice_volcengine as vv

REAL_FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(REAL_FFMPEG is None, reason="real ffmpeg not installed")


@pytest.fixture(autouse=True)
def _isolated_ffmpeg_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(vv.FFMPEG_ENV, raising=False)
    monkeypatch.setattr(vv, "_last_timbre_warning_at", 0.0)
    vv.reset_ffmpeg_cache()
    yield
    vv.reset_ffmpeg_cache()


# ---------------------------------------------------------------------------
# Frame build/parse round trip
# ---------------------------------------------------------------------------


def test_build_parse_round_trip_preserves_event_and_payload() -> None:
    # _parse() is only ever called on bytes received FROM the server (the
    # client never parses its own outgoing frames), so its session-id skip
    # logic only applies to _MT_SERVER_* types -- this matches that shape.
    frame = vv._build(vv._MT_CLIENT_FULL, 200, b'{"text":"hello"}')
    mt, event, payload = vv._parse(frame)
    assert mt == vv._MT_CLIENT_FULL
    assert event == 200
    assert payload == b'{"text":"hello"}'


def test_parse_skips_server_session_id_before_payload() -> None:
    frame = vv._build(vv._MT_SERVER_FULL, 150, b'{"ok":true}', session="sess-1")
    mt, event, payload = vv._parse(frame)
    assert mt == vv._MT_SERVER_FULL
    assert event == 150
    assert payload == b'{"ok":true}'


def test_parse_rejects_truncated_frame_without_raising() -> None:
    mt, event, payload = vv._parse(b"\x11")
    assert (mt, event, payload) == (-1, None, b"")


# ---------------------------------------------------------------------------
# _read_key: VOICE-003 permission/ownership/symlink validation + priority
# ---------------------------------------------------------------------------


def _write_key_file(path: Path, content: str, mode: int = 0o600) -> None:
    path.write_text(content)
    path.chmod(mode)


def test_read_key_prefers_a_valid_file_over_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_path = tmp_path / "volcengine.key"
    _write_key_file(key_path, "file-key-value\n")
    monkeypatch.setattr(vv, "DEFAULT_KEY_PATH", key_path)
    monkeypatch.setenv(vv.DEFAULT_KEY_ENV, "env-key-value")
    assert vv._read_key() == "file-key-value"
    assert vv.key_preflight() == "ok"


def test_read_key_falls_back_to_environment_only_when_file_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    key_path = tmp_path / "volcengine.key"  # never created
    monkeypatch.setattr(vv, "DEFAULT_KEY_PATH", key_path)
    monkeypatch.setenv(vv.DEFAULT_KEY_ENV, "env-key-value")
    with caplog.at_level(logging.INFO, logger="voice_volcengine"):
        assert vv._read_key() == "env-key-value"
    assert "volcengine_key_source=env" in caplog.text
    assert "env-key-value" not in caplog.text


def test_read_key_raises_key_missing_when_neither_file_nor_env_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_path = tmp_path / "volcengine.key"
    monkeypatch.setattr(vv, "DEFAULT_KEY_PATH", key_path)
    monkeypatch.delenv(vv.DEFAULT_KEY_ENV, raising=False)
    with pytest.raises(vv.VolcengineKeyError) as caught:
        vv._read_key()
    assert caught.value.reason == "key_missing"
    assert isinstance(caught.value, RuntimeError)
    assert vv.key_preflight() == "key_missing"


def test_read_key_rejects_wrong_permissions_even_with_env_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_path = tmp_path / "volcengine.key"
    _write_key_file(key_path, "file-key-value\n", mode=0o644)
    monkeypatch.setattr(vv, "DEFAULT_KEY_PATH", key_path)
    # A present-but-unsafe file must hard-fail, never silently degrade to env:
    # that would defeat the point of validating the file at all.
    monkeypatch.setenv(vv.DEFAULT_KEY_ENV, "env-key-value")
    with pytest.raises(vv.VolcengineKeyError) as caught:
        vv._read_key()
    assert caught.value.reason == "key_file_unsafe"
    assert str(tmp_path) not in str(caught.value)
    assert "file-key-value" not in str(caught.value)
    assert "chmod 600 ~/.jarvis/volcengine.key" in str(caught.value)
    assert vv.key_preflight() == "key_file_unsafe"


@pytest.mark.parametrize("dangling", [False, True])
def test_read_key_rejects_symlink_dangling_or_not_even_with_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dangling: bool
) -> None:
    real = tmp_path / "real.key"
    if not dangling:
        _write_key_file(real, "file-key-value\n")
    link = tmp_path / "volcengine.key"
    link.symlink_to(real)
    monkeypatch.setattr(vv, "DEFAULT_KEY_PATH", link)
    # Previously Path.exists() followed the link: a dangling one counted as
    # "absent" and quietly fell through to the environment variable.
    monkeypatch.setenv(vv.DEFAULT_KEY_ENV, "env-key-value")
    with pytest.raises(vv.VolcengineKeyError) as caught:
        vv._read_key()
    assert caught.value.reason == "key_file_unsafe"


def test_read_key_rejects_wrong_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key_path = tmp_path / "volcengine.key"
    _write_key_file(key_path, "file-key-value\n")
    monkeypatch.setattr(vv, "DEFAULT_KEY_PATH", key_path)
    real_uid = os.getuid()
    monkeypatch.setattr(vv.os, "getuid", lambda: real_uid + 1)
    monkeypatch.delenv(vv.DEFAULT_KEY_ENV, raising=False)
    with pytest.raises(vv.VolcengineKeyError) as caught:
        vv._read_key()
    assert caught.value.reason == "key_file_unsafe"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read mode-000 files")
def test_read_key_reports_unreadable_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key_path = tmp_path / "volcengine.key"
    _write_key_file(key_path, "file-key-value\n", mode=0o000)
    monkeypatch.setattr(vv, "DEFAULT_KEY_PATH", key_path)
    monkeypatch.delenv(vv.DEFAULT_KEY_ENV, raising=False)
    assert vv.key_preflight() == "key_file_unreadable"


def test_read_key_falls_back_to_env_when_file_is_present_but_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_path = tmp_path / "volcengine.key"
    _write_key_file(key_path, "")
    monkeypatch.setattr(vv, "DEFAULT_KEY_PATH", key_path)
    monkeypatch.setenv(vv.DEFAULT_KEY_ENV, "env-key-value")
    assert vv._read_key() == "env-key-value"


# ---------------------------------------------------------------------------
# _read_timbre_mode: voice_config.json timbre_fx, default "none"
# ---------------------------------------------------------------------------


def test_timbre_mode_defaults_to_none_when_config_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(vv, "VOICE_CONFIG_PATH", tmp_path / "missing.json")
    assert vv._read_timbre_mode() == "none"


def test_timbre_mode_defaults_to_none_when_key_absent_from_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "voice_config.json"
    config.write_text(json.dumps({"rate": 1.0}))
    monkeypatch.setattr(vv, "VOICE_CONFIG_PATH", config)
    assert vv._read_timbre_mode() == "none"


def test_timbre_mode_defaults_to_none_on_malformed_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "voice_config.json"
    config.write_text("{not valid json")
    monkeypatch.setattr(vv, "VOICE_CONFIG_PATH", config)
    assert vv._read_timbre_mode() == "none"


def test_timbre_mode_reads_explicit_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "voice_config.json"
    config.write_text(json.dumps({"timbre_fx": "none"}))
    monkeypatch.setattr(vv, "VOICE_CONFIG_PATH", config)
    assert vv._read_timbre_mode() == "none"


def test_timbre_mode_reads_explicit_jarvis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # "jarvis" remains a selectable opt-in effect; only the default changed (Sir
    # asked for the plain Sisi voice by default, not this metallic filter).
    config = tmp_path / "voice_config.json"
    config.write_text(json.dumps({"timbre_fx": "jarvis"}))
    monkeypatch.setattr(vv, "VOICE_CONFIG_PATH", config)
    assert vv._read_timbre_mode() == "jarvis"


def test_timbre_mode_unknown_value_falls_back_to_none_with_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    config = tmp_path / "voice_config.json"
    config.write_text(json.dumps({"timbre_fx": "robotic"}))
    monkeypatch.setattr(vv, "VOICE_CONFIG_PATH", config)
    with caplog.at_level(logging.WARNING, logger="voice_volcengine"):
        assert vv._read_timbre_mode() == "none"
    assert "voice_timbre_unknown_mode" in caplog.text


def test_volcengine_tts_defaults_to_none_timbre_without_a_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(vv, "VOICE_CONFIG_PATH", tmp_path / "missing.json")
    tts = vv.VolcengineTTS()
    assert tts.timbre_mode == "none"
    assert tts.timbre_applied is None


def test_volcengine_tts_explicit_timbre_mode_skips_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "voice_config.json"
    config.write_text(json.dumps({"timbre_fx": "none"}))
    monkeypatch.setattr(vv, "VOICE_CONFIG_PATH", config)
    tts = vv.VolcengineTTS(timbre_mode="jarvis")
    assert tts.timbre_mode == "jarvis"


def test_shipped_voice_config_disables_jarvis_timbre_by_default() -> None:
    config = json.loads(vv.VOICE_CONFIG_PATH.read_text(encoding="utf-8"))
    assert config["timbre_fx"] == "none"


# ---------------------------------------------------------------------------
# ffmpeg resolution: env override -> PATH -> fixed install locations, cached
# ---------------------------------------------------------------------------


def _fake_executable(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


def test_resolve_ffmpeg_env_override_is_exclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _fake_executable(tmp_path / "my-ffmpeg", "exit 0\n")
    monkeypatch.setenv(vv.FFMPEG_ENV, str(fake))
    assert vv.resolve_ffmpeg() == str(fake)
    vv.reset_ffmpeg_cache()
    # An explicit but wrong override means "missing", never a different ffmpeg.
    monkeypatch.setenv(vv.FFMPEG_ENV, str(tmp_path / "no-such-ffmpeg"))
    assert vv.resolve_ffmpeg() is None


def test_resolve_ffmpeg_falls_back_to_fixed_paths_when_path_lacks_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Production launchd PATH has no /opt/homebrew/bin, so which() finds nothing.
    fake = _fake_executable(tmp_path / "ffmpeg", "exit 0\n")
    calls: list[str] = []

    def no_which(name: str) -> str | None:
        calls.append(name)
        return None

    monkeypatch.setattr(vv.shutil, "which", no_which)
    monkeypatch.setattr(vv, "FFMPEG_FALLBACK_PATHS", (str(tmp_path / "absent-ffmpeg"), str(fake)))
    assert vv.resolve_ffmpeg() == str(fake)
    # Cached: later segments must not look the binary up again.
    assert vv.resolve_ffmpeg() == str(fake)
    assert calls == ["ffmpeg"]


def test_resolve_ffmpeg_missing_everywhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vv.shutil, "which", lambda name: None)
    monkeypatch.setattr(vv, "FFMPEG_FALLBACK_PATHS", (str(tmp_path / "absent"),))
    assert vv.resolve_ffmpeg() is None
    assert vv.timbre_runtime_status()[1] is False


def test_fallback_paths_cover_homebrew_and_system_locations() -> None:
    assert vv.FFMPEG_FALLBACK_PATHS == (
        "/opt/homebrew/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
        "/usr/bin/ffmpeg",
    )


# ---------------------------------------------------------------------------
# MP3 frame parsing
# ---------------------------------------------------------------------------


def test_looks_like_mp3_requires_frame_sync_not_just_id3_magic() -> None:
    assert not vv.looks_like_mp3(b"")
    assert not vv.looks_like_mp3(b"ID3" + b"\x00" * 64)
    assert not vv.looks_like_mp3(b"not audio at all")
    # MPEG-2 Layer III, 64 kbps, 24 kHz, mono: FF F3 84 C4
    frame = b"\xff\xf3\x84\xc4" + b"\x00" * 188
    assert vv._mp3_stream_info(frame) == (24000, 1, 64)
    assert vv.looks_like_mp3(frame + frame)
    # Valid first header but garbage where the next frame must start.
    assert not vv.looks_like_mp3(frame + b"\x00" * 8)


# ---------------------------------------------------------------------------
# Real ffmpeg: loudness, encoding parameters, concatenation
# ---------------------------------------------------------------------------


def _ffmpeg_mp3(tmp_path: Path, name: str, source: str, *, extra_af: str | None = None) -> bytes:
    """Generate a test MP3 with the real ffmpeg (24 kHz mono 64k, default ID3v2 tag)."""
    assert REAL_FFMPEG is not None
    out = tmp_path / name
    argv = [REAL_FFMPEG, "-y", "-v", "error", "-f", "lavfi", "-i", source]
    if extra_af:
        argv += ["-af", extra_af]
    argv += ["-ar", "24000", "-ac", "1", "-c:a", "libmp3lame", "-b:a", "64k", str(out)]
    subprocess.run(argv, check=True, timeout=30)
    return out.read_bytes()


def _speech_like_mp3(tmp_path: Path, name: str = "speech.mp3", seed: int = 3) -> bytes:
    # Pink noise amplitude-modulated at a ~4 Hz syllable rate, peaks near -2 dBFS.
    return _ffmpeg_mp3(
        tmp_path,
        name,
        f"anoisesrc=color=pink:amplitude=0.6:duration=3:seed={seed}",
        extra_af="volume='0.5+0.5*sin(2*PI*4*t)':eval=frame",
    )


def _integrated_lufs(tmp_path: Path, data: bytes, name: str) -> float:
    assert REAL_FFMPEG is not None
    path = tmp_path / name
    path.write_bytes(data)
    result = subprocess.run(
        [REAL_FFMPEG, "-nostdin", "-hide_banner", "-i", str(path)]
        + ["-af", "ebur128", "-f", "null", "-"],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    matches = re.findall(r"I:\s+(-?[\d.]+) LUFS", result.stderr)
    assert matches, result.stderr[-500:]
    return float(matches[-1])


@needs_ffmpeg
def test_jarvis_timbre_keeps_loudness_within_3_db(tmp_path: Path) -> None:
    source = _speech_like_mp3(tmp_path)
    processed = asyncio.run(vv._run_timbre(source))
    assert processed is not None
    before = _integrated_lufs(tmp_path, source, "before.mp3")
    after = _integrated_lufs(tmp_path, processed, "after.mp3")
    # Without the +13 dB make-up gain the aecho/chorus dry gains drop ~12-13 LU.
    assert abs(after - before) <= 3.0, (before, after)


@needs_ffmpeg
def test_jarvis_timbre_output_keeps_format_and_has_no_id3(tmp_path: Path) -> None:
    source = _speech_like_mp3(tmp_path)
    assert source.startswith(b"ID3")  # ffmpeg's default muxer writes an ID3v2 tag
    processed = asyncio.run(vv.apply_jarvis_timbre(source))
    assert processed != source
    assert not processed.startswith(b"ID3")
    assert processed[0] == 0xFF and processed[1] & 0xE0 == 0xE0
    assert vv._mp3_stream_info(processed) == vv._mp3_stream_info(source) == (24000, 1, 64)


@needs_ffmpeg
def test_processed_segments_concatenate_without_decode_errors(tmp_path: Path) -> None:
    assert REAL_FFMPEG is not None
    first = asyncio.run(vv.apply_jarvis_timbre(_speech_like_mp3(tmp_path, "a.mp3", seed=1)))
    second = asyncio.run(vv.apply_jarvis_timbre(_speech_like_mp3(tmp_path, "b.mp3", seed=2)))
    joined = tmp_path / "joined.mp3"
    joined.write_bytes(first + second)
    result = subprocess.run(
        [REAL_FFMPEG, "-nostdin", "-v", "error", "-i", str(joined), "-f", "null", "-"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0
    assert result.stderr.strip() == ""


def _decode(data: bytes, *, as_float: bool) -> list[float]:
    """Decode MP3 bytes to mono PCM with the real ffmpeg: float32 (1.0 = full scale) or int16."""
    assert REAL_FFMPEG is not None
    result = subprocess.run(
        [REAL_FFMPEG, "-nostdin", "-v", "error", "-f", "mp3", "-i", "pipe:0"]
        + ["-f", "f32le" if as_float else "s16le", "-ac", "1", "pipe:1"],
        input=data,
        capture_output=True,
        timeout=30,
        check=True,
    )
    raw: bytes = result.stdout
    if as_float:
        floats = array.array("f")
        floats.frombytes(raw[: len(raw) // 4 * 4])
        values = [float(sample) for sample in floats]
    else:
        ints = array.array("h")
        ints.frombytes(raw[: len(raw) // 2 * 2])
        values = [float(sample) for sample in ints]
    assert values
    return values


@needs_ffmpeg
@pytest.mark.parametrize(
    "source",
    [
        "aevalsrc='0.89*sin(2*PI*1000*t)':d=3:s=24000",
        "aevalsrc='0.89*sin(2*PI*(100+1000*t)*t)':d=3:s=24000",  # 100 Hz - 6 kHz sweep
    ],
    ids=["sine1k", "sweep"],
)
def test_loud_input_is_peak_limited_without_clipping(tmp_path: Path, source: str) -> None:
    # Peak -1 dBFS input; the +13 dB make-up gain pushes it far past full scale,
    # so without alimiter this clips thousands of samples.
    loud = _ffmpeg_mp3(tmp_path, "loud.mp3", source)
    processed = asyncio.run(vv._run_timbre(loud))
    assert processed is not None
    peak = max(abs(sample) for sample in _decode(processed, as_float=True))
    assert peak <= 1.0, peak  # <= 0 dBFS
    full_scale = sum(
        1 for sample in _decode(processed, as_float=False) if sample >= 32767 or sample <= -32768
    )
    assert full_scale == 0


def _first_frame_is_vbr_tag(data: bytes) -> bool:
    offset = vv._id3v2_size(data)
    header = vv._mp3_frame_header(data, offset)
    assert header is not None
    return vv._is_vbr_tag_frame(data, offset, header[3])


@needs_ffmpeg
def test_jarvis_timbre_output_has_no_xing_or_info_frame(tmp_path: Path) -> None:
    source = _speech_like_mp3(tmp_path)
    assert _first_frame_is_vbr_tag(source)  # ffmpeg writes an Info frame to seekable files
    processed = asyncio.run(vv._run_timbre(source))
    assert processed is not None
    assert not _first_frame_is_vbr_tag(processed)
    # ffmpeg 4.4 already skips the Xing frame on a non-seekable pipe, so the
    # flag is also pinned directly: segments are concatenated, and a Xing frame
    # in the middle of the stream would be decoded as a burst of silence/garbage.
    argv = vv._timbre_argv("ffmpeg", 24000, 1, 64)
    assert argv[argv.index("-write_xing") + 1] == "0"
    assert argv[argv.index("-id3v2_version") + 1] == "0"


def _audio_frame_kbps(data: bytes) -> list[int]:
    offset = vv._id3v2_size(data)
    rates: list[int] = []
    while (header := vv._mp3_frame_header(data, offset)) is not None:
        rates.append(header[2])
        offset += header[3]
    return rates


def test_stream_info_skips_an_info_frame_with_a_different_bitrate() -> None:
    # MPEG-2 Layer III 24 kHz mono: a 32 kbps "Info" tag frame (tag right after
    # the 4-byte header + 9-byte side info), then 64 kbps audio frames.
    info_frame = bytearray(b"\xff\xf3\x44\xc4" + b"\x00" * 92)
    info_frame[13:17] = b"Info"
    audio = b"\xff\xf3\x84\xc4" + b"\x00" * 188
    assert vv._mp3_stream_info(bytes(info_frame) + audio * 5) == (24000, 1, 64)
    assert vv._mp3_stream_info(bytes(info_frame)) == (24000, 1, 0)  # no audio: caller default


@needs_ffmpeg
@pytest.mark.parametrize(("encoder", "vbr"), [(["-b:a", "64k"], False), (["-q:a", "2"], True)])
def test_stream_info_bitrate_ignores_the_xing_frame(
    tmp_path: Path, encoder: list[str], vbr: bool
) -> None:
    assert REAL_FFMPEG is not None
    out = tmp_path / "sample.mp3"  # seekable file: ffmpeg writes a Xing/Info frame
    subprocess.run(
        [REAL_FFMPEG, "-y", "-v", "error", "-f", "lavfi"]
        + ["-i", "anoisesrc=color=pink:amplitude=0.6:duration=4:seed=3"]
        + ["-af", "volume='0.5+0.5*sin(2*PI*4*t)':eval=frame"]
        + ["-ar", "24000", "-ac", "1", "-c:a", "libmp3lame", *encoder, str(out)],
        check=True,
        timeout=30,
    )
    data = out.read_bytes()
    assert _first_frame_is_vbr_tag(data)
    rates = _audio_frame_kbps(data)[1:]  # without the tag frame
    info = vv._mp3_stream_info(data)
    assert info is not None
    if not vbr:
        assert set(rates) == {64}
        assert info == (24000, 1, 64)
        return
    assert len(set(rates)) > 1
    mean = sum(rates) / len(rates)
    # Within one table step of the true average, wherever the tag frame's rate is.
    assert abs(info[2] - mean) <= 8, (info, mean)
    processed = asyncio.run(vv._run_timbre(data))
    assert processed is not None
    assert set(_audio_frame_kbps(processed)) == {info[2]}  # re-encoded as CBR at that rate


def test_apply_jarvis_timbre_falls_back_to_original_when_ffmpeg_missing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    source = b"\xff\xf3\x84\xc4" + b"\x00" * 188
    monkeypatch.setenv(vv.FFMPEG_ENV, "/no/such/ffmpeg-binary")
    with caplog.at_level(logging.WARNING, logger="voice_volcengine"):
        processed = asyncio.run(vv.apply_jarvis_timbre(source))
    assert processed == source
    assert "tts_timbre_failed reason=ffmpeg_not_found" in caplog.text


def test_apply_jarvis_timbre_on_empty_input_returns_empty_without_running_ffmpeg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def must_not_resolve() -> str | None:
        raise AssertionError("ffmpeg must not be looked up for empty input")

    monkeypatch.setattr(vv, "resolve_ffmpeg", must_not_resolve)
    assert asyncio.run(vv.apply_jarvis_timbre(b"")) == b""


# ---------------------------------------------------------------------------
# Subprocess lifecycle: timeout, cancellation (barge-in), concurrency bound
# ---------------------------------------------------------------------------

_FRAME = b"\xff\xf3\x84\xc4" + b"\x00" * 188
_MP3 = _FRAME * 4


def _pid_is_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def _hanging_ffmpeg(tmp_path: Path) -> tuple[Path, Path]:
    # Sleeps far longer than any test timeout: only an actual kill lets these
    # tests finish (the outer wait_for(..., 10) turns a missing kill into a failure).
    pid_file = tmp_path / "ffmpeg.pid"
    fake = _fake_executable(
        tmp_path / "fake-ffmpeg-hangs", f'echo $$ > "{pid_file}"\nexec sleep 3600\n'
    )
    return fake, pid_file


def _recorded_pid(pid_file: Path) -> int | None:
    try:
        text = pid_file.read_text().strip()
    except FileNotFoundError:
        return None
    return int(text) if text else None


def test_timeout_falls_back_and_reaps_the_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, pid_file = _hanging_ffmpeg(tmp_path)
    monkeypatch.setenv(vv.FFMPEG_ENV, str(fake))

    async def scenario() -> bytes:
        return await asyncio.wait_for(vv.apply_jarvis_timbre(_MP3, timeout=0.5), 10)

    processed = asyncio.run(scenario())
    assert processed == _MP3
    # Under heavy load the 0.5 s deadline can fire before the shell wrote its
    # pid; the process is then killed before it started sleeping. Either way
    # apply_jarvis_timbre only returned after waiting for the exit.
    pid = _recorded_pid(pid_file)
    if pid is not None:
        assert _pid_is_gone(pid)


def test_cancellation_kills_and_reaps_the_ffmpeg_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, pid_file = _hanging_ffmpeg(tmp_path)
    monkeypatch.setenv(vv.FFMPEG_ENV, str(fake))

    async def scenario() -> int:
        task = asyncio.create_task(vv.apply_jarvis_timbre(_MP3, timeout=3600))
        pid: int | None = None
        for _ in range(1000):
            pid = _recorded_pid(pid_file)
            if pid is not None:
                break
            await asyncio.sleep(0.01)
        assert pid is not None, "fake ffmpeg never started"
        assert not _pid_is_gone(pid)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
        return pid

    pid = asyncio.run(scenario())
    assert _pid_is_gone(pid)


def test_concurrent_ffmpeg_processes_are_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    running = tmp_path / "running"
    running.mkdir()
    peaks = tmp_path / "peaks"
    fake = _fake_executable(
        tmp_path / "fake-ffmpeg-slow",
        f'mkdir "{running}/$$"\n'
        f'ls "{running}" | wc -l >> "{peaks}"\n'
        "sleep 0.3\n"
        f'rmdir "{running}/$$"\n'
        "cat > /dev/null\n",
    )
    monkeypatch.setenv(vv.FFMPEG_ENV, str(fake))

    async def scenario() -> list[bytes]:
        return await asyncio.gather(*(vv.apply_jarvis_timbre(_MP3, timeout=20) for _ in range(7)))

    results = asyncio.run(scenario())
    assert results == [_MP3] * 7  # empty output -> untreated fallback
    counts = [int(line) for line in peaks.read_text().split()]
    assert len(counts) == 7
    assert max(counts) <= vv.TIMBRE_MAX_CONCURRENCY


# ---------------------------------------------------------------------------
# _synthesize_segment wiring
# ---------------------------------------------------------------------------


@needs_ffmpeg
def test_synthesize_segment_applies_timbre_in_jarvis_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _speech_like_mp3(tmp_path)
    tts = vv.VolcengineTTS(api_key="unused-fixture", timbre_mode="jarvis")

    async def fake_stream_raw(text: str) -> AsyncIterator[bytes]:
        for offset in range(0, len(source), 4000):
            yield source[offset : offset + 4000]

    monkeypatch.setattr(tts, "_stream_raw", fake_stream_raw)

    async def collect() -> bytes:
        return b"".join([chunk async for chunk in tts.synthesize("Sir")])

    output = asyncio.run(collect())
    assert output != source
    assert not output.startswith(b"ID3")
    assert tts.timbre_applied is True


def test_synthesize_segment_none_mode_streams_without_buffering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tts = vv.VolcengineTTS(api_key="unused-fixture", timbre_mode="none")

    async def must_not_process(mp3_bytes: bytes, *, timeout: float = 0) -> bytes | None:
        raise AssertionError("timbre_fx=none must not run ffmpeg")

    monkeypatch.setattr(vv, "_run_timbre", must_not_process)

    async def scenario() -> None:
        release = asyncio.Event()

        async def fake_stream_raw(text: str) -> AsyncIterator[bytes]:
            yield b"first"
            await release.wait()
            yield b"second"

        monkeypatch.setattr(tts, "_stream_raw", fake_stream_raw)
        stream = tts.synthesize("Sir")
        # The first chunk must arrive while the vendor stream is still open.
        first = await asyncio.wait_for(anext(stream), 2)
        assert first == b"first"
        release.set()
        assert [chunk async for chunk in stream] == [b"second"]

    asyncio.run(scenario())
    assert tts.timbre_applied is False


def test_synthesize_segment_jarvis_without_ffmpeg_streams_untreated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(vv.FFMPEG_ENV, "/no/such/ffmpeg-binary")
    tts = vv.VolcengineTTS(api_key="unused-fixture", timbre_mode="jarvis")

    async def scenario() -> None:
        release = asyncio.Event()

        async def fake_stream_raw(text: str) -> AsyncIterator[bytes]:
            yield b"first"
            await release.wait()
            yield b"second"

        monkeypatch.setattr(tts, "_stream_raw", fake_stream_raw)
        stream = tts.synthesize("Sir")
        assert await asyncio.wait_for(anext(stream), 2) == b"first"
        release.set()
        assert [chunk async for chunk in stream] == [b"second"]

    asyncio.run(scenario())
    assert tts.timbre_applied is False
