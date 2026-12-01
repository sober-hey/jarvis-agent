"""CEO-line lightweight JSON judgments: the same exit shape as :mod:`light_judge`,
but routed over the CEO model line instead of the secretary line.

Formal rule (Sir 2026-11-23R4): Session attribution and direction change are pure
JARVIS-internal matters. When the light (secretary) judge cannot decide, JARVIS must
carry context to the CEO and let the CEO adjudicate — never bounce the question back
to Sir. This module is that "ask the CEO" exit.

``judge`` mirrors :func:`light_judge.judge`: identical ``_parse``/``_check`` and usage
logging, ``None`` on any failure. The only difference is the transport:
``ceo.completer_for(None, company_ledger.load_policy(root), root=root, timeout=timeout)``.
It never edits any model configuration.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Mapping

from light_judge import MAX_RESPONSE_BYTES, _check, _parse

MODULE = "ceo_judge"
VERSION = "1.0"

# CEO 判定给更长超时（它是重活，不是对话热路径的秒级补分）
DEFAULT_TIMEOUT = 120.0
MAX_TOKENS = 1200


def judge(task: str, system_prompt: str, user_payload: Mapping[str, Any], *,
          schema_keys: Mapping[str, type], timeout: float = DEFAULT_TIMEOUT,
          root: Path | None = None, max_tokens: int = MAX_TOKENS) -> dict[str, Any] | None:
    """Return a schema-checked dict, or ``None`` on any failure (never raises)."""
    started = time.monotonic()
    ok = False
    digest = hashlib.sha256(
        json.dumps(dict(user_payload), ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    try:
        import company_ledger
        import ceo

        complete = ceo.completer_for(
            None, company_ledger.load_policy(root), root=root, timeout=timeout)
        if complete is None:
            return None
        raw = complete([
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(dict(user_payload), ensure_ascii=False)},
        ])
        parsed = _parse(raw)
        if parsed is None:
            return None
        checked = _check(parsed, schema_keys)
        ok = checked is not None
        return checked
    except Exception:  # noqa: BLE001 - CEO 判定任何失败都只是 None
        return None
    finally:
        _record_usage(root, task, started, ok, digest)


def _record_usage(root: Path | None, task: str, started: float, ok: bool, digest: str) -> None:
    """One usage line per call: task, milliseconds, ok, input hash prefix. No raw text."""
    try:
        import mode_flags

        base_root = Path(root) if root is not None else (
            Path(os.environ["JARVIS_DATA_ROOT"]) if os.environ.get("JARVIS_DATA_ROOT") else None
        )
        if base_root is None:
            return  # 没有数据根就不猜一个目录出来
        base = mode_flags.shadow_dir(base_root) / "ceo_judge"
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
    """Static metadata only: no database, no network, no environment read."""
    return {
        "module": MODULE,
        "domain": "ceo_judge",
        "current_version": VERSION,
        "known_limitations": [
            "与 light_judge 同形状/同校验，只是换 CEO 线路；失败一律 None",
            "不重试：单次调用超时即判失败，重试策略由调用方（assess_direction / 待重判队列）决定",
            "CEO 线路断线时经 ceo.completer_for 自带的代班/告警路径处理，本模块不额外重试",
        ],
        "default_timeout": DEFAULT_TIMEOUT,
        "max_response_bytes": MAX_RESPONSE_BYTES,
    }
