"""上游 ``index.ts`` 缺口链的逐函数对译（切片 1482–1803 + 1813–1836 + 1840–1878）。

这一段是 DLC 的"心结收割"核心：从模型输出里挑出**够格当执念**的那一句。
JARVIS 侧对应的噪声问题是真实存在的——`outreach.db` 里连续多条外联都在讲
"记忆召回超时""我的能力空白"这类**机制自指**，正是上游 v0.9.18 立闸要治的病。

对应上游行号：
  pickCandidate            1482   stripMarkdown          1512
  normalizeForCompare      1538   charBigrams            1545
  textSimilarity           1562   splitSentences         1579
  isMeaningful             1587   isSelfReferential      1622
  hasActionIntent          1694   hasUnknownClaim        1699
  isExpository             1704   isGapWorthy            1729
  findGapSentence          1764   findIgnoranceSnippet   1783
  classifyFailure          1791   classifyRequestError   1813
  isGapShape               1850   normalizeGap           1854
  failureGapSummary        1878

正则逐条照抄；JS 的 ``\\b`` 一律按 ASCII 词边界编译（compat.js_re）——
否则中文紧邻的 ``gap`` 会在 python 的 Unicode 词边界下漏判，自指闸门静默失效。
"""

from __future__ import annotations

import json
import math
import random
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from .compat import clamp_value as clamp
from .compat import js_len, js_slice

__all__ = [
    "strip_markdown",
    "normalize_for_compare",
    "char_bigrams",
    "text_similarity",
    "split_sentences",
    "is_meaningful",
    "pick_candidate",
    "is_self_referential",
    "has_action_intent",
    "has_unknown_claim",
    "is_expository",
    "is_gap_worthy",
    "find_gap_sentence",
    "find_ignorance_snippet",
    "classify_failure",
    "classify_request_error",
    "is_gap_shape",
    "normalize_gap",
    "failure_gap_summary",
    "SELF_REFERENCE_RE",
]

# ── 文本层（上游 1513–1585）─────────────────────────────────────────────

_TABLE_RULE = re.compile(r"^\s*\|?[\s:|-]*-{2,}[\s:|-]*\|?\s*$", re.MULTILINE)
_HEADING = re.compile(r"^[\s>]*#{1,6}\s*", re.MULTILINE)
_ROW_LEAD = re.compile(r"^\s*\|", re.MULTILINE)
_ROW_TAIL = re.compile(r"\|\s*$", re.MULTILINE)
_CELL_SEP = re.compile(r"\|")
_BULLET = re.compile(r"^\s*[-*+•]\s+", re.MULTILINE)
_ORDERED = re.compile(r"^\s*\d+[.)]\s+", re.MULTILINE)
_CODE_FENCE = re.compile(r"`{1,3}")
_BOLD = re.compile(r"\*\*|__|~~")
_ITALIC = re.compile(r"[*_]")
_TENSION_MARK = re.compile(r"\[(\d+(?:\.\d+)?)\]")
_GLYPH = re.compile(r"[○●◯◉◦◆◇■□▪▫✓✔✗✘→←↑↓↔⇒⇐]")
_RULE = re.compile(r"[-–—]{2,}")
_SPACE = re.compile(r"\s+")

_META_LANGUAGE = re.compile(
    r"我不知道|我不知道|不知道|不晓得|不确定|不清楚|没法回答|无法回答|无法确定|找不到|查不到|没有找到|说不准|不好说"
)
_PUNCT = re.compile(r"[\s，。！？、；：\"\"''（）()《》【】\[\]…·,.!?;:'\"()<>~@#$%^&+=/\\|]")

_SENTENCE_BREAK = re.compile(r"[。！？!?\n]+")


def strip_markdown(text: str) -> str:
    """去掉 Markdown 与表格排版符号，只留"人话"（上游 1512）。"""
    out = text
    for pattern, replacement in (
        (_TABLE_RULE, " "),
        (_HEADING, ""),
        (_ROW_LEAD, ""),
        (_ROW_TAIL, ""),
        (_CELL_SEP, " "),
        (_BULLET, ""),
        (_ORDERED, ""),
        (_CODE_FENCE, ""),
        (_BOLD, ""),
        (_ITALIC, ""),
        (_TENSION_MARK, " "),
        (_GLYPH, " "),
        (_RULE, " "),
        (_SPACE, " "),
    ):
        out = pattern.sub(replacement, out)
    return out.strip()


def normalize_for_compare(text: str) -> str:
    """比较用归一化：去排版、去标点、去空白、统一小写，并剥掉「我不知道」这类元语言。"""
    out = _META_LANGUAGE.sub("", strip_markdown(text).lower())
    return _PUNCT.sub("", out)


def char_bigrams(text: str) -> set[str]:
    """按 UTF-16 单元取二元组（上游 ``text.slice(i, i+2)``）。"""
    grams: set[str] = set()
    length = js_len(text)
    if length <= 2:
        if text:
            grams.add(text)
        return grams
    for index in range(length - 1):
        grams.add(js_slice(text, index, index + 2))
    return grams


def text_similarity(a: str, b: str) -> float:
    """文本相似度 0–1：先看包含关系，再退回字符二元组 Jaccard。"""
    x = normalize_for_compare(a)
    y = normalize_for_compare(b)
    if not x or not y:
        return 0
    if x == y:
        return 1
    short, long = (x, y) if js_len(x) <= js_len(y) else (y, x)
    if js_len(short) >= 4 and short in long:
        return js_len(short) / js_len(long)
    set_x = char_bigrams(x)
    set_y = char_bigrams(y)
    inter = 0
    for gram in set_x:
        if gram in set_y:
            inter += 1
    union = len(set_x) + len(set_y) - inter
    return 0 if union <= 0 else inter / union


def split_sentences(text: str) -> list[str]:
    """按句末标点与换行切句（表格行、列表项天然各成一句）。"""
    return [part.strip() for part in _SENTENCE_BREAK.split(text) if part.strip()]


def is_meaningful(text: str) -> bool:
    """洗完之后是否还剩"有意义的内容"：不能只有符号、数字或一两个字。"""
    if js_len(text) < 4:
        return False
    letters = "".join(ch for ch in text if ch.isalpha() or ch.isnumeric())
    return js_len(letters) >= 3


# ── 三道闸（上游 1604–1760）────────────────────────────────────────────

# 上游 1604：只收"机制词"，不收日常词——宁可漏掉一条自指，不可错杀一条真心结。
SELF_REFERENCE_RE = re.compile(
    "|".join(
        [
            "执念", "缺口", "心结", "内省", "唤醒", "潜意识", "化学池", "激素", "催产素",
            "张力", "状态文件", "监护仪", "缺口池", "执念池", "收割", "闭环",
            r"\bgap\b", r"\boxytocin\b", r"\bstate\.json\b", r"\bgenome\b",
            r"\bchemicals\b", r"\bctx\.inflict\b", r"\bctx\.addgap\b",
            "digital_life_", "life-os", r"\bwill\b",
        ]
    ),
    re.IGNORECASE | re.ASCII,
)

# 上游 1633：只认第一人称的行动意图。
_INTENT_RE = re.compile(
    "|".join(
        [
            "我(要|想|会|去|来|打算|准备|计划|试着|尝试|试试|查|搜|找|看看|得|必须|应该|需)",
            "让我", "提醒我", "帮我(查|找|看|试)", "回头我", "待会我", "等会我", "下次我", "改天我",
            r"\bi will\b", r"\bi'll\b", r"\blet me\b", r"\bi should\b", r"\bi need to\b",
            r"\bi want to\b", r"\bi plan to\b", r"\bi'm going to\b", r"\btry to\b",
        ]
    ),
    re.IGNORECASE | re.ASCII,
)

# 上游 1657：认知性探究（她要弄明白一件事），与"待办"分线。
_INQUIRY_RE = re.compile(
    "|".join(
        [
            "我[^，。；！？]{0,3}(想知道|想查|想弄明白|想搞清楚|想搞清|想弄懂|想确认|想了解|想核实|查一下|查查|查查看)",
            r"\bi want to know\b", r"\bi wonder\b", r"\blet me (check|look up|search)\b",
        ]
    ),
    re.IGNORECASE | re.ASCII,
)

# 上游 1666：必须是**她自己**不知道。
_UNKNOWN_RE = re.compile(
    "|".join(
        [
            "我[^，。；！？]{0,4}(不知道|不晓得|不清楚|不明白|不了解|不确定|没找到|没有找到|找不到|查不到|搜不到|没查到|查不出来|搞不清|弄不清|说不上来|想不出来|无法知道|无法确认|无法确定|无从得知|不知道)",
            r"\bi (don't|do not) know\b", r"\bi have no idea\b", r"\bno idea\b",
            r"\bi (can't|cannot) find\b", r"\bunknown\b", r"\bnot sure\b",
        ]
    ),
    re.IGNORECASE | re.ASCII,
)

# 上游 1683：纯理论解释 / 纯感慨的标记。
_EXPOSITORY_RE = re.compile(
    "|".join(
        [
            "意味着", "差别在于", "也就是说", "换句话说", "这说明", "之所以", "因此", "总的来说",
            "总之", "区别在于", "某种意义上", "某种程度上", "另一方面", "与此同时", "一直以来",
            "话说回来", "问题在于", "关键在于", "现在的差别", "当时那", "那一行", "这类",
            "我等了", "我一直在", "我一直", "其实是因为", "说到这个", "顺带", "顺便",
        ]
    ),
    re.IGNORECASE | re.ASCII,
)


def is_self_referential(text: str) -> bool:
    """闸二：这句话是不是在讲机制本身？（硬性忽略，没有任何例外）"""
    if not text:
        return False
    return SELF_REFERENCE_RE.search(text) is not None


def has_action_intent(text: str) -> bool:
    """闸一之一：这句话里有明确的行动意图吗？"""
    return bool(text) and _INTENT_RE.search(text) is not None


def has_unknown_claim(text: str) -> bool:
    """闸一之二：她明确说了"我不知道 / 查不到"吗？"""
    return bool(text) and _UNKNOWN_RE.search(text) is not None


def is_expository(text: str) -> bool:
    """这句话是在讲道理 / 发感慨，而不是在说一件要做的事吗？"""
    return bool(text) and _EXPOSITORY_RE.search(text) is not None


def is_gap_worthy(sentence: str, patterns: Iterable[str] = ()) -> bool:
    """闸一：这句话够格当一条执念吗？只有一个入口——明确说"不知道"，且不是讲道理。"""
    if not sentence:
        return False
    needles = [str(pattern).lower() for pattern in patterns if str(pattern)]
    lower = sentence.lower()
    claims_unknown = (
        has_unknown_claim(sentence)
        or any(needle in lower for needle in needles)
        # 认知性探究：她打算去弄明白一件事。待办动词不在这条正则里，进不来。
        or _INQUIRY_RE.search(sentence) is not None
    )
    if not claims_unknown:
        return False
    return not is_expository(sentence)


def pick_candidate(raw: str, needles: Iterable[str]) -> str | None:
    """从一行里挑出"在说事"的片段（上游 1482）：表格先按单元格挑，再洗排版。"""
    needle_list = list(needles)

    def hits(value: str) -> bool:
        lower = value.lower()
        return any(needle in lower for needle in needle_list)

    def worth(value: str) -> bool:
        return hits(value) or has_action_intent(value)

    if "|" in raw:
        best_cell = ""
        for cell in raw.split("|"):
            cleaned = strip_markdown(cell)
            if not is_meaningful(cleaned) or not worth(cleaned):
                continue
            if js_len(cleaned) > js_len(best_cell):
                best_cell = cleaned
        return best_cell or None
    cleaned = strip_markdown(raw)
    if not is_meaningful(cleaned):
        return None
    return cleaned


def find_gap_sentence(text: str, patterns: Iterable[str], max_len: int = 100) -> str | None:
    """从模型输出里找出**够格当执念**的那句话（上游 1764）。没有够格的句子就返回 None。"""
    if not text:
        return None
    needle_list = [str(pattern).lower() for pattern in patterns if str(pattern)]
    best = ""
    for raw in split_sentences(text):
        candidate = pick_candidate(raw, needle_list)
        if not candidate:
            continue
        if is_self_referential(candidate):
            continue
        if not is_gap_worthy(candidate, patterns):
            continue
        if js_len(candidate) > js_len(best):
            best = candidate
    if not best:
        return None
    return _TRAILING.sub("", js_slice(best, 0, max_len))


_TRAILING = re.compile(r"[\s，,、；;:：]+$")


def find_ignorance_snippet(text: str, patterns: Iterable[str], max_len: int = 100) -> str | None:
    """旧名保留：同一个提取器，只是现在多了两道闸。"""
    return find_gap_sentence(text, patterns, max_len)


# ── 失败归类（上游 1791 / 1813）─────────────────────────────────────────


def _js_string(value: Any) -> str:
    """``String(value)``：dict 给 ``[object Object]``，None 给空串（上游 ``?? ''`` 之后不会走到 None）。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, dict):
        return "[object Object]"
    return str(value)


def classify_failure(error: Any) -> str:
    """把一次请求失败归类（上游 1791）。断网 / DNS / 连接重置 / fetch 失败 都归 network。"""
    name = _js_string(error.get("name") if isinstance(error, dict) else getattr(error, "name", None))
    if isinstance(error, dict):
        message = error.get("message")
        message = _js_string(message) if message is not None else _js_string(error)
    else:
        message = _js_string(getattr(error, "message", None) if getattr(error, "message", None) is not None else error)
    text = f"{name} {message}".lower()
    if "abort" in text:
        return "aborted"
    if "timeout" in text or "timed out" in text or "etimedout" in text or "deadline" in text:
        return "timeout"
    if (
        "enotfound" in text
        or "econnreset" in text
        or "econnrefused" in text
        or "eai_again" in text
        or "fetch failed" in text
        or "network" in text
        or "socket" in text
        or "dns" in text
    ):
        return "network"
    return "error"


def classify_request_error(payload: Any) -> str:
    """按失败描述归类（上游 1813）；拿不到细节时按 network（上游的实证选择）。"""
    raw = payload.get("failure") if isinstance(payload, dict) and "failure" in payload else payload
    try:
        text = json.dumps({} if raw is None else raw, ensure_ascii=False, separators=(",", ":")).lower()
    except (TypeError, ValueError):
        text = _js_string(raw).lower()
    if not text or text == "{}" or text == "null":
        return "network"
    if "abort" in text:
        return "aborted"
    if "timeout" in text or "timed out" in text or "timedout" in text or "deadline" in text:
        return "timeout"
    if (
        "enotfound" in text
        or "econnreset" in text
        or "econnrefused" in text
        or "eai_again" in text
        or "fetch failed" in text
        or "network" in text
        or "socket" in text
        or "dns" in text
    ):
        return "network"
    if "error" in text or "fail" in text or "overload" in text or "5xx" in text:
        return "provider-error"
    return "network"


# ── 缺口形状与文案（上游 1850–1892）────────────────────────────────────


def is_gap_shape(value: Any) -> bool:
    """``{summary: string}`` 就算一条缺口。"""
    return isinstance(value, dict) and isinstance(value.get("summary"), str)


def _random_gap_id() -> str:
    """上游 ``gap-${Math.random().toString(36).slice(2, 10)}``。"""
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    return "gap-" + "".join(random.choice(alphabet) for _ in range(8))


def normalize_gap(gap: dict[str, Any], *, now: str | None = None) -> dict[str, Any]:
    """把一条缺口洗成落盘形状（上游 1854）。

    两处与 JS 的刻意对齐：
      * ``paused_ms`` / ``closed_by`` 只在有意义时才写 —— 字段是有代价的。
      * 上游 JSON 序列化会丢掉 ``source: undefined``，所以这里也不写这个键。
    """
    paused = max(0, math.trunc(_num(gap.get("paused_ms"))))
    out: dict[str, Any] = {
        "id": gap["id"] if isinstance(gap.get("id"), str) else _random_gap_id(),
        "summary": js_slice(_js_string(gap.get("summary")), 0, 200),
        "status": "resolved" if gap.get("status") == "resolved" else "open",
        "tension": clamp(_num(gap.get("tension"))),
        "created_at": gap["created_at"]
        if isinstance(gap.get("created_at"), str)
        else (now or _now_iso()),
        "relief": max(0, _num(gap.get("relief"))),
    }
    if paused > 0:
        out["paused_ms"] = paused
    if isinstance(gap.get("source"), str):
        out["source"] = gap["source"]
    out["resolved_at"] = gap["resolved_at"] if isinstance(gap.get("resolved_at"), str) else None
    if isinstance(gap.get("closed_by"), str) and gap["closed_by"]:
        out["closed_by"] = gap["closed_by"]
    return out


def _num(value: Any) -> float:
    """``Number(value) || 0``：非有限数当 0。"""
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)):
        return 0 if (isinstance(value, float) and not math.isfinite(value)) else value
    try:
        parsed = float(str(value).strip()) if str(value).strip() else 0
    except (TypeError, ValueError):
        return 0
    return 0 if not math.isfinite(parsed) else parsed


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{datetime.now(UTC).microsecond // 1000:03d}Z"


def failure_gap_summary(reason: str, override: str | None = None) -> str:
    """失败缺口的文案（上游 1878）：本地失败模型自己不知道，必须由我们写进池子。"""
    if override and override.strip():
        return override.strip()
    return {
        "network": "因为网络中断，我无法完成主人的任务（或无法连接外部世界）",
        "timeout": "因为连接超时，我无法完成主人的任务（或无法连接外部世界）",
        "aborted": "这次请求被中断了，我没能完成主人的任务",
        "provider-error": "模型服务返回了错误，我没能完成主人的任务",
    }.get(reason, "一次模型调用失败了，我没能完成主人的任务")
