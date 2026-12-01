"""按生产同款对话组装路径跑评测集，产出可打分的回复。

生产路径：AffectEngine 逐轮判定 -> dialogue_affect.prepare_turn 组装系统提示词
-> 模型生成 -> （可选）命中禁用表的一次轻量重写。

数据根一律是临时副本目录，绝不写生产数据根。模型调用以 complete(messages) -> str
注入，本模块自身不含端点与密钥。
"""

from __future__ import annotations

import shutil
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import affect_engine
import dialogue_affect

from .persona_eval import Item

Message = dict[str, str]
CompleteMessages = Callable[[list[Message]], str]


@dataclass
class RunResult:
    responses: dict[str, str] = field(default_factory=dict[str, str])
    latencies: list[float] = field(default_factory=list[float])
    rewrites: int = 0
    prompt_chars: list[int] = field(default_factory=list[int])

    def median_latency(self) -> float:
        if not self.latencies:
            return 0.0
        ordered = sorted(self.latencies)
        mid = len(ordered) // 2
        if len(ordered) % 2:
            return ordered[mid]
        return round((ordered[mid - 1] + ordered[mid]) / 2, 3)


def _history_messages(history: Sequence[tuple[str, str]]) -> list[Message]:
    out: list[Message] = []
    for user, reply in history:
        out.append({"role": "user", "content": user})
        out.append({"role": "assistant", "content": reply})
    return out


def run_item(
    item: Item,
    complete: CompleteMessages,
    *,
    detone: bool = True,
    rewrite: bool = False,
    root: Path | None = None,
    clock: Callable[[], float] | None = None,
    result: RunResult | None = None,
) -> str:
    """跑一条评测项，返回最后一句回复。"""
    res = result if result is not None else RunResult()
    root = root or Path(tempfile.mkdtemp(prefix="jarvis-eval-root-"))
    engine = (
        affect_engine.AffectEngine(root, appraiser=dialogue_affect.DialogueRules(), clock=clock)
        if clock is not None
        else affect_engine.AffectEngine(root, appraiser=dialogue_affect.DialogueRules())
    )

    # 冻结集里主动开口项的 turns 是空串占位；空串不算一轮输入。
    turns = [text for text in item.turns if text.strip()]
    if item.perception and not turns:
        # 主动开口项没有 Sir 的输入，把感知事件当作本轮输入交给同一条组装路径。
        turns = [f"[感知] {item.perception}"]
    if not turns:
        raise ValueError(f"{item.id}: 既没有可用输入也没有感知事件")

    history: list[tuple[str, str]] = []
    reply = ""
    for text in turns:
        t0 = time.monotonic()
        turn = dialogue_affect.prepare_turn(
            root,
            text,
            previous_responses=tuple(r for _, r in history),
            engine=engine,
            detone=detone,
        )
        res.prompt_chars.append(len(turn.system_prompt))
        messages: list[Message] = [{"role": "system", "content": turn.system_prompt}]
        messages.extend(_history_messages(history))
        messages.append({"role": "user", "content": text})
        reply = complete(messages)
        if rewrite:
            reply, did = dialogue_affect.maybe_rewrite(
                reply, lambda prompt: complete([{"role": "user", "content": prompt}])
            )
            res.rewrites += int(did)
        res.latencies.append(round(time.monotonic() - t0, 3))
        history.append((text, reply))

    res.responses[item.id] = reply
    return reply


def generate(
    items: Sequence[Item],
    complete: CompleteMessages,
    *,
    detone: bool = True,
    rewrite: bool = False,
    clock: Callable[[], float] | None = None,
) -> RunResult:
    res = RunResult()
    for item in items:
        root = Path(tempfile.mkdtemp(prefix="jarvis-eval-root-"))
        try:
            run_item(
                item,
                complete,
                detone=detone,
                rewrite=rewrite,
                root=root,
                clock=clock,
                result=res,
            )
        finally:
            shutil.rmtree(root, ignore_errors=True)
    return res
