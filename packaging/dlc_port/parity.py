"""对拍装置：同一批输入，node 跑上游原文、python 跑对译，逐字段比。

三条设计约束：

1. **答案必须来自上游代码本身**。node 端用的是 ``node_oracle.mjs``，它按行号从
   ``vendor/digital-life-core/index.ts`` 切出区段后直接执行，不重写逻辑。
2. **回放不依赖 node**。录制下来的答案存成 ``fixtures/recorded.jsonl``；
   没有 node 的机器也能用回放跑完整对拍，node 在场时再验"录制是否已漂移"。
3. **负控必须能红**。``run(..., mutate=...)`` 允许故意改坏一个 python 函数，
   对拍要因此报失败——否则这套装置只是自说自话。
"""

from __future__ import annotations

import json
import math
import random
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from . import affinity, chemistry, dream, epiphany, gap, json_safe, sleep, will
from .compat import js_string_sort_key

__all__ = [
    "PY_OPS",
    "NodeUnavailable",
    "run_node",
    "run_python",
    "compare",
    "run",
    "load_cases",
    "load_recorded",
    "record",
]

HERE = Path(__file__).resolve().parent
ORACLE = HERE / "node_oracle.mjs"
FIXTURES = HERE / "fixtures"


class NodeUnavailable(RuntimeError):
    """本机没有能跑上游 TS 的 node（版本过低或缺可执行文件）。"""


# ── python 端：op 名与 node_oracle.mjs 的 OPS 一一对应 ──────────────────


def _normalize_gap(args: Mapping[str, Any]) -> dict[str, Any]:
    raw = dict(args["gap"])
    out = gap.normalize_gap(raw, now="<now>")
    if not isinstance(raw.get("id"), str):
        out["id"] = "<random-gap-id>"
    if not isinstance(raw.get("created_at"), str):
        out["created_at"] = "<now>"
    return out


def _with_placeholder_id(message: dict[str, Any]) -> dict[str, Any]:
    """uuid 两边各自生成，值本身不可比；换成占位符后其余字段才可比。"""
    return {**message, "id": "<uuid>"}


def _rewrite_recall(args: Mapping[str, Any]) -> dict[str, Any] | None:
    anchors = args.get("anchors") or {}
    return affinity.rewrite_recall(
        entries=args["entries"],
        dopamine=args["dopamine"],
        cortisol=args["cortisol"],
        options=args.get("options") or affinity.DEFAULT_ATTENTION_OPTIONS,
        anchor_for=lambda entry: anchors.get(entry),
        max_chars=args["maxChars"],
        budget_chars=args.get("budgetChars"),
        min_chars=args.get("minChars"),
        rank_decay=args.get("rankDecay"),
    )


PY_OPS: dict[str, Callable[[Mapping[str, Any]], Any]] = {
    "text.stripMarkdown": lambda a: gap.strip_markdown(a["text"]),
    "text.normalizeForCompare": lambda a: gap.normalize_for_compare(a["text"]),
    "text.charBigrams": lambda a: sorted(gap.char_bigrams(a["text"]), key=js_string_sort_key),
    "text.textSimilarity": lambda a: gap.text_similarity(a["a"], a["b"]),
    "text.splitSentences": lambda a: gap.split_sentences(a["text"]),
    "text.isMeaningful": lambda a: gap.is_meaningful(a["text"]),
    "gap.isSelfReferential": lambda a: gap.is_self_referential(a["text"]),
    "gap.hasActionIntent": lambda a: gap.has_action_intent(a["text"]),
    "gap.hasUnknownClaim": lambda a: gap.has_unknown_claim(a["text"]),
    "gap.isExpository": lambda a: gap.is_expository(a["text"]),
    "gap.isGapWorthy": lambda a: gap.is_gap_worthy(a["sentence"], a.get("patterns") or ()),
    "gap.findGapSentence": lambda a: gap.find_gap_sentence(
        a["text"], a.get("patterns") or (), a.get("maxLen", 100)
    ),
    "gap.findIgnoranceSnippet": lambda a: gap.find_ignorance_snippet(
        a["text"], a.get("patterns") or (), a.get("maxLen", 100)
    ),
    "gap.classifyFailure": lambda a: gap.classify_failure(a["error"]),
    "gap.classifyRequestError": lambda a: gap.classify_request_error(a["payload"]),
    "gap.failureGapSummary": lambda a: gap.failure_gap_summary(a["reason"], a.get("override")),
    "gap.normalizeGap": _normalize_gap,
    "will.matchToolPattern": lambda a: will.match_tool_pattern(a["name"], a["pattern"]),
    "will.normalizeGatedTools": lambda a: will.normalize_gated_tools(a.get("raw")),
    "will.isGatedByCommitment": lambda a: will.is_gated_by_commitment(
        a["name"], a["gatedTools"], a["planExemptTools"]
    ),
    "will.formatDuration": lambda a: will.format_duration(a["ms"]),
    "will.buildWillPrompt": lambda a: will.build_will_prompt(
        a["summary"], a["tension"], a["requirePlan"]
    ),
    "will.buildWillMessage": lambda a: _with_placeholder_id(
        will.build_will_message(a["prompt"], a["summary"], a.get("presentation", "notice"))
    ),
    "will.buildWakeSignal": lambda a: _with_placeholder_id(
        will.build_wake_signal(a.get("presentation", "user"), a.get("fallback"))
    ),
    "will.normalizeCommitment": lambda a: will.normalize_commitment(
        dict(a["commitment"]), now="<now>"
    ),
    "will.constants": lambda a: {
        "LIFE_SUPPORT_TOOLS": sorted(will.LIFE_SUPPORT_TOOLS),
        "NATIVE_SURVIVAL_TOOLS": sorted(will.NATIVE_SURVIVAL_TOOLS),
        "DEFAULT_GATED_TOOLS": list(will.DEFAULT_GATED_TOOLS),
        "DEFAULT_COMMITMENT_TTL_MINUTES": will.DEFAULT_COMMITMENT_TTL_MINUTES,
        "WAKE_SOURCE_KIND": will.WAKE_SOURCE_KIND,
        "WAKE_TRIGGER_TEXT": will.WAKE_TRIGGER_TEXT,
    },
    "dream.parseLastDream": lambda a: dream.parse_last_dream(a.get("raw")),
    "dream.emptyDream": lambda a: dream.empty_dream(a["reason"]),
    "chemistry.clamp": lambda a: chemistry.clamp(a["value"], a.get("min", 0), a.get("max", 100)),
    "chemistry.decayToward": lambda a: chemistry.decay_toward(
        a["current"], a["baseline"], a["elapsedMs"], a["halfLifeMs"]
    ),
    "chemistry.normalizeTemperament": lambda a: chemistry.normalize_temperament(
        a.get("raw")
    ).as_dict(),
    "chemistry.applyMetabolism": lambda a: chemistry.apply_metabolism(
        a["baseCost"], chemistry.normalize_temperament(a.get("temperament"))
    ),
    "chemistry.driveSerotonin": lambda a: chemistry.drive_serotonin(
        chemistry.SerotoninDriveInput(
            current=a["input"]["current"],
            cortisol=a["input"]["cortisol"],
            energy=a["input"]["energy"],
            high_tension_gap=a["input"]["highTensionGap"],
            elapsed_ms=a["input"]["elapsedMs"],
            baseline=a["input"]["baseline"],
            half_life_minutes=a["input"]["halfLifeMinutes"],
            stress_cortisol=a["input"]["stressCortisol"],
            stress_rate=a["input"]["stressRate"],
            recover_energy=a["input"]["recoverEnergy"],
            recover_rate=a["input"]["recoverRate"],
            recover_ceiling=a["input"].get("recoverCeiling"),
        )
    ),
    "epiphany.resolveSolvedConcepts": lambda a: {
        "concepts": sorted(epiphany.resolve_solved_concepts(a.get("solves"))["concepts"]),
        "unknown": epiphany.resolve_solved_concepts(a.get("solves"))["unknown"],
    },
    "epiphany.resolveEpiphanyConfig": lambda a: epiphany.resolve_epiphany_config(a.get("user")),
    "epiphany.matchConcepts": lambda a: sorted(epiphany.match_concepts(a["text"])),
    "epiphany.matchDeficiency": lambda a: epiphany.match_deficiency(
        a["text"], a.get("phrases") or epiphany.DEFICIENCY_PHRASES
    ),
    "epiphany.conceptWeights": lambda a: dict(
        sorted(epiphany.concept_weights(a["signal"]).items())
    ),
    "epiphany.scoreEpiphany": lambda a: epiphany.score_epiphany(
        a["summary"], a["signal"], a.get("config") or epiphany.DEFAULT_EPIPHANY_CONFIG
    ),
    "epiphany.findEpiphanies": lambda a: epiphany.find_epiphanies(
        a["candidates"], a["signal"], a.get("config") or epiphany.DEFAULT_EPIPHANY_CONFIG
    ),
    "affinity.splitMemoryEntries": lambda a: affinity.split_memory_entries(a["text"]),
    "affinity.memoryAffinity": lambda a: affinity.memory_affinity(
        a["entry"],
        a["dopamine"],
        a["cortisol"],
        a.get("options") or affinity.DEFAULT_ATTENTION_OPTIONS,
        a.get("anchorTags") or (),
    ),
    "affinity.formatHormoneSnapshot": lambda a: affinity.format_hormone_snapshot(
        a["dopamine"], a["cortisol"]
    ),
    "affinity.anchorKey": lambda a: affinity.anchor_key(a["text"]),
    "affinity.attentionWeights": lambda a: affinity.attention_weights(
        a["cortisol"], a.get("profile") or affinity.DEFAULT_ATTENTION_OPTIONS
    ),
    "affinity.classifyAttention": lambda a: affinity.classify_attention(
        a["entry"],
        a.get("tags") or (),
        a.get("options") or affinity.DEFAULT_ATTENTION_OPTIONS,
        a.get("anchorCortisol"),
    ),
    "affinity.rankScore": lambda a: affinity.rank_score(
        a["index"], a.get("decay", affinity.DEFAULT_RANK_DECAY)
    ),
    "affinity.planRecallBudget": lambda a: affinity.plan_recall_budget(
        a["lengths"], a["budgetChars"], a["maxChars"], a["minChars"]
    ),
    "affinity.rewriteRecall": _rewrite_recall,
    "sleep.isQuietHour": lambda a: sleep.is_quiet_hour(
        a["ms"], tuple(a["quietHours"]) if a.get("quietHours") else None
    ),
    "sleep.settleRest": lambda a: sleep.settle_rest(
        {
            "energy": a["energy"],
            "maxEnergy": a["maxEnergy"],
            "elapsedMs": a["elapsedMs"],
            "nowMs": a["nowMs"],
            "frozen": a["frozen"],
            "config": {**sleep.DEFAULT_SLEEP_CONFIG, **(a.get("config") or {})},
        }
    ),
    "json.toLosslessJson": lambda a: (
        "<undefined>" if (value := json_safe.to_lossless_json(a["value"])) is json_safe.UNDEFINED else value
    ),
    "json.sanitizeText": lambda a: json_safe.sanitize_text(a["text"], a.get("maxLength")),
    "json.truncateSafe": lambda a: json_safe.truncate_safe(a["text"], a["maxLength"]),
}


# ── 执行两端 ───────────────────────────────────────────────────────────


def run_node(cases: Iterable[Mapping[str, Any]], timeout: float = 120) -> list[Any]:
    """跑上游原文，返回每个 case 的 ``{"ok", "result"}``。"""
    payload = json.dumps(
        [{"op": case["op"], "args": case.get("args") or {}} for case in cases], ensure_ascii=False
    )
    try:
            completed = subprocess.run(
                ["node", str(ORACLE)],
                input=payload.encode("utf-8"),
                capture_output=True,
                timeout=timeout,
                cwd=str(HERE),
            )
    except FileNotFoundError as error:
        raise NodeUnavailable("node 不在 PATH 上，无法跑上游原文；只能用回放。") from error
    if completed.returncode != 0:
        raise NodeUnavailable(
            "node 跑不动上游 TS（需要 >= 22.18 的原生类型擦除）："
            + completed.stderr.decode("utf-8", "replace")[-800:]
        )
    return json.loads(completed.stdout.decode("utf-8"))


def run_python(cases: Iterable[Mapping[str, Any]], mutate: str | None = None) -> list[dict[str, Any]]:
    """跑 python 对译；``mutate`` 用来做负控（故意改坏一个 op 的答案）。"""
    out: list[dict[str, Any]] = []
    for case in cases:
        op = case["op"]
        try:
            handler = PY_OPS[op]
            result = handler(case.get("args") or {})
            if mutate is not None and op == mutate:
                result = _damage(result)
            out.append({"ok": True, "result": result})
        except Exception as error:  # noqa: BLE001 — 对拍要把异常也当成一种结果比
            out.append({"ok": False, "error": f"{type(error).__name__}: {error}"})
    return out


def _damage(result: Any) -> Any:
    """负控用的最小破坏：改一个字面量，让"对拍能红"这件事可验证。"""
    if isinstance(result, str):
        return result + "!"
    if isinstance(result, bool):
        return not result
    if isinstance(result, (int, float)):
        return result + 0.5
    if isinstance(result, list):
        return result[:-1] if result else ["<damaged>"]
    if isinstance(result, dict):
        return {**result, "__damaged__": True}
    return "<damaged>"


# ── 比较 ───────────────────────────────────────────────────────────────


def _close(left: float, right: float) -> bool:
    if math.isnan(left) and math.isnan(right):
        return True
    return math.isclose(left, right, rel_tol=1e-9, abs_tol=1e-12)


def _diff(path: str, expected: Any, actual: Any) -> list[str]:
    if isinstance(expected, bool) or isinstance(actual, bool):
        return [] if expected is actual or expected == actual else [f"{path}: 期望 {expected!r}，得到 {actual!r}"]
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return [] if _close(float(expected), float(actual)) else [f"{path}: 期望 {expected!r}，得到 {actual!r}"]
    if isinstance(expected, dict) and isinstance(actual, dict):
        problems: list[str] = []
        for key in sorted(set(expected) | set(actual)):
            if key not in expected:
                problems.append(f"{path}.{key}: python 多出这个键")
            elif key not in actual:
                problems.append(f"{path}.{key}: python 缺这个键")
            else:
                problems.extend(_diff(f"{path}.{key}", expected[key], actual[key]))
        return problems
    if isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            return [f"{path}: 长度 {len(expected)} ≠ {len(actual)}"]
        problems = []
        for index, (left, right) in enumerate(zip(expected, actual, strict=False)):
            problems.extend(_diff(f"{path}[{index}]", left, right))
        return problems
    return [] if expected == actual else [f"{path}: 期望 {expected!r}，得到 {actual!r}"]


def compare(
    cases: Iterable[Mapping[str, Any]],
    oracle: list[Mapping[str, Any]],
    ported: list[Mapping[str, Any]],
) -> list[str]:
    """逐 case 比两端结果，返回人类可读的差异清单（空 = 全绿）。"""
    case_list = list(cases)
    if len(oracle) != len(case_list) or len(ported) != len(case_list):
        return [f"结果条数对不上：cases={len(case_list)} oracle={len(oracle)} python={len(ported)}"]
    failures: list[str] = []
    for index, case in enumerate(case_list):
        expected = oracle[index]
        actual = ported[index]
        label = case.get("id") or f"#{index}"
        if expected.get("ok") is not True:
            # 上游自己都跑失败了：只要求 python 也不假装成功。
            if actual.get("ok") is True:
                failures.append(f"{label} {case['op']}: 上游报错 {expected.get('error')}，python 却给了结果")
            continue
        if actual.get("ok") is not True:
            failures.append(f"{label} {case['op']}: python 抛错 {actual.get('error')}（上游正常返回）")
            continue
        problems = _diff(case["op"], expected["result"], actual["result"])
        failures.extend(f"{label} {fragment}" for fragment in problems)
    return failures


def run(cases: Iterable[Mapping[str, Any]], mutate: str | None = None) -> list[str]:
    """跑一次完整对拍（node 在场时）。"""
    case_list = list(cases)
    return compare(case_list, run_node(case_list), run_python(case_list, mutate))


# ── 语料与录制 ─────────────────────────────────────────────────────────


def load_cases(path: Path | None = None) -> list[dict[str, Any]]:
    """读回放语料（JSONL，一行一个 case）。"""
    target = path or (FIXTURES / "cases.jsonl")
    cases = []
    for line in target.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("//"):
            continue
        cases.append(json.loads(line))
    return cases


def load_recorded(path: Path | None = None) -> list[dict[str, Any]]:
    """读录制的上游答案（JSONL，一行一个 {"op","args","result"}）。"""
    target = path or (FIXTURES / "recorded.jsonl")
    rows = []
    for line in target.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        rows.append(json.loads(line))
    return rows


def record(cases: Iterable[Mapping[str, Any]], path: Path | None = None) -> int:
    """用 node 跑一遍上游，把答案录成回放语料。返回录制条数。"""
    case_list = list(cases)
    answers = run_node(case_list)
    target = path or (FIXTURES / "recorded.jsonl")
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for case, answer in zip(case_list, answers, strict=False):
        if answer.get("ok") is not True:
            raise NodeUnavailable(f"上游对 {case['op']} 报错，拒绝录制：{answer.get('error')}")
        lines.append(
            json.dumps(
                {"op": case["op"], "args": case.get("args") or {}, "result": answer["result"]},
                # 落单代理对只能靠转义写进文件，否则 UTF-8 编码器直接拒绝。
                ensure_ascii=True,
            )
        )
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(lines)


def replay(cases: Iterable[Mapping[str, Any]], recorded: Iterable[Mapping[str, Any]]) -> list[str]:
    """无 node 的回放对拍：python 结果 vs 录制里的上游答案。"""
    rows = list(recorded)
    ported = run_python(cases)
    oracle = [{"ok": True, "result": row["result"]} for row in rows]
    return compare(list(cases), oracle, ported)


# ── 语料生成（确定性 fuzz，专打 JS/python 的语义缝）──────────────────────

_FRAGMENTS = (
    # 机制词（自指名册里的）
    "执念", "缺口", "心结", "内省", "唤醒", "潜意识", "化学池", "激素", "催产素", "张力",
    "状态文件", "监护仪", "缺口池", "执念池", "收割", "闭环", "digital_life_gaps", "life-os",
    # 紧贴机制词的 ASCII（考验 \b 的 ASCII 语义）
    "gap", "will", "genome", "chemicals", "state.json", "oxytocin", "ctx.inflict",
    # 第一人称行动 / 探究 / 未知 / 说理
    "我要去看看", "我想查一下", "我去弄明白", "我得同步过去", "我想知道", "我一直在想",
    "我不知道", "我查不到", "我搞不清", "我不确定", "我无法确认", "我找不到",
    "这意味着", "因此", "换句话说", "总之", "另一方面", "顺带说一句",
    # 真实世界里会出现的名词
    "磁盘", "服务器", "备份", "记忆召回", "401 事故", "自愈脚本", "node 版本", "目录结构",
    "火星营业时间", "沙尘暴", "CPU 负载", "内存", "宿主的肉",
    # 英文短词（考验词边界）
    "network", "net", "now", "know", "debug", "bug", "chat", "chatter", "load", "download",
    # 排版噪声
    "|", "---", "#", "**", "`", "[80]", "○", "→", "•", "- ", "1. ", "> ", "\n", "  ",
    "。", "！", "？", "，", "；", "：", "（", "）", "…",
    # emoji 与代理对边界
    "😀", "🙂", "🀄",
)

_FILLER = ("的", "了", "在", "是", "有", "和", "就", "也", "很", "都", "a", "b", "1", "23")


def fuzz_cases(seed: int = 20261030, count: int = 240) -> list[dict[str, Any]]:
    """确定性 fuzz 语料：种子固定，生成结果可复现，专挑两套语言语义的缝。"""
    rng = random.Random(seed)

    def sentence() -> str:
        parts = [rng.choice(_FRAGMENTS) for _ in range(rng.randint(1, 6))]
        if rng.random() < 0.5:
            parts.insert(rng.randrange(len(parts) + 1), rng.choice(_FILLER))
        if rng.random() < 0.3:
            parts.append(rng.choice(_FILLER))
        return "".join(parts)

    cases: list[dict[str, Any]] = []
    for index in range(count):
        kind = index % 6
        text = sentence()
        if kind == 0:
            cases.append({"id": f"fz{index}", "op": "text.stripMarkdown", "args": {"text": text}})
        elif kind == 1:
            cases.append({"id": f"fz{index}", "op": "text.normalizeForCompare", "args": {"text": text}})
        elif kind == 2:
            cases.append(
                {
                    "id": f"fz{index}",
                    "op": "text.textSimilarity",
                    "args": {"a": text, "b": sentence()},
                }
            )
        elif kind == 3:
            cases.append(
                {
                    "id": f"fz{index}",
                    "op": "gap.findGapSentence",
                    "args": {
                        "text": text,
                        "patterns": rng.choice([[], ["磁盘"], ["记忆", "备份"]]),
                        "maxLen": rng.choice([5, 10, 20, 100]),
                    },
                }
            )
        elif kind == 4:
            lengths = [rng.choice([0, 10, 79, 80, 81, 500, 4000]) for _ in range(rng.randint(1, 5))]
            cases.append(
                {
                    "id": f"fz{index}",
                    "op": "affinity.planRecallBudget",
                    "args": {
                        "lengths": lengths,
                        "budgetChars": rng.choice([1, 100, 400, 4000]),
                        "maxChars": rng.choice([80, 800, 4000]),
                        "minChars": rng.choice([1, 80, 200]),
                    },
                }
            )
        else:
            cases.append(
                {
                    "id": f"fz{index}",
                    "op": "json.truncateSafe",
                    "args": {"text": text, "maxLength": rng.choice([0, 1, 2, 3, 5, 8, 100])},
                }
            )
    return cases


if __name__ == "__main__":  # 手动录制：python -m packaging.dlc_port.parity
    written = record(load_cases())
    sys.stdout.write(f"recorded {written} cases\n")
