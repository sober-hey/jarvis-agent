"""``root.exec``: ask the root-side broker to run one argv as root.

jarvis-daemon runs with ``NoNewPrivileges=yes``, so ``sudo`` can never work from
here.  Like :mod:`system_maintain`, this handler only leaves a request file in a
queue owned by ``root:jarvis`` (mode 1770).  The systemd path unit
``jarvis-root-broker.path`` starts the root broker, which classifies the command,
and -- when the command could endanger the system or kernel -- pushes a fresh
Baidu Netdisk backup plus a handoff document *before* executing anything.  This
handler never gains privilege, never writes outside the queue and never names
the broker program.

Request  ``root_exec_req/1``::

    {"schema": "root_exec_req/1", "id": "<32 hex>", "job_id": "k0t-...",
     "argv": ["systemctl", "restart", "nginx"], "reason": "...",
     "timeout_s": 120.0, "handoff": "optional markdown"}

Result ``root_exec_res/1``::

    {"schema": "root_exec_res/1", "id": "...", "ok": true, "executed": true,
     "rc": 0, "stdout": "...", "stderr": "...", "duration_s": 0.4,
     "risk": {...}, "backup": {...}|null, "handoff": {...}|null}

``ok`` means the command ran and exited zero.  A non-zero exit is reported as a
failed task whose receipt still carries ``rc`` and the (truncated) streams, so
the next thinking round can see what happened.
"""

from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import json
import math
import os
import sys
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NoReturn, cast

from ..errors import TaskFailure, TaskRejected
from ..outcome import Outcome

QUEUE_ENV = "JARVIS_ROOT_EXEC_QUEUE"
RESULTS_ENV = "JARVIS_ROOT_EXEC_RESULTS"
DEFAULT_QUEUE = _site_path("/run/jarvis-root-exec/queue")
DEFAULT_RESULTS = _site_path("/run/jarvis-root-exec/results")

SCHEMA = "root_exec_req/1"
RESULT_SCHEMA = "root_exec_res/1"
PARAM_KEYS = frozenset({"argv", "reason", "timeout_s", "handoff"})
MAX_ARGV = 64
MAX_ARG_CHARS = 4096
MAX_REASON_CHARS = 2000
MAX_HANDOFF_CHARS = 16000
MIN_COMMAND_TIMEOUT_S = 1.0
MAX_COMMAND_TIMEOUT_S = 1800.0
DEFAULT_COMMAND_TIMEOUT_S = 120.0
POLL_S = 1.0

#: Broker-side streams are already capped; these caps protect the job ledger when
#: a caller asks for a small ``max_output_bytes``.
STREAM_CAPS = (8192, 4096, 2048, 1024, 512, 256, 128, 64, 32, 0)


def queue_dir() -> Path:
    return Path(os.environ.get(QUEUE_ENV, DEFAULT_QUEUE))


def results_dir() -> Path:
    return Path(os.environ.get(RESULTS_ENV, DEFAULT_RESULTS))


def available() -> bool:
    """True while the Linux root broker queue exists and jarvis may enqueue."""
    if not sys.platform.startswith("linux"):
        return False
    queue = queue_dir()
    return queue.is_dir() and os.access(queue, os.W_OK)


def _reject(code: str, detail: str) -> NoReturn:
    raise TaskRejected(code, detail)


def _timeout(params: Mapping[str, Any]) -> float:
    raw = params.get("timeout_s", DEFAULT_COMMAND_TIMEOUT_S)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        _reject("invalid_root_exec_timeout", "timeout_s must be a number")
    value = float(raw)
    if not math.isfinite(value) or not MIN_COMMAND_TIMEOUT_S <= value <= MAX_COMMAND_TIMEOUT_S:
        _reject(
            "invalid_root_exec_timeout",
            f"timeout_s must be within {MIN_COMMAND_TIMEOUT_S}..{MAX_COMMAND_TIMEOUT_S}",
        )
    return value


def validate(params: Mapping[str, Any], *, max_output_bytes: int) -> None:
    """Refuse malformed requests before anything reaches the root queue."""

    unknown = set(params) - PARAM_KEYS
    if unknown:
        _reject("invalid_root_exec_params", f"unknown params: {sorted(unknown)}")
    argv_raw = params.get("argv")
    if not isinstance(argv_raw, list):
        _reject("invalid_root_exec_argv", "argv must be a list of strings")
    argv: list[object] = list(argv_raw)
    if not 1 <= len(argv) <= MAX_ARGV:
        _reject("invalid_root_exec_argv", f"argv must hold 1..{MAX_ARGV} items")
    for item in argv:
        if not isinstance(item, str) or not item:
            _reject("invalid_root_exec_argv", "argv items must be non-empty strings")
        if len(item) > MAX_ARG_CHARS:
            _reject("invalid_root_exec_argv", f"argv item longer than {MAX_ARG_CHARS} characters")
        if "\x00" in item:
            _reject("invalid_root_exec_argv", "argv items must not contain NUL")
    reason = params.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        _reject("invalid_root_exec_reason", "reason must be a non-empty string")
    if len(reason) > MAX_REASON_CHARS:
        _reject("invalid_root_exec_reason", f"reason longer than {MAX_REASON_CHARS} characters")
    if "timeout_s" in params:
        _timeout(params)
    if "handoff" in params:
        handoff = params["handoff"]
        if not isinstance(handoff, str):
            _reject("invalid_root_exec_handoff", "handoff must be a string")
        if len(handoff) > MAX_HANDOFF_CHARS:
            _reject(
                "invalid_root_exec_handoff", f"handoff longer than {MAX_HANDOFF_CHARS} characters"
            )
    # max_output_bytes is enforced by the runner; the handler only needs to know
    # that the ceiling exists.  Keep the parameter for the registry signature.


def _tail(text: Any, cap: int) -> str:
    value = "" if text is None else str(text)
    return value if len(value) <= cap else value[-cap:] if cap else ""


def _fit(result: dict[str, Any], limit: int) -> tuple[dict[str, Any], int]:
    """Shrink the two streams until the canonical JSON fits ``limit`` bytes."""

    original_stdout = "" if result.get("stdout") is None else str(result.get("stdout"))
    original_stderr = "" if result.get("stderr") is None else str(result.get("stderr"))
    trial: dict[str, Any] = dict(result)
    encoded = b""
    for cap in STREAM_CAPS:
        trial = dict(result)
        trial["stdout"] = _tail(original_stdout, cap)
        trial["stderr"] = _tail(original_stderr, cap)
        trial["stdout_truncated"] = (
            bool(result.get("stdout_truncated")) or len(original_stdout) > cap
        )
        trial["stderr_truncated"] = (
            bool(result.get("stderr_truncated")) or len(original_stderr) > cap
        )
        encoded = json.dumps(trial, ensure_ascii=False, sort_keys=True).encode("utf-8")
        if len(encoded) <= limit:
            return trial, len(encoded)
    # The housekeeping fields alone exceed an absurdly small ceiling; the runner
    # will record output_too_large instead of silently dropping the result.
    return trial, len(encoded)


def _failure(payload: dict[str, Any], limit: int) -> TaskFailure:
    executed = bool(payload.get("executed"))
    detail = str(payload.get("error") or f"exit {payload.get('rc')}")
    result, _ = _fit(payload, limit)
    return TaskFailure(
        "root_exec_failed" if executed else "root_exec_refused",
        detail,
        effect_applied=executed,
        result=result,
    )


def run(context: Any) -> Outcome:
    if not sys.platform.startswith("linux"):
        raise TaskRejected(
            "root_exec_unavailable", "root broker requires Linux; refusing execution"
        )
    if not available():
        raise TaskRejected("root_exec_unavailable", "root broker queue is not available")
    queue, results = queue_dir(), results_dir()
    reason = str(context.params["reason"]).strip()
    request: dict[str, Any] = {
        "schema": SCHEMA,
        "id": uuid.uuid4().hex,
        "job_id": str(getattr(context.request, "job_id", "")),
        "argv": [str(item) for item in context.params["argv"]],
        "reason": reason,
        "timeout_s": _timeout(context.params),
    }
    handoff = context.params.get("handoff")
    if isinstance(handoff, str) and handoff.strip():
        request["handoff"] = handoff
    tmp = queue / (".tmp-" + request["id"])
    try:
        tmp.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, queue / (request["id"] + ".json"))
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise TaskFailure(
            "root_exec_enqueue_failed", type(exc).__name__, effect_applied=False
        ) from exc
    # From here the broker may act; an unanswered request is an unknown outcome.
    context.mark_effect()
    answer = results / (request["id"] + ".json")
    loaded: object = None
    while True:
        if answer.exists():
            try:
                loaded = json.loads(answer.read_text(encoding="utf-8"))
                break
            except (OSError, ValueError):
                pass  # the broker writes atomically; a read race just retries
        if context.remaining() <= 0:
            raise TaskFailure(
                "root_exec_timeout",
                "broker did not answer in time; request may still run (id=" + request["id"] + ")",
                effect_applied=True,
            )
        time.sleep(min(POLL_S, max(0.05, context.remaining())))
    if not isinstance(loaded, dict):
        raise TaskFailure("root_exec_failed", "broker result is not an object", effect_applied=True)
    payload = cast(dict[str, Any], loaded)
    if payload.get("schema") != RESULT_SCHEMA:
        raise TaskFailure("root_exec_failed", "broker result schema mismatch", effect_applied=True)
    if not payload.get("ok"):
        raise _failure(payload, int(getattr(context, "max_output_bytes", 64 * 1024)))
    result: dict[str, Any] = {
        "request_id": request["id"],
        "rc": payload.get("rc"),
        "duration_s": payload.get("duration_s"),
        "stdout": payload.get("stdout", ""),
        "stderr": payload.get("stderr", ""),
        "stdout_truncated": bool(payload.get("stdout_truncated")),
        "stderr_truncated": bool(payload.get("stderr_truncated")),
        "risk": payload.get("risk"),
        "backup": payload.get("backup"),
        "handoff": payload.get("handoff"),
    }
    fitted, size = _fit(result, int(getattr(context, "max_output_bytes", 64 * 1024)))
    return Outcome(result=fitted, output_bytes=size, effect_applied=True)
