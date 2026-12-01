"""模型调用失败的推送（Sir 2026-11-18 令：任何模型"重复调用失败"都要推到手机 App）。

规则：
- 同一 (模型, 错误码) 在 30 分钟窗口内累计失败达到 2 次即推送，之后每再累计 3 次推一次；
- 同一 (模型, 错误码) 最多 10 分钟推一次，避免刷屏；
- 推送用 spend_notify.send_text（Bark），失败只记日志，绝不影响主流程。

状态存在 <data_root>/model-alerts.json，进程重启不丢；文件损坏时按空状态处理。
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

_LOG = logging.getLogger(__name__)

WINDOW_S = 30 * 60
FIRST_AT = 2
EVERY_AFTER = 3
MIN_INTERVAL_S = 10 * 60


def _state_path(root) -> Path:
    return Path(root) / "model-alerts.json"


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def _save(path: Path, data: dict) -> None:
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


def note_failure(root, model: str, code: str, *, detail: str = "", now: float | None = None) -> bool:
    """记一次失败；满足阈值时推送到手机。返回是否真的推了。"""
    now = time.time() if now is None else float(now)
    model = str(model or "?")[:80]
    code = str(code or "unknown")[:40]
    path = _state_path(root)
    data = _load(path)
    key = f"{model}|{code}"
    row = data.get(key) or {}
    if now - float(row.get("window_start") or 0) > WINDOW_S:
        row = {"window_start": now, "count": 0, "last_push": row.get("last_push", 0)}
    row["count"] = int(row.get("count") or 0) + 1
    row["last_at"] = now
    data[key] = row
    _save(path, data)

    count = row["count"]
    last_push = float(row.get("last_push") or 0)
    should = count == FIRST_AT or (count > FIRST_AT and (count - FIRST_AT) % EVERY_AFTER == 0)
    if not should or now - last_push < MIN_INTERVAL_S:
        return False

    body = (
        f"模型：{model}\n"
        f"错误：{code}\n"
        f"30 分钟内第 {count} 次失败\n"
        f"时间：{time.strftime('%m-%d %H:%M:%S', time.localtime(now))}"
    )
    if detail:
        body += "\n详情：" + str(detail)[:300]

    # 把这次 Bark 推送同步落进 system-alerts 账本：iPhone 客户端可用
    # GET /v1/system-alerts 拉到同一条告警在 App 内显示，即便本次 Bark 没送达。
    # 落账失败绝不能影响调用链。
    try:
        import system_alerts

        system_alerts.record(
            root, level="critical", source="model", message=body, created_at=now
        )
    except Exception:  # noqa: BLE001 - 告警存储失败不能影响调用链
        pass

    try:
        import spend_notify

        spend_notify.send_text("模型调用反复失败", body, group="jarvis-model-alert")
    except Exception as exc:  # noqa: BLE001 - 推送失败不能影响调用链
        _LOG.warning("model_alert_push_failed: %s", type(exc).__name__)
        return False
    row["last_push"] = now
    data[key] = row
    _save(path, data)
    return True


def self_evaluate() -> dict:
    return {"module": "model_alerts", "pushes_on": "same model+code failing >=2 times in 30min",
            "throttle_s": MIN_INTERVAL_S, "transport": "spend_notify.send_text (Bark)"}
