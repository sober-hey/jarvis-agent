"""``skill.read``: read one approved markdown skill (body or reference).

The mind can list skills from ``jarvis_home/.jarvis/skills_md`` but the bodies
are far too large for a thinking round, so they are read through a task. Only
skills that went through ``MarkdownSkillRegistry.import_skill`` *and*
``approve`` are readable: the registry raises ``KeyError`` for anything else and
this handler turns that into ``skill_not_approved``.

The text is handed back through ``result["material"]``: ``summary`` is one line
for the ledger and the next thinking round reads ``material`` verbatim.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..errors import TaskFailure, TaskRejected
from ..outcome import Outcome

KIND = "skill.read"

PARAM_KEYS = frozenset({"name", "reference"})
MAX_NAME = 128
MAX_REFERENCE = 512


def _root() -> Path:
    base = Path(os.environ.get("JARVIS_HOME") or "~").expanduser()
    return base / ".jarvis" / "skills_md"


def _module() -> Any:
    """``packaging/`` lives outside the installed package (same as web_fetch)."""

    try:
        import skill_markdown as _skill_markdown  # type: ignore[import-not-found]
    except Exception:
        return None
    return _skill_markdown


def _bad_reference(reference: str) -> bool:
    if not reference or len(reference) > MAX_REFERENCE:
        return True
    if "\x00" in reference:
        return True
    if reference.startswith(("/", "\\")):
        return True
    if os.path.isabs(reference):
        return True
    parts = reference.replace("\\", "/").split("/")
    return any(part == ".." for part in parts)


def validate(params: Mapping[str, Any], *, max_output_bytes: int) -> None:
    if not isinstance(params, Mapping):
        raise TaskRejected("invalid_params", "params must be a mapping")
    extra = sorted(set(params) - PARAM_KEYS)
    if extra:
        raise TaskRejected("invalid_params", f"unexpected params: {', '.join(extra)}")

    name = params.get("name")
    if not isinstance(name, str) or not name:
        raise TaskRejected("invalid_name", "name must be a non-empty string")
    if len(name) > MAX_NAME:
        raise TaskRejected("invalid_name", f"name longer than {MAX_NAME}")
    if "/" in name or "\\" in name or ".." in name or "\x00" in name:
        raise TaskRejected("invalid_name", "name must not contain a path")

    reference = params.get("reference")
    if reference is not None:
        if not isinstance(reference, str):
            raise TaskRejected("invalid_reference", "reference must be a string")
        if _bad_reference(reference):
            raise TaskRejected(
                "invalid_reference",
                "reference must be a relative path below references/",
            )


def run(context: Any) -> Outcome:
    params = context.params
    name = params["name"]
    reference = params.get("reference")

    module = _module()
    if module is None:
        raise TaskFailure("skill_read_unavailable", "skill_markdown is not importable")

    registry = module.MarkdownSkillRegistry(_root())
    label = f"{name}/{reference}" if reference else name
    try:
        if reference:
            text = registry.read_reference(name, reference)
        else:
            text = registry.get_skill_body(name)
    except KeyError as exc:
        raise TaskFailure("skill_not_approved", f"skill {name!r} is not approved") from exc
    except FileNotFoundError as exc:
        raise TaskFailure("skill_reference_unavailable", f"{label}: {exc}") from exc
    except ValueError as exc:
        raise TaskFailure("skill_reference_unavailable", f"{label}: {exc}") from exc

    if not isinstance(text, str) or not text:
        raise TaskFailure("skill_read_empty", f"{label} has no text")

    body = text.encode("utf-8")
    if len(body) > context.max_output_bytes:
        raise TaskFailure(
            "output_too_large",
            f"{label} is {len(body)} bytes, ceiling {context.max_output_bytes}",
            effect_applied=False,
        )

    return Outcome(
        result={
            "name": name,
            "reference": reference,
            "summary": f"已读取技能 {label}（{len(text)} 字）",
            "material": text,
        },
        output_bytes=len(body),
        effect_applied=False,
    )
