"""``system.maintain``: ask the root-side broker to run one fixed maintenance subcommand.

jarvis-daemon runs with NoNewPrivileges=yes, so ``sudo`` can never work from here.
Instead a request file is dropped into the broker queue (root:jarvis 1770); the
systemd path unit ``jarvis-sysmaint-broker.path`` runs the root broker, which
validates it again and writes ``results/<id>.json``.  This handler never gains
privilege and never names the helper program itself.
"""

from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import json
import os
import re
import sys
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from ..errors import TaskFailure, TaskRejected
from ..outcome import Outcome

QUEUE_ENV = "JARVIS_SYSMAINT_QUEUE"
RESULTS_ENV = "JARVIS_SYSMAINT_RESULTS"
DEFAULT_QUEUE = _site_path("/run/jarvis-sysmaint/queue")
DEFAULT_RESULTS = _site_path("/run/jarvis-sysmaint/results")
ALLOWED = frozenset(
    {"check", "security-update", "kernel-update", "restart-unit", "disk-report", "disk-guard"}
)
PARAM_KEYS = frozenset({"command", "unit"})
UNIT_RE = re.compile(r"^[a-z0-9@._-]{1,64}$")
POLL_S = 1.0


def queue_dir() -> Path:
    return Path(os.environ.get(QUEUE_ENV, DEFAULT_QUEUE))


def results_dir() -> Path:
    return Path(os.environ.get(RESULTS_ENV, DEFAULT_RESULTS))


def available() -> bool:
    """只有 Linux 才可能可用：队列背后是 systemd 临时单元，macOS 上永远跑不了。

    原来只判"队列目录可写"，于是 macOS 上 available() 也是 True —— 会真的去
    入队一个永远不会被 systemd 执行的维护任务，等于假报可用（2026-11-25 实测
    test_host_platform 直接断言 must not run systemctl）。
    """
    if not sys.platform.startswith("linux"):
        return False
    queue = queue_dir()
    return queue.is_dir() and os.access(queue, os.W_OK)


def validate(params: Mapping[str, Any], *, max_output_bytes: int) -> None:
    command = params.get("command")
    keys = set(params)
    if command not in ALLOWED:
        raise TaskRejected(
            "invalid_sysmaint_command", "command must be an allowed sysmaint subcommand"
        )
    if command == "restart-unit":
        unit = params.get("unit")
        if keys != {"command", "unit"} or not isinstance(unit, str) or not UNIT_RE.match(unit):
            raise TaskRejected(
                "invalid_sysmaint_unit", "restart-unit needs exactly one valid unit name"
            )
    elif keys != {"command"}:
        raise TaskRejected("invalid_sysmaint_command", "only restart-unit takes a unit")


def run(context: Any) -> Outcome:
    if not sys.platform.startswith("linux"):
        # 队列背后是 systemd 临时单元：在 macOS 上入队等于假报"已受理"。
        raise TaskRejected(
            "sysmaint_requires_linux", f"system maintenance requires Linux (found {sys.platform})"
        )
    if not available():
        raise TaskRejected("sysmaint_unavailable", "maintenance broker queue is not available")
    queue, results = queue_dir(), results_dir()
    request: dict[str, Any] = {
        "schema": "sysmaint_req/1",
        "id": uuid.uuid4().hex,
        "command": str(context.params["command"]),
    }
    if request["command"] == "restart-unit":
        request["unit"] = str(context.params["unit"])
    tmp = queue / (".tmp-" + request["id"])
    try:
        tmp.write_text(json.dumps(request), encoding="utf-8")
        os.replace(tmp, queue / (request["id"] + ".json"))
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise TaskFailure(
            "sysmaint_enqueue_failed", type(exc).__name__, effect_applied=False
        ) from exc
    # From here the broker may act; an unanswered request is an unknown outcome, not a no-op.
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
                "sysmaint_timeout",
                "broker did not answer in time; request may still run (id=" + request["id"] + ")",
                effect_applied=True,
            )
        time.sleep(min(POLL_S, max(0.05, context.remaining())))
    if not isinstance(loaded, dict):
        raise TaskFailure("sysmaint_failed", "broker result is not an object", effect_applied=True)
    payload = cast(dict[str, Any], loaded)
    if not payload.get("ok"):
        detail = str(payload.get("error") or f"exit {payload.get('rc')}")
        raise TaskFailure("sysmaint_failed", detail, effect_applied=True, result=payload)
    result: dict[str, Any] = {
        "command": request["command"],
        "unit": request.get("unit"),
        "request_id": request["id"],
        "duration_s": payload.get("duration_s"),
        "json": payload.get("json"),
    }
    encoded = json.dumps(result, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return Outcome(result=result, output_bytes=len(encoded), effect_applied=True)
