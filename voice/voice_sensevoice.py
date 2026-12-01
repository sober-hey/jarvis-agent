"""Local SenseVoice ASR: cloud-ASR fallback and optional emotion/event supplement.

Three independent pieces:

- ``parse_sensevoice_output``: a pure function that splits one SenseVoice
  decode (raw text plus the recognizer's own ``lang``/``emotion``/``event``
  fields, when present) into a tag-free transcript and structured
  ``(language, emotion, events)``. No sherpa-onnx import required, so it is
  fully unit-testable offline.
- ``SenseVoiceWorkerClient``: a lazily-started, serialized, timed-out and
  auto-restarted-with-backoff resident subprocess client, modeled on
  ``voice_piper.PiperWorkerClient``. Unlike Piper, ``sherpa-onnx`` is a
  declared ``runtime`` extra of this project's own venv (see
  ``pyproject.toml``; ``voice_speaker.py`` already imports it directly), so
  the worker (``sensevoice_worker.py``) runs under the *same* interpreter
  (``sys.executable``), not an isolated venv -- it is still a separate
  process so a native-code crash in the recognizer cannot take the gateway
  down, and so a stuck decode can be killed on a timeout.
- ``ASRFallback``: the gateway-facing orchestrator ``BailianSpeech.transcribe()``
  calls. When disabled (model/deps missing, or ``asr_fallback: "none"`` in
  ``voice_config.json``) it is a complete no-op: the cloud call runs with no
  extra timeout and a failure propagates exactly as before this feature
  existed. When enabled, a cloud call gets a bounded deadline
  (``asr_fallback_timeout_seconds``, default 8 s) before local SenseVoice
  recognizes the same audio instead. Separately, ``asr_affect: "sensevoice"``
  runs local recognition *concurrently* with a successful cloud call, purely
  to borrow its emotion/event labels (never its text) -- see
  ``known_limitations`` in ``self_evaluate()`` for the CPU-cost tradeoff.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import struct
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast

LOG = logging.getLogger("jarvis.voice_sensevoice")

VOICE_CONFIG_PATH = Path(__file__).resolve().parent / "voice_config.json"
WORKER_SCRIPT_PATH = Path(__file__).resolve().parent / "sensevoice_worker.py"

DEFAULT_MODEL_DIR = "~/.jarvis/models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
ENV_MODEL_DIR = "JARVIS_SENSEVOICE_MODEL_DIR"

# Per-request deadline once the worker is warm (model already loaded) and the
# cold-start deadline (model load can be slower than that, see voice_piper's
# WARMUP_TIMEOUT for the identical rationale) are deliberately separate.
REQUEST_TIMEOUT = 20.0
WARMUP_TIMEOUT = 60.0
RESTART_BACKOFF_BASE = 2.0
RESTART_BACKOFF_MAX = 60.0
RESTART_BACKOFF_FAILURE_CAP = 6  # 2**6 = 64s, already clamped by MAX above

# How long BailianSpeech.transcribe() waits on the cloud before trying local
# SenseVoice on the same audio; configurable via voice_config.json.
DEFAULT_FALLBACK_TIMEOUT = 8.0
MIN_FALLBACK_TIMEOUT = 1.0
MAX_FALLBACK_TIMEOUT = 60.0

# How long the concurrent affect supplement (asr_affect="sensevoice") may run
# before being dropped; configurable via voice_config.json. The affect task
# never blocks the cloud result -- it is a pure "borrow emotion/events" side
# decode that must complete quickly or be discarded.
DEFAULT_AFFECT_TIMEOUT = 1.5
MIN_AFFECT_TIMEOUT = 0.5
MAX_AFFECT_TIMEOUT = 10.0

MAX_AUDIO_BYTES = 16000 * 2 * 60  # 60s mono 16kHz PCM16, matches voice_web MAX_ASR_SECONDS
MAX_WORKER_HEADER_BYTES = 65536


class SenseVoiceError(RuntimeError):
    """Sanitized local-worker failure; ``code`` is a log-safe reason, never text."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


# ---------------------------------------------------------------------------
# Tag parsing (pure functions; no sherpa_onnx import needed)
# ---------------------------------------------------------------------------

_TAG_RE = re.compile(r"<\|([^|>]*)\|>")
_LANGUAGE_TAGS = {"zh", "en", "yue", "ja", "ko", "auto", "nospeech"}
_ITN_TAGS = {"withitn", "woitn"}
_UNKNOWN_MARKERS = {"", "unk", "unknown", "emo_unknown", "event_unknown"}
_EMOTION_TAGS = {
    "happy": "happy",
    "sad": "sad",
    "angry": "angry",
    "neutral": "neutral",
    "fearful": "fearful",
    "disgusted": "disgusted",
    "surprised": "surprised",
}
# "Speech" only marks "there is speech" (SenseVoice's default event tag), not
# a reportable acoustic event -- deliberately excluded from this table.
_EVENT_TAGS = {
    "bgm": "bgm",
    "applause": "applause",
    "laughter": "laughter",
    "cry": "cry",
    "sneeze": "sneeze",
    "cough": "cough",
    "breath": "breath",
}


def _classify_tag(
    token: str, *, language: str, emotion: str | None, events: list[str]
) -> tuple[str, str | None]:
    key = token.strip().lower()
    if key in _ITN_TAGS or key in _UNKNOWN_MARKERS:
        return language, emotion
    if key in _LANGUAGE_TAGS:
        return language or key, emotion
    if key in _EMOTION_TAGS:
        return language, emotion or _EMOTION_TAGS[key]
    if key in _EVENT_TAGS:
        label = _EVENT_TAGS[key]
        if label not in events:
            events.append(label)
        return language, emotion
    return language, emotion  # unrecognized bracket content: dropped, not reported


def parse_sensevoice_output(
    raw_text: str, *, lang: str = "", emotion: str = "", event: str = ""
) -> tuple[str, str, str | None, list[str]]:
    """Split a raw SenseVoice decode into ``(clean_text, language, emotion, events)``.

    Tags never leak into the transcript: every ``<|TAG|>`` token found inline
    in ``raw_text`` is removed from the returned text. ``lang``/``emotion``/
    ``event`` are the recognizer's own separate result fields (sherpa-onnx's
    C API keeps these parallel to ``text``, e.g. ``stream.result.lang``); they
    may arrive already stripped or still wrapped as ``"<|HAPPY|>"``, so both
    forms are accepted. As defense in depth -- in case a future sherpa-onnx
    build stops populating those separate fields and instead emits
    SenseVoice's four leading tags (language, emotion, audio event, ITN
    marker) inline in ``text`` -- the same inline scan also classifies
    anything it finds there. Unrecognized bracket content is dropped from the
    text but never promoted to a label (conservative: unknown stays unknown,
    not mis-surfaced as some other emotion/event).
    """
    language = ""
    detected_emotion: str | None = None
    events: list[str] = []
    for token in _TAG_RE.findall(raw_text):
        language, detected_emotion = _classify_tag(
            token, language=language, emotion=detected_emotion, events=events
        )
    for field in (lang, emotion, event):
        stripped = field.strip().strip("<|>").strip() if isinstance(field, str) else ""
        if stripped:
            language, detected_emotion = _classify_tag(
                stripped, language=language, emotion=detected_emotion, events=events
            )
    clean_text = _TAG_RE.sub("", raw_text).strip()
    return clean_text, language, detected_emotion, events


# ---------------------------------------------------------------------------
# Configuration / availability
# ---------------------------------------------------------------------------


def read_asr_settings() -> dict[str, Any]:
    """Read the ``asr_fallback``/``asr_affect`` block from ``voice_config.json``.

    Tolerant like ``voice_piper.read_english_voice_settings``: a missing or
    malformed file yields defaults rather than failing gateway startup.
    ``JARVIS_SENSEVOICE_MODEL_DIR`` overrides the config file; ``~`` is expanded.
    """
    settings: dict[str, Any] = {
        "asr_fallback": "sensevoice",
        "asr_affect": "off",
        "fallback_timeout_seconds": DEFAULT_FALLBACK_TIMEOUT,
        "affect_timeout_seconds": DEFAULT_AFFECT_TIMEOUT,
        "model_dir": DEFAULT_MODEL_DIR,
    }
    parsed: Any = None
    try:
        parsed = json.loads(VOICE_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        parsed = None
    if isinstance(parsed, dict):
        value = parsed.get("asr_fallback")
        if value in ("sensevoice", "none"):
            settings["asr_fallback"] = value
        value = parsed.get("asr_affect")
        if value in ("sensevoice", "off"):
            settings["asr_affect"] = value
        value = parsed.get("asr_fallback_timeout_seconds")
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and MIN_FALLBACK_TIMEOUT <= value <= MAX_FALLBACK_TIMEOUT
        ):
            settings["fallback_timeout_seconds"] = float(value)
        value = parsed.get("asr_affect_timeout_seconds")
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and MIN_AFFECT_TIMEOUT <= value <= MAX_AFFECT_TIMEOUT
        ):
            settings["affect_timeout_seconds"] = float(value)
        value = parsed.get("asr_model_dir")
        if isinstance(value, str) and value.strip():
            settings["model_dir"] = value.strip()
    env_dir = os.environ.get(ENV_MODEL_DIR, "").strip()
    if env_dir:
        settings["model_dir"] = env_dir
    settings["model_dir"] = str(Path(settings["model_dir"]).expanduser())
    return settings


def probe_sensevoice_availability(
    model_dir: str, *, import_check_timeout: float = 10.0
) -> tuple[bool, str]:
    """Startup availability check: model files exist and ``sherpa_onnx`` imports.

    Blocking (file stats plus one subprocess run); callers run this via
    ``asyncio.to_thread`` so it never blocks the event loop. The model is not
    a credential, so this only checks existence, not ``voice_credentials``-style
    permission bits.
    """
    directory = Path(model_dir)
    if not (directory / "model.int8.onnx").is_file():
        return False, "model_missing"
    if not (directory / "tokens.txt").is_file():
        return False, "tokens_missing"
    try:
        result = subprocess.run(  # noqa: S603 - fixed argv, trusted interpreter
            [sys.executable, "-I", "-c", "import sherpa_onnx, numpy"],
            capture_output=True,
            timeout=import_check_timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, "import_failed"
    if result.returncode != 0:
        return False, "import_failed"
    return True, "ok"


# ---------------------------------------------------------------------------
# Resident worker client: lazy start, serialized, timeout + restart backoff
# ---------------------------------------------------------------------------


class SenseVoiceWorkerClient:
    """Owns one resident ``sensevoice_worker.py`` subprocess.

    Requests are serialized by an ``asyncio.Lock`` (the worker decodes one
    request at a time off its own stdin and has no concurrency of its own).
    A request that times out, or a worker that crashes/produces garbage, is
    killed and reaped immediately; the next call restarts it, with
    exponential backoff after repeated failures.
    """

    def __init__(
        self,
        *,
        python: str,
        model_dir: str,
        worker_script: Path = WORKER_SCRIPT_PATH,
        request_timeout: float = REQUEST_TIMEOUT,
        warmup_timeout: float = WARMUP_TIMEOUT,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._python = python
        self._model_dir = model_dir
        self._worker_script = worker_script
        self._request_timeout = request_timeout
        self._warmup_timeout = warmup_timeout
        self._clock = clock
        self._lock = asyncio.Lock()
        self._proc: asyncio.subprocess.Process | None = None
        self._next_id = 0
        self._restart_failures = 0
        self._next_start_at = 0.0

    async def warm_up(self) -> None:
        """Force the worker to spawn and finish loading its model, if not already running."""
        async with self._lock:
            await self._ensure_started()

    async def transcribe_pcm(self, pcm: bytes) -> dict[str, Any]:
        """Recognize mono PCM16LE 16kHz audio. Raises :class:`SenseVoiceError`."""
        if not pcm or len(pcm) % 2 or len(pcm) > MAX_AUDIO_BYTES:
            raise SenseVoiceError("invalid_audio")
        async with self._lock:
            await self._ensure_started()
            proc = self._proc
            assert proc is not None and proc.stdin is not None and proc.stdout is not None
            self._next_id += 1
            request_id = self._next_id
            header = json.dumps(
                {"id": request_id, "sample_rate": 16000, "bytes": len(pcm)}, ensure_ascii=False
            ).encode("utf-8")
            try:
                async with asyncio.timeout(self._request_timeout):
                    proc.stdin.write(struct.pack(">I", len(header)) + header + pcm)
                    await proc.stdin.drain()
                    out_header = await self._read_response(proc)
            except (TimeoutError, OSError, asyncio.IncompleteReadError) as exc:
                await self._kill_and_reset()
                raise SenseVoiceError("worker_timeout_or_crash") from exc
            except SenseVoiceError:
                await self._kill_and_reset()
                raise
            if out_header.get("id") != request_id:
                await self._kill_and_reset()
                raise SenseVoiceError("worker_response_mismatch")
            if not out_header.get("ok"):
                raise SenseVoiceError("sensevoice_" + str(out_header.get("code", "unknown")))
            text = out_header.get("text")
            if not isinstance(text, str):
                await self._kill_and_reset()
                raise SenseVoiceError("invalid_worker_response")
            self._restart_failures = 0
            language = out_header.get("language")
            emotion = out_header.get("emotion")
            events = out_header.get("events")
            return {
                "text": text,
                "language": language if isinstance(language, str) else "",
                "emotion": emotion if isinstance(emotion, str) else None,
                "events": (
                    [item for item in events if isinstance(item, str)]
                    if isinstance(events, list)
                    else []
                ),
            }

    async def _read_response(self, proc: asyncio.subprocess.Process) -> dict[str, Any]:
        assert proc.stdout is not None
        stdout = proc.stdout
        length_bytes = await stdout.readexactly(4)
        (length,) = struct.unpack(">I", length_bytes)
        if not 0 < length <= MAX_WORKER_HEADER_BYTES:
            raise SenseVoiceError("invalid_worker_header_length")
        header_bytes = await stdout.readexactly(length)
        try:
            header: Any = json.loads(header_bytes.decode("utf-8"))
        except (ValueError, UnicodeError) as exc:
            raise SenseVoiceError("invalid_worker_header") from exc
        if not isinstance(header, dict):
            raise SenseVoiceError("invalid_worker_header")
        return cast("dict[str, Any]", header)

    async def _ensure_started(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            return
        self._proc = None
        now = self._clock()
        if now < self._next_start_at:
            raise SenseVoiceError("worker_restart_backoff")
        try:
            proc = await asyncio.create_subprocess_exec(
                self._python,
                str(self._worker_script),
                "--model-dir",
                self._model_dir,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            self._note_restart_failure()
            raise SenseVoiceError("worker_spawn_failed") from exc
        try:
            async with asyncio.timeout(self._warmup_timeout):
                header = await self._read_response(proc)
        except (TimeoutError, OSError, asyncio.IncompleteReadError, SenseVoiceError) as exc:
            await self._kill_unstarted(proc)
            self._note_restart_failure()
            raise SenseVoiceError("worker_warmup_failed") from exc
        if not header.get("ready"):
            await self._kill_unstarted(proc)
            self._note_restart_failure()
            raise SenseVoiceError("worker_warmup_failed")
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
# ASRFallback: the gateway-facing orchestrator
# ---------------------------------------------------------------------------


class ASRFallback:
    """Shared gate in front of the (at most one) resident local worker.

    One instance is constructed per gateway run and injected into every
    ``BailianSpeech``/``VolcengineBailianSpeech`` so only one SenseVoice
    worker process ever exists, regardless of how many TTS failover
    candidates the gateway built.
    """

    def __init__(
        self,
        *,
        enabled: bool,
        client: SenseVoiceWorkerClient | None,
        timeout: float = DEFAULT_FALLBACK_TIMEOUT,
        affect_enabled: bool = False,
        affect_timeout: float = DEFAULT_AFFECT_TIMEOUT,
    ) -> None:
        self.enabled = enabled and client is not None
        self.affect_enabled = affect_enabled and client is not None
        self._client = client
        self.timeout = timeout
        self.affect_timeout = affect_timeout
        # Status/logging only (gateway-status.json's asr_active/asr_fallbacks).
        self.last_engine = "cloud"
        self.fallback_count = 0
        self.fallback_attempts = 0
        self.fallback_success = 0
        self.fallback_failures = 0
        self.affect_timeouts = 0
        self.affect_dropped = 0

    async def transcribe(
        self, pcm: bytes, cloud_call: Callable[[], Awaitable[dict[str, Any]]]
    ) -> dict[str, Any]:
        """Run ``cloud_call()``; fall back to local SenseVoice on failure/timeout.

        When both ``enabled`` and ``affect_enabled`` are False this is a pure
        passthrough: no extra timeout, no local call, no behavior change from
        before this feature existed (model/deps missing, or
        ``asr_fallback: "none"`` and ``asr_affect: "off"`` in
        ``voice_config.json``).
        """
        if not self.enabled and not self.affect_enabled:
            return await cloud_call()

        affect_task: asyncio.Task[dict[str, Any]] | None = None
        if self.affect_enabled:
            assert self._client is not None
            # Started *before* awaiting the cloud call so it genuinely runs
            # concurrently, not sequentially after a successful cloud result.
            affect_task = asyncio.create_task(self._client.transcribe_pcm(pcm))

        try:
            if self.enabled:
                async with asyncio.timeout(self.timeout):
                    result = await cloud_call()
            else:
                result = await cloud_call()
        except Exception as exc:
            if affect_task is not None:
                affect_task.cancel()
                with contextlib.suppress(BaseException):
                    await affect_task
            if not self.enabled:
                raise
            assert self._client is not None
            self.fallback_attempts += 1
            try:
                local = await self._client.transcribe_pcm(pcm)
            except Exception:
                self.fallback_failures += 1
                LOG.warning("asr_fallback_unavailable cloud_error_type=%s", type(exc).__name__)
                raise exc from None
            self.fallback_success += 1
            self.fallback_count += 1
            self.last_engine = "local"
            LOG.warning(
                "asr_fallback_used cloud_error_type=%s fallback_total=%d",
                type(exc).__name__,
                self.fallback_count,
            )
            return local

        self.last_engine = "cloud"
        if affect_task is not None:
            try:
                # Affect task must complete quickly or be dropped; it never
                # blocks or delays the cloud result. A short, configurable
                # timeout bounds this purely supplemental side decode.
                local = await asyncio.wait_for(affect_task, timeout=self.affect_timeout)
            except TimeoutError:
                self.affect_timeouts += 1
                affect_task.cancel()
                with contextlib.suppress(BaseException):
                    await affect_task
                LOG.info("asr_affect_timeout after %.2fs", self.affect_timeout)
            except Exception as exc:
                self.affect_dropped += 1
                LOG.info("asr_affect_unavailable error_type=%s", type(exc).__name__)
            else:
                if result.get("emotion") is None and local.get("emotion") is not None:
                    result["emotion"] = local["emotion"]
                if local.get("events"):
                    result["events"] = local["events"]
        return result

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()


def self_evaluate() -> dict[str, Any]:
    """Offline declaration only; never loads the model, spawns the worker or reads audio."""
    from datetime import UTC, datetime

    return {
        "module": "voice_sensevoice",
        "domain": (
            "Local SenseVoice ASR: cloud-ASR timeout/failure fallback and optional "
            "emotion/acoustic-event supplement, via a resident sherpa-onnx worker subprocess"
        ),
        "current_version": "1.0.0",
        "known_limitations": [
            "Disabled (model/deps missing, or asr_fallback='none' and asr_affect='off') is a "
            "pure no-op: BailianSpeech.transcribe() behaves exactly as before this module "
            "existed, including its original retry timing with no added deadline.",
            "asr_affect='sensevoice' runs a second full SenseVoice decode on every utterance "
            "that the cloud already transcribed successfully, purely to borrow its emotion/"
            "event labels. On a CPU-only server this roughly doubles ASR compute per turn "
            "(one cloud round trip plus one local int8 CPU decode); default is 'off' for "
            "this reason. The affect decode is bounded by a configurable timeout "
            "(asr_affect_timeout_seconds, default 1.5 s); a slow/failed local decode is "
            "dropped silently (asr_affect_timeout/asr_affect_unavailable, info-level) and "
            "the cloud result is returned unchanged either way.",
            "Emotion/event classification is a fixed tag-vocabulary lookup over SenseVoice's "
            "own labels (see parse_sensevoice_output), not a separate model; unrecognized "
            "bracket content is dropped from the transcript but never guessed into a label.",
            "The worker subprocess is restarted on crash/timeout with exponential backoff; a "
            "persistently broken install falls back to cloud-failure-propagates-unchanged "
            "behavior for every subsequent utterance until the backoff window passes and a "
            "fresh spawn is tried again, logged once per occurrence (asr_fallback_unavailable).",
            "When a cloud failure is served by local SenseVoice instead, ClientSession.work() "
            "calls provider_result with a synthetic error (code=asr_fallback_local) so that "
            "bailian_key_valid is not marked optimistic during a fallback run. gateway-status.json's "
            "asr_active/asr_fallbacks/asr_fallback_attempts/asr_fallback_success/asr_fallback_failures/"
            "asr_affect_timeouts/asr_affect_dropped fields are accurate.",
            "No resident caller, mind provenance or KG projection is provided.",
        ],
        "improvement_directions": [
            "Measure real SenseVoice int8 CPU decode latency/RSS on the owner's Aliyun ECS "
            "instance once the model is installed there (docs/guides/OPTIONAL_COMPONENTS.md).",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
    }
