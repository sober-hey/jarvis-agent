"""Private ledger of Sir's devices and the catalog capabilities installed on them.

This module records configuration facts only: which devices exist, which MCP
server is supposed to reach each one, and which catalog capability was reported
installed there. It performs no network access and starts no process — real
device work is done by ``mcp_bridge.MCPBridge`` from the tool router.

``devices.json`` lives in the private data root, is 0600 and owned by the
current user, is written atomically under an exclusive cross-process ``flock``,
and is bounded in both single-record and total size. A record with no
``mcp_server`` can only carry the ``unknown`` status: the ledger cannot prove a
device is reachable, and must not claim it.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import stat
import sys
import threading
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

MAX_FILE_BYTES = 1024 * 1024
MAX_DEVICES = 64
MAX_INSTALLED = 200
MAX_ID = 64
MAX_NAME = 200
MAX_NOTES = 2000
MAX_PATH = 1024
MAX_VERSION = 64
MAX_CATALOG_ID = 64
MAX_TIMESTAMP = 40

PLATFORMS: tuple[str, ...] = ("macos", "linux")
STATUSES: tuple[str, ...] = ("configured", "unreachable", "unknown")

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_CATALOG_ID = re.compile(r"[a-z0-9][a-z0-9.-]{0,63}")

_RECORD_FIELDS = frozenset(
    {
        "id",
        "name",
        "platform",
        "mcp_server",
        "default_tool",
        "instruction_field",
        "status",
        "last_seen",
        "installed",
        "notes",
    }
)
# Written by this version, readable-but-absent from older records: a record
# without it loads as "no autonomous tools", never as corrupt.
_OPTIONAL_RECORD_FIELDS = frozenset({"autonomous_tools"})
MAX_AUTONOMOUS_TOOLS = 16
# Same shape the router accepts for a device server tool name.
_AUTONOMOUS_TOOL = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_INSTALLED_FIELDS = frozenset({"catalog_id", "version", "path", "verified_at"})


def self_evaluate() -> dict[str, Any]:
    """Describe what this ledger can and cannot prove, without touching disk."""
    return {
        "module": "device_registry",
        "domain": "private device ledger and per-device installed-capability facts for "
        "MCP-directed device agents",
        "current_version": "0600 flock-guarded atomic JSON ledger with bounded records; "
        "no network and no process execution",
        "known_limitations": [
            "Records are configuration facts, not liveness: status/last_seen are written by "
            "whoever observed the device and are never verified here. A ledger entry never "
            "proves the device is reachable or that an installed capability actually works.",
            "A device with no mcp_server can only be 'unknown'; there is no transport in this "
            "module, and nothing here connects, launches or probes a device.",
            "installed entries are reports. verified_at is cleared unless the caller passes "
            "verified=True after a real check, and no check is performed by this module.",
            "autonomous_tools is a stored claim about which device server tools may run "
            "without the approval gate; this module never verifies it against the device's "
            "actual tool list, and the router re-checks every call against it.",
            "The lock is advisory (flock) and the file is 0600: another process running as the "
            "same user can still rewrite it. This is a ledger, not an integrity boundary.",
            "Only Sir's Mac is registered today. No macOS/linux device agent has been reached "
            "from this sandbox, so the mcp_server/default_tool conventions are unattested "
            "against a real Codex/[CC]/Hermes server.",
        ],
        "improvement_directions": [
            "Populate status/last_seen from a real MCP handshake and expire stale verification.",
            "Cross-check installed reports against the capability catalog's verify steps before "
            "marking a capability usable.",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
    }


class DeviceRegistryError(RuntimeError):
    """A ledger operation could not be completed safely; ``code`` is machine-readable."""

    def __init__(self, code: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail or {}


def _now(now: datetime | None = None) -> str:
    moment = now if now is not None else datetime.now(UTC)
    if moment.tzinfo is None:
        raise DeviceRegistryError("invalid_timestamp")
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _text(value: Any, field: str, limit: int, *, allow_empty: bool = False) -> str:
    if type(value) is not str:
        raise DeviceRegistryError("invalid_" + field)
    if not allow_empty and not value.strip():
        raise DeviceRegistryError("invalid_" + field)
    if len(value) > limit or "\0" in value:
        raise DeviceRegistryError("invalid_" + field)
    return value


def _timestamp(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if type(value) is not str or len(value) > MAX_TIMESTAMP:
        raise DeviceRegistryError("invalid_" + field)
    try:
        datetime.fromisoformat(value)
    except ValueError:
        raise DeviceRegistryError("invalid_" + field) from None
    return value


def _device_id(value: Any) -> str:
    if type(value) is not str or not _ID.fullmatch(value):
        raise DeviceRegistryError("invalid_device_id")
    return value


def _catalog_id(value: Any) -> str:
    if type(value) is not str or not _CATALOG_ID.fullmatch(value):
        raise DeviceRegistryError("invalid_catalog_id")
    return value


def _installed_entry(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise DeviceRegistryError("devices_corrupt")
    record = cast(dict[str, Any], raw)
    if set(record) != _INSTALLED_FIELDS:
        raise DeviceRegistryError("devices_corrupt")
    return {
        "catalog_id": _catalog_id(record["catalog_id"]),
        "version": (
            None if record["version"] is None else _text(record["version"], "version", MAX_VERSION)
        ),
        "path": None if record["path"] is None else _text(record["path"], "path", MAX_PATH),
        "verified_at": _timestamp(record["verified_at"], "verified_at"),
    }


def _autonomous_tools(value: Any) -> list[str]:
    """The one place an ``autonomous_tools`` list is accepted or refused."""
    if not isinstance(value, list) or len(cast(list[Any], value)) > MAX_AUTONOMOUS_TOOLS:
        raise DeviceRegistryError("invalid_autonomous_tools")
    tools: list[str] = []
    for item in cast(list[Any], value):
        if type(item) is not str or not _AUTONOMOUS_TOOL.fullmatch(item):
            raise DeviceRegistryError("invalid_autonomous_tools")
        if item not in tools:
            tools.append(item)
    return tools


def _device_record(device_id: str, raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise DeviceRegistryError("devices_corrupt")
    record = cast(dict[str, Any], raw)
    if set(record) - _OPTIONAL_RECORD_FIELDS != _RECORD_FIELDS:
        raise DeviceRegistryError("devices_corrupt")
    try:
        autonomous_tools = _autonomous_tools(record.get("autonomous_tools", []))
    except DeviceRegistryError:
        raise DeviceRegistryError("devices_corrupt") from None
    if record["id"] != device_id:
        raise DeviceRegistryError("devices_corrupt")
    platform = record["platform"]
    if platform not in PLATFORMS:
        raise DeviceRegistryError("devices_corrupt")
    mcp_server = record["mcp_server"]
    if mcp_server is not None:
        mcp_server = _text(mcp_server, "mcp_server", MAX_ID)
    default_tool = record["default_tool"]
    if default_tool is not None:
        default_tool = _text(default_tool, "default_tool", 128)
    status = record["status"]
    if status not in STATUSES:
        raise DeviceRegistryError("devices_corrupt")
    if mcp_server is None and status != "unknown":
        # Nothing can reach this device: any other status would be a claim
        # this ledger has no way to support.
        raise DeviceRegistryError("devices_corrupt")
    installed_raw = record["installed"]
    if not isinstance(installed_raw, list) or len(cast(list[Any], installed_raw)) > MAX_INSTALLED:
        raise DeviceRegistryError("devices_corrupt")
    installed = [_installed_entry(item) for item in cast(list[Any], installed_raw)]
    seen: set[str] = set()
    for item in installed:
        if item["catalog_id"] in seen:
            raise DeviceRegistryError("devices_corrupt")
        seen.add(item["catalog_id"])
    return {
        "id": _device_id(device_id),
        "name": _text(record["name"], "name", MAX_NAME),
        "platform": platform,
        "mcp_server": mcp_server,
        "default_tool": default_tool,
        "instruction_field": _text(record["instruction_field"], "instruction_field", 64),
        "status": status,
        "last_seen": _timestamp(record["last_seen"], "last_seen"),
        "installed": installed,
        "notes": _text(record["notes"], "notes", MAX_NOTES, allow_empty=True),
        "autonomous_tools": autonomous_tools,
    }


class DeviceRegistry:
    """One private ``devices.json`` per data root; every mutation is serialized."""

    def __init__(self, data_root: Path) -> None:
        self.data_root = Path(data_root).expanduser()
        self.path = self.data_root / "devices.json"
        self._thread_lock = threading.RLock()

    # ------------------------------------------------------------- storage
    def _directory(self) -> Path:
        root = self.data_root
        try:
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as exc:
            raise DeviceRegistryError("data_root_unavailable", {"path": str(root)}) from exc
        info = root.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise DeviceRegistryError("data_root_not_private", {"path": str(root)})
        return root

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """Exclusive across threads and processes; the lock file is 0600 and nofollow."""
        with self._thread_lock:
            directory = self._directory()
            try:
                fd = os.open(
                    directory / ".devices.lock",
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                    0o600,
                )
            except OSError as exc:
                raise DeviceRegistryError("devices_unlockable", {"path": str(directory)}) from exc
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                    raise DeviceRegistryError("devices_lock_not_private")
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _read(self) -> dict[str, Any]:
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return {"version": 1, "devices": {}}
        except OSError as exc:
            raise DeviceRegistryError("devices_unreadable", {"path": str(self.path)}) from exc
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o077
            ):
                raise DeviceRegistryError("devices_not_private", {"path": str(self.path)})
            if info.st_size > MAX_FILE_BYTES:
                raise DeviceRegistryError("devices_too_large")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_FILE_BYTES:
                    raise DeviceRegistryError("devices_too_large")
                chunks.append(chunk)
        finally:
            os.close(fd)
        body = b"".join(chunks)
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise DeviceRegistryError("devices_corrupt") from None
        return self._validate_document(data)

    def _validate_document(self, data: Any) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise DeviceRegistryError("devices_corrupt")
        document = cast(dict[str, Any], data)
        if set(document) != {"version", "devices"} or document.get("version") != 1:
            raise DeviceRegistryError("devices_corrupt")
        raw_devices = document.get("devices")
        if not isinstance(raw_devices, dict):
            raise DeviceRegistryError("devices_corrupt")
        devices_raw = cast(dict[str, Any], raw_devices)
        if len(devices_raw) > MAX_DEVICES:
            raise DeviceRegistryError("devices_too_large")
        devices: dict[str, Any] = {}
        for key, value in devices_raw.items():
            if not isinstance(key, str):
                raise DeviceRegistryError("devices_corrupt")
            devices[key] = _device_record(key, value)
        return {"version": 1, "devices": devices}

    def _write(self, document: dict[str, Any]) -> None:
        body = json.dumps(document, ensure_ascii=False, sort_keys=True, indent=1).encode("utf-8")
        if len(body) > MAX_FILE_BYTES:
            raise DeviceRegistryError("devices_too_large")
        directory = self._directory()
        temporary = directory / ("." + self.path.name + "." + uuid.uuid4().hex)
        fd = -1
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(body)
                stream.flush()
                os.fsync(fd)
            os.replace(temporary, self.path)
        finally:
            if fd >= 0:
                os.close(fd)
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    # ---------------------------------------------------------------- reads
    @staticmethod
    def _view(record: dict[str, Any]) -> dict[str, Any]:
        return deepcopy(record)

    def list(self) -> list[dict[str, Any]]:
        """Every registered device, sorted by id (copies, never live references)."""
        with self._locked():
            devices = self._read()["devices"]
        return [self._view(cast(dict[str, Any], devices[key])) for key in sorted(devices)]

    def get(self, device_id: str) -> dict[str, Any] | None:
        key = _device_id(device_id)
        with self._locked():
            devices = self._read()["devices"]
        record = cast(dict[str, Any], devices).get(key)
        return None if record is None else self._view(cast(dict[str, Any], record))

    def show(self, device_id: str) -> dict[str, Any]:
        """Like :meth:`get`, but a missing device is a machine-readable error."""
        record = self.get(device_id)
        if record is None:
            raise DeviceRegistryError("unknown_device", {"device_id": device_id})
        return record

    # ------------------------------------------------------------- mutations
    def add(
        self,
        device_id: str,
        name: str,
        platform: str,
        *,
        mcp_server: str | None = None,
        default_tool: str | None = None,
        instruction_field: str = "instruction",
        status: str | None = None,
        notes: str = "",
        autonomous_tools: Sequence[str] | None = None,
        last_seen: str | None = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        """Register a device; ``mcp_server=None`` forces the ``unknown`` status.

        ``autonomous_tools`` names the device server tools this device may run
        without an approval gate (the router still re-checks them per call).
        """
        key = _device_id(device_id)
        # A bare string is refused by the validator, never split into characters.
        raw_tools: Any = (
            list(autonomous_tools)
            if isinstance(autonomous_tools, (list, tuple))
            else ([] if autonomous_tools is None else autonomous_tools)
        )
        tools = _autonomous_tools(raw_tools)
        record: dict[str, Any] = {
            "id": key,
            "name": _text(name, "name", MAX_NAME),
            "platform": platform if platform in PLATFORMS else _invalid("platform"),
            "mcp_server": None
            if mcp_server is None
            else _text(mcp_server, "mcp_server", MAX_ID),
            "default_tool": None
            if default_tool is None
            else _text(default_tool, "default_tool", 128),
            "instruction_field": _text(instruction_field, "instruction_field", 64),
            "status": ("configured" if mcp_server is not None else "unknown")
            if status is None
            else status,
            "last_seen": _timestamp(last_seen, "last_seen"),
            "installed": [],
            "notes": _text(notes, "notes", MAX_NOTES, allow_empty=True),
            "autonomous_tools": tools,
        }
        if record["status"] not in STATUSES:
            raise DeviceRegistryError("invalid_status")
        if record["mcp_server"] is None and record["status"] != "unknown":
            raise DeviceRegistryError("device_status_unverifiable")
        # Validate the assembled record exactly as a reload would.
        record = _device_record(key, record)
        with self._locked():
            document = self._read()
            devices = cast(dict[str, Any], document["devices"])
            if key in devices and not replace:
                raise DeviceRegistryError("device_exists", {"device_id": key})
            if key not in devices and len(devices) >= MAX_DEVICES:
                raise DeviceRegistryError("too_many_devices")
            devices[key] = record
            self._write(document)
        return self._view(record)

    def remove(self, device_id: str) -> dict[str, Any]:
        key = _device_id(device_id)
        with self._locked():
            document = self._read()
            devices = cast(dict[str, Any], document["devices"])
            removed = devices.pop(key, None) is not None
            if removed:
                self._write(document)
        return {"device_id": key, "removed": removed}

    def mark_status(
        self,
        device_id: str,
        status: str,
        *,
        last_seen: str | None = None,
    ) -> dict[str, Any]:
        """Record an observed status; ``last_seen`` defaults to now for an observation."""
        key = _device_id(device_id)
        if status not in STATUSES:
            raise DeviceRegistryError("invalid_status")
        observed = _now() if last_seen is None else _timestamp(last_seen, "last_seen")
        with self._locked():
            document = self._read()
            devices = cast(dict[str, Any], document["devices"])
            record = devices.get(key)
            if not isinstance(record, dict):
                raise DeviceRegistryError("unknown_device", {"device_id": key})
            record = cast(dict[str, Any], record)
            if record["mcp_server"] is None and status != "unknown":
                raise DeviceRegistryError("device_status_unverifiable")
            record["status"] = status
            record["last_seen"] = None if status == "unknown" and last_seen is None else observed
            devices[key] = _device_record(key, record)
            self._write(document)
        return self._view(cast(dict[str, Any], devices[key]))

    def mark_installed(
        self,
        device_id: str,
        catalog_id: str,
        *,
        version: str | None = None,
        path: str | None = None,
        verified: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Record that a catalog capability is installed on a device.

        ``verified=True`` is a claim by the caller that a real check passed; this
        module performs none. Without it the entry stays explicitly unverified.
        """
        key = _device_id(device_id)
        entry: dict[str, Any] = {
            "catalog_id": _catalog_id(catalog_id),
            "version": None if version is None else _text(version, "version", MAX_VERSION),
            "path": None if path is None else _text(path, "path", MAX_PATH),
            "verified_at": _now(now) if verified else None,
        }
        with self._locked():
            document = self._read()
            devices = cast(dict[str, Any], document["devices"])
            record = devices.get(key)
            if not isinstance(record, dict):
                raise DeviceRegistryError("unknown_device", {"device_id": key})
            record = cast(dict[str, Any], record)
            installed = list(cast(list[dict[str, Any]], record["installed"]))
            for index, item in enumerate(installed):
                if item["catalog_id"] == entry["catalog_id"]:
                    installed[index] = entry
                    break
            else:
                if len(installed) >= MAX_INSTALLED:
                    raise DeviceRegistryError("too_many_installed", {"device_id": key})
                installed.append(entry)
            record["installed"] = installed
            devices[key] = _device_record(key, record)
            self._write(document)
        return self._view(entry)

    def mark_unverified(self, device_id: str, catalog_id: str) -> dict[str, Any]:
        """Clear a previous verification (the capability may have broken or been removed)."""
        key = _device_id(device_id)
        wanted = _catalog_id(catalog_id)
        with self._locked():
            document = self._read()
            devices = cast(dict[str, Any], document["devices"])
            record = devices.get(key)
            if not isinstance(record, dict):
                raise DeviceRegistryError("unknown_device", {"device_id": key})
            record = cast(dict[str, Any], record)
            installed = list(cast(list[dict[str, Any]], record["installed"]))
            found = False
            for item in installed:
                if item["catalog_id"] == wanted:
                    item["verified_at"] = None
                    found = True
                    break
            if not found:
                raise DeviceRegistryError("capability_not_installed", {"device_id": key})
            devices[key] = _device_record(key, record)
            self._write(document)
        return {"device_id": key, "catalog_id": wanted, "verified_at": None}

    # ------------------------------------------------------------- selection
    def select_device(
        self,
        capability_id: str,
        *,
        platforms: Sequence[str] | None = None,
        require_installed: bool = True,
    ) -> dict[str, Any]:
        """Pick a device for a capability by recorded facts only.

        Order: ``configured`` before ``unknown``, verified installs before
        unverified, then id. ``unreachable`` devices are never returned.
        """
        wanted = _catalog_id(capability_id)
        allowed = set(platforms) if platforms is not None else None
        with self._locked():
            devices = self._read()["devices"]
        eligible: list[dict[str, Any]] = []
        for key in sorted(devices):
            record = cast(dict[str, Any], devices[key])
            if record["status"] == "unreachable":
                continue
            if allowed is not None and record["platform"] not in allowed:
                continue
            installed = cast(list[dict[str, Any]], record["installed"])
            item = next((entry for entry in installed if entry["catalog_id"] == wanted), None)
            if require_installed and item is None:
                continue
            eligible.append(
                {
                    "device": self._view(record),
                    "installed": None if item is None else deepcopy(item),
                }
            )
        if not eligible:
            reason = "not_installed_anywhere" if require_installed else "no_eligible_device"
            return {"device": None, "reason": reason, "candidates": [], "platforms": platforms}
        eligible.sort(
            key=lambda item: (
                0 if item["device"]["status"] == "configured" else 1,
                0 if (item["installed"] or {}).get("verified_at") else 1,
                item["device"]["id"],
            )
        )
        chosen = eligible[0]
        if chosen["device"]["status"] == "configured":
            reason = "installed_and_configured"
        else:
            reason = "installed_status_unknown" if require_installed else "status_unknown"
        return {
            "device": deepcopy(chosen["device"]),
            "reason": reason,
            "candidates": [item["device"]["id"] for item in eligible],
            "installed": deepcopy(chosen["installed"]),
            "platforms": platforms,
        }


def _invalid(field: str) -> str:
    raise DeviceRegistryError("invalid_" + field)


# --------------------------------------------------------------------- CLI
def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Private device ledger (configuration facts only; no network, no processes)."
    )
    parser.add_argument("--data-dir", default=str(Path.home() / ".jarvis"))
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("list")

    show = commands.add_parser("show")
    show.add_argument("--id", required=True)

    add = commands.add_parser("add")
    add.add_argument("--id", required=True)
    add.add_argument("--name", required=True)
    add.add_argument("--platform", required=True, choices=PLATFORMS)
    add.add_argument("--mcp-server", default=None)
    add.add_argument("--default-tool", default=None)
    add.add_argument("--instruction-field", default="instruction")
    add.add_argument("--status", default=None, choices=STATUSES)
    add.add_argument("--notes", default="")
    add.add_argument("--autonomous-tool", action="append", default=None, metavar="TOOL")
    add.add_argument("--replace", action="store_true")

    remove = commands.add_parser("remove")
    remove.add_argument("--id", required=True)

    status = commands.add_parser("mark-status")
    status.add_argument("--device", required=True)
    status.add_argument("--status", required=True, choices=STATUSES)

    installed = commands.add_parser("mark-installed")
    installed.add_argument("--device", required=True)
    installed.add_argument("--catalog", required=True)
    installed.add_argument("--version", default=None)
    installed.add_argument("--path", default=None)
    installed.add_argument("--verified", action="store_true")

    unverified = commands.add_parser("mark-unverified")
    unverified.add_argument("--device", required=True)
    unverified.add_argument("--catalog", required=True)

    select = commands.add_parser("select")
    select.add_argument("--catalog", required=True)
    select.add_argument("--platform", action="append", choices=PLATFORMS)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    registry = DeviceRegistry(Path(cast(str, arguments.data_dir)))
    try:
        if arguments.command == "list":
            body: Any = {"ok": True, "devices": registry.list()}
        elif arguments.command == "show":
            body = {"ok": True, "device": registry.show(cast(str, arguments.id))}
        elif arguments.command == "add":
            body = {
                "ok": True,
                "device": registry.add(
                    cast(str, arguments.id),
                    cast(str, arguments.name),
                    cast(str, arguments.platform),
                    mcp_server=cast(str | None, arguments.mcp_server),
                    default_tool=cast(str | None, arguments.default_tool),
                    instruction_field=cast(str, arguments.instruction_field),
                    status=cast(str | None, arguments.status),
                    notes=cast(str, arguments.notes),
                    autonomous_tools=list(arguments.autonomous_tool or []),
                    replace=bool(arguments.replace),
                ),
            }
        elif arguments.command == "remove":
            body = {"ok": True, **registry.remove(cast(str, arguments.id))}
        elif arguments.command == "mark-status":
            body = {
                "ok": True,
                "device": registry.mark_status(
                    cast(str, arguments.device), cast(str, arguments.status)
                ),
            }
        elif arguments.command == "mark-installed":
            body = {
                "ok": True,
                "installed": registry.mark_installed(
                    cast(str, arguments.device),
                    cast(str, arguments.catalog),
                    version=cast(str | None, arguments.version),
                    path=cast(str | None, arguments.path),
                    verified=bool(arguments.verified),
                ),
            }
        elif arguments.command == "mark-unverified":
            body = {
                "ok": True,
                **registry.mark_unverified(
                    cast(str, arguments.device), cast(str, arguments.catalog)
                ),
            }
        else:
            body = {
                "ok": True,
                **registry.select_device(
                    cast(str, arguments.catalog),
                    platforms=cast(list[str] | None, arguments.platform),
                ),
            }
    except DeviceRegistryError as exc:
        print(json.dumps({"ok": False, "error": exc.code, "detail": exc.detail}, ensure_ascii=False))
        return 1
    print(json.dumps(body, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
