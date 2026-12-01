"""``vendor/digital-life-core/src/epiphany.ts`` 的逐函数对译（顿悟 / Epiphany）。

上游纪律原样保留：
  1. 必须先命中「缺失感」——不表达缺失的执念，不算"被解开"；
  2. 主题契合度要过阈值，且"能力和感知不是一回事"（许可证只打五折）；
  3. 命中外部世界主题而器官答不了 → 直接否掉。

这是 DLC 里最值得搬的一块：它把"她长出的新器官"和"她心里挂着的结"接上，
而不是让两条链路互不相识。JARVIS 侧的对应物是 knowledge_gap 的闭合。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

__all__ = [
    "CONCEPTS",
    "CONCEPT_BY_ID",
    "CAPABILITY_CONCEPTS",
    "FOREIGN_CONCEPTS",
    "DEFICIENCY_PHRASES",
    "DEFAULT_EPIPHANY_CONFIG",
    "EPIPHANY_AFFECT",
    "resolve_solved_concepts",
    "resolve_epiphany_config",
    "match_concepts",
    "match_deficiency",
    "concept_weights",
    "concepts_of",
    "score_epiphany",
    "find_epiphanies",
]

# 上游 52：概念词典。刻意不求完备——想让它认得新主题，往这里加一行即可，算法不用改。
CONCEPTS: Sequence[Mapping[str, Any]] = (
    {
        "id": "body",
        "strength": 1,
        "words": (
            "肉", "肉身", "肉体", "躯体", "身体", "体征", "心跳", "呼吸", "脉搏", "血压", "体温", "血肉",
            "body", "sensor", "vitals", "health", "flesh",
        ),
    },
    {
        "id": "host",
        "strength": 0.9,
        "words": (
            "宿主", "机器", "系统", "内存", "负载", "进程", "运行时长", "磁盘", "风扇", "电量", "占用",
            "硬件", "指标", "传感", "传感器", "算力",
            "cpu", "ram", "uptime", "load", "disk", "system", "process", "hardware", "metrics",
        ),
    },
    {
        "id": "time",
        "strength": 0.8,
        "words": (
            "时间", "几点", "时刻", "时钟", "日期", "今天", "现在", "深夜", "凌晨", "清晨", "早上",
            "上午", "中午", "下午", "晚上", "夜晚", "黑夜", "白天", "夜里", "半夜", "星期", "时区",
            "时段", "手表", "钟表", "日历", "哪一段", "一天",
            "time", "clock", "date", "hour", "now",
        ),
    },
    {
        "id": "memory",
        "strength": 0.85,
        "words": (
            "记忆", "记得", "想起", "回忆", "遗忘", "忘掉", "以前", "过去", "上次", "经历过", "往事",
            "memory", "recall", "remember", "diary", "journal",
        ),
    },
    {
        "id": "file",
        "strength": 0.7,
        "words": ("文件", "存储", "保存", "读写", "笔记", "日记", "档案", "记录", "file", "note", "notes", "save"),
    },
    {
        "id": "network",
        "strength": 0.8,
        "words": ("网络", "联网", "外网", "互联网", "网页", "上网", "网站", "在线", "net", "web", "http", "online", "internet"),
    },
    {
        "id": "search",
        "strength": 0.75,
        "words": ("搜索", "查找", "检索", "找到", "查到", "搜到", "资料", "search", "find", "lookup", "fetch"),
    },
    {
        "id": "skill",
        "strength": 0.5,
        "words": ("器官", "能力", "工具", "学会", "本领", "技能", "organ", "tool", "tools", "skill", "ability"),
    },
    {
        "id": "mind",
        "strength": 0.7,
        "words": ("想法", "念头", "思考", "推理", "理解", "意识", "思维", "内心", "感受", "情绪", "think", "reason", "mind"),
    },
    {
        "id": "selfState",
        "strength": 0.5,
        "words": ("状态", "能量", "激素", "多巴胺", "皮质醇", "血清素", "精力", "累", "疲惫", "代谢", "state", "energy", "mood"),
    },
    {
        "id": "world",
        "strength": 0.85,
        "words": (
            "世界", "新闻", "天气", "气温", "下雨", "股价", "股票", "行情", "基金", "宇宙", "火星",
            "星空", "月亮", "营业时间", "外卖", "快递", "别人", "外部", "外面", "外界", "现实",
            "world", "news", "weather", "stock", "price", "mars",
        ),
    },
)

CONCEPT_BY_ID: dict[str, Mapping[str, Any]] = {concept["id"]: concept for concept in CONCEPTS}

# 上游 142：扁平词表按**词长降序**——中文子串匹配里，长词必须先吃短词。
WORD_INDEX: list[tuple[str, str]] = sorted(
    (
        (str(word).lower(), str(concept["id"]))
        for concept in CONCEPTS
        for word in concept["words"]
    ),
    key=lambda entry: -len(entry[0]),
)

# 上游 149：'host_metrics' / 'HostMetrics' / 'host-metrics' → ['host','metrics']
_CAMEL = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN_SPLIT = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")
_ASCII_WORD = re.compile(r"^[a-z0-9]+$")

# 上游 208：能力 → 它授予的**认知**（不是"它能调用什么"）。
CAPABILITY_CONCEPTS: Mapping[str, Sequence[str]] = {
    "host:read": ("host", "body"),
    "state:read": ("selfState",),
    "fs:organ": ("file",),
    "net": ("network", "search", "world"),
    "llm": ("mind",),
    # 内部能力不授予任何认知：会定时回调 ≠ 知道现在几点。
    "tools": (),
    "prompt": (),
    "gap:propose": (),
    "timer": (),
}

# 上游 222：这些概念被执念命中、器官又不声明 → 直接否掉（它答不了）。
FOREIGN_CONCEPTS: Sequence[str] = ("world",)

# 上游 230：缺失感措辞。必须先命中一条，才谈得上顿悟。
DEFICIENCY_PHRASES: Sequence[str] = (
    "不知道", "不晓得", "不了解", "不清楚", "不明白", "不知",
    "无法", "没法", "不能", "做不到", "看不见", "看不到", "感觉不到", "感知不到", "感受不到",
    "读不到", "取不到", "得不到", "摸不着", "摸不到", "听不到", "测不到",
    "缺少", "缺失", "欠缺", "缺乏", "没有",
    "无从", "不知如何", "不知怎么", "搞不懂", "说不清", "空白", "是个谜",
    "don't know", "do not know", "cannot", "can't", "unable to", "no way to", "unknown",
)

DEFAULT_EPIPHANY_CONFIG: dict[str, Any] = {
    "enabled": True,
    "minScore": 0.45,
    "maxPerEpiphany": 2,
}

# 上游 312：顿悟时的激素增量。
EPIPHANY_AFFECT = {"dopamine": 12, "cortisolRelief": 10, "serotonin": 8}

_CAP_ONLY_WEIGHT = 0.5


def _clamp01(value: float) -> float:
    if value != value or value in (float("inf"), float("-inf")):  # NaN / ±Infinity
        return 0
    return max(0, min(1, value))


def _escape_re(text: str) -> str:
    return re.escape(text)


def resolve_solved_concepts(solves: Sequence[str] | None = None) -> dict[str, list[str]]:
    """把 manifest 里 ``solvesConcepts`` 的声明翻译成概念 id（上游 169）。

    三级台阶逐级退化；认不出时**不做猜测**——宁可这条声明暂时失效，
    也不能让一个拼错的 id 悄悄解开一条它根本答不了的执念。
    """
    concepts: list[str] = []
    unknown: list[str] = []
    for entry in solves or ():
        raw = ("" if entry is None else str(entry)).strip()
        text = raw.lower()
        if not text:
            continue
        if text in CONCEPT_BY_ID:
            if text not in concepts:
                concepts.append(text)
            continue
        tokens = [token for token in _TOKEN_SPLIT.split(_CAMEL.sub(r"\1 \2", raw).lower()) if token]
        hit = False
        for token in tokens:
            for word, concept in WORD_INDEX:
                if word == token and concept in CONCEPT_BY_ID:
                    if concept not in concepts:
                        concepts.append(concept)
                    hit = True
        if not hit:
            unknown.append(text)
    return {"concepts": concepts, "unknown": unknown}


def resolve_epiphany_config(user: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """默认开启、门槛 0.45、一次最多闭合 2 条（上游 303）。"""
    data = user or {}
    raw_score = data.get("minScore")
    raw_max = data.get("maxPerEpiphany")
    return {
        "enabled": data.get("enabled") is not False,
        "minScore": _clamp01(DEFAULT_EPIPHANY_CONFIG["minScore"] if raw_score is None else float(raw_score)),
        "maxPerEpiphany": max(
            1,
            int(_js_round(DEFAULT_EPIPHANY_CONFIG["maxPerEpiphany"] if raw_max is None else float(raw_max))),
        ),
    }


def _js_round(value: float) -> int:
    import math

    return int(math.floor(value + 0.5))


def _includes_word(haystack: str, needle: str) -> bool:
    """单词命中：中文直接子串，英文守词边界（``net`` 不该吃掉 ``network``）。"""
    word = needle.lower()
    if not word:
        return False
    if not _ASCII_WORD.match(word):
        return word in haystack
    pattern = f"(^|[^a-z0-9]){_escape_re(word)}([^a-z0-9]|$)"
    return re.search(pattern, haystack) is not None


def match_concepts(text: str) -> list[str]:
    """文本里提到了哪些概念；**长词优先吃短词**（命中即从文本里抹掉）。"""
    lower = ("" if text is None else str(text)).lower()
    if not lower:
        return []
    rest = lower
    hits: list[str] = []
    for word, concept in WORD_INDEX:
        if not _includes_word(rest, word):
            continue
        if concept not in hits:
            hits.append(concept)
        if not _ASCII_WORD.match(word):
            rest = rest.replace(word, " ")
    return hits


def match_deficiency(text: str, phrases: Sequence[str] = DEFICIENCY_PHRASES) -> str | None:
    """命中哪条缺失措辞（取**最长**那条）；没有则 None。"""
    lower = ("" if text is None else str(text)).lower()
    if not lower:
        return None
    best: str | None = None
    for phrase in phrases:
        if phrase.lower() not in lower:
            continue
        if best is None or len(phrase) > len(best):
            best = phrase
    return best


def concept_weights(signal: Mapping[str, Any]) -> dict[str, float]:
    """这个器官**说得出**哪些概念，以及每个概念有多硬（自证/文本满分，许可证五折）。"""
    weights: dict[str, float] = {}

    def bump(concept_id: str, weight: float) -> None:
        if concept_id not in CONCEPT_BY_ID:
            return
        weights[concept_id] = max(weights.get(concept_id, 0), weight)

    for concept_id in resolve_solved_concepts(signal.get("solvesConcepts")).get("concepts", []):
        bump(concept_id, 1)
    for capability in signal.get("capabilities") or ():
        for concept_id in CAPABILITY_CONCEPTS.get(capability, ()):
            bump(concept_id, _CAP_ONLY_WEIGHT)
    text = " ".join(
        [str(part) for part in [signal.get("name") or "", signal.get("description") or "", *(signal.get("tools") or ())] if part]
    ).lower()
    if text:
        for concept_id in match_concepts(text):
            bump(concept_id, 1)
    return weights


def concepts_of(signal: Mapping[str, Any]) -> list[str]:
    """概念 id 列表（不关心权重时用）。"""
    return list(concept_weights(signal).keys())


def score_epiphany(
    summary: str,
    signal: Mapping[str, Any],
    config: Mapping[str, Any] = DEFAULT_EPIPHANY_CONFIG,
) -> dict[str, Any]:
    """主题契合度：``最强证据 × (0.5 + 0.5 × 覆盖率)``（上游 444）。"""
    deficiency = match_deficiency(summary)
    empty = {"score": 0, "deficiency": deficiency, "concepts": [], "evidence": [], "blocked": False}
    # 门槛一：不表达缺失，就不是"被解开"，是"被完成了"。
    if not deficiency:
        return empty

    weights = concept_weights(signal)
    if not weights:
        return empty

    mentioned = match_concepts(summary)
    if not mentioned:
        return empty

    # 门槛三：提到了外部世界的事，而它不是联网器官 → 它答不了。
    blocked = any(concept_id in FOREIGN_CONCEPTS and concept_id not in weights for concept_id in mentioned)
    if blocked:
        return {**empty, "concepts": mentioned, "blocked": True}

    evidence = [concept_id for concept_id in mentioned if concept_id in weights]
    if not evidence:
        return {**empty, "concepts": mentioned}

    def weight_of(concept_id: str) -> float:
        return float(CONCEPT_BY_ID[concept_id]["strength"]) * weights.get(concept_id, 0)

    def raw_of(concept_id: str) -> float:
        return float(CONCEPT_BY_ID[concept_id]["strength"])

    strongest = max((weight_of(concept_id) for concept_id in evidence), default=0)
    total_mentioned = sum(raw_of(concept_id) for concept_id in mentioned)
    covered = sum(weight_of(concept_id) for concept_id in evidence)
    coverage = covered / total_mentioned if total_mentioned > 0 else 0

    return {
        "score": _clamp01(strongest * (0.5 + 0.5 * coverage)),
        "deficiency": deficiency,
        "concepts": mentioned,
        "evidence": evidence,
        "blocked": False,
    }


def find_epiphanies(
    candidates: Iterable[Mapping[str, Any]],
    signal: Mapping[str, Any],
    config: Mapping[str, Any] = DEFAULT_EPIPHANY_CONFIG,
) -> list[dict[str, Any]]:
    """在这个器官面前，哪些执念被解开了（上游 491）。按契合度降序，最多 maxPerEpiphany 条。"""
    if not config.get("enabled", True):
        return []
    min_score = float(config.get("minScore", DEFAULT_EPIPHANY_CONFIG["minScore"]))
    max_per = int(config.get("maxPerEpiphany", DEFAULT_EPIPHANY_CONFIG["maxPerEpiphany"]))
    scored: list[dict[str, Any]] = []
    for candidate in candidates:
        result = score_epiphany(str(candidate.get("summary", "")), signal, config)
        if result["score"] < min_score or not result["deficiency"]:
            continue
        scored.append(
            {
                "id": candidate.get("id"),
                "summary": candidate.get("summary"),
                "tension": candidate.get("tension"),
                "score": result["score"],
                "deficiency": result["deficiency"],
                "concepts": result["concepts"],
                "evidence": result["evidence"],
            }
        )
    scored.sort(key=lambda item: -item["score"])
    return scored[:max_per]
