"""fail-first：`build_prompt` 依赖的两个符号曾经都不存在。

2026-11-25 实测：派发第一个后台任务时 worker 直接崩：
    ImportError: cannot import name 'current_time_text' from 'redteam_gate'
    ImportError: cannot import name 'CONTENT_ONLY_POLICY' from 'ceo'
两个符号在整个仓库里都没有定义，于是 build_prompt（以及 company_runner 的
build_step_brief）一 import 就炸 —— 后台任务/公司步骤在派发阶段 100% 失败。
"""
from __future__ import annotations

from types import SimpleNamespace

import task_workers


def test_content_only_policy_exists_and_is_meaningful() -> None:
    import ceo

    text = ceo.CONTENT_ONLY_POLICY
    assert isinstance(text, str) and len(text) > 10
    assert "副作用" in text


def test_build_prompt_renders_time_and_policy(tmp_path) -> None:
    task = SimpleNamespace(task_id="t-1", title="标题", brief="简报")
    prompt = task_workers.build_prompt(task, {"k": "v"}, [{"delta": "第一版"}], tmp_path)
    assert "后台任务" in prompt
    assert "Asia/Shanghai" in prompt
    assert "只产出内容" in prompt
    assert str(tmp_path) in prompt


def test_review_brief_renders_time(tmp_path) -> None:
    task = SimpleNamespace(task_id="t-1", title="标题", brief="简报")
    brief = task_workers.review_brief(task)
    assert "Asia/Shanghai" in brief
