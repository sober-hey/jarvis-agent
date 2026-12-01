"""P0 缺陷修复 3（复审低项）：presenter 去重/消费的跨进程原子化。

* ``notify_sir`` 的 dedupe 读-判-写用 ``state/escalation/.dedupe.lock`` 文件锁（fcntl.flock）包住：
  两个真子进程各 40 次同 key 同日 notify_sir → 账里恰 1 条。
* ``presenter.consume`` 的“读游标→投递→推进游标”同样加锁：两进程并发 → 每条只投 1 次。

负控：去掉 ``_state_lock``（换成空上下文 / 不加锁）→ 并发用例变红（出现重复）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import escalation_gate
import internal_bus
import presenter

PKG = os.path.dirname(os.path.abspath(presenter.__file__))


def _env(root, **extra):
    env = dict(os.environ,
               JARVIS_DATA_ROOT=str(root),
               JARVIS_INTERNAL_BUS_DB=str(root / "internal-bus.db"),
               PYTHONPATH=PKG)
    env.update({k: str(v) for k, v in extra.items()})
    return env


def _run_concurrently(code, env, n=2):
    procs = [subprocess.Popen([sys.executable, "-c", code], env=env) for _ in range(n)]
    for p in procs:
        p.wait(timeout=180)
    return [p.returncode for p in procs]


def test_notify_sir_dedupe_cross_process_exactly_one(tmp_path):
    ts = 1764000000.0                      # 固定时刻（Asia/Shanghai 同一自然日）
    code = (
        "import os, presenter\n"
        "root = os.environ['ROOT']; ts = float(os.environ['TS'])\n"
        "for _ in range(40):\n"
        "    presenter.notify_sir(root, kind='retry_exhausted', text='重试耗尽',\n"
        "                         source='retry_policy', dedupe_key='k1', now=ts)\n"
    )
    env = _env(tmp_path, ROOT=tmp_path, TS=ts)
    assert _run_concurrently(code, env, n=2) == [0, 0]
    path = escalation_gate.account_dir(tmp_path) / "digest.jsonl"
    recs = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rec = json.loads(line)
            if rec.get("dedupe_key") == "k1":
                recs.append(rec)
    assert len(recs) == 1                  # 两进程 80 次同 key → 只记一条


def test_consume_cross_process_no_duplicate_delivery(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("JARVIS_INTERNAL_BUS_DB", str(tmp_path / "internal-bus.db"))
    k = 20
    for i in range(k):
        internal_bus.publish(tmp_path, topic="internal.task.done", sender="feature_guard",
                             kind="escalation", body={"text": f"m{i}"}, recipient="presenter")
    code = (
        "import os, presenter\n"
        "presenter.consume(os.environ['ROOT'])\n"
    )
    env = _env(tmp_path, ROOT=tmp_path)
    assert _run_concurrently(code, env, n=2) == [0, 0]
    path = escalation_gate.account_dir(tmp_path) / "internal.jsonl"
    texts = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                texts.append(json.loads(line).get("text"))
    # 每条消息恰好投递一次（无重复、无遗漏）
    assert sorted(texts) == sorted(f"m{i}" for i in range(k))
