"""Same-origin HTTP voice endpoints for the web chat: speech in, speech out.

Two routes served by ``web_server``:

- ``POST /api/voice/asr``: one browser recording (<= 60 s, <= 5 MB) -> text.
- ``POST /api/voice/tts``: reply text (<= 2000 chars) -> one playable MP3.

Voice choice (Sir's rule, 2026-10-30): one reply is spoken by **one** voice,
never switching mid-sentence.

- Chinese-dominant text -> Volcengine ``seed-tts-2.0`` voice 思思
  (``zh_female_shuangkuaisisi_uranus_bigtts``), no metallic timbre filter.
- English reply, or a roughly half-and-half mix -> the Piper "Jarvis" clone,
  reading **only the English part**; CJK characters are stripped from speech.
- ``【中文】`` marker (GDDXX-Jarvis ``split_reply`` shape): the English body is
  read by Jarvis, the Chinese meaning after the marker is a display-only
  subtitle.  An empty English body falls back to 思思 reading the Chinese.

This module owns one dedicated event-loop thread because every provider under
``voice/`` is asyncio based, while the HTTP adapter is a thread-per-request
synchronous server.  Backends are built lazily on first use, every operation is
bounded by a concurrency slot and a total deadline, and the resident Piper /
SenseVoice workers are closed after an idle period so the 7.3 GB server does
not carry them forever.

Nothing here writes to the production conversation timeline: ASR returns text
only, and the front end sends that text through the existing ``/api/chat``.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import subprocess
import sys
import tempfile
import signal
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

LOG = logging.getLogger("jarvis.voice_web")

# --- request limits (mirrored by the HTTP adapter) -------------------------
MAX_TTS_CHARS = 2000
MAX_TTS_SEGMENTS = 200
MAX_ASR_BYTES = 5 * 1024 * 1024
MAX_ASR_SECONDS = 60.0
MIN_ASR_SECONDS = 0.15
ASR_SAMPLE_RATE = 16000
ASR_BYTES_PER_SECOND = ASR_SAMPLE_RATE * 2
TTS_SAMPLE_RATE = 24000
TTS_BITRATE_KBPS = 64
MAX_TTS_AUDIO_BYTES = 32 * 1024 * 1024

# --- voice decision --------------------------------------------------------
# Sir 10-30: strip isolated English words that sit inside Chinese prose
# (Sir/JARVIS/CPU/API/model identifiers) before measuring; Chinese must own at
# least this share of the remaining letters for 思思 to read the whole reply.
ZH_SHARE_THRESHOLD = 0.60
REPLY_MARKER = "【中文】"
ENGLISH_ORIGINAL_MARKER = "【英文原文】"
# Case-insensitive product/address words that do not make a Chinese reply English.
IGNORABLE_ENGLISH = frozenset(
    {
        "sir",
        "jarvis",
        "ai",
        "api",
        "app",
        "bug",
        "ceo",
        "cpu",
        "css",
        "cto",
        "dns",
        "excel",
        "faq",
        "gpu",
        "gpt",
        "hdd",
        "hdmi",
        "html",
        "http",
        "https",
        "id",
        "ios",
        "ip",
        "ipad",
        "iphone",
        "java",
        "js",
        "json",
        "linux",
        "llm",
        "mac",
        "macos",
        "ok",
        "okay",
        "pdf",
        "python",
        "ram",
        "sdk",
        "sql",
        "ssh",
        "ssd",
        "token",
        "uri",
        "url",
        "usb",
        "wifi",
        "windows",
        "word",
        "xml",
    }
)
_IGNORABLE_RE = re.compile(
    r"\b(?:" + "|".join(sorted(IGNORABLE_ENGLISH, key=len, reverse=True)) + r")(?:'s)?\b",
    re.IGNORECASE,
)
# ALL-CAPS abbreviations (JARVIS, CPU, API...) and model identifiers (H100,
# GPT-4, RTX4090, iPhone15) are label-like, not prose.
_ACRONYM_RE = re.compile(r"\b[A-Z]{2,8}\b")
_MODEL_TOKEN_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)*\d+[A-Za-z0-9._-]*\b")

# --- deadlines and bounds --------------------------------------------------
TTS_TIMEOUT = 120.0
CLOUD_ASR_TIMEOUT = 15.0
LOCAL_ASR_TIMEOUT = 30.0
FFMPEG_DECODE_TIMEOUT = 25.0
FFMPEG_JOIN_TIMEOUT = 30.0
CHILD_CPU_SECONDS = 30
CHILD_ADDRESS_SPACE_BYTES = 1024 * 1024 * 1024
TTS_SLOTS = 2
ASR_SLOTS = 2
SLOT_WAIT_SECONDS = 8.0
IDLE_SECONDS = 600.0
IDLE_POLL_SECONDS = 60.0
CHUNK_CHARS = 300
CACHE_TTL_SECONDS = 300.0
CACHE_MAX_ENTRIES = 32
CACHE_MAX_BYTES = 24 * 1024 * 1024

SPEAKER_ENV = "JARVIS_VOICE_WEB_SPEAKER"

ACCEPTED_AUDIO_TYPES = frozenset(
    {
        "audio/webm",
        "audio/ogg",
        "audio/wav",
        "audio/x-wav",
        "audio/wave",
        "audio/mp4",
        "audio/mpeg",
        "audio/mp3",
        "application/octet-stream",
    }
)
# sniff_container() label -> the one ffmpeg demuxer we allow for that label.
# Only single-file containers are here: playlist demuxers (hls, concat,
# ffconcat, dash) have no entry, so an upload can never be interpreted as one.
DECODER_DEMUXERS = {
    "wav": "wav",
    "mp3": "mp3",
    "ogg": "ogg",
    "webm": "webm",
    "mp4": "mp4",
}
# Uploaded bytes arrive on stdin, so ``pipe`` is the only protocol the decoder
# may ever open.  ffmpeg's own default nested whitelist is ``file,crypto,data``
# (i.e. local files are readable by a crafted playlist), which is exactly the
# hole red-team rv1 found.
DECODER_PROTOCOLS = "pipe"
# MP4 is the one container that may need a backwards seek: a non-faststart
# recording keeps its ``moov`` index after ``mdat``, and a pipe cannot seek
# back to the samples.  Those uploads go to a private 0600 file instead, so
# the whitelist shrinks to ``file`` (the one path we just wrote) and external
# data references stay disabled explicitly.
MP4_DECODER_PROTOCOLS = "file"

_CJK_RANGES: tuple[tuple[int, int], ...] = (
    (0x4E00, 0x9FFF),
    (0x3400, 0x4DBF),
    (0xF900, 0xFAFF),
    (0x3040, 0x30FF),
    (0x3000, 0x303F),
    (0xAC00, 0xD7A3),
)
# Full-width/vertical punctuation is not a letter (so it never counts toward
# the Chinese share) but must still never reach Piper's English phonemizer.
_CJK_PUNCT_RANGES: tuple[tuple[int, int], ...] = (
    (0xFE30, 0xFE4F),
    (0xFF00, 0xFFEF),
)
_SENTENCE_END = frozenset("。！？!?；;…\n")
_CLOSERS = frozenset("”’」』）)】]\"'")
_SECONDARY_BREAK = frozenset("，,、：:")
_ABBREVIATIONS = frozenset(
    {"mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc", "e.g", "i.e", "fig", "no"}
)
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff"), None)
_MARKER_RE = re.compile(r"(?m)^[ \t]*" + REPLY_MARKER + r"[ \t]*[:：]?[ \t]*")
_ENGLISH_ORIGINAL_RE = re.compile(
    r"(?m)^[ \t]*" + ENGLISH_ORIGINAL_MARKER + r"[ \t]*[:：]?[ \t]*"
)


class VoiceWebError(RuntimeError):
    """Sanitized failure with a stable client-facing code and HTTP status."""

    def __init__(self, code: str, status: int = 502) -> None:
        self.code = code
        self.status = status
        super().__init__(code)


@dataclass(frozen=True)
class ReplySplit:
    """One reply's speech plan: what to read, what to show, which voice."""

    spoken: str
    subtitle_zh: str
    voice: str
    source: str


@dataclass(frozen=True)
class TtsResult:
    audio: bytes
    mime: str
    engines: tuple[str, ...]
    cached: bool
    sentences: int
    voice: str
    spoken: str
    subtitle_zh: str


# ---------------------------------------------------------------------------
# Text -> one voice decision (pure functions, unit tested)
# ---------------------------------------------------------------------------


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return any(low <= code <= high for low, high in _CJK_RANGES)


def _speakable(text: str) -> bool:
    return any(ch.isalnum() or _is_cjk(ch) for ch in text)


def strip_cjk(text: str) -> str:
    """Remove CJK characters/punctuation so Piper never reads Chinese text."""
    kept = []
    for ch in text:
        code = ord(ch)
        if _is_cjk(ch) or any(low <= code <= high for low, high in _CJK_PUNCT_RANGES):
            continue
        kept.append(ch)
    return re.sub(r"\s+", " ", "".join(kept)).strip(" \t\r\n,;:、-—")


def cjk_share(text: str) -> float | None:
    """Chinese share of the letters left after dropping label-like English.

    ``None`` means the text carries no letters at all (punctuation only).
    """
    reduced = _MODEL_TOKEN_RE.sub(" ", text)
    reduced = _ACRONYM_RE.sub(" ", reduced)
    reduced = _IGNORABLE_RE.sub(" ", reduced)
    cjk = sum(1 for ch in reduced if _is_cjk(ch))
    latin = sum(1 for ch in reduced if ch.isascii() and ch.isalpha())
    total = cjk + latin
    if total == 0:
        return None
    return cjk / total


def choose_voice(text: str) -> str:
    """Return ``"zh"`` (思思) or ``"en"`` (Piper Jarvis) for the whole reply."""
    share = cjk_share(text)
    if share is None:
        return "zh"
    return "zh" if share >= ZH_SHARE_THRESHOLD else "en"


def split_reply(text: str) -> ReplySplit:
    """Split one reply into (spoken text, Chinese subtitle, single voice).

    Mirrors GDDXX-Jarvis's ``split_reply``: a ``【中文】`` line marks a
    display-only Chinese translation of the English body.  Without that marker
    the whole-reply ratio rule decides.  When an English-mode reply contains
    nothing but CJK after stripping (e.g. the English body was empty), 思思
    reads the Chinese instead of returning silence.
    """
    cleaned = text.translate(_ZERO_WIDTH).replace("\x00", "").strip()
    if not cleaned:
        return ReplySplit("", "", "zh", "empty")
    # keep_both: Chinese translation, then 【英文原文】 and the full English.
    # Only the Chinese part is spoken or shown as subtitle_zh; the original is
    # for display in the timeline and must never reach the TTS provider.
    original_match = _ENGLISH_ORIGINAL_RE.search(cleaned)
    if original_match is not None:
        chinese = cleaned[: original_match.start()].strip()
        # Only the language fix builds this shape, and its first half is the
        # Chinese translation. If that half has no readable Chinese (a model or
        # a caller assembled it wrongly), there is nothing safe to read aloud.
        if _speakable(chinese) and any(_is_cjk(ch) for ch in chinese):
            return ReplySplit(chinese, chinese, "zh", "keep_both")
        return ReplySplit("", "", "zh", "keep_both")
    match = _MARKER_RE.search(cleaned)
    if match is not None:
        english = strip_cjk(cleaned[: match.start()])
        chinese = cleaned[match.end() :].strip()
        if _speakable(english):
            return ReplySplit(english, chinese, "en", "marker")
        if _speakable(chinese):
            return ReplySplit(chinese, chinese, "zh", "marker")
        return ReplySplit("", "", "zh", "marker")
    voice = choose_voice(cleaned)
    if voice == "zh":
        return ReplySplit(cleaned, "", "zh", "rule")
    english = strip_cjk(cleaned)
    if not _speakable(english):
        return ReplySplit(cleaned, "", "zh", "rule")
    return ReplySplit(english, "", "en", "rule")


def _split_long(piece: str, max_chars: int) -> list[str]:
    """Break an over-long sentence at punctuation, then spaces, then hard cuts."""
    parts: list[str] = []
    rest = piece
    while len(rest) > max_chars:
        window = rest[:max_chars]
        cut = -1
        floor = max_chars // 2
        for index in range(len(window) - 1, floor - 1, -1):
            if window[index] in _SECONDARY_BREAK:
                cut = index + 1
                break
        if cut <= 0:
            space = window.rfind(" ")
            if space > floor:
                cut = space + 1
        if cut <= 0:
            cut = max_chars
        parts.append(rest[:cut].strip())
        rest = rest[cut:].lstrip()
    if rest.strip():
        parts.append(rest.strip())
    return [part for part in parts if _speakable(part)]


def split_sentences(text: str, *, max_chars: int = 180) -> list[str]:
    """Split text into speakable sentences, preserving order.

    Used only to bound individual provider calls (one voice is kept for the
    whole reply).  A sentence ends at CJK/English terminal punctuation, a
    newline, or ``max_chars``.  Splitting "Mr. Smith" in two is harmless; the
    same voice reads both halves in order.
    """
    normalized = text.translate(_ZERO_WIDTH).replace("\r\n", "\n").replace("\r", "\n")
    sentences: list[str] = []
    buffer: list[str] = []

    def flush() -> None:
        piece = "".join(buffer).strip()
        buffer.clear()
        if piece and _speakable(piece):
            sentences.extend(_split_long(piece, max_chars))

    index = 0
    length = len(normalized)
    while index < length:
        char = normalized[index]
        buffer.append(char)
        if char in _SENTENCE_END:
            cursor = index + 1
            while cursor < length and normalized[cursor] in _CLOSERS:
                buffer.append(normalized[cursor])
                cursor += 1
            flush()
            index = cursor
            continue
        if char == ".":
            previous = normalized[index - 1] if index else ""
            following = normalized[index + 1] if index + 1 < length else ""
            word = "".join(buffer).strip().rsplit(" ", 1)[-1].rstrip(".").lower()
            if (
                (following == "" or following.isspace() or following in _CLOSERS)
                and not previous.isdigit()
                and word not in _ABBREVIATIONS
            ):
                flush()
        index += 1
    flush()
    return sentences


def chunk_text(text: str, *, max_chars: int = CHUNK_CHARS) -> list[str]:
    """Sentence-aware chunks for provider calls, all read by the same voice."""
    sentences = split_sentences(text, max_chars=max_chars)
    if not sentences:
        return [text.strip()] if text.strip() else []
    chunks: list[str] = []
    current = ""
    joiner = " " if _is_latinish(sentences[0]) else ""
    for sentence in sentences:
        candidate = sentence if not current else current + joiner + sentence
        if current and len(candidate) > max_chars:
            chunks.append(current)
            current = sentence
            joiner = "" if _is_cjk(sentence[0]) else " "
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def _is_latinish(text: str) -> bool:
    letters = [ch for ch in text if ch.isalpha()]
    return bool(letters) and not any(_is_cjk(ch) for ch in letters[:1])


def normalize_language(value: object) -> str | None:
    """Map provider language labels onto the two voices we can actually route."""
    if not isinstance(value, str) or not value.strip():
        return None
    label = value.strip().lower().replace("_", "-")
    if label.startswith("zh") or label in {"chinese", "mandarin", "中文"}:
        return "zh"
    if label.startswith("en") or label in {"english"}:
        return "en"
    return label[:16]


def sniff_container(payload: bytes) -> str | None:
    """Best-effort container check so HTML/JSON never reaches ffmpeg."""
    if len(payload) < 12:
        return None
    if payload[:4] == b"\x1aE\xdf\xa3":
        return "webm"
    if payload[:4] == b"OggS":
        return "ogg"
    if payload[:4] == b"RIFF" and payload[8:12] == b"WAVE":
        return "wav"
    if payload[4:8] == b"ftyp":
        return "mp4"
    if payload[:3] == b"ID3" or (payload[0] == 0xFF and payload[1] & 0xE0 == 0xE0):
        return "mp3"
    return None


# ---------------------------------------------------------------------------
# Small bounded cache and hardening helpers
# ---------------------------------------------------------------------------


class TtsCache:
    """Short-lived, size-bounded cache keyed by the exact reply text."""

    def __init__(
        self,
        *,
        ttl: float = CACHE_TTL_SECONDS,
        max_entries: int = CACHE_MAX_ENTRIES,
        max_bytes: int = CACHE_MAX_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._clock = clock
        self._lock = threading.Lock()
        self._data: OrderedDict[str, tuple[float, bytes, tuple[str, ...]]] = OrderedDict()
        self._bytes = 0

    def get(self, key: str) -> tuple[bytes, tuple[str, ...]] | None:
        with self._lock:
            item = self._data.get(key)
            if item is None:
                return None
            stored_at, audio, engines = item
            if self._clock() - stored_at > self._ttl:
                self._data.pop(key, None)
                self._bytes -= len(audio)
                return None
            self._data.move_to_end(key)
            return audio, engines

    def put(self, key: str, audio: bytes, engines: tuple[str, ...]) -> None:
        if not audio or len(audio) > self._max_bytes:
            return
        with self._lock:
            previous = self._data.pop(key, None)
            if previous is not None:
                self._bytes -= len(previous[1])
            self._data[key] = (self._clock(), audio, engines)
            self._bytes += len(audio)
            while self._data and (
                len(self._data) > self._max_entries or self._bytes > self._max_bytes
            ):
                _, (_, evicted, _) = self._data.popitem(last=False)
                self._bytes -= len(evicted)


def cache_key(text: str) -> str:
    return hashlib.sha256(("v1\x00" + text).encode("utf-8")).hexdigest()


class ChildLimitError(RuntimeError):
    """The decoder child could not be proven capped; the caller must refuse."""


def _child_caps() -> tuple[int, int]:
    """(CPU seconds, address-space bytes) every decoder child must carry."""
    return CHILD_CPU_SECONDS, CHILD_ADDRESS_SPACE_BYTES


# Red-team rv3 medium: the caps used to be applied by the parent *after* the
# spawn, so ffmpeg could already be parsing the upload while it still ran
# unlimited -- an mp4 is on disk (and readable) before the spawn happens.  The
# decoder is therefore never exec'd directly: this shim sets both rlimits,
# reads them back, and only then ``execv``s ffmpeg.  ``execve`` keeps rlimits,
# so ffmpeg's first instruction already runs inside them and there is no
# window at all, not even a short one.  Anything that goes wrong exits with a
# dedicated code before ffmpeg exists, and the parent refuses the decode.
CHILD_LIMIT_SHIM = r"""
# Inline decoder shim.  argv after "-c": -- <ready-fd> <cpu> <address-space>
# <ffmpeg> [ffmpeg argv...].  One byte on <ready-fd> means "caps are live on
# this pid"; it is written only after both rlimits are set and read back.
import os
import resource
import sys


def _fail(tag, code):
    try:
        os.write(2, (tag + "\n").encode("ascii", "replace"))
    except OSError:
        pass
    os._exit(code)


args = sys.argv[1:]
if len(args) < 5 or args[0] != "--":
    _fail("limit:bad_argv", 120)
try:
    ready_fd = int(args[1])
    cpu = int(args[2])
    address_space = int(args[3])
except ValueError:
    _fail("limit:bad_argv", 120)
if cpu <= 0 or address_space <= 0:
    # -1 means "unlimited" to setrlimit; a non-positive cap is a misconfiguration
    # that must refuse rather than silently remove the cap.
    _fail("limit:bad_values", 120)
argv = args[4:]
try:
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
    if resource.getrlimit(resource.RLIMIT_CPU) != (cpu, cpu):
        _fail("limit:not_applied", 120)
    # 地址空间上限：Linux 支持 RLIMIT_AS；macOS 内核不支持（RLIMIT_AS/DATA 均
    # ValueError），此时写 b"c" 表示"只有 CPU 上限生效"，父进程必须挂外部内存
    # 监视器（超阈值 kill）。绝不假装内存上限存在。非 Darwin 平台若两种
    # memory 上限都设不上，仍按 fail closed 拒绝 decode（ML 侧语义）。
    space_key = b"1"
    try:
        resource.setrlimit(resource.RLIMIT_AS, (address_space, address_space))
        if resource.getrlimit(resource.RLIMIT_AS) != (address_space, address_space):
            raise ValueError("as_not_applied")
    except (ValueError, OSError):
        space_key = b"c"
        try:
            resource.setrlimit(resource.RLIMIT_DATA, (address_space, address_space))
            if resource.getrlimit(resource.RLIMIT_DATA) == (address_space, address_space):
                space_key = b"d"
        except (ValueError, OSError):
            pass
    if space_key == b"c" and sys.platform != "darwin":
        _fail("limit:not_applied", 120)
except Exception as exc:
    _fail("limit:" + type(exc).__name__, 120)
try:
    os.write(ready_fd, space_key)
    os.close(ready_fd)
except OSError:
    os._exit(120)
try:
    os.execv(argv[0], argv)
except OSError as exc:
    _fail("exec:" + type(exc).__name__, 121)
"""

SHIM_READY_BYTE = b"1"  # one byte: CPU cap + RLIMIT_AS are live on this pid
SHIM_READY_DATA = b"d"  # CPU cap + RLIMIT_DATA live (no RLIMIT_AS on this platform)
SHIM_READY_CPU_ONLY = b"c"  # CPU cap live; address space NOT capped -> parent must monitor
SHIM_EXEC_FAILED = 121  # shim exit code: caps proven, but execv(ffmpeg) failed
CHILD_READY_TIMEOUT = 5.0
_SHIM_REASON_RE = re.compile(r"^(?:limit|exec):[A-Za-z_]+$")


def _shim_interpreter() -> str:
    """Interpreter that runs the cap shim; empty means we cannot cap anything."""
    return sys.executable


def _decoder_launch_argv(
    ffmpeg: str, demuxer: str, *, source: str, ready_fd: int
) -> list[str]:
    """Interpreter running :data:`CHILD_LIMIT_SHIM`, then ffmpeg's own argv.

    ``-I`` keeps the shim isolated: no ``PYTHONPATH``, no cwd and no user site
    on ``sys.path``, so the ``resource`` module it uses is the stdlib one and
    not something a writable directory could shadow.
    """
    interpreter = _shim_interpreter()
    if not interpreter:
        raise ChildLimitError("no_interpreter")
    cpu, address_space = _child_caps()
    return [
        interpreter,
        "-I",
        "-c",
        CHILD_LIMIT_SHIM,
        "--",
        str(ready_fd),
        str(cpu),
        str(address_space),
        *_decoder_argv(ffmpeg, demuxer, source=source),
    ]


def _await_child_caps(ready_fd: int) -> str | None:
    """True only when this very child proved the caps live, before its exec.

    The shim holds the write end until it has set *and* read back both
    rlimits; EOF without the byte means it died first, and a timeout means it
    is stuck -- both are refusals, never "assume it landed".
    """
    import select

    deadline = time.monotonic() + CHILD_READY_TIMEOUT
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            readable, _, _ = select.select([ready_fd], [], [], remaining)
            if not readable:
                return None
            chunk = os.read(ready_fd, 1)
        except OSError:
            return None
        if chunk == SHIM_READY_BYTE:
            return "address_space"
        if chunk == SHIM_READY_DATA:
            return "data"
        if chunk == SHIM_READY_CPU_ONLY:
            # 本平台设不了地址空间上限（macOS）：只有 CPU 上限。父进程必须挂监视器。
            return "cpu_only"
        if not chunk:
            return None


def _shim_reason(stderr: bytes) -> str:
    """The shim's own refusal tag, never a path or an ffmpeg diagnostic."""
    for line in stderr.decode("utf-8", "replace").splitlines():
        if _SHIM_REASON_RE.match(line.strip()):
            return line.strip()
    return "no_signal"


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class VoiceWebService:
    """Thread-safe facade the HTTP handler calls; all provider work runs in one loop."""

    def __init__(
        self,
        *,
        chinese_factory: Callable[[], Any] | None = None,
        english_factory: Callable[[], Any] | None = None,
        asr_cloud: Callable[[bytes], dict[str, Any]] | None = None,
        local_asr_factory: Callable[[], Any] | None = None,
        speaker_factory: Callable[[], Any] | None = None,
        decoder: Callable[[bytes, str], bytes] | None = None,
        concat: Callable[[list[bytes]], bytes] | None = None,
        ffmpeg_resolver: Callable[[], str | None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        idle_seconds: float = IDLE_SECONDS,
        tts_timeout: float = TTS_TIMEOUT,
        cloud_asr_timeout: float = CLOUD_ASR_TIMEOUT,
        local_asr_timeout: float = LOCAL_ASR_TIMEOUT,
        slot_wait: float = SLOT_WAIT_SECONDS,
        speaker_enabled: bool | None = None,
        cache: TtsCache | None = None,
    ) -> None:
        self._chinese_factory = chinese_factory
        self._english_factory = english_factory
        self._asr_cloud = asr_cloud
        self._local_asr_factory = local_asr_factory
        self._speaker_factory = speaker_factory
        self._decoder = decoder
        self._concat = concat
        self._ffmpeg_resolver = ffmpeg_resolver
        self._clock = clock
        self._idle_seconds = idle_seconds
        self._tts_timeout = tts_timeout
        self._cloud_asr_timeout = cloud_asr_timeout
        self._local_asr_timeout = local_asr_timeout
        self._slot_wait = slot_wait
        self._speaker_enabled = (
            os.environ.get(SPEAKER_ENV, "").strip().lower() in {"1", "on", "true"}
            if speaker_enabled is None
            else speaker_enabled
        )
        self._cache = cache or TtsCache(clock=clock)
        self._tts_slots = threading.BoundedSemaphore(TTS_SLOTS)
        self._asr_slots = threading.BoundedSemaphore(ASR_SLOTS)
        self._state_lock = threading.Lock()
        self._last_used = clock()
        self._inflight = 0
        self._closed = False
        self._stop = threading.Event()
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="voice-web", daemon=True)
        self._thread.start()
        self._reaper = (
            threading.Thread(target=self._reap_idle, name="voice-web-idle", daemon=True)
            if idle_seconds > 0
            else None
        )
        if self._reaper is not None:
            self._reaper.start()
        # Loop-owned state; only touched from coroutines running in self._loop.
        self._init_lock = asyncio.Lock()
        self._synth_lock = asyncio.Lock()
        self._chinese: Any = None
        self._english: Any = None
        self._backends_ready = False
        self._local_asr: Any = None
        self._local_asr_checked = False
        self._speaker: Any = None

    # -- lifecycle ---------------------------------------------------------

    def close(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
        self._stop.set()
        try:
            self._call(self._aclose_backends(), timeout=5.0, timeout_code="tts_failed")
        except Exception:  # noqa: BLE001 - shutdown must not raise
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=3.0)

    def _reap_idle(self) -> None:
        while not self._stop.wait(IDLE_POLL_SECONDS):
            with self._state_lock:
                idle = self._clock() - self._last_used
                inflight = self._inflight
            if inflight or idle < self._idle_seconds:
                continue
            try:
                self._call(self._aclose_backends(), timeout=15.0, timeout_code="tts_failed")
                LOG.info("voice_web_idle_reaped idle_seconds=%.0f", idle)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("voice_web_idle_reap_failed error_type=%s", type(exc).__name__)

    def _touch(self) -> None:
        with self._state_lock:
            self._last_used = self._clock()
            self._inflight += 1

    def _done(self) -> None:
        with self._state_lock:
            self._last_used = self._clock()
            self._inflight = max(0, self._inflight - 1)

    def _call(self, coro: Any, *, timeout: float, timeout_code: str) -> Any:
        """Run one coroutine on the voice loop and enforce a total deadline."""
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(timeout=timeout)
        except BaseException as exc:
            if not future.done():
                future.cancel()
                raise VoiceWebError(timeout_code, 504) from None
            if isinstance(exc, VoiceWebError):
                raise
            raise

    # -- TTS ---------------------------------------------------------------

    def synthesize(self, text: str) -> TtsResult:
        if not isinstance(text, str):
            raise VoiceWebError("invalid_request", 400)
        cleaned = text.replace("\x00", "").strip()
        if not cleaned:
            raise VoiceWebError("empty_text", 400)
        if len(cleaned) > MAX_TTS_CHARS:
            raise VoiceWebError("text_too_long", 400)
        plan = split_reply(cleaned)
        if not plan.spoken:
            raise VoiceWebError("empty_text", 400)
        key = cache_key(cleaned)
        cached = self._cache.get(key)
        if cached is not None:
            audio, engines = cached
            return TtsResult(
                audio, "audio/mpeg", engines, True, 0, plan.voice, plan.spoken, plan.subtitle_zh
            )
        if not self._tts_slots.acquire(timeout=self._slot_wait):
            raise VoiceWebError("voice_busy", 503)
        self._touch()
        try:
            audio, engines, sentences = self._call(
                self._synthesize_async(plan), timeout=self._tts_timeout, timeout_code="tts_timeout"
            )
        except VoiceWebError:
            raise
        except Exception as exc:  # noqa: BLE001 - never leak provider detail
            LOG.warning("voice_web_tts_failed error_type=%s", type(exc).__name__)
            raise VoiceWebError("tts_failed", 502) from None
        finally:
            self._tts_slots.release()
            self._done()
        self._cache.put(key, audio, engines)
        return TtsResult(
            audio, "audio/mpeg", engines, False, sentences, plan.voice, plan.spoken, plan.subtitle_zh
        )

    async def _synthesize_async(self, plan: ReplySplit) -> tuple[bytes, tuple[str, ...], int]:
        chunks = chunk_text(plan.spoken)
        if not chunks:
            raise VoiceWebError("empty_text", 400)
        if len(chunks) > MAX_TTS_SEGMENTS:
            raise VoiceWebError("text_too_long", 400)
        await self._ensure_backends()
        import voice_piper

        # One voice for the whole reply.  LanguageRoutedSpeech still supplies
        # the tested "Piper failed before any audio -> Chinese leg reads it"
        # fallback; its detector is pinned to this reply's decision so the
        # engine's own 15% per-text rule cannot change voice mid-reply.
        wanted = plan.voice

        def pinned(_text: str) -> str:
            return "en" if wanted == "en" else "zh"

        route = voice_piper.LanguageRoutedSpeech(self._chinese, self._english, detect=pinned)
        parts: list[bytes] = []
        async with self._synth_lock:
            for chunk in chunks:
                collected: list[bytes] = []
                try:
                    async for piece in route.synthesize(chunk):
                        if piece:
                            collected.append(piece)
                except VoiceWebError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("voice_web_tts_chunk_failed error_type=%s", type(exc).__name__)
                    raise VoiceWebError("tts_failed", 502) from None
                audio = b"".join(collected)
                if not audio:
                    LOG.warning("voice_web_tts_empty_chunk")
                    raise VoiceWebError("tts_empty_audio", 502)
                parts.append(audio)
        engine = "piper" if route.english_served > 0 else "volcengine"
        joined = await self._join(parts)
        if not joined or len(joined) > MAX_TTS_AUDIO_BYTES:
            raise VoiceWebError("tts_failed", 502)
        return joined, (engine,), len(chunks)

    async def _ensure_backends(self) -> None:
        if self._backends_ready:
            return
        async with self._init_lock:
            if self._backends_ready:
                return
            chinese = await asyncio.to_thread(self._make_chinese)
            english = None
            if self._english_factory is not None:
                try:
                    english = await asyncio.to_thread(self._english_factory)
                except Exception as exc:  # noqa: BLE001 - degrade, never fail the route
                    LOG.warning("voice_web_piper_unavailable error_type=%s", type(exc).__name__)
            self._chinese = chinese
            self._english = english
            self._backends_ready = True
            LOG.info(
                "voice_web_tts_ready chinese=%s english=%s",
                getattr(chinese, "voice", "unknown"),
                "piper" if english is not None else "unavailable",
            )

    def _make_chinese(self) -> Any:
        if self._chinese_factory is not None:
            return self._chinese_factory()
        return _default_chinese()

    async def _join(self, parts: list[bytes]) -> bytes:
        if len(parts) == 1:
            return parts[0]
        if self._concat is not None:
            return self._concat(parts)
        raw = b"".join(parts)
        ffmpeg = await asyncio.to_thread(self._resolve_ffmpeg)
        if ffmpeg is None:
            # Both legs emit the same 24 kHz mono MP3 shape; frame concatenation
            # stays decodable.  Never silence, never an error.
            LOG.warning("voice_web_concat_without_ffmpeg parts=%d", len(parts))
            return raw
        argv = [
            ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "mp3",
            "-i",
            "pipe:0",
            "-ar",
            str(TTS_SAMPLE_RATE),
            "-ac",
            "1",
            "-c:a",
            "libmp3lame",
            "-b:a",
            f"{TTS_BITRATE_KBPS}k",
            "-map_metadata",
            "-1",
            "-id3v2_version",
            "0",
            "-write_xing",
            "0",
            "-f",
            "mp3",
            "pipe:1",
        ]
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(FFMPEG_JOIN_TIMEOUT):
                out, _ = await proc.communicate(input=raw)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            LOG.warning("voice_web_concat_timeout")
            return raw
        if proc.returncode != 0 or not out:
            LOG.warning("voice_web_concat_failed returncode=%s", proc.returncode)
            return raw
        return out

    # -- ASR ---------------------------------------------------------------

    def transcribe(self, payload: bytes, content_type: str) -> dict[str, Any]:
        media_type = (content_type or "").split(";", 1)[0].strip().lower()
        if media_type not in ACCEPTED_AUDIO_TYPES:
            raise VoiceWebError("unsupported_media_type", 415)
        if not payload:
            raise VoiceWebError("invalid_audio", 400)
        if len(payload) > MAX_ASR_BYTES:
            raise VoiceWebError("audio_too_large", 413)
        if sniff_container(payload) is None:
            raise VoiceWebError("invalid_audio", 400)
        if not self._asr_slots.acquire(timeout=self._slot_wait):
            raise VoiceWebError("voice_busy", 503)
        self._touch()
        started = self._clock()
        try:
            pcm = self._decode(payload, media_type)
            result = self._call(
                self._transcribe_async(pcm),
                timeout=CLOUD_ASR_TIMEOUT + LOCAL_ASR_TIMEOUT + 5,
                timeout_code="asr_timeout",
            )
            speaker = self._speaker_field(pcm)
        except VoiceWebError:
            raise
        except Exception as exc:  # noqa: BLE001
            LOG.warning("voice_web_asr_failed error_type=%s", type(exc).__name__)
            raise VoiceWebError("asr_failed", 502) from None
        finally:
            self._asr_slots.release()
            self._done()
        text = result.get("text") if isinstance(result, dict) else None
        if not isinstance(text, str) or not text.strip():
            raise VoiceWebError("no_speech_recognized", 422)
        response: dict[str, Any] = {
            "text": text.strip(),
            "lang": normalize_language(result.get("language")),
            "engine": result.get("engine", "bailian"),
            "duration_ms": int(len(pcm) * 1000 / ASR_BYTES_PER_SECOND),
            "elapsed_ms": int((self._clock() - started) * 1000),
        }
        if speaker is not None:
            response["speaker"] = speaker
        return response

    def _decode(self, payload: bytes, media_type: str) -> bytes:
        decoder = self._decoder or _ffmpeg_decode
        pcm = decoder(payload, media_type)
        if not isinstance(pcm, bytes) or not pcm:
            raise VoiceWebError("invalid_audio", 400)
        seconds = len(pcm) / ASR_BYTES_PER_SECOND
        if seconds < MIN_ASR_SECONDS:
            raise VoiceWebError("audio_too_short", 400)
        if seconds > MAX_ASR_SECONDS + 0.5:
            raise VoiceWebError("audio_too_long", 413)
        return pcm[: int(MAX_ASR_SECONDS * ASR_BYTES_PER_SECOND)]

    async def _transcribe_async(self, pcm: bytes) -> dict[str, Any]:
        cloud_error: Exception | None = None
        if self._asr_cloud is not None:
            try:
                result = await asyncio.wait_for(
                    asyncio.to_thread(self._asr_cloud, pcm), self._cloud_asr_timeout
                )
                if isinstance(result, dict):
                    final = dict(result)
                    final["engine"] = "bailian"
                    return final
                raise TypeError("invalid_cloud_result")
            except Exception as exc:  # noqa: BLE001 - fallback path
                cloud_error = exc
                LOG.warning("voice_web_asr_cloud_failed error_type=%s", type(exc).__name__)
        local = await self._ensure_local_asr()
        if local is not None:
            try:
                result = await asyncio.wait_for(local.transcribe_pcm(pcm), self._local_asr_timeout)
                if isinstance(result, dict):
                    final = dict(result)
                    final["engine"] = "sensevoice"
                    return final
            except Exception as exc:  # noqa: BLE001
                LOG.warning("voice_web_asr_local_failed error_type=%s code=%s",
                            type(exc).__name__, getattr(exc, "code", "-"))
                raise VoiceWebError("asr_failed", 502) from None
        if cloud_error is not None:
            raise VoiceWebError("asr_failed", 502)
        raise VoiceWebError("asr_unavailable", 503)

    async def _ensure_local_asr(self) -> Any:
        if self._local_asr_checked:
            return self._local_asr
        async with self._init_lock:
            if self._local_asr_checked:
                return self._local_asr
            self._local_asr_checked = True
            if self._local_asr_factory is not None:
                self._local_asr = await asyncio.to_thread(self._local_asr_factory)
                return self._local_asr
            self._local_asr = await asyncio.to_thread(_default_local_asr)
            LOG.info("voice_web_asr_local %s", "ready" if self._local_asr else "unavailable")
            return self._local_asr

    def _speaker_field(self, pcm: bytes) -> dict[str, Any] | None:
        if not self._speaker_enabled:
            return None
        verifier = self._speaker
        if verifier is None:
            try:
                verifier = (self._speaker_factory or _default_speaker)()
            except Exception as exc:  # noqa: BLE001
                LOG.warning("voice_web_speaker_unavailable error_type=%s", type(exc).__name__)
                return None
            self._speaker = verifier
        try:
            outcome = verifier.is_owner(pcm)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("voice_web_speaker_failed error_type=%s", type(exc).__name__)
            return None
        if not isinstance(outcome, tuple) or len(outcome) != 2:
            return None
        is_owner, score = outcome
        if score is None:
            return None
        field: dict[str, Any] = {"score": round(float(score), 4)}
        if isinstance(is_owner, bool):
            field["is_owner"] = is_owner
        return field

    # -- shared teardown ---------------------------------------------------

    def _resolve_ffmpeg(self) -> str | None:
        if self._ffmpeg_resolver is not None:
            return self._ffmpeg_resolver()
        import voice_volcengine

        return voice_volcengine.resolve_ffmpeg()

    async def _aclose_backends(self) -> None:
        english = self._english
        self._chinese = None
        self._english = None
        self._backends_ready = False
        local, self._local_asr = self._local_asr, None
        self._local_asr_checked = False
        for name, backend in (("tts", english), ("asr", local)):
            if backend is None:
                continue
            try:
                await backend.aclose()
            except Exception as exc:  # noqa: BLE001
                LOG.warning("voice_web_close_%s_failed error_type=%s", name, type(exc).__name__)


# ---------------------------------------------------------------------------
# Default backends (lazy imports: the web server must start without voice/)
# ---------------------------------------------------------------------------


def _default_chinese() -> Any:
    """Sir's Chinese voice: Volcengine 思思 2.0, never the metallic filter."""
    import voice_volcengine

    return voice_volcengine.VolcengineTTS(
        voice=voice_volcengine.DEFAULT_VOICE,
        timbre_mode="none",
        audio_format="mp3",
        sample_rate=TTS_SAMPLE_RATE,
    )


def _default_english() -> Any:
    """Piper Jarvis clone when installed; ``None`` means no English leg exists."""
    import voice_piper

    settings = voice_piper.read_english_voice_settings()
    ready, reason = voice_piper.probe_piper_availability(settings)
    LOG.info(
        "voice_web_piper engine=%s status=%s reason=%s",
        settings.get("engine"),
        "ready" if ready else "missing",
        reason,
    )
    return voice_piper.build_piper_speech(settings) if ready else None


def _default_local_asr() -> Any:
    import voice_sensevoice

    settings = voice_sensevoice.read_asr_settings()
    if settings["asr_fallback"] != "sensevoice":
        return None
    ready, reason = voice_sensevoice.probe_sensevoice_availability(settings["model_dir"])
    if not ready:
        LOG.info("voice_web_asr_local reason=%s", reason)
        return None
    return voice_sensevoice.SenseVoiceWorkerClient(
        python=sys.executable, model_dir=settings["model_dir"]
    )


def _default_speaker() -> Any:
    import voice_speaker

    return voice_speaker.SpeakerVerifier()


def _default_cloud_asr() -> Callable[[bytes], dict[str, Any]]:
    def transcribe(pcm: bytes) -> dict[str, Any]:
        from voice_dashscope import asr_transcribe

        return asr_transcribe(pcm, timeout=CLOUD_ASR_TIMEOUT - 3)

    return transcribe


# One seam for the decoder child so tests can observe argv without spawning one.
_popen = subprocess.Popen


def _decoder_argv(ffmpeg: str, demuxer: str, *, source: str = "pipe:0") -> list[str]:
    """Fixed argv for one uploaded file: no option comes from the upload.

    wav/mp3/ogg/webm arrive on stdin, with :data:`DECODER_PROTOCOLS` (``pipe``)
    as the only protocol ffmpeg may open: no path, so HLS/concat/ffconcat
    playlists have no protocol they could use.

    mp4 is the exception: when ``moov`` sits after ``mdat`` (non-faststart
    m4a, common outside browsers) ffmpeg must seek backwards to the sample
    table, which a pipe cannot do.  The caller passes the path of a private
    file it wrote (``source``); the demuxer stays fixed to ``mp4``, the
    protocol whitelist shrinks to ``file``, and ``-enable_drefs 0`` keeps an
    embedded absolute/relative data reference from turning that one file
    allowance into a read of any other path.
    """
    if demuxer == "mp4":
        if source == "pipe:0":
            raise ValueError("mp4 must be decoded from a private file")
        protocols = MP4_DECODER_PROTOCOLS
    else:
        if source != "pipe:0":
            raise ValueError("only mp4 may be decoded from a file")
        protocols = DECODER_PROTOCOLS
    argv = [
        ffmpeg,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-threads",
        "1",
        "-protocol_whitelist",
        protocols,
    ]
    if demuxer == "mp4":
        argv += ["-enable_drefs", "0"]
    return argv + [
        "-probesize",
        "5000000",
        "-analyzeduration",
        "5000000",
        "-f",
        demuxer,
        "-i",
        source,
        "-t",
        str(MAX_ASR_SECONDS + 1),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(ASR_SAMPLE_RATE),
        "-f",
        "s16le",
        "-acodec",
        "pcm_s16le",
        "pipe:1",
    ]


def _discard_child(proc: subprocess.Popen[bytes]) -> bytes:
    """Kill and reap a decoder child we are about to refuse; return its stderr."""
    try:
        proc.kill()
    except OSError:
        pass
    try:
        _, err = proc.communicate()
    except (OSError, ValueError):
        return b""
    return err or b""


MONITOR_INTERVAL_SECONDS = 0.1


def _import_psutil_for_monitor() -> object | None:
    """psutil 若可用就返回它，否则 None（生产 venv 里没有装 psutil，实测）。"""
    try:
        import psutil  # noqa: PLC0415

        return psutil
    except Exception:  # noqa: BLE001
        return None


PS_FALLBACK = "/bin/ps"


def _monitor_supported() -> bool:
    """有没有办法采样子进程内存：psutil 或 /bin/ps 至少有一个。"""
    if _import_psutil_for_monitor() is not None:
        return True
    return os.access(PS_FALLBACK, os.X_OK)


def _sample_rss_bytes(pid: int, psutil_module: object | None) -> int | None:
    """子进程常驻内存字节数；采不到返回 None（调用方按"孩子已退出"处理）。"""
    if psutil_module is not None:
        try:
            return int(psutil_module.Process(pid).memory_info().rss)
        except Exception:  # noqa: BLE001
            return None
    try:
        done = subprocess.run(
            [PS_FALLBACK, "-o", "rss=", "-p", str(pid)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = done.stdout.decode("ascii", "replace").strip()
    if done.returncode != 0 or not text:
        return None
    try:
        return int(text.split()[0]) * 1024
    except (IndexError, ValueError):
        return None


class _MemoryMonitor:
    """External address-space ceiling for platforms with no kernel rlimit (macOS).

    The kernel cannot cap this child's memory here, so a sampler watches its RSS
    and kills it on the way past the ceiling.  Not a kernel guarantee -- a burst
    between two samples is possible -- but it does stop a crafted upload from
    eating the machine, and it is *observable*: a kill surfaces as
    ``memory_limit_exceeded`` instead of a mystery 400.
    """

    def __init__(self, pid: int, limit_bytes: int, psutil_module: object) -> None:
        self._psutil = psutil_module
        self.pid = pid
        self.limit = int(limit_bytes)
        self.exceeded = False
        self.unavailable = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)

    def _loop(self) -> None:
        misses = 0
        while not self._stop.wait(MONITOR_INTERVAL_SECONDS):
            rss = _sample_rss_bytes(self.pid, self._psutil)
            if rss is None:
                misses += 1
                if misses >= 3:  # 连续采不到 = 孩子已退出（或采不到），收工
                    return
                continue
            misses = 0
            if rss > self.limit:
                self.exceeded = True
                try:
                    os.kill(self.pid, signal.SIGKILL)
                except OSError:
                    pass
                return


def _run_decoder(ffmpeg: str, demuxer: str, payload: bytes, *, source: str) -> bytes:
    """Spawn one decoder whose caps are live *before* ffmpeg exists.

    The child is the inline :data:`CHILD_LIMIT_SHIM`, never ffmpeg itself: the
    shim sets ``RLIMIT_CPU``/``RLIMIT_AS``, reads both back, writes one
    readiness byte and only then ``execv``s ffmpeg.  ``execve`` keeps rlimits,
    so ffmpeg's very first instruction already runs under 30 CPU-seconds and
    1 GiB -- there is no window in which it could parse the upload uncapped,
    which matters because an mp4 is written to disk (and therefore readable)
    *before* the spawn.  That file's safety comes from the caps being in force
    before the exec, not from the parent winning a race, and it is deleted
    unread when the caps are not proven.  No byte of payload is written to the
    pipe until that byte arrives.  A shim that dies without proving the caps,
    or a cap it cannot set or read back, refuses the decode
    (``resource_limit_unavailable``, 503) instead of running ffmpeg unbounded.
    """
    piped = source == "pipe:0"
    ready_r, ready_w = os.pipe()
    try:
        try:
            launch = _decoder_launch_argv(
                ffmpeg, demuxer, source=source, ready_fd=ready_w
            )
        except ChildLimitError as exc:
            LOG.warning("voice_web_ffmpeg_uncapped reason=%s", exc)
            raise VoiceWebError("resource_limit_unavailable", 503) from None
        try:
            proc = _popen(  # noqa: S603 - fixed argv, no upload-controlled protocol
                launch,
                stdin=subprocess.PIPE if piped else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                pass_fds=(ready_w,),
            )
        except OSError as exc:
            LOG.warning("voice_web_ffmpeg_spawn_failed reason=%s", type(exc).__name__)
            raise VoiceWebError("resource_limit_unavailable", 503) from None
        finally:
            os.close(ready_w)
            ready_w = -1
        caps = _await_child_caps(ready_r)
        if caps is None:
            reason = _shim_reason(_discard_child(proc))
            LOG.warning("voice_web_ffmpeg_uncapped reason=%s", reason)
            raise VoiceWebError("resource_limit_unavailable", 503) from None
        monitor: _MemoryMonitor | None = None
        if caps == "cpu_only":
            if not _monitor_supported():
                LOG.warning("voice_web_ffmpeg_no_memory_ceiling reason=no_sampler")
                _discard_child(proc)
                raise VoiceWebError("resource_limit_unavailable", 503) from None
            monitor = _MemoryMonitor(
                proc.pid, CHILD_ADDRESS_SPACE_BYTES, _import_psutil_for_monitor()
            )
            monitor.start()
            LOG.warning(
                "voice_web_ffmpeg_memory_monitor limit_bytes=%d (kernel rlimit unsupported here)",
                CHILD_ADDRESS_SPACE_BYTES,
            )
        try:
            out, err = proc.communicate(
                input=payload if piped else None, timeout=FFMPEG_DECODE_TIMEOUT
            )
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise VoiceWebError("audio_decode_timeout", 400) from None
        reason = _shim_reason(err)
        if proc.returncode == SHIM_EXEC_FAILED and reason != "no_signal":
            LOG.warning("voice_web_ffmpeg_exec_failed reason=%s", reason)
            raise VoiceWebError("ffmpeg_unavailable", 503)
        if monitor is not None:
            monitor.stop()
        if proc.returncode != 0 or not out:
            raise VoiceWebError("invalid_audio", 400)
        return out
    finally:
        if ready_w >= 0:
            os.close(ready_w)
        os.close(ready_r)


def _ffmpeg_decode(payload: bytes, media_type: str) -> bytes:
    """Decode one uploaded audio file to 16-bit PCM, touching no other path.

    ``media_type`` is advisory: the demuxer comes from the sniffed container,
    and anything that is not a single-file wav/mp3/ogg/webm/mp4 is refused
    before ffmpeg exists.  Red-team rv1 high: wav/mp3/ogg/webm go in over
    stdin with ``-protocol_whitelist pipe``, so a crafted container cannot
    make ffmpeg read a local file or reach the network.  Red-team rv2 medium:
    mp4 is written to a fresh 0600 file in a private 0700 directory and read
    from that path only, because a non-faststart m4a cannot seek back on a
    pipe; ``-f mp4 -protocol_whitelist file -enable_drefs 0`` bounds that one
    exception.  Red-team rv1 medium, tightened by rv3: if the CPU /
    address-space caps are not proven live on the child *before its exec*, we
    refuse to decode, so ffmpeg can never parse that file uncapped.
    """
    import voice_volcengine

    demuxer = DECODER_DEMUXERS.get(sniff_container(payload) or "")
    if demuxer is None:
        LOG.warning("voice_web_ffmpeg_container_refused media_type=%s", media_type)
        raise VoiceWebError("invalid_audio", 400)
    ffmpeg = voice_volcengine.resolve_ffmpeg()
    if ffmpeg is None:
        raise VoiceWebError("ffmpeg_unavailable", 503)
    if demuxer == "mp4":
        with tempfile.TemporaryDirectory(prefix="jarvis-voice-upload-") as private:
            path = os.path.join(private, "upload.mp4")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
            return _run_decoder(ffmpeg, demuxer, payload, source=path)
    return _run_decoder(ffmpeg, demuxer, payload, source="pipe:0")


def _idle_seconds_from_env() -> float:
    """``JARVIS_VOICE_WEB_IDLE_SECONDS``: 0 keeps workers resident, default 600 s."""
    raw = os.environ.get("JARVIS_VOICE_WEB_IDLE_SECONDS", "").strip()
    try:
        value = float(raw)
    except ValueError:
        return IDLE_SECONDS
    if value <= 0:
        return 0.0
    return min(max(value, 30.0), 3600.0)


def build_default_service() -> VoiceWebService:
    """Production wiring: real cloud ASR + local fallback, Piper, 思思, ffmpeg."""
    return VoiceWebService(
        english_factory=_default_english,
        asr_cloud=_default_cloud_asr(),
        idle_seconds=_idle_seconds_from_env(),
    )


def self_evaluate() -> dict[str, object]:
    """Offline declaration only; never builds a provider, worker or audio buffer."""
    from datetime import UTC, datetime

    return {
        "module": "voice_web",
        "domain": "same-origin web speech: bounded ASR upload in, one-voice TTS reply out",
        "current_version": "1.0.0",
        "known_limitations": [
            "Whole-reply single voice is a text heuristic (60% Chinese share after "
            "dropping label-like English), not a language identification model.",
            "Piper failing before its first audio byte silently degrades that reply to "
            "the Chinese voice, exactly like the device gateway; the X-Voice-Engine "
            "header then reports volcengine.",
            "ASR returns text only and never writes the conversation timeline; the "
            "browser must submit it through the existing /api/chat path.",
            "Speaker verification is optional and off by default; its score is metadata "
            "and never blocks recognition.",
            "No streaming: TTS returns one complete MP3, so first audio waits for the "
            "whole reply's synthesis.",
            "Idle reaping frees the resident Piper/SenseVoice workers after 600 s by "
            "default; the next request after that pays a cold start.",
            "Decoding accepts only single-file wav/mp3/ogg/webm/mp4 uploads. "
            "Audio goes to ffmpeg over stdin with the pipe protocol whitelisted; "
            "mp4 (whose moov index can sit after mdat) goes to a private 0600 "
            "file read with only the file protocol and external data references "
            "disabled. Any other container is refused, and decoding is refused "
            "outright when the 30 s CPU / 1 GB address-space caps are not proven "
            "live on the decoder child before its exec.",
        ],
        "improvement_directions": [
            "Stream TTS chunks to the browser (MediaSource) once the HUD needs it.",
            "Measure the Chinese-share threshold against real bilingual replies and "
            "replace the heuristic only with evidence.",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
        "runtime_verified": False,
        "scope": "declared limits and pure routing rules only",
        "limits": {
            "max_tts_chars": MAX_TTS_CHARS,
            "max_asr_bytes": MAX_ASR_BYTES,
            "max_asr_seconds": int(MAX_ASR_SECONDS),
            "tts_slots": TTS_SLOTS,
            "asr_slots": ASR_SLOTS,
            "zh_share_threshold": ZH_SHARE_THRESHOLD,
        },
    }


__all__ = [
    "MAX_ASR_BYTES",
    "MAX_ASR_SECONDS",
    "MAX_TTS_CHARS",
    "REPLY_MARKER",
    "ENGLISH_ORIGINAL_MARKER",
    "ZH_SHARE_THRESHOLD",
    "ReplySplit",
    "TtsCache",
    "TtsResult",
    "VoiceWebError",
    "VoiceWebService",
    "build_default_service",
    "cache_key",
    "choose_voice",
    "chunk_text",
    "normalize_language",
    "sniff_container",
    "split_reply",
    "split_sentences",
    "strip_cjk",
]
