"""Server-side capability flags for the watch gateway.

Contract: docs/contracts/CLIENT_REPLY_20261111.md §1 (GET /v1/capabilities).
The client decodes against that document, so the reply shape is frozen.

File format (default path: <JARVIS_WATCH_STATE_DIR>/capabilities.json,
override with JARVIS_WATCH_CAPABILITIES_FILE):

    {"schema_version": 1,
     "environment": "production|shadow",
     "capabilities": {"<name>": {"state": "off|shadow|rollout|on|retired",
                                 "devices": ["<device_id>", ...]}}}

Absence means safe: a missing file, a read failure, bytes that are not
valid UTF-8, broken JSON or a wrong top-level shape turns every capability
"off", with one stderr reason line and never any file content.
Reference: salari.dev/writing/mobile-app-kill-switch-design ("off unless a
validated value says on"), bitrise.io/guides/feature-flags (the fallback
must be the safe path).

Inside a file that parses, ANY known capability entry that is invalid -
not an object (a JSON null counts as invalid, not as unconfigured), a
state outside the enum, or a devices value that is not a list of strings -
makes the whole file untrusted: every capability goes off, shortcuts_v1
included, because at that point an operator has deployed a config we
cannot vouch for.

The single exception is the default-on set (DEFAULT_ON_WHEN_UNCONFIGURED):
while the file is missing or leaves one of those keys truly absent, it
evaluates to "on". shortcuts_v1 is there because the shortcut routes predate
this module and are live in production, so "no config yet" must keep the old
behavior; memories_v1 / notifications_v1 / tasks_write_v1 /
playback_receipts_v1 (2026-11-25) are there because they only restore client
functionality the engine already provides, and they are on by contract. Only
the key being absent counts as unconfigured; an explicit "retired"/"off" - or
any invalid entry anywhere in the same file - turns it off.

Unknown capability names in the file are ignored (they are not invalid);
the reply always carries exactly the known names below, and the "contract"
fields are hard-coded here, never read from the file.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
TTL_SECONDS = 300

VALID_STATES = ("off", "shadow", "rollout", "on", "retired")
VALID_ENVIRONMENTS = ("production", "shadow")

# Capabilities that carry a contract tag in the reply. shortcuts_v1 is the
# odd one out: it is the retirement switch for existing routes, not a new
# upload contract, so it has no contract field.
CAPABILITY_CONTRACTS: dict[str, str] = {
    "health_upload_v1": "health-upload/1",
    "recording_upload_v1": "recording-upload/1",
    "approval_reason_v1": "approval-reason/1",
    "spend_v1": "spend/1",
    "realtime_bus_v1": "realtime-bus/1",
    # 2026-11-23 新增：轨迹上报总开关（Sir 要求能一键关掉）
    "track_upload_v1": "track-upload/1",
    # 2026-11-25 S3：客户端活栈缺的 5 类入口（记忆/通知偏好/建任务+任务动作/
    # 播报回执）。它们是「把缩水的功能面积补回来」，不是新的风险面，所以缺配置
    # 时默认 on（见 DEFAULT_ON_WHEN_UNCONFIGURED）；要关就写 off。
    "memories_v1": "memories/1",
    "notifications_v1": "notifications/1",
    "tasks_write_v1": "tasks-write/1",
    "playback_receipts_v1": "playback-receipts/1",
}
SHORTCUTS_V1 = "shortcuts_v1"
CAPABILITY_NAMES: tuple[str, ...] = (*CAPABILITY_CONTRACTS, SHORTCUTS_V1)

# Capabilities that read as "on" while capabilities.json leaves their key truly
# absent. shortcuts_v1 keeps the pre-kill-switch behaviour; the S3 switches are
# on by default by contract (they only restore client functionality the engine
# already provides, and an operator who wants them off writes an explicit
# "off"/"retired" entry). An explicit entry - or any invalid entry anywhere in
# the same file - still wins.
DEFAULT_ON_WHEN_UNCONFIGURED = frozenset({
    SHORTCUTS_V1,
    "memories_v1",
    "notifications_v1",
    "tasks_write_v1",
    "playback_receipts_v1",
})


@dataclass(frozen=True)
class CapabilitySnapshot:
    """One parsed view of the file; states hold the *effective* state."""

    environment: str = "production"
    states: dict[str, str] = field(default_factory=dict)
    devices: dict[str, frozenset[str]] = field(default_factory=dict)


def _enabled(snapshot: CapabilitySnapshot, name: str, device_id: str) -> bool:
    state = snapshot.states.get(name, "off")
    if state == "on":
        return True
    if state in ("rollout", "shadow"):
        # Anonymous callers (empty device id) only pass a full "on".
        return bool(device_id) and device_id in snapshot.devices.get(name, frozenset())
    return False


class Capabilities:
    """Reads capabilities.json on every evaluation.

    The file is a few hundred bytes, so no cache: a changed file takes effect
    on the very next request, which the tests pin down.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._last_reason: str | None = None

    # -- parsing ---------------------------------------------------------

    def _log(self, reason: str) -> None:
        # One line per distinct reason; reason codes only, never file content
        # or the path, so a log cannot become a config oracle.
        with self._lock:
            if reason == self._last_reason:
                return
            self._last_reason = reason
        sys.stderr.write("%s capabilities %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), reason))

    def snapshot(self) -> CapabilitySnapshot:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            # No file yet: the documented default-on set stays on, everything
            # else is off (module docstring).
            return CapabilitySnapshot(
                states={name: "on" for name in DEFAULT_ON_WHEN_UNCONFIGURED})
        except UnicodeError:
            # Not valid UTF-8: untrusted bytes, all off; must not escape the
            # read stage (a stray UnicodeDecodeError would surface as a 500).
            self._log("file_invalid_encoding")
            return CapabilitySnapshot()
        except OSError:
            self._log("file_unreadable")
            return CapabilitySnapshot()

        try:
            payload = json.loads(raw)
        except ValueError:
            self._log("file_invalid_json")
            return CapabilitySnapshot()
        if not isinstance(payload, dict):
            self._log("file_invalid_shape")
            return CapabilitySnapshot()
        if payload.get("schema_version", SCHEMA_VERSION) != SCHEMA_VERSION:
            # A future schema may mean something else entirely; do not guess.
            self._log("file_invalid_schema_version")
            return CapabilitySnapshot()

        environment = payload.get("environment", "production")
        if environment not in VALID_ENVIRONMENTS:
            environment = "production"

        rows = payload.get("capabilities")
        if not isinstance(rows, dict):
            self._log("file_invalid_shape")
            return CapabilitySnapshot(environment=environment)

        states: dict[str, str] = {}
        devices: dict[str, frozenset[str]] = {}
        for name in CAPABILITY_NAMES:
            if name not in rows:
                # Unconfigured: fail-safe "off", except the documented default-on
                # set (shortcuts_v1 keeps the pre-kill-switch behaviour; the S3
                # switches are on by contract - see DEFAULT_ON_WHEN_UNCONFIGURED).
                states[name] = "on" if name in DEFAULT_ON_WHEN_UNCONFIGURED else "off"
                continue
            # Any invalid known entry poisons the whole file: an operator
            # deployed a config we cannot trust, so everything goes off,
            # shortcuts_v1 included (a JSON null is invalid, not absent).
            entry = rows[name]
            if not isinstance(entry, dict):
                self._log("entry_invalid:%s" % name)
                return CapabilitySnapshot(environment=environment)
            state = entry.get("state")
            if state not in VALID_STATES:
                self._log("entry_invalid_state:%s" % name)
                return CapabilitySnapshot(environment=environment)
            roster = entry.get("devices", [])
            if not isinstance(roster, list) or not all(isinstance(item, str) for item in roster):
                self._log("entry_invalid_devices:%s" % name)
                return CapabilitySnapshot(environment=environment)
            states[name] = state
            devices[name] = frozenset(roster)
        return CapabilitySnapshot(environment=environment, states=states, devices=devices)

    # -- evaluation ------------------------------------------------------

    def enabled(self, name: str, device_id: str = "") -> bool:
        return _enabled(self.snapshot(), name, device_id)

    def response(self, device_id: str, gateway_version: str) -> dict[str, Any]:
        snapshot = self.snapshot()
        capabilities: dict[str, Any] = {}
        for name in CAPABILITY_NAMES:
            record: dict[str, Any] = {
                "enabled": _enabled(snapshot, name, device_id),
                "state": snapshot.states.get(name, "off"),
            }
            if name in CAPABILITY_CONTRACTS:
                record["contract"] = CAPABILITY_CONTRACTS[name]
            if name == "spend_v1":
                record["strong_auth_enrolled"] = False  # v1: no strong auth yet
            capabilities[name] = record
        return {
            "schema_version": SCHEMA_VERSION,
            "environment": snapshot.environment,
            "gateway_version": gateway_version,
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "ttl_seconds": TTL_SECONDS,
            "capabilities": capabilities,
        }

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "watch_capabilities",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
