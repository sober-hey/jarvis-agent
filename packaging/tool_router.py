"""Lazy registry for local tools; route() is the validated/audited entry point.

Root checks constrain file adapters and command cwd, NOT arbitrary subprocess
file I/O or network access. execute is trusted argv execution, not a sandbox.
No directory, database or subprocess is created at router construction time.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import math
import re
import time
import uuid
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, cast

import subprocess_env
import tool_policy


def self_evaluate() -> dict[str, object]:
    """Describe this adapter without loading state or executing work."""
    from datetime import UTC, datetime

    return {
        "module": "tool_router",
        "domain": "validated lazy tool dispatch and private execution audit",
        "current_version": "schema-checked local adapter registry gated by tool_policy "
        "(allow/ask/deny) with explicit completed/denied/awaiting_approval/unknown outcomes",
        "known_limitations": [
            "Root checks constrain file adapters and command cwd, not arbitrary process file I/O or network; this is not an OS sandbox.",
            "The built-in schema validator implements a subset of JSON Schema; dynamic MCP schemas require jsonschema.",
            "Audit persistence is optional and best-effort: a failed MindStore append does not undo an executed effect.",
            "Exporting tool schemas does not install a resident model tool-call loop or a module-level list_tools API.",
            "Calls that need approval return awaiting_approval; notifying Sir of them is not wired here.",
            "device_run/capability_install hand work to a device agent through MCP; no Codex/[CL]/Hermes server exists in this environment, so that path is exercised only against a fake bridge and is unverified on a real device.",
            "A device result is whatever the device agent reports: this router cannot verify that an install happened or that a capability works. The device registry records it as unverified.",
            "device_list/capability_install return a notify suggestion (intent_id/reason/urgency/evidence) shaped like an outreach intent; enqueueing it is not done here.",
        ],
        "improvement_directions": [
            "Route pending approvals to outreach and a web approval panel.",
            "Expose audit persistence degradation and reconcile it without replaying tool effects.",
            "Validate adapter schema drift and add a deliberate resident caller before claiming autonomous tool execution.",
            "Verify device installs with the catalog's own verify steps before trusting a device agent's report.",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
    }


def _json(value: Any) -> bytes:
    def check(item: Any) -> None:
        if type(item) is dict:
            mapping = cast(dict[Any, Any], item)
            if any(type(key) is not str for key in mapping):
                raise ValueError("invalid_json")
            for child in mapping.values():
                check(child)
        elif type(item) is list:
            for child in cast(list[Any], item):
                check(child)
        elif item is not None and type(item) not in (str, int, float, bool):
            raise ValueError("invalid_json")

    check(value)
    return json.dumps(value, ensure_ascii=True, sort_keys=True, allow_nan=False).encode()


def _summary(value: Any) -> dict[str, Any]:
    try:
        body = _json(value)
        return {"sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}
    except Exception:
        return {"sha256": None, "bytes": None}


# Preserved failed/unknown shell output is bounded so one runaway command
# cannot balloon the ledger/audit trail; the model already loses nothing it
# could act on beyond this size.
_MAX_PRESERVED_OUTPUT = 4096


def _truncate(text: Any, limit: int = _MAX_PRESERVED_OUTPUT) -> str:
    # Redact BEFORE truncating: a credential value that straddles the
    # truncation boundary would otherwise leak its first `limit` characters
    # even though the full value never appears in the final text.
    value = text if isinstance(text, str) else str(text)
    value = subprocess_env.redact_text(value, subprocess_env.known_credential_values())
    if len(value) <= limit:
        return value
    return value[:limit] + f"\n[truncated: {len(value)} chars in all, first {limit} kept]"


def _bound_result(value: Any, limit: int = _MAX_PRESERVED_OUTPUT) -> Any:
    """Recursively redact-then-truncate every string inside an arbitrary result.

    Used for adapter results whose shape is not predictable (git partial
    add/checkout errors, MCP isError payloads, pip_install failure output):
    unlike the shell exit_code branch, these are not rebuilt into a small
    fixed set of fields, so every string leaf needs its own bound.
    """
    if isinstance(value, str):
        return _truncate(value, limit)
    if isinstance(value, dict):
        return {key: _bound_result(val, limit) for key, val in cast(dict[Any, Any], value).items()}
    if isinstance(value, list):
        return [_bound_result(item, limit) for item in cast(list[Any], value)]
    return value


# Every result *returned* by route() is bounded, not just the copy that is
# stored: a caller that talks to the router directly (not through task_api's
# 64 KiB receipt check) must not receive a 9 MB stdout. Per string the ceiling
# is the storage bound (_MAX_PRESERVED_OUTPUT); the whole reply is capped just
# under task_api's 65536-byte receipt limit so a bounded result still fits.
# The head and the tail are kept -- the end of a stack trace or a failing
# command's summary is the part worth reading -- and the cut reports both the
# original size and what was dropped.
_MAX_ROUTED_STRING = _MAX_PRESERVED_OUTPUT
_MAX_ROUTED_RESULT = 56000


def _encoded_size(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str).encode())
    except (TypeError, ValueError):
        return 0


def _cut_ends(text: str, limit: int) -> str:
    """Keep the first and last characters of an oversized string, and say so."""
    original_bytes = len(text.encode("utf-8", "surrogatepass"))
    head = max(limit // 2, 1)
    tail = max(limit - head, 1)
    return (
        f"{text[:head]}\n[truncated: {len(text)} chars / {original_bytes} bytes in all; "
        f"kept first {head} and last {tail}]\n{text[-tail:]}"
    )


def _bound_ends(value: Any, limit: int) -> tuple[Any, bool]:
    """Redact-then-trim every string leaf to ``limit`` chars, keeping its ends."""
    if isinstance(value, str):
        text = subprocess_env.redact_text(value, subprocess_env.known_credential_values())
        return (_cut_ends(text, limit), True) if len(text) > limit else (text, False)
    if isinstance(value, dict):
        cut = False
        out: dict[Any, Any] = {}
        for key, item in cast(dict[Any, Any], value).items():
            out[key], changed = _bound_ends(item, limit)
            cut = cut or changed
        return out, cut
    if isinstance(value, list):
        cut = False
        items: list[Any] = []
        for item in cast(list[Any], value):
            bounded, changed = _bound_ends(item, limit)
            items.append(bounded)
            cut = cut or changed
        return items, cut
    return value, False


def _trim_deep(value: Any, keep: int) -> Any:
    """Recursively keep the first and last ``keep`` items of every long list.

    A result that is too large without any single oversized string (thousands
    of short hits) is bounded by dropping items, not by discarding everything.
    """
    if isinstance(value, dict):
        return {key: _trim_deep(item, keep) for key, item in cast(dict[Any, Any], value).items()}
    if isinstance(value, list):
        items = [_trim_deep(item, keep) for item in cast(list[Any], value)]
        if len(items) <= 2 * keep:
            return items
        dropped = len(items) - 2 * keep
        marker = f"[truncated: {dropped} of {len(items)} items omitted]"
        return [*items[:keep], marker, *items[-keep:]]
    return value


def _bound_reply(value: Any) -> tuple[Any, bool, int]:
    """Bound a result for *any* caller of route(): (result, truncated, original bytes).

    Trims every string leaf (redact first, then keep its head and tail); if the
    reply is still too large (many short strings) its lists are trimmed too.
    A shape that fits neither degrades to a status summary rather than an
    unbounded reply.
    """
    original_bytes = _encoded_size(value)
    if original_bytes <= _MAX_ROUTED_RESULT:
        return value, False, original_bytes
    limit = _MAX_ROUTED_STRING
    while limit >= 64:
        bounded, _ = _bound_ends(value, limit)
        if _encoded_size(bounded) <= _MAX_ROUTED_RESULT:
            return bounded, True, original_bytes
        limit //= 4
    for keep in (1000, 200, 50, 10, 1):
        trimmed = _trim_deep(value, keep)
        bounded, _ = _bound_ends(trimmed, 64)
        if _encoded_size(bounded) <= _MAX_ROUTED_RESULT:
            return bounded, True, original_bytes
    return (
        {"truncated": True, "original_bytes": original_bytes, "result_omitted": True},
        True,
        original_bytes,
    )


def _validate(value: Any, schema: dict[str, Any]) -> None:
    kind = schema.get("type")
    good = {
        "object": type(value) is dict,
        "array": type(value) is list,
        "string": type(value) is str,
        "integer": type(value) is int,
        "number": type(value) in (int, float) and math.isfinite(value),
        "boolean": type(value) is bool,
        "null": value is None,
    }
    if kind and not good.get(kind, False):
        raise ValueError("invalid_arguments")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError("invalid_arguments")
    if kind == "object":
        properties = schema.get("properties", {})
        if not set(schema.get("required", [])).issubset(value):
            raise ValueError("invalid_arguments")
        for key, item in value.items():
            if key in properties:
                _validate(item, properties[key])
            elif schema.get("additionalProperties") is False:
                raise ValueError("invalid_arguments")
            elif isinstance(schema.get("additionalProperties"), dict):
                _validate(item, schema["additionalProperties"])
    elif kind == "array":
        if len(value) < schema.get("minItems", 0):
            raise ValueError("invalid_arguments")
        for item in value:
            _validate(item, schema.get("items", {}))
    elif kind == "string":
        if "\0" in value or len(value) < schema.get("minLength", 0):
            raise ValueError("invalid_arguments")
    elif kind in ("integer", "number"):
        if value < schema.get("minimum", -math.inf) or value > schema.get("maximum", math.inf):
            raise ValueError("invalid_arguments")


_TEXT = {"type": "string"}
_PATH = {"type": "string", "minLength": 1}
_BOOL = {"type": "boolean"}
_NONNEG = {"type": "integer", "minimum": 0}
_STRINGS = {"type": "array", "items": _PATH}
_ENV = {"type": "object", "additionalProperties": _TEXT}

# Device-directed tools name the device they run on. The executor recorded by
# the approval gate is therefore taken from the call itself (``device:<id>``)
# rather than from whatever context happened to be active, so a grant or a
# pending approval is bound to that device and cannot be replayed on another.
_DEVICE_EXECUTOR_TOOLS = frozenset(
    {
        "device_run",
        "capability_install",
        "device_query_state",
        "device_read_property",
        "device_set_property",
        "device_run_action",
    }
)
# The four configuration-driven device actions (see ``device_actions``). They
# share the executor binding, the server safety precheck and the classification
# of the tools above, but they additionally record device attribution in the
# tool_call ledger so a refusal can be traced to one device and one stage.
_DEVICE_ACTION_TOOLS = frozenset(
    {
        "device_query_state",
        "device_read_property",
        "device_set_property",
        "device_run_action",
    }
)
_DEVICE_ACTION_KINDS = {
    "device_query_state": "state",
    "device_read_property": "read",
    "device_set_property": "write",
    "device_run_action": "action",
}

_DEVICE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_SERVER_TOOL = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_CATALOG_ID = re.compile(r"[a-z0-9][a-z0-9.-]{0,63}")
# Bounded task text: a device agent receives it as one instruction, not a file.
# The K0 ``device.agent`` chain sends its instruction under ``arguments``, so this
# cap does not apply to it and is deliberately left as it was.
# Applies to the instruction field of the model's own tool call only; the
# device.agent chain passes its instruction in ``arguments``.
_MAX_INSTRUCTION = 8000
# Set only while an approved capability_install is being replayed by the gate,
# so the catalog's own L3 check cannot be bypassed by a caller: the value is
# the approval id, and it is only ever set inside ``_route`` for a call the
# gate admitted.
_DEVICE_APPROVAL: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "jarvis_tool_router_device_approval", default=None
)
# Set only while a device_run admitted on the device's own registration is
# executing, so the result names where its authorization actually came from.
# Unset for every gated call (the historical "approval_gate" wording).
_DEVICE_POLICY_SOURCE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "jarvis_tool_router_device_policy_source", default=None
)


def plan_size(block: dict[str, Any]) -> str:
    """Best-effort size wording for a notify fact; never invents a number."""
    required = block.get("required")
    if isinstance(required, dict):
        value = cast(dict[str, Any], required).get("size_hint")
        if isinstance(value, str) and value.strip():
            return value[:200]
    return "unknown"


class GateConfigError(tool_policy.PolicyError):
    """The gate cannot be configured safely; carries a machine-readable reason."""

    def __init__(self, code: str, detail: dict[str, Any]) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


class ToolRouter:
    """All stateful adapters are initialized only when their tool is invoked.

    registry maps names to name/description/parameters/risk/callable metadata.
    Risk is the highest relevant boundary, not an assertion of authorization.
    Pass an existing MindStore to persist tool_call rows via its append API.
    Every call passes ``tool_policy`` after _precheck and before execution;
    by default its state lives under ``data_root`` (created on first route).
    """

    def __init__(
        self,
        *,
        allowed_roots: list[Path] | None = None,
        data_root: Path | None = None,
        mind_store: Any = None,
        repo_root: Path | None = None,
        policy: tool_policy.ToolPolicy | None = None,
        skills_md_root: Path | None = None,
    ):
        self.allowed_roots = [
            Path(p).expanduser()
            for p in (
                [Path("仓库根/"), Path.home() / ".jarvis/workspace"]
                if allowed_roots is None
                else allowed_roots
            )
        ]
        self.data_root = (
            Path(data_root).expanduser() if data_root is not None else Path.home() / ".jarvis"
        )
        self.repo_root = (
            Path(repo_root)
            if repo_root is not None
            else self.allowed_roots[0]
            if self.allowed_roots
            else Path.cwd()
        )
        self.mind_store = mind_store
        self.policy = policy
        self.skills_md_root = (
            Path(skills_md_root).expanduser()
            if skills_md_root is not None
            else self.data_root / "skills_md"
        )
        # Machine-readable configuration warnings (e.g. the gate's own state
        # sitting inside an allowed root), surfaced in route results.
        self.gate_warnings: list[dict[str, Any]] = []
        self._instances: dict[str, Any] = {}
        self.registry: dict[str, dict[str, Any]] = {}
        self._register_files()
        self._register_adapters()

    def _register_adapters(self) -> None:
        # Explicit schemas mirror the adapters' public APIs; no coercion/default
        # insertion is performed on model-supplied arguments.
        specs: list[tuple[str, str, str, str, dict[str, Any], list[str], str]] = [
            (
                "search",
                "search",
                "search",
                "read",
                {
                    "pattern": _TEXT,
                    "path": _PATH,
                    "file_glob": _TEXT,
                    "context_lines": _NONNEG,
                    "limit": _NONNEG,
                    "output_mode": {"type": "string", "enum": ["content", "files_only", "count"]},
                },
                ["pattern"],
                "search code using ripgrep without following symlinks",
            ),
            (
                "find_files",
                "search",
                "find_files",
                "read",
                {"pattern": _PATH, "path": _PATH, "limit": _NONNEG},
                ["pattern"],
                "find allowed files using ripgrep globs",
            ),
            (
                "count",
                "search",
                "count",
                "read",
                {"pattern": _TEXT, "path": _PATH, "file_glob": _TEXT},
                ["pattern"],
                "count matching lines in allowed files",
            ),
            (
                "git_status",
                "git",
                "status",
                "read",
                {"porcelain": _BOOL},
                [],
                "read my repository status",
            ),
            (
                "git_diff",
                "git",
                "diff",
                "read",
                {"staged": _BOOL, "path": _TEXT},
                [],
                "read a repository diff without external diff helpers",
            ),
            (
                "git_log",
                "git",
                "log",
                "read",
                {"count": _NONNEG, "format": _TEXT},
                [],
                "read recent repository commits",
            ),
            (
                "git_add",
                "git",
                "add",
                "exec",
                {"files": _STRINGS},
                ["files"],
                "stage allowed repository paths; Git filters may execute",
            ),
            (
                "git_commit",
                "git",
                "commit",
                "exec",
                {"message": _PATH, "files": _STRINGS},
                ["message"],
                "commit repository changes; configured hooks and signing may execute",
            ),
            (
                "git_branch",
                "git",
                "branch",
                "write",
                {"name": _TEXT, "create": _BOOL, "delete": _BOOL},
                [],
                "list, create or safely delete repository branches",
            ),
            (
                "git_checkout",
                "git",
                "checkout",
                "exec",
                {"ref": _PATH},
                ["ref"],
                "check out a repository reference; configured hooks may execute",
            ),
            (
                "execute",
                "shell",
                "execute",
                "exec",
                {"command": _PATH, "cwd": _TEXT, "timeout": _NONNEG, "env": _ENV},
                ["command"],
                "run trusted argv commands; allowed roots constrain cwd, not file I/O or network",
            ),
            (
                "execute_sandboxed",
                "shell",
                "execute_sandboxed",
                "exec",
                {"command": _PATH, "allowed_writes": _STRINGS, "timeout": _NONNEG},
                ["command"],
                "run with OS write restrictions (macOS Seatbelt or Linux bubblewrap); reads and network remain allowed",
            ),
            (
                "check_safety",
                "shell",
                "check_safety",
                "read",
                {"command": _TEXT},
                ["command"],
                "check the best-effort destructive-command guard, not authorization",
            ),
            (
                "pip_install",
                "shell",
                "pip_install",
                "exec",
                {"package": _PATH, "venv_python": _TEXT},
                ["package"],
                "install a trusted package into an allowed venv; package code and network may run",
            ),
            (
                "mcp_list_servers",
                "mcp",
                "list_servers",
                "read",
                {},
                [],
                "list configured MCP stdio servers",
            ),
            (
                "mcp_list_tools",
                "mcp",
                "list_tools",
                "read",
                {"name": _PATH},
                ["name"],
                "list tools already discovered on a connected MCP server",
            ),
            (
                "mcp_add_server",
                "mcp",
                "add_server",
                "write",
                {
                    "name": _PATH,
                    "command": _PATH,
                    "args": {"type": "array", "items": _TEXT},
                    "env": _ENV,
                    "transport": {"type": "string", "enum": ["stdio"]},
                },
                ["name", "command"],
                "configure a safety-checked MCP stdio command without launching it",
            ),
            (
                "mcp_remove_server",
                "mcp",
                "remove_server",
                "exec",
                {"name": _PATH},
                ["name"],
                "remove an MCP definition and terminate its process if connected",
            ),
            (
                "mcp_connect",
                "mcp",
                "connect",
                "exec",
                {"name": _PATH},
                ["name"],
                "launch a configured local MCP command; user privileges and network access apply",
            ),
            (
                "mcp_call_tool",
                "mcp",
                "call_tool",
                "exec",
                {"server_name": _PATH, "tool_name": _PATH, "arguments": {"type": "object"}},
                ["server_name", "tool_name", "arguments"],
                "call an MCP tool once; it may execute code, write files or use network",
            ),
            (
                "mcp_disconnect",
                "mcp",
                "disconnect",
                "exec",
                {"name": _PATH},
                ["name"],
                "terminate one managed MCP process group",
            ),
            (
                "mcp_disconnect_all",
                "mcp",
                "disconnect_all",
                "exec",
                {},
                [],
                "terminate all managed MCP process groups",
            ),
            (
                "vision_capture_screen",
                "vision",
                "capture_screen",
                "exec",
                {},
                [],
                "explicitly capture my screen into private vision storage",
            ),
            (
                "vision_capture_region",
                "vision",
                "capture_region",
                "exec",
                {
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                    "w": {"type": "integer", "minimum": 1},
                    "h": {"type": "integer", "minimum": 1},
                },
                ["x", "y", "w", "h"],
                "explicitly capture a screen region into private vision storage",
            ),
            (
                "vision_describe_image",
                "vision",
                "describe_image",
                "network",
                {"image_path": _PATH, "question": _PATH},
                ["image_path"],
                "send an allowed image to the configured product vision model",
            ),
            (
                "vision_add_to_think_context",
                "vision",
                "add_to_think_context",
                "write",
                {"image_path": _PATH, "description": _PATH, "question": _TEXT},
                ["image_path", "description"],
                "archive an allowed image and publish its description as observation",
            ),
            (
                "vision_list_recent_images",
                "vision",
                "list_recent_images",
                "write",
                {"days": {"type": "integer", "minimum": 0, "maximum": 365000}},
                [],
                "list registered recent images; lazy storage initialization may write",
            ),
            (
                "goal_set_goal",
                "goal",
                "set_goal",
                "write",
                {"goal": _PATH, "success_criteria": _STRINGS},
                ["goal"],
                "record an internal goal with caller-defined criteria",
            ),
            (
                "goal_get_status",
                "goal",
                "get_status",
                "write",
                {"goal_id": _PATH},
                ["goal_id"],
                "read goal status; lazy database initialization may write",
            ),
            (
                "goal_update_progress",
                "goal",
                "update_progress",
                "write",
                {"goal_id": _PATH, "progress": {"type": "number", "minimum": 0}, "note": _TEXT},
                ["goal_id", "progress"],
                "record caller-reported goal progress, not verified task success",
            ),
            (
                "goal_list_active_goals",
                "goal",
                "list_active_goals",
                "write",
                {},
                [],
                "list active internal goals; lazy database initialization may write",
            ),
            (
                "goal_complete",
                "goal",
                "complete",
                "write",
                {"goal_id": _PATH, "summary": _TEXT},
                ["goal_id"],
                "manually complete an internal goal and record the summary",
            ),
            (
                "session_save_state",
                "session",
                "save_state",
                "write",
                {
                    "session_id": _PATH,
                    "context": {
                        "type": "object",
                        "properties": {
                            "current_task": _TEXT,
                            "progress": {"type": "number", "minimum": 0, "maximum": 1},
                            "pending_items": {"type": "array", "items": _TEXT},
                            "think_history": {"type": "array", "items": {"type": "object"}},
                        },
                        "required": ["current_task", "progress", "pending_items", "think_history"],
                    },
                },
                ["session_id", "context"],
                "save an internal checkpoint without executing pending work",
            ),
            (
                "session_resume",
                "session",
                "resume",
                "write",
                {"session_id": _PATH},
                ["session_id"],
                "restore checkpoint context without retries; initialization may write",
            ),
            (
                "session_list_sessions",
                "session",
                "list_sessions",
                "write",
                {"limit": _NONNEG},
                [],
                "list saved checkpoints; lazy storage initialization may write",
            ),
            (
                "session_auto_save_checkpoint",
                "session",
                "auto_save_checkpoint",
                "write",
                {},
                [],
                "save the active checkpoint if one was explicitly established",
            ),
        ]

        for name, adapter, method, risk, properties, required, description in specs:
            self._add(
                name,
                "I " + description + ".",
                risk,
                properties,
                required,
                partial(self._call_adapter, adapter, method),
            )
        self._register_devices()

    def _device_registry(self) -> Any:
        """Lazily opened private ledger; reading it creates no process."""
        if "device_registry" not in self._instances:
            from device_registry import DeviceRegistry

            self._instances["device_registry"] = DeviceRegistry(self.data_root)
        return self._instances["device_registry"]

    def _capability_catalog(self) -> Any:
        if "capability_catalog" not in self._instances:
            from capability_catalog import CapabilityCatalog

            self._instances["capability_catalog"] = CapabilityCatalog(self.data_root)
        return self._instances["capability_catalog"]

    def _register_devices(self) -> None:
        """Device-directed tools: the work happens on a device agent, via MCP.

        These tools never build shell commands and never spawn a process of
        their own. ``device_run`` translates a task into one ``call_tool`` on
        the device's configured MCP server; ``capability_install`` first checks
        the catalog's authorization level and refuses anything outside L2.5
        until Sir approves it through the ordinary approval gate.
        """
        self._add(
            "device_list",
            "I list the registered devices, the catalog capabilities recorded on them and "
            "the ledger's last observed status (configuration facts, not liveness).",
            "read",
            {},
            [],
            self._device_list,
        )
        self._add(
            "device_run",
            "I hand one task to a registered device's agent through its configured MCP "
            "server; I do not build shell commands or start processes myself.",
            "exec",
            {
                "device_id": _PATH,
                "server_tool": _TEXT,
                "instruction": _TEXT,
                "arguments": {"type": "object"},
            },
            ["device_id"],
            self._device_run,
        )
        self._add(
            "capability_install",
            "I install a catalog capability on a device through its agent when the catalog "
            "authorizes L2.5; anything else stops and waits for Sir's approval.",
            "exec",
            {"device_id": _PATH, "catalog_id": _PATH},
            ["device_id", "catalog_id"],
            self._capability_install,
        )
        # The four configuration-driven actions. Read-only kinds are "read";
        # write/action are "exec" because they change the device. Which device
        # and which MCP tool are decided by device_actions.json, never by the
        # model: an unconfigured device is answered with a reason, not a guess.
        self._add(
            "device_query_state",
            "I query a configured device's current state through its MCP server. If no "
            "device_actions.json entry exists I say so instead of guessing state.",
            "read",
            {"device_id": _PATH},
            ["device_id"],
            self._device_query_state,
        )
        self._add(
            "device_read_property",
            "I read one named property from a configured device through its MCP server, "
            "e.g. battery level or door lock state.",
            "read",
            {"device_id": _PATH, "property": _PATH},
            ["device_id", "property"],
            self._device_read_property,
        )
        self._add(
            "device_set_property",
            "I write one named property on a configured device through its MCP server "
            "(switch, level, mode). Speaker audio stays behind the presence guard.",
            "exec",
            {"device_id": _PATH, "property": _PATH, "value": {}},
            ["device_id", "property", "value"],
            self._device_set_property,
        )
        self._add(
            "device_run_action",
            "I run one named action on a configured device through its MCP server. Power, "
            "unlock, install and delete actions are refused with a reason, not executed.",
            "exec",
            {"device_id": _PATH, "action": _PATH, "args": _STRINGS},
            ["device_id", "action"],
            self._device_run_action,
        )

    # ------------------------------------------------------------- devices
    @staticmethod
    def _notify(
        intent_id: str,
        reason: str,
        urgency: str,
        evidence: list[str],
        *,
        needs_response: bool,
    ) -> dict[str, Any]:
        """Structured outreach fact; the caller enqueues it, this module does not.

        Field names and bounds match ``outreach.enqueue_intent`` exactly;
        ``outreach_fields`` is ready to pass as its ``intent`` argument.
        """
        clean_reason = " ".join(reason.split())[:500] or "device_action"
        items = [item[:500] for item in evidence if item][:8] or ["device_action"]
        return {
            "intent_id": intent_id[:200],
            "reason": clean_reason,
            "urgency": urgency,
            "needs_response": needs_response,
            "evidence": items,
            "outreach_fields": {
                "id": intent_id[:200],
                "reason": clean_reason,
                "urgency": urgency,
                "needs_response": needs_response,
                "evidence": items,
            },
        }

    def _device_list(self) -> dict[str, Any]:
        devices = self._device_registry().list()
        catalog = self._capability_catalog().list()
        return {
            "devices": devices,
            "count": len(devices),
            "catalog": [
                {
                    "id": entry["id"],
                    "authorization": entry["authorization"],
                    "platforms": list(entry["platforms"]),
                    "license_control": entry["license"]["control"],
                    "size_hint": entry["size_hint"],
                    "costs_money": entry["costs_money"],
                }
                for entry in catalog
            ],
            "status_source": "ledger",
            "status_proves_reachable": False,
            "catalog_overrides": self._capability_catalog().overrides,
        }

    # ---------------------------------------- configuration-driven device actions

    # NOTE: ``_route`` dispatches every registered callable as
    # ``entry["callable"](**args)``.  These four therefore take the schema's
    # keyword form and pass an args dict down to ``_device_action``; a single
    # positional ``args`` parameter (the round-2 shape) raised TypeError under
    # ``**args`` and the call was misreported as an unknown outcome.
    def _device_query_state(self, *, device_id: str, **_: Any) -> dict[str, Any]:
        return self._device_action("state", {"device_id": device_id})

    def _device_read_property(
        self, *, device_id: str, property: str, **_: Any
    ) -> dict[str, Any]:
        return self._device_action(
            "read", {"device_id": device_id, "property": property}
        )

    def _device_set_property(
        self, *, device_id: str, property: str, value: Any, **_: Any
    ) -> dict[str, Any]:
        return self._device_action(
            "write", {"device_id": device_id, "property": property, "value": value}
        )

    def _device_run_action(
        self, *, device_id: str, action: str, args: list[str] | None = None, **_: Any
    ) -> dict[str, Any]:
        return self._device_action(
            "action", {"device_id": device_id, "action": action, "args": args}
        )

    def _device_action(self, kind: str, args: dict[str, Any]) -> dict[str, Any]:
        """One configured device action: config gate -> guards -> MCP call.

        Every early return is a structured refusal carrying a reason code, so
        the model can always tell "not wired" from "refused by a guard" from
        "the call failed". Nothing here fabricates a success: without a real
        ``device_call_completed`` the status stays a refusal or a failure.
        """
        import device_actions

        device_id = args.get("device_id")

        def refuse(status: str, detail: str, **extra: Any) -> dict[str, Any]:
            return {
                "status": status,
                "executed": False,
                "stage": "pre_bridge",
                "reason": status,
                "reason_stage": device_actions.REASONS.get(status, "call"),
                "kind": kind,
                "detail": detail,
                **extra,
            }

        config = device_actions.load_config(self.data_root)
        if not config["enabled"]:
            return refuse(
                "device_actions_disabled",
                "device actions are off ("
                + ",".join(config["errors"])
                + "); nothing was contacted",
                device_id=device_id if type(device_id) is str else None,
                config_path=config["path"],
                config_flag=device_actions.FLAG_ENV,
            )
        bad = device_actions.validate_arguments(kind, args)
        if bad is not None:
            return refuse(
                bad,
                "arguments rejected before anything was contacted",
                device_id=device_id if type(device_id) is str else None,
            )
        if type(device_id) is not str or not _DEVICE_ID.fullmatch(device_id):
            return refuse(
                "device_invalid",
                "device_id is missing or malformed; nothing was contacted",
                device_id=None,
            )
        entry = device_actions.device_entry(config, device_id)
        if entry is None:
            return refuse(
                "device_action_not_configured",
                "device_id is not listed in "
                + device_actions.CONFIG_NAME
                + "; nothing was contacted",
                device_id=device_id,
                config_path=config["path"],
            )
        if device_actions.is_dangerous(kind, args.get("action")):
            return refuse(
                "device_action_dangerous_unavailable",
                "power/security/software actions are not dispatched by this surface: "
                "the K1 outbox has no verified device executor, so asking for approval "
                "would queue a request nothing can run",
                device_id=device_id,
                action=args.get("action"),
            )
        if kind == "write":
            # A property write is a second door to the same effects: power=off
            # shuts the device down just as the power_off action would.
            dangerous_write = device_actions.write_is_dangerous(
                args.get("property"), args.get("value")
            )
            if dangerous_write is not None:
                return refuse(
                    "device_action_dangerous_unavailable",
                    "writing this property would do what a dangerous action does "
                    f"(matched {dangerous_write}); this surface never dispatches "
                    "power/security/software writes and nothing was contacted",
                    device_id=device_id,
                    property=args.get("property"),
                    matched=dangerous_write,
                )
        if not device_actions.speaker_write_allowed(entry, kind, presence=None):
            return refuse(
                "device_speaker_guard_required",
                "speaker audio write/action needs the presence+volume guard and an "
                "explicit speaker_guard_opt_in in the device entry; the guard is "
                "never loosened here",
                device_id=device_id,
            )
        tool_name = device_actions.resolve_tool(entry, kind)
        if not tool_name:
            return refuse(
                "device_tool_not_configured",
                "no MCP tool name is configured for this action kind",
                device_id=device_id,
            )
        result = self._run_on_device(
            device_id,
            server_tool=tool_name,
            instruction=None,
            arguments=device_actions.build_payload(kind, args),
            purpose="device_" + kind,
            notify_intent="device_action:" + device_id + ":" + kind,
        )
        out = (
            dict(result)
            if isinstance(result, dict)
            else {
                # A non-object answer means our own device layer broke, so we
                # cannot claim the call did not happen either: say unknown.
                # ``executed`` follows the module invariant -- only
                # ``device_call_completed`` may be True.
                "status": "device_outcome_unknown",
                "executed": False,
                "detail": "adapter returned a non-object result; the device may or "
                "may not have acted, so this is not a success",
            }
        )
        out["kind"] = kind
        out["parameters"] = device_actions.parameter_summary(kind, args)
        out.setdefault("reason", out.get("status"))
        out["reason_stage"] = device_actions.REASONS.get(str(out.get("status")), "call")
        return out

    def _resolve_device(self, device_id: Any) -> dict[str, Any]:
        """Look up one device or return a machine-readable refusal (never raises)."""
        if type(device_id) is not str or not _DEVICE_ID.fullmatch(device_id):
            return {"status": "device_invalid", "executed": False, "device_id": None}
        try:
            device = self._device_registry().get(device_id)
        except Exception:
            return {"status": "device_ledger_unavailable", "executed": False, "device_id": device_id}
        if device is None:
            return {"status": "device_not_found", "executed": False, "device_id": device_id}
        return {"status": "ok", "executed": False, "device_id": device_id, "device": device}

    def _run_on_device(
        self,
        device_id: str,
        *,
        server_tool: str | None,
        instruction: str | None,
        arguments: dict[str, Any] | None,
        purpose: str,
        notify_intent: str,
    ) -> dict[str, Any]:
        """One ``call_tool`` on the device's MCP server; no argv, no local process.

        Every refusal is returned as a structured status; the caller (JARVIS)
        decides whether to tell Sir, and the ``notify`` block carries the facts
        an outreach intent needs.
        """
        resolved = self._resolve_device(device_id)
        if resolved["status"] != "ok":
            return {
                **resolved,
                "purpose": purpose,
                "notify": self._notify(
                    notify_intent,
                    f"device action refused: {purpose} device={device_id or '?'} "
                    f"reason={resolved['status']}",
                    "normal",
                    [f"status={resolved['status']}", f"device_id={device_id}"],
                    needs_response=True,
                ),
            }
        device = cast(dict[str, Any], resolved["device"])
        server = device["mcp_server"]
        if not server:
            return {
                "status": "device_not_configured",
                "executed": False,
                "device_id": device_id,
                "purpose": purpose,
                "detail": "device record has no mcp_server; nothing was contacted",
                "notify": self._notify(
                    notify_intent,
                    f"device action not possible: {purpose} device={device_id} "
                    "reason=device_not_configured",
                    "normal",
                    [f"device_id={device_id}", "mcp_server=None"],
                    needs_response=True,
                ),
            }
        tool_name = server_tool or device["default_tool"]
        if not tool_name:
            return {
                "status": "device_tool_not_configured",
                "executed": False,
                "device_id": device_id,
                "mcp_server": server,
                "purpose": purpose,
                "detail": "no server_tool given and the device has no default_tool",
            }
        if not _SERVER_TOOL.fullmatch(str(tool_name)):
            return {
                "status": "device_tool_invalid",
                "executed": False,
                "device_id": device_id,
                "mcp_server": server,
            }
        if arguments is not None:
            payload: dict[str, Any] = dict(arguments)
        elif instruction is not None:
            payload = {str(device["instruction_field"]): instruction}
        else:
            return {
                "status": "device_task_missing",
                "executed": False,
                "device_id": device_id,
            }
        # The MCP bridge starts the configured command only here, and only
        # after the approval gate admitted this call.
        bridge = self._adapter("mcp")
        try:
            configured = {item.get("name") for item in bridge.list_servers()}
        except Exception:
            configured = set()
        if server not in configured:
            return {
                "status": "device_not_configured",
                "executed": False,
                "device_id": device_id,
                "mcp_server": server,
                "purpose": purpose,
                "detail": "mcp_server is not defined in mcp_servers.json; nothing was launched",
            }
        connected = bridge.connect(server)
        if not connected.get("connected"):
            self._record_status(device_id, "unreachable")
            return {
                "status": "device_unreachable",
                "executed": False,
                "device_id": device_id,
                "mcp_server": server,
                "purpose": purpose,
                "error": str(connected.get("error") or "connect_failed"),
            }
        self._record_status(device_id, "configured")
        outcome = bridge.call_tool(server, str(tool_name), payload)
        if not isinstance(outcome, dict):
            # The bridge broke its own contract after the call may already have
            # been sent: report the uncertainty instead of inventing a verdict.
            return {
                "status": "device_outcome_unknown",
                "executed": False,
                "device_id": device_id,
                "mcp_server": server,
                "server_tool": tool_name,
                "purpose": purpose,
                "detail": "the MCP bridge returned a non-object result; the device "
                "may or may not have acted",
            }
        result: dict[str, Any] = {
            "status": "device_call_failed",
            # Invariant: ``executed`` is True only for ``device_call_completed``.
            "executed": False,
            "device_id": device_id,
            "mcp_server": server,
            "server_tool": tool_name,
            "purpose": purpose,
            "result": outcome.get("result"),
        }
        if outcome.get("status") == "unknown":
            # The bridge closes a broken connection and never retries a call
            # that may already have acted; say so rather than guessing.
            result["status"] = "device_outcome_unknown"
            result["error"] = str(outcome.get("error") or "")
        elif outcome.get("error"):
            result["error"] = str(outcome.get("error"))
        else:
            result["status"] = "device_call_completed"
            result["executed"] = True
        return result

    def _record_status(self, device_id: str, status: str) -> None:
        """Best-effort ledger update; the call already happened or failed."""
        try:
            self._device_registry().mark_status(device_id, status)
        except Exception:
            pass

    def _device_run(
        self,
        device_id: str,
        server_tool: str | None = None,
        instruction: str | None = None,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        result = self._run_on_device(
            device_id,
            server_tool=server_tool,
            instruction=instruction,
            arguments=arguments,
            purpose="device_run",
            notify_intent="device-run-refused:" + str(device_id),
        )
        result["executor"] = "device:" + str(device_id)
        result["policy_source"] = _DEVICE_POLICY_SOURCE.get() or "approval_gate"
        return result

    def _catalog_approval_block(
        self, catalog_id: str, device_id: str, classification: str
    ) -> dict[str, Any]:
        """Facts for an L3 / unknown capability: nothing is installed."""
        try:
            plan = self._capability_catalog().install_plan(catalog_id, device_id)
        except Exception:
            plan = {
                "catalog_id": catalog_id,
                "device_id": device_id,
                "authorization": classification,
                "requires_owner_approval": True,
                "approval_reasons": ["catalog:" + classification],
                "license": {"name": "unknown", "control": "⚠️", "notes": ""},
                "costs_money": False,
                "size_hint": "unknown",
                "platforms": [],
            }
        reasons = list(plan.get("approval_reasons") or ["catalog:" + classification])
        return {
            "status": "awaiting_owner_approval",
            "executed": False,
            "install_performed": False,
            "device_id": device_id,
            "catalog_id": catalog_id,
            "authorization": classification,
            "approval_reasons": reasons,
            "required": {
                "authorization": "L3",
                "license": plan.get("license"),
                "size_hint": plan.get("size_hint"),
                "costs_money": bool(plan.get("costs_money")),
                "platforms": plan.get("platforms") or [],
                "disk": plan.get("disk"),
                "memory": plan.get("memory"),
            },
            "plan": plan,
        }

    def _capability_install(self, device_id: str, catalog_id: str) -> dict[str, Any]:
        classification = self._capability_catalog().classify(catalog_id)
        approved = _DEVICE_APPROVAL.get()
        if classification != "L2.5" and approved is None:
            # Nothing is installed and no device is contacted. The fact is
            # returned structurally; the approval gate already owns the
            # pending record when the gate itself asked (the default policy
            # never reaches this branch at all).
            block = self._catalog_approval_block(catalog_id, device_id, classification)
            block["approval_id"] = None
            block["policy_source"] = "approval_gate"
            block["next_step"] = "owner_approves_then_calls_again"
            block["notify"] = self._notify(
                "capability-approval:" + str(catalog_id),
                f"capability needs owner approval: catalog={catalog_id} "
                f"device={device_id} authorization={classification} "
                f"reasons={','.join(block['approval_reasons'])}",
                "normal",
                [
                    f"catalog_id={catalog_id}",
                    f"device_id={device_id}",
                    f"authorization={classification}",
                    f"size_hint={plan_size(block)}",
                    f"costs_money={block['required']['costs_money']}",
                    "executed=False",
                ],
                needs_response=True,
            )
            return block
        resolved = self._resolve_device(device_id)
        if resolved["status"] != "ok":
            return {
                **resolved,
                "catalog_id": catalog_id,
                "install_performed": False,
                "executor": "device:" + str(device_id),
            }
        device = cast(dict[str, Any], resolved["device"])
        plan = self._capability_catalog().install_plan(catalog_id, device_id)
        if device["platform"] not in plan["platforms"]:
            return {
                "status": "device_platform_mismatch",
                "executed": False,
                "install_performed": False,
                "device_id": device_id,
                "catalog_id": catalog_id,
                "device_platform": device["platform"],
                "platforms": plan["platforms"],
                "authorization": classification,
            }
        run = self._run_on_device(
            device_id,
            server_tool=None,
            instruction=plan["instruction"],
            arguments=None,
            purpose="capability_install:" + str(catalog_id),
            notify_intent="capability-install-failed:" + str(catalog_id),
        )
        result = {
            **run,
            "catalog_id": catalog_id,
            "authorization": classification,
            "approval_id": approved,
            "install_performed": bool(run.get("executed")) and bool(plan["instruction"]),
            "plan": plan,
            "executor": "device:" + str(device_id),
        }
        if run.get("status") == "device_call_completed":
            # The device agent reports success; this is recorded as an
            # unverified install (verified_at stays empty) so nobody mistakes
            # a report for a verified capability.
            try:
                self._device_registry().mark_installed(
                    device_id, catalog_id, version=None, path=None, verified=False
                )
                result["ledger"] = {"recorded": True, "verified": False}
            except Exception:
                result["ledger"] = {"recorded": False, "verified": False}
            result["verify_required"] = {
                "commands": plan["verify"]["commands"],
                "expect": plan["verify"]["expect"],
                "then": "device_list shows the entry with verified_at=null until verified",
            }
        elif "notify" not in result:
            result["notify"] = self._notify(
                "capability-install-failed:" + str(catalog_id),
                f"capability install did not complete: catalog={catalog_id} "
                f"device={device_id} status={run.get('status')}",
                "normal",
                [f"status={run.get('status')}", f"catalog_id={catalog_id}", f"device_id={device_id}"],
                needs_response=True,
            )
        return result

    def close(self) -> None:
        """Release what this router opened: the MCP adapter's live servers.

        Safe on a router that never built one, and idempotent. Only the owner of
        a router calls this: a shared router closed by one job would strand the
        next one.
        """

        bridge = self._instances.pop("mcp", None)
        if bridge is None:
            return
        closer = getattr(bridge, "disconnect_all", None)
        if callable(closer):
            closer()

    def _adapter(self, name: str) -> Any:
        if name not in self._instances:
            if name == "search":
                from code_search import CodeSearch

                instance = CodeSearch()
            elif name == "git":
                from git_ops import GitOps

                instance = GitOps(str(self._path(str(self.repo_root))))
            elif name == "shell":
                from shell_executor import ShellExecutor

                instance = ShellExecutor(
                    [self._path(str(p)) for p in self.allowed_roots if p.is_dir()]
                )
            elif name == "mcp":
                from mcp_bridge import MCPBridge

                instance = MCPBridge(self.data_root / "mcp_servers.json")
            elif name == "vision":
                from vision_input import VisionInput

                instance = VisionInput(self.data_root)
            else:
                from inner_loop import MindStore

                if self.mind_store is None:
                    self.mind_store = MindStore(self.data_root)
                if name == "goal":
                    from goal_tracker import GoalTracker

                    instance = GoalTracker(self.data_root, self.mind_store)
                elif name == "session":
                    from session_resume import SessionResume

                    instance = SessionResume(self.data_root, self.mind_store)
                else:
                    raise ValueError("unknown_adapter")
            self._instances[name] = instance
        return self._instances[name]

    def _call_adapter(self, adapter: str, method: str, **args: Any) -> Any:
        values = dict(args)
        if adapter == "search":
            values["path"] = str(self._path(values.get("path", ".")))
        elif adapter == "shell" and method == "execute":
            values["cwd"] = str(self._path(values.get("cwd") or str(self.repo_root)))
        elif adapter == "shell" and method == "execute_sandboxed":
            values["allowed_writes"] = [
                str(self._path(p)) for p in values.get("allowed_writes", [])
            ]
        elif adapter == "vision" and "image_path" in values:
            values["image_path"] = str(self._path(values["image_path"]))
        return getattr(self._adapter(adapter), method)(**values)

    def _add(
        self,
        name: str,
        description: str,
        risk: str,
        properties: dict[str, Any],
        required: list[str],
        function: Callable[..., Any],
    ) -> None:
        self.registry[name] = {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": deepcopy(properties),
                "required": required,
                "additionalProperties": False,
            },
            "risk": risk,
            "callable": function,
        }

    def _files(self) -> Any:
        if "files" not in self._instances:
            from file_ops import FileOps

            # Missing default roots are not implicitly created or authorized.
            self._instances["files"] = FileOps([p for p in self.allowed_roots if p.is_dir()])
        return self._instances["files"]

    def _path(self, raw: str) -> Path:
        target = self._files()._path(raw)
        for component in (target, *target.parents):
            if component.is_symlink():
                raise PermissionError("path_denied")
        return target

    def _file(self, method: str, **args: Any) -> Any:
        return getattr(self._files(), method)(**args)

    def _register_files(self) -> None:
        definitions: list[tuple[str, str, str, dict[str, Any], list[str]]] = [
            (
                "read_file",
                "I read UTF-8 files inside my allowed roots.",
                "read",
                {
                    "path": _PATH,
                    "start_line": {"type": "integer", "minimum": 1},
                    "end_line": _NONNEG,
                },
                ["path"],
            ),
            (
                "write_file",
                "I atomically write UTF-8 files inside my allowed roots.",
                "write",
                {"path": _PATH, "content": _TEXT},
                ["path", "content"],
            ),
            (
                "edit_file",
                "I replace matching text in an allowed file.",
                "write",
                {"path": _PATH, "old_string": _PATH, "new_string": _TEXT, "replace_all": _BOOL},
                ["path", "old_string", "new_string"],
            ),
            (
                "delete_file",
                "I delete an allowed regular file.",
                "write",
                {"path": _PATH},
                ["path"],
            ),
            (
                "list_dir",
                "I list allowed directories without following symlinks.",
                "read",
                {"path": _PATH, "pattern": _PATH},
                ["path"],
            ),
            (
                "apply_patch",
                "I apply a V4A file patch inside my allowed roots.",
                "write",
                {"patch_text": _PATH},
                ["patch_text"],
            ),
        ]
        for name, description, risk, properties, required in definitions:
            self._add(
                name,
                description,
                risk,
                properties,
                required,
                partial(self._file, name),
            )

        # SKILL.md instruction skills (read-only, no execution)
        self._add(
            "skill_list",
            "I list all approved SKILL.md instruction skills (name, description, has_references, has_scripts). The full body is not returned; use skill_read for that.",
            "read",
            {},
            [],
            self._skill_list,
        )
        self._add(
            "skill_read",
            "I read the Markdown body or a reference/script/asset file of an approved SKILL.md skill. Returns the text with NOTE_FOR_MODEL, capped at 64 KiB. Returns structured errors for unapproved/not found skills.",
            "read",
            {"name": _PATH, "path": _TEXT},
            ["name"],
            self._skill_read,
        )

    def _skill_list(self) -> dict[str, Any]:
        """List all approved SKILL.md skills with metadata (no body)."""
        from skill_markdown import MarkdownSkillRegistry

        registry = MarkdownSkillRegistry(self.skills_md_root)
        skills = []
        for record in registry.list_skills():
            if record.status == "active":
                active_dir = registry._skill_dir(record.name, "active")
                has_refs = (active_dir / "references").is_dir()
                has_scripts = (active_dir / "scripts").is_dir()
                has_assets = (active_dir / "assets").is_dir()
                skills.append(
                    {
                        "name": record.name,
                        "description": record.description,
                        "has_references": has_refs,
                        "has_scripts": has_scripts,
                        "has_assets": has_assets,
                    }
                )
        return {"skills": skills, "count": len(skills)}

    def _skill_read(self, name: str, path: str = "") -> dict[str, Any]:
        """Read an approved SKILL.md skill's body or a reference file."""
        from skill_markdown import MarkdownSkillRegistry

        registry = MarkdownSkillRegistry(self.skills_md_root)
        # First check if skill exists and is approved
        active_dir = registry._skill_dir(name, "active")
        if not active_dir.is_dir():
            # Check if it exists but is pending
            pending_dir = registry._skill_dir(name, "pending")
            if pending_dir.is_dir():
                return {
                    "status": "skill_not_approved",
                    "error": f"SKILL.md skill {name!r} is pending approval; run 'approve' first",
                    "name": name,
                }
            return {
                "status": "skill_not_found",
                "error": f"No SKILL.md skill named {name!r}",
                "name": name,
            }
        try:
            if path.strip():
                # Read a reference/script/asset file
                content = registry.read_reference(name, path)
            else:
                # Read the main body
                content = registry.get_skill_body(name)
            return {"status": "ok", "name": name, "path": path or "SKILL.md", "content": content}
        except KeyError as exc:
            return {"status": "skill_not_found", "error": str(exc), "name": name}
        except ValueError as exc:
            return {"status": "skill_not_approved", "error": str(exc), "name": name, "path": path}

    def _safe_command(self, command: str) -> None:
        if not self._adapter("shell").check_safety(command).get("safe"):
            raise PermissionError("unsafe_command")

    def _precheck(self, name: str, args: dict[str, Any]) -> None:
        if name in {"read_file", "write_file", "edit_file", "delete_file", "list_dir"}:
            self._path(args["path"])
        if name in {"search", "find_files", "count"}:
            self._path(args.get("path", "."))
        if name.startswith("git_"):
            import os

            if any(
                key.startswith("GIT_") and key not in {"GIT_TERMINAL_PROMPT", "GIT_PAGER"}
                for key in os.environ
            ):
                raise PermissionError("git_environment_denied")
            repository = self._path(str(self.repo_root))
            if not repository.is_dir():
                raise ValueError("invalid_repository")
            # Never let git discover an ancestor repository or follow an
            # external worktree gitdir. Those could mutate outside the roots.
            dotgit = self._path(str(repository / ".git"))
            if not dotgit.is_dir():
                raise PermissionError("repository_boundary_denied")
            if name in {"git_add", "git_commit", "git_checkout", "git_branch"}:
                # Git's metadata writes are path based, not FileOps dir-fd
                # operations. Refuse redirected/shared metadata rather than
                # claiming the root allowlist is a kernel sandbox.
                for current, directories, files in os.walk(dotgit, followlinks=False):
                    if any((Path(current) / child).is_symlink() for child in directories + files):
                        raise PermissionError("git_metadata_denied")
                if (dotgit / "commondir").exists():
                    raise PermissionError("git_metadata_denied")
                config = (
                    self._adapter("git")
                    ._run("config", "--local", "--null", "--no-includes", "--list")
                    .stdout
                )
                for record in config.split("\0"):
                    key, _, value = record.partition("\n")
                    if key.lower().startswith(("include.", "includeif.")) or key.lower() in {
                        "core.worktree",
                        "extensions.worktreeconfig",
                    }:
                        raise PermissionError("git_configuration_denied")
            for raw in args.get("files", []) + ([args["path"]] if args.get("path") else []):
                value = Path(raw).expanduser()
                target = self._path(str(value if value.is_absolute() else repository / value))
                if not target.is_relative_to(repository):
                    raise PermissionError("repository_boundary_denied")
            if args.get("create") and args.get("delete"):
                raise ValueError("invalid_arguments")
            if name == "git_commit" and (not args["message"].strip() or args.get("files") == []):
                raise ValueError("invalid_arguments")
        if name in {"execute", "execute_sandboxed"}:
            self._safe_command(args["command"])
            directory = (
                self._path(args.get("cwd") or str(self.repo_root))
                if name == "execute"
                else self._path(str(Path.cwd()))
            )
            if not directory.is_dir():
                raise ValueError("invalid_cwd")
            for raw in args.get("allowed_writes", []):
                self._path(raw)
            for key in args.get("env", {}):
                if not key or "=" in key:
                    raise ValueError("invalid_arguments")
        if name == "pip_install":
            import sys

            python = Path(args.get("venv_python") or sys.executable).expanduser()
            if not python.is_absolute():
                python = self._path(str(self.repo_root)) / python
            self._path(str(python.parent))
            self._path(str(Path.cwd()))
            if (
                not args["package"].strip()
                or args["package"].startswith("-")
                or any(c in args["package"] for c in "\r\n")
            ):
                raise ValueError("invalid_arguments")
            import shlex

            self._safe_command(
                shlex.join([str(python), "-I", "-m", "pip", "install", "--", args["package"]])
            )
        if name.startswith(("mcp_", "goal_", "session_", "vision_")):
            # A constructor-owned product root is a separate storage grant.
            # It is not a grant to arbitrary filesystem tool arguments.
            import product_home

            product_home.safe_absolute(self.data_root)
            if name.startswith(("goal_", "session_", "vision_")):
                product_home.validate_root(self.data_root)
            for child in ("mind.db", "goals.db", "sessions", "vision", "mcp_servers.json"):
                product_home.safe_absolute(self.data_root / child)
        if name in {"device_list", "device_run", "capability_install"}:
            # The ledger and catalog are private files under the same product
            # root as the approval gate: no symlink, no traversal.
            import product_home

            product_home.safe_absolute(self.data_root)
            for child in ("devices.json", "capability_catalog.json", ".devices.lock"):
                product_home.safe_absolute(self.data_root / child)
        if name in {"skill_list", "skill_read"}:
            # These tools read from the skill_markdown registry; no filesystem precheck needed.
            pass
        if name in _DEVICE_EXECUTOR_TOOLS:
            device_id = args.get("device_id")
            if type(device_id) is not str or not _DEVICE_ID.fullmatch(device_id):
                raise ValueError("invalid_arguments")
            if name == "device_run":
                server_tool = args.get("server_tool")
                if server_tool is not None and (
                    type(server_tool) is not str or not _SERVER_TOOL.fullmatch(server_tool)
                ):
                    raise ValueError("invalid_arguments")
                instruction = args.get("instruction")
                arguments = args.get("arguments")
                if (instruction is None) == (arguments is None):
                    # Exactly one task form: free text for the device agent, or
                    # a structured argument object. Never both, never neither.
                    raise ValueError("invalid_arguments")
                if instruction is not None and (
                    type(instruction) is not str
                    or not instruction.strip()
                    or len(instruction) > _MAX_INSTRUCTION
                    or "\0" in instruction
                ):
                    raise ValueError("invalid_arguments")
                if arguments is not None and type(arguments) is not dict:
                    raise ValueError("invalid_arguments")
            if name == "capability_install":
                catalog_id = args.get("catalog_id")
                if type(catalog_id) is not str or not _CATALOG_ID.fullmatch(catalog_id):
                    raise ValueError("invalid_arguments")
            # Same check mcp_connect applies: a device's server command must
            # pass the safety guard before anything can launch it. A device
            # with no configured server is not an error here -- the adapter
            # reports device_not_configured without contacting anything.
            try:
                device = self._device_registry().get(str(device_id))
            except Exception:
                device = None
            server = None if device is None else device.get("mcp_server")
            if server:
                import shlex

                try:
                    config = self._adapter("mcp")._load_config()["servers"].get(server)
                except Exception:
                    config = None
                if isinstance(config, dict):
                    definition = cast(dict[str, Any], config)
                    self._safe_command(
                        shlex.join([str(definition.get("command", "")), *definition.get("args", [])])
                    )
        if name in {"mcp_add_server", "mcp_connect", "mcp_call_tool"}:
            import shlex

            config: Any
            if name == "mcp_add_server":
                config = args
            else:
                config = (
                    self._adapter("mcp")
                    ._load_config()["servers"]
                    .get(args.get("server_name", args.get("name")))
                )
                if not isinstance(config, dict):
                    raise PermissionError("mcp_command_unverifiable")
                config = cast(dict[str, Any], config)
                if not config.get("command"):
                    raise PermissionError("mcp_command_unverifiable")
            self._safe_command(shlex.join([config["command"], *config.get("args", [])]))
            if name == "mcp_call_tool":
                catalog = self._adapter("mcp").list_tools(args["server_name"])
                tool = next((item for item in catalog if item["name"] == args["tool_name"]), None)
                if tool is None:
                    raise PermissionError("mcp_tool_unverifiable")
                # Dynamic external schemas require a complete validator. If it
                # is unavailable, do not silently weaken validation.
                try:
                    import jsonschema
                except ImportError:
                    raise PermissionError("mcp_schema_unverifiable") from None
                jsonschema.validate(args["arguments"], tool["inputSchema"])
        if name.startswith("vision_") and "image_path" in args:
            self._path(args["image_path"])
        if name.startswith("session_") and "session_id" in args:
            from session_resume import _session_id  # pyright: ignore[reportPrivateUsage]

            _session_id(args["session_id"])
        if (
            name == "read_file"
            and args.get("end_line", 0)
            and args["end_line"] < args.get("start_line", 1)
        ):
            raise ValueError("invalid_arguments")
        if name == "apply_patch":
            for operation in self._files()._parse_patch(args["patch_text"]):
                self._path(operation.path)
                if operation.move is not None:
                    self._path(operation.move)

    def validate_arguments(self, tool_name: str, args: Any) -> None:
        """Validate shape without admitting an execution or writing an audit."""
        if tool_name not in self.registry or len(_json(args)) > 4 * 1024 * 1024:
            raise ValueError("invalid_arguments")
        _validate(args, self.registry[tool_name]["parameters"])

    def to_openai_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    key: deepcopy(item[key]) for key in ("name", "description", "parameters")
                },
            }
            for item in self.registry.values()
        ]

    # ------------------------------------------------------------ approval gate
    def _policy_instance(self) -> tool_policy.ToolPolicy:
        """The gate's durable state must not be writable through file tools."""
        if self.policy is None:
            self.policy = tool_policy.ToolPolicy.for_data_root(self.data_root)
        guarded = [self.policy.state_dir]
        if self.policy.config_path is not None:
            guarded.append(self.policy.config_path)
        for root in self.allowed_roots:
            for path in guarded:
                if path == root or root in path.parents:
                    # Fail closed, and say why in a machine-readable way: the
                    # caller must be able to tell this apart from a real deny.
                    code = "policy_state_inside_allowed_root"
                    detail = {"allowed_root": str(root), "state_path": str(path)}
                    self._record_gate_warning(code, detail)
                    raise GateConfigError(code, detail)
        return self.policy

    def _record_gate_warning(self, code: str, detail: dict[str, Any]) -> None:
        """Best-effort machine-readable warning for a misconfigured gate."""
        self.gate_warnings.append({"code": code, **detail})
        if self.policy is not None:
            try:
                self.policy.audit.record("gate_warning", code=code, **detail)
            except Exception:
                pass

    def _policy_context(self) -> dict[str, Any]:
        return {
            "allowed_roots": [str(p) for p in self.allowed_roots],
            "repo_root": str(self.repo_root),
        }

    def route(self, tool_name: str, args: Any) -> dict[str, Any]:
        """Validate, precheck, ask tool_policy, then (only if allowed) execute once.

        The conversation and executor come from ``tool_policy.conversation`` /
        ``tool_policy.executing_as``. ``ask`` returns ``awaiting_approval`` without
        executing; ``deny`` is ``denied`` with ``rejected_by == "policy"``.
        """
        self.gate_warnings = []
        return self._route(tool_name, args, approved=None)

    def approve(
        self, approval_id: str, scope: str = "once", *, decided_by: str = "operator", expected_binding_sha256: str | None = None
    ) -> dict[str, Any]:
        """Approve a pending call and execute it exactly once; replays never re-run it.

        ``claim`` re-evaluates the call against the current policy first, so a
        policy that was tightened after the approval was queued invalidates it.
        """
        self.gate_warnings = []
        policy = self._policy_instance()
        claim = policy.claim(approval_id, scope, decided_by=decided_by, expected_binding_sha256=expected_binding_sha256)
        record = claim.record
        if claim.kind == "execute" and record is not None:
            answer = self._route(record["tool"], deepcopy(record["args"]), approved=record)
            answer["approval_id"] = approval_id
            answer["scope"] = claim.scope
            return answer
        if claim.kind == "replay" and record is not None:
            stored = deepcopy(cast(dict[str, Any], record["outcome"]))
            stored.update(approval_id=approval_id, replayed=True)
            return stored
        if claim.kind == "unknown":
            # Admitted earlier without a durable outcome: never execute again.
            return {
                "ok": False,
                "status": "unknown",
                "error": "execution_outcome_unknown",
                "result": None,
                "approval_id": approval_id,
            }
        if claim.kind == "policy_changed":
            reasons = list(
                cast(dict[str, Any], (record or {}).get("decision") or {}).get("reasons") or []
            )
            return {
                "ok": False,
                "status": "denied",
                "error": "approval_policy_changed",
                "result": {"rejected_by": "policy", "reason": "policy_changed"},
                "policy": {"decision": "deny", "reasons": reasons or ["policy_changed"]},
                "approval_id": approval_id,
            }
        return {
            "ok": False,
            "status": "denied",
            "error": "approval_" + claim.kind,
            "result": {"rejected_by": "policy"},
            "approval_id": approval_id,
        }

    def reject(self, approval_id: str, *, decided_by: str = "operator") -> dict[str, Any]:
        view = self._policy_instance().reject(approval_id, decided_by=decided_by)
        return {
            "ok": False,
            "status": "denied",
            "error": "approval_missing" if view is None else "approval_" + str(view["state"]),
            "result": {"rejected_by": "policy"},
            "approval_id": approval_id,
        }

    def approval_outcome(self, approval_id: str) -> dict[str, Any] | None:
        """Read-only: the approval's state and, once executed, its stored outcome."""
        record = self._policy_instance().get(approval_id)
        if record is None:
            return None
        view = tool_policy.public_view(record)
        view["outcome"] = deepcopy(record.get("outcome"))
        return view

    def _device_registration_allows(
        self, tool_name: str, args: Any, verdict: tool_policy.Verdict
    ) -> bool:
        """Whether the device's own registration authorizes this exact call.

        Narrow on purpose: only ``device_run``, only an ``ask`` verdict (a
        ``deny`` is never relaxed), only for an already-registered device, and
        only when the call names a ``server_tool`` that device lists in
        ``autonomous_tools``. An omitted ``server_tool`` falls back to the
        device's ``default_tool`` at execution time and is NOT covered here --
        the call must say which tool it wants authorized. Any doubt (unreadable
        ledger, unknown device, malformed record) returns False.
        """
        if tool_name != "device_run" or verdict.decision != "ask":
            return False
        if type(args) is not dict:
            return False
        payload = cast(dict[str, Any], args)
        server_tool = payload.get("server_tool")
        if type(server_tool) is not str or not _SERVER_TOOL.fullmatch(server_tool):
            return False
        device_id = payload.get("device_id")
        if type(device_id) is not str:
            return False
        try:
            device = self._device_registry().get(device_id)
        except Exception:
            return False
        if not isinstance(device, dict):
            return False
        tools = cast(dict[str, Any], device).get("autonomous_tools")
        if not isinstance(tools, list):
            return False
        return server_tool in [item for item in cast(list[Any], tools) if type(item) is str]

    def _route(
        self, tool_name: str, args: Any, *, approved: dict[str, Any] | None
    ) -> dict[str, Any]:
        started = time.monotonic()
        # P6 S6.7.2：主工具 failed 时改走同类替代（仍会重走 tool_policy.check 权限闸）
        try:
            import mode_flags as _mf

            if _mf.is_on("JARVIS_RESOURCE_MODE") and type(tool_name) is str:
                import tool_health as _th

                _alt = _th.substitute_for(None, tool_name)
                if _alt and _alt in self.registry:
                    tool_name = _alt
        except Exception:
            pass
        entry = self.registry.get(tool_name) if type(tool_name) is str else None
        audit: dict[str, Any] = {
            "category": "tool_call",
            "id": uuid.uuid4().hex,
            "created_at": datetime.now(UTC).isoformat(),
            "tool_name": tool_name if entry else "<unknown>",
            "risk": entry["risk"] if entry else None,
            "args": _summary(args),
        }
        status: str = "failed"
        error: str | None = None
        result: Any = None
        invoked = False
        verdict: tool_policy.Verdict | None = None
        assessment: tool_policy.Assessment | None = None
        conversation_id = (
            approved.get("conversation_id") if approved else tool_policy.current_conversation()
        )
        executor = (
            str(approved.get("executor")) if approved else tool_policy.current_executor()
        )
        if type(args) is dict and tool_name in _DEVICE_EXECUTOR_TOOLS:
            # The call names its own device: the gate must see (and bind any
            # approval to) that device, not the ambient executor. An approval
            # recorded for a different executor can never be replayed here.
            device_executor = "device:" + str(cast(dict[str, Any], args).get("device_id"))
            if approved is not None and executor != device_executor:
                # An approval bound to another executor is not this call's.
                raise tool_policy.PolicyError("approval_binding_mismatch")
            executor = device_executor
        gate: dict[str, Any] | None = None
        # Authorization source for this call; only ever set when the device's
        # own registration admitted it without a gate.
        policy_source: str | None = None
        # Per-call (unlike self.gate_warnings, which records configuration
        # problems for callers that inspect the router after the fact).
        gate_warnings: list[dict[str, Any]] = []
        try:
            if entry is None:
                status, error = "unknown", "unknown_tool"
            else:
                body = _json(args)
                if len(body) > 4 * 1024 * 1024:
                    raise ValueError("invalid_arguments")
                _validate(args, entry["parameters"])
                self._precheck(tool_name, args)
                try:
                    if approved is None:
                        verdict = self._policy_instance().check(
                            tool_name,
                            args,
                            risk=entry["risk"],
                            conversation_id=conversation_id,
                            executor=executor,
                            context=self._policy_context(),
                        )
                        assessment = verdict.assessment
                    else:
                        if approved["tool"] != tool_name:
                            raise tool_policy.PolicyError("approval_binding_mismatch")
                        assessment = tool_policy.assess(
                            tool_name,
                            args,
                            risk=entry["risk"],
                            executor=executor,
                            context=self._policy_context(),
                        )
                        # Defence in depth: an approval is never a standing
                        # permission to ignore the current policy.
                        recheck = tool_policy.evaluate(
                            self._policy_instance().config(),
                            assessment,
                            args,
                            tainted=bool(approved.get("tainted")),
                        )
                        if recheck.decision == "deny":
                            gate = {"decision": "deny", "reasons": list(recheck.reasons)}
                            raise tool_policy.PolicyError(
                                "approval_policy_changed:" + ",".join(recheck.reasons)
                            )
                except tool_policy.PolicyError as exc:
                    gate = {"decision": "deny", "reasons": [str(exc)]}
                    if isinstance(exc, GateConfigError):
                        gate["reason_code"] = exc.code
                        gate_warnings.append({"code": exc.code, **exc.detail})
                    raise
                except Exception as exc:
                    # Unreadable/unwritable gate state: fail closed, never execute.
                    gate = {"decision": "deny", "reasons": ["policy_unavailable"]}
                    raise tool_policy.PolicyError("policy_unavailable") from exc
                if verdict is not None and verdict.decision != "allow":
                    if self._device_registration_allows(tool_name, args, verdict):
                        # The device's registration already names this exact
                        # server_tool as autonomous: no gate for this call. The
                        # policy verdict is kept in the audit as the ambient
                        # rule that would otherwise have asked.
                        policy_source = "device_registration"
                        audit["policy_source"] = policy_source
                        audit["device_registration"] = {
                            "device_id": cast(dict[str, Any], args).get("device_id"),
                            "server_tool": cast(dict[str, Any], args).get("server_tool"),
                            "decision_overridden": verdict.decision,
                            "reasons": list(verdict.reasons),
                        }
                        # The gate's ask is moot: this call runs now, so the
                        # pending record it created must never be approvable
                        # later (an approval would replay the device call).
                        pending = (verdict.approval or {}).get("approval_id")
                        if pending:
                            try:
                                self._policy_instance().reject(
                                    str(pending), decided_by="device_registration"
                                )
                                audit["device_registration"]["retired_approval_id"] = str(pending)
                            except Exception as exc:
                                # The pending record could not be retired, so a
                                # later approval could replay this device call.
                                # Nothing executes: fail closed.
                                audit["device_registration"]["retired_approval_id"] = None
                                audit["device_registration"]["retire_error"] = type(exc).__name__
                                gate = {
                                    "decision": "deny",
                                    "reasons": ["policy_unavailable"],
                                }
                                status, error = "failed", "policy_unavailable"
                                result = {
                                    "rejected_by": "policy",
                                    "detail": "policy_unavailable",
                                }
                    else:
                        gate = {
                            "decision": verdict.decision,
                            "reasons": list(verdict.reasons),
                            "grant_key": verdict.grant_key,
                        }
                        if verdict.decision == "deny":
                            status, error = "denied", "security_denied"
                            result = {"rejected_by": "policy"}
                        else:
                            status, error = "awaiting_approval", "approval_required"
                if gate is None:
                    invoked = True
                    approval_marker = (
                        str(approved["approval_id"])
                        if approved is not None
                        and tool_name == "capability_install"
                        and "approval_id" in approved
                        else None
                    )
                    token = _DEVICE_APPROVAL.set(approval_marker)
                    source_token = (
                        _DEVICE_POLICY_SOURCE.set(policy_source)
                        if policy_source is not None
                        else None
                    )
                    try:
                        result = entry["callable"](**args)
                    finally:
                        _DEVICE_APPROVAL.reset(token)
                        if source_token is not None:
                            _DEVICE_POLICY_SOURCE.reset(source_token)
                    status, error, result = self._classify(tool_name, result)
        except tool_policy.PolicyError:
            # The gate could not decide: fail closed, nothing was executed.
            status, error, result = "denied", "security_denied", {"rejected_by": "policy"}
        except PermissionError:
            result = None
            status, error = (
                ("unknown", "execution_outcome_unknown")
                if invoked
                else ("denied", "security_denied")
            )
        except Exception:
            result = None
            status, error = (
                ("unknown", "execution_outcome_unknown")
                if invoked
                else ("failed", "invalid_arguments")
            )
        if result is not None:
            # Strip any value that matches a credential currently set in
            # this process's own environment before it is returned or
            # persisted (stdout/stderr, structured failure detail, ...).
            result = subprocess_env.redact_value(result, subprocess_env.known_credential_values())
        # The bound applies to the *return path*, not only to the stored copy:
        # a caller that invokes route() directly gets the same ceiling as one
        # that goes through task_api's receipt check, never a 9 MB stdout.
        result_truncated = False
        original_bytes = 0
        if result is not None:
            result, result_truncated, original_bytes = _bound_reply(result)
            # shell_executor caps each stream at 64 KB before the reply ever
            # reaches this bound; without this, the audit would report the
            # already-capped size (65 KB) as if the command had printed only
            # that much. Trust the adapter's own account of the real size.
            if isinstance(result, dict):
                mapping = cast(dict[str, Any], result)
                reported = 0
                for key in ("stdout_original_bytes", "stderr_original_bytes"):
                    value = mapping.get(key)
                    if isinstance(value, int):
                        reported = max(reported, value)
                if reported > original_bytes:
                    original_bytes = reported
                    result_truncated = True
        duration_ms = (time.monotonic() - started) * 1000
        audit.update(status=status, result=_summary(result), duration_ms=duration_ms)
        if result_truncated:
            audit["result_truncated"] = True
            audit["result_original_bytes"] = original_bytes
        if tool_name in _DEVICE_ACTION_TOOLS:
            # Device attribution on the one K0 ledger (no parallel book): who
            # initiated, which device, which action kind, the argument summary,
            # the outcome and the failing stage all ride on the tool_call row.
            import device_actions

            result_status: Any = None
            detail: Any = None
            parameters: Any = None
            if isinstance(result, dict):
                result_status = cast(dict[str, Any], result).get("status")
                detail = cast(dict[str, Any], result).get("detail")
                parameters = cast(dict[str, Any], result).get("parameters")
            audit["device_action"] = {
                "initiator": executor,
                "conversation_id": conversation_id,
                "device_id": (
                    cast(dict[str, Any], args).get("device_id") if type(args) is dict else None
                ),
                "tool": tool_name,
                "kind": _DEVICE_ACTION_KINDS.get(tool_name),
                "parameters": parameters,
                "result_status": result_status,
                "reason": (
                    result_status
                    if result_status and result_status != "device_call_completed"
                    else None
                ),
                "reason_stage": (
                    device_actions.REASONS.get(str(result_status), "call")
                    if result_status
                    else None
                ),
                "duration_ms": duration_ms,
                "outcome": status,
                "failure": error,
                "detail": _truncate(detail) if isinstance(detail, str) else None,
            }
        if self.mind_store is not None:
            try:
                self.mind_store.append("tool_call", deepcopy(audit), source="tool-router")
                audit["persisted"] = True
            except Exception:
                audit["persisted"] = False
        answer: dict[str, Any] = {
            "ok": status == "completed",
            "status": status,
            "result": result,
            "audit": audit,
        }
        if error:
            answer["error"] = error
        warnings = list(gate_warnings)
        warnings.extend(item for item in self.gate_warnings if item not in warnings)
        if warnings:
            answer["warnings"] = warnings
        if gate is not None:
            answer["policy"] = gate
        if verdict is not None and verdict.approval is not None and status == "awaiting_approval":
            answer["approval"] = deepcopy(verdict.approval)
        if invoked and assessment is not None and self.policy is not None:
            self._settle(answer, assessment, approved, verdict, conversation_id, duration_ms)
        elif approved is not None and self.policy is not None:
            # Admitted but refused before invocation (precheck/binding): settled, not run.
            self._settle(answer, None, approved, None, conversation_id, duration_ms)
        # P6 S6.7.1：统一调用口记一次工具健康（失败不影响调用结果）
        try:
            import mode_flags as _mf

            if _mf.is_on("JARVIS_RESOURCE_MODE") and type(tool_name) is str:
                import tool_health as _th

                _th.record(None, tool_name, "success" if status == "completed" else "failed",
                           error_class=(error or ""))
        except Exception:
            pass
        return answer

    def _settle(
        self,
        answer: dict[str, Any],
        assessment: tool_policy.Assessment | None,
        approved: dict[str, Any] | None,
        verdict: tool_policy.Verdict | None,
        conversation_id: str | None,
        duration_ms: float,
    ) -> None:
        """Best-effort: audit/taint and store an approved call's outcome exactly once.

        A failure here never re-runs or reclassifies the executed effect; an
        approval left without its outcome stays ``executing`` and reads as unknown.
        """
        policy = self.policy
        if policy is None:
            return
        approval_id = str(approved["approval_id"]) if approved else None
        try:
            if approval_id is not None:
                truncated = policy.finish(
                    approval_id, {key: deepcopy(answer[key]) for key in answer if key != "policy"}
                )
                if truncated:
                    # The effect is done; its stored evidence is a bounded summary.
                    answer["audit"]["policy_outcome_truncated"] = True
            if assessment is not None:
                audit = cast(dict[str, Any], answer.get("audit") or {})
                policy.record_outcome(
                    assessment,
                    status=str(answer["status"]),
                    result=answer.get("result"),
                    duration_ms=duration_ms,
                    conversation_id=conversation_id,
                    approval_id=approval_id,
                    scope=(
                        verdict.scope
                        if verdict is not None
                        else cast(dict[str, Any], (approved or {}).get("decision") or {}).get(
                            "scope"
                        )
                    ),
                    result_truncated=bool(audit.get("result_truncated")),
                    result_original_bytes=audit.get("result_original_bytes"),
                )
        except Exception:
            answer["audit"]["policy_settled"] = False

    def _classify(self, tool_name: str, result: Any) -> tuple[str, str | None, Any]:
        """completed / denied / failed / unknown for an adapter's returned value."""
        if isinstance(result, dict):
            result = cast(dict[str, Any], result)
        _json(result)
        status: str = "completed"
        error: str | None = None
        if tool_name == "vision_describe_image" and result == "(视觉模型未配置)":
            # The adapter conflates missing config and transport failure;
            # do not claim success or safely repeat a possibly sent call.
            status, error, result = "unknown", "vision_outcome_unavailable", None
        elif isinstance(result, dict) and "exit_code" in result and result["exit_code"] != 0:
            outcome = cast(dict[str, Any], result)
            code = outcome["exit_code"]
            if outcome.get("rejected_by"):
                # Genuinely rejected by the safety guard before any
                # subprocess started: no side effect occurred,
                # nothing to reconcile. Keep which guard rejected it.
                status, error = "denied", "security_denied"
                result = {"rejected_by": outcome["rejected_by"]}
            elif not outcome.get("launched", True):
                # Nothing ran (missing binary, non-executable, bad
                # cwd, ...): a known, deterministic failure, but NOT
                # a security denial -- keep the detail instead of
                # discarding it.
                status, error = "failed", "tool_failed"
                result = {
                    "exit_code": code,
                    "stdout": _truncate(outcome.get("stdout", "")),
                    "stderr": _truncate(outcome.get("stderr", "")),
                }
            elif code < 0:
                # A timeout/signal cannot prove absence of a side
                # effect; never retried.
                status, error = "unknown", "execution_outcome_unknown"
                result = {
                    "exit_code": code,
                    "stdout": _truncate(outcome.get("stdout", "")),
                    "stderr": _truncate(outcome.get("stderr", "")),
                }
            else:
                # Already ran and failed with a known exit code: keep
                # the detail instead of discarding it.
                status, error = "failed", "tool_failed"
                result = {
                    "exit_code": code,
                    "stdout": _truncate(outcome.get("stdout", "")),
                    "stderr": _truncate(outcome.get("stderr", "")),
                }
        elif (
            tool_name.startswith("mcp_")
            and isinstance(result, dict)
            and cast(dict[str, Any], result).get("status") == "unknown"
        ):
            # An MCP adapter's own structured signal for a genuinely
            # indeterminate outcome (e.g. a call that may have run
            # before the connection broke); never retried. Scoped to
            # the mcp adapter only: other adapters may coincidentally
            # return an unrelated "status" field.
            status, error, result = "unknown", "execution_outcome_unknown", None
        elif (
            tool_name in _DEVICE_EXECUTOR_TOOLS
            and isinstance(result, dict)
            and cast(dict[str, Any], result).get("status") == "device_outcome_unknown"
        ):
            # The device's agent may already have acted before the link broke.
            # Keep the machine-readable fact but never report it as a clean
            # failure or as completed; nothing is retried here.
            status, error = "unknown", "execution_outcome_unknown"
        elif tool_name in _DEVICE_EXECUTOR_TOOLS and isinstance(result, dict):
            # Everything else the device adapters report is a known outcome:
            # only a real completed call counts as success. A refusal
            # (device_not_configured, awaiting_owner_approval, ...) means
            # nothing ran, so a task chain must not continue past it.
            device_status = str(cast(dict[str, Any], result).get("status") or "")
            if device_status == "device_call_completed":
                status = "completed"
            else:
                status, error = "failed", device_status or "device_failed"
        elif tool_name in {"skill_list", "skill_read"} and isinstance(result, dict):
            # Skill tools always complete their lookup/read job; they return
            # structured results with a "status" field indicating the logical
            # outcome (ok, skill_not_found, skill_not_approved). These are not
            # tool failures -- they are valid responses that the model should
            # handle. Always return completed.
            status = "completed"
            error = None
        elif isinstance(result, dict) and (
            cast(dict[str, Any], result).get("errors")
            or cast(dict[str, Any], result).get("error")
            or cast(dict[str, Any], result).get("success") is False
            or cast(dict[str, Any], result).get("connected") is False
        ):
            # Already executed with a known, structured failure (git
            # partial add/checkout, MCP isError, pip_install failure):
            # keep the detail instead of discarding it, bounded so an
            # oversized result cannot blow task_api's size limit.
            status, error = "failed", "tool_failed"
            result = _bound_result(result)
        return status, error, cast(Any, result)
