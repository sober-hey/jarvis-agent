"""用本地真实语料评测话语分类器（judge）的确定性规则层。

只读本地 JSONL，不外发任何内容；所有指标可复算。用法（在仓库根运行）：

    PYTHONPATH=packaging:src:voice /opt/jarvis/packaging/runtime/engine-venv/bin/python3 \
        scripts/bench_turn_judge_eval.py \
        --raw  /var/lib/jarvisdev/inputs/judge_eval_raw.jsonl \
        --labels /var/lib/jarvisdev/judge-work/eval_labels.jsonl

本脚本是离线评测工具，**不属于产品运行时模块**，因此放在 ``scripts/`` 而非
``packaging/``（``packaging/`` 下每个模块都必须有 integration_registry 接线声明）。

* ``--raw``：每行 ``{id, source, text, prev_assistant, ...}`` 的真实语料。
* ``--labels``：每行 ``{id, source, label}`` 的人工标注，``label`` 可为六类之一或 ``unsure``。

预测只走 ``turn_judge.classify(text, context, completer=None)``——即"确定性规则优先、
未命中退回 chat"的现状行为，不做任何模型调用（私人语料不得外发）。因此本脚本度量的是
**规则层的独立分类能力**，不代表"规则+模型"完整流水线的上限。

输出：总体准确率、各类 P/R/F1、混淆矩阵（行=金标，含 unsure；列=预测六类）、
按 source 分组的同组指标与每类支持数 n。全部为 Markdown，便于直接贴进报告。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict

# 脚本已移出 packaging/（离线评测，无运行时接线）。仍从仓库的 packaging/ 目录导入 turn_judge。
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, os.path.join(_REPO_ROOT, "packaging"))
sys.path.insert(0, _REPO_ROOT)
import turn_judge  # noqa: E402

KINDS = list(turn_judge.KINDS)  # chat/new_task/amend/cancel/status/query
UNSURE = "unsure"


def load_jsonl(path):
    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def predict(text, prev):
    # 只用确定性规则层；无模型。未命中 -> chat（与 classify 的安全缺省一致）。
    result = turn_judge.classify(text, context=(prev or None), completer=None)
    return result.kind, result.source


def prf(conf, gold_counts):
    """按类别算 precision/recall/F1 + support。conf[gold][pred]。"""
    out = {}
    for k in KINDS:
        tp = conf[k][k]
        support = sum(conf[k][p] for p in KINDS)  # gold=k, any pred
        pred_total = sum(conf[g][k] for g in KINDS)  # pred=k, any gold
        precision = tp / pred_total if pred_total else float("nan")
        recall = tp / support if support else float("nan")
        if precision == precision and recall == recall and (precision + recall) > 0:
            f1 = 2 * precision * recall / (precision + recall)
        else:
            f1 = float("nan")
        out[k] = (precision, recall, f1, support, pred_total)
    return out


def fmt(x):
    if x != x:  # nan
        return "—"
    return f"{x:.3f}"


def evaluate(pairs):
    """pairs: list of (gold, pred). 返回 conf(含 unsure 行) 与指标。"""
    conf = defaultdict(lambda: defaultdict(int))
    for g, p in pairs:
        conf[g][p] += 1
    correct = sum(1 for g, p in pairs if g == p)
    acc = correct / len(pairs) if pairs else float("nan")
    # 主指标口径：金标属于六类（排除 unsure）
    pairs6 = [(g, p) for g, p in pairs if g in KINDS]
    correct6 = sum(1 for g, p in pairs6 if g == p)
    acc6 = correct6 / len(pairs6) if pairs6 else float("nan")
    return conf, acc, correct, len(pairs), acc6, correct6, len(pairs6)


def md_confusion(conf, title):
    lines = [f"**{title}**", ""]
    header = "| 金标\\预测 | " + " | ".join(KINDS) + " | 合计 |"
    sep = "|---|" + "|".join(["---"] * (len(KINDS) + 1)) + "|"
    lines += [header, sep]
    for g in KINDS + [UNSURE]:
        row = [str(conf[g][p]) for p in KINDS]
        total = sum(conf[g][p] for p in KINDS)
        lines.append(f"| {g} | " + " | ".join(row) + f" | {total} |")
    # 列合计
    col_tot = [str(sum(conf[g][p] for g in KINDS + [UNSURE])) for p in KINDS]
    lines.append("| 预测合计 | " + " | ".join(col_tot) + " | — |")
    return "\n".join(lines)


def md_prf(metrics, title):
    lines = [f"**{title}**", ""]
    lines.append("| 类别 | precision | recall | F1 | support n | 预测数 |")
    lines.append("|---|---|---|---|---|---|")
    for k in KINDS:
        p, r, f, s, pt = metrics[k]
        flag = " ⚠样本太少" if s < 10 else ""
        lines.append(f"| {k} | {fmt(p)} | {fmt(r)} | {fmt(f)} | {s}{flag} | {pt} |")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", required=True)
    ap.add_argument("--labels", required=True)
    args = ap.parse_args()

    raw = {r["id"]: r for r in load_jsonl(args.raw)}
    labels = load_jsonl(args.labels)

    pairs = []
    per_source = defaultdict(list)
    missing = []
    for row in labels:
        rid = row["id"]
        if rid not in raw:
            missing.append(rid)
            continue
        src = raw[rid].get("source", row.get("source", "?"))
        pred, _ = predict(raw[rid].get("text", ""), raw[rid].get("prev_assistant", ""))
        gold = row["label"]
        pairs.append((gold, pred))
        per_source[src].append((gold, pred))
    if missing:
        print(f"[warn] {len(missing)} labels have no raw row: {missing[:5]}...")

    conf, acc, correct, total, acc6, correct6, total6 = evaluate(pairs)

    print("## 总体指标\n")
    print(f"- 标注总数：{total}（六类 {total6} + unsure {total - total6}）")
    print(f"- 总体准确率（全部 {total} 条，unsure 视为未命中）：{fmt(acc)}（{correct}/{total}）")
    print(f"- 总体准确率（仅金标六类 {total6} 条）：{fmt(acc6)}（{correct6}/{total6}）")
    print()
    print("### 各类 P/R/F1（金标仅六类口径）\n")
    metrics = prf(conf, None)
    print(md_prf(metrics, "全部来源"))
    print()
    print("### 混淆矩阵（行=金标，含 unsure；列=预测六类）\n")
    print(md_confusion(conf, "全部来源"))
    print()

    print("## 按 source 分组\n")
    for src in sorted(per_source):
        sp = per_source[src]
        sconf, sacc, scorr, stot, sacc6, scorr6, stot6 = evaluate(sp)
        print(f"### {src}（共 {stot} 条）\n")
        print(
            f"- 准确率（全部）：{fmt(sacc)}（{scorr}/{stot}）；仅六类：{fmt(sacc6)}（{scorr6}/{stot6}）"
        )
        print()
        print(md_prf(prf(sconf, None), f"{src} P/R/F1"))
        print()
        print(md_confusion(sconf, f"{src} 混淆矩阵"))
        print()


if __name__ == "__main__":
    main()
