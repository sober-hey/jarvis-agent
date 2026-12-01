#!/usr/bin/env python3
"""Resident Piper synthesis worker — runs under the isolated piper-venv, not the
main .venv (``uv sync --frozen`` there deletes any package it did not lock).

Protocol (stdin/stdout, line-delimited JSON requests, length-prefixed binary
responses):

  Request  (one JSON object per line on stdin):
      {"id": <any JSON value>, "text": "<utf-8 text>", "length_scale": 1.05}

  Response (stdout, binary):
      4 bytes  big-endian uint32  N = length of the JSON header that follows
      N bytes  utf-8 JSON header:
          ready (sent once, right after the model loads, before the first
                 request is read): {"id": null, "ok": true, "ready": true,
                     "sample_rate": 22050}
          success: {"id": ..., "ok": true, "sample_rate": 22050,
                     "channels": 1, "format": "pcm_s16le", "bytes": M}
          failure: {"id": ..., "ok": false, "code": "<reason>",
                     "error_type": "<ExceptionClassName>"}
      M bytes  raw little-endian signed 16-bit PCM mono audio (only when ok
               and ``bytes`` > 0)

The header never carries the request text or any model output text, and
nothing here calls ``print()`` or any logging module on the protocol
channel. The ready frame lets the client (``voice_piper.PiperWorkerClient``)
apply a separate, much longer timeout to cold-start model loading than to
each per-sentence synthesis request: the model load (~157 MB onnx) can take
longer than one sentence's synthesis deadline, so folding it into the first
request's timeout would spuriously treat a merely-slow-starting worker as
crashed.

main() claims file descriptor 1 for this binary protocol *before* doing
anything else — in particular before importing/loading the ``piper``/
``onnxruntime`` stack, which has been observed to print library banners or
warnings straight to stdout. It duplicates the real stdout fd into a
private descriptor used for nothing but framed protocol writes, then points
fd 1 at stderr and replaces ``sys.stdout`` with ``sys.stderr`` so *any*
accidental print (ours, piper's, onnxruntime's, a C extension writing
directly to fd 1) lands on stderr instead of corrupting the framing. A
worker that fails to load its model writes one failure frame with ``id``
null and exits 1; the gateway-side client treats both a load failure and a
missing/garbled ready frame as "unavailable" and retries with backoff.

Loads the Piper voice exactly once at startup, then serves requests
serially off stdin — simple and correct, since synthesis is CPU-bound and
the gateway already bounds concurrency with its own asyncio.Lock per worker.
Only depends on the standard library plus the ``piper`` package (and
whatever ``piper-tts`` itself pulls in, e.g. numpy) — nothing installed into
the main product .venv.
"""

from __future__ import annotations

import argparse
import json
import os
import struct
import sys
from pathlib import Path
from typing import Any

MAX_REQUEST_LINE_BYTES = 32_000
MIN_LENGTH_SCALE = 0.1
MAX_LENGTH_SCALE = 5.0

# The binary protocol channel. Starts out as plain stdout so the pure-helper
# tests (parsing, framing) work without calling main(); main() replaces this
# with a dedicated fd duplicated off the *real* stdout before fd 1 gets
# repointed at stderr (see module docstring and claim_protocol_stream()).
_PROTOCOL_STREAM: Any = sys.stdout.buffer


def claim_protocol_stream() -> None:
    """Claim fd 1 for the binary protocol, before any import that might print.

    Duplicates the current stdout fd into a private, unbuffered binary
    stream reserved for ``_write_frame`` and repoints fd 1 (and
    ``sys.stdout``) at stderr. Idempotent is not required/assumed: this is
    called exactly once, at the very top of ``main()``.
    """
    global _PROTOCOL_STREAM
    protocol_fd = os.dup(1)
    os.dup2(2, 1)
    _PROTOCOL_STREAM = os.fdopen(protocol_fd, "wb", buffering=0)
    sys.stdout = sys.stderr


def _write_frame(header: dict[str, Any], payload: bytes = b"") -> None:
    """Write one length-prefixed response frame and flush it.

    Always uses ``_PROTOCOL_STREAM`` (real stdout, claimed by
    ``claim_protocol_stream()`` before any model-loading import runs): this
    channel carries only this binary framing, never text, so nothing else
    may write to it.
    """
    header_bytes = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    out = _PROTOCOL_STREAM
    out.write(struct.pack(">I", len(header_bytes)))
    out.write(header_bytes)
    if payload:
        out.write(payload)
    out.flush()


def _write_error(request_id: Any, code: str, error_type: str) -> None:
    _write_frame({"id": request_id, "ok": False, "code": code, "error_type": error_type})


def resolve_espeak_data_dir(explicit: str | None) -> str | None:
    """Locate Piper's espeak-ng phonemizer data directory.

    Preference order: an explicit ``--espeak-data-dir`` argument, then the
    ``espeakng_loader`` package (piper-tts>=1.3's own locator, when present),
    then a best-effort scan next to the installed ``piper`` package. Returns
    None when nothing is found; the caller then omits the keyword entirely
    and lets ``PiperVoice.load`` apply its own default (piper-tts 1.3 does
    not require this argument when espeakng_loader is installed).
    """
    if explicit:
        return explicit
    try:
        import espeakng_loader  # type: ignore[import-not-found]

        path = espeakng_loader.get_data_path()
        if path:
            return str(path)
    except Exception:
        pass
    try:
        import piper

        package_dir = Path(piper.__file__).resolve().parent
        for candidate in (package_dir / "espeak-ng-data", package_dir.parent / "espeak-ng-data"):
            if (candidate / "phontab").is_file():
                return str(candidate)
    except Exception:
        pass
    return None


def load_voice(model_path: str, config_path: str | None, espeak_data_dir: str | None) -> Any:
    from piper import PiperVoice  # type: ignore[import-not-found]

    resolved_config = config_path or (model_path + ".json")
    data_dir = resolve_espeak_data_dir(espeak_data_dir)
    kwargs: dict[str, Any] = {"config_path": resolved_config}
    if data_dir:
        kwargs["espeak_data_dir"] = data_dir
    return PiperVoice.load(model_path, **kwargs)


def synthesize_pcm16(voice: Any, text: str, length_scale: float) -> tuple[bytes, int]:
    import numpy as np
    from piper import SynthesisConfig  # type: ignore[import-not-found]

    chunks = [
        chunk.audio_float_array
        for chunk in voice.synthesize(text, syn_config=SynthesisConfig(length_scale=length_scale))
    ]
    if not chunks:
        raise RuntimeError("piper_empty_audio")
    audio = np.concatenate(chunks).astype(np.float32)
    clipped = np.clip(audio, -1.0, 1.0)
    pcm16 = (clipped * 32767.0).astype("<i2").tobytes()
    sample_rate = int(voice.config.sample_rate)
    return pcm16, sample_rate


def _parse_request(raw_line: str) -> tuple[Any, str, float]:
    request: Any = json.loads(raw_line)
    if not isinstance(request, dict):
        raise ValueError("request must be a JSON object")
    request_id = request.get("id")
    text = request.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text must be a nonempty string")
    length_scale = request.get("length_scale", 1.05)
    if (
        not isinstance(length_scale, (int, float))
        or isinstance(length_scale, bool)
        or not (MIN_LENGTH_SCALE <= length_scale <= MAX_LENGTH_SCALE)
    ):
        raise ValueError("length_scale out of range")
    return request_id, text, float(length_scale)


def serve(voice: Any) -> int:
    for raw_line in sys.stdin:
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        if len(raw_line.encode("utf-8", "surrogatepass")) > MAX_REQUEST_LINE_BYTES:
            _write_error(None, "request_too_large", "ValueError")
            continue
        request_id: Any = None
        try:
            request_id, text, length_scale = _parse_request(raw_line)
        except Exception as exc:
            _write_error(request_id, "bad_request", type(exc).__name__)
            continue
        try:
            pcm, sample_rate = synthesize_pcm16(voice, text, length_scale)
        except Exception as exc:
            _write_error(request_id, "synthesis_failed", type(exc).__name__)
            continue
        _write_frame(
            {
                "id": request_id,
                "ok": True,
                "sample_rate": sample_rate,
                "channels": 1,
                "format": "pcm_s16le",
                "bytes": len(pcm),
            },
            pcm,
        )
    return 0


def main() -> int:
    # Claim the binary protocol channel before anything else -- in
    # particular before argparse (whose --help text would otherwise land on
    # stdout) and before load_voice() imports piper/onnxruntime, which have
    # been seen to print banners/warnings straight to stdout. See the module
    # docstring and claim_protocol_stream().
    claim_protocol_stream()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, help="Path to the .onnx Piper voice model")
    parser.add_argument(
        "--config", default=None, help="Path to the model's .onnx.json; defaults to model + .json"
    )
    parser.add_argument("--espeak-data-dir", default=None)
    args = parser.parse_args()
    try:
        voice = load_voice(args.model, args.config, args.espeak_data_dir)
    except Exception as exc:
        _write_error(None, "model_load_failed", type(exc).__name__)
        return 1
    _write_frame(
        {"id": None, "ok": True, "ready": True, "sample_rate": int(voice.config.sample_rate)}
    )
    return serve(voice)


def self_evaluate() -> dict[str, Any]:
    """Offline declaration only; never loads a model, opens stdin or writes audio.

    Runs under the isolated piper-venv interpreter, not the product's main
    .venv or its Python version -- this hook exists for the registry's sake
    and is never imported by product code (only spawned as a subprocess by
    voice/voice_piper.py's PiperWorkerClient).
    """
    return {
        "module": "piper_worker",
        "domain": "Resident Piper synthesis worker subprocess (stdin/stdout framed protocol)",
        "current_version": "1.0.0",
        "known_limitations": [
            "Runs under a separate piper-venv interpreter the main .venv never depends on; "
            "only reachable through voice_piper.PiperWorkerClient, never imported directly.",
            "Serves one request at a time off a single stdin loop; no concurrency of its own.",
            "A worker that fails to load its model or crashes mid-request writes one error "
            "frame and/or exits nonzero; the gateway-side client treats that as 'unavailable' "
            "and retries with backoff rather than erroring the whole gateway.",
            "Never logs or prints request/response text; only fixed reason codes on failure. "
            "main() claims fd 1 for the binary protocol before any import that could print "
            "(piper/onnxruntime banners observed on real stdout) and repoints fd 1/sys.stdout "
            "at stderr, so library log noise during model load cannot corrupt framing.",
            "Writes one 'ready' frame right after the model finishes loading, before reading "
            "the first request, so the client can apply a separate (longer) warm-up timeout "
            "to cold-start model load without charging it against the per-sentence deadline.",
        ],
        "improvement_directions": [
            "Measure real synthesis latency per request once a model is installed.",
        ],
        "last_evaluated_at": None,
    }


if __name__ == "__main__":
    raise SystemExit(main())
