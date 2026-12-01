"""Offline tests for the web voice facade: one-voice routing, limits, fallbacks.

No network, no model, no credential: the speech/ASR backends here are small
fakes with the same coroutine shape the real providers expose.  The HTTP layer
is covered separately in voice/tests/test_web_voice_endpoints.py.
"""

from __future__ import annotations

import asyncio
import http.server
import io
import os
import stat
import struct
import subprocess
import sys
import threading
import time
import wave
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import voice_web as vw

PCM_SECOND = b"\x00\x00" * 16000
WEBM_MAGIC = b"\x1aE\xdf\xa3" + b"\x00" * 8


class FakeSpeech:
    """Minimal SpeechProvider: records text, yields fixed bytes or raises."""

    def __init__(
        self, audio: bytes = b"audio", *, fail: Exception | None = None, delay: float = 0.0
    ) -> None:
        self.audio = audio
        self.fail = fail
        self.delay = delay
        self.calls: list[str] = []
        self.closed = False

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        self.calls.append(text)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail is not None:
            raise self.fail
        yield self.audio

    async def aclose(self) -> None:
        self.closed = True


class FakeLocalASR:
    def __init__(self, result: dict[str, Any] | None = None, *, fail: bool = False) -> None:
        self.result = result or {"text": "本地识别", "language": "zh"}
        self.fail = fail
        self.calls = 0

    async def transcribe_pcm(self, pcm: bytes) -> dict[str, Any]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("local asr down")
        return dict(self.result)

    async def aclose(self) -> None:
        return


class FakeVerifier:
    def is_owner(self, pcm: bytes) -> tuple[bool | None, float | None]:
        return True, 0.91234


def build_service(
    *,
    chinese: FakeSpeech | None = None,
    english: FakeSpeech | None = None,
    cloud: Any = None,
    local: FakeLocalASR | None = None,
    decoder: Any = None,
    speaker: FakeVerifier | None = None,
    **kwargs: Any,
) -> tuple[vw.VoiceWebService, FakeSpeech, FakeSpeech | None]:
    chinese_speech = chinese or FakeSpeech(b"zh-audio")
    english_speech = english
    service = vw.VoiceWebService(
        chinese_factory=lambda: chinese_speech,
        english_factory=(
            (lambda: english_speech) if english_speech is not None else (lambda: None)
        ),
        asr_cloud=cloud,
        local_asr_factory=(lambda: local) if local is not None else (lambda: None),
        speaker_factory=(lambda: speaker) if speaker is not None else None,
        speaker_enabled=speaker is not None,
        decoder=decoder or (lambda payload, media: PCM_SECOND),
        concat=lambda parts: b"|".join(parts),
        idle_seconds=0,
        **kwargs,
    )
    return service, chinese_speech, english_speech


# ---------------------------------------------------------------------------
# split_reply / choose_voice: Sir's cases
# ---------------------------------------------------------------------------


def test_threshold_is_the_documented_sixty_percent() -> None:
    assert vw.ZH_SHARE_THRESHOLD == 0.60


@pytest.mark.parametrize(
    ("text", "voice"),
    [
        ("纯中文回复，今晚八点开会。", "zh"),
        ("Sir，服务器 CPU 正常。", "zh"),
        ("Sir，今晚我会把日志看完。", "zh"),
        ("JARVIS 已上线。", "zh"),
        ("H100 的温度是 62 度。", "zh"),
        ("Good evening, Sir. All systems are nominal.", "en"),
        ("The server is up and running.", "en"),
        ("今晚八点开会，Let's meet tomorrow morning at the office.", "en"),
    ],
)
def test_choose_voice_ignores_label_like_english_inside_chinese(text: str, voice: str) -> None:
    assert vw.choose_voice(text) == voice


def test_split_reply_plain_chinese_reads_everything_with_sisi() -> None:
    split = vw.split_reply("纯中文回复，今晚八点开会。")
    assert split.voice == "zh"
    assert split.spoken == "纯中文回复，今晚八点开会。"
    assert split.subtitle_zh == ""
    assert split.source == "rule"


def test_split_reply_sir_cpu_stays_chinese() -> None:
    split = vw.split_reply("Sir，服务器 CPU 正常。")
    assert split.voice == "zh"
    assert "CPU" in split.spoken


def test_split_reply_plain_english_reads_all_with_jarvis() -> None:
    split = vw.split_reply("Good evening, Sir.")
    assert split.voice == "en"
    assert split.spoken == "Good evening, Sir."
    assert split.subtitle_zh == ""


def test_split_reply_marker_reads_english_only_and_keeps_subtitle() -> None:
    split = vw.split_reply("Good evening, Sir. All systems are nominal.\n【中文】晚上好，先生。系统一切正常。")
    assert split.voice == "en"
    assert split.spoken == "Good evening, Sir. All systems are nominal."
    assert split.subtitle_zh == "晚上好，先生。系统一切正常。"
    assert split.source == "marker"


def test_split_reply_marker_strips_residual_cjk_from_english_body() -> None:
    split = vw.split_reply("Good evening, 王. The logs are clean.\n【中文】晚上好，王。日志正常。")
    assert split.voice == "en"
    assert "王" not in split.spoken
    assert split.subtitle_zh == "晚上好，王。日志正常。"


def test_split_reply_half_and_half_without_marker_reads_no_chinese() -> None:
    split = vw.split_reply("今晚八点开会，Let's meet tomorrow morning at the office.")
    assert split.voice == "en"
    assert split.spoken == "Let's meet tomorrow morning at the office."
    assert not any(ch in split.spoken for ch in "今晚八点开会")


def test_split_reply_keep_both_reads_chinese_only() -> None:
    split = vw.split_reply(
        "现在是九点半，先生。\n【英文原文】\nIt is nine thirty, Sir."
    )
    assert split.voice == "zh"
    assert split.spoken == "现在是九点半，先生。"
    assert split.subtitle_zh == "现在是九点半，先生。"
    assert split.source == "keep_both"
    assert "It is nine thirty" not in split.spoken
    assert "It is nine thirty" not in split.subtitle_zh


def test_split_reply_keep_both_without_chinese_prefix_is_not_spoken() -> None:
    """rlg4：keep_both 前半段不是中文时，宁可不出声，也不把英文原文念两遍。"""
    split = vw.split_reply(
        "It is nine thirty, Sir.\n【英文原文】\nIt is nine thirty, Sir."
    )
    assert split.source == "keep_both"
    assert split.spoken == ""
    assert split.subtitle_zh == ""


def test_split_reply_empty_english_body_falls_back_to_sisi_reading_chinese() -> None:
    split = vw.split_reply("【中文】只有中文意思，仍需朗读。")
    assert split.voice == "zh"
    assert split.spoken == "只有中文意思，仍需朗读。"
    assert split.subtitle_zh == "只有中文意思，仍需朗读。"


def test_split_reply_empty_text_has_no_speech() -> None:
    split = vw.split_reply("   ")
    assert split.spoken == ""
    assert split.voice == "zh"


def test_chunk_text_preserves_order_and_bounds_each_call() -> None:
    text = "第一句话。第二句话！This is the third sentence. And a fourth one?"
    chunks = vw.chunk_text(text, max_chars=20)
    assert "".join(chunks).replace(" ", "").startswith("第一句话")
    assert all(len(chunk) <= 20 for chunk in chunks)


# ---------------------------------------------------------------------------
# TTS service behaviour
# ---------------------------------------------------------------------------


def test_tts_chinese_uses_sisi_only() -> None:
    service, chinese, _ = build_service()
    try:
        result = service.synthesize("Sir，服务器 CPU 正常。")
    finally:
        service.close()
    assert result.voice == "zh"
    assert result.engines == ("volcengine",)
    assert result.audio == b"zh-audio"
    assert chinese.calls == ["Sir，服务器 CPU 正常。"]


def test_tts_english_uses_piper_only() -> None:
    english = FakeSpeech(b"en-audio")
    service, chinese, _ = build_service(english=english)
    try:
        result = service.synthesize("Good evening, Sir. All systems are nominal.")
    finally:
        service.close()
    assert result.voice == "en"
    assert result.engines == ("piper",)
    assert result.audio == b"en-audio"
    assert chinese.calls == []


def test_tts_marker_reads_english_and_reports_subtitle() -> None:
    english = FakeSpeech(b"en-audio")
    service, chinese, _ = build_service(english=english)
    text = "Good evening, Sir.\n【中文】晚上好，先生。"
    try:
        result = service.synthesize(text)
    finally:
        service.close()
    assert result.voice == "en"
    assert result.subtitle_zh == "晚上好，先生。"
    assert result.spoken == "Good evening, Sir."
    assert chinese.calls == []
    assert all("晚上好" not in call for call in english.calls)


def test_tts_mixed_without_marker_never_sends_cjk_to_piper() -> None:
    english = FakeSpeech(b"en-audio")
    service, _, _ = build_service(english=english)
    try:
        service.synthesize("今晚八点开会，Let's meet tomorrow morning at the office.")
    finally:
        service.close()
    assert english.calls
    spoken = " ".join(english.calls)
    assert "今晚" not in spoken and "开会" not in spoken


def test_tts_piper_failure_falls_back_to_chinese_not_silence() -> None:
    english = FakeSpeech(fail=RuntimeError("piper died"))
    service, chinese, _ = build_service(english=english)
    try:
        result = service.synthesize("Good evening, Sir.")
    finally:
        service.close()
    assert result.audio == b"zh-audio"
    assert result.engines == ("volcengine",)
    assert chinese.calls == ["Good evening, Sir."]


def test_tts_empty_english_body_uses_chinese_voice() -> None:
    english = FakeSpeech(b"en-audio")
    service, chinese, _ = build_service(english=english)
    try:
        result = service.synthesize("【中文】只有中文意思。")
    finally:
        service.close()
    assert result.voice == "zh"
    assert result.engines == ("volcengine",)
    assert chinese.calls == ["只有中文意思。"]
    assert english.calls == []


def test_tts_cache_hit_skips_the_provider() -> None:
    service, chinese, _ = build_service()
    try:
        first = service.synthesize("纯中文回复。")
        second = service.synthesize("纯中文回复。")
    finally:
        service.close()
    assert first.cached is False and second.cached is True
    assert chinese.calls == ["纯中文回复。"]


def test_tts_empty_text_rejected() -> None:
    service, _, _ = build_service()
    try:
        with pytest.raises(vw.VoiceWebError) as caught:
            service.synthesize("   ")
    finally:
        service.close()
    assert caught.value.code == "empty_text"
    assert caught.value.status == 400


def test_tts_too_long_rejected_before_any_provider_call() -> None:
    service, chinese, _ = build_service()
    try:
        with pytest.raises(vw.VoiceWebError) as caught:
            service.synthesize("字" * (vw.MAX_TTS_CHARS + 1))
    finally:
        service.close()
    assert caught.value.code == "text_too_long"
    assert chinese.calls == []


def test_tts_deadline_returns_a_clear_timeout_code() -> None:
    english = FakeSpeech(b"late", delay=0.5)
    service, _, _ = build_service(english=english, tts_timeout=0.05)
    try:
        with pytest.raises(vw.VoiceWebError) as caught:
            service.synthesize("Good evening, Sir.")
        time.sleep(0.6)
    finally:
        service.close()
    assert caught.value.code == "tts_timeout"
    assert caught.value.status == 504


# ---------------------------------------------------------------------------
# ASR service behaviour
# ---------------------------------------------------------------------------


def test_asr_uses_cloud_when_it_answers() -> None:
    cloud = lambda pcm: {"text": "云端文字", "language": "zh"}  # noqa: E731
    service, _, _ = build_service(cloud=cloud)
    try:
        result = service.transcribe(WEBM_MAGIC, "audio/webm")
    finally:
        service.close()
    assert result["text"] == "云端文字"
    assert result["engine"] == "bailian"
    assert result["lang"] == "zh"
    assert result["duration_ms"] == 1000


def test_asr_falls_back_to_sensevoice_when_cloud_fails() -> None:
    def cloud(pcm: bytes) -> dict[str, Any]:
        raise TimeoutError("cloud slow")

    local = FakeLocalASR()
    service, _, _ = build_service(cloud=cloud, local=local)
    try:
        result = service.transcribe(WEBM_MAGIC, "audio/webm")
    finally:
        service.close()
    assert result["text"] == "本地识别"
    assert result["engine"] == "sensevoice"
    assert local.calls == 1


def test_asr_both_backends_failing_is_a_clear_error() -> None:
    def cloud(pcm: bytes) -> dict[str, Any]:
        raise RuntimeError("cloud down")

    service, _, _ = build_service(cloud=cloud, local=FakeLocalASR(fail=True))
    try:
        with pytest.raises(vw.VoiceWebError) as caught:
            service.transcribe(WEBM_MAGIC, "audio/webm")
    finally:
        service.close()
    assert caught.value.code == "asr_failed"
    assert caught.value.status == 502


def test_asr_without_any_backend_is_unavailable() -> None:
    service, _, _ = build_service()
    try:
        with pytest.raises(vw.VoiceWebError) as caught:
            service.transcribe(WEBM_MAGIC, "audio/webm")
    finally:
        service.close()
    assert caught.value.code == "asr_unavailable"
    assert caught.value.status == 503


def test_asr_rejects_wrong_media_type_and_bad_container() -> None:
    service, _, _ = build_service(cloud=lambda pcm: {"text": "x", "language": "en"})
    try:
        with pytest.raises(vw.VoiceWebError) as wrong_type:
            service.transcribe(WEBM_MAGIC, "text/plain")
        with pytest.raises(vw.VoiceWebError) as bad_container:
            service.transcribe(b"<html>not audio</html>", "audio/webm")
    finally:
        service.close()
    assert wrong_type.value.code == "unsupported_media_type"
    assert bad_container.value.code == "invalid_audio"


def test_asr_rejects_too_large_and_too_long_audio() -> None:
    oversized = WEBM_MAGIC + b"\x00" * (vw.MAX_ASR_BYTES - len(WEBM_MAGIC) + 1)
    service, _, _ = build_service(
        cloud=lambda pcm: {"text": "x", "language": "en"},
        decoder=lambda payload, media: b"\x00\x00" * int(61 * 16000),
    )
    try:
        with pytest.raises(vw.VoiceWebError) as too_large:
            service.transcribe(oversized, "audio/webm")
        with pytest.raises(vw.VoiceWebError) as too_long:
            service.transcribe(WEBM_MAGIC, "audio/webm")
    finally:
        service.close()
    assert too_large.value.code == "audio_too_large"
    assert too_large.value.status == 413
    assert too_long.value.code == "audio_too_long"
    assert too_long.value.status == 413


def test_asr_empty_transcript_is_not_returned_as_success() -> None:
    service, _, _ = build_service(cloud=lambda pcm: {"text": "  ", "language": "zh"})
    try:
        with pytest.raises(vw.VoiceWebError) as caught:
            service.transcribe(WEBM_MAGIC, "audio/webm")
    finally:
        service.close()
    assert caught.value.code == "no_speech_recognized"
    assert caught.value.status == 422


def test_asr_speaker_score_is_optional_metadata() -> None:
    service, _, _ = build_service(
        cloud=lambda pcm: {"text": "文字", "language": "zh"},
        speaker=FakeVerifier(),
    )
    try:
        result = service.transcribe(WEBM_MAGIC, "audio/webm")
    finally:
        service.close()
    assert result["speaker"] == {"is_owner": True, "score": 0.9123}


# ---------------------------------------------------------------------------
# red-team rv1 (high): the decoder must never let an upload steer ffmpeg at a
# path or a protocol.  red-team rv1 (medium): CPU / address-space caps are a
# gate, not best effort.
# ---------------------------------------------------------------------------


def _wav_payload(seconds: float = 1.0, rate: int = 16000) -> bytes:
    """A real mono PCM WAV: the container every browser upload path accepts."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(rate)
        stream.writeframes(b"\x10\x27" * int(rate * seconds))
    return buffer.getvalue()


def _ffmpeg_path() -> str:
    import voice_volcengine

    path = voice_volcengine.resolve_ffmpeg()
    assert path is not None, "ffmpeg is required on the test host"
    return path


MP4_UPLOAD = b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 64


def _fake_ffmpeg(tmp_path: Path) -> tuple[Path, Path]:
    """A real executable that reads its own rlimits, then reads the upload.

    ``_run_decoder`` spawns this for real, so the caps it prints are the caps
    the kernel handed *that* process after the shim's ``execv`` -- the strongest
    evidence available that no uncapped ffmpeg ever sees the bytes.
    """
    marker = tmp_path / "ffmpeg-ran"
    script = tmp_path / "ffmpeg"
    script.write_text(
        f"""#!{sys.executable}
import sys

open({str(marker)!r}, "w").close()
import resource


def _show(value):
    return "unlimited" if value in (-1, resource.RLIM_INFINITY) else str(value)


# 用 resource.getrlimit 而不是 /proc/self/limits：/proc 只在 Linux 上有，
# 而 macOS 是唯一部署平台——读 /proc 等于让这两条证据用例永远跑不了。
print("cpu=" + _show(resource.getrlimit(resource.RLIMIT_CPU)[0]))
print("aspace=" + _show(resource.getrlimit(resource.RLIMIT_AS)[0]))
sys.stdout.flush()
source = sys.argv[sys.argv.index("-i") + 1]
data = sys.stdin.buffer.read() if source == "pipe:0" else open(source, "rb").read()
sys.stdout.buffer.write(data)
"""
    )
    script.chmod(0o755)
    return script, marker


def _use_ffmpeg(monkeypatch: pytest.MonkeyPatch, script: Path) -> None:
    import voice_volcengine

    monkeypatch.setattr(voice_volcengine, "resolve_ffmpeg", lambda: str(script))


class FakeDecoderProc:
    """Stand-in for Popen: records stdin, spawns nothing."""

    def __init__(self, out: bytes = b"", returncode: int = 0, *, exited: bool = False) -> None:
        self.pid = 0
        self.returncode = returncode
        self.out = out
        self.exited = exited
        self.sent: bytes | None = None
        self.killed = False

    def poll(self) -> int | None:
        return self.returncode if self.exited else None

    def communicate(self, input: bytes | None = None, timeout: float | None = None) -> Any:
        self.sent = input
        return self.out, b""

    def kill(self) -> None:
        self.killed = True


def _ack_ready(kwargs: dict[str, Any]) -> None:
    """Play the shim's part: one readiness byte on the fd the child inherited."""
    for fd in kwargs.get("pass_fds") or ():
        os.write(fd, vw.SHIM_READY_BYTE)


class PopenSpy:
    def __init__(self, proc: FakeDecoderProc, *, ack: bool = True) -> None:
        self.proc = proc
        self.ack = ack
        self.calls: list[list[str]] = []
        self.kwargs: dict[str, Any] = {}

    def __call__(self, argv: list[str], **kwargs: Any) -> FakeDecoderProc:
        self.calls.append(list(argv))
        self.kwargs = kwargs
        if self.ack:
            _ack_ready(kwargs)
        return self.proc


def _decoder_arm(launch: list[str]) -> list[str]:
    """The ffmpeg argv inside the launch wrapper: everything after the shim args."""
    return launch[launch.index("--") + 4:]


def _shim_args(launch: list[str]) -> list[str]:
    """The shim's own arguments: ready fd, CPU seconds, address-space bytes."""
    return launch[launch.index("--") + 1:launch.index("--") + 4]


@pytest.mark.parametrize(
    ("payload", "demuxer"),
    [
        (_wav_payload(), "wav"),
        (b"ID3" + b"\x00" * 64, "mp3"),
        (b"OggS" + b"\x00" * 64, "ogg"),
        (b"\x1aE\xdf\xa3" + b"\x00" * 64, "webm"),
    ],
    ids=["wav", "mp3", "ogg", "webm"],
)
def test_decoder_argv_pipes_non_mp4_with_only_the_sniffed_demuxer(
    monkeypatch: pytest.MonkeyPatch, payload: bytes, demuxer: str
) -> None:
    proc = FakeDecoderProc(out=PCM_SECOND)
    popen = PopenSpy(proc)
    monkeypatch.setattr(vw, "_popen", popen)

    assert vw._ffmpeg_decode(payload, "audio/webm") == PCM_SECOND

    launch = popen.calls[0]
    argv = _decoder_arm(launch)
    assert argv[argv.index("-protocol_whitelist") + 1] == "pipe"
    assert argv[argv.index("-i") + 1] == "pipe:0"
    assert argv[argv.index("-f") + 1] == demuxer
    assert popen.kwargs["stdin"] is subprocess.PIPE
    assert proc.sent == payload
    # No filesystem path, no URL and no dref switch on the pipe-only paths.
    assert [arg for arg in argv[1:] if arg.startswith("/") or "://" in arg] == []
    assert "enable_drefs" not in argv
    # The upload cannot widen the whitelist by being named "file" or "http".
    whitelist = argv[argv.index("-protocol_whitelist") + 1]
    assert whitelist.split(",") == ["pipe"]
    # rv3: ffmpeg is never spawned directly -- the cap shim is, and it carries
    # both hard caps plus the fd it uses to prove them before the exec.
    assert launch[:5] == [sys.executable, "-I", "-c", vw.CHILD_LIMIT_SHIM, "--"]
    assert _shim_args(launch) == [
        str(popen.kwargs["pass_fds"][0]),
        str(vw.CHILD_CPU_SECONDS),
        str(vw.CHILD_ADDRESS_SPACE_BYTES),
    ]
    assert len(popen.kwargs["pass_fds"]) == 1


def test_mp4_upload_is_read_from_a_private_seekable_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """rv2 medium: mp4 must be seekable, but only through our own 0600 file."""
    payload = b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 64
    proc = FakeDecoderProc(out=PCM_SECOND)
    seen: dict[str, Any] = {}

    def spawn(argv: list[str], **kwargs: Any) -> FakeDecoderProc:
        arm = _decoder_arm(argv)
        path = arm[arm.index("-i") + 1]
        parent = os.path.dirname(path)
        seen["path"] = path
        seen["file_mode"] = stat.S_IMODE(os.stat(path).st_mode)
        seen["dir_mode"] = stat.S_IMODE(os.stat(parent).st_mode)
        seen["bytes"] = Path(path).read_bytes()
        seen["argv"] = arm
        seen["stdin"] = kwargs.get("stdin")
        _ack_ready(kwargs)
        return proc

    monkeypatch.setattr(vw, "_popen", spawn)

    assert vw._ffmpeg_decode(payload, "audio/mp4") == PCM_SECOND

    argv = seen["argv"]
    assert argv[argv.index("-protocol_whitelist") + 1] == "file"
    assert argv[argv.index("-f") + 1] == "mp4"
    assert argv[argv.index("-enable_drefs") + 1] == "0"
    assert argv.index("-enable_drefs") < argv.index("-i")
    assert seen["stdin"] is subprocess.DEVNULL
    assert proc.sent is None
    assert seen["bytes"] == payload
    assert seen["file_mode"] == 0o600
    assert seen["dir_mode"] == 0o700
    # The private directory and its file are gone once decode returns.
    assert not os.path.exists(seen["path"])
    assert not os.path.isdir(os.path.dirname(seen["path"]))


def test_mp4_private_file_is_deleted_when_caps_are_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """rv3: the file is on disk before the spawn, and unread if the caps fail."""
    script, marker = _fake_ffmpeg(tmp_path)
    _use_ffmpeg(monkeypatch, script)
    monkeypatch.setattr(vw, "CHILD_ADDRESS_SPACE_BYTES", -1)
    sources: list[str] = []
    run = vw._run_decoder

    def capture(ffmpeg: str, demuxer: str, payload: bytes, *, source: str) -> bytes:
        assert os.path.isfile(source), "the upload is on disk before the spawn"
        sources.append(source)
        return run(ffmpeg, demuxer, payload, source=source)

    monkeypatch.setattr(vw, "_run_decoder", capture)

    with pytest.raises(vw.VoiceWebError) as caught:
        vw._ffmpeg_decode(MP4_UPLOAD, "audio/mp4")
    assert caught.value.code == "resource_limit_unavailable"
    assert caught.value.status == 503
    assert sources and not os.path.exists(sources[0])
    assert not marker.exists(), "ffmpeg never ran, so it never read the upload"


PLAYLIST_UPLOADS = {
    "hls-local-file": (
        b"#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:3,\n/etc/passwd\n#EXT-X-ENDLIST\n"
    ),
    "hls-http": (
        b"#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:3,\n"
        b"http://127.0.0.1:9/secret.wav\n#EXT-X-ENDLIST\n"
    ),
    "ffconcat-passwd": b"ffconcat version 1.0\nfile /etc/passwd\n",
    "plain-url": b"http://127.0.0.1:9/secret.wav\n",
}


@pytest.mark.parametrize("payload", PLAYLIST_UPLOADS.values(), ids=PLAYLIST_UPLOADS.keys())
def test_playlist_upload_is_refused_before_ffmpeg_starts(
    monkeypatch: pytest.MonkeyPatch, payload: bytes
) -> None:
    def _never(argv: list[str], **kwargs: Any) -> Any:
        raise AssertionError(f"ffmpeg must not start for a playlist upload: {argv}")

    monkeypatch.setattr(vw, "_popen", _never)
    with pytest.raises(vw.VoiceWebError) as caught:
        vw._ffmpeg_decode(payload, "application/octet-stream")
    assert caught.value.code == "invalid_audio"
    assert caught.value.status == 400


def _ffmpeg_version(ffmpeg: str) -> str:
    """First line of ``ffmpeg -version`` for skip messages, never a hard fail."""
    try:
        done = subprocess.run(  # noqa: S603 - fixed argv
            [ffmpeg, "-version"], capture_output=True, timeout=20
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    first = done.stdout.decode("utf-8", "replace").splitlines()
    return first[0] if first else "unknown"


def _hls_pipe_argv(ffmpeg: str) -> list[str]:
    """The shape under test: hls demuxer forced, pipe-only whitelist, stdin in."""
    return [
        ffmpeg,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-threads",
        "1",
        "-protocol_whitelist",
        vw.DECODER_PROTOCOLS,
        "-f",
        "hls",
        "-i",
        "pipe:0",
        "-t",
        str(vw.MAX_ASR_SECONDS + 1),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(vw.ASR_SAMPLE_RATE),
        "-f",
        "s16le",
        "-acodec",
        "pcm_s16le",
        "pipe:1",
    ]


def test_negative_control_hls_playlist_reads_a_local_file_only_without_the_fix(
    tmp_path: Path,
) -> None:
    """Negative control for rv1 high, on the real ffmpeg.

    Same playlist, two command lines: the pre-fix shape (``-i <path>``, no
    protocol whitelist) decodes 3 s of a local WAV that was never uploaded;
    the fixed shape refuses.  Without the first half this test could pass
    vacuously on a host where the vector never worked.
    """
    secret = tmp_path / "secret.wav"
    secret.write_bytes(_wav_payload(3.0))
    playlist = (
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:10\n"
        f"#EXTINF:3,\n{secret}\n#EXT-X-ENDLIST\n"
    ).encode()
    listing = tmp_path / "uploaded.m3u8"
    listing.write_bytes(playlist)
    ffmpeg = _ffmpeg_path()

    legacy = [
        ffmpeg,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-threads",
        "1",
        "-probesize",
        "5000000",
        "-analyzeduration",
        "5000000",
        "-i",
        str(listing),
        "-t",
        str(vw.MAX_ASR_SECONDS + 1),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(vw.ASR_SAMPLE_RATE),
        "-f",
        "s16le",
        "-acodec",
        "pcm_s16le",
        "pipe:1",
    ]
    pre_fix = subprocess.run(  # noqa: S603 - reproducing the pre-fix argv on purpose
        legacy, capture_output=True, stdin=subprocess.DEVNULL, timeout=60
    )
    version = _ffmpeg_version(ffmpeg)
    if pre_fix.returncode != 0:
        pytest.skip(
            f"pre-fix control is dead on {version}: returncode={pre_fix.returncode} "
            f"stderr={pre_fix.stderr[:200]!r}"
        )
    if len(pre_fix.stdout) < 3 * vw.ASR_BYTES_PER_SECOND:
        pytest.skip(
            f"pre-fix control is dead on {version}: "
            f"decoded={len(pre_fix.stdout)} bytes, expected >= {3 * vw.ASR_BYTES_PER_SECOND}"
        )

    # The shipped decoder rejects the same bytes at the sniff gate.
    with pytest.raises(vw.VoiceWebError) as caught:
        vw._ffmpeg_decode(playlist, "application/octet-stream")
    assert caught.value.code == "invalid_audio"

    # And even if the sniff gate were bypassed and hls were forced, the pinned
    # argv's pipe-only whitelist leaves the playlist's local path unresolvable:
    # hls rebases it onto "pipe:" and nothing reaches the decoder.
    hardened = subprocess.run(  # noqa: S603 - the argv the product builds
        _hls_pipe_argv(ffmpeg), input=playlist, capture_output=True, timeout=60
    )
    assert hardened.returncode != 0
    assert hardened.stdout == b""
    assert b"Error when loading first segment" in hardened.stderr, hardened.stderr[:300]


def test_hls_playlist_on_stdin_cannot_reach_a_local_http_server(
    tmp_path: Path,
) -> None:
    """Real hls demuxer + pipe-only whitelist: the URL is refused, no request."""
    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib naming
            hits.append(self.path)
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    served = threading.Thread(target=server.serve_forever, daemon=True)
    served.start()
    try:
        playlist = (
            "#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:3,\n"
            f"http://127.0.0.1:{server.server_address[1]}/secret.wav\n#EXT-X-ENDLIST\n"
        ).encode()
        with pytest.raises(vw.VoiceWebError) as caught:
            vw._ffmpeg_decode(playlist, "application/octet-stream")
        assert caught.value.code == "invalid_audio"

        ffmpeg = _ffmpeg_path()
        hardened = subprocess.run(  # noqa: S603 - fixed argv under test
            _hls_pipe_argv(ffmpeg), input=playlist, capture_output=True, timeout=60
        )
        assert hardened.stdout == b""
        assert b"not on whitelist" in hardened.stderr, hardened.stderr[:300]
    finally:
        server.shutdown()
        server.server_close()
        served.join(timeout=5)
    assert hits == []


def test_decoder_child_is_the_cap_shim_and_never_raw_ffmpeg() -> None:
    """rv3 medium: ffmpeg is only ever reached through the pre-exec cap shim."""
    launch = vw._decoder_launch_argv(
        "/usr/bin/ffmpeg", "wav", source="pipe:0", ready_fd=7
    )
    assert launch[:5] == [sys.executable, "-I", "-c", vw.CHILD_LIMIT_SHIM, "--"]
    assert _shim_args(launch) == [
        "7",
        str(vw.CHILD_CPU_SECONDS),
        str(vw.CHILD_ADDRESS_SPACE_BYTES),
    ]
    # ffmpeg's own argv is untouched: the hardening is around it, not in place of it.
    assert _decoder_arm(launch) == vw._decoder_argv(
        "/usr/bin/ffmpeg", "wav", source="pipe:0"
    )
    assert _decoder_arm(launch)[0] == "/usr/bin/ffmpeg"


@pytest.mark.parametrize(
    ("media_type", "payload"),
    [("audio/mp4", MP4_UPLOAD), ("audio/wav", _wav_payload())],
    ids=["mp4-private-file", "wav-stdin"],
)
def test_real_child_carries_the_caps_before_ffmpeg_reads_the_upload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, media_type: str, payload: bytes,
    caplog: pytest.LogCaptureFixture
) -> None:
    """rv3 medium: a real spawn, a real exec, and a capped process reading the file.

    The stand-in "ffmpeg" is a real executable started by ``_run_decoder``.  It
    prints the two rlimits the kernel gave it and only then reads the upload,
    so its stdout proves the caps were live *before* a byte of the recording
    was parsed -- including the mp4 that already sat on disk before the spawn.
    """
    script, _ = _fake_ffmpeg(tmp_path)
    _use_ffmpeg(monkeypatch, script)

    out = vw._ffmpeg_decode(payload, media_type)

    lines = out.split(b"\n")
    assert lines[0] == f"cpu={vw.CHILD_CPU_SECONDS}".encode(), out[:120]
    if lines[1] == f"aspace={vw.CHILD_ADDRESS_SPACE_BYTES}".encode():
        # 内核支持 RLIMIT_AS（Linux）：地址空间上限由内核保证
        pass
    else:
        # macOS 内核不支持地址空间上限 → 必须由外部监视器兜住，且留痕
        assert lines[1] == b"aspace=unlimited", out[:120]
        assert any(
            "voice_web_ffmpeg_memory_monitor" in record.message for record in caplog.records
        ), [r.message for r in caplog.records]
    body = out.split(b"\n", 2)[2]
    assert body == payload


@pytest.mark.parametrize(
    ("constant", "illegal"),
    [("CHILD_CPU_SECONDS", -1), ("CHILD_CPU_SECONDS", 0), ("CHILD_ADDRESS_SPACE_BYTES", -1)],
    ids=["cpu-unlimited", "cpu-zero", "address-space-unlimited"],
)
def test_caps_that_cannot_be_set_refuse_before_ffmpeg_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, constant: str, illegal: int
) -> None:
    """rv3: a cap the shim cannot honour is a refused decode, never an uncapped run."""
    script, marker = _fake_ffmpeg(tmp_path)
    _use_ffmpeg(monkeypatch, script)
    monkeypatch.setattr(vw, constant, illegal)

    with pytest.raises(vw.VoiceWebError) as caught:
        vw._ffmpeg_decode(_wav_payload(), "audio/wav")

    assert caught.value.code == "resource_limit_unavailable"
    assert caught.value.status == 503
    assert not marker.exists(), "the shim must refuse instead of exec'ing ffmpeg"


def test_a_shim_that_cannot_set_the_cpu_cap_refuses_and_never_execs_ffmpeg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CPU 上限设不上 → 503，绝不 exec ffmpeg（这条安全契约不变）。"""
    script, marker = _fake_ffmpeg(tmp_path)
    _use_ffmpeg(monkeypatch, script)
    broken = vw.CHILD_LIMIT_SHIM.replace(
        "resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))",
        "raise OSError('simulated kernel refusal')",
    )
    assert broken != vw.CHILD_LIMIT_SHIM, "the shim's CPU setrlimit call moved"
    monkeypatch.setattr(vw, "CHILD_LIMIT_SHIM", broken)

    with pytest.raises(vw.VoiceWebError) as caught:
        vw._ffmpeg_decode(_wav_payload(), "audio/wav")

    assert caught.value.code == "resource_limit_unavailable"
    assert caught.value.status == 503
    assert not marker.exists(), "ffmpeg must not run when the CPU cap cannot be set"


def test_a_platform_without_address_space_rlimit_runs_under_the_monitor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """地址空间上限设不上（macOS 实测）→ 不拒绝，但必须由外部监视器兜住并留痕。

    三态契约：内核上限 / 外部监视器 / 拒绝。只有「连监视器都没有」才回到拒绝
    （见 test_decode_refuses_when_the_monitor_is_unavailable）。
    """
    script, marker = _fake_ffmpeg(tmp_path)
    _use_ffmpeg(monkeypatch, script)
    broken = vw.CHILD_LIMIT_SHIM.replace(
        "resource.setrlimit(resource.RLIMIT_AS, (address_space, address_space))",
        "raise OSError('simulated: no address-space rlimit on this kernel')",
    )
    assert broken != vw.CHILD_LIMIT_SHIM, "the shim's address-space setrlimit call moved"
    monkeypatch.setattr(vw, "CHILD_LIMIT_SHIM", broken)

    vw._ffmpeg_decode(_wav_payload(), "audio/wav")

    assert marker.exists(), "ffmpeg did run (CPU cap is still enforced)"
    assert any(
        "voice_web_ffmpeg_memory_monitor" in record.message for record in caplog.records
    ), [r.message for r in caplog.records]


def test_decode_refuses_when_the_monitor_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """监视器也起不来（没有 psutil）→ 仍然 fail-closed，绝不无上限地跑 ffmpeg。"""
    script, marker = _fake_ffmpeg(tmp_path)
    _use_ffmpeg(monkeypatch, script)

    monkeypatch.setattr(vw, "_monitor_supported", lambda: False)

    with pytest.raises(vw.VoiceWebError) as caught:
        vw._ffmpeg_decode(_wav_payload(), "audio/wav")
    assert caught.value.code == "resource_limit_unavailable"
    assert caught.value.status == 503


def test_decode_refuses_when_the_child_never_proves_its_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = FakeDecoderProc(out=PCM_SECOND)
    popen = PopenSpy(proc, ack=False)
    monkeypatch.setattr(vw, "_popen", popen)

    with pytest.raises(vw.VoiceWebError) as caught:
        vw._ffmpeg_decode(_wav_payload(), "audio/wav")
    assert caught.value.code == "resource_limit_unavailable"
    assert caught.value.status == 503
    assert proc.killed is True
    assert proc.sent is None, "bytes must never reach a child that has not proven its caps"


def test_decode_refuses_when_no_interpreter_can_run_the_shim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    popen = PopenSpy(FakeDecoderProc(out=PCM_SECOND))
    monkeypatch.setattr(vw, "_popen", popen)
    monkeypatch.setattr(vw, "_shim_interpreter", lambda: "")

    with pytest.raises(vw.VoiceWebError) as caught:
        vw._ffmpeg_decode(_wav_payload(), "audio/wav")
    assert caught.value.code == "resource_limit_unavailable"
    assert caught.value.status == 503
    assert popen.calls == [], "without a shim interpreter nothing may be spawned"


def test_decode_judges_a_child_that_proved_caps_and_then_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Caps proven, then the decode itself failed: invalid audio, not a 503."""
    proc = FakeDecoderProc(out=b"", returncode=1, exited=True)
    popen = PopenSpy(proc)
    monkeypatch.setattr(vw, "_popen", popen)

    with pytest.raises(vw.VoiceWebError) as caught:
        vw._ffmpeg_decode(_wav_payload(), "audio/wav")
    assert caught.value.code == "invalid_audio"
    assert caught.value.status == 400


def test_decode_real_wav_round_trips_under_the_hardened_argv() -> None:
    """Positive control: hardening must not break ordinary uploads."""
    payload = _wav_payload(1.0)
    out = vw._ffmpeg_decode(payload, "audio/wav")
    assert abs(len(out) - vw.ASR_BYTES_PER_SECOND) <= 4096


# ---------------------------------------------------------------------------
# red-team rv2 (medium): real browser recording formats must decode, and the
# one seekable exception (mp4) must not become a second path vector.
# ---------------------------------------------------------------------------

BROWSER_AUDIO_SECONDS = 20.0


def _encode_audio(ffmpeg: str, source: Path, target: Path, args: list[str]) -> None:
    subprocess.run(  # noqa: S603 - test fixture encoder, fixed args
        [ffmpeg, "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
         "-i", str(source), "-ac", "1"] + args + [str(target)],
        check=True,
        timeout=120,
    )


def _top_level_boxes(data: bytes) -> list[tuple[bytes, int, int]]:
    found: list[tuple[bytes, int, int]] = []
    i = 0
    while i + 8 <= len(data):
        size = struct.unpack(">I", data[i:i + 4])[0]
        hdr = 8
        if size == 1:
            size = struct.unpack(">Q", data[i + 8:i + 16])[0]
            hdr = 16
        elif size == 0:
            size = len(data) - i
        assert size >= hdr and i + size <= len(data), f"broken box at {i}"
        found.append((data[i + 4:i + 8], i, size))
        i += size
    return found


def test_real_browser_recording_formats_round_trip(tmp_path: Path) -> None:
    """webm/opus, ogg/opus, Safari's fragmented mp4 and a moov-at-end m4a.

    The last one is the rv2 medium: its sample index sits after ``mdat``, so
    it cannot be decoded from a pipe and must take the private-file path.
    """
    ffmpeg = _ffmpeg_path()
    source = tmp_path / "source.wav"
    source.write_bytes(_wav_payload(BROWSER_AUDIO_SECONDS))
    cases = [
        ("webm-opus", "a.webm", ["-c:a", "libopus", "-b:a", "48k", "-f", "webm"], "audio/webm"),
        ("ogg-opus", "a.ogg", ["-c:a", "libopus", "-b:a", "48k", "-f", "ogg"], "audio/ogg"),
        (
            "fragmented-mp4",
            "a-frag.mp4",
            [
                "-c:a", "aac", "-b:a", "64k",
                "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                "-f", "mp4",
            ],
            "audio/mp4",
        ),
        ("m4a-moov-after-mdat", "a.m4a", ["-c:a", "aac", "-b:a", "64k", "-f", "mp4"], "audio/mp4"),
    ]
    expected = int(BROWSER_AUDIO_SECONDS * vw.ASR_BYTES_PER_SECOND)
    outcomes: dict[str, int] = {}
    for name, filename, args, mime in cases:
        target = tmp_path / filename
        _encode_audio(ffmpeg, source, target, args)
        payload = target.read_bytes()
        if name == "webm-opus":
            assert payload[:4] == b"\x1aE\xdf\xa3"
        elif name == "ogg-opus":
            assert payload[:4] == b"OggS"
        else:
            types = [typ for typ, _, _ in _top_level_boxes(payload)]
            if name == "fragmented-mp4":
                assert b"moof" in types, "fixture is not a fragmented mp4"
            else:
                assert types.index(b"mdat") < types.index(b"moov"), (
                    "fixture must keep moov after mdat to cover the rv2 bug"
                )
        pcm = vw._ffmpeg_decode(payload, mime)
        outcomes[name] = len(pcm)
        assert abs(len(pcm) - expected) <= vw.ASR_BYTES_PER_SECOND, (
            f"{name}: decoded {len(pcm)} bytes, expected about {expected}"
        )
    assert set(outcomes) == {name for name, _, _, _ in cases}


# --- a real mp4 with an absolute external data reference (rv1 low, dref) ---


def _box_payload_children(blob: bytes, first: int = 8) -> list[tuple[bytes, int, int, int]]:
    """(type, start, size, header) for boxes laid out from ``first``."""
    found: list[tuple[bytes, int, int, int]] = []
    i = first
    while i + 8 <= len(blob):
        size = struct.unpack(">I", blob[i:i + 4])[0]
        hdr = 8
        if size == 1:
            size = struct.unpack(">Q", blob[i + 8:i + 16])[0]
            hdr = 16
        elif size == 0:
            size = len(blob) - i
        assert size >= hdr and i + size <= len(blob), f"broken box at {i}"
        found.append((blob[i + 4:i + 8], i, size, hdr))
        i += size
    return found


def _mp4_child(blob: bytes, typ: bytes) -> bytes:
    for found, start, size, _ in _box_payload_children(blob):
        if found == typ:
            return blob[start:start + size]
    raise KeyError(typ)


def _mp4_box(typ: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + typ + payload


def _mp4_replace_child(blob: bytes, typ: bytes, new_child: bytes) -> bytes:
    out = b""
    replaced = False
    for found, start, size, _ in _box_payload_children(blob):
        if found == typ:
            out += new_child
            replaced = True
        else:
            out += blob[start:start + size]
    assert replaced, f"no {typ!r} child to replace"
    return _mp4_box(blob[4:8], out)


def _mp4_with_absolute_dref(base: Path, external: Path, target: Path) -> Path:
    """Rewrite a real ffmpeg m4a so its samples live in an absolute-path dref.

    ffmpeg only follows such a reference with both ``-enable_drefs 1`` and
    ``-use_absolute_path 1``; the product sets neither (and pins
    ``-enable_drefs 0``), so the same file proves both sides on this host.
    """
    data = base.read_bytes()
    top = _box_payload_children(data, first=0)
    mdat = [b for b in top if b[0] == b"mdat"][0]
    mdat_start, mdat_size, mdat_hdr = mdat[1], mdat[2], mdat[3]
    external.write_bytes(data[mdat_start + mdat_hdr:mdat_start + mdat_size])

    moov = [data[start:start + size] for typ, start, size, _ in top if typ == b"moov"][0]
    trak = _mp4_child(moov, b"trak")
    mdia = _mp4_child(trak, b"mdia")
    minf = _mp4_child(mdia, b"minf")
    stbl = _mp4_child(minf, b"stbl")
    dinf = _mp4_child(minf, b"dinf")

    stco = _mp4_child(stbl, b"stco")
    entries = struct.unpack(">I", stco[12:16])[0]
    offsets = struct.unpack(">%dI" % entries, stco[16:16 + entries * 4])
    relative = mdat_start + mdat_hdr
    new_stco = _mp4_box(
        b"stco",
        b"\x00\x00\x00\x00" + struct.pack(">I", entries)
        + struct.pack(">%dI" % entries, *[offset - relative for offset in offsets]),
    )
    stbl = _mp4_replace_child(stbl, b"stco", new_stco)
    minf = _mp4_replace_child(minf, b"stbl", stbl)

    # Macintosh alias record ('alis'): ffmpeg's mov demuxer is the only dref
    # form it can parse.  content before the record is 158 bytes, then a
    # type=2 (absolute path) record with the path padded to an even length.
    content = bytearray(158)
    raw_path = str(external).encode()
    record = struct.pack(">HH", 2, len(raw_path)) + raw_path
    if len(raw_path) & 1:
        record += b"\x00"
    content += record
    alis = _mp4_box(b"alis", bytes(content))
    dref = _mp4_box(b"dref", b"\x00\x00\x00\x00" + struct.pack(">I", 1) + alis)
    dinf = _mp4_replace_child(dinf, b"dref", dref)
    minf = _mp4_replace_child(minf, b"dinf", dinf)
    mdia = _mp4_replace_child(mdia, b"minf", minf)
    trak = _mp4_replace_child(trak, b"mdia", mdia)
    moov = _mp4_replace_child(moov, b"trak", trak)

    out = bytearray()
    for typ, start, size, hdr in top:
        if typ == b"moov":
            out += moov
        elif typ == b"mdat":
            out += data[start:start + hdr] + b"\x00" * (size - hdr)
        else:
            out += data[start:start + size]
    target.write_bytes(bytes(out))
    return target


def test_mp4_external_data_reference_is_never_opened(tmp_path: Path) -> None:
    """rv1 low: an absolute dref works when enabled, and is dead in our argv."""
    ffmpeg = _ffmpeg_path()
    source = tmp_path / "source.wav"
    source.write_bytes(_wav_payload(2.0))
    base = tmp_path / "base.m4a"
    _encode_audio(ffmpeg, source, base, ["-c:a", "aac", "-b:a", "64k", "-f", "mp4"])
    external = tmp_path / "dref-data.bin"
    patched = _mp4_with_absolute_dref(base, external, tmp_path / "dref.mp4")

    tail = [
        "-t", "3", "-vn", "-ac", "1", "-ar", str(vw.ASR_SAMPLE_RATE),
        "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1",
    ]
    control = subprocess.run(  # noqa: S603 - proving the vector is real
        [
            ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1",
            "-protocol_whitelist", "file", "-enable_drefs", "1",
            "-use_absolute_path", "1", "-f", "mp4", "-i", str(patched),
        ] + tail,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=60,
    )
    assert control.returncode == 0, control.stderr[:400]
    assert len(control.stdout) >= int(1.5 * vw.ASR_BYTES_PER_SECOND), (
        f"control is dead: dref-enabled ffmpeg decoded {len(control.stdout)} bytes"
    )

    product = vw._decoder_argv(ffmpeg, "mp4", source=str(patched))
    product[product.index("-loglevel") + 1] = "warning"
    insert_at = product.index("-enable_drefs") + 2
    product[insert_at:insert_at] = ["-use_absolute_path", "1"]
    blocked = subprocess.run(  # noqa: S603 - product argv, one option louder
        product, stdin=subprocess.DEVNULL, capture_output=True, timeout=60
    )
    assert blocked.stdout == b"", f"dref bytes reached the decoder: {len(blocked.stdout)}"
    assert b"Skipped opening external track" in blocked.stderr, blocked.stderr[:400]
