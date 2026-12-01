"""The one ride JARVIS is currently running, as the phone needs to see it.

CLIENT HANDOFF 实时行程 v2 (2026-11-13) asks for exactly one read route with no
push and no outbound links: `GET /watch/v1/rides/active`. The phone polls it every
10 seconds and draws the banner, the detail page and the Live Activity from it.

Two rules shape this module:

* **One ride at a time.** A person is in one car; a list would only invite the
  client to guess which one is current.
* **Never invent a field.** The whitelist below is the client's contract. An
  `order_url` or any other stray key would be dropped here rather than travel to
  a UI that must not link out of JARVIS.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "RideError",
    "STATUS_ALIASES",
    "WRITABLE_FIELDS",
    "clear_ride",
    "read_active",
    "write_ride",
]

#: Canonical statuses, in the order a trip moves through them.
CANONICAL_STATUSES = (
    "requested", "matching", "accepted", "arriving",
    "waiting", "riding", "completed", "cancelled",
)

#: Every spelling the client says it will accept, mapped to the canonical one.
STATUS_ALIASES: dict[str, str] = {
    "requested": "requested", "created": "requested", "pending": "requested",
    "submitted": "requested",
    "matching": "matching", "dispatching": "matching", "searching": "matching",
    "accepted": "accepted", "driver_assigned": "accepted", "confirmed": "accepted",
    "arriving": "arriving", "driver_arriving": "arriving", "en_route": "arriving",
    "pickup": "arriving",
    "waiting": "waiting", "arrived": "waiting",
    "waiting_passenger": "waiting", "at_pickup": "waiting",
    "riding": "riding", "in_trip": "riding", "started": "riding",
    "on_trip": "riding",
    "completed": "completed", "finished": "completed",
    "arrived_destination": "completed",
    "cancelled": "cancelled", "canceled": "cancelled", "closed": "cancelled",
}

#: Fields the client will render. Anything else is dropped.
WRITABLE_FIELDS = (
    "ride_id", "provider", "status", "status_text", "driver_name",
    "driver_rating", "car_plate", "car_model", "car_color", "pickup",
    "destination", "eta_seconds", "distance_meters", "progress", "updated_at",
)

#: A ride that has not been touched for this long is treated as finished: a
#: crashed writer must not leave a ghost car on the phone forever.
STALE_AFTER_SECONDS = 2 * 60 * 60

#: Terminal states are reported as "no active ride" straight away.
TERMINAL = {"completed", "cancelled"}


class RideError(ValueError):
    """The ride payload is not something we are willing to publish."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: str) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def store_path(directory: str | Path) -> Path:
    return Path(directory) / "active.json"


def write_ride(directory: str | Path, ride: dict[str, Any]) -> dict[str, Any]:
    """Publish the current ride, after normalising and filtering it."""
    if not isinstance(ride, dict):
        raise RideError("ride must be an object")
    ride_id = str(ride.get("ride_id") or "").strip()
    if not ride_id or len(ride_id) > 128:
        raise RideError("ride_id is required")
    raw_status = str(ride.get("status") or "").strip().lower()
    status = STATUS_ALIASES.get(raw_status)
    if status is None:
        raise RideError(f"unknown status: {raw_status or '(empty)'}")

    clean: dict[str, Any] = {"ride_id": ride_id, "status": status}
    for field in WRITABLE_FIELDS:
        if field in ("ride_id", "status", "updated_at"):
            continue
        value = ride.get(field)
        if value is None:
            continue
        if field in ("eta_seconds", "distance_meters"):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise RideError(f"{field} must be a non-negative integer")
        elif field == "progress":
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise RideError("progress must be a number")
            value = min(1.0, max(0.0, float(value)))
        else:
            value = str(value)[:200]
        clean[field] = value
    clean["updated_at"] = _now_iso()

    target = store_path(directory)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Write-then-rename: a phone reading mid-write must never see half a JSON.
    handle, temp = tempfile.mkstemp(dir=str(target.parent), prefix=".active-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(clean, stream, ensure_ascii=False, separators=(",", ":"))
        os.chmod(temp, 0o600)
        os.replace(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    return clean


def clear_ride(directory: str | Path) -> None:
    try:
        store_path(directory).unlink()
    except FileNotFoundError:
        return


def read_active(directory: str | Path,
                now: datetime | None = None) -> dict[str, Any] | None:
    """What `GET /v1/rides/active` should answer, or None when there is none."""
    try:
        raw = store_path(directory).read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return None
    try:
        ride = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(ride, dict) or not ride.get("ride_id"):
        return None
    if ride.get("status") in TERMINAL:
        return None
    stamp = _parse_iso(str(ride.get("updated_at") or ""))
    if stamp is None:
        return None
    age = ((now or datetime.now(timezone.utc)) - stamp).total_seconds()
    if age > STALE_AFTER_SECONDS:
        return None
    return {key: ride[key] for key in WRITABLE_FIELDS if key in ride}

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "ride_state",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
