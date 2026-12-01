"""Language-routed TTS: Piper English "Jarvis" voice, Sisi (Volcengine/Bailian) Chinese.

Sir's requirement: speak English to JARVIS, get the Piper "Jarvis" clone back
(community-trained, provenance unclear, owner-authorized self-use only — see
``docs/reports`` for the audit trail); speak Chinese, get Sisi's own voice,
never the metallic ``timbre_fx="jarvis"`` filter (that stays available as a
manual opt-in in ``voice_volcengine.py``, default off).

Piper and its onnxruntime dependency are deliberately NOT installed into the
main product ``.venv`` (``uv sync --frozen`` there deletes anything it did
not lock). They live in an isolated venv (default ``~/.jarvis/piper-venv``,
see ``scripts/install_piper_voice.sh``) and are reached only through a
resident subprocess worker (``piper_worker.py``) speaking a small
length-prefixed protocol over stdin/stdout — this module never imports
``piper`` itself.

Three independent pieces:

- ``detect_language``: a pure function over the reply text JARVIS is about
  to speak (not Sir's input) — CJK-character density decides Chinese vs
  English.
- ``PiperWorkerClient`` / ``PiperSpeech``: lazy-started, serialized
  (one in-flight request), timed-out and auto-restarted-with-backoff worker
  process; its raw PCM is re-encoded to the same MP3 shape the client
  decoders expect (24 kHz mono ~64 kbps, no ID3/Xing).
- ``LanguageRoutedSpeech``: the ``SpeechProvider``-shaped wrapper that picks
  Piper or the existing Chinese provider per reply, with a same-sentence
  fallback to Chinese if Piper fails before producing any audio.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import struct
import subprocess
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from voice_stream_tts import StreamingTTS

LOG = logging.getLogger("jarvis.voice_piper")

VOICE_CONFIG_PATH = Path(__file__).resolve().parent / "voice_config.json"
WORKER_SCRIPT_PATH = Path(__file__).resolve().parent / "piper_worker.py"

DEFAULT_ENGINE = "piper"
DEFAULT_PYTHON = "~/.jarvis/piper-venv/bin/python3"
DEFAULT_MODEL = "~/.jarvis/models/piper/jarvis-high.onnx"
DEFAULT_LENGTH_SCALE = 1.05
MIN_LENGTH_SCALE = 0.1
MAX_LENGTH_SCALE = 5.0

ENV_PYTHON = "JARVIS_PIPER_PYTHON"
ENV_MODEL = "JARVIS_PIPER_MODEL"

# Per-request deadline (worker already loaded the model; this only bounds one
# synthesis call) and process-restart backoff (avoids a crash loop hammering
# the venv/model on every sentence).
REQUEST_TIMEOUT = 15.0
# Cold-start deadline: worker must load its ~157 MB onnx model and write one
# "ready" frame before any request is sent. Deliberately much longer than
# REQUEST_TIMEOUT -- a slow but eventually-successful model load must not be
# charged against the 15s per-sentence deadline (that would make a merely
# slow machine look like a crashed worker on every first sentence).
WARMUP_TIMEOUT = 60.0
RESTART_BACKOFF_BASE = 2.0
RESTART_BACKOFF_MAX = 60.0
RESTART_BACKOFF_FAILURE_CAP = 6  # 2**6 = 64s, already clamped by MAX above

# MP3 shape the three client decoders expect (audit APP-010): 24 kHz mono,
# ~64 kbps, no ID3v2/Xing headers — matches voice_volcengine's own output.
OUTPUT_SAMPLE_RATE = 24000
OUTPUT_BITRATE_KBPS = 64
FFMPEG_TIMEOUT = 10.0

# CJK ranges used for both language detection and stripping characters Piper's
# English phonemizer cannot pronounce (see detect_language / strip_for_piper).
_CJK_RANGES: tuple[tuple[int, int], ...] = (
    (0x4E00, 0x9FFF),  # CJK Unified Ideographs
    (0x3400, 0x4DBF),  # CJK Unified Ideographs Extension A
    (0xF900, 0xFAFF),  # CJK Compatibility Ideographs
    (0x3040, 0x30FF),  # Hiragana + Katakana
    (0x3000, 0x303F),  # CJK punctuation
    (0xAC00, 0xD7A3),  # Hangul syllables
)

# Rate limit for the "piper synthesis failed before any audio" warning: first
# occurrence of a given error_type logs immediately, then at most once per
# this many seconds per error_type (see LanguageRoutedSpeech._log_piper_failure_before_audio).
_FAILURE_LOG_INTERVAL = 600.0


class PiperError(RuntimeError):
    """Sanitized Piper worker/ffmpeg failure; ``code`` is a log-safe reason, never text."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def read_english_voice_settings() -> dict[str, Any]:
    """Read the ``english_voice`` block from voice_config.json, with defaults.

    Tolerant like ``voice_volcengine._read_timbre_mode``: a missing/malformed
    file or key yields defaults rather than failing a turn.  ``JARVIS_PIPER_PYTHON``
    / ``JARVIS_PIPER_MODEL`` env vars override the config file when set.
    ``~`` in either path is expanded.
    """
    settings: dict[str, Any] = {
        "engine": DEFAULT_ENGINE,
        "python": DEFAULT_PYTHON,
        "model": DEFAULT_MODEL,
        "length_scale": DEFAULT_LENGTH_SCALE,
    }
    parsed: Any = None
    try:
        parsed = json.loads(VOICE_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        parsed = None
    if isinstance(parsed, dict):
        raw = parsed.get("english_voice")
        if isinstance(raw, dict):
            if isinstance(raw.get("engine"), str) and raw["engine"].strip():
                settings["engine"] = raw["engine"].strip()
            if isinstance(raw.get("python"), str) and raw["python"].strip():
                settings["python"] = raw["python"].strip()
            if isinstance(raw.get("model"), str) and raw["model"].strip():
                settings["model"] = raw["model"].strip()
            value = raw.get("length_scale")
            if (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and MIN_LENGTH_SCALE <= value <= MAX_LENGTH_SCALE
            ):
                settings["length_scale"] = float(value)
    env_python = os.environ.get(ENV_PYTHON, "").strip()
    if env_python:
        settings["python"] = env_python
    env_model = os.environ.get(ENV_MODEL, "").strip()
    if env_model:
        settings["model"] = env_model
    settings["python"] = str(Path(settings["python"]).expanduser())
    settings["model"] = str(Path(settings["model"]).expanduser())
    return settings


def probe_piper_availability(
    settings: dict[str, Any], *, import_check_timeout: float = 10.0
) -> tuple[bool, str]:
    """Startup availability check: python + model files exist, and ``piper`` imports.

    The model is not a credential (owner said so explicitly) so this only
    checks existence/type, not permission bits like ``voice_credentials``.
    Blocking (file stats plus one subprocess run); the only caller
    (``voice_gateway.build_language_routed_speech``) runs this via
    ``asyncio.to_thread`` so it never blocks the event loop.
    """
    if settings.get("engine") != "piper":
        return False, "engine_disabled"
    python_path = Path(settings["python"])
    model_path = Path(settings["model"])
    if not python_path.is_file() or not os.access(python_path, os.X_OK):
        return False, "python_missing"
    if not model_path.is_file():
        return False, "model_missing"
    config_path = Path(str(model_path) + ".json")
    if not config_path.is_file():
        return False, "model_config_missing"
    # Lightweight import probe: files existing does not mean the piper-venv's
    # `piper` package actually imports (wrong/partial install, incompatible
    # interpreter). A 10s timeout keeps a hung interpreter from wedging the
    # worker thread this already runs in.
    try:
        result = subprocess.run(  # noqa: S603 - fixed argv, trusted local python path
            [str(python_path), "-c", "import piper"],
            capture_output=True,
            timeout=import_check_timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, "import_failed"
    if result.returncode != 0:
        return False, "import_failed"
    return True, "ok"


# ---------------------------------------------------------------------------
# Language detection (pure)
# ---------------------------------------------------------------------------


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return any(low <= code <= high for low, high in _CJK_RANGES)


def _is_latin_letter(ch: str) -> bool:
    return ch.isascii() and ch.isalpha()


def detect_language(text: str) -> str:
    """Classify the reply text itself (not Sir's input) as "zh" or "en".

    Rule (counts over the whole string): CJK >= max(2, 15% of CJK+Latin) ->
    "zh"; else Latin > 0 -> "en"; else (pure digits/punctuation, or no
    letters at all) -> "zh". A lone embedded CJK name inside an otherwise
    English sentence stays "en" under this rule -- see ``strip_for_piper``
    for what happens to that name before Piper ever sees the text.
    """
    cjk = sum(1 for ch in text if _is_cjk(ch))
    latin = sum(1 for ch in text if _is_latin_letter(ch))
    total = cjk + latin
    if total == 0:
        return "zh"
    if cjk >= max(2, 0.15 * total):
        return "zh"
    if latin > 0:
        return "en"
    return "zh"


def strip_for_piper(text: str) -> str:
    """Drop CJK characters before handing text to Piper's English phonemizer.

    Piper's en_GB espeak-ng backend cannot pronounce Chinese/Japanese/Korean
    characters; leaving them in risks either a phonemizer error (losing the
    whole sentence) or a mangled, confusing noise for that one word. Since an
    English reply with an embedded Chinese name/word is rare and the name
    itself is not reconstructable in an English voice anyway, this drops the
    CJK characters (replaced with a space, then whitespace is collapsed)
    rather than refusing or falling back to Chinese for the whole sentence.
    """
    stripped = "".join(" " if _is_cjk(ch) else ch for ch in text)
    return " ".join(stripped.split())


# ---------------------------------------------------------------------------
# Worker process client: lazy start, serialized, timeout + restart backoff
# ---------------------------------------------------------------------------


class PiperWorkerClient:
    """Owns one resident ``piper_worker.py`` subprocess under the piper-venv python.

    Requests are serialized by an ``asyncio.Lock`` (the worker reads one line
    at a time off its own stdin and has no concurrency of its own). A
    request that times out or a worker that crashes/produces garbage is
    killed and reaped immediately; the next call restarts it, with
    exponential backoff after repeated failures so a persistently broken
    install does not spin up a fresh doomed process every sentence.
    """

    def __init__(
        self,
        *,
        python: str,
        model: str,
        worker_script: Path = WORKER_SCRIPT_PATH,
        length_scale: float = DEFAULT_LENGTH_SCALE,
        request_timeout: float = REQUEST_TIMEOUT,
        warmup_timeout: float = WARMUP_TIMEOUT,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._python = python
        self._model = model
        self._worker_script = worker_script
        self._length_scale = length_scale
        self._request_timeout = request_timeout
        self._warmup_timeout = warmup_timeout
        self._clock = clock
        self._lock = asyncio.Lock()
        self._proc: asyncio.subprocess.Process | None = None
        self._next_id = 0
        self._restart_failures = 0
        self._next_start_at = 0.0

    async def warm_up(self) -> None:
        """Force the worker to spawn and finish loading its model, if not already running.

        Fire-and-forget callers (gateway startup) use this to pay the
        cold-start cost once, in the background, ahead of the first real
        sentence; also reachable lazily from ``synthesize_pcm`` itself, so a
        missed/failed warm-up only costs the first sentence the warm-up
        allowance instead of the short per-request one. Raises
        :class:`PiperError` on failure, same as ``synthesize_pcm``.
        """
        async with self._lock:
            await self._ensure_started()

    async def synthesize_pcm(self, text: str) -> tuple[bytes, int]:
        """Raw PCM16LE mono bytes + sample rate for one sentence. Raises :class:`PiperError`."""
        async with self._lock:
            await self._ensure_started()
            proc = self._proc
            assert proc is not None and proc.stdin is not None and proc.stdout is not None
            self._next_id += 1
            request_id = self._next_id
            line = (
                json.dumps(
                    {"id": request_id, "text": text, "length_scale": self._length_scale},
                    ensure_ascii=False,
                )
                + "\n"
            )
            try:
                async with asyncio.timeout(self._request_timeout):
                    proc.stdin.write(line.encode("utf-8"))
                    await proc.stdin.drain()
                    header, body = await self._read_response(proc)
            except (TimeoutError, OSError, asyncio.IncompleteReadError) as exc:
                await self._kill_and_reset()
                raise PiperError("worker_timeout_or_crash") from exc
            except PiperError:
                await self._kill_and_reset()
                raise
            if header.get("id") != request_id:
                await self._kill_and_reset()
                raise PiperError("worker_response_mismatch")
            if not header.get("ok"):
                raise PiperError("piper_" + str(header.get("code", "unknown")))
            sample_rate = header.get("sample_rate")
            if not isinstance(sample_rate, int) or sample_rate <= 0 or not body:
                await self._kill_and_reset()
                raise PiperError("invalid_worker_response")
            self._restart_failures = 0
            return body, sample_rate

    async def _read_response(
        self, proc: asyncio.subprocess.Process
    ) -> tuple[dict[str, Any], bytes]:
        assert proc.stdout is not None
        stdout = proc.stdout
        length_bytes = await stdout.readexactly(4)
        (length,) = struct.unpack(">I", length_bytes)
        if not 0 < length <= 65536:
            raise PiperError("invalid_worker_header_length")
        header_bytes = await stdout.readexactly(length)
        try:
            header: Any = json.loads(header_bytes.decode("utf-8"))
        except (ValueError, UnicodeError) as exc:
            raise PiperError("invalid_worker_header") from exc
        if not isinstance(header, dict):
            raise PiperError("invalid_worker_header")
        body = b""
        size = header.get("bytes", 0)
        if isinstance(size, int) and size > 0:
            if size > 32 * 1024 * 1024:
                raise PiperError("worker_response_too_large")
            body = await stdout.readexactly(size)
        return cast("dict[str, Any]", header), body

    async def _ensure_started(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            return
        self._proc = None
        now = self._clock()
        if now < self._next_start_at:
            raise PiperError("worker_restart_backoff")
        try:
            proc = await asyncio.create_subprocess_exec(
                self._python,
                str(self._worker_script),
                "--model",
                self._model,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            self._note_restart_failure()
            raise PiperError("worker_spawn_failed") from exc
        # The worker loads its model (cold start, can be slow) before it
        # reads any request; wait for its one "ready" frame under a much
        # longer deadline than a per-sentence request gets, so a slow-but-
        # healthy load does not look like a crash. Only once this succeeds
        # does the process become self._proc / usable by synthesize_pcm.
        try:
            async with asyncio.timeout(self._warmup_timeout):
                header, _ = await self._read_response(proc)
        except (TimeoutError, OSError, asyncio.IncompleteReadError, PiperError) as exc:
            await self._kill_unstarted(proc)
            self._note_restart_failure()
            raise PiperError("worker_warmup_failed") from exc
        if not header.get("ready"):
            await self._kill_unstarted(proc)
            self._note_restart_failure()
            raise PiperError("worker_warmup_failed")
        self._proc = proc

    @staticmethod
    async def _kill_unstarted(proc: asyncio.subprocess.Process) -> None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), 5)

    def _note_restart_failure(self) -> None:
        self._restart_failures += 1
        delay = min(
            RESTART_BACKOFF_MAX,
            RESTART_BACKOFF_BASE ** min(self._restart_failures, RESTART_BACKOFF_FAILURE_CAP),
        )
        self._next_start_at = self._clock() + delay

    async def _kill_and_reset(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None or proc.returncode is not None:
            if proc is not None:
                self._note_restart_failure()
            return
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), 5)
        self._note_restart_failure()

    async def aclose(self) -> None:
        async with self._lock:
            await self._kill_and_reset()


# ---------------------------------------------------------------------------
# PiperSpeech: MP3 adapter over the worker (SpeechProvider-shaped, TTS-only)
# ---------------------------------------------------------------------------


async def _reap(proc: asyncio.subprocess.Process | None) -> None:
    if proc is None or proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    await asyncio.shield(proc.wait())


class PiperSpeech:
    """English-only TTS adapter: Piper worker PCM -> MP3, matching Volcengine's output shape."""

    provider_name = "piper"

    def __init__(self, *, client: PiperWorkerClient, ffmpeg: Callable[[], str | None]) -> None:
        self._client = client
        self._resolve_ffmpeg = ffmpeg

    @property
    def create_stream(self) -> None:
        return None  # Piper has no PCM duplex path; always the MP3 branch.

    async def warm_up(self) -> None:
        """Force the worker to spawn and finish loading its model, ahead of any real sentence."""
        await self._client.warm_up()

    async def transcribe(self, pcm: bytes) -> str:
        # ASR always stays on Bailian (LanguageRoutedSpeech.transcribe never
        # calls this); present for SpeechProvider-shape completeness only.
        raise NotImplementedError("PiperSpeech is a TTS-only adapter")

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        pcm, sample_rate = await self._client.synthesize_pcm(strip_for_piper(text) or text)
        mp3 = await self._to_mp3(pcm, sample_rate)
        for offset in range(0, len(mp3), 65536):
            yield mp3[offset : offset + 65536]

    async def _to_mp3(self, pcm: bytes, sample_rate: int) -> bytes:
        ffmpeg_path = await asyncio.to_thread(self._resolve_ffmpeg)
        if ffmpeg_path is None:
            raise PiperError("ffmpeg_not_found")
        argv = [
            ffmpeg_path,
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-f",
            "s16le",
            "-ar",
            str(sample_rate),
            "-ac",
            "1",
            "-i",
            "pipe:0",
            "-ar",
            str(OUTPUT_SAMPLE_RATE),
            "-ac",
            "1",
            "-c:a",
            "libmp3lame",
            "-b:a",
            f"{OUTPUT_BITRATE_KBPS}k",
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
        proc: asyncio.subprocess.Process | None = None
        try:
            async with asyncio.timeout(FFMPEG_TIMEOUT):
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
                stdout, _ = await proc.communicate(input=pcm)
        except TimeoutError as exc:
            raise PiperError("ffmpeg_timeout") from exc
        finally:
            await _reap(proc)
        if proc is None or proc.returncode != 0 or not stdout:
            raise PiperError("ffmpeg_failed")
        return stdout

    async def aclose(self) -> None:
        await self._client.aclose()


def build_piper_speech(settings: dict[str, Any]) -> PiperSpeech:
    """Construct a :class:`PiperSpeech` from ``read_english_voice_settings()`` output."""
    from voice_volcengine import resolve_ffmpeg

    client = PiperWorkerClient(
        python=settings["python"],
        model=settings["model"],
        length_scale=settings.get("length_scale", DEFAULT_LENGTH_SCALE),
    )
    return PiperSpeech(client=client, ffmpeg=resolve_ffmpeg)


# Background warm-up tasks, kept alive here so they are not garbage-collected
# mid-flight (asyncio only holds a weak reference to a bare create_task()
# result); each removes itself once done.
_background_tasks: set[asyncio.Task[None]] = set()


def schedule_warm_up(speech: PiperSpeech) -> None:
    """Fire-and-forget: load the Piper model now, in the background, not on the hot path.

    Called once at gateway startup when the worker is available, so the
    first real English sentence does not pay the one-off ~157 MB model-load
    cost against ``PiperWorkerClient``'s short per-sentence
    ``REQUEST_TIMEOUT`` -- ``_ensure_started`` already applies the longer
    ``WARMUP_TIMEOUT`` to a lazy first call, so a missed/failed warm-up here
    is not a correctness problem, only a missed optimization. Never blocks
    the caller; a failure is logged once here and nothing is raised.
    """

    async def _run() -> None:
        try:
            await speech.warm_up()
        except Exception as exc:
            LOG.warning("piper_warm_up_failed error_type=%s", type(exc).__name__)

    task = asyncio.create_task(_run())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


# ---------------------------------------------------------------------------
# LanguageRoutedSpeech: the outer wrapper around build_speech()'s return value
# ---------------------------------------------------------------------------


def accepts_interrupted(speech: Any) -> bool:
    """Whether ``speech.synthesize`` takes an ``interrupted`` keyword (e.g. FailoverSpeech).

    Shared with ``voice_gateway.ClientSession.speak()``, which used to special-case
    ``isinstance(speech, FailoverSpeech)``; a signature check works the same for a
    :class:`LanguageRoutedSpeech`-wrapped FailoverSpeech without the two modules
    importing each other.
    """
    import inspect

    try:
        return "interrupted" in inspect.signature(speech.synthesize).parameters
    except (TypeError, ValueError):
        return False


async def _call_synthesize(
    speech: Any, text: str, interrupted: Callable[[], bool] | None
) -> AsyncIterator[bytes]:
    if interrupted is not None and accepts_interrupted(speech):
        async for chunk in speech.synthesize(text, interrupted=interrupted):
            yield chunk
    else:
        async for chunk in speech.synthesize(text):
            yield chunk


@dataclass(frozen=True)
class SpeechRoute:
    """One call's resolved language and PCM stream factory -- never shared across calls.

    Returned by :meth:`LanguageRoutedSpeech.prepare_for_text`. Immutable and
    call-local by construction, so two concurrent sessions preparing
    different languages on the same shared :class:`LanguageRoutedSpeech`
    cannot see or clobber each other's decision (there is no mutable
    "pending language" field on the wrapper for them to race over).
    """

    language: str
    create_stream: Callable[[], StreamingTTS] | None


class LanguageRoutedSpeech:
    """Picks Piper (English) or the wrapped Chinese provider by the reply text's language.

    Wraps ``build_speech()``'s return value from the outside (this is not a
    candidate inside ``FailoverSpeech``): ``chinese`` keeps its existing
    cross-vendor failover/timbre behavior unchanged, ``english`` is ``None``
    when Piper is unavailable (silent, log-once degrade to Chinese).

    Multiple ``ClientSession``s on the gateway share one
    ``LanguageRoutedSpeech`` instance, so nothing routing-relevant is kept
    as mutable instance state between one call and the next: ``prepare_for_text(text)``
    is a pure function of its argument that returns a fresh, call-local
    :class:`SpeechRoute` (the instance holds no "pending language" field a
    second, concurrent caller could clobber before the first caller reads
    it back). ``synthesize()`` likewise re-resolves the language from the
    text it was given into a local variable, never from shared state. The
    only shared mutable state left is for status/logging only (``active``,
    ``_warned_degraded``), explicitly documented as an approximation.
    """

    def __init__(
        self,
        chinese: Any,
        english: PiperSpeech | None,
        *,
        detect: Callable[[str], str] = detect_language,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._chinese = chinese
        self._english = english
        self._detect = detect
        self._clock = clock
        self._warned_degraded = False
        # Status/logging only (see `active` below): which leg most recently
        # *finished* a sentence. Concurrent English+Chinese sessions can
        # race this; it is never read to decide how to route audio.
        self._last_served_english: bool | None = None
        self._english_served = 0
        self._chinese_served = 0
        # error_type -> (last_logged_at, suppressed_since_last_log), for
        # rate-limiting `piper_synthesis_failed_before_audio` (see
        # `_log_piper_failure_before_audio`).
        self._failure_log_state: dict[str, tuple[float, int]] = {}

    @property
    def voice(self) -> str:
        return getattr(self._chinese, "voice", "provider-unspecified")

    @property
    def chinese(self) -> Any:
        """The wrapped Chinese-voice provider (status reads only, e.g. unwrapping FailoverSpeech)."""
        return self._chinese

    @property
    def active(self) -> Any:
        """Approximation, status/logging only: the provider that *finished* most recently.

        Never used to route audio (each ``synthesize()`` call decides its
        own language locally). Under concurrent English+Chinese sessions
        this can report either leg depending on finish order -- it is a
        best-effort status line (``gateway.tts_status()`` /
        ``gateway-status.json``), not a per-call guarantee. ``english_served``
        / ``chinese_served`` below give an exact count if that matters more
        than "most recent" ever will.
        """
        if self._last_served_english and self._english is not None:
            return self._english
        return self._chinese

    @property
    def english_served(self) -> int:
        """Exact count of sentences completed on the Piper leg (status only)."""
        return self._english_served

    @property
    def chinese_served(self) -> int:
        """Exact count of sentences completed on the Chinese leg (status only)."""
        return self._chinese_served

    async def transcribe(self, pcm: bytes) -> str | dict[str, Any]:
        return await self._chinese.transcribe(pcm)

    def _resolve_language(self, text: str) -> str:
        language = self._detect(text)
        if language == "en" and self._english is None:
            if not self._warned_degraded:
                self._warned_degraded = True
                LOG.warning("english_voice_degraded_to_chinese reason=piper_unavailable")
            return "zh"
        return language

    def prepare_for_text(self, text: str) -> SpeechRoute:
        """Resolve this one reply's language and stream factory -- never shared state.

        The gateway calls this once per turn, before it reads
        ``route.create_stream`` (it has no text parameter of its own); the
        returned :class:`SpeechRoute` is local to the caller, so two
        sessions preparing different languages concurrently each get their
        own, independent answer. ``synthesize()`` re-resolves the language
        from the real text regardless, so a missed ``prepare_for_text()``
        call only costs a PCM/MP3 path choice, never a wrong voice.
        """
        language = self._resolve_language(text)
        if language == "en":
            return SpeechRoute(language="en", create_stream=None)
        factory = getattr(self._chinese, "create_stream", None)
        return SpeechRoute(
            language="zh", create_stream=cast("Callable[[], StreamingTTS] | None", factory)
        )

    def _log_piper_failure_before_audio(self, error_type: str) -> None:
        """Rate-limited warning: first occurrence of ``error_type`` logs immediately.

        Later occurrences of the *same* ``error_type`` are suppressed for
        ``_FAILURE_LOG_INTERVAL`` seconds and counted; once that window
        elapses the next occurrence logs again with the suppressed count,
        so a persistently broken Piper install does not spam one warning
        line per sentence while still surfacing the problem periodically.
        """
        now = self._clock()
        last_logged_at, suppressed = self._failure_log_state.get(error_type, (None, 0))
        if last_logged_at is None or now - last_logged_at >= _FAILURE_LOG_INTERVAL:
            LOG.warning(
                "piper_synthesis_failed_before_audio error_type=%s suppressed_since_last=%d",
                error_type,
                suppressed,
            )
            self._failure_log_state[error_type] = (now, 0)
        else:
            self._failure_log_state[error_type] = (last_logged_at, suppressed + 1)

    async def synthesize(
        self, text: str, *, interrupted: Callable[[], bool] | None = None
    ) -> AsyncIterator[bytes]:
        language = self._resolve_language(text)
        if language == "en":
            assert self._english is not None
            started = False
            try:
                async for chunk in self._english.synthesize(text):
                    if not chunk:
                        continue
                    started = True
                    yield chunk
                self._last_served_english = True
                self._english_served += 1
                return
            except Exception as exc:
                if started:
                    # Audio already reached the client; the existing "already
                    # spoke, never replay on another vendor" rule applies.
                    raise
                self._log_piper_failure_before_audio(type(exc).__name__)
                # Fall through to Chinese for this one sentence; nothing was
                # played yet, so this is not a repeat/duplicate playback.
        async for chunk in _call_synthesize(self._chinese, text, interrupted):
            yield chunk
        self._last_served_english = False
        self._chinese_served += 1

    async def aclose(self) -> None:
        if self._english is not None:
            await self._english.aclose()


def self_evaluate() -> dict[str, Any]:
    """Offline declaration only; never starts the worker, reads a model file or plays audio."""
    return {
        "module": "voice_piper",
        "domain": (
            "Language-routed TTS: Piper English voice (isolated venv + resident worker "
            "subprocess) for English replies, existing Volcengine/Bailian Sisi voice for "
            "Chinese replies"
        ),
        "current_version": "1.0.0",
        "known_limitations": [
            "The Piper voice model (community-trained Jarvis clone, HF jgkawell/jarvis / "
            "ModelScope rubintry/jarvis) has unclear copyright provenance; owner-authorized "
            "self-use only, never redistributed by this module.",
            "Language detection is CJK-character-density over the reply text only, not the "
            "input language or a real language-ID model; a short reply with few letters can "
            "misclassify (biased toward Chinese on ties). Text with digits/punctuation only "
            "(no letters at all) is classified as Chinese by this same rule -- intentional, "
            "not yet exercised by a real reply in practice.",
            "A lone CJK word embedded in an English reply is dropped before Piper synthesis "
            "(espeak-ng's English backend cannot pronounce it), not spoken in either voice.",
            "The worker subprocess is restarted on crash/timeout with exponential backoff; a "
            "persistently broken piper-venv/model degrades silently to the Chinese voice "
            "rather than erroring the turn, logged once per gateway run. Cold-start model load "
            "(~157 MB) is bounded by a separate, longer WARMUP_TIMEOUT via the worker's "
            "'ready' frame, never the 15s per-sentence REQUEST_TIMEOUT; the gateway also fires "
            "one background warm-up at startup (best-effort, logged on failure, never blocks "
            "startup) so the first real sentence usually does not pay that cost.",
            "'piper_synthesis_failed_before_audio' is rate-limited per error_type (first "
            "occurrence logs immediately, then at most once per 10 minutes, with a suppressed "
            "count) rather than once per failing sentence.",
            "LanguageRoutedSpeech.active/english_served/chinese_served are status/logging-only "
            "approximations under concurrent English+Chinese sessions (they report 'most "
            "recently finished', not a per-call guarantee); actual per-call audio routing is "
            "always decided from that call's own text, never from shared instance state.",
            "No resident caller, mind provenance or KG projection is provided.",
        ],
        "improvement_directions": [
            "Replace the character-density heuristic with the ASR's own reported language "
            "when voicing a direct echo, once that signal is threaded through to TTS.",
            "Measure real first-chunk latency for the worker round trip + ffmpeg pass on the "
            "owner's Mac (sandbox has no piper package installed).",
        ],
        "last_evaluated_at": None,
    }
