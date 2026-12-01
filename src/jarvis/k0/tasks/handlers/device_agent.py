"""``device.agent``: hand one instruction to the agent CLI on a device.

Server side only. The handler maps a small, closed set of actions onto the
device's ``server_tool``:

======================  ======================  ==========================
action                  server_tool             arguments
======================  ======================  ==========================
``status``              ``agent_status``        ``{}``
``run``                 ``agent_run``           ``instruction``, ``workdir``
``job``                 ``agent_job``           ``job_id``
======================  ======================  ==========================

Everything goes through :class:`tool_router.ToolRouter`. Only a ``completed``
status counts as success: ``awaiting_approval`` (never silently approved),
``denied``, ``failed`` and ``unknown`` all fail the job with their own code, so
the ledger never claims an effect that did not happen. ``run`` marks the effect
exactly when the router reported ``completed``.
"""

from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import fcntl
import json
import math
import os
import re
import time
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..errors import TaskFailure, TaskRejected
from ..outcome import Outcome

KIND = "device.agent"

PARAM_KEYS = frozenset({"device_id", "action", "instruction", "workdir", "job_id"})

# action -> server tool on the device side.
ACTIONS: dict[str, str] = {
    "status": "agent_status",
    "run": "agent_run",
    "job": "agent_job",
}

DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

MAX_INSTRUCTION = 20000  # must match the device side cap; sync before raising
MAX_WORKDIR = 1024
MAX_JOB_ID = 256
MAX_MATERIAL = 8000
# Hard ceiling on device agent runs per device, so a looping mind cannot turn the
# device into an open-ended execution host.
MAX_RUNS_PER_HOUR = 6
RATE_WINDOW_SECONDS = 3600.0
RATE_STATE_NAME = "device_agent_runs.json"

DEFAULT_TASK_NAME = "device_run"


def _jarvis_home() -> Path:
    return Path(os.environ.get("JARVIS_HOME") or "~").expanduser() / ".jarvis"


def default_router() -> Any:
    """Build the router the handler uses when the runner injected none."""

    from tool_router import ToolRouter  # type: ignore[import-not-found]

    data_root = _jarvis_home()
    repo_root = Path(os.environ.get("JARVIS_REPO") or _site_path("/opt/jarvis"))
    return ToolRouter(
        # Same roots as daemon_wiring: the gate refuses to run when its own state
        # (under data_root) is reachable through an allowed root.
        allowed_roots=[repo_root, data_root / "workspace"],
        data_root=data_root,
        mind_store=None,
        repo_root=repo_root,
    )


# ---------------------------------------------------------------------------
# Redaction: what the device reports flows back into the mind's notes, so a
# token that a command printed must not survive the trip.
# ---------------------------------------------------------------------------

REDACTED = "[已脱敏]"

_SECRET_PATTERNS = (
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
        re.S,
    ),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    # No word-boundary anchors: material is JSON, so a token is often preceded
    # by the two characters of an escaped "\n", which defeats \b.
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{8,}"),
    re.compile(r"xox[abposr]-[A-Za-z0-9\-]{8,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-+/=]{8,}"),
)

_ENTROPY_CANDIDATE_RE = re.compile(r"[A-Za-z0-9+/=_\-]{40,}")


def redact_secrets(text: str) -> tuple[str, int]:
    """Replace credentials and high-entropy blobs; return (text, count)."""

    if not text:
        return text, 0
    total = 0
    out = text
    for pattern in _SECRET_PATTERNS:
        out, hits = pattern.subn(REDACTED, out)
        total += hits

    def _sub(match: re.Match[str]) -> str:
        nonlocal total
        token = match.group(0)
        if not _high_entropy(token):
            return token
        total += 1
        return REDACTED

    out = _ENTROPY_CANDIDATE_RE.sub(_sub, out)
    return out, total


def _high_entropy(token: str) -> bool:
    counts = Counter(token)
    total = len(token)
    entropy = 0.0
    for count in counts.values():
        p = count / total
        entropy -= p * math.log2(p)
    if entropy < 3.5:
        return False
    classes = 0
    for pattern in (r"[a-z]", r"[A-Z]", r"\d"):
        if re.search(pattern, token):
            classes += 1
    return classes >= 2


def _rate_state_path(context: Any) -> Path:
    """Where the run budget lives: the K0 root, never a per-job directory.

    A budget that resets with every job is no budget at all, so the path comes
    from the workspace the runner shares across jobs (``JobContext.workspace``,
    whose ``root_path()`` is ``<k0 root>/workspace``). When that cannot be
    resolved the run is refused: falling back to a fresh file per job would let
    a looping mind run without limit.
    """

    candidates: list[Path] = []
    for attr in ("k0_root", "root"):
        value = getattr(context, attr, None)
        if isinstance(value, (str, Path)) and str(value):
            candidates.append(Path(value))
    workspace = getattr(context, "workspace", None)
    # ``JobWorkspace.root_path`` is a property, not a method.
    root_path = getattr(workspace, "root_path", None)
    if isinstance(root_path, (str, Path)) and str(root_path):
        resolved = Path(root_path)
        # ``<k0 root>/workspace`` -> ``<k0 root>``; the budget lives beside
        # the journal, not inside the jobs' own workspace tree.
        candidates.append(resolved.parent if resolved.name == "workspace" else resolved)

    job_dir = getattr(context, "job_dir", None)
    job_path = Path(job_dir) if isinstance(job_dir, (str, Path)) and str(job_dir) else None
    for root in candidates:
        if job_path is not None and (root == job_path or job_path in root.parents):
            continue  # per-job state is useless as a cross-job budget
        return root / "state" / RATE_STATE_NAME
    raise TaskFailure(
        "device_run_budget_unavailable",
        "no shared K0 root on this context; refusing to run without a budget",
    )


class DeviceRunLimiter:
    """Per-device hourly cap on ``action=run``, persisted across restarts."""

    def __init__(self, path: Path, *, clock: Any = None) -> None:
        self.path = Path(path)
        self._clock = clock or time.time

    def _read(self, handle: Any) -> dict[str, list[float]]:
        """Parse the state file. Corruption refuses the run, never resets it.

        Treating an unreadable file as empty would hand every device a fresh
        budget, which is exactly the loop the cap exists to stop.
        """

        handle.seek(0)
        raw = handle.read()
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise TaskFailure(
                "device_run_budget_unavailable",
                f"run budget state is not JSON ({self.path.name}): {exc}",
            ) from exc
        if not isinstance(data, dict):
            raise TaskFailure(
                "device_run_budget_unavailable",
                f"run budget state is not an object ({self.path.name})",
            )
        clean: dict[str, list[float]] = {}
        for key, value in data.items():
            if not isinstance(key, str) or not isinstance(value, list):
                raise TaskFailure(
                    "device_run_budget_unavailable",
                    f"run budget state is malformed ({self.path.name})",
                )
            stamps: list[float] = []
            for item in value:
                if isinstance(item, bool) or not isinstance(item, (int, float)):
                    raise TaskFailure(
                        "device_run_budget_unavailable",
                        f"run budget state is malformed ({self.path.name})",
                    )
                stamps.append(float(item))
            if stamps:
                clean[key] = stamps
        return clean

    def check_and_consume(self, device_id: str) -> None:
        """Raise ``device_run_rate_limited`` when this device is out of budget."""

        now = float(self._clock())
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(self.path, "a+", encoding="utf-8") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            except OSError as exc:
                # Without the lock two workers can both spend the last slot.
                raise TaskFailure(
                    "device_run_budget_unavailable",
                    f"cannot lock the run budget ({self.path.name}): {exc}",
                ) from exc
            os.fchmod(handle.fileno(), 0o600)
            data = self._read(handle)
            # A stamp from the future is still a spend: count it now instead of
            # dropping it, or a clock jump would silently refill the budget.
            recent = []
            for stamp in data.get(device_id, []):
                if stamp > now:
                    stamp = now
                if now - stamp < RATE_WINDOW_SECONDS:
                    recent.append(stamp)
            if len(recent) >= MAX_RUNS_PER_HOUR:
                raise TaskFailure(
                    "device_run_rate_limited",
                    f"{device_id} already ran {len(recent)} tasks in the last hour "
                    f"(cap {MAX_RUNS_PER_HOUR}); wait before retrying",
                )
            recent.append(now)
            data[device_id] = recent
            payload = json.dumps(data, ensure_ascii=False, sort_keys=True)
            handle.seek(0)
            handle.truncate()
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())


def _text_param(params: Mapping[str, Any], key: str, limit: int, *, code: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value.strip():
        raise TaskRejected(code, f"{key} must be a non-empty string")
    if len(value) > limit:
        raise TaskRejected(code, f"{key} longer than {limit}")
    if "\x00" in value:
        raise TaskRejected(code, f"{key} contains NUL")
    return value


def validate(params: Mapping[str, Any], *, max_output_bytes: int) -> None:
    extra = sorted(set(params) - PARAM_KEYS)
    if extra:
        raise TaskRejected("invalid_params", f"unexpected params: {', '.join(extra)}")

    device_id = params.get("device_id")
    if not isinstance(device_id, str) or not DEVICE_ID_RE.match(device_id):
        raise TaskRejected(
            "invalid_device_id", "device_id must match [A-Za-z0-9][A-Za-z0-9_.-]{0,63}"
        )

    action = params.get("action")
    if not isinstance(action, str) or action not in ACTIONS:
        raise TaskRejected("invalid_action", f"action must be one of {', '.join(sorted(ACTIONS))}")

    if action == "status":
        others = sorted(set(params) - {"device_id", "action"})
        if others:
            raise TaskRejected(
                "invalid_params", f"status takes no other params: {', '.join(others)}"
            )
        return

    if action == "run":
        _text_param(params, "instruction", MAX_INSTRUCTION, code="invalid_instruction")
        _text_param(params, "workdir", MAX_WORKDIR, code="invalid_workdir")
        return

    _text_param(params, "job_id", MAX_JOB_ID, code="invalid_job_id")


def _arguments(action: str, params: Mapping[str, Any]) -> dict[str, Any]:
    if action == "run":
        return {
            "instruction": params["instruction"],
            "workdir": params["workdir"],
        }
    if action == "job":
        return {"job_id": params["job_id"]}
    return {}


def _device_payload(response: Mapping[str, Any]) -> Any:
    """What the device said, without the router and MCP envelopes around it.

    A real device answers ``result.result.content[0].text`` holding JSON; plain
    mappings are accepted as they are.
    """
    node: Any = response.get("result")
    for _ in range(4):
        if not isinstance(node, Mapping):
            return node
        content = node.get("content")
        if isinstance(content, list) and content and isinstance(content[0], Mapping):
            text = content[0].get("text")
            if isinstance(text, str):
                try:
                    return json.loads(text)
                except ValueError:
                    return text
        if "result" not in node:
            return node
        node = node["result"]
    return node


def _device_error(response: Mapping[str, Any], action: str) -> str | None:
    """The device's own refusal. A failed *job* is a fact to report, not a failed call."""
    node: Any = response.get("result")
    for _ in range(4):
        if not isinstance(node, Mapping):
            break
        if node.get("isError") is True:
            payload = _device_payload(response)
            detail = payload.get("error") if isinstance(payload, Mapping) else payload
            return str(detail or "device reported an error")
        node = node.get("result")
    payload = _device_payload(response)
    if action != "job" and isinstance(payload, Mapping) and payload.get("error"):
        return str(payload["error"])
    return None


def _response_job_id(response: Mapping[str, Any]) -> str | None:
    payload = _device_payload(response)
    if isinstance(payload, Mapping):
        for key in ("job_id", "id"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value
    value = response.get("job_id")
    return value if isinstance(value, str) and value else None


def _material_and_count(response: Mapping[str, Any]) -> tuple[str, int]:
    """Material for the mind's notes, with credentials stripped out.

    Redaction runs before the cut at ``MAX_MATERIAL``: truncating first can split
    a token in half, and the surviving head then matches no pattern and reaches
    the notes intact.
    """

    text, count = redact_secrets(_material_raw(response))
    return text[:MAX_MATERIAL], count


def _material(response: Mapping[str, Any]) -> str:
    return _material_and_count(response)[0]


def _material_raw(response: Mapping[str, Any]) -> str:
    payload = _device_payload(response)
    if isinstance(payload, str):
        text = payload
    else:
        try:
            text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            text = str(payload)
    return text


def run(context: Any) -> Outcome:
    params = context.params
    device_id = params["device_id"]
    action = params["action"]

    if action == "run":
        # Spend the budget before the device is touched: a refused call must not
        # leave a task running, and status/job reads are free.
        limiter = DeviceRunLimiter(_rate_state_path(context), clock=getattr(context, "clock", None))
        limiter.check_and_consume(device_id)

    router = getattr(context, "router", None)
    owned_router = False
    if router is None:
        try:
            router = default_router()
            owned_router = True
        except Exception as exc:  # tool_router missing on a server without it
            raise TaskFailure("device_route_failed", f"router unavailable: {exc}") from exc
    try:
        return _deliver(context, router, device_id, action)
    finally:
        # A router we built is ours to close; an injected one outlives this job
        # and closing it would break every later job.
        if owned_router:
            close = getattr(router, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # teardown must never mask the job outcome
                    pass


def _deliver(context: Any, router: Any, device_id: str, action: str) -> Outcome:
    params = context.params

    request = {
        "device_id": device_id,
        "server_tool": ACTIONS[action],
        "arguments": _arguments(action, params),
    }
    try:
        response = router.route(DEFAULT_TASK_NAME, request)
    except Exception as exc:
        raise TaskFailure("device_route_failed", f"{type(exc).__name__}: {exc}") from exc

    if not isinstance(response, Mapping):
        raise TaskFailure("device_route_failed", f"router returned {type(response).__name__}")

    status = response.get("status")
    if status == "awaiting_approval":
        raise TaskFailure("device_needs_approval", "device run needs Sir's approval")
    if status == "denied":
        raise TaskFailure("device_denied", "device run was denied")
    if status == "unknown":
        raise TaskFailure("device_outcome_unknown", "router lost the outcome; do not retry blindly")
    if status != "completed":
        detail = response.get("error") or f"status {status!r}"
        raise TaskFailure("device_call_failed", str(detail))

    refusal = _device_error(response, action)
    if refusal is not None:
        raise TaskFailure("device_call_failed", refusal)

    job_id = _response_job_id(response) if action == "run" else None
    if action == "run":
        # No job id means nothing is known to be running: not an effect.
        if not job_id:
            raise TaskFailure("device_call_failed", "device returned no job_id")
        context.mark_effect()
        summary = f"已在设备 {device_id} 上提交 agent 任务 {job_id}"
    elif action == "job":
        summary = f"已读取设备 {device_id} 上的任务 {params['job_id']}"
    else:
        summary = f"已读取设备 {device_id} 的 agent 状态"

    material, redacted_count = _material_and_count(response)
    result: dict[str, Any] = {
        "device_id": device_id,
        "action": action,
        "summary": summary,
        "material": material,
        "redacted_count": redacted_count,
    }
    if job_id:
        result["job_id"] = job_id

    return Outcome(
        result=result,
        output_bytes=len(result["material"].encode("utf-8")),
        effect_applied=action == "run",
    )
