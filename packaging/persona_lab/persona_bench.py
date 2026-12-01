"""人格评测跑批 CLI：按生产组装路径生成回复，供 persona_eval 打分。

用法：
  JARVIS_EVAL_BASE_URL=... JARVIS_EVAL_MODEL=... JARVIS_EVAL_API_KEY=... \
    python3 -m persona_lab.persona_bench --arm baseline --out baseline.jsonl --workers 4
（工作目录 packaging/）

arm 语义：
  baseline = 旧提示词（detone=False，不重写）
  detone   = 新提示词 + 命中禁用表才重写
端点与密钥只从环境变量读，本文件不含任何凭证。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import persona_run
from .persona_eval import load_items

DEFAULT_ITEMS = Path(__file__).resolve().parent.parent.parent / "docs" / "eval" / "persona_v1.jsonl"

ARMS: dict[str, dict[str, bool]] = {
    "baseline": {"detone": False, "rewrite": False},
    "detone": {"detone": True, "rewrite": True},
    "detone_no_rewrite": {"detone": True, "rewrite": False},
}


def live_complete(temperature: float = 0.7, timeout: int = 90) -> Callable[[list[dict]], str]:
    base = os.environ.get("JARVIS_EVAL_BASE_URL", "").rstrip("/")
    model = os.environ.get("JARVIS_EVAL_MODEL", "")
    key = os.environ.get("JARVIS_EVAL_API_KEY", "")
    if not (base and model and key):
        raise SystemExit(
            "缺少模型环境变量：JARVIS_EVAL_BASE_URL / JARVIS_EVAL_MODEL / JARVIS_EVAL_API_KEY"
        )

    def complete(messages: list[dict]) -> str:
        body = json.dumps(
            {"model": model, "messages": messages, "temperature": temperature}
        ).encode("utf-8")
        req = urllib.request.Request(
            base + "/chat/completions",
            data=body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        )
        last: Exception | None = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                return (data["choices"][0]["message"]["content"] or "").strip()
            except Exception as exc:  # noqa: BLE001 - 重试后原样抛出
                last = exc
                time.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"model call failed: {type(last).__name__}")

    return complete


def run_arm(
    items: Sequence,
    complete: Callable[[list[dict]], str],
    arm: str,
    workers: int = 4,
) -> persona_run.RunResult:
    flags = ARMS[arm]
    merged = persona_run.RunResult()

    def one(item):
        res = persona_run.RunResult()
        persona_run.run_item(item, complete, detone=flags["detone"], rewrite=flags["rewrite"], result=res)
        return res

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for res in pool.map(one, items):
            merged.responses.update(res.responses)
            merged.latencies.extend(res.latencies)
            merged.prompt_chars.extend(res.prompt_chars)
            merged.rewrites += res.rewrites
    return merged


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="人格评测跑批")
    p.add_argument("--items", default=str(DEFAULT_ITEMS))
    p.add_argument("--arm", required=True, choices=sorted(ARMS))
    p.add_argument("--out", required=True)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--temperature", type=float, default=0.7)
    args = p.parse_args(argv)

    items = load_items(args.items)
    started = time.monotonic()
    res = run_arm(items, live_complete(args.temperature), args.arm, workers=args.workers)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as fh:
        for item in items:
            fh.write(
                json.dumps(
                    {"id": item.id, "text": res.responses.get(item.id, "")},
                    ensure_ascii=False,
                )
                + "\n"
            )
    print(
        f"arm={args.arm} n={len(res.responses)} rewrites={res.rewrites} "
        f"median_latency={res.median_latency()}s wall={time.monotonic() - started:.1f}s "
        f"mean_prompt_chars={sum(res.prompt_chars) // max(1, len(res.prompt_chars))}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
