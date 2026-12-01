#!/usr/bin/env python3
"""给 JARVIS 发一条主人消息并等它的回答。

先走 type=chat（守护进程最多等 30 秒）；超时就拿 request_id 用 type=chat_result
轮询，直到回答落库或到 --wait 上限（默认 600 秒）。
用法：echo "消息" | jarvis-say [--wait 秒] [--socket 路径]
"""

# Direct script execution must also find the shared product layout.
import sys as _site_sys
from pathlib import Path as _SitePath

_site_repo = next(
    p for p in _SitePath(__file__).resolve().parents if (p / "packaging/site_paths.py").is_file()
)
_site_sys.path.insert(0, str(_site_repo / "packaging"))
import argparse  # noqa: E402
import json  # noqa: E402
import socket  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402

from site_paths import site_path as _site_path  # noqa: E402


def call(path, payload, timeout=40):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(path)
    try:
        s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    finally:
        s.close()
    return json.loads(buf.split(b"\n")[0].decode("utf-8", "replace"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--wait", type=int, default=600)
    ap.add_argument("--socket", default=_site_path("/run/jarvis/jarvis.sock"))
    args = ap.parse_args()
    text = sys.stdin.read().strip()
    if not text:
        sys.exit("empty text")
    start = time.time()
    first = call(args.socket, {"type": "chat", "text": text})
    if "reply" in first:
        print(f"[{time.time() - start:.1f}s]")
        print(first["reply"])
        return 0
    identity = first.get("request_id")
    if first.get("error") != "reply_timeout" or not identity:
        print(json.dumps(first, ensure_ascii=False))
        return 1
    while time.time() - start < args.wait:
        time.sleep(3)
        out = call(args.socket, {"type": "chat_result", "request_id": identity}, timeout=10)
        if "reply" in out:
            print(f"[{time.time() - start:.1f}s request_id={identity}]")
            print(out["reply"])
            return 0
        if out.get("error"):
            print(json.dumps(out, ensure_ascii=False))
            return 1
    print(json.dumps({"error": "still_pending", "request_id": identity}, ensure_ascii=False))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
