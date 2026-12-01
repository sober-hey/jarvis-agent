"""Request normalisation: the shape every task kind receives.

A request carries the caller's idempotent job id, the kind, the kind-specific
params, the ceilings the caller chose (never wider than the kind's maximum) and
the provenance of whoever asked. Validation happens before anything is queued,
so a refused request is journalled as ``REJECTED`` with a stable reason code
instead of failing halfway through execution.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .errors import TaskRejected
from .kinds import KindSpec, get_kind
from .live import release_blocker

JOB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{7,63}$")
MAX_PARAMS = 32

#: Keys a request may carry. Anything else is refused so a typo cannot silently
#: widen a ceiling (``timeout`` vs ``timeout_s`` would otherwise be ignored).
REQUEST_KEYS = frozenset(
    {
        "job_id",
        "kind",
        "params",
        "timeout_s",
        "max_output_bytes",
        "network",
        "origin",
        "release",
    }
)

#: Provenance keys the intake layer records so a job can be traced back to the
#: turn (and utterance) that asked for it.
ORIGIN_KEYS = frozenset(
    {
        "actor",
        "channel",
        "turn_id",
        "utterance_sha256",
        "utterance_excerpt",
        "intent_seq",
        "request_key",
        "session_id",
        "source",
        "note",
    }
)


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def digest_of(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def job_id_for(*parts: Any) -> str:
    """Deterministic id from provenance, so a retried submit cannot double-run."""

    return "k0t-" + digest_of(list(parts))[:32]


@dataclass(frozen=True)
class TaskRequest:
    job_id: str
    kind: str
    params: Mapping[str, Any] = field(default_factory=dict)
    timeout_s: float = 0.0
    max_output_bytes: int = 0
    network: bool = False
    origin: Mapping[str, Any] = field(default_factory=dict)
    release: str = ""

    # -- derived -------------------------------------------------------
    @property
    def spec(self) -> KindSpec:
        return get_kind(self.kind)

    @property
    def digest(self) -> str:
        return digest_of(
            {
                "job_id": self.job_id,
                "kind": self.kind,
                "params": dict(self.params),
                "timeout_s": self.timeout_s,
                "max_output_bytes": self.max_output_bytes,
                "network": self.network,
                "origin": dict(self.origin),
                "release": self.release,
            }
        )

    def record(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "kind": self.kind,
            "params": dict(self.params),
            "timeout_s": self.timeout_s,
            "max_output_bytes": self.max_output_bytes,
            "network": self.network,
            "origin": dict(self.origin),
            "release": self.release,
        }

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> TaskRequest:
        return cls(
            job_id=str(record["job_id"]),
            kind=str(record["kind"]),
            params=dict(record.get("params") or {}),
            timeout_s=float(record.get("timeout_s") or 0.0),
            max_output_bytes=int(record.get("max_output_bytes") or 0),
            network=bool(record.get("network")),
            origin=dict(record.get("origin") or {}),
            release=str(record.get("release") or ""),
        )


def _as_bool(value: Any, *, key: str) -> bool:
    if isinstance(value, bool):
        return value
    if value in {0, 1}:
        return bool(value)
    raise TaskRejected("invalid_request", f"{key} must be a boolean")


def _as_number(value: Any, *, key: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TaskRejected("invalid_request", f"{key} must be a number")
    number = float(value)
    if number != number or number in {float("inf"), float("-inf")}:
        raise TaskRejected("invalid_request", f"{key} must be finite")
    return number


def normalise_request(
    payload: Mapping[str, Any], *, live_kinds: frozenset[str] = frozenset()
) -> TaskRequest:
    """Validate a raw submit payload and fill the kind defaults.

    Refusal codes are stable: ``invalid_request``, ``invalid_job_id``,
    ``unknown_kind``, ``timeout_too_large``, ``output_limit_too_large``,
    ``network_not_supported``.
    """

    if not isinstance(payload, Mapping):
        raise TaskRejected("invalid_request", "request must be a mapping")
    unknown = set(payload) - REQUEST_KEYS
    if unknown:
        raise TaskRejected("invalid_request", f"unknown request keys: {sorted(unknown)}")

    job_id = payload.get("job_id")
    if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id):
        raise TaskRejected("invalid_job_id", "job_id must match ^[a-z0-9][a-z0-9._-]{7,63}$")

    kind_name = payload.get("kind")
    if not isinstance(kind_name, str) or not kind_name:
        raise TaskRejected("invalid_request", "kind is required")
    try:
        spec = get_kind(kind_name)
    except ValueError as exc:
        raise TaskRejected("unknown_kind", kind_name) from exc

    params = payload.get("params") or {}
    if not isinstance(params, Mapping):
        raise TaskRejected("invalid_request", "params must be a mapping")
    if len(params) > MAX_PARAMS:
        raise TaskRejected("invalid_request", "too many params")
    params = {str(key): value for key, value in params.items()}

    timeout_raw = payload.get("timeout_s")
    timeout_s = (
        spec.default_timeout_s if timeout_raw is None else _as_number(timeout_raw, key="timeout_s")
    )
    if timeout_s <= 0:
        raise TaskRejected("invalid_request", "timeout_s must be positive")
    if timeout_s > spec.max_timeout_s:
        raise TaskRejected("timeout_too_large", f"{timeout_s} > {spec.max_timeout_s}")

    limit_raw = payload.get("max_output_bytes")
    max_output = (
        spec.default_max_output_bytes
        if limit_raw is None
        else int(_as_number(limit_raw, key="max_output_bytes"))
    )
    if max_output <= 0:
        raise TaskRejected("invalid_request", "max_output_bytes must be positive")
    if max_output > spec.max_output_bytes:
        raise TaskRejected("output_limit_too_large", f"{max_output} > {spec.max_output_bytes}")

    network = _as_bool(payload.get("network", False), key="network")
    if network and not spec.network_capable:
        raise TaskRejected("network_not_supported", spec.name)

    origin = payload.get("origin") or {}
    if not isinstance(origin, Mapping):
        raise TaskRejected("invalid_request", "origin must be a mapping")
    origin = {str(key): value for key, value in origin.items()}
    unknown_origin = set(origin) - ORIGIN_KEYS
    if unknown_origin:
        raise TaskRejected("invalid_request", f"unknown origin keys: {sorted(unknown_origin)}")

    # The release blocker is part of *this* gate, not only of ``is_live()`` at
    # execution time: a blocked kind is never promotable, even when the caller
    # passes a raw LIVE set that still lists it.  Without this, a default
    # submit would record ``release=active`` for a kind the gate refuses and
    # the journal would claim a promotion that never happened.
    blocker = release_blocker(spec.name)
    promotable = spec.name in live_kinds and not blocker
    release = payload.get("release") or ("active" if promotable else spec.release)
    expected_releases = {spec.release}
    if promotable:
        expected_releases.add("active")
    if release not in expected_releases:
        detail = f"{spec.name} is in release stage {spec.release}"
        if blocker:
            detail = f"{detail}；{blocker}"
        raise TaskRejected("release_not_allowed", detail)

    request = TaskRequest(
        job_id=job_id,
        kind=spec.name,
        params=params,
        timeout_s=timeout_s,
        max_output_bytes=max_output,
        network=network,
        origin=origin,
        release=release,
    )
    # Kind-specific param validation is owned by the handler module so the
    # rules live next to the code that enforces them at execution time.
    from . import handlers  # imported lazily: handlers import spec types

    handlers.validate(request.kind, request.params, max_output_bytes=request.max_output_bytes)
    return request
