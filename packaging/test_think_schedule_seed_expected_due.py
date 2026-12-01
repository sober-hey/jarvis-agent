"""首次启动：seed_due 补出的 next_due 必须同时成为 expected_due。

e751042b 之后 start() 先用 now 填 expected_due、再用 seed_due 填 next_due，
首次启动两者不一致：status() 把刚生成的计划当欠账，心跳持续 degraded。

三条锁：
* 没有状态文件 + 有 seed_due → expected_due == next_due，overdue 为 0；
* 状态文件里已有 expected_due > 0 → 一律不改写（真实欠账）；
* 没有 seed_due → 与改前一致（首次启动 expected_due = next_due = now）。
"""

from __future__ import annotations

import json
from pathlib import Path

from think_schedule import ThinkSchedule, ThinkState, save_state, state_path

ON = {"JARVIS_THINK_SCHEDULE": "on"}
NOW = 1_800_000_000.0
SEEDED = NOW + 3_600.0


def test_first_start_seeds_expected_due_to_the_same_window(tmp_path: Path):
    schedule = ThinkSchedule(tmp_path, clock=lambda: NOW, environ=ON, seed_due=lambda now: SEEDED)

    schedule.start(NOW)

    assert schedule.state.next_due == SEEDED
    assert schedule.state.expected_due == SEEDED
    assert schedule.status(NOW)["overdue_seconds"] == 0.0
    saved = json.loads(state_path(tmp_path).read_text(encoding="utf-8"))
    assert saved["next_due"] == SEEDED
    assert saved["expected_due"] == SEEDED, "the corrected due time must be persisted"


def test_an_existing_expected_due_is_never_rewritten(tmp_path: Path):
    debt = NOW - 120.0
    save_state(tmp_path, ThinkState(interval_seconds=1800.0, next_due=0.0, expected_due=debt))
    schedule = ThinkSchedule(tmp_path, clock=lambda: NOW, environ=ON, seed_due=lambda now: SEEDED)

    schedule.start(NOW)

    assert schedule.state.next_due == SEEDED, "the seed branch did run"
    assert schedule.state.expected_due == debt
    saved = json.loads(state_path(tmp_path).read_text(encoding="utf-8"))
    assert saved["expected_due"] == debt


def test_without_seed_due_first_start_is_unchanged(tmp_path: Path):
    schedule = ThinkSchedule(tmp_path, clock=lambda: NOW, environ=ON)

    schedule.start(NOW)

    assert schedule.state.next_due == NOW
    assert schedule.state.expected_due == NOW
    assert schedule.status(NOW)["overdue_seconds"] == 0.0
    assert json.loads(state_path(tmp_path).read_text(encoding="utf-8")) == ThinkState(
        next_due=NOW, expected_due=NOW, updated_at=NOW
    ).to_json()
