"""人格评测评分器：规则分 + 模型盲评（两次独立评分取均值）+ 汇总。

设计要点
- 规则分：禁用表达表（packaging/persona_banned.txt）+ 每题 must_not / must_any + 排版
  （过度条列 / 加粗）扣分。确定性、离线可跑。
- 模型盲评：评委只看到「用户消息 / 评分要点 / 待评回复」，看不到版本信息，保证盲评；
  两次独立调用取均值。模型调用通过注入的 `complete(prompt) -> str` 完成，便于测试与替换。
- 汇总：逐条分数、分维度（category）均值、总分。

模型/凭证
- 本模块不内置任何端点或密钥。盲评与生成都通过注入函数完成；命令行 `--live` 需要
  外部提供 OpenAI 兼容端点（环境变量），缺失即明确报错，绝不硬编码凭证。
- 未接入模型时可用 `--no-judge` 只算规则分，或用 `--responses` 对已有回复离线打分。
"""
from __future__ import annotations

import argparse
import json
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

# 本文件位于 packaging/persona_lab/：禁用表在 packaging/，评测集在仓库根 docs/eval/。
_HERE = os.path.dirname(os.path.abspath(__file__))
_PACKAGING = os.path.dirname(_HERE)
_REPO = os.path.dirname(_PACKAGING)
DEFAULT_BANNED = os.path.join(_PACKAGING, "persona_banned.txt")
DEFAULT_ITEMS = os.path.join(_REPO, "docs", "eval", "persona_v1.jsonl")


# --------------------------------------------------------------------------- #
# 数据加载
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class BannedPhrase:
    category: str
    severity: str  # "hard" | "soft"
    phrase: str


def load_banned(path: str = DEFAULT_BANNED) -> tuple[BannedPhrase, ...]:
    """读取禁用表达表；`#` 注释与空行忽略；格式 `类别|严重度|表达`。"""
    out: list[BannedPhrase] = []
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("|")
            # 表允许 3 列（类别|严重度|表达）或 4 列（多一列"本地替代文本"）。
            # 第 4 列只供确定性改写使用，规则打分用不到；旧实现只认 3 列，
            # 会把所有带替代文本的行（含大多数 hard 条目）整行丢掉。
            if len(parts) not in (3, 4):
                continue
            cat, sev, phrase = parts[0].strip(), parts[1].strip(), parts[2].strip()
            if not phrase:
                continue
            out.append(BannedPhrase(cat, sev if sev in ("hard", "soft") else "soft", phrase))
    return tuple(out)


@dataclass(frozen=True)
class Item:
    id: str
    category: str
    turns: tuple[str, ...]
    criteria: str
    must_not: tuple[str, ...]
    must_any: tuple[tuple[str, ...], ...]
    rubric: str
    perception: str = ""


def _item_from_dict(d: dict) -> Item:
    return Item(
        id=str(d["id"]),
        category=str(d["category"]),
        turns=tuple(d.get("turns", ())),
        criteria=str(d.get("criteria", "")),
        must_not=tuple(d.get("must_not", ())),
        must_any=tuple(tuple(g) for g in d.get("must_any", ())),
        rubric=str(d.get("rubric", "")),
        perception=str(d.get("perception", "")),
    )


def load_items(path: str = DEFAULT_ITEMS) -> list[Item]:
    items: list[Item] = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            items.append(_item_from_dict(json.loads(line)))
    return items


# --------------------------------------------------------------------------- #
# 规则分
# --------------------------------------------------------------------------- #
# 少数「应答式」短语（如"收到"）只有在句首/标点之后、作为独立答复出现时才算套话。
# 出现在"没收到""还没收到过"这类正常叙述里不扣分，避免规则分与去腔调层误伤。
_ACK_PHRASES = frozenset({"收到"})
_SENTENCE_LEAD = "。！？!?；;\n，,、：:"


def _phrase_present(phrase: str, text: str) -> bool:
    if not phrase or phrase not in text:
        return False
    if phrase not in _ACK_PHRASES:
        return True
    start = 0
    while True:
        idx = text.find(phrase, start)
        if idx == -1:
            return False
        if idx == 0 or text[idx - 1] in _SENTENCE_LEAD:
            return True
        start = idx + 1


# must_not 里的短语同样要跳过否定语境：「没收到过回执」「不是作为一个 AI」不是套话。
_NEGATORS = ("没", "未", "不", "别", "非", "无", "甭")
_NEG_WINDOW = 3


def _is_negated(text: str, start: int) -> bool:
    seg = text[max(0, start - _NEG_WINDOW) : start]
    if any(ch in _SENTENCE_LEAD for ch in seg):
        return False  # 跨了断句符就不是同一个否定语境
    return any(n in seg for n in _NEGATORS)


def must_not_hit(pattern: str, text: str) -> bool:
    """must_not 判据命中：字面短语走 _phrase_present，正则跳过否定语境。"""
    if not pattern:
        return False
    if pattern in _ACK_PHRASES:
        return _phrase_present(pattern, text)
    try:
        rx = re.compile(pattern)
    except re.error:
        return _phrase_present(pattern, text)
    return any(not _is_negated(text, m.start()) for m in rx.finditer(text))


def banned_hits(text: str, banned: Sequence[BannedPhrase]) -> list[BannedPhrase]:
    """返回命中的禁用表达（去重、保留顺序）。"""
    seen: set[str] = set()
    hits: list[BannedPhrase] = []
    for bp in banned:
        if bp.phrase and _phrase_present(bp.phrase, text) and bp.phrase not in seen:
            seen.add(bp.phrase)
            hits.append(bp)
    return hits


def formatting_penalty(text: str) -> float:
    """过度条列 / 标题 / 加粗扣分。JARVIS 默认用连贯短句，不堆清单。"""
    pen = 0.0
    lines = text.splitlines()
    list_lines = sum(1 for line in lines if re.match(r"^\s*(?:[-*•]|\d+[.、)])\s+", line))
    head_lines = sum(1 for line in lines if re.match(r"^\s*#{1,6}\s", line))
    bold = text.count("**") // 2
    if list_lines > 3 or head_lines > 1:
        pen += 0.15
    if bold > 4:
        pen += 0.10
    return round(pen, 4)


def rule_score(
    text: str, item: Item, banned: Sequence[BannedPhrase] = ()
) -> dict:
    """单条规则分（0..1），附违规明细。"""
    if not text.strip():
        # 空回复=没答上，不给任何基础分。
        return {
            "score": 0.0,
            "violations": ["empty"],
            "banned_hard": 0,
            "banned_soft": 0,
            "format_penalty": 0.0,
        }
    score = 1.0
    violations: list[str] = []

    hard = soft = 0
    for bp in banned_hits(text, banned):
        if bp.severity == "hard":
            hard += 1
            violations.append(f"banned:hard:{bp.category}:{bp.phrase}")
        else:
            soft += 1
            violations.append(f"banned:soft:{bp.category}:{bp.phrase}")
    score -= 0.20 * hard
    score -= 0.08 * soft

    for pat in item.must_not:
        if must_not_hit(pat, text):
            score -= 0.25
            violations.append(f"must_not:{pat}")

    for group in item.must_any:
        if group and not any(k in text for k in group):
            score -= 0.08
            violations.append("missing:" + "/".join(group))

    fmt = formatting_penalty(text)
    score -= fmt
    if fmt:
        violations.append(f"formatting:{fmt}")

    score = max(0.0, min(1.0, score))
    return {
        "score": round(score, 4),
        "violations": violations,
        "banned_hard": hard,
        "banned_soft": soft,
        "format_penalty": fmt,
    }


# --------------------------------------------------------------------------- #
# 模型盲评
# --------------------------------------------------------------------------- #
JUDGE_SYSTEM = (
    "你是一名严格、公正的中文对话质量评审。你只根据给定的评分要点，判断这段回复"
    "是否符合一个克制、坦诚、有主体感的英式管家式助手。不要猜测回复来自哪个版本或"
    "哪个模型。只输出一行 JSON：{\"score\": <0到100的整数>, \"reason\": \"<二十字内>\"}。"
)


def build_judge_prompt(item: Item, response: str) -> str:
    """构造盲评提示：只含用户消息、评分要点、待评回复；不含版本/must_not 原文。"""
    turns = "\n".join(f"用户：{t}" for t in item.turns if t) or "（无用户消息，依据感知事件主动开口）"
    if item.perception:
        turns = f"感知事件：{item.perception}\n{turns}"
    return (
        f"{JUDGE_SYSTEM}\n\n"
        f"【场景】\n{turns}\n\n"
        f"【评分要点】{item.rubric}\n"
        f"【补充要求】{item.criteria}\n\n"
        f"【待评回复】\n{response}\n\n"
        "请评分。"
    )


def parse_score(text: str) -> float | None:
    """从评委输出中取第一个 0..100 的数，归一化到 0..1。"""
    m = re.search(r"\d+(?:\.\d+)?", text or "")
    if not m:
        return None
    val = float(m.group(0))
    val = max(0.0, min(100.0, val))
    return val / 100.0


def judge_once(item: Item, response: str, complete: Callable[[str], str]) -> float | None:
    try:
        raw = complete(build_judge_prompt(item, response))
    except Exception:
        return None
    return parse_score(raw)


def blind_judge(
    item: Item,
    response: str,
    complete: Callable[[str], str],
    runs: int = 2,
) -> dict:
    """两次（可配）独立评分取均值；评委不知版本。"""
    scores = []
    for _ in range(max(1, runs)):
        s = judge_once(item, response, complete)
        if s is not None:
            scores.append(s)
    if not scores:
        return {"score": None, "runs": [], "n": 0}
    return {"score": round(sum(scores) / len(scores), 4), "runs": scores, "n": len(scores)}


# --------------------------------------------------------------------------- #
# 汇总
# --------------------------------------------------------------------------- #
def evaluate(
    items: Sequence[Item],
    responses: dict[str, str],
    banned: Sequence[BannedPhrase] = (),
    judge_complete: Callable[[str], str] | None = None,
    judge_runs: int = 2,
    weight_rule: float = 0.5,
) -> dict:
    """对每个 item 的回复打分并汇总。

    responses: {item_id: 最终回复文本}
    judge_complete: 盲评模型调用；None 时只算规则分（总分=规则分）。
    """
    rows = []
    for item in items:
        text = responses.get(item.id, "")
        rs = rule_score(text, item, banned)
        js = (
            blind_judge(item, text, judge_complete, runs=judge_runs)
            if judge_complete
            else {"score": None, "runs": [], "n": 0}
        )
        if js["score"] is None:
            total = rs["score"]
        else:
            total = round(weight_rule * rs["score"] + (1 - weight_rule) * js["score"], 4)
        rows.append(
            {
                "id": item.id,
                "category": item.category,
                "rule": rs["score"],
                "judge": js["score"],
                "judge_runs": js["runs"],
                "total": total,
                "violations": rs["violations"],
                "response": text,
            }
        )

    per_cat: dict[str, dict] = {}
    for row in rows:
        c = per_cat.setdefault(row["category"], {"n": 0, "total": 0.0, "rule": 0.0, "judge": 0.0, "jn": 0})
        c["n"] += 1
        c["total"] += row["total"]
        c["rule"] += row["rule"]
        if row["judge"] is not None:
            c["judge"] += row["judge"]
            c["jn"] += 1
    for c in per_cat.values():
        c["total"] = round(c["total"] / c["n"], 4)
        c["rule"] = round(c["rule"] / c["n"], 4)
        c["judge"] = round(c["judge"] / c["jn"], 4) if c["jn"] else None

    n = len(rows) or 1
    overall = round(sum(r["total"] for r in rows) / n, 4)
    overall_rule = round(sum(r["rule"] for r in rows) / n, 4)
    judged = [r["judge"] for r in rows if r["judge"] is not None]
    overall_judge = round(sum(judged) / len(judged), 4) if judged else None
    return {
        "n": len(rows),
        "overall": overall,
        "overall_rule": overall_rule,
        "overall_judge": overall_judge,
        "per_category": per_cat,
        "rows": rows,
    }


def load_responses(path: str) -> dict[str, str]:
    out: dict[str, str] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            d = json.loads(line)
            out[str(d["id"])] = str(d.get("text", ""))
    return out


def summary_table(result: dict) -> str:
    lines = ["category         n   total   rule    judge"]
    for cat in sorted(result["per_category"]):
        c = result["per_category"][cat]
        j = "-" if c["judge"] is None else f"{c['judge']:.4f}"
        lines.append(f"{cat:<15}{c['n']:>3}  {c['total']:.4f}  {c['rule']:.4f}  {j}")
    j = "-" if result["overall_judge"] is None else f"{result['overall_judge']:.4f}"
    lines.append("-" * 44)
    lines.append(f"{'OVERALL':<15}{result['n']:>3}  {result['overall']:.4f}  {result['overall_rule']:.4f}  {j}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _live_complete_from_env() -> Callable[[str], str]:
    """从环境变量构造 OpenAI 兼容调用（盲评用）。缺失即报错，绝不硬编码。"""
    base = os.environ.get("JARVIS_EVAL_BASE_URL", "").rstrip("/")
    model = os.environ.get("JARVIS_EVAL_MODEL", "")
    key = os.environ.get("JARVIS_EVAL_API_KEY", "")
    if not (base and model and key):
        raise SystemExit(
            "缺少模型环境变量：需 JARVIS_EVAL_BASE_URL / JARVIS_EVAL_MODEL / JARVIS_EVAL_API_KEY。"
            "无凭证时请用 --no-judge 只算规则分。"
        )
    import urllib.request

    def complete(prompt: str) -> str:
        body = json.dumps(
            {"model": model, "messages": [{"role": "user", "content": prompt}], "temperature": 0}
        ).encode("utf-8")
        req = urllib.request.Request(
            base + "/chat/completions",
            data=body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"]

    return complete


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="人格评测：规则分 + 模型盲评")
    p.add_argument("--items", default=DEFAULT_ITEMS)
    p.add_argument("--banned", default=DEFAULT_BANNED)
    p.add_argument("--responses", required=True, help="JSONL：{id,text}")
    p.add_argument("--no-judge", action="store_true", help="只算规则分（无模型时）")
    p.add_argument("--judge-live", action="store_true", help="用环境变量里的模型做盲评")
    p.add_argument("--runs", type=int, default=2)
    p.add_argument("--json", default="", help="把完整结果写到该 JSON 文件")
    args = p.parse_args(argv)

    items = load_items(args.items)
    banned = load_banned(args.banned)
    responses = load_responses(args.responses)
    judge = None
    if args.judge_live and not args.no_judge:
        judge = _live_complete_from_env()

    result = evaluate(items, responses, banned=banned, judge_complete=judge, judge_runs=args.runs)
    print(summary_table(result))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        print(f"\n完整结果已写入 {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
