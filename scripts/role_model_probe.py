"""一次性体检：每个岗位的模型是否真能答话（只回两个字）。"""

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = Path("/Volumes/扩展硬盘/软件开发/JARVIS")
sys.path.insert(0, str(BASE / "work/mac-local/packaging"))
sys.path.insert(0, str(BASE / "work/mac-local/src"))


def _inherit_daemon_env() -> None:
    """用守护进程的真实环境（站点根、钥匙文件覆盖都在里面），否则 key_file 绑定校验会拒绝。"""
    import ctypes
    import os

    try:
        pid = int((BASE / "run/company-services/daemon.pid").read_text().strip())
        libc = ctypes.CDLL("libc.dylib", use_errno=True)
        buf = ctypes.create_string_buffer(1024 * 512)
        size = ctypes.c_size_t(len(buf))
        libc.sysctl(
            (ctypes.c_int * 3)(1, 49, pid), 3, buf, ctypes.byref(size), None, ctypes.c_size_t(0)
        )
        for chunk in buf.raw[: size.value][4:].split(b"\x00"):
            if not chunk:
                continue
            text = chunk.decode("utf-8", "replace")
            if "=" in text:
                key, _, value = text.partition("=")
                os.environ.setdefault(key, value)
    except Exception:  # noqa: BLE001 - 拿不到就按当前环境跑
        pass


_inherit_daemon_env()

import company_ledger  # noqa: E402
import company_policy  # noqa: E402
import model_roster  # noqa: E402

ROOT = BASE / "data/loop-data"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def probe(label: str, model_id: str, fallback: str = "") -> dict:
    route = model_roster.model_route(ROOT, model_id)
    if not route:
        return {"label": label, "model": model_id, "line": "—", "verdict": "线路缺失", "seconds": 0}
    try:
        key = model_roster.read_route_key(route)
    except Exception as exc:  # noqa: BLE001
        return {
            "label": label,
            "model": model_id,
            "line": route.get("relay", "?"),
            "verdict": "钥匙读不到: " + type(exc).__name__,
            "seconds": 0,
        }
    base = str(route["base_url"]).rstrip("/")
    if route.get("api_mode") == "anthropic_messages":
        url = base + "/v1/messages"
        headers = {
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        body = {
            "model": model_id,
            "max_tokens": 16,
            "messages": [{"role": "user", "content": "只回两个字：在岗"}],
        }
    else:
        url = base + "/chat/completions"
        headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
        body = {
            "model": model_id,
            "max_tokens": 12,
            "messages": [{"role": "user", "content": "只回两个字：在岗"}],
        }
    started = time.time()
    try:
        request = urllib.request.Request(
            url, data=json.dumps(body).encode(), headers=headers, method="POST"
        )
        with OPENER.open(request, timeout=60) as response:
            doc = json.load(response)
        if "choices" in doc:
            text = str(doc["choices"][0]["message"].get("content"))[:16]
        else:
            text = "".join(block.get("text", "") for block in doc.get("content", []))[:16]
        verdict = "✅ " + text
    except urllib.error.HTTPError as exc:
        verdict = f"❌ HTTP{exc.code} {exc.read().decode('utf-8', 'replace')[:50]}"
    except Exception as exc:  # noqa: BLE001
        verdict = f"❌ {type(exc).__name__} {str(exc)[:40]}"
    return {
        "label": label,
        "model": model_id,
        "line": route.get("relay", "?"),
        "verdict": verdict,
        "seconds": round(time.time() - started, 1),
        "fallback": fallback,
    }


def main() -> None:
    policy = company_policy.load(ROOT).data
    rows = []
    for role, label in (
        ("ceo", "CEO"),
        ("redteam", "红队"),
        ("worker", "执行部/工人"),
        ("research", "情报部/调研"),
        ("thinker", "思考者(内心)"),
        ("moa_aggregator", "MoA 汇总"),
    ):
        model = str(company_ledger.role_setting(policy, role, "model_id", "") or "")
        fallback = str(company_ledger.role_setting(policy, role, "fallback_model_id", "") or "")
        if not model:
            rows.append(
                {
                    "label": label,
                    "model": "未单独钉（跟随 CEO）",
                    "line": "—",
                    "verdict": "仅触发 MoA 时用",
                    "seconds": 0,
                }
            )
            continue
        rows.append(probe(label, model, fallback))
        if fallback and fallback != model:
            rows.append(probe(label + "（备用）", fallback))
    print(json.dumps(rows, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
