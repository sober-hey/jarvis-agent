#!/usr/bin/env python3
"""Resident local SenseVoice ASR worker -- loads the sherpa-onnx SenseVoice int8
model exactly once, then serves one recognition request at a time off a small
length-prefixed binary protocol on stdin/stdout.

Mirrors ``piper_worker.py``'s protocol/claim-fd1 pattern. Unlike Piper,
``sherpa-onnx`` is a declared ``runtime`` extra of this project's own main
venv (see ``pyproject.toml``; ``voice/voice_speaker.py`` already imports it
directly, no isolated venv), so this worker is spawned under the SAME
interpreter as the gateway (``sys.executable``) -- it is still a separate
*process*, not an in-process call, so a native-code crash during decode
cannot take the gateway down, and a stuck decode can be killed on a timeout.

Protocol (length-prefixed, both directions):

    4 bytes  big-endian uint32  N = length of the JSON header that follows
    N bytes  utf-8 JSON header
    body     only a *request* carries a body (raw PCM16LE mono audio); every
             response from this worker carries no body

Request header (from the client):
    {"id": <any JSON value>, "sample_rate": 16000, "bytes": M}
    immediately followed by M bytes of PCM16LE mono audio.

Response header (from this worker):
    ready (sent once, right after the model loads, before the first request
           is read): {"id": null, "ok": true, "ready": true}
    success: {"id": ..., "ok": true, "text": "<tag-free transcript>",
              "language": "zh"|"en"|..., "emotion": "happy"|null,
              "events": ["laughter"]}
    failure: {"id": ..., "ok": false, "code": "<reason>",
              "error_type": "<ExceptionClassName>"}

The header never carries the request audio, and nothing here calls print()
or any logging module on the protocol channel (see claim_protocol_stream(),
identical rationale to piper_worker.py: onnxruntime/sherpa_onnx have been
observed to print banners/warnings straight to stdout during model load). A
worker that fails to load its model writes one failure frame (id null) and
exits 1; the client (voice_sensevoice.SenseVoiceWorkerClient) treats that, a
crash, or a timeout, as "unavailable" and retries with backoff.
"""

from __future__ import annotations

import argparse
import json
import os
import struct
import sys
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from voice_sensevoice import parse_sensevoice_output  # noqa: E402

MAX_HEADER_BYTES = 65536
MAX_AUDIO_BYTES = 16000 * 2 * 60  # 60s mono 16kHz PCM16, matches voice_web MAX_ASR_SECONDS

# Plain stdout so the pure-helper tests (framing only) work without main();
# main() replaces this with a dedicated fd duplicated off the *real* stdout
# before fd 1 gets repointed at stderr (see module docstring).
_PROTOCOL_STREAM: Any = sys.stdout.buffer


def claim_protocol_stream() -> None:
    """Claim fd 1 for the binary protocol, before any import that might print."""
    global _PROTOCOL_STREAM
    protocol_fd = os.dup(1)
    os.dup2(2, 1)
    _PROTOCOL_STREAM = os.fdopen(protocol_fd, "wb", buffering=0)
    sys.stdout = sys.stderr


def _write_frame(header: dict[str, Any]) -> None:
    header_bytes = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    out = _PROTOCOL_STREAM
    out.write(struct.pack(">I", len(header_bytes)))
    out.write(header_bytes)
    out.flush()


def _write_error(request_id: Any, code: str, error_type: str) -> None:
    _write_frame({"id": request_id, "ok": False, "code": code, "error_type": error_type})


def _read_exact(stream: Any, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = stream.read(remaining)
        if not chunk:
            raise EOFError("stdin closed")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_request(stream: Any) -> tuple[Any, bytes]:
    length_bytes = _read_exact(stream, 4)
    (length,) = struct.unpack(">I", length_bytes)
    if not 0 < length <= MAX_HEADER_BYTES:
        raise ValueError("invalid_header_length")
    header: Any = json.loads(_read_exact(stream, length).decode("utf-8"))
    if not isinstance(header, dict):
        raise ValueError("invalid_header")
    request_id = header.get("id")
    size = header.get("bytes")
    if not isinstance(size, int) or not 0 < size <= MAX_AUDIO_BYTES or size % 2:
        raise ValueError("invalid_audio_length")
    audio = _read_exact(stream, size)
    return request_id, audio


def load_recognizer(model_dir: str) -> Any:
    import sherpa_onnx  # type: ignore[import-not-found]

    model_path = os.path.join(model_dir, "model.int8.onnx")
    tokens_path = os.path.join(model_dir, "tokens.txt")
    return sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=model_path,
        tokens=tokens_path,
        num_threads=1,
        use_itn=True,
        language="auto",
    )


def recognize(recognizer: Any, pcm: bytes) -> dict[str, Any]:
    import numpy as np  # type: ignore[import-not-found]

    samples = np.frombuffer(pcm, dtype="<i2").astype("float32") / 32768.0
    stream = recognizer.create_stream()
    stream.accept_waveform(16000, samples)
    recognizer.decode_stream(stream)
    result = stream.result
    text, language, emotion, events = parse_sensevoice_output(
        str(result.text),
        lang=str(getattr(result, "lang", "") or ""),
        emotion=str(getattr(result, "emotion", "") or ""),
        event=str(getattr(result, "event", "") or ""),
    )
    return {"text": text, "language": language, "emotion": emotion, "events": events}


def serve(recognizer: Any) -> int:
    stdin = sys.stdin.buffer
    while True:
        try:
            request_id, audio = _read_request(stdin)
        except EOFError:
            return 0
        except Exception as exc:
            _write_error(None, "bad_request", type(exc).__name__)
            continue
        try:
            payload = recognize(recognizer, audio)
        except Exception as exc:
            _write_error(request_id, "recognition_failed", type(exc).__name__)
            continue
        _write_frame({"id": request_id, "ok": True, **payload})


def main() -> int:
    # Claim the binary protocol channel before anything else -- in
    # particular before argparse and before load_recognizer() imports
    # sherpa_onnx/onnxruntime, which have been seen to print banners
    # straight to stdout. See the module docstring and claim_protocol_stream().
    claim_protocol_stream()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--model-dir", required=True, help="Directory with model.int8.onnx and tokens.txt"
    )
    args = parser.parse_args()
    try:
        recognizer = load_recognizer(args.model_dir)
    except Exception as exc:
        _write_error(None, "model_load_failed", type(exc).__name__)
        return 1
    _write_frame({"id": None, "ok": True, "ready": True})
    return serve(recognizer)


def self_evaluate() -> dict[str, Any]:
    """Offline declaration only; never loads the model, opens stdin or recognizes audio.

    Only reachable as a subprocess spawned by
    ``voice/voice_sensevoice.py``'s ``SenseVoiceWorkerClient``, never imported
    directly by product code (this hook exists for the registry's sake).
    """
    return {
        "module": "sensevoice_worker",
        "domain": "Resident local SenseVoice ASR worker subprocess (stdin/stdout framed protocol)",
        "current_version": "1.0.0",
        "known_limitations": [
            "Serves one request at a time off a single stdin loop; no concurrency of its own "
            "(the gateway bounds concurrency with SenseVoiceWorkerClient's own asyncio.Lock).",
            "A worker that fails to load its model or crashes mid-request writes one error "
            "frame and/or exits nonzero; the client treats that as 'unavailable' and retries "
            "with backoff rather than erroring the whole gateway.",
            "Never logs or prints request/response audio or transcript text; only fixed "
            "reason codes on failure. main() claims fd 1 for the binary protocol before any "
            "import that could print (sherpa_onnx/onnxruntime banners observed on real "
            "stdout) and repoints fd 1/sys.stdout at stderr.",
            "Emotion/event/language tag parsing is delegated to "
            "voice_sensevoice.parse_sensevoice_output (shared, unit-tested without this "
            "worker or a real model).",
        ],
        "improvement_directions": [
            "Measure real decode latency per utterance once a model is installed.",
        ],
        "last_evaluated_at": None,
    }


if __name__ == "__main__":
    raise SystemExit(main())
