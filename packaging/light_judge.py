"""The single exit for lightweight JSON judgments over a model line (00 §4.6).

两条线路：

1. **秘书线路**（默认，``route=None``）：走 ``secretary.http_completer``，行为与 P0 一致。
2. **钉住线路**（``route="pinned_ds_flash"``）：直连 77api 的 ``deepseek-v4.1-flash``
   **不思考档**。实测该中转会忽略 ``system`` 消息里的指令、把待判文本当聊天回答，所以
   指令与待判文本必须**合并进单条 user 消息**，请求体 ``thinking={"type":"disabled"}``、
   ``temperature=0``、无 ``system`` 角色；并且显式不走系统代理（``ProxyHandler({})``）。
   这条线路还带按 task 分项的每日调用计数与硬上限（``LIGHT_JUDGE_DAILY_CAP``）。

Any failure (no route, timeout, non-JSON, missing key, wrong type, over the daily cap)
returns ``None`` and never raises -- callers have their own conservative fallbacks.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Mapping

MODULE = "light_judge"
VERSION = "1.1"

MAX_RESPONSE_BYTES = 16384

# 待确认参数 轻判定超时，见方案附录 A（初值 15 秒）
DEFAULT_TIMEOUT = 15.0
MAX_TOKENS = 800

# ---------------------------------------------------------------- 钉住线路
#: 钉住线路的名字（调用方只认这个名字，不认 base_url/模型名）。
PINNED_DS_FLASH = "pinned_ds_flash"
#: 官方 OpenAI 兼容入口（2026-11-27 Sir 令：内部收件判定改走官方 DeepSeek）。
PINNED_BASE_URL = "https://api.deepseek.com/v1"
#: 实测钉住的模型：不思考档准确率 96%/95%，p50 2.3 秒、p95 2.7 秒（route-bench 证据）。
PINNED_MODEL = "deepseek-flash"
#: key 文件相对 JARVIS_BASE 的位置；只读，绝不打印、不落盘、不进日志。
PINNED_KEY_RELATIVE = "etc/jarvis/deepseek-official.key"
#: JARVIS_BASE 缺省值。
JARVIS_BASE_DEFAULT = "/Volumes/扩展硬盘/软件开发/JARVIS"

#: 待确认参数 LIGHT_JUDGE_DAILY_CAP：钉住线路每日调用硬上限（按 task 分项计数）。
LIGHT_JUDGE_DAILY_CAP = 20000
#: 上限可用环境变量覆盖（不改开关表，只覆盖这一个数值参数）。
DAILY_CAP_ENV = "JARVIS_LIGHT_JUDGE_DAILY_CAP"
#: pytest 进程里钉住线路默认**不联网**（避免测试打到付费中转）；显式放行才真发请求。
PINNED_ALLOW_IN_TESTS_ENV = "JARVIS_LIGHT_JUDGE_PINNED_ALLOW_IN_TESTS"

_PINNED_TRANSPORT = None  # 测试可整体替换：fn(url, body: bytes, headers, timeout) -> bytes
_MEM_USAGE: dict[str, dict[str, int]] = {}
_MEM_LOCK = threading.Lock()


def judge(task: str, system_prompt: str, user_payload: Mapping[str, Any], *,
          schema_keys: Mapping[str, type], timeout: float = DEFAULT_TIMEOUT,
          root: Path | None = None, route: str | None = None,
          daily_cap: int | None = None, body_text: str | None = None) -> dict[str, Any] | None:
    """Return a schema-checked dict, or ``None`` on any failure.

    ``route=None`` 保持现行秘书线路不变；``route=PINNED_DS_FLASH`` 走钉住线路。
    ``body_text`` 只在钉住线路上生效：调用方自己拼好整条 user 消息（该中转不认 system 角色）。
    """
    started = time.monotonic()
    ok = False
    digest = hashlib.sha256(
        json.dumps(dict(user_payload), ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    try:
        if route is None:
            checked = _judge_secretary(task, system_prompt, user_payload,
                                       schema_keys=schema_keys, timeout=timeout, root=root)
        else:
            checked = _judge_pinned(task, system_prompt, user_payload,
                                    schema_keys=schema_keys, timeout=timeout, root=root,
                                    route=route, daily_cap=daily_cap, body_text=body_text)
        ok = checked is not None
        return checked
    except Exception:  # noqa: BLE001 - 轻判定任何失败都只是 None
        return None
    finally:
        _record_usage(root, task, started, ok, digest)


# ------------------------------------------------------------------ 秘书线路

def _judge_secretary(task: str, system_prompt: str, user_payload: Mapping[str, Any], *,
                     schema_keys: Mapping[str, type], timeout: float,
                     root: Path | None) -> dict[str, Any] | None:
    import company_ledger
    import secretary

    endpoint = company_ledger.secretary_endpoint(None, allow_fallback=False)
    if not endpoint:
        return None
    model = company_ledger.role_setting(
        company_ledger.load_policy(root), "secretary", "model_id", secretary.DEFAULT_MODEL
    )
    complete = secretary.http_completer(
        endpoint["base_url"],
        endpoint["api_key"],
        model,
        timeout=timeout,
        max_tokens=MAX_TOKENS,
        api_mode=endpoint.get("api_mode", "chat_completions"),
        headers=endpoint.get("headers") or None,
    )
    raw = complete([
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": json.dumps(dict(user_payload), ensure_ascii=False)},
    ])
    parsed = _parse(raw)
    if parsed is None:
        return None
    return _check(parsed, schema_keys)


# ------------------------------------------------------------------ 钉住线路

def _test_process() -> bool:
    """是否 pytest 测试进程（与 redteam_gate 同一判定口径）。"""
    if str(os.environ.get("PYTEST_CURRENT_TEST") or "").strip():
        return True
    import sys

    return "pytest" in sys.modules and bool(str(os.environ.get("PYTEST_VERSION") or "").strip())


def _pinned_allowed_in_tests() -> bool:
    return str(os.environ.get(PINNED_ALLOW_IN_TESTS_ENV) or "").strip() == "1"


def jarvis_base() -> Path:
    return Path(os.environ.get("JARVIS_BASE") or JARVIS_BASE_DEFAULT)


def pinned_key_path(base: Path | None = None) -> Path:
    return (Path(base) if base is not None else jarvis_base()) / PINNED_KEY_RELATIVE


def _read_pinned_key() -> str:
    """只读 key 文件；空文件按不可用处理。返回值绝不打印、不落盘。"""
    token = pinned_key_path().read_text(encoding="utf-8").strip()
    if not token:
        raise RuntimeError("pinned key file is empty")
    return token


def pinned_messages(system_prompt: str, user_payload: Mapping[str, Any], *,
                    body_text: str | None = None) -> list[dict[str, str]]:
    """单条 user 消息：指令 + 待判输入。该中转会忽略 system 指令，故不设 system 角色。

    ``body_text`` 给定则整条 user 消息由调用方拼好（用于需要精确控制分段格式的判定）。
    """
    if body_text is not None:
        return [{"role": "user", "content": str(body_text)}]
    content = (str(system_prompt or "").rstrip() + "\n\n"
               + json.dumps(dict(user_payload), ensure_ascii=False))
    return [{"role": "user", "content": content}]


def pinned_body(system_prompt: str, user_payload: Mapping[str, Any], *,
                model: str = PINNED_MODEL, max_tokens: int = MAX_TOKENS,
                body_text: str | None = None) -> dict[str, Any]:
    """钉住线路的请求体：不思考档、temperature=0、无 system 角色。"""
    return {
        "model": model,
        "messages": pinned_messages(system_prompt, user_payload, body_text=body_text),
        "thinking": {"type": "disabled"},
        "temperature": 0,
        "max_tokens": max_tokens,
    }


def _pinned_post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> bytes:
    """POST 到中转并显式不走系统代理（``ProxyHandler({})``）。"""
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        return response.read(MAX_RESPONSE_BYTES)


def _daily_cap(daily_cap: int | None) -> int:
    if daily_cap is not None:
        return max(0, int(daily_cap))
    raw = str(os.environ.get(DAILY_CAP_ENV) or "").strip()
    if raw.isdigit():
        return int(raw)
    return LIGHT_JUDGE_DAILY_CAP


def _usage_dir(root: Path | None) -> Path | None:
    base_root = Path(root) if root is not None else (
        Path(os.environ["JARVIS_DATA_ROOT"]) if os.environ.get("JARVIS_DATA_ROOT") else None
    )
    if base_root is None:
        return None
    directory = Path(base_root) / "state" / "light_judge"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def _reserve_call(root: Path | None, task: str, cap: int) -> bool:
    """占一次调用额度：先计数再发请求；已到上限返回 False（这一次请求不发）。"""
    day = time.strftime("%Y-%m-%d", time.localtime())
    directory = _usage_dir(root)
    if directory is None:
        # 没有数据根：进程内计数，仍然守住上限。
        with _MEM_LOCK:
            bucket = _MEM_USAGE.setdefault(day, {})
            used = int(bucket.get(task, 0))
            if used >= cap:
                return False
            bucket[task] = used + 1
        return True
    path = directory / f"usage-{day}.json"
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except OSError:
        return False
    try:
        try:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        except Exception:  # noqa: BLE001 - 没锁也要动，最坏是少算几次
            pass
        blob = b""
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            blob += chunk
        try:
            state = json.loads(blob.decode("utf-8")) if blob else {}
        except Exception:  # noqa: BLE001
            state = {}
        tasks = state.get("tasks") if isinstance(state, dict) else None
        tasks = dict(tasks) if isinstance(tasks, dict) else {}
        used = int(tasks.get(task, 0) or 0)
        if used >= cap:
            return False
        tasks[task] = used + 1
        state = {"date": day, "cap": int(cap),
                 "total": sum(int(v) for v in tasks.values() if isinstance(v, int)),
                 "tasks": tasks}
        payload = json.dumps(state, ensure_ascii=False, sort_keys=True).encode("utf-8")
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, payload)
        return True
    finally:
        os.close(fd)


def usage_today(root: Path | None) -> dict[str, int]:
    """当天各 task 的已用调用数（排障/测量用；读不到就当 0）。"""
    day = time.strftime("%Y-%m-%d", time.localtime())
    directory = _usage_dir(root)
    if directory is None:
        with _MEM_LOCK:
            return dict(_MEM_USAGE.get(day) or {})
    try:
        state = json.loads((directory / f"usage-{day}.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    tasks = state.get("tasks") if isinstance(state, dict) else None
    return {str(k): int(v) for k, v in (tasks or {}).items() if isinstance(v, int)}


def _judge_pinned(task: str, system_prompt: str, user_payload: Mapping[str, Any], *,
                  schema_keys: Mapping[str, type], timeout: float, root: Path | None,
                  route: str, daily_cap: int | None, body_text: str | None = None) -> dict[str, Any] | None:
    if route != PINNED_DS_FLASH:
        return None
    if _test_process() and not _pinned_allowed_in_tests():
        # 测试进程默认绝不联网：钉住线路直接不可用，调用方走保守兜底。
        return None
    if not _reserve_call(root, task, _daily_cap(daily_cap)):
        return None  # 当日调用额度已用完
    token = _read_pinned_key()
    body = json.dumps(pinned_body(system_prompt, user_payload, body_text=body_text)).encode("utf-8")
    transport = _PINNED_TRANSPORT or _pinned_post
    raw_bytes = transport(
        str(PINNED_BASE_URL).rstrip("/") + "/chat/completions",
        body,
        {"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        max(0.001, float(timeout)),
    )
    payload = json.loads(raw_bytes.decode("utf-8"))
    choices = payload.get("choices") or []
    if not choices:
        return None
    raw = choices[0].get("message", {}).get("content") or ""
    parsed = _parse(raw)
    if parsed is None:
        return None
    return _check(parsed, schema_keys)


# ------------------------------------------------------------------ 校验/记录

def _parse(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, str):
        return None
    if len(raw.encode("utf-8")) > MAX_RESPONSE_BYTES:
        return None
    try:
        value = json.loads(raw)
    except Exception:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            value = json.loads(raw[start:end + 1])
        except Exception:
            return None
    return value if isinstance(value, dict) else None


def _check(value: Mapping[str, Any], schema_keys: Mapping[str, type]) -> dict[str, Any] | None:
    """按 schema 校验。``expected`` 可以是类型或类型元组；元组里含 ``NoneType`` 表示可缺省/可为 null。"""
    out: dict[str, Any] = {}
    for key, expected in schema_keys.items():
        allowed = expected if isinstance(expected, tuple) else (expected,)
        optional = type(None) in allowed
        if key not in value:
            if optional:
                out[key] = None
                continue
            return None
        item = value[key]
        if isinstance(item, bool) and bool not in allowed:
            return None  # True/False 不是数字，也不该冒充其它类型
        if not isinstance(item, allowed):
            return None
        out[key] = item
    return out


def _record_usage(root: Path | None, task: str, started: float, ok: bool, digest: str) -> None:
    """One usage line per call: task, milliseconds, ok, input hash prefix. No raw text."""
    try:
        import mode_flags

        base_root = Path(root) if root is not None else (
            Path(os.environ["JARVIS_DATA_ROOT"]) if os.environ.get("JARVIS_DATA_ROOT") else None
        )
        if base_root is None:
            return  # 没有数据根就不猜一个目录出来
        base = mode_flags.shadow_dir(base_root) / "light_judge"
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        line = json.dumps(
            {
                "task": str(task)[:60],
                "ms": int((time.monotonic() - started) * 1000),
                "ok": bool(ok),
                "input_sha256_16": digest,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        day = time.strftime("%Y-%m-%d", time.localtime())
        fd = os.open(base / f"{day}.jsonl", os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, (line + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    except Exception:  # noqa: BLE001 - 用量记录失败不影响判定
        return


def self_evaluate() -> dict[str, object]:
    """Static metadata only."""
    return {
        "module": MODULE,
        "domain": "light_judge",
        "current_version": VERSION,
        "known_limitations": [
            "只校验 JSON 形状与类型，不判断内容对错",
            "秘书线路不可用时一律返回 None，调用方必须有自己的保守兜底",
            "不重试：超时即判失败，避免拖慢对话主路径",
            "钉住线路不带 system 角色（77api 会忽略 system 里的指令），指令与待判文本并入单条 user 消息",
            "钉住线路有每日调用硬上限，超限直接 None（不排队不补发）",
        ],
        "max_response_bytes": MAX_RESPONSE_BYTES,
        "pinned_route": PINNED_DS_FLASH,
        "daily_cap": LIGHT_JUDGE_DAILY_CAP,
    }
