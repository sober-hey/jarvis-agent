"""关键岗位模型断线的告警（2026-11-22 Sir：这些事必须让我知道）。

Sir 的原话：「关键岗位的模型如果失败，要及时通知我」，「我要知道的消息是 CEO 模型
断线的情况」。所以这里只做一件事：把「某个岗位的模型这一路全不通」这件事落到
``system-alerts.jsonl``（手机告警台），并且**同一岗位同一原因一小时内只报一条**，
不让模型抽风刷屏。

不写日志、不做重试、不决定降级——调用方自己决定怎么继续；本模块只负责让人知道。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

#: 同一 (role, reason) 的静默窗口（秒）。
ALERT_WINDOW_SECONDS = 3600.0

_LAST_SENT: dict[tuple[str, str], float] = {}

#: 关键岗位的人话名，直接进告警正文。
ROLE_NAMES = {
    "ceo": "CEO（规划/验收）",
    "secretary": "秘书（分流）",
    "redteam": "红队（评审）",
    "thinker": "思考者（内心循环）",
    "worker": "执行部（干活）",
    "research": "调研",
}


def _reason_key(reason: object) -> str:
    """把错误压成一个稳定的粗分类，避免每句报错都算「新原因」。"""

    text = str(reason or "").strip().lower()
    for marker, label in (
        ("eof", "线路中断"),
        ("timeout", "超时"),
        ("timed out", "超时"),
        ("404", "模型不存在/无账号承载"),
        ("not supported", "模型不存在/无账号承载"),
        ("exhausted", "号池耗尽"),
        ("401", "凭据失效"),
        ("402", "余额不足"),
        ("403", "被拒绝"),
        ("429", "限流"),
        ("502", "上游故障"),
        ("503", "上游故障"),
        ("500", "上游故障"),
    ):
        if marker in text:
            return label
    return "调用失败"


def alert_role_down(
    root: Path | str | None,
    role: str,
    model: object,
    reason: object,
    *,
    now: float | None = None,
) -> bool:
    """落一条「岗位模型断线」告警；返回是否真的写了（静默窗口内返回 False）。"""

    if root is None:
        return False
    moment = time.time() if now is None else float(now)
    label = _reason_key(reason)
    key = (str(role), label)
    last = _LAST_SENT.get(key)
    if last is not None and moment - last < ALERT_WINDOW_SECONDS:
        return False
    _LAST_SENT[key] = moment
    try:
        import system_alerts

        system_alerts.record(
            Path(root),
            level="critical" if role == "ceo" else "warning",
            source="role_health",
            message=(
                f"关键岗位模型断线：{ROLE_NAMES.get(str(role), role)} → {model or '未指定'}"
                f"（{label}）。这是「这个岗位现在干不了活」，不是单次失败。"
            ),
            alert_id=f"role-down-{role}-{abs(hash(label)) % 100000}-{int(moment // ALERT_WINDOW_SECONDS)}",
        )
    except Exception:  # noqa: BLE001 - 告警存储坏了也不能拖垮业务调用
        return False
    return True


def reset() -> None:
    """测试用：清掉静默窗口状态。"""

    _LAST_SENT.clear()


def self_evaluate() -> dict[str, Any]:
    return {
        "module": "role_alerts",
        "scope": "critical role model down notifications",
        "window_seconds": ALERT_WINDOW_SECONDS,
    }
