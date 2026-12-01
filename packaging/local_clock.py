"""Sir 的当地时间（Asia/Shanghai），与服务器 UTC 时间戳分开表述。

2026-10-28 故障：内循环 clock 事件原来只有 UTC 时间戳，模型把 00:24 UTC
当成午夜，在 08:24 CST 生成并发出了一条「午夜已过」的主动邮件。时间戳本身
没错，错在没有任何地方说明它是 UTC、也没有地方给出本地钟点。

时区固定用 zoneinfo 的 Asia/Shanghai，不读 TZ 环境变量：生产服务器、临时
容器和测试进程的 TZ 设置各不相同，Sir 的作息只有一种。
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

LOCAL_TZ_NAME = "Asia/Shanghai"
LOCAL_TZ = ZoneInfo(LOCAL_TZ_NAME)
WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def to_local(moment: datetime | None = None) -> datetime:
    """UTC（或 naive，按 UTC 解释）→ 北京时间 aware datetime。"""
    if moment is None:
        return datetime.now(UTC).astimezone(LOCAL_TZ)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(LOCAL_TZ)


def local_stamp(moment: datetime | None = None) -> str:
    """给人看的本地时间：``2026-10-28 08:24 周三``。"""
    local = to_local(moment)
    return f"{local:%Y-%m-%d %H:%M} {WEEKDAYS[local.weekday()]}"


def clock_fields(moment: datetime | None = None) -> dict[str, str]:
    """clock 事件 data 里的本地时间字段；``round`` 仍由调用方给出。"""
    return {"local": local_stamp(moment), "tz": LOCAL_TZ_NAME}


def self_evaluate() -> dict[str, object]:
    """Report this shared clock utility's static wiring; never reads the wall clock.

    Integration-registry admission/self-audit hook only. It does NOT prove that
    callers use the local zone correctly, nor that any timestamp is correct.
    """

    return {
        "module": "local_clock",
        "domain": "shared local clock helper (Asia/Shanghai aware timestamps)",
        "importers": ["inner_runtime", "chat_entry", "outreach"],
        "known_limitations": [
            "Pure formatting/zone helper; owns no state, no mind/KG projection and no UI.",
            (
                "Declared as FEATURE so the registry can account for an imported module; "
                "audit note: this is a shared clock tool, not a user-facing capability."
            ),
            "Static listing only; not proof that consumers format time correctly.",
        ],
    }
