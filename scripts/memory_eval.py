#!/usr/bin/env python3
"""记忆考卷：比较 FTS5 / 语义 / 混合 / 混合+重排 四种记忆召回方式。

两个子命令（数据根 = 含 mind.db 与 memory.db 的 JARVIS 数据目录）：

    # 1) 从本机记忆抽样生成「候选」题目模板（不调用任何模型，不联网）
    python3 scripts/memory_eval.py build --data-root ~/.jarvis/data --out exam.json

    # 2) 人工（Sir 或主脑）补全 question、核对 expected_ids，把 confirmed 改为 true 后：
    python3 scripts/memory_eval.py run --questions exam.json --data-root ~/.jarvis/data \
        --k 5 --json-out exam-result.json

题目文件格式（JSON，``format`` = ``jarvis-memory-eval/v1``）::

    {"format": "jarvis-memory-eval/v1",
     "items": [{"id": "p001-字面", "corpus": "product" | "mind",
                "type": "同义改写" | "中英跨语言" | "字面" | "无答案",
                "question": "...", "expected_ids": ["..."], "confirmed": false,
                "reference": "出处原文摘录，仅供出题人参考"}]}

``expected_ids``：product 语料是事实 id（memory.db facts.id）；mind 语料是证据 id
（``mind:entries:<id>`` / ``mind:belief_versions:<seq>``）。无答案题 expected_ids 为空。

``run`` 只用 confirmed=true 且 question 非空的题（``--include-unconfirmed`` 可放宽），
语义策略会先把全部记忆补算向量（按量计费，约每百万 token 0.5 元），向量存回各自
数据库的 semantic_vectors_v1 表，之后在线检索直接复用。云端失败时语义策略标记为
unavailable，FTS5 结果照常输出。题目文件含记忆原文，按 0600 写出，请勿外传。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import sqlite3
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

FORMAT = "jarvis-memory-eval/v1"
TYPES = ("同义改写", "中英跨语言", "字面", "无答案")
CORPORA = ("product", "mind")
STRATEGIES = ("fts", "semantic", "hybrid", "hybrid_rerank")
PACKAGING = Path(__file__).resolve().parents[1] / "packaging"
BACKFILL_TIMEOUT_SECONDS = 1800.0
Record = dict[str, Any]


def _packaging_on_path() -> None:
    if str(PACKAGING) not in sys.path:
        sys.path.insert(0, str(PACKAGING))


def _readonly(path: Path) -> sqlite3.Connection | None:
    if not path.is_file() or path.is_symlink():
        return None
    db = sqlite3.connect("file:" + quote(str(path), safe="/") + "?mode=ro", uri=True)
    db.execute("PRAGMA query_only=ON")
    return db


def _write_private(path: Path, payload: Record, *, force: bool = False) -> Path:
    """Write a 0600 JSON file; refuse to clobber an existing one unless forced."""
    data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | (os.O_TRUNC if force else os.O_EXCL)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        raise ValueError(
            f"{path} 已存在；这是含记忆原文的私密文件，不覆盖。换个文件名，或加 --force 明确覆盖。"
        ) from None
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    return path


def _require_database(data_root: Path, name: str) -> Path:
    """A named database must already exist; never create an empty one here."""
    path = data_root / name
    if not path.is_file() or path.is_symlink():
        raise ValueError(
            f"{data_root} 下找不到 {name}；--data-root 指向的是含 mind.db 与 memory.db 的"
            " JARVIS 数据目录（例如 ~/.jarvis/loop-data）。为避免把考卷跑在空库上，"
            "这里不会新建数据库。"
        )
    return path


def _validate_layout(data_root: Path) -> None:
    if not data_root.is_dir():
        raise ValueError(
            f"{data_root} 不是已存在的数据目录；请检查 --data-root，本脚本不会新建它。"
        )
    _require_database(data_root, "memory.db")
    _require_database(data_root, "mind.db")


def _excerpt(text: str, size: int = 12) -> str:
    text = " ".join(text.split())
    if len(text) <= size:
        return text
    start = (len(text) - size) // 2
    return text[start : start + size]


def _sample_product(root: Path, count: int, rng: random.Random) -> list[tuple[str, str]]:
    db = _readonly(root / "memory.db")
    if db is None:
        return []
    try:
        rows = db.execute(
            "SELECT id,content FROM facts WHERE status='active' ORDER BY created_at DESC LIMIT 5000"
        ).fetchall()
    finally:
        db.close()
    docs = [(str(r[0]), str(r[1])) for r in rows]
    return rng.sample(docs, min(count, len(docs)))


def _sample_mind(root: Path, count: int, rng: random.Random) -> list[tuple[str, str]]:
    _packaging_on_path()
    from inner_loop_fts import background, text_values

    db = _readonly(root / "mind.db")
    if db is None:
        return []
    try:
        rows = db.execute(
            "SELECT id,category,payload FROM entries WHERE category IN ('thought','event') "
            "ORDER BY seq DESC LIMIT 20000"
        ).fetchall()
    finally:
        db.close()
    docs: list[tuple[str, str]] = []
    for identity, category, raw in rows:
        payload = cast(Record, json.loads(raw))
        if background(payload):
            continue
        if category == "event" and payload.get("kind") not in {
            "conversation",
            "tool_result",
            "file_result",
        }:
            continue
        text = text_values(payload).strip()
        if len(text) >= 4:
            docs.append(("mind:entries:" + str(identity), text))
    return rng.sample(docs, min(count, len(docs)))


def build(data_root: Path, out: Path, sample: int, seed: int, *, force: bool = False) -> Record:
    """Candidate templates only; humans write paraphrase/cross-lingual/no-answer text."""
    _validate_layout(data_root)
    rng = random.Random(seed)
    items: list[Record] = []
    for corpus, docs in (
        ("product", _sample_product(data_root, sample, rng)),
        ("mind", _sample_mind(data_root, sample, rng)),
    ):
        prefix = corpus[0]
        for number, (identity, text) in enumerate(docs, 1):
            for kind in ("字面", "同义改写", "中英跨语言"):
                items.append(
                    {
                        "id": f"{prefix}{number:03d}-{kind}",
                        "corpus": corpus,
                        "type": kind,
                        "question": _excerpt(text) if kind == "字面" else "",
                        "expected_ids": [identity],
                        "confirmed": False,
                        "reference": text[:300],
                    }
                )
        for number in range(1, math.ceil(len(docs) / 4) + 1 if docs else 1):
            items.append(
                {
                    "id": f"{prefix}{number:03d}-无答案",
                    "corpus": corpus,
                    "type": "无答案",
                    "question": "",
                    "expected_ids": [],
                    "confirmed": False,
                    "reference": "",
                }
            )
    payload: Record = {
        "format": FORMAT,
        "created_at": datetime.now(UTC).isoformat(),
        "seed": seed,
        "items": items,
    }
    _write_private(out, payload, force=force)
    return payload


def load_items(path: Path, *, include_unconfirmed: bool) -> list[Record]:
    payload = cast(Record, json.loads(path.read_text(encoding="utf-8")))
    if payload.get("format") != FORMAT or not isinstance(payload.get("items"), list):
        raise ValueError("Not a jarvis-memory-eval/v1 question file")
    items: list[Record] = []
    seen: set[str] = set()
    for raw in cast(list[Any], payload["items"]):
        if not isinstance(raw, dict):
            raise ValueError("Question items must be objects")
        item = cast(Record, raw)
        identity = str(item.get("id", ""))
        expected = item.get("expected_ids")
        if (
            not identity
            or identity in seen
            or item.get("corpus") not in CORPORA
            or item.get("type") not in TYPES
            or not isinstance(item.get("question"), str)
            or not isinstance(expected, list)
            or (item["type"] == "无答案") != (not expected)
        ):
            raise ValueError("Invalid question item: " + identity)
        seen.add(identity)
        if not str(item["question"]).strip():
            continue
        if item.get("confirmed") is not True and not include_unconfirmed:
            continue
        items.append(item)
    return items


def _score(items: list[Record], ranked: dict[str, list[str]], k: int) -> Record:
    recalls: list[float] = []
    reciprocal: list[float] = []
    false_recall: list[float] = []
    by_type: dict[str, list[float]] = {}
    for item in items:
        ids = ranked.get(str(item["id"]))
        if ids is None:
            continue
        top = ids[:k]
        expected = {str(e) for e in item["expected_ids"]}
        if not expected:
            false_recall.append(1.0 if top else 0.0)
            continue
        recall = len(expected & set(top)) / len(expected)
        recalls.append(recall)
        by_type.setdefault(str(item["type"]), []).append(recall)
        rank = next((i for i, e in enumerate(top, 1) if e in expected), None)
        reciprocal.append(1.0 / rank if rank else 0.0)

    def mean(values: list[float]) -> float | None:
        return round(sum(values) / len(values), 4) if values else None

    return {
        f"recall_at_{k}": mean(recalls),
        "mrr": mean(reciprocal),
        "no_answer_false_recall": mean(false_recall),
        "answerable": len(recalls),
        "no_answer": len(false_recall),
        "recall_by_type": {kind: mean(values) for kind, values in sorted(by_type.items())},
    }


def run(
    questions: Path,
    data_root: Path,
    *,
    strategies: list[str],
    k: int,
    include_unconfirmed: bool,
    model: str | None,
) -> Record:
    _packaging_on_path()
    import semantic_memory as sm
    from inner_loop import MindStore
    from inner_loop_fts import RecallIndex
    from product_memory import MemoryStore

    _validate_layout(data_root)
    items = load_items(questions, include_unconfirmed=include_unconfirmed)
    corpora = {str(item["corpus"]) for item in items}
    store = MemoryStore(data_root / "memory.db") if "product" in corpora else None
    index = RecallIndex(MindStore(data_root)) if "mind" in corpora else None
    as_of = datetime.now(UTC).isoformat()
    report: Record = {
        "format": FORMAT + "/result",
        "k": k,
        "model": model or sm.embedding_model(),
        "questions": len(items),
        "index": {"status": "skipped", "embedded": 0, "embed_tokens": 0},
        "strategies": {},
        "per_item": {},
    }
    client: sm.SemanticClient | None = None
    unavailable: str | None = None
    if any(s != "fts" for s in strategies):
        try:
            client = sm.get_client(model or sm.embedding_model())
            before = client.usage.embed_tokens
            embedded = 0
            if store is not None:
                embedded += sm.sync_product(
                    store, client, limit=None, timeout=BACKFILL_TIMEOUT_SECONDS
                )
            if index is not None:
                embedded += sm.sync_recall(
                    index, client, [], limit=None, timeout=BACKFILL_TIMEOUT_SECONDS
                )
            report["index"] = {
                "status": "ok",
                "embedded": embedded,
                "embed_tokens": client.usage.embed_tokens - before,
            }
        except sm.SemanticError as error:
            unavailable = error.code
            report["index"] = {"status": "unavailable", "code": error.code, "embedded": 0}
    for strategy in strategies:
        if strategy != "fts" and (client is None or unavailable is not None):
            report["strategies"][strategy] = {"status": "unavailable", "code": unavailable}
            continue
        sm.clear_query_cache()  # each strategy pays (and reports) its own query tokens
        ranked: dict[str, list[str]] = {}
        latencies: list[float] = []
        tokens = 0
        error_code: str | None = None
        for item in items:
            question = str(item["question"])
            usage_before = client.usage.tokens() if client is not None else 0
            started = time.perf_counter()
            try:
                if item["corpus"] == "product":
                    assert store is not None
                    if strategy == "fts":
                        facts = store.lexical_search(question, k)
                    else:
                        assert client is not None
                        facts = sm.product_rank(
                            store, question, k, strategy=strategy, client=client, sync_limit=0
                        )
                    ids = [str(f["id"]) for f in facts]
                else:
                    assert index is not None
                    if strategy == "fts":
                        rows, _ = index.ranked_search(
                            question, [], as_of=as_of, k=k, deadline_ms=5000
                        )
                    else:
                        assert client is not None
                        rows, _ = sm.recall_rank(
                            index,
                            question,
                            [],
                            as_of=as_of,
                            k=k,
                            deadline_ms=5000,
                            strategy=strategy,
                            client=client,
                            sync_limit=0,
                        )
                    ids = [str(r["evidence_id"]) for r in rows]
            except sm.SemanticError as error:
                error_code = error.code
                break
            latencies.append((time.perf_counter() - started) * 1000)
            if client is not None and strategy != "fts":
                tokens += client.usage.tokens() - usage_before
            ranked[str(item["id"])] = ids
        if error_code is not None:
            report["strategies"][strategy] = {"status": "unavailable", "code": error_code}
            continue
        metrics = _score(items, ranked, k)
        metrics.update(
            status="ok",
            avg_latency_ms=round(sum(latencies) / len(latencies), 2) if latencies else None,
            query_tokens=tokens,
        )
        report["strategies"][strategy] = metrics
        for item_id, ids in ranked.items():
            report["per_item"].setdefault(item_id, {})[strategy] = ids
    return report


def table(report: Record) -> str:
    k = report["k"]
    header = f"{'strategy':<15}{'Recall@' + str(k):>10}{'MRR':>8}{'无答案误召回':>12}"
    header += f"{'平均耗时ms':>12}{'token':>9}"
    lines = [header]

    def cell(value: object, width: int) -> str:
        return f"{'-' if value is None else value:>{width}}"

    for name, metrics in cast(dict[str, Record], report["strategies"]).items():
        if metrics.get("status") != "ok":
            lines.append(f"{name:<15}unavailable ({metrics.get('code')})")
            continue
        lines.append(
            f"{name:<15}"
            + cell(metrics[f"recall_at_{k}"], 10)
            + cell(metrics["mrr"], 8)
            + cell(metrics["no_answer_false_recall"], 12)
            + cell(metrics["avg_latency_ms"], 12)
            + cell(metrics["query_tokens"], 9)
        )
    index = cast(Record, report["index"])
    lines.append(
        f"questions={report['questions']} model={report['model']} "
        f"index={index.get('status')} embedded={index.get('embedded')} "
        f"index_tokens={index.get('embed_tokens', 0)}"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0] if __doc__ else None)
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="sample candidate question templates")
    b.add_argument("--data-root", type=Path, required=True)
    b.add_argument("--out", type=Path, required=True)
    b.add_argument("--sample", type=int, default=10, help="documents per corpus")
    b.add_argument("--seed", type=int, default=20261024)
    b.add_argument("--force", action="store_true", help="overwrite an existing --out file")
    r = sub.add_parser("run", help="score strategies on a confirmed question file")
    r.add_argument("--questions", type=Path, required=True)
    r.add_argument("--data-root", type=Path, required=True)
    r.add_argument("--k", type=int, default=5)
    r.add_argument("--strategies", default=",".join(STRATEGIES))
    r.add_argument("--model", default=None, help="text-embedding-v4 | qwen3.7-text-embedding")
    r.add_argument("--include-unconfirmed", action="store_true")
    r.add_argument("--json-out", type=Path, default=None)
    r.add_argument("--force", action="store_true", help="overwrite an existing --json-out file")
    args = parser.parse_args(argv)
    if args.command == "build":
        try:
            payload = build(
                args.data_root, args.out, max(0, args.sample), args.seed, force=args.force
            )
        except ValueError as error:
            parser.error(str(error))
        print(f"wrote {len(payload['items'])} candidate items to {args.out} (confirmed=false)")
        return 0
    strategies = [s.strip() for s in str(args.strategies).split(",") if s.strip()]
    if not strategies or any(s not in STRATEGIES for s in strategies) or args.k < 1:
        parser.error("strategies must be from " + ",".join(STRATEGIES) + " and k >= 1")
    try:
        report = run(
            args.questions,
            args.data_root,
            strategies=strategies,
            k=args.k,
            include_unconfirmed=args.include_unconfirmed,
            model=args.model,
        )
    except ValueError as error:
        parser.error(str(error))
    print(table(report))
    if args.json_out is not None:
        try:
            _write_private(args.json_out, report, force=args.force)
        except ValueError as error:
            parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
