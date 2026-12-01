"""S0.5.3: replay feeds rows in time order, once each."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    path = ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


replay_traffic = _load("replay_traffic")


def _write(tmp_path: Path, rows: list[dict]) -> Path:
    path = tmp_path / "traffic.jsonl"
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
    )
    return path


def test_replay_preserves_order(tmp_path):
    path = _write(
        tmp_path,
        [
            {"msg_id": "c", "timestamp": 300},
            {"msg_id": "a", "timestamp": 100},
            {"msg_id": "b", "timestamp": 200},
        ],
    )
    out = replay_traffic.replay(path)
    assert [row["msg_id"] for row in out] == ["a", "b", "c"]


def test_replay_calls_handler_once_per_row(tmp_path):
    path = _write(
        tmp_path,
        [
            {"msg_id": "a", "timestamp": 1},
            {"msg_id": "b", "timestamp": 2},
            {"msg_id": "c", "timestamp": 3},
        ],
    )
    seen: list[str] = []
    replay_traffic.replay(path, handler=lambda row: seen.append(row["msg_id"]))
    assert seen == ["a", "b", "c"]
