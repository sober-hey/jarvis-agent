"""Rule file loading is strict and never trusts an unknown field."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import spine_rules


def write(path: Path, data: object) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def test_load_valid_rule(tmp_path: Path) -> None:
    path = tmp_path / "rules.json"
    write(
        path,
        {
            "version": 3,
            "rules": [
                {
                    "name": "watch",
                    "when_source": "github",
                    "when_types": ["repo.updated"],
                    "backend": "task",
                    "to": "worker",
                    "cwd": "/tmp",
                    "access": "read",
                    "prompt": "do",
                }
            ],
        },
    )
    rules = spine_rules.load(path)
    assert rules.version == 3
    assert rules.rules[0].when_types == ("repo.updated",)


def test_unknown_field_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "rules.json"
    write(path, {"version": 1, "rules": [{"name": "x", "when_source": "github", "typo": 1}]})
    with pytest.raises(spine_rules.RuleFileError):
        spine_rules.load(path)


def test_duplicate_names_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "rules.json"
    item = {
        "name": "x",
        "when_source": "github",
        "when_types": ["a"],
        "backend": "task",
        "to": "w",
        "cwd": "/tmp",
        "access": "read",
        "prompt": "do",
    }
    write(path, {"version": 1, "rules": [item, item]})
    with pytest.raises(spine_rules.RuleFileError):
        spine_rules.load(path)


def test_bad_json_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "rules.json"
    path.write_text("{", encoding="utf-8")
    with pytest.raises(spine_rules.RuleFileError):
        spine_rules.load(path)
