"""``device.receipt``: record what happened to a device envelope.

The device side (Hermes on the Mac) answers through the same iMessage relay with
``receipt(protocol, envelope_id, state, detail)``. This handler is the server
half: it validates the state transition against the device ledger and appends
the event. Nothing here talks to a device.

Terminal states end the envelope: no further receipt, revocation or expiry is
accepted afterwards, which is what keeps the ledger linear and auditable.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from ..contract import unknown_param_detail
from ..errors import TaskRejected
from ..outcome import Outcome

KIND = "device.receipt"

PROTOCOL = "k0.device.v1"
PARAM_KEYS = frozenset({"envelope_id", "state", "detail", "note"})
STATES = ("delivered", "receipted", "failed", "expired", "revoked", "canceled")
TERMINAL = frozenset({"receipted", "failed", "expired", "revoked", "canceled"})
MAX_DETAIL = 16


def validate(params: Mapping[str, Any], *, max_output_bytes: int) -> None:
    unknown = sorted(set(params) - PARAM_KEYS)
    if unknown:
        raise TaskRejected(
            "unknown_param",
            unknown_param_detail(unknown, KIND),
        )

    envelope_id = params.get("envelope_id")
    if (
        not isinstance(envelope_id, str)
        or not envelope_id.startswith("env-")
        or len(envelope_id) != 28
    ):
        raise TaskRejected("invalid_envelope_id", "envelope_id must look like env-<24 hex>")

    state = params.get("state")
    if not isinstance(state, str) or state not in STATES:
        raise TaskRejected("invalid_state", f"state must be one of {list(STATES)}")

    detail = params.get("detail", {})
    if not isinstance(detail, Mapping):
        raise TaskRejected("invalid_detail", "detail must be an object")
    if len(detail) > MAX_DETAIL:
        raise TaskRejected("invalid_detail", f"detail exceeds {MAX_DETAIL} keys")

    note = params.get("note", "")
    if not isinstance(note, str) or len(note) > 512:
        raise TaskRejected("invalid_note", "note must be a string of at most 512 chars")


def run(context: Any) -> Outcome:
    params = context.params
    envelope_id = params["envelope_id"]
    state = params["state"]
    detail = dict(params.get("detail") or {})

    journal = getattr(context, "journal", None)
    if journal is None:
        raise TaskRejected("journal_unavailable", "receipts cannot be recorded without the ledger")

    context.guard()
    record = journal.device_command(envelope_id)
    if record is None:
        raise TaskRejected("envelope_unknown", f"{envelope_id} is not in the device ledger")
    current = record.get("state") or "unknown"
    origin = dict(getattr(context.request, "origin", {}) or {})
    if current in TERMINAL:
        raise TaskRejected("envelope_terminal", f"{envelope_id} already ended as {current}")
    if not _transition_allowed(current, state):
        raise TaskRejected("invalid_transition", f"{current} -> {state} is not allowed")
    _check_deadline(record, state, _now_ms())
    if state == "revoked" and not revocation_authorized(origin):
        raise TaskRejected(
            "revocation_not_authorized",
            "only a server-side actor may revoke an envelope; a device cannot",
        )

    actor = "device"
    if origin.get("actor"):
        actor = f"device:{origin['actor']}"
    if state == "revoked":
        actor = str(origin.get("actor") or "relay")

    payload = {
        "envelope_id": envelope_id,
        "command": record.get("command"),
        "device_id": record.get("device_id"),
        "previous_state": current,
        "state": state,
        "detail": detail,
        "at_ms": _now_ms(),
    }
    serialised = json.dumps(payload, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8")
    context.mark_effect()
    journal.device_command_event(envelope_id, state, actor=actor, detail=detail)
    context.private.write(f"receipts/{envelope_id}.{state}.json", serialised, mode="upsert")

    result = dict(payload)
    result["origin"] = origin
    return Outcome(result=result, output_bytes=len(serialised), effect_applied=True)


def _transition_allowed(current: str, target: str) -> bool:
    if current == "queued":
        return target in {"delivered", "revoked", "canceled", "expired", "failed"}
    if current == "delivered":
        return target in {"receipted", "failed", "expired", "revoked", "canceled"}
    return False


def revocation_authorized(origin: Mapping[str, Any]) -> bool:
    """Only the server side may revoke.

    An envelope is issued by the server; the device that received it may report
    ``failed``/``receipted``/``expired`` but must not release itself from an
    instruction. A device-originated receipt therefore carries the ``device:``
    actor prefix and is refused here, while Sir/Hermes (through the relay) can
    still revoke.
    """

    actor = origin.get("actor")
    if not isinstance(actor, str) or not actor.strip():
        return False
    return not actor.startswith("device:")


def _check_deadline(record: Mapping[str, Any], state: str, now_ms: int) -> None:
    """Deadline semantics: a late delivery is not accepted, an early expiry is a lie."""

    deadline_ms = int(record.get("deadline_ms") or 0)
    if not deadline_ms:
        return
    if state == "expired" and now_ms < deadline_ms:
        raise TaskRejected("not_expired", f"deadline is {deadline_ms}, now {now_ms}")
    if state in {"delivered", "receipted"} and now_ms > deadline_ms:
        raise TaskRejected(
            "envelope_expired",
            f"deadline was {deadline_ms}, receipt arrived at {now_ms}",
        )


def _now_ms() -> int:
    import time

    return int(time.time() * 1000)
