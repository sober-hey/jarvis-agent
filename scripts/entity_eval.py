#!/usr/bin/env python3
"""中文实体抽取三方对比评测：GLiNER / 蒸馏器本体 / ds-flash 直抽。

设计约束（对应 docs/reports/SELFDEV_gliner_eval.md）：
- 同一份金标集（tests/data/entity_gold_zh.jsonl）上跑三种抽取器，标签统一成
  person/title/location/org/time/event 六个规范标签。
- 任何一方不可用（没装 GLiNER、没有模型 key、没有产品数据根）都必须显式报
  "跳过（原因）"，绝不以 0 分计入对比，也不参与判定。
- 打分同时给"严格"（文本归一后必须完全相等）和"宽松"（互相包含即算命中，
  仅作诊断，不进判定）两种口径。
- 时延按句统计（中位数/p95），并记录模型加载耗时与进程峰值 RSS。

运行（引擎 venv，需要能 import packaging/ 下的模块）：
    cd /opt/jarvis-dev
    PYTHONPATH=packaging /opt/jarvis/packaging/runtime/engine-venv/bin/python3 \
        scripts/entity_eval.py --json-out /tmp/entity_eval.json

只跑 GLiNER（无 key 的离线机器）：
    ... scripts/entity_eval.py --predictors gliner
"""

from __future__ import annotations

import argparse
import json
import resource
import statistics
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
PACKAGING = REPO / "packaging"
if str(PACKAGING) not in sys.path:
    sys.path.insert(0, str(PACKAGING))

GOLD_PATH = REPO / "tests" / "data" / "entity_gold_zh.jsonl"

# 规范标签：GLiNER 的英文标签、ds-flash 的中文提示词标签都映射到这里。
LABELS = ("person", "title", "location", "org", "time", "event")
LABEL_ZH = {
    "person": "人名",
    "title": "称谓",
    "location": "地名",
    "org": "机构",
    "time": "时间",
    "event": "事件",
}

# GLiNER 生产标签 -> 规范标签。person 同时覆盖"称谓"：GLiNER 只有 person，
# 把"王老师/我妈"抽成 person 属于标签体系差异，不该罚成漏检；
# project/product/skill/habit 没有中文金标对应物，映射为空（计入未分类 FP）。
GLINER_LABEL_MAP: dict[str, tuple[str, ...]] = {
    "person": ("person", "title"),
    "organization": ("org",),
    "location": ("location",),
    "date": ("time",),
    "event": ("event",),
    "project": (),
    "product": (),
    "skill": (),
    "habit": (),
}

# 中文提示词标签（GLiNER 多语模型直接吃中文标签）-> 规范标签
GLINER_ZH_LABELS = {
    "人名": "person",
    "称谓": "title",
    "地名": "location",
    "机构": "org",
    "日期": "time",
    "事件": "event",
}

VERDICT_F1_MARGIN = 0.05
VERDICT_ONLY_CORRECT_MIN = 0.10


class Unavailable(RuntimeError):
    """抽取器在当前环境里跑不了（缺模型/缺 key/缺数据根），不是 0 分。"""


def norm(text: str) -> str:
    """归一：去掉所有空白（含全角空格）并 casefold，不做任何同义改写。"""
    return "".join(str(text).split()).casefold()


def maxrss_mb() -> float:
    # Linux 上 ru_maxrss 单位是 KB
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)


LONG_SPAN_CHARS = 8


def span_stats(preds: list[list[dict[str, Any]]]) -> dict[str, Any]:
    """抽出的实体跨度长度分布——中文抽取的主要失效模式是整句聚成一个跨度。

    金标实体的典型长度是 3 个字符（人名、地名、时间词），跨度过长意味着
    抽取器把整句/整个从句当成一个实体，下游按文本对齐时无法命中。
    """
    lengths = [len(str(item.get("text", "")).strip()) for row in preds for item in row]
    lengths = [n for n in lengths if n > 0]
    if not lengths:
        return {"count": 0, "median": None, "long_share": None, "max": None}
    ordered = sorted(lengths)
    long_count = sum(1 for n in lengths if n > LONG_SPAN_CHARS)
    return {
        "count": len(lengths),
        "median": ordered[len(ordered) // 2],
        "long_share": round(long_count / len(lengths), 4),
        "max": ordered[-1],
        "long_chars": LONG_SPAN_CHARS,
    }


# ---------------------------------------------------------------- 金标集


def load_gold(path: Path = GOLD_PATH) -> list[dict[str, Any]]:
    rows = []
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            line = line.strip()
            if not line:
                continue
            rows.append(json.loads(line))
    return rows


def validate_gold(rows: list[dict[str, Any]]) -> list[str]:
    """返回问题列表；空列表表示金标集自洽。"""
    problems: list[str] = []
    seen: set[str] = set()
    for row in rows:
        rid = row.get("id")
        if not isinstance(rid, str) or not rid:
            problems.append("每行必须有非空 id")
            continue
        if rid in seen:
            problems.append(f"{rid}: id 重复")
        seen.add(rid)
        text = row.get("text")
        if not isinstance(text, str) or not text.strip():
            problems.append(f"{rid}: text 为空")
            continue
        spans: list[tuple[int, int, str]] = []
        for entity in row.get("entities", []):
            label = entity.get("label")
            value = entity.get("text")
            if label not in LABELS:
                problems.append(f"{rid}: 非法标签 {label!r}")
                continue
            if not isinstance(value, str) or value not in text:
                problems.append(f"{rid}: 实体 {value!r} 不在原文中")
                continue
            start = text.find(value)
            spans.append((start, start + len(value), value))
        spans.sort()
        for left, right in zip(spans, spans[1:], strict=False):
            if right[0] < left[1]:
                problems.append(f"{rid}: 实体重叠 {left[2]!r} / {right[2]!r}")
    return problems


# ---------------------------------------------------------------- 对齐与打分


def _pairs(
    gold: list[dict[str, Any]], pred: list[dict[str, Any]], *, lenient: bool
) -> tuple[list[tuple[dict[str, Any], dict[str, Any]]], list[dict[str, Any]], list[dict[str, Any]]]:
    """先按归一文本严格对齐；lenient=True 时剩下的再按"互相包含"宽松对齐。"""
    gold_left = list(gold)
    pred_left = list(pred)
    matched: list[tuple[dict[str, Any], dict[str, Any]]] = []

    for gold_item in list(gold_left):
        key = norm(gold_item["text"])
        for pred_item in pred_left:
            if norm(pred_item["text"]) == key:
                matched.append((gold_item, pred_item))
                gold_left.remove(gold_item)
                pred_left.remove(pred_item)
                break

    if not lenient:
        return matched, gold_left, pred_left

    for gold_item in list(gold_left):
        key = norm(gold_item["text"])
        for pred_item in pred_left:
            other = norm(pred_item["text"])
            if other and (other in key or key in other):
                matched.append((gold_item, pred_item))
                gold_left.remove(gold_item)
                pred_left.remove(pred_item)
                break
    return matched, gold_left, pred_left


def score(
    gold: list[dict[str, Any]],
    preds: list[list[dict[str, Any]]],
    *,
    lenient: bool = False,
    label_policy: str = "strict",
) -> dict[str, Any]:
    """逐句对齐后统计 micro 精确率/召回率/F1 与每标签 F1。

    preds[i] 是第 i 句的预测实体 [{"text","label"}]，label 必须是规范标签或 None。

    label_policy:
      "strict"   —— 位置对上且标签也必须对上才算 TP（标签严格口径，诊断用）。
      "position" —— 只看文本位置，标签不参与判定（主口径）。理由：产品侧
                    （影子 compare、蒸馏器）本来就按文本比对，蒸馏器抽出的
                    偏好/模式压根没有标签；用严格口径会把它算成 0。GLiNER 也
                    没有"称谓"标签，严格口径会把体系差异罚成错。
    """
    if label_policy not in ("strict", "position"):
        raise ValueError(f"未知 label_policy: {label_policy}")
    total = {"tp": 0, "fp": 0, "fn": 0}
    per_label = {label: {"tp": 0, "fp": 0, "fn": 0, "gold": 0} for label in LABELS}
    for row, pred in zip(gold, preds, strict=False):
        gold_items = [{"text": e["text"], "label": e["label"]} for e in row.get("entities", [])]
        clean = [
            {"text": str(p.get("text", "")), "label": p.get("label")}
            for p in pred
            if str(p.get("text", "")).strip()
        ]
        for item in gold_items:
            per_label[item["label"]]["gold"] += 1
        matched, gold_left, pred_left = _pairs(gold_items, clean, lenient=lenient)
        for gold_item, pred_item in matched:
            label = gold_item["label"]
            if label_policy == "position" or pred_item.get("label") == label:
                total["tp"] += 1
                per_label[label]["tp"] += 1
            else:
                # 位置对上了但标签错（或未分类）：召回算给，精确率不给
                total["fp"] += 1
                total["fn"] += 1
                per_label[label]["fn"] += 1
                if pred_item.get("label") in per_label:
                    per_label[pred_item["label"]]["fp"] += 1
        for _ in gold_left:
            total["fn"] += 1
        for item in gold_left:
            per_label[item["label"]]["fn"] += 1
        for item in pred_left:
            total["fp"] += 1
            if item.get("label") in per_label:
                per_label[item["label"]]["fp"] += 1
    result: dict[str, Any] = {"micro": metrics(**total), "raw": total, "labels": {}}
    for label, counts in per_label.items():
        result["labels"][label] = {
            **metrics(counts["tp"], counts["fp"], counts["fn"]),
            "gold": counts["gold"],
            "raw": counts,
        }
    return result


def metrics(tp: int, fp: int, fn: int) -> dict[str, float | None]:
    """分母为 0 时返回 None（渲染成 n/a），不是 0.0。"""
    precision = tp / (tp + fp) if (tp + fp) else None
    recall = tp / (tp + fn) if (tp + fn) else None
    if precision is None or recall is None or (precision + recall) == 0:
        f1 = None if precision is None or recall is None else 0.0
    else:
        f1 = 2 * precision * recall / (precision + recall)
    return {"precision": precision, "recall": recall, "f1": f1}


# ---------------------------------------------------------------- 三个抽取器


GLINER_MAX_INPUT_CHARS = 4000  # 与 entity_extractor._MAX_INPUT_CHARS 对齐

# 同一进程里两路 GLiNER 评测只加载一次模型：模型占 2.7GB 常驻内存，加载两次会把
# 小内存机器推进 swap。缓存只在本进程内有效，不跨进程共享。
_GLINER_CACHE: dict[str, Any] = {}


def _gliner_extractor(threshold: float) -> tuple[Any, float, bool]:
    """返回 (extractor, 本次加载耗时秒, 是否复用已加载模型)。"""
    key = f"gliner:{threshold}"
    cached = _GLINER_CACHE.get(key)
    if cached is not None:
        return cached, 0.0, True
    try:
        import entity_extractor
    except Exception as exc:  # pragma: no cover - 环境相关
        raise Unavailable(f"import entity_extractor 失败: {type(exc).__name__}") from exc
    started = time.perf_counter()
    extractor = entity_extractor.GlinerExtractor(threshold=threshold)
    # 走生产同一条加载路径（GlinerExtractor._load），失败会返回 False 而不是抛异常
    if not extractor._load():
        raise Unavailable("GLiNER 模型加载失败（未安装或本地无模型缓存）")
    seconds = round(time.perf_counter() - started, 2)
    _GLINER_CACHE[key] = extractor
    return extractor, seconds, False


def _gliner_predict(
    extractor: Any, text: str, labels: tuple[str, ...], threshold: float
) -> list[dict[str, Any]] | None:
    """生产标签集直接走 extract()；自定义标签集复用同一个模型对象推理。

    GLiNER 的标签是推理入参，不是加载参数，因此换标签不需要重新加载模型。
    """
    if tuple(extractor.labels) == tuple(labels):
        return extractor.extract(text)
    try:
        bounded = text[:GLINER_MAX_INPUT_CHARS]
        raw = extractor._model.predict_entities(bounded, list(labels), threshold=threshold)
    except Exception as exc:  # pragma: no cover - 环境相关
        raise Unavailable(f"GLiNER 推理异常: {type(exc).__name__}") from exc
    return [
        {
            "text": str(e.get("text", "")),
            "label": str(e.get("label", "")),
            "score": float(e.get("score", 0.0)),
        }
        for e in (raw or [])
        if isinstance(e, dict)
    ]


def predictor_gliner(
    gold: list[dict[str, Any]], *, threshold: float, zh_labels: bool
) -> dict[str, Any]:
    """GLiNER：用生产同款 entity_extractor.GlinerExtractor 与标签集。"""
    try:
        import entity_extractor
    except Exception as exc:  # pragma: no cover - 环境相关
        raise Unavailable(f"import entity_extractor 失败: {type(exc).__name__}") from exc
    labels = tuple(GLINER_ZH_LABELS) if zh_labels else tuple(entity_extractor._DEFAULT_LABELS)
    extractor, load_seconds, reused = _gliner_extractor(threshold)
    preds: list[list[dict[str, Any]]] = []
    latencies: list[float] = []
    for row in gold:
        started = time.perf_counter()
        found = _gliner_predict(extractor, row["text"], labels, threshold)
        latencies.append(time.perf_counter() - started)
        if found is None:
            raise Unavailable("GLiNER 推理返回 None（模型不可用）")
        mapped = []
        for item in found:
            raw = item["label"]
            if zh_labels:
                label = GLINER_ZH_LABELS.get(raw)
            else:
                mapped_labels = GLINER_LABEL_MAP.get(raw, ())
                label = mapped_labels[0] if mapped_labels else None
            mapped.append({"text": item["text"], "label": label, "raw_label": raw})
        preds.append(mapped)
    return {
        "preds": preds,
        "latencies": latencies,
        "load_seconds": load_seconds,
        "model_reused": reused,
        "maxrss_mb": maxrss_mb(),
        "span_stats": span_stats(preds),
        "labels": list(labels),
    }


def _model_route(data_root: Path) -> Callable[[str], str]:
    """产品现有的模型调用路径：distillation_model -> chat_entry/ModelApiExecutor。"""
    try:
        from memory_distiller import distillation_model
    except Exception as exc:  # pragma: no cover
        raise Unavailable(f"import memory_distiller 失败: {type(exc).__name__}") from exc
    if not data_root or not Path(data_root).is_dir():
        raise Unavailable(f"产品数据根不存在: {data_root}")

    def call(prompt: str) -> str:
        try:
            return distillation_model(Path(data_root), prompt)
        except RuntimeError as exc:
            raise Unavailable(f"{exc}（模型路由不可用或未配置 key）") from exc

    return call


DISTILLER_PROMPT_LIMIT = 512


def predictor_distiller(
    gold: list[dict[str, Any]], *, data_root: Path, model_call: Callable[[str], str]
) -> dict[str, Any]:
    """蒸馏器本体：复用 MemoryDistiller 的真实 prompt / 真实校验，抽实体不落盘。

    实体口径与影子链路 entity_extractor.shadow_run 的 current_entities 一致：
    preferences 的 key+value、hypotheses 的 claim。
    """
    try:
        import memory_distiller as md
    except Exception as exc:  # pragma: no cover
        raise Unavailable(f"import memory_distiller 失败: {type(exc).__name__}") from exc
    from context_limits import CHAT_CONTEXT_BYTE_LIMIT

    distiller = md.MemoryDistiller(Path(data_root), None, None)
    prefix = md.PROMPT + "\nOBSERVATIONS_JSON:\n"
    budget = CHAT_CONTEXT_BYTE_LIMIT - len(md.STRICT_JSON_SUFFIX.encode("utf-8"))
    preds: list[list[dict[str, Any]]] = []
    latencies: list[float] = []
    for row in gold:
        rows = [
            {
                "id": "eval-1",
                "category": "thought",
                "source": "eval",
                "payload": {"text": row["text"]},
            }
        ]
        prompt, _batch = distiller._batch_prompts(rows, prefix, budget)[0]
        started = time.perf_counter()
        text = model_call(prompt)
        latencies.append(time.perf_counter() - started)
        try:
            parsed = distiller._validated(md.parse_model_json(text), rows)
        except ValueError as exc:
            raise Unavailable(f"蒸馏器输出未通过生产校验: {exc}") from exc
        items: list[dict[str, Any]] = []
        # 与影子链路 current_entities 口径一致：preferences/patterns 的 key 与
        # value，加 hypotheses 的 claim（见 memory_distiller.py 的 shadow 调用点）。
        for kind in ("preferences", "patterns"):
            for item in parsed.get(kind, []):
                for key in ("key", "value"):
                    value = item.get(key)
                    if isinstance(value, str) and value.strip():
                        items.append({"text": value, "label": None})
        for item in parsed.get("hypotheses", []):
            value = item.get("claim")
            if isinstance(value, str) and value.strip():
                items.append({"text": value, "label": None})
        preds.append(items)
    return {
        "preds": preds,
        "latencies": latencies,
        "load_seconds": 0.0,
        "maxrss_mb": maxrss_mb(),
        "span_stats": span_stats(preds),
    }


DSFLASH_PROMPT = """你是实体抽取器。从下面这句话里抽出实体，按给定标签分类。

标签只能是：{labels}
- 人名：真实姓名，如 测试者、王建国
- 称谓：对人的称呼或关系，如 王老师、我妈、二舅、李校长
- 地名：行政区、地点，如 甘肃天水、秦州区、兰州、阿克苏拜城县
- 机构：单位、学校、医院、部门，如 天水一中、市医院、项目部
- 时间：任何时间点或时段，如 周三、下周三上午九点、下个月、明年三月、三天
- 事件：活动或事项，如 考试、入职、体检、开会、出差、毕业

要求：
1. 实体文本必须是原句里的连续片段，逐字照抄，不要改写、不要加引号。
2. 一句话可以没有实体，返回空数组。
3. 只返回 JSON：{{"entities": [{{"text": "...", "label": "..."}}]}}

句子：{sentence}
"""


def predictor_dsflash(
    gold: list[dict[str, Any]], *, model_call: Callable[[str], str]
) -> dict[str, Any]:
    """ds-flash 直抽：同一个产品模型路由，独立的中文 NER 提示词。"""
    import memory_distiller as md

    labels = "、".join(f"{LABEL_ZH[name]}" for name in LABELS)
    preds: list[list[dict[str, Any]]] = []
    latencies: list[float] = []
    for row in gold:
        prompt = DSFLASH_PROMPT.format(labels=labels, sentence=row["text"])
        started = time.perf_counter()
        text = model_call(prompt)
        latencies.append(time.perf_counter() - started)
        try:
            parsed = md.parse_model_json(text)
        except ValueError as exc:
            raise Unavailable(f"ds-flash 输出不是合法 JSON: {exc}") from exc
        raw = parsed.get("entities", []) if isinstance(parsed, dict) else []
        if not isinstance(raw, list):
            raise Unavailable("ds-flash 输出缺少 entities 数组")
        zh_to_canon = {value: key for key, value in LABEL_ZH.items()}
        items = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            text_value = item.get("text")
            label_value = item.get("label")
            if not isinstance(text_value, str) or not text_value.strip():
                continue
            if label_value in LABELS:
                label = label_value
            else:
                label = zh_to_canon.get(str(label_value))
            items.append({"text": text_value, "label": label})
        preds.append(items)
    return {
        "preds": preds,
        "latencies": latencies,
        "load_seconds": 0.0,
        "maxrss_mb": maxrss_mb(),
        "span_stats": span_stats(preds),
    }


# ---------------------------------------------------------------- 判定


def only_correct_rate(
    gold: list[dict[str, Any]],
    contender: list[list[dict[str, Any]]],
    baseline: list[list[dict[str, Any]]],
) -> dict[str, Any]:
    """contender 独有（baseline 没抽到）的实体里，正确（文本命中金标）的比例。

    只看 GLiNER 独有的部分：既不是重复劳动，也是它唯一能贡献增量的地方。
    "正确"按文本命中金标、不看标签，避免被标签体系差异扭曲。
    """
    only = correct = 0
    samples: list[dict[str, Any]] = []
    for row, mine, theirs in zip(gold, contender, baseline, strict=False):
        gold_texts = {norm(e["text"]) for e in row.get("entities", [])}
        their_texts = {norm(p.get("text", "")) for p in theirs}
        for item in mine:
            key = norm(item.get("text", ""))
            if not key or key in their_texts:
                continue
            only += 1
            ok = key in gold_texts
            correct += 1 if ok else 0
            if len(samples) < 20:
                samples.append({"text": item.get("text", ""), "correct": ok})
    rate = (correct / only) if only else None
    return {"only": only, "correct": correct, "rate": rate, "samples": samples}


def judge(
    gliner_f1: float | None,
    dsflash_f1: float | None,
    only: dict[str, Any] | None,
) -> dict[str, Any]:
    """判定规则写死在这里，报告里同步抄一份。

    保留条件（两条同时满足）：
      1. 中文 F1（主口径：文本位置，标签无关）>= ds-flash 同口径 F1 - 0.05
      2. GLiNER 独有（蒸馏器没抽到）的实体里正确比例 >= 10%
         —— 线上 ledger 只存哈希算不出正确性，因此这一条用金标集上的
            gliner_only_correct_rate 度量，线上数据只提供数量与重叠。
    任一缺失/不可用 -> 数据不足，不下结论。
    """
    if gliner_f1 is None or dsflash_f1 is None:
        return {
            "decision": "数据不足",
            "reason": "GLiNER 或 ds-flash 的有效 F1 缺失（可能被跳过），不参与判定",
            "checks": {},
        }
    gate_f1 = gliner_f1 >= dsflash_f1 - VERDICT_F1_MARGIN
    rate = (only or {}).get("rate")
    gate_only = rate is not None and rate >= VERDICT_ONLY_CORRECT_MIN
    checks = {
        "f1_margin": {
            "pass": gate_f1,
            "gliner_f1": round(gliner_f1, 4),
            "dsflash_f1": round(dsflash_f1, 4),
            "threshold": round(dsflash_f1 - VERDICT_F1_MARGIN, 4),
        },
        "only_correct": {
            "pass": gate_only,
            "rate": None if rate is None else round(rate, 4),
            "threshold": VERDICT_ONLY_CORRECT_MIN,
        },
    }
    if gate_f1 and gate_only:
        return {"decision": "保留", "reason": "两条门槛都过", "checks": checks}
    failed = []
    if not gate_f1:
        failed.append(f"F1 低于 ds-flash-{VERDICT_F1_MARGIN}")
    if not gate_only:
        failed.append("独有正确实体比例低于 10% 或无数据")
    return {"decision": "建议卸载", "reason": "；".join(failed), "checks": checks}


# ---------------------------------------------------------------- 渲染


def _fmt(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.3f}"


def _mean_span(gold: list[dict[str, Any]]) -> float | None:
    lengths = [len(str(ent.get("text", ""))) for row in gold for ent in row.get("entities", [])]
    lengths = [n for n in lengths if n > 0]
    return round(sum(lengths) / len(lengths), 2) if lengths else None


def _latency(values: list[float]) -> tuple[str, str]:
    if not values:
        return "n/a", "n/a"
    ordered = sorted(values)
    p95 = ordered[min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))]
    return f"{statistics.median(ordered):.3f}s", f"{p95:.3f}s"


def render_markdown(result: dict[str, Any]) -> str:
    lines = ["## 三方对比（中文金标集，主口径 = 文本位置命中，标签不参与）", ""]
    header = "| 抽取器 | 状态 | 精确率 | 召回率 | F1 | 时延中位 | 时延 p95 | 加载 | 进程峰值 RSS |"
    lines += [header, "|" + "---|" * 8]
    for name, block in result["predictors"].items():
        if block["status"] != "ok":
            lines.append(f"| {name} | 跳过（{block['reason']}） | - | - | - | - | - | - | - |")
            continue
        micro = block["position"]["micro"]
        median, p95 = _latency(block["latencies"])
        lines.append(
            f"| {name} | ok | {_fmt(micro['precision'])} | {_fmt(micro['recall'])} | "
            f"{_fmt(micro['f1'])} | {median} | {p95} | {block['load_seconds']}s | "
            f"{block['maxrss_mb']}MB |"
        )
    lines += [
        "",
        "> 主口径 = 文本位置命中（标签不参与判定）；标签严格口径见下表，仅诊断。",
        "",
        "## 标签严格口径（诊断，不作为判定依据）",
        "",
        "| 抽取器 | 精确率 | 召回率 | F1 |",
        "|---|---|---|---|",
    ]
    for name, block in result["predictors"].items():
        if block["status"] != "ok":
            lines.append(f"| {name} | - | - | - |")
            continue
        micro = block["strict"]["micro"]
        lines.append(
            f"| {name} | {_fmt(micro['precision'])} | {_fmt(micro['recall'])} | {_fmt(micro['f1'])} |"
        )
    lines += ["", "## 分标签 F1（主口径）", ""]
    lines.append("| 抽取器 | " + " | ".join(f"{name}" for name in LABELS) + " | 金标数 |")
    lines.append("|" + "---|" * (len(LABELS) + 2))
    for name, block in result["predictors"].items():
        if block["status"] != "ok":
            lines.append(f"| {name} | " + " | ".join("跳过" for _ in LABELS) + " | - |")
            continue
        cells = [_fmt(block["position"]["labels"][label]["f1"]) for label in LABELS]
        gold_count = sum(block["position"]["labels"][label]["gold"] for label in LABELS)
        lines.append(f"| {name} | " + " | ".join(cells) + f" | {gold_count} |")
    lines += ["", "## 宽松匹配（互相包含即算命中，仅诊断，不进判定）", ""]
    lines.append("| 抽取器 | 精确率 | 召回率 | F1 |")
    lines.append("|---|---|---|---|")
    for name, block in result["predictors"].items():
        if block["status"] != "ok":
            continue
        micro = block["lenient"]["micro"]
        lines.append(
            f"| {name} | {_fmt(micro['precision'])} | {_fmt(micro['recall'])} | {_fmt(micro['f1'])} |"
        )
    lines += [
        "",
        f"## 跨度长度诊断（金标实体平均 {result.get('gold_spans_mean')} 字符）",
        "",
        "中文抽取的主要失效模式是把整个从句聚成一个跨度（如「测试者住在甘肃天水」标成人名），"
        "下游按文本对齐时无法命中。",
        "",
        f"| 抽取器 | 预测跨度数 | 中位长度 | >{LONG_SPAN_CHARS} 字符占比 | 最长 |",
        "|---|---|---|---|---|",
    ]
    for name, block in result["predictors"].items():
        if block["status"] != "ok":
            continue
        stats = block.get("span_stats") or {}
        lines.append(
            f"| {name} | {stats.get('count')} | {stats.get('median')} | "
            f"{_fmt(stats.get('long_share'))} | {stats.get('max')} |"
        )
    lines += ["", "## 判定", ""]
    verdict = result["verdict"]
    lines.append(f"- 结论：**{verdict['decision']}**（{verdict['reason']}）")
    checks = verdict.get("checks") or {}
    if checks:
        margin = checks["f1_margin"]
        only = checks["only_correct"]
        lines.append(
            f"- 门槛 1（F1 ≥ ds-flash F1 − {VERDICT_F1_MARGIN}）："
            f"GLiNER {margin['gliner_f1']} vs 阈值 {margin['threshold']} → "
            f"{'过' if margin['pass'] else '不过'}"
        )
        lines.append(
            f"- 门槛 2（独有正确实体 ≥ {VERDICT_ONLY_CORRECT_MIN:.0%}，"
            f"对照基线 = {result.get('gliner_only_reference') or '不可用'}）："
            f"{only['rate']} → {'过' if only['pass'] else '不过'}"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------- 主流程


def run(
    gold_path: Path,
    predictors: list[str],
    *,
    data_root: Path | None,
    threshold: float,
    with_zh_labels: bool,
) -> dict[str, Any]:
    if not predictors:
        raise SystemExit("未选择任何抽取器（--predictors 为空）")
    gold = load_gold(gold_path)
    problems = validate_gold(gold)
    if problems:
        raise SystemExit("金标集不自洽：\n" + "\n".join(problems))
    result: dict[str, Any] = {
        "gold_path": str(gold_path),
        "gold_items": len(gold),
        "gold_entities": sum(len(row.get("entities", [])) for row in gold),
        "gold_spans_mean": _mean_span(gold),
        "threshold": threshold,
        "predictors": {},
    }
    model_call: Callable[[str], str] | None = None

    def need_model() -> Callable[[str], str]:
        nonlocal model_call
        if model_call is None:
            model_call = _model_route(data_root) if data_root else None
            if model_call is None:
                raise Unavailable("未提供产品数据根（--data-root）")
        return model_call

    runners: dict[str, Callable[[], dict[str, Any]]] = {
        "gliner": lambda: predictor_gliner(gold, threshold=threshold, zh_labels=False),
        "gliner_zh": lambda: predictor_gliner(gold, threshold=threshold, zh_labels=True),
        "distiller": lambda: predictor_distiller(
            gold, data_root=data_root, model_call=need_model()
        ),
        "dsflash": lambda: predictor_dsflash(gold, model_call=need_model()),
    }
    for name in predictors:
        runner = runners.get(name)
        if runner is None:
            raise SystemExit(f"未知抽取器: {name}")
        try:
            raw = runner()
        except Unavailable as exc:
            result["predictors"][name] = {"status": "skipped", "reason": str(exc)}
            continue
        except Exception as exc:  # 环境级失败同样按跳过处理，但保留类型名
            result["predictors"][name] = {
                "status": "skipped",
                "reason": f"{type(exc).__name__}: {exc}",
            }
            continue
        result["predictors"][name] = {
            "status": "ok",
            # position = 主口径（文本位置），strict = 标签严格口径（诊断）
            "position": score(gold, raw["preds"], label_policy="position"),
            "strict": score(gold, raw["preds"]),
            "lenient": score(gold, raw["preds"], lenient=True, label_policy="position"),
            "latencies": raw["latencies"],
            "load_seconds": raw["load_seconds"],
            "maxrss_mb": raw["maxrss_mb"],
            "preds": raw["preds"],
            "span_stats": raw.get("span_stats"),
            **({"labels": raw["labels"]} if "labels" in raw else {}),
        }

    gliner = result["predictors"].get("gliner", {})
    dsflash = result["predictors"].get("dsflash", {})
    only = None
    # 对照基线优先用生产里的蒸馏器；蒸馏器拿不到路由时退回 ds-flash（拟替代方案），
    # 并记下用的是谁，报告里必须写明，避免读者误以为口径一致。
    reference = None
    for candidate in ("distiller", "dsflash"):
        block = result["predictors"].get(candidate, {})
        if block.get("status") == "ok":
            reference = candidate
            break
    if gliner.get("status") == "ok" and reference is not None:
        only = only_correct_rate(gold, gliner["preds"], result["predictors"][reference]["preds"])
        result["gliner_only"] = only
        result["gliner_only_reference"] = reference
    result["verdict"] = judge(
        gliner["position"]["micro"]["f1"] if gliner.get("status") == "ok" else None,
        dsflash["position"]["micro"]["f1"] if dsflash.get("status") == "ok" else None,
        only,
    )
    result["markdown"] = render_markdown(result)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="中文实体抽取三方对比评测")
    parser.add_argument("--gold", type=Path, default=GOLD_PATH)
    parser.add_argument(
        "--predictors",
        default="gliner,distiller,dsflash",
        help="逗号分隔：gliner,gliner_zh,distiller,dsflash",
    )
    parser.add_argument(
        "--data-root", type=Path, default=None, help="产品数据根（含 mind.db 的目录）"
    )
    parser.add_argument("--threshold", type=float, default=0.5)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--markdown-out", type=Path, default=None)
    parser.add_argument("--only-zh-labels", action="store_true", help="只跑 GLiNER 中文标签变体")
    args = parser.parse_args(argv)

    names = [name.strip() for name in args.predictors.split(",") if name.strip()]
    if args.only_zh_labels:
        names = ["gliner_zh"]
    result = run(
        args.gold,
        names,
        data_root=args.data_root,
        threshold=args.threshold,
        with_zh_labels="gliner_zh" in names,
    )
    print(result["markdown"])
    if args.json_out:
        slim = json.loads(json.dumps(result, ensure_ascii=False))
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(slim, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nJSON: {args.json_out}")
    if args.markdown_out:
        args.markdown_out.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_out.write_text(result["markdown"], encoding="utf-8")
        print(f"Markdown: {args.markdown_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
