"""``device.command``: enqueue one allowlisted instruction for Sir's devices.

Server side only. This handler never talks to a device: it validates the
instruction against :data:`COMMANDS`, freezes it into a signed-shape envelope,
writes the envelope into the job directory, and appends it to the device ledger.
The relay (`JobContext.delivery`, the existing iMessage channel) is asked to
deliver it only when the kind is promoted to ``active``; while the kind is in
``shadow`` the envelope stays on the server by design, so a shadow job can never
make Sir's Mac do something.

The wire format is documented in ``docs/k0/device_protocol.md``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

from ..contract import unknown_param_detail
from ..errors import TaskFailure, TaskRejected
from ..outcome import Outcome

KIND = "device.command"

PROTOCOL = "k0.device.v1"
PARAM_KEYS = frozenset({"device_id", "command", "params", "ttl_s", "note"})
ENVELOPE_REL = "envelope.json"
RECEIPT_DIR = "receipts"

DEVICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,63}$")
BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")

MAX_PARAMS = 16
MAX_TTL_S = 3600
DEFAULT_TTL_S = 300
MAX_TEXT = 64 * 1024
MAX_TITLE = 128
MAX_BODY = 512
MAX_URL = 2048

# command -> {param: validator}. An empty dict means "no params at all".
COMMANDS: dict[str, dict[str, str]] = {
    "clipboard.read": {},
    "clipboard.write": {"text": "text"},
    "notify": {"title": "title", "body": "body"},
    "open_url": {"url": "url"},
    "screenshot": {"display": "display"},
    "app.activate": {"bundle_id": "bundle_id"},
    "volume.set": {"level": "level"},
}

EFFECTS = {
    "clipboard.read": ("device.data.read",),
    "clipboard.write": ("device.data.write",),
    "notify": ("device.ui.notify",),
    "open_url": ("device.ui.open",),
    "screenshot": ("device.data.read",),
    "app.activate": ("device.app.focus",),
    "volume.set": ("device.settings.write",),
}


def _check_text(key: str, value: Any, limit: int) -> str:
    if not isinstance(value, str) or not value:
        raise TaskRejected("invalid_command_param", f"{key} must be a non-empty string")
    if "\x00" in value:
        raise TaskRejected("invalid_command_param", f"{key} contains a NUL byte")
    if len(value) > limit:
        raise TaskRejected("invalid_command_param", f"{key} exceeds {limit} chars")
    return value


def _validate_command_params(command: str, params: Mapping[str, Any]) -> dict[str, Any]:
    allowed = COMMANDS[command]
    unknown = sorted(set(params) - set(allowed))
    if unknown:
        raise TaskRejected("unknown_command_param", f"{command} does not accept {unknown}")
    missing = sorted(set(allowed) - set(params))
    if missing:
        raise TaskRejected("missing_command_param", f"{command} requires {missing}")
    checked: dict[str, Any] = {}
    for key, kind in allowed.items():
        value = params[key]
        if kind == "text":
            checked[key] = _check_text(key, value, MAX_TEXT)
        elif kind == "title":
            checked[key] = _check_text(key, value, MAX_TITLE)
        elif kind == "body":
            checked[key] = _check_text(key, value, MAX_BODY)
        elif kind == "url":
            text = _check_text(key, value, MAX_URL)
            if not text.lower().startswith(("https://", "http://")):
                raise TaskRejected("invalid_command_param", "url must be http(s)")
            checked[key] = text
        elif kind == "bundle_id":
            text = _check_text(key, value, 128)
            if not BUNDLE_ID_RE.match(text):
                raise TaskRejected("invalid_command_param", "bundle_id has invalid characters")
            checked[key] = text
        elif kind == "display":
            if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 4:
                raise TaskRejected("invalid_command_param", "display must be an integer in [0, 4]")
            checked[key] = value
        elif kind == "level":
            if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 100:
                raise TaskRejected("invalid_command_param", "level must be an integer in [0, 100]")
            checked[key] = value
        else:  # pragma: no cover - registry typo
            raise TaskRejected("invalid_command_param", f"unknown validator {kind!r}")
    return checked


def validate(params: Mapping[str, Any], *, max_output_bytes: int) -> None:
    unknown = sorted(set(params) - PARAM_KEYS)
    if unknown:
        raise TaskRejected(
            "unknown_param",
            unknown_param_detail(unknown, KIND),
        )

    device_id = params.get("device_id")
    if not isinstance(device_id, str) or not DEVICE_ID_RE.match(device_id):
        raise TaskRejected("invalid_device_id", "device_id must match [a-z0-9][a-z0-9._-]{2,63}")

    command = params.get("command")
    if not isinstance(command, str) or command not in COMMANDS:
        raise TaskRejected("unknown_command", f"command {command!r} is not allowlisted")

    command_params = params.get("params", {})
    if not isinstance(command_params, Mapping):
        raise TaskRejected("invalid_command_param", "params must be an object")
    if len(command_params) > MAX_PARAMS:
        raise TaskRejected("invalid_command_param", f"params exceeds {MAX_PARAMS} keys")
    _validate_command_params(command, command_params)

    ttl_s = params.get("ttl_s", DEFAULT_TTL_S)
    if not isinstance(ttl_s, int) or isinstance(ttl_s, bool) or not 1 <= ttl_s <= MAX_TTL_S:
        raise TaskRejected("invalid_ttl", f"ttl_s must be an integer in [1, {MAX_TTL_S}]")

    note = params.get("note", "")
    if not isinstance(note, str) or len(note) > 512:
        raise TaskRejected("invalid_note", "note must be a string of at most 512 chars")


def envelope_id_for(
    job_id: str, device_id: str, command: str, command_params: Mapping[str, Any]
) -> str:
    canonical = json.dumps(
        {
            "job_id": job_id,
            "device_id": device_id,
            "command": command,
            "params": command_params,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return "env-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def build_envelope(context: Any) -> dict[str, Any]:
    params = context.params
    device_id = params["device_id"]
    command = params["command"]
    command_params = _validate_command_params(command, params.get("params") or {})
    ttl_s = int(params.get("ttl_s") or DEFAULT_TTL_S)
    issued_ms = int(context.started_ms) if getattr(context, "started_ms", None) else _now_ms()
    deadline_ms = issued_ms + ttl_s * 1000
    origin = dict(getattr(context.request, "origin", {}) or {})
    return {
        "protocol": PROTOCOL,
        "envelope_id": envelope_id_for(context.job_id, device_id, command, command_params),
        "job_id": context.job_id,
        "device_id": device_id,
        "command": command,
        "params": command_params,
        "effects": list(EFFECTS[command]),
        "release": context.release,
        "origin": origin,
        "issued_ms": issued_ms,
        "deadline_ms": deadline_ms,
        "ttl_s": ttl_s,
        "canonical_sha256": hashlib.sha256(
            json.dumps(
                {
                    "job_id": context.job_id,
                    "device_id": device_id,
                    "command": command,
                    "params": command_params,
                    "deadline_ms": deadline_ms,
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest(),
    }


def _now_ms() -> int:
    import time

    return int(time.time() * 1000)


def run(context: Any) -> Outcome:
    context.guard()
    envelope = build_envelope(context)
    journal = getattr(context, "journal", None)
    if journal is None:
        raise TaskRejected(
            "journal_unavailable", "device commands cannot be recorded without the ledger"
        )

    actor = str((envelope.get("origin") or {}).get("actor") or "k0.device")
    serialised = json.dumps(envelope, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8")
    context.mark_effect()
    context.private.write(ENVELOPE_REL, serialised, mode="create")
    journal.record_device_command(
        envelope,
        actor=actor,
        envelope_sha256=envelope["canonical_sha256"],
    )

    delivery_state = "suppressed_shadow"
    if context.release != "shadow":
        relay = getattr(context, "delivery", None)
        if relay is None or not hasattr(relay, "send"):
            raise TaskRejected(
                "relay_unavailable", "active device.command requires the iMessage relay"
            )
        try:
            receipt = relay.send(envelope)
        except Exception as exc:  # noqa: BLE001 - relay failures are real-world failures
            raise TaskFailure(
                "delivery_failed", f"{type(exc).__name__}", effect_applied=True
            ) from exc
        if not isinstance(receipt, Mapping) or not receipt.get("ok"):
            raise TaskFailure(
                "delivery_failed", f"relay rejected the envelope: {receipt!r}", effect_applied=True
            )
        delivery_state = "sent"
        journal.device_command_event(
            envelope["envelope_id"],
            "delivered",
            actor="relay",
            detail={"relay_id": receipt.get("relay_id"), "channel": receipt.get("channel")},
        )

    result = {
        "envelope_id": envelope["envelope_id"],
        "device_id": envelope["device_id"],
        "command": envelope["command"],
        "params": envelope["params"],
        "effects": envelope["effects"],
        "deadline_ms": envelope["deadline_ms"],
        "envelope_rel": ENVELOPE_REL,
        "canonical_sha256": envelope["canonical_sha256"],
        "delivery": delivery_state,
        "release": context.release,
    }
    return Outcome(result=result, output_bytes=len(serialised), effect_applied=True)
