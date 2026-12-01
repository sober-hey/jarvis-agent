#!/usr/bin/env python3
"""JARVIS 服务器侧 iMessage 出站：把消息放进中继队列，等 Sir 的 Mac 发出后回执。

outreach.RealIMessageAdapter 用 `python im_relay_send.py --to <号码> --signature JARVIS <正文>`
调用本脚本（JARVIS_IM_SEND_SCRIPT 指过来），按它的约定回话：
- 退出 0 + 一行 JSON 且 ok=true  → 已发出
- 非 0 退出                        → 确定没发（还在队列里就撤回）
- 退出 0 + 非 JSON                 → 结果未知（Mac 已取走但没等到回执），上层不得重发

收件人只认 JARVIS_IMESSAGE_SIR；Mac 端也不读这里的号码，只发给 Sir 本人。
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
import os  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
import uuid  # noqa: E402
from pathlib import Path  # noqa: E402

from site_paths import site_path as _site_path  # noqa: E402

SPOOL = Path(os.environ.get("JARVIS_IM_SPOOL", _site_path("/var/lib/jarvis/im-spool")))
WAIT_SECONDS = int(os.environ.get("JARVIS_IM_RELAY_WAIT", "110"))  # outreach 的超时是 120
MAX_TEXT = 4000


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--to", required=True)
    ap.add_argument("--signature", default="JARVIS")
    ap.add_argument("text", nargs="*")
    a = ap.parse_args()
    text = " ".join(a.text).strip()
    if not text:
        print("empty message", file=sys.stderr)
        return 2
    if a.to != os.environ.get("JARVIS_IMESSAGE_SIR"):
        print("recipient is not Sir", file=sys.stderr)
        return 2
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT]
    ident = uuid.uuid4().hex
    outbox, receipts = SPOOL / "outbox", SPOOL / "receipts"
    item = {"id": ident, "text": text, "signature": a.signature, "created_at": time.time()}
    tmp = outbox / f".{ident}.tmp"
    tmp.write_text(json.dumps(item, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o660)
    os.replace(tmp, outbox / f"{ident}.json")

    deadline = time.time() + WAIT_SECONDS
    receipt = receipts / f"{ident}.json"
    while time.time() < deadline:
        if receipt.exists():
            data = receipt.read_text(encoding="utf-8").strip()
            print(data)
            return 0
        time.sleep(2)
    # 超时：还没被取走就撤回 → 确定没发
    try:
        os.replace(outbox / f"{ident}.json", SPOOL / "cancelled" / f"{ident}.json")
        print("relay_not_picked_up", file=sys.stderr)
        return 3
    except FileNotFoundError:
        pass
    print(f"UNKNOWN relay picked up {ident} but no receipt within {WAIT_SECONDS}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
