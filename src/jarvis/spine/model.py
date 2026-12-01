"""K3.1 control-plane data model.

Pure data objects shared by the decision kernel, the fact store and the
packaging adapters.  No I/O, no clock and no environment reads live here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal, cast

EVENT_TYPE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
SUBJECT = re.compile(r"^[A-Za-z0-9#._:@/-]*$")
LINK = re.compile(r"^https?://[\x21-\x7e]+$")
MAX_DETAIL = 4000
MAX_SUMMARY = 200
MAX_SUBJECT = 100
MAX_LINK = 500
MAX_KEY = 200
MAX_HOPS = 8

RUN_STATES = (
    "queued",
    "claimed",
    "running",
    "waiting_input",
    "reviewing",
    "done",
    "failed",
    "cancelled",
    "unknown",
)
TERMINAL = frozenset({"done", "failed", "cancelled", "unknown"})
ACTIVE = frozenset({"claimed", "running", "waiting_input", "reviewing"})
CARD_STATES = ("open", "decided", "done", "closed")


class SpineError(RuntimeError):
    """A rejected control-plane input; never an execution grant."""


class InputError(SpineError):
    """Malformed event/receipt/card input."""


class Conflict(SpineError):
    """A stale view, duplicate terminal receipt, or claim token mismatch."""


@dataclass(frozen=True, slots=True)
class EventInput:
    source: str
    key: str
    type: str
    subject: str = ""
    summary: str = ""
    detail: str = ""
    link: str = ""
    hops: int = 0

    @classmethod
    def parse(cls, value: object) -> EventInput:
        if not isinstance(value, dict):
            raise InputError("event must be an object")
        given = cast(dict[str, Any], value)
        allowed = {"source", "key", "type", "subject", "summary", "detail", "link", "hops"}
        unknown = sorted(set(given) - allowed)
        if unknown:
            raise InputError(f"unknown event fields: {', '.join(unknown)}")
        source = _text(given.get("source"), "source", 200)
        key = _text(given.get("key"), "key", MAX_KEY)
        kind = _text(given.get("type"), "type", 64)
        if not EVENT_TYPE.fullmatch(kind):
            raise InputError("type must start with a letter and use a-z 0-9 . _ -")
        subject = _optional(given.get("subject"), "subject", MAX_SUBJECT)
        if not SUBJECT.fullmatch(subject):
            raise InputError("subject may only contain letters, digits and # . _ : / @ -")
        summary = _optional(given.get("summary"), "summary", MAX_SUMMARY)
        detail = _optional(given.get("detail"), "detail", MAX_DETAIL)
        link = _optional(given.get("link"), "link", MAX_LINK)
        if link and not LINK.fullmatch(link):
            raise InputError("link must be an ASCII http(s) URL")
        hops = given.get("hops", 0)
        if isinstance(hops, bool) or not isinstance(hops, int) or not 0 <= hops < 2**31:
            raise InputError("hops must be a non-negative integer")
        return cls(source, key, kind, subject, summary, detail, link, hops)


@dataclass(frozen=True, slots=True)
class Rule:
    """A trusted rule.  Event text can never set these fields."""

    name: str
    when_source: str | None = None
    when_types: tuple[str, ...] = ()
    cron: str | None = None
    backend: str = "task"
    params: dict[str, Any] = field(default_factory=lambda: {})
    to: str = ""
    cwd: str = ""
    access: Literal["read", "edit", "full"] = "read"
    skill: str = ""
    prompt: str = ""
    parallel: int = 1
    resume: bool = False
    emits_source: str = ""
    emits_types: tuple[str, ...] = ()
    max_runs_per_day: int = 0
    quiet_hours: str = ""
    enabled: bool = True

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("rule name required")
        if self.backend not in {"k0", "task", "company", "delegation", "notice", "dialogue"}:
            raise ValueError(f"unsupported backend {self.backend!r}")
        if self.access not in {"read", "edit", "full"}:
            raise ValueError("access must be read/edit/full")
        if self.parallel < 1:
            raise ValueError("parallel must be >= 1")
        if (self.when_source is None) == (self.cron is None):
            raise ValueError("rule needs exactly one of when_source or cron")

    def matches(self, source: str, kind: str) -> bool:
        if not self.enabled or self.when_source != source:
            return False
        return any(_type_matches(pattern, kind) for pattern in self.when_types)


def _type_matches(pattern: str, kind: str) -> bool:
    if pattern == "*":
        return True
    if pattern.endswith(".*"):
        return kind.startswith(pattern[:-1])
    return pattern == kind


def _text(value: Any, name: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InputError(f"{name} must be non-empty text")
    if len(value) > limit:
        raise InputError(f"{name} longer than {limit}")
    return value


def _optional(value: Any, name: str, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise InputError(f"{name} must be text")
    if len(value) > limit:
        raise InputError(f"{name} longer than {limit}")
    return value


@dataclass(frozen=True, slots=True)
class RuleSet:
    version: int
    rules: tuple[Rule, ...] = field(default_factory=tuple)

    def match(self, source: str, kind: str) -> tuple[Rule, ...]:
        return tuple(rule for rule in self.rules if rule.matches(source, kind))

    def named(self, name: str) -> Rule | None:
        return next((rule for rule in self.rules if rule.name == name), None)


@dataclass(frozen=True, slots=True)
class Change:
    table: str
    key: str
    row: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class Fact:
    seq: int
    at: str
    type: str
    changes: tuple[Change, ...]


def fact(seq: int, at: str, kind: str, changes: list[Change]) -> Fact:
    return Fact(seq, at, kind, tuple(changes))
