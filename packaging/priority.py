"""优先级纯打分：六因素 + 老化（P4 F4.3，纯函数、无 IO）。

分数 = 类别倍数 × (紧急 + 重要 + 风险 + 下游被阻塞数 + 是否卡着需 Sir 决策 + 截止临近加分) + 老化项。
权重与类别倍数全部是待确认参数（附录 A `PRIORITY_W*` / `STARVATION_MAX`），只作常量引用，不写死使用点。
本模块不连库、不调模型、不联网，仅提供纯函数与静态自评。
"""

from __future__ import annotations

import mode_flags

MODULE = "priority"
VERSION = "1.0"

# ---------------------------------------------------------------- 待确认参数
# 权重（裁决 D-P4-1；数值待确认参数 PRIORITY_W*，见方案附录 A）
PRIORITY_W_URGENCY = 1.0     # 待确认参数 PRIORITY_W_U，见方案附录 A
PRIORITY_W_IMPORTANCE = 1.0  # 待确认参数 PRIORITY_W_I，见方案附录 A
PRIORITY_W_RISK = 0.8        # 待确认参数 PRIORITY_W_R，见方案附录 A
PRIORITY_W_DOWNSTREAM = 0.5  # 待确认参数 PRIORITY_W_D，见方案附录 A
PRIORITY_W_BLOCKS_SIR = 2.0  # 待确认参数 PRIORITY_W_S，见方案附录 A
PRIORITY_W_DEADLINE = 3.0    # 待确认参数 PRIORITY_W_DL，见方案附录 A
PRIORITY_W_AGING = 9.0       # 待确认参数 PRIORITY_W_AGING，见方案附录 A
#: 老化地平线（秒）：约等于饥饿上限 STARVATION_MAX 的建议初值 4 小时（见附录 A）
AGING_HORIZON_S = 4 * 3600.0          # 待确认参数 STARVATION_MAX，见方案附录 A
#: 截止临近加分窗口（秒），自申报参数 DEADLINE_WINDOW_S（已在交接文件登记）
DEADLINE_WINDOW_S = 24 * 3600.0
# 类别倍数（待确认参数 PRIORITY_W_CLASS，见方案附录 A）
CLASS_MULT = {                # 待确认参数 PRIORITY_W_CLASS，见方案附录 A
    "default": 1.0,
    "project": 1.0,
    "research": 0.9,
    "routine": 0.8,
    "sir": 1.2,
}

_RISK_SCALE = {"高": 1.0, "中": 0.6, "低": 0.0,
               "high": 1.0, "medium": 0.6, "low": 0.0, "": 0.0}


def applied() -> bool:
    """本阶段开关是否非 off（供取活侧决定是否改用优先级排序）。"""
    try:
        return mode_flags.mode("JARVIS_COORD_MODE") != "off"
    except Exception:
        return False


def _clamp_level(value: int) -> int:
    try:
        level = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, min(4, level))


def _risk_value(risk: str) -> float:
    return _RISK_SCALE.get(str(risk), 0.0)


def score(*, sir_class: str | None, urgency: int, importance: int, risk: str,
          downstream_blocked: int, blocks_sir_decision: bool,
          deadline_in_s: float | None, waited_s: float,
          class_key: str = "default") -> tuple[float, dict]:
    """返回 (分数, 原因字典)。原因各分项之和 == 分数（可对账）。"""
    urgency = _clamp_level(urgency)
    importance = _clamp_level(importance)
    risk_v = _risk_value(risk)
    downstream = max(0, int(downstream_blocked or 0))
    blocks = 1.0 if blocks_sir_decision else 0.0
    mult = float(CLASS_MULT.get(class_key, 1.0))

    if deadline_in_s is None:
        deadline_term = 0.0
    elif deadline_in_s <= 0:
        deadline_term = 1.0
    else:
        deadline_term = max(0.0, 1.0 - float(deadline_in_s) / DEADLINE_WINDOW_S)

    urgency_term = mult * PRIORITY_W_URGENCY * urgency
    importance_term = mult * PRIORITY_W_IMPORTANCE * importance
    risk_term = mult * PRIORITY_W_RISK * risk_v
    downstream_term = mult * PRIORITY_W_DOWNSTREAM * downstream
    blocks_term = mult * PRIORITY_W_BLOCKS_SIR * blocks
    deadline_score = mult * PRIORITY_W_DEADLINE * deadline_term

    waited = max(0.0, float(waited_s or 0.0))
    aging = PRIORITY_W_AGING * min(1.0, waited / AGING_HORIZON_S) if AGING_HORIZON_S > 0 else 0.0

    reason = {
        "urgency": urgency_term,
        "importance": importance_term,
        "risk": risk_term,
        "downstream": downstream_term,
        "blocks_sir": blocks_term,
        "deadline": deadline_score,
        "aging": aging,
    }
    total = sum(reason.values())
    return round(total, 6), reason


def self_evaluate() -> dict[str, object]:
    """Static metadata only."""
    return {
        "module": MODULE,
        "domain": "priority scoring",
        "current_version": VERSION,
        "known_limitations": [
            "权重与老化地平线是待确认参数，需按影子期数据校准",
            "纯打分不决定认领顺序，取活侧仍需按分数降序（认领走原 CAS）",
            "风险/截止字段由调用方提供，缺失按 0 处理",
        ],
    }
