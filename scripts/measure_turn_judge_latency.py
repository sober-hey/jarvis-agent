"""只测不改：量 chat_launcher._launch_once 在 judge 固定 5s 延迟下的额外等待，
并确认 judge 结果是**迟到的追加行**（record_kind="judge_backfill"）而不是阻塞调用方。

用法（仓库根）：
  PYTHONPATH=packaging:src:voice \
    /opt/jarvis/packaging/runtime/engine-venv/bin/python3 scripts/measure_turn_judge_latency.py
本脚本是离线测量工具、无运行时接线，故放 scripts/ 而非 packaging/。

做法（全部在测试进程内 monkeypatch，不碰仓库代码）：
  * 用真实 chat_launcher._launch_once（含真实 daemon judge 线程 + 真实 append-only 回填）。
  * 假 HTTP 服务：对 /v1/chat/completions 固定 sleep 5s 再回合法分类 JSON。
  * 假引擎：subprocess.Popen 换成瞬时返回 {"ok":true,"text","session_id"} 的假进程。
  * binding/route 校验、protected_paths 等换成 no-op；trace 只把 _record_turn_traces
    换成「假装本轮行已写好，返回 True」，判词回填仍走真实 turn_trace.record_judge_backfill，
    因此可以直接从 trace 文件里读到迟到的那一行。
  * 同一 config，分别 JARVIS_TURN_JUDGE=off / shadow 各跑多次，计时。
"""

import json
import os
import statistics
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "packaging")
)
import chat_launcher as launcher  # noqa: E402
import turn_trace  # noqa: E402

DELAY = 5.0
prompt = "谢谢你啦"  # 规则层判不出（走模型），触发 5s HTTP
assert launcher.turn_judge.rules_classify(prompt) is None, "prompt 被规则层命中，需换一句"


class Binding:
    version = 1
    config_sha256 = "0" * 64
    data_root = "/tmp"
    data_root_sha256 = "0" * 64
    binding_sha256 = "0" * 64
    values = {}


class FakeProc:
    returncode = 0
    pid = 999999
    ENGINE_DELAY = 0.0

    def __init__(self, *a, **k):
        pass

    def communicate(self, input=None, timeout=None):
        if FakeProc.ENGINE_DELAY:
            time.sleep(FakeProc.ENGINE_DELAY)
        return json.dumps({"ok": True, "text": "hello", "session_id": "sess-1"}), ""

    def wait(self, timeout=None):
        return 0

    def poll(self):
        return 0

    def kill(self):
        pass

    def terminate(self):
        pass


class Provider(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        time.sleep(DELAY)
        content = json.dumps({"kind": "chat", "confidence": 0.5})
        payload = json.dumps(
            {
                "id": "x",
                "object": "chat.completion",
                "created": 1,
                "model": "fake-test-model",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": content},
                    }
                ],
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):
        pass


server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
threading.Thread(target=server.serve_forever, daemon=True).start()
PORT = server.server_port

cfg = {
    "model": "fake-test-model",
    "provider": "custom",
    "base_url": f"http://127.0.0.1:{PORT}/v1",
    "api_mode": "chat_completions",
    "context_length": 256000,
    "reasoning_effort": "high",
}
KEY = "FAKE-ONLY-NONSECRET-KEY"

# ---- monkeypatch（仅本测量进程内）----
launcher.checked_binding = lambda config, root, test_port: Binding()
launcher.binding_summary = lambda b: {}
# 本轮自己的行假装已写好：测量只关心调用方是否还等 judge
launcher._record_turn_traces = lambda *a, **k: True
launcher._cleanup_trace_captures = lambda *a, **k: None
launcher._prefetch_semantic_hits = lambda *a, **k: None
launcher.chat.validate_route = lambda *a, **k: None
launcher.chat.engine.environment = lambda root: dict(os.environ)
launcher.chat.home.protected_paths = lambda root: []
launcher.subprocess.Popen = FakeProc
Binding.values = {
    "base_url": cfg["base_url"],
    "model": cfg["model"],
    "provider": cfg["provider"],
    "api_mode": cfg["api_mode"],
    "context_length": cfg["context_length"],
}

# judge 完成耗时（用于证明分类确实 ~5s）
REAL_TURN_JUDGE = launcher.turn_judge  # 先存真模块，避免代理自递归
jtimes = []


class JudgeProxy:
    def judge_for_trace(self, *a, **k):
        t = time.monotonic()
        try:
            return REAL_TURN_JUDGE.judge_for_trace(*a, **k)
        finally:
            jtimes.append(time.monotonic() - t)


launcher.turn_judge = JudgeProxy()

root = Path(tempfile.mkdtemp(prefix="lat-root-", dir=Path.home()))
threads_before = threading.active_count()

# 直接探针：确认真实 judge 路径打到假 HTTP 时确实等 ~5s（与调用方无关）
_route_probe = {"base_url": cfg["base_url"], "api_key": KEY}
_t = time.monotonic()
_probe = REAL_TURN_JUDGE.judge_for_trace(prompt, _route_probe)
probe_ms = (time.monotonic() - _t) * 1000.0

_run = {"n": 0}


def backfill_rows(attempt_id):
    path = root / turn_trace.DIR_NAME / turn_trace.CURRENT_NAME
    if not path.exists():
        return []
    rows = []
    for line in path.read_text("utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if record.get("attempt_id") == attempt_id and record.get("record_kind") == "judge_backfill":
            rows.append(record)
    return rows


def once(mode, engine_delay=0.0, watch_backfill=False):
    _run["n"] += 1
    attempt = f"lat-{mode}-{_run['n']}"
    os.environ["JARVIS_TURN_JUDGE"] = mode
    FakeProc.ENGINE_DELAY = engine_delay
    t = time.monotonic()
    r = launcher._launch_once(cfg, KEY, prompt, root, None, test_port=None, attempt_id=attempt)
    elapsed = (time.monotonic() - t) * 1000.0
    if not watch_backfill:
        return elapsed, r, attempt
    deadline = time.monotonic() + DELAY + 5.0
    while time.monotonic() < deadline:
        if backfill_rows(attempt):
            break
        time.sleep(0.02)
    return elapsed, r, attempt


off_rows = [once("off") for _ in range(3)]
shadow_rows = [once("shadow", watch_backfill=True) for _ in range(3)]
off = [row[0] for row in off_rows]
shadow = [row[0] for row in shadow_rows]
# 附加场景：引擎本身也要 4s（模拟真实生成耗时），看 judge 是否还吃掉额外时间
off_e4 = [once("off", 4.0)[0] for _ in range(2)]
shadow_e4 = [once("shadow", 4.0)[0] for _ in range(2)]
# 回填落地时刻（相对调用返回）与内容
backfill_probe = []
for elapsed, _r, attempt in shadow_rows:
    rows = backfill_rows(attempt)
    backfill_probe.append(
        {
            "attempt_id": attempt,
            "call_ms": round(elapsed, 1),
            "backfill_rows": len(rows),
            "backfill_judge": rows[0].get("judge") if rows else None,
            "backfill_elapsed_ms": rows[0].get("elapsed_ms") if rows else None,
        }
    )
FakeProc.ENGINE_DELAY = 0.0
# 等后台 judge 线程收尾
time.sleep(DELAY + 0.5)
threads_after = threading.active_count()
server.shutdown()
server.server_close()

print(
    json.dumps(
        {
            "prompt": prompt,
            "delay_seconds": DELAY,
            "trace_mode": launcher.turn_trace.mode(),
            "judge_mode_env": os.environ.get("JARVIS_TURN_JUDGE"),
            "direct_probe_ms": round(probe_ms, 1),
            "direct_probe_result": _probe,
            "off_ms": [round(x, 1) for x in off],
            "shadow_ms": [round(x, 1) for x in shadow],
            "off_median_ms": round(statistics.median(off), 1),
            "shadow_median_ms": round(statistics.median(shadow), 1),
            "extra_median_ms": round(statistics.median(shadow) - statistics.median(off), 1),
            "engine4s_off_ms": [round(x, 1) for x in off_e4],
            "engine4s_shadow_ms": [round(x, 1) for x in shadow_e4],
            "engine4s_extra_median_ms": round(
                statistics.median(shadow_e4) - statistics.median(off_e4), 1
            ),
            "judge_thread_elapsed_ms": [round(x * 1000, 1) for x in jtimes],
            "backfill_probe": backfill_probe,
            "threads_before": threads_before,
            "threads_after": threads_after,
        },
        ensure_ascii=False,
        indent=2,
    )
)
