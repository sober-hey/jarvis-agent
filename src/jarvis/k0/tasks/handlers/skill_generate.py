"""``skill.generate``: JARVIS writes a skill, proves it, installs it, can call it.

One job carries one draft: metadata, implementation and the draft's own tests.
The handler is deliberately thin -- the pipeline lives in
``packaging/self_skill.py`` so it can be unit-tested without K0, and this module
owns the task-layer contract: param validation, the switch, job artefacts and
receipts in the ledger.

What lands in the job directory (audit trail for the next thinking round):

    draft/skill.py      authored implementation bytes exactly as submitted
    draft/tests.py      authored tests exactly as submitted
    draft/receipt.json  the full pipeline receipt (tests, breaker, install)

Every pipeline stage is also journalled as ``self_skill.<stage>`` on the job, so
a frozen skill or a denied high-risk draft is attributable long after the fact.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from typing import Any

from ..errors import TaskFailure, TaskRejected
from ..outcome import Outcome

KIND = "skill.generate"

PARAM_KEYS = frozenset(
    {
        "name",
        "version",
        "description",
        "code",
        "tests",
        "trigger_patterns",
        "capabilities",
        "note",
    }
)

NAME_RE = re.compile(r"[a-z][a-z0-9_-]{2,47}", re.ASCII)
MAX_NAME_CHARS = 48
MAX_DESCRIPTION_CHARS = 500
MAX_CODE_BYTES = 64 * 1024
MAX_TESTS_BYTES = 64 * 1024
MAX_TRIGGER_PATTERNS = 16
MAX_TRIGGER_CHARS = 120
MAX_NOTE_CHARS = 512


def _module() -> Any:
    """Import the pipeline lazily: ``JARVIS_SELF_SKILL=off`` must stay cheap."""
    try:
        import self_skill
    except ImportError as exc:  # pragma: no cover - packaging must be on sys.path
        raise TaskRejected(
            "self_skill_unavailable", f"self_skill module is not importable: {exc}"
        ) from exc
    return self_skill


def _text(value: Any, key: str, *, limit: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise TaskRejected(f"invalid_{key}", f"{key} must be a string")
    if "\x00" in value:
        raise TaskRejected(f"invalid_{key}", f"{key} contains a NUL byte")
    if not allow_empty and not value.strip():
        raise TaskRejected(f"invalid_{key}", f"{key} must not be empty")
    if len(value.encode("utf-8")) > limit:
        raise TaskRejected(f"invalid_{key}", f"{key} exceeds {limit} bytes")
    return value


def validate(params: Mapping[str, Any], *, max_output_bytes: int) -> None:
    """Refuse an inadmissible draft before it is queued."""
    module = _module()
    if module.mode_from_env() == "off":
        raise TaskRejected(
            "self_skill_disabled",
            "JARVIS_SELF_SKILL=off: self-written skills are disabled on this host",
        )
    unknown = sorted(set(params) - PARAM_KEYS)
    if unknown:
        raise TaskRejected("unknown_param", f"unsupported params: {unknown}")

    name = _text(params.get("name"), "name", limit=MAX_NAME_CHARS)
    if NAME_RE.fullmatch(name) is None:
        raise TaskRejected(
            "invalid_name", "name must be 3-48 lowercase letters/digits/_/- starting with a letter"
        )
    _text(params.get("version"), "version", limit=64)
    _text(params.get("description"), "description", limit=MAX_DESCRIPTION_CHARS)
    _text(params.get("code"), "code", limit=MAX_CODE_BYTES)
    _text(params.get("tests", ""), "tests", limit=MAX_TESTS_BYTES, allow_empty=True)

    patterns = params.get("trigger_patterns", [])
    if not isinstance(patterns, list) or len(patterns) > MAX_TRIGGER_PATTERNS:
        raise TaskRejected(
            "invalid_trigger_patterns",
            f"trigger_patterns must be a list of <= {MAX_TRIGGER_PATTERNS}",
        )
    for pattern in patterns:
        _text(pattern, "trigger_patterns", limit=MAX_TRIGGER_CHARS)

    capabilities = params.get("capabilities", [])
    if not isinstance(capabilities, list):
        raise TaskRejected("invalid_capabilities", "capabilities must be a list")
    allowed = {cap.value for cap in module.SkillCapability}
    for item in capabilities:
        if not isinstance(item, str) or item not in allowed:
            raise TaskRejected(
                "invalid_capabilities", f"unknown capability {item!r}; allowed: {sorted(allowed)}"
            )

    note = params.get("note", "")
    if not isinstance(note, str) or len(note) > MAX_NOTE_CHARS:
        raise TaskRejected(
            "invalid_note", f"note must be a string of at most {MAX_NOTE_CHARS} chars"
        )


def _draft(module: Any, params: Mapping[str, Any]) -> Any:
    try:
        return module.SkillDraft(
            name=params["name"],
            version=params["version"],
            description=params["description"],
            code=params["code"],
            tests=params.get("tests", ""),
            trigger_patterns=tuple(params.get("trigger_patterns", [])),
            capabilities=tuple(params.get("capabilities", [])),
        )
    except module.SelfSkillError as exc:
        raise TaskFailure(
            "draft_invalid",
            f"{exc.detail}；下一步：{exc.next_step}",
            effect_applied=False,
            result={"summary": exc.detail, "next_step": exc.next_step, "code": exc.code},
        ) from exc


def _pipeline(module: Any, mode: str) -> Any:
    root = str(os.environ.get(module.ENV_ROOT, "")).strip() or None
    return module.SelfSkillPipeline(root=root, mode=mode)


def _write_artifacts(context: Any, params: Mapping[str, Any], receipt: Mapping[str, Any]) -> None:
    private = context.private
    private.ensure_dir("draft")
    private.write("draft/skill.py", params["code"].encode("utf-8"), mode="upsert")
    private.write("draft/tests.py", str(params.get("tests", "")).encode("utf-8"), mode="upsert")
    payload = json.dumps(dict(receipt), ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    private.write("draft/receipt.json", payload.encode("utf-8"), mode="upsert")


def _journal(context: Any, receipt: Mapping[str, Any]) -> None:
    journal = context.journal
    if journal is None:
        return
    for event in receipt.get("events", []):
        journal.event(
            context.job_id,
            f"self_skill.{event.get('stage', 'stage')}",
            actor="skill.generate",
            payload=dict(event),
        )
    journal.event(
        context.job_id,
        "self_skill.finish",
        actor="skill.generate",
        payload={
            "decision": receipt.get("decision"),
            "ok": bool(receipt.get("ok")),
            "skill": receipt.get("skill"),
            "version": receipt.get("version"),
            "error_code": receipt.get("error_code"),
            "installed": bool((receipt.get("install") or {}).get("installed")),
            "breaker": receipt.get("breaker"),
        },
    )


def run(context: Any) -> Outcome:
    module = _module()
    mode = module.mode_from_env()
    if mode == "off":
        raise TaskRejected(
            "self_skill_disabled",
            "JARVIS_SELF_SKILL=off: self-written skills are disabled on this host",
        )
    if context.remaining() <= 1:
        raise TaskFailure(
            "timeout_exceeded", "no time budget left before drafting", effect_applied=False
        )

    params = dict(context.params)
    draft = _draft(module, params)
    pipeline = _pipeline(module, mode)
    try:
        receipt = pipeline.run(draft)
    finally:
        pipeline.close()

    _write_artifacts(context, params, receipt)
    _journal(context, receipt)

    installed = bool((receipt.get("install") or {}).get("installed"))
    if installed:
        context.mark_effect()
    output_bytes = len(json.dumps(receipt, ensure_ascii=False).encode("utf-8"))
    if receipt.get("ok") or receipt.get("decision") == "shadow":
        # Shadow is the switch working as configured, not a failed job.
        return Outcome(result=receipt, output_bytes=output_bytes, effect_applied=installed)
    raise TaskFailure(
        str(receipt.get("error_code") or "self_skill_failed"),
        str(receipt.get("summary") or "self-written skill pipeline failed"),
        effect_applied=installed,
        result=receipt,
    )
