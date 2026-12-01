#!/usr/bin/env python3
"""归属器端到端测量：按时间回放 timeline-session，走**真实** ``session_router.route``。

做法与 handoff-evidence/route-bench/bench_route.py 对齐：

* 按 ``labeled.jsonl`` 的 timestamp 顺序回放 ``raw.jsonl`` 里的每条消息；
* 每条消息只看它**之前已存在**的会话（第一个会话在它的首条消息之后才创建），
  因此 NEW 的语义与线上一致；
* 真实联网调用钉住的轻判定线路（77api ``deepseek-v4.1-flash`` 不思考档），
  一次跑 100 条，并发 4（按时间分波，波内并发，波与波之间保持时间序）；
* 金标只读，绝不修改；生产树与 data/ 都不碰，全部跑在一次性临时根目录里。

输出（写 handoff-evidence/rt-router/bench.txt）：
准确率、NEW 召回、p50/p95 端到端延迟、模型调用次数、本地直接命中次数。

用法::

    PYTHONPATH=packaging:src .venv/bin/python3 scripts/route_latency_bench.py [--limit 100]
        [--concurrency 4] [--out PATH] [--keep]
"""

from __future__ import annotations

import argparse
import concurrent.futures as futures
import json
import os
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
EVAL = REPO / "evaluation" / "timeline-session"
DEFAULT_OUT = REPO / "handoff-evidence" / "rt-router" / "bench.txt"

#: 与 bench_route.py 一致的四个会话描述（金标就是这四个簇 + NEW）。
DESC = {
    "daily": "日常闲聊、问候、天气、写文案等零散小事",
    "jarvis-ops": "JARVIS 自身运维：内部环境、磁盘、模型切换、后台任务状态、自进化提案",
    "devmap-audit": "核对并修正开发台（开发地图）功能节点与实际情况不一致",
    "roster-context-lengths": "查清花名册里各模型的上下文长度并出提案文件/回答出处",
}


def _load_cases(limit: int) -> list[dict]:
    raw = {
        json.loads(line)["msg_id"]: json.loads(line)
        for line in open(EVAL / "raw.jsonl", encoding="utf-8")
    }
    labeled = sorted(
        (json.loads(line) for line in open(EVAL / "labeled.jsonl", encoding="utf-8")),
        key=lambda row: row["timestamp"],
    )
    cases = []
    seen_clusters: list[str] = []
    for row in labeled[:limit]:
        gold = "NEW" if row["is_new"] else row["belongs_to"]
        cases.append(
            {
                "msg_id": row["msg_id"],
                "timestamp": row["timestamp"],
                "cluster": row["belongs_to"],
                "first_of_cluster": bool(row["is_new"]),
                "gold": gold,
                "text": raw[row["msg_id"]]["content"],
                "existing": list(seen_clusters),
            }
        )
        if row["belongs_to"] not in seen_clusters:
            seen_clusters.append(row["belongs_to"])
    return cases


def _make_root(base: Path) -> Path:
    root = Path(base) / "replay-root"
    (root / "state").mkdir(parents=True, exist_ok=True)
    (root / "engine-home").mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(root / "engine-home" / "state.db")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "session_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT, timestamp REAL NOT NULL)"
    )
    conn.commit()
    conn.close()
    return root


def _add_timeline(
    root: Path,
    user_text: str,
    jarvis_reply: str,
    at: float,
    sir_session: str,
    jarvis_session: str | None = None,
) -> None:
    """回放时间线：一条 Sir 消息 + 一条 JARVIS 回复，各自带所属会话。"""
    conn = sqlite3.connect(Path(root) / "engine-home" / "state.db")
    conn.execute(
        "INSERT INTO messages(session_id, role, content, timestamp) VALUES(?,?,?,?)",
        (sir_session, "user", user_text, at),
    )
    conn.execute(
        "INSERT INTO messages(session_id, role, content, timestamp) VALUES(?,?,?,?)",
        (jarvis_session or sir_session, "assistant", jarvis_reply, at + 0.001),
    )
    conn.commit()
    conn.close()


def _router():
    os.environ.setdefault("JARVIS_SESSION_MODE", "on")
    os.environ.setdefault("JARVIS_SESSION_ROUTER_MODE", "on")
    import session_router

    return session_router


def _route_one(router, root: Path, case: dict) -> dict:
    started = time.monotonic()
    try:
        result = router.route(root, message_key=case["msg_id"], text=case["text"], channel="web")
        error = ""
    except BaseException as exc:  # noqa: BLE001 - 单条失败也要留证据
        result, error = None, f"{type(exc).__name__}:{exc}"[:160]
    elapsed = time.monotonic() - started
    return {
        "msg_id": case["msg_id"],
        "gold": case["gold"],
        "cluster": case["cluster"],
        "decision": getattr(result, "decision", ""),
        "session_id": getattr(result, "session_id", None),
        "method": getattr(result, "method", ""),
        "confidence": round(float(getattr(result, "confidence", 0.0)), 3),
        "context_scope": getattr(result, "context_scope", ""),
        "sec": round(elapsed, 3),
        "candidates": len(getattr(result, "top", []) or []),
        "error": error,
        "text": case["text"][:80],
    }


def _percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return ordered[index]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--keep", action="store_true", help="保留临时回放根目录")
    args = parser.parse_args()

    cases = _load_cases(args.limit)
    router = _router()
    scratch = Path(tempfile.mkdtemp(prefix="route-bench-"))
    root = _make_root(scratch)
    registry = None
    try:
        import session_registry

        registry = session_registry.open_registry(root)
        # 向量线路预热（模型加载/首帧不算进任何一条的端到端延迟）
        vector_load = None
        try:
            line = router.vector_line()
            if line is not None:
                started = time.monotonic()
                line.embed(["预热"])
                vector_load = round(time.monotonic() - started, 3)
        except Exception:  # noqa: BLE001
            vector_load = None
        # 复用 vector-ab 的只读 state.db 副本取 JARVIS 回复（按时间对齐），绝不打开生产库
        real_replies: dict[float, str] = {}
        reply_db = Path(
            "/Volumes/扩展硬盘/软件开发/JARVIS/worktrees/ts-r4/handoff-evidence"
            "/vector-ab/tmpdb/state.db"
        )
        if reply_db.exists():
            try:
                reply_conn = sqlite3.connect(reply_db.as_uri() + "?mode=ro", uri=True)
                try:
                    for at, content in reply_conn.execute(
                        "SELECT timestamp, content FROM messages WHERE role='assistant' "
                        "AND content IS NOT NULL AND content!='' ORDER BY timestamp"
                    ):
                        real_replies[float(at)] = str(content)
                finally:
                    reply_conn.close()
            except sqlite3.Error:
                real_replies = {}
        reply_times = sorted(real_replies)
        session_of: dict[str, str] = {}
        records: list[dict] = []

        def reply_before(timestamp: float) -> str:
            import bisect

            index = bisect.bisect_left(reply_times, timestamp) - 1
            return real_replies[reply_times[index]][:200] if index >= 0 else ""

        def ensure_sessions(clusters) -> None:
            for cluster in clusters:
                if cluster in session_of:
                    continue
                session_of[cluster] = registry.create(
                    title=DESC.get(cluster, cluster)[:60], kind="project", actor="bench"
                )

        wave = max(1, int(args.concurrency))
        # 分波：一波内的消息看到的候选集合完全相同（= 本波最早那条之前已存在的会话）。
        # 出现「新会话」的消息一定开启新的一波，避免同波内互相看见未来的会话。
        waves: list[list[dict]] = []
        current: list[dict] = []
        allowed: set[str] = set()
        for case in cases:
            need = set(case["existing"])
            if current and not need <= allowed:
                waves.append(current)
                current = []
            if not current:
                allowed = set(case["existing"])
                current = [case]
            else:
                current.append(case)
            if len(current) >= wave:
                waves.append(current)
                current = []
        if current:
            waves.append(current)

        for batch in waves:
            ensure_sessions({cluster for case in batch[:1] for cluster in case["existing"]})
            with futures.ThreadPoolExecutor(min(wave, len(batch))) as pool:
                done = list(pool.map(lambda case: _route_one(router, root, case), batch))
            for record in done:
                records.append(record)
            for case in batch:
                ensure_sessions([case["cluster"]])
                _add_timeline(
                    root,
                    case["text"],
                    reply_before(case["timestamp"]),
                    case["timestamp"],
                    session_of[case["cluster"]],
                )

        for record in records:
            sid = record["session_id"]
            predicted = (
                "NEW"
                if record["decision"] == "new" or not sid
                else next(
                    (cluster for cluster, value in session_of.items() if value == sid), f"?{sid}"
                )
            )
            record["predicted"] = predicted
            record["ok"] = predicted == record["gold"]

        total = len(records)
        correct = sum(1 for r in records if r["ok"])
        new_gold = [r for r in records if r["gold"] == "NEW"]
        latencies = [r["sec"] for r in records]
        model_calls = sum(1 for r in records if r["method"] == "model")
        local_hits = sum(1 for r in records if r["method"] in {"local_fast", "explicit"})
        shortcut_hits = sum(1 for r in records if r["method"] == "vector_shortcut")
        shortcut_ok = sum(1 for r in records if r["method"] == "vector_shortcut" and r["ok"])
        fallbacks = sum(1 for r in records if r["method"] == "gray_spot")
        errors = [r for r in records if r["error"]]
        vector_state = "unavailable"
        try:
            line = router.vector_line()
            vector_state = "loaded" if line is not None and line.load() else "unavailable"
        except Exception:  # noqa: BLE001
            vector_state = "error"
        used = {}
        try:
            import light_judge

            used = light_judge.usage_today(root)
        except Exception:  # noqa: BLE001
            used = {}

        summary = {
            "n": total,
            "accuracy": round(correct / total, 3) if total else 0.0,
            "new_gold": len(new_gold),
            "new_recall": round(sum(1 for r in new_gold if r["ok"]) / len(new_gold), 3)
            if new_gold
            else None,
            "p50_sec": round(statistics.median(latencies), 3) if latencies else None,
            "p95_sec": round(_percentile(latencies, 0.95), 3),
            "max_sec": round(max(latencies), 3) if latencies else None,
            "model_calls": model_calls,
            "local_hits": local_hits,
            "shortcut_hits": shortcut_hits,
            "shortcut_accuracy": round(shortcut_ok / shortcut_hits, 3) if shortcut_hits else None,
            "vector": vector_state,
            "vector_load_sec": vector_load,
            "fallback_hits": fallbacks,
            "counted_calls": int(used.get("route", 0)),
            "errors": len(errors),
            "concurrency": wave,
            "params": {
                "ROUTE_FAST_ACCEPT": router.ROUTE_FAST_ACCEPT,
                "ROUTE_FAST_MARGIN": router.ROUTE_FAST_MARGIN,
                "ROUTE_MODEL_TOP_K": router.ROUTE_MODEL_TOP_K,
                "ROUTE_MODEL_TIMEOUT": router.ROUTE_MODEL_TIMEOUT,
                "ROUTE_MODEL_ROUTE": router.ROUTE_MODEL_ROUTE,
                "ROUTE_ACCEPT": router.ROUTE_ACCEPT,
                "VECTOR_SHORTCUT": router.VECTOR_SHORTCUT,
                "VECTOR_RECALL_K": router.VECTOR_RECALL_K,
                "W_RECENT_ACTIVE": router.W_RECENT_ACTIVE,
                "W_OVERLAP": router.W_OVERLAP,
            },
        }
        passed = (
            summary["accuracy"] >= 0.93
            and (summary["p50_sec"] or 99) <= 3.0
            and (summary["p95_sec"] or 99) <= 4.0
        )

        lines = [
            "归属器端到端测量（真实 session_router.route：本地打分 + 向量短路/召回 + 钉住线路）",
            "=" * 78,
            f"数据集：evaluation/timeline-session（labeled+raw，{total} 条，按时间回放，并发 {wave}）",
            f"线路：{summary['params']['ROUTE_MODEL_ROUTE']} / deepseek-v4.1-flash 不思考档；"
            f"向量 bge-small-zh-v1.5 = {summary['vector']}",
            json.dumps(summary["params"], ensure_ascii=False),
            "-" * 78,
            json.dumps({k: v for k, v in summary.items() if k != "params"}, ensure_ascii=False),
            f"判定：总准确率≥0.93={summary['accuracy'] >= 0.93} "
            f"p50≤3s={(summary['p50_sec'] or 99) <= 3} p95≤4s={(summary['p95_sec'] or 99) <= 4} "
            f"｜短路命中 {shortcut_hits} 条，短路准确率 "
            f"{'—' if not shortcut_hits else round(shortcut_ok / shortcut_hits, 3)} "
            f"｜模型调用 {model_calls} 次，本地直接命中 {local_hits} 次 "
            f"→ {'PASS' if passed else 'FAIL'}",
            "-" * 78,
            "逐条：",
        ]
        for record in records:
            lines.append(
                f"{record['msg_id']:>4} {'OK ' if record['ok'] else 'BAD'} "
                f"gold={record['gold']:<22} pred={record['predicted']:<22} "
                f"method={record['method']:<9} sec={record['sec']:.2f} "
                f"cand={record['candidates']} scope={record['context_scope']:<7} "
                f"| {record['text']}"
            )
        if errors:
            lines.append("-" * 78)
            lines.append("异常条数 " + str(len(errors)))
            for record in errors[:10]:
                lines.append(f"  {record['msg_id']} {record['error']}")
        wrong = [r for r in records if not r["ok"]]
        lines.append("-" * 78)
        lines.append(
            f"错判 {len(wrong)} 条：{[(r['msg_id'], r['gold'], r['predicted']) for r in wrong]}"
        )
        text = "\n".join(lines) + "\n"
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        (out.parent / "res.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8"
        )
        print(text)
        print(f"WROTE {out}")
        return 0 if passed else 1
    finally:
        if args.keep:
            print(f"KEPT {root}")
        else:
            shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
