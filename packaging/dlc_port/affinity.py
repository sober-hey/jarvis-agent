"""``vendor/digital-life-core/src/organs/memory-affinity.ts`` 的逐函数对译。

这是 DLC v0.9.9 那次哲学重构的产物：**注意力倾斜，而不是物理删除**。
机器才会因为条件不满足直接删数据；生物在应激下记忆库是完整的，只是注意力极度倾斜。
JARVIS 侧对应物是 inner_loop_fts 的召回结果排序与预算压缩。
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .compat import js_len, js_number_to_string, js_round
from .json_safe import truncate_safe

__all__ = [
    "split_memory_entries",
    "memory_affinity",
    "format_hormone_snapshot",
    "anchor_key",
    "STRESS_CORTISOL",
    "CALM_CORTISOL",
    "CRISIS_WEIGHT",
    "DAILY_WEIGHT",
    "DEFAULT_RANK_DECAY",
    "DEFAULT_BUDGET_CHARS",
    "DEFAULT_MIN_CHARS",
    "DEFAULT_CRISIS_TAGS",
    "DEFAULT_DAILY_TAGS",
    "DEFAULT_ATTENTION_OPTIONS",
    "attention_weights",
    "classify_attention",
    "attention_multiplier",
    "rank_score",
    "score_recall",
    "rank_recall",
    "plan_recall_budget",
    "rewrite_recall",
]

# 上游 28：按行首列表符号 / 序号切条。
_ENTRY_SPLIT = re.compile(r"\n(?=\s*(?:[-*•]|\d+[.)])\s)")

STRESS_CORTISOL = 80
CALM_CORTISOL = 40
CRISIS_WEIGHT = 3
DAILY_WEIGHT = 0.1
DEFAULT_RANK_DECAY = 0.9
DEFAULT_BUDGET_CHARS = 4000
DEFAULT_MIN_CHARS = 80

DEFAULT_CRISIS_TAGS: Sequence[str] = (
    "危机", "危险", "濒死", "报错", "失败", "错误", "异常", "崩溃", "告警", "事故", "故障",
    "紧张", "失控", "警告", "失灵", "救", "逃", "焦虑", "压力", "崩了",
    "crisis", "danger", "error", "fail", "failed", "failure", "crash", "alert",
    "critical", "incident", "bug", "timeout", "exception", "emergency", "fatal",
)

DEFAULT_DAILY_TAGS: Sequence[str] = (
    "日常", "开心", "愉快", "快乐", "喜悦", "美食", "吃喝", "吃饭", "大餐", "闲聊",
    "八卦", "趣事", "放松", "散步", "玩笑", "奶茶", "咖啡",
    "happy", "joy", "joyful", "fun", "casual", "chat", "delight", "relax", "dinner", "lunch",
)

DEFAULT_ATTENTION_OPTIONS: dict[str, Any] = {
    "anxietyThreshold": 70,
    "joyThreshold": 70,
    "anxiousTags": ["焦虑", "不安", "anxiety", "anxious", "stress", "危机"],
    "joyfulTags": ["开心", "愉快", "喜悦", "joy", "happy", "delight"],
    "stressCortisol": STRESS_CORTISOL,
    "calmCortisol": CALM_CORTISOL,
    "crisisWeight": CRISIS_WEIGHT,
    "dailyWeight": DAILY_WEIGHT,
    "crisisTags": list(DEFAULT_CRISIS_TAGS),
    "dailyTags": list(DEFAULT_DAILY_TAGS),
}

_ASCII_TAG = re.compile(r"^[a-z0-9 _-]+$")


def split_memory_entries(text: str) -> list[str]:
    """把检索结果切成条目：按行首的列表符号 / 序号切（上游 30）。"""
    return [part.strip() for part in _ENTRY_SPLIT.split(text) if part.strip()]


def _has_tag(haystack: str, tag: str) -> bool:
    """标签命中：中文子串即可，纯 ASCII 走词边界（``bug`` 不该命中 ``debug``）。"""
    needle = tag.lower()
    if not needle:
        return False
    if _ASCII_TAG.match(needle):
        return re.search(f"(?:^|[^a-z0-9]){re.escape(needle)}(?:[^a-z0-9]|$)", haystack) is not None
    return needle in haystack


def memory_affinity(
    entry: str,
    dopamine: float,
    cortisol: float,
    options: Mapping[str, Any],
    anchor_tags: Sequence[str] = (),
) -> float:
    """情绪共振加分（上游 52）：旧版主力，现在只做微调。"""
    haystack = f"{entry} {' '.join(anchor_tags)}".lower()
    score = 0
    if cortisol >= options["anxietyThreshold"]:
        if any(_has_tag(haystack, tag) for tag in options["anxiousTags"]):
            score += 10
    if dopamine >= options["joyThreshold"]:
        if any(_has_tag(haystack, tag) for tag in options["joyfulTags"]):
            score += 10
    return score


def format_hormone_snapshot(dopamine: float, cortisol: float) -> str:
    """一行激素快照（用于回填注释）。"""
    return f"多巴胺{js_round(dopamine)}/皮质醇{js_round(cortisol)}"


def anchor_key(text: str) -> str:
    """锚点键：去掉列表符号 / 序号再归一化，否则存时原文与检索前缀永远对不上。"""
    out = re.sub(r"\s+", " ", text).strip()
    out = re.sub(r"^(?:[-*•]+|\d+[.)])\s*", "", out)
    return out.lower()[:120]


def attention_weights(
    cortisol: float, profile: Mapping[str, Any] = DEFAULT_ATTENTION_OPTIONS
) -> dict[str, float]:
    """当前激素下的注意力倍率；两端之间线性插值，避免在某个整数上突然翻脸。"""
    if cortisol >= profile["stressCortisol"]:
        return {"crisis": profile["crisisWeight"], "daily": profile["dailyWeight"]}
    if cortisol <= profile["calmCortisol"]:
        return {"crisis": 1, "daily": 1}
    span = max(1, profile["stressCortisol"] - profile["calmCortisol"])
    t = max(0, min(1, (cortisol - profile["calmCortisol"]) / span))
    return {
        "crisis": 1 + (profile["crisisWeight"] - 1) * t,
        "daily": 1 + (profile["dailyWeight"] - 1) * t,
    }


def classify_attention(
    entry: str,
    tags: Sequence[str] = (),
    options: Mapping[str, Any] = DEFAULT_ATTENTION_OPTIONS,
    anchor_cortisol: float | None = None,
) -> str:
    """一条记忆属于哪一类；危机优先（威胁检测不让快乐的那一半赢）。"""
    haystack = f"{entry} {' '.join(tags)}".lower()
    if any(_has_tag(haystack, tag) for tag in options["crisisTags"]):
        return "crisis"
    # 闪光灯记忆：存它的那一刻她在应激，这件事本身就记录了这条记忆的分量。
    if isinstance(anchor_cortisol, (int, float)) and anchor_cortisol >= options["stressCortisol"]:
        return "crisis"
    if any(_has_tag(haystack, tag) for tag in options["dailyTags"]):
        return "daily"
    return "neutral"


def attention_multiplier(kind: str, weights: Mapping[str, float]) -> float:
    if kind == "crisis":
        return weights["crisis"]
    if kind == "daily":
        return weights["daily"]
    return 1


def rank_score(index: int, decay: float = DEFAULT_RANK_DECAY) -> float:
    """第 index 条在"记忆层原始排序"里值多少分。"""
    return math.pow(decay, max(0, index))


def score_recall(
    entries: Sequence[str],
    dopamine: float,
    cortisol: float,
    options: Mapping[str, Any],
    anchor_for: Callable[[str], Mapping[str, Any] | None],
    rank_decay: float | None = None,
) -> list[dict[str, Any]]:
    """给每条记忆打分（不排序，方便单独验算）。"""
    decay = DEFAULT_RANK_DECAY if rank_decay is None else rank_decay
    weights = attention_weights(cortisol, options)
    scored: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        anchor = anchor_for(entry)
        tags = list(anchor.get("tags") or ()) if anchor else []
        kind = classify_attention(entry, tags, options, anchor.get("cortisol") if anchor else None)
        multiplier = attention_multiplier(kind, weights)
        # 情绪共鸣微调：最多 ×1.4，掀不动桌——它只能在同层级里稍微抬一下手。
        resonance = 1 + 0.02 * memory_affinity(entry, dopamine, cortisol, options, tags)
        row: dict[str, Any] = {
            "entry": entry,
            "index": index,
            "kind": kind,
            "multiplier": multiplier,
            "weight": rank_score(index, decay) * multiplier * resonance,
        }
        if anchor:
            row["anchor"] = dict(anchor)
        scored.append(row)
    return scored


def rank_recall(scores: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """按注意力倾斜后的权重重排。**返回的条数与输入完全相同**，一条都不少。"""
    return sorted((dict(item) for item in scores), key=lambda item: (-item["weight"], item["index"]))


def plan_recall_budget(
    lengths: Sequence[int], budget_chars: int, max_chars: int, min_chars: int
) -> list[int]:
    """共享字符预算：**只压缩，不丢弃**（上游 310）。"""
    caps = [max(0, min(length, max_chars)) for length in lengths]
    count = len(caps)
    if count == 0:
        return []
    budget = max(1, budget_chars)
    total = sum(caps)
    if total <= budget:
        return caps

    floor = max(1, min(min_chars, max_chars))
    if count * floor >= budget:
        each = max(1, math.floor(budget / count))
        return [min(cap, each) for cap in caps]
    rest = budget - count * floor
    over = sum(max(0, cap - floor) for cap in caps)
    if over <= 0:
        return [min(cap, floor) for cap in caps]
    return [min(cap, floor + js_round((max(0, cap - floor) / over) * rest)) for cap in caps]


def rewrite_recall(
    entries: Sequence[str],
    dopamine: float,
    cortisol: float,
    options: Mapping[str, Any],
    anchor_for: Callable[[str], Mapping[str, Any] | None],
    max_chars: int,
    budget_chars: int | None = None,
    min_chars: int | None = None,
    rank_decay: float | None = None,
) -> dict[str, Any] | None:
    """决定要不要改写召回结果，以及改成什么样（上游 375）。**这里没有任何一处删除条目**。"""
    if not entries:
        return None

    budget = DEFAULT_BUDGET_CHARS if budget_chars is None else budget_chars
    floor_chars = DEFAULT_MIN_CHARS if min_chars is None else min_chars
    decay = DEFAULT_RANK_DECAY if rank_decay is None else rank_decay

    scored = score_recall(entries, dopamine, cortisol, options, anchor_for, decay)
    ordered = rank_recall(scored)
    tilted = any(item["index"] != position for position, item in enumerate(ordered))

    budget_plan = plan_recall_budget(
        [js_len(item["entry"]) for item in ordered], budget, max_chars, floor_chars
    )
    lines: list[str] = []
    for position, item in enumerate(ordered):
        cap = budget_plan[position] if position < len(budget_plan) else max_chars
        # 用 truncate_safe 而不是直接切：截断点落在 emoji 中间会劈出半个代理对。
        body = f"{truncate_safe(item['entry'], cap)}…" if js_len(item["entry"]) > cap else item["entry"]
        anchor = item.get("anchor")
        note = ""
        if anchor:
            tags = anchor.get("tags") or []
            suffix = f" / {','.join(str(tag) for tag in tags)}" if tags else ""
            note = f" [情绪锚点：{format_hormone_snapshot(anchor.get('dopamine', 0), anchor.get('cortisol', 0))}{suffix}]"
        lines.append(f"{body}{note}")

    compressed = sum(
        1
        for position, item in enumerate(ordered)
        if js_len(item["entry"]) > (budget_plan[position] if position < len(budget_plan) else max_chars)
    )
    crisis = sum(1 for item in ordered if item["kind"] == "crisis")
    daily = sum(1 for item in ordered if item["kind"] == "daily")

    # 没重排、没压缩、也没锚点可回填 —— 那就把原文原样放回去，别多嘴。
    if not tilted and compressed == 0 and not any(item.get("anchor") for item in scored):
        return None

    notes: list[str] = []
    if tilted:
        weights = attention_weights(cortisol, options)
        shape = (
            f"危机类 ×{_trim_number(weights['crisis'])} / 日常类 ×{_trim_number(weights['daily'])}"
            if weights["crisis"] > 1.001
            else "未倾斜"
        )
        notes.append(f"注意力{shape}")
    if compressed > 0:
        notes.append(f"{compressed} 条因篇幅被压缩（都还在，只是短了）")
    header = (
        f"[记忆检索：当前 {format_hormone_snapshot(dopamine, cortisol)}，"
        f"共 {len(entries)} 条全部交给你（没有删任何一条）"
        f"{'；' + '；'.join(notes) if notes else ''}]"
    )

    return {
        "text": f"{header}\n" + "\n".join(lines),
        "kept": len(lines),
        "total": len(entries),
        "compressed": compressed,
        "tilted": tilted,
        "crisis": crisis,
        "daily": daily,
    }


def _trim_number(value: float) -> str:
    """1 → "1"，2.5 → "2.5"：这类进提示词的数字越少越干净。"""
    return js_number_to_string(js_round(value * 100) / 100)
