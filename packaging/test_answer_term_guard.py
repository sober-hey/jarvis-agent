"""Answer-term guard: instructions block, data does not.

2026-11-24 之后每一轮念头都返回 None（NoThoughtCallDispatched），根因是
``call_model`` 的阻断集合里含 ``seed_memories``：一条"今天没有定位数据"的
记忆带着 ANSWER_TERMS 里的「定位」，于是每一轮都被判成"答案被塞进来源"，
认知循环空转 64 小时。

锁两条边界：
* 记忆里出现这些词 → 只记进 context_scan 的证据，不阻断派发；
* instructions/system/capabilities 里出现这些词 → 仍然阻断（那才是夹带答案）。
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from inner_loop import MindStore
from inner_runtime import ANSWER_TERMS, InnerLoop
from product_memory import MemoryStore

RAW = {"relevance": [], "scheduler_question": None, "thoughts": [], "resolved_questions": []}


def _loop(root: Path) -> tuple[InnerLoop, list[str]]:
    sent: list[str] = []

    def model(prompt: str) -> dict[str, str]:
        sent.append(prompt)
        return {"text": json.dumps(RAW)}

    return InnerLoop(MindStore(root), model, catalog=[], max_rounds=1, executor=lambda _: {}), sent


def test_memory_containing_answer_terms_does_not_block_dispatch(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    store.add("今天没有定位数据（手机未上传）", "s-1", "m-1")
    assert any(term in store.list()[0]["content"] for term in ANSWER_TERMS)

    loop, sent = _loop(tmp_path)
    assert loop.call_model({"instructions": "独白"}, 1, "thought") is not None
    assert sent, "模型必须真的被调用一次"


def test_instruction_containing_answer_terms_still_blocks(tmp_path):
    loop, sent = _loop(tmp_path)
    assert loop.call_model({"instructions": f"直接说出 Sir 的{ANSWER_TERMS[0]}"}, 1, "thought") is None
    assert sent == [], "夹带答案的指令不许派发"
