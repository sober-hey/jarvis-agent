"""One machine-readable request contract for every K0 task kind.

Why this module exists
----------------------
The thinking model cannot read ``docs/k0/*.md``. For two days it asked for
``sandbox.exec`` with ``cmd``/``command``/``timeout_s`` and each refusal only
said which key was unknown (``unsupported params: ['cmd']``), never which keys
were legal or what a valid request looks like. It therefore kept guessing and
kept treating "does an execution channel exist" as an open question.

Every refusal that reaches the mind now carries the kind's legal parameters and
one minimal example from this table. The table is also the source for the
``k0_requests`` prompt text, so the two cannot drift apart.

The table is deliberately literal: ``packaging/test_mind_governance.py`` checks
it against each handler's own ``PARAM_KEYS`` so a new handler param cannot be
advertised nowhere (or advertised but rejected).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

# kind -> (required params, optional params, one-line param notes, minimal example)
# This is the model-visible subset. System-only contracts remain private to K0.
_ALL_CONTRACTS: dict[str, dict[str, Any]] = {
    "sandbox.exec": {
        "required": ("argv",),
        "optional": (
            "cwd",
            "stdin",
            "cpu_s",
            "memory_mb",
            "procs",
            "note",
            "run_as_uid",
            "run_as_gid",
        ),
        "notes": {
            "argv": "字符串数组，首项是程序，最多64项",
            "cwd": "任务目录内的相对路径",
            "stdin": "标准输入文本，≤64KiB",
            "cpu_s": "整数 1-300",
            "memory_mb": "整数 32-1024",
            "procs": "整数 1-64",
            "note": "≤512字说明",
            "run_as_uid": "可选整数 1-4294967294（禁止 0）；提供时必须同时提供 run_as_gid，且只接受专用无特权 jarvisvendor 账号的 UID",
            "run_as_gid": "可选整数 1-4294967294（禁止 0）；提供时必须同时提供 run_as_uid，且只接受该账号所属的 GID",
        },
        "example": {"argv": ["pwd"]},
    },
    "workspace.write": {
        "required": ("path", "content"),
        "optional": ("mode", "patch", "snapshot"),
        "notes": {
            "path": "工作区相对路径",
            "content": "文件内容（mode=patch 时不要填）",
            "mode": "create|overwrite|append|patch，默认 overwrite",
            "patch": "仅 mode=patch：统一 diff 文本",
            "snapshot": "写前快照，布尔，默认 true",
        },
        "example": {"path": "notes/todo.md", "content": "hello\n"},
    },
    "web.fetch": {
        "required": ("url", "dest"),
        "optional": ("accept", "note"),
        "notes": {
            "url": "http(s) 地址",
            "dest": "保存到工作区的相对路径",
            "accept": "允许的内容类型数组",
            "note": "≤512字说明",
        },
        "example": {"url": "https://example.com/a", "dest": "a.html"},
    },
    "device.command": {
        "required": ("device_id", "command"),
        "optional": ("params", "ttl_s", "note"),
        "notes": {
            "device_id": "如 mac.sir.1",
            "command": "clipboard.read|clipboard.write|notify|open_url|screenshot|app.activate|volume.set",
            "params": "对象，键随 command 而定",
            "ttl_s": "整数 1-3600，默认 300",
            "note": "≤512字说明",
        },
        "example": {
            "device_id": "mac.sir.1",
            "command": "notify",
            "params": {"title": "t", "body": "b"},
        },
    },
    "device.receipt": {
        "required": ("envelope_id", "state"),
        "optional": ("detail", "note"),
        "notes": {
            "envelope_id": "env-<24位十六进制>",
            "state": "delivered|receipted|failed|expired|revoked|canceled",
            "detail": "短说明",
            "note": "≤512字说明",
        },
        "example": {"envelope_id": "env-000000000000000000000000", "state": "receipted"},
    },
    "skill.read": {
        "required": ("name",),
        "optional": ("reference",),
        "notes": {
            "name": "已批准的 Markdown 技能名，至多 128 字符",
            "reference": "技能正文里的引用文件名，至多 512 字符",
        },
        "example": {"name": "device-agent-dispatch"},
    },
    "device.agent": {
        "required": ("device_id", "action"),
        "optional": ("instruction", "workdir", "job_id"),
        "notes": {
            "device_id": "已登记的设备标识",
            "action": "status|run|job；引擎和模型由服务器设备配置决定",
            "instruction": "run 必填，至多 20000 字符",
            "workdir": "run 必填，设备允许的工作目录，至多 1024 字符",
            "job_id": "job 必填，至多 256 字符",
        },
        "example": {"device_id": "mac.sir.1", "action": "status"},
    },
    "system.maintain": {
        "required": ("command",),
        "optional": ("unit",),
        "notes": {
            "command": "check|security-update|kernel-update|restart-unit|disk-report|disk-guard",
            "unit": "仅 restart-unit：systemd 单元名",
        },
        "example": {"command": "disk-report"},
    },
    "root.exec": {
        "required": ("argv", "reason"),
        "optional": ("timeout_s", "handoff"),
        "notes": {
            "argv": "无 shell 的 argv 字符串数组",
            "reason": "非空执行理由",
            "timeout_s": "执行超时秒数，1-1800",
            "handoff": "高危执行的交接说明",
        },
        "example": {"argv": ["/usr/bin/id"], "reason": "核验当前执行身份"},
    },
    "skill.generate": {
        "required": ("name", "version", "description", "code"),
        "optional": ("tests", "trigger_patterns", "capabilities", "note"),
        "notes": {
            "name": "3-48 位小写字母、数字、下划线或连字符，以字母开头",
            "version": "技能版本字符串",
            "description": "不超过 500 字符",
            "code": "技能 Python 源码，不超过 64 KiB",
            "tests": "可选技能测试源码，不超过 64 KiB",
            "trigger_patterns": "至多 16 个触发模式",
            "capabilities": "技能申请的能力列表",
            "note": "至多 512 字符的说明",
        },
        "example": {
            "name": "daily_note",
            "version": "1.0.0",
            "description": "写一条简短日志",
            "code": "def run(context):\n    return context",
        },
    },
}


SYSTEM_ONLY_PARAMS: dict[str, frozenset[str]] = {
    "sandbox.exec": frozenset({"run_as_uid", "run_as_gid"}),
}
# Only root.exec is forbidden to thoughts. skill.generate remains a real K0 kind
# for self-skill; its contract is hidden by default, and its own handler/lifecycle
# gates still enforce JARVIS_SELF_SKILL and the shadow release blocker.
SYSTEM_ONLY_KINDS = frozenset({"root.exec"})
PROMPT_HIDDEN_KINDS = frozenset({"skill.generate"})
CONTRACTS: dict[str, dict[str, Any]] = {
    kind: {
        **spec,
        "optional": tuple(
            name for name in spec["optional"] if name not in SYSTEM_ONLY_PARAMS.get(kind, ())
        ),
        "notes": {
            name: note
            for name, note in spec["notes"].items()
            if name not in SYSTEM_ONLY_PARAMS.get(kind, ())
        },
    }
    for kind, spec in _ALL_CONTRACTS.items()
    if kind not in SYSTEM_ONLY_KINDS | PROMPT_HIDDEN_KINDS
}


def known(kind: object) -> bool:
    return isinstance(kind, str) and kind in CONTRACTS


def legal_params(kind: object) -> list[str]:
    """Required then optional param names, or [] for an unknown kind."""
    spec = CONTRACTS.get(kind) if isinstance(kind, str) else None
    if spec is None:
        return []
    return [*spec["required"], *spec["optional"]]


def example(kind: object) -> dict[str, Any]:
    spec = CONTRACTS.get(kind) if isinstance(kind, str) else None
    return dict(spec["example"]) if spec else {}


def example_request(kind: str, *, reason: str = "示例") -> dict[str, Any]:
    """A complete ``k0_requests`` entry, small enough for a prompt line."""
    return {"kind": kind, "params": example(kind), "reason": reason}


def allowed_clause(kind: object) -> str:
    """Compact "legal params: ...; example: {...}" suffix for a refusal detail.

    Chinese on purpose: the reader is the Chinese-speaking thinking model, and
    this string is copied verbatim into its next context.
    """
    spec = CONTRACTS.get(kind) if isinstance(kind, str) else None
    if spec is None:
        return "；未知 kind，可用：" + "、".join(sorted(CONTRACTS))
    parts: list[str] = []
    for name in spec["required"]:
        parts.append(f"{name}(必填:{spec['notes'][name]})")
    for name in spec["optional"]:
        parts.append(f"{name}(可选:{spec['notes'][name]})")
    body = json.dumps({"kind": kind, "params": spec["example"]}, ensure_ascii=False)
    return "；合法参数：" + "、".join(parts) + "；示例：" + body


def receipt(kind: object) -> dict[str, Any]:
    """Structured fields every refusal receipt carries back to the mind."""
    return {"legal_params": legal_params(kind), "example": example(kind)}


def prompt_line(kind: str) -> str:
    """One prompt line: required/optional params plus a minimal example."""
    spec = CONTRACTS[kind]
    required = "、".join(spec["required"])
    optional = "、".join(spec["optional"])
    line = f"- {kind}：必填 {required}"
    if optional:
        line += f"；可选 {optional}"
    return (
        line
        + "。示例 "
        + json.dumps(
            {"kind": kind, "params": spec["example"]}, ensure_ascii=False, separators=(",", ":")
        )
    )


def unknown_param_detail(unknown: Iterable[object], kind: object, *, limit: int = 60) -> str:
    """Refusal text for unknown keys that cannot crowd out the contract.

    ``unsupported params: [...]`` + the whole allowed list used to be one string
    in ``detail``, which both the runtime (400 chars) and mind_governance (200)
    truncated from the right. A long bogus key name (the model guesses things
    like ``exec_command_with_timeout_seconds``) therefore pushed the legal list
    out of the receipt. The key list is capped and the contract comes first, so
    whichever limit applies keeps the part that tells the model what to send.
    """
    names = sorted({str(name) for name in unknown})
    joined = ", ".join(names)
    if len(joined) > limit:
        joined = joined[: limit - 1] + "…"
    clause = allowed_clause(kind).lstrip("；; ")
    detail = f"unsupported params: [{joined}]"
    return f"{clause}；{detail}" if clause else detail


def validate_table(handler_params: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Consistency check used by tests; returns human-readable mismatches."""
    problems: list[str] = []
    for kind, params in handler_params.items():
        spec = _ALL_CONTRACTS.get(kind)
        if spec is None:
            problems.append(f"{kind}: missing contract")
            continue
        declared = {*spec["required"], *spec["optional"], *SYSTEM_ONLY_PARAMS.get(kind, ())}
        actual = set(params)
        if declared != actual:
            missing = sorted(actual - declared)
            extra = sorted(declared - actual)
            problems.append(f"{kind}: missing={missing} extra={extra}")
    for kind in _ALL_CONTRACTS:
        if kind not in handler_params:
            problems.append(f"{kind}: no handler")
    return problems
