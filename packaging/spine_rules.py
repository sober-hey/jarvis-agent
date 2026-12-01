"""Trusted rule-file loader for the K3.1 control plane.

Rules are read from one JSON file.  A bad file never replaces the in-memory
rule set: the previous version keeps serving and the error is returned.
"""

from __future__ import annotations

import json
from dataclasses import fields
from pathlib import Path
from typing import Any

from jarvis.spine import Rule, RuleSet


class RuleFileError(RuntimeError):
    """The rule file is missing or malformed."""


FIELDS = {item.name for item in fields(Rule)}


def load(path: str | Path) -> RuleSet:
    source = Path(path)
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RuleFileError(f"cannot read rules: {exc}") from None
    except ValueError as exc:
        raise RuleFileError(f"rules are not valid JSON: {exc}") from None
    if not isinstance(raw, dict):
        raise RuleFileError("rules file must be an object")
    version = raw.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise RuleFileError("rules.version must be a positive integer")
    items = raw.get("rules")
    if not isinstance(items, list):
        raise RuleFileError("rules.rules must be a list")
    rules: list[Rule] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise RuleFileError(f"rules[{index}] must be an object")
        unknown = sorted(set(item) - FIELDS)
        if unknown:
            raise RuleFileError(f"rules[{index}] has unknown fields: {', '.join(unknown)}")
        values = dict(item)
        for key in ("when_types", "emits_types"):
            if key in values and isinstance(values[key], list):
                values[key] = tuple(values[key])
        try:
            rules.append(Rule(**values))
        except (TypeError, ValueError) as exc:
            raise RuleFileError(f"rules[{index}]: {exc}") from None
    names = [rule.name for rule in rules]
    if len(names) != len(set(names)):
        raise RuleFileError("rule names must be unique")
    return RuleSet(version=version, rules=tuple(rules))


def signature(path: str | Path) -> tuple[int, int]:
    stat = Path(path).stat()
    return stat.st_mtime_ns, stat.st_size


def as_json(rules: RuleSet) -> str:
    items: list[dict[str, Any]] = []
    for rule in rules.rules:
        row = {name: getattr(rule, name) for name in FIELDS}
        for key in ("when_types", "emits_types"):
            row[key] = list(row[key])
        items.append(row)
    return json.dumps({"version": rules.version, "rules": items}, ensure_ascii=False, indent=2)

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "spine_rules",
        "domain": "feature_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
