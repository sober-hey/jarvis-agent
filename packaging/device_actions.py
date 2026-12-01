"""Device action surface for resident thinking.

Pure, side-effect-free helpers used by ``tool_router`` to expose four device
actions to the thinking loop: query state, read a property, write a property,
run an action.  Everything here is configuration parsing and policy decision;
the actual MCP call stays in ``tool_router._run_on_device`` so that there is
exactly one place that talks to a device and exactly one ledger (the K0
``tool_call`` audit in ``tool_router._route``).

Production default is "not wired": the feature is only considered at all when
``JARVIS_DEVICE_ACTIONS`` is ``shadow`` or ``on`` *and* a
``device_actions.json`` for the device exists.  With no flag the router
returns ``device_actions_disabled`` and contacts nothing.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

FLAG_ENV = "JARVIS_DEVICE_ACTIONS"
CONFIG_NAME = "device_actions.json"

#: Action classes the router registers.  The kind decides the wire shape.
KINDS: tuple[str, ...] = ("state", "read", "write", "action")

#: Default MCP tool name per kind, used when the config does not override it.
DEFAULT_TOOLS: dict[str, str] = {
    "state": "get_state",
    "read": "get_property",
    "write": "set_property",
    "action": "run_action",
}

#: Actions that change power, security or installed software.  These are never
#: dispatched by this surface in this round: the K1 outbox is a local approval
#: queue with no verified consumer that can carry an approval back to a device,
#: so "ask K1" would record an approval nothing executes.  Refusing explicitly
#: (``device_action_dangerous_unavailable``) is the honest, non-fake option.
DANGEROUS_ACTIONS = frozenset(
    {
        "shutdown",
        "power_off",
        "poweroff",
        "reboot",
        "restart",
        "factory_reset",
        "unlock",
        "unlock_door",
        "install",
        "install_app",
        "uninstall",
        "remove",
        "delete",
        "delete_file",
        "wipe",
    }
)

#: Words inside a *written property name* that carry the same semantics as a
#: dangerous action.  A property write is compared by tokens, so
#: ``power_state``, ``secureMode``, ``front_door.lock`` and ``installed_apps``
#: all match; the token list is a fixed, auditable English list, not an
#: inference about what the name probably means (see report §9).
DANGEROUS_WRITE_WORDS = frozenset(
    {
        # power / lifecycle of the whole device
        "power",
        "poweroff",
        "shutdown",
        "reboot",
        "restart",
        "suspend",
        "hibernate",
        # physical security and alarms
        "lock",
        "unlock",
        "locked",
        "unlocked",
        "secure",
        "security",
        "alarm",
        "siren",
        "arm",
        "armed",
        "disarm",
        # credentials
        "pin",
        "passcode",
        "password",
        "credential",
        "credentials",
        # data destruction
        "wipe",
        "erase",
        "factory",
        "factoryreset",
        "reset",
        # software install / removal (a write can install or delete just as an
        # action can: ``installed_apps=[...]``, ``files=[]``)
        "install",
        "installed",
        "uninstall",
        "remove",
        "removed",
        "delete",
        "deleted",
        "app",
        "apps",
        "package",
        "packages",
        "file",
        "files",
        "software",
    }
)

#: Values that mean the same thing as a dangerous action, whatever the property
#: is called.  Matching is exact on the normalised string value (trimmed,
#: lower-case), so it is a closed list and never a substring guess.
DANGEROUS_WRITE_VALUES = frozenset(
    {
        "off",
        "shutdown",
        "poweroff",
        "power_off",
        "power-off",
        "reboot",
        "restart",
        "suspend",
        "hibernate",
        "unlock",
        "unlocked",
        "disarm",
        "disarmed",
        "disabled",
        "disable",
        "wipe",
        "erase",
        "factory_reset",
        "factoryreset",
        "delete",
        "uninstall",
        "install",
        "remove",
        "reset",
    }
)

#: Every reason code this surface can return, with the stage it belongs to.
#: The report's table 1 is generated from this mapping; every code returned by
#: ``_device_action``/``_run_on_device`` must be listed here, and nothing else.
REASONS: dict[str, str] = {
    "device_actions_disabled": "config",
    "device_action_not_configured": "config",
    "device_action_invalid_arguments": "arguments",
    "device_action_dangerous_unavailable": "danger",
    "device_speaker_guard_required": "guard",
    "device_invalid": "device",
    "device_not_found": "device",
    "device_ledger_unavailable": "device",
    "device_not_configured": "device",
    "device_task_missing": "device",
    "device_tool_not_configured": "tool",
    "device_tool_invalid": "tool",
    "device_unreachable": "bridge",
    "device_call_failed": "call",
    "device_outcome_unknown": "call",
    "device_call_completed": "call",
}

_PROPERTY = "".join(c for c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")


def _valid_name(value: Any, limit: int = 64) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and all(c in _PROPERTY for c in value)
    )


def load_config(data_root: Path) -> dict[str, Any]:
    """Return the effective device-action config for ``data_root``.

    Never raises.  ``enabled`` is False unless the flag is ``shadow``/``on``,
    a readable ``device_actions.json`` exists, and its top-level ``enabled``
    is literally ``true``.  ``errors`` names what stopped it.
    """
    mode = (os.environ.get(FLAG_ENV) or "off").strip().lower()
    path = Path(data_root) / CONFIG_NAME
    config: dict[str, Any] = {
        "enabled": False,
        "mode": mode,
        "path": str(path),
        "devices": {},
        "errors": [],
    }
    if mode not in ("shadow", "on"):
        config["errors"].append("flag_off")
        return config
    if not path.is_file():
        config["errors"].append("config_missing")
        return config
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        config["errors"].append("config_unreadable")
        return config
    if not isinstance(raw, dict):
        config["errors"].append("config_not_object")
        return config
    devices = raw.get("devices")
    if not isinstance(devices, dict):
        config["errors"].append("devices_not_object")
        return config
    cleaned: dict[str, dict[str, Any]] = {}
    for device_id, entry in devices.items():
        if isinstance(device_id, str) and isinstance(entry, dict):
            cleaned[device_id] = entry
    config["devices"] = cleaned
    config["enabled"] = raw.get("enabled") is True
    if not config["enabled"]:
        config["errors"].append("config_disabled")
    return config


def device_entry(config: dict[str, Any], device_id: str) -> dict[str, Any] | None:
    entry = config.get("devices", {}).get(device_id)
    return entry if isinstance(entry, dict) else None


def resolve_tool(entry: dict[str, Any], kind: str) -> str | None:
    """MCP tool name for ``kind``: per-device override, else the default."""
    tools = entry.get("tools")
    if isinstance(tools, dict):
        candidate = tools.get(kind)
        if isinstance(candidate, str) and _valid_name(candidate, 128):
            return candidate
        if candidate is not None and not _valid_name(candidate, 128):
            return None
    return DEFAULT_TOOLS.get(kind)


def is_speaker(entry: dict[str, Any]) -> bool:
    """Mirror ``XiaomiExecutor``'s speaker test exactly (never narrower)."""
    if str(entry.get("device_type") or "") == "speaker":
        return True
    return str(entry.get("model") or "").startswith("xiaomi.wifispeaker")


def speaker_write_allowed(
    entry: dict[str, Any], kind: str, *, presence: dict[str, Any] | None, now: Any = None
) -> bool:
    """Gate a speaker write/action behind the presence+volume guard.

    A read (``kind`` in state/read) is always allowed.  For a speaker, a write
    or action is allowed only when the config explicitly opts in *and* the
    shared-room audio guard in ``device_routing.xiaoai_output_allowed`` passes.
    Without the opt-in this refuses exactly like ``XiaomiExecutor`` does, so
    this surface can never be looser than the guard it sits next to.
    """
    if kind in ("state", "read"):
        return True
    if not is_speaker(entry):
        return True
    if entry.get("speaker_guard_opt_in") is not True:
        return False
    try:
        import device_routing
    except Exception:
        return False
    try:
        return bool(device_routing.xiaoai_output_allowed(presence or {}, now=now))
    except Exception:
        return False


def is_dangerous(kind: str, action_name: str | None) -> bool:
    if kind != "action" or not isinstance(action_name, str):
        return False
    return action_name.strip().lower() in DANGEROUS_ACTIONS


def _word_tokens(name: Any) -> tuple[str, ...]:
    """Lower-case words of a property name (camelCase and separators split)."""
    if not isinstance(name, str):
        return ()
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    return tuple(token for token in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if token)


def write_is_dangerous(property_name: Any, value: Any) -> str | None:
    """Why a property *write* is danger-equivalent, or None when it is not.

    ``device_set_property`` and ``device_run_action`` are two doors into the
    same device: ``power=off`` does what ``power_off`` does, and
    ``installed_apps=[...]`` installs software.  This closes the door that the
    action-name check alone leaves open.  The check is intentionally
    fail-closed: an unknown property name that happens to contain a listed word
    (``file_path``, ``app_theme``) is refused too.  What is *not* covered is an
    unknown name that contains no listed word; see report §9.
    """
    for token in _word_tokens(property_name):
        if token in DANGEROUS_WRITE_WORDS:
            return "property:" + token
    if isinstance(value, str):
        word = value.strip().lower()
        if word in DANGEROUS_WRITE_VALUES:
            return "value:" + word
    return None


def validate_arguments(kind: str, args: dict[str, Any]) -> str | None:
    """Return a reason code if the call's arguments are unusable, else None."""
    if kind in ("state",):
        return None
    if kind in ("read", "write"):
        if not _valid_name(args.get("property")):
            return "device_action_invalid_arguments"
    if kind == "action":
        if not _valid_name(args.get("action")):
            return "device_action_invalid_arguments"
        extra = args.get("args")
        if extra is not None and not isinstance(extra, list):
            return "device_action_invalid_arguments"
    if kind == "write" and "value" not in args:
        return "device_action_invalid_arguments"
    return None


def build_payload(kind: str, args: dict[str, Any]) -> dict[str, Any]:
    """Wire arguments for one MCP ``call_tool``; never includes routing keys."""
    if kind == "state":
        return {}
    if kind in ("read", "write"):
        payload: dict[str, Any] = {"property": args["property"]}
        if kind == "write":
            payload["value"] = args.get("value")
        return payload
    payload = {"action": args["action"]}
    if args.get("args") is not None:
        payload["args"] = list(args["args"])
    return payload


def _canonical(value: Any) -> bytes:
    """Deterministic UTF-8 bytes of a JSON value (used for size and digest)."""
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=repr)
    except Exception:
        text = repr(value)
    return text.encode("utf-8", "backslashreplace")


_TYPE_NAMES: dict[type, str] = {
    str: "str",
    bool: "bool",
    int: "int",
    float: "float",
    list: "list",
    dict: "dict",
    type(None): "none",
}


def _value_shape(value: Any) -> str:
    """``<type,NB,sha256:xxxxxxxx>``: enough to debug, never the value itself."""
    blob = _canonical(value)
    name = _TYPE_NAMES.get(type(value), type(value).__name__)
    return "%s,%dB,sha256:%s" % (name, len(blob), hashlib.sha256(blob).hexdigest()[:8])


def parameter_summary(kind: str, args: dict[str, Any]) -> str:
    """Short description of what was asked, safe to persist in the K0 ledger.

    A written value can be a credential (``wifi_password``), so it is never
    spelled out here: only its type, canonical-JSON size and the first 8 hex
    digits of its sha256 are kept.  That is enough to tell two writes apart and
    to match a value against a known one, and not enough to recover it.
    """
    if kind == "state":
        return "state"
    if kind == "read":
        return "read:" + str(args.get("property"))
    if kind == "write":
        return "write:" + str(args.get("property")) + "<" + _value_shape(args.get("value")) + ">"
    return "action:" + str(args.get("action"))


def self_evaluate() -> dict[str, object]:
    """Offline declaration only; nothing is dispatched and nothing is measured here."""
    return {
        "module": "device_actions",
        "domain": "device action surface for resident thinking",
        "current_version": "1.0.0",
        "kinds": list(KINDS),
        "default_flag": "off",
        "dangerous_refused": sorted(DANGEROUS_ACTIONS),
        "dangerous_write_words": sorted(DANGEROUS_WRITE_WORDS),
        "dangerous_write_values": sorted(DANGEROUS_WRITE_VALUES),
        "ledger_parameter_summary": "write:<property><type,NB,sha256:xxxxxxxx>; values are never spelled out",
        "known_limitations": [
            "Policy and config parsing only: every MCP call stays in tool_router._run_on_device.",
            "Default is not wired (JARVIS_DEVICE_ACTIONS unset): the router answers "
            "device_actions_disabled and contacts no device.",
            "Dangerous actions (power, unlock, install, delete) are refused explicitly, not queued "
            "in K1: no verified consumer carries an approval back to a device yet.",
            "Dangerous writes are refused by matching a fixed word list against the property name "
            "and a fixed list against a string value; a dangerous meaning carried by a name that "
            "contains none of those words is not detected.",
            "No real Mac/iPhone/Xiaoai endpoint is configured or contacted; only the offline "
            "fake_device_mcp_server speaks to this code in tests.",
            "Speaker writes still require the presence/volume guard owned by device_controller.",
        ],
        "improvement_directions": [
            "Let the K1 outbox carry a device approval once a consumer is verified end to end.",
            "Add per-device capability discovery instead of a hand-written device_actions.json.",
        ],
        "last_evaluated_at": None,
    }
