"""One source for UTF-8 prompt budgets (not tokens or Unicode code points)."""

import logging
import os
from datetime import UTC
from typing import Final, Literal

# Inner prompts traverse two CONTEXT_JSON_BYTE_LIMIT JSON envelopes: the launcher stdin
# request and chat_entry's system/user message list. Both envelopes are
# serialized with ensure_ascii=False (see measure_inner_framing), so UTF-8
# bytes are written as-is without ASCII escape expansion and CJK text is not
# multiplied. The measured system+role framing is 2615 bytes, leaving
# (65536 - 2615) = 62921 bytes for inner content. Arbitrary accumulated history
# is not covered: its serialized-request guard remains authoritative. The
# launcher uses this same inner-specific allowance.
# 2026-11-18 Sir 令：16000 -> 48000（28 模型清单这类活装不下，先抬到 48KB）
# 2026-10-29: raised 10600 -> 16000 (= CHAT_CONTEXT_BYTE_LIMIT, the ordered-
# budget ceiling). With ~5.3 KB of fixed instructions, 10600 left ~4.7 KB of
# material; a captured live round held ~90 KB and was trimmed to the clock plus
# two beliefs, so 1139/1139 scheduler decisions that day found nothing to act on.
INNER_CONTEXT_BYTE_LIMIT: Final = 48000

# 与下层（Hermes tools/budget_config.py）的对齐关系：上层 prompt 预算必须 ≤ 下层单次工具结果上限，
# 并且要放得下下层落盘后给的预览。数字由 hermes_budget_bridge 从上游读出，两边不再各拍一份。
# 用函数暴露而不是 import 期计算：避免在没有上游的极简环境里把网络/IO 拖进模块导入。
def hermes_layer_status() -> dict:
    """返回两层长度上限的对齐结论（含 prompt_budget / hermes_result_size / warnings）。"""
    import hermes_budget_bridge  # noqa: PLC0415 - 延迟导入，避免循环依赖
    return hermes_budget_bridge.layer_check(INNER_CONTEXT_BYTE_LIMIT)


# Serialized cost of the inner system prompt plus role framing (json.dumps default,
# ensure_ascii=True). self_evaluate() re-measures the live prompt instead of
# trusting this constant.
INNER_FRAMING_BYTES: Final = 2615

# MEM-001: share of INNER_CONTEXT_BYTE_LIMIT (a partition, not an extra
# allowance) for read-only Sir profile / knowledge-graph items. The daemon
# reserves only the bytes actually used before trimming other optional history.
INNER_SIR_MEMORY_BYTE_BUDGET: Final = 1200

# Ordinary user messages retain a separate 16000-byte allowance: they do not
# carry inner scheduling/context records. This replaces the old character cap
# with a byte cap without increasing any downstream character allowance.
CHAT_CONTEXT_BYTE_LIMIT: Final = 48000

# This is the existing JSON transport cap, not another inner prompt allowance.
# Keep it centralized so text-size checks cannot grow independent budgets.
# 2026-10-29: 65536 -> 131072 together with the inner limit raise, so the
# worst-case escaped inner prompt (6 wire bytes per NUL) still fits:
# 16000 * 6 + framing (~2.6 KB) = ~98.6 KB.
CONTEXT_JSON_BYTE_LIMIT: Final = 393216

# Reserved share of the inner prompt for pending perceptions.
INNER_SENSE_CONTEXT_BYTE_BUDGET: Final = 3200
INNER_SENSE_NOTE_RESERVE_BYTE_BUDGET: Final = 256

# v2 uses one value-density pool. Keep the policy in this module so replay,
# tests, and operators have one adjustable source of truth.
CONTEXT_TRIM_CATEGORY_WEIGHTS: Final = {
    "sir_memory": 1.0,
    "recalled": 0.9,
    "beliefs": 0.8,
    "lessons": 0.7,
    "thoughts": 0.6,
    "recent_thoughts": 0.6,
    "relevance_candidates": 0.5,
    "cached_relevance": 0.4,
    "events": 0.4,
}


ContextTrimMode = Literal["v1", "v2", "shadow"]


def context_trim_mode() -> ContextTrimMode:
    """Opt-in allocation; unknown values preserve the byte-identical v1 path."""
    value = os.environ.get("JARVIS_CONTEXT_TRIM", "v1").strip().lower()
    return value if value in ("v1", "v2", "shadow") else "v1"


SirMemoryMode = Literal["off", "shadow", "on"]
DistillGuardMode = Literal["off", "shadow", "enforce"]

# MEM-001/MEM-002 independent-review batch K: both features ship "shadow by
# default" (compute, measure, never change behavior) until the owner reads the
# shadow metrics and opts in. Same lookup convention as the rest of the daemon
# (os.environ.get("JARVIS_..."), see daemon_wiring.configured_health_db): no
# settings file, never a required variable, unknown/blank values degrade to
# the conservative default. See docs/guides/RUN.md for how to turn these on.
SIR_MEMORY_MODE_ENV: Final = "JARVIS_SIR_MEMORY_MODE"
DISTILL_GUARD_MODE_ENV: Final = "JARVIS_DISTILL_GUARD_MODE"


def sir_memory_mode() -> SirMemoryMode:
    """``off`` (default): zero reads, byte-identical inner context. ``shadow``:
    read and measure, never inject. ``on``: inject into the inner prompt."""
    value = os.environ.get(SIR_MEMORY_MODE_ENV, "off").strip().lower()
    if value in ("off", "shadow", "on"):
        return value
    logging.getLogger(__name__).warning("%s_unknown_value fallback=off", SIR_MEMORY_MODE_ENV)
    return "off"


def distillation_guard_mode() -> DistillGuardMode:
    """``off``: skip the content-support check. ``shadow`` (default): check and
    log would-reject reasons, never drop. ``enforce``: actually drop."""
    value = os.environ.get(DISTILL_GUARD_MODE_ENV, "shadow").strip().lower()
    if value in ("off", "shadow", "enforce"):
        return value
    logging.getLogger(__name__).warning("%s_unknown_value fallback=shadow", DISTILL_GUARD_MODE_ENV)
    return "shadow"


def measure_inner_framing() -> int:
    """Measure the live inner system prompt plus role framing as serialized JSON.

    Uses json.dumps defaults, matching chat_entry's message envelope and the
    launcher's stdin request. Falls back to the recorded constant if the prompt
    cannot be imported (it is measured, never invented).
    """
    import json

    try:
        from inner_voice import SYSTEM_PROMPT
    except Exception:
        return INNER_FRAMING_BYTES
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": ""},
    ]
    return len(json.dumps(messages, ensure_ascii=False).encode("utf-8"))


def self_evaluate() -> dict[str, object]:
    """Evaluate the live public budgets, not requests, history or model state."""
    from datetime import datetime

    limits = {
        "inner": INNER_CONTEXT_BYTE_LIMIT,
        "chat": CHAT_CONTEXT_BYTE_LIMIT,
        "json": CONTEXT_JSON_BYTE_LIMIT,
    }
    framing = measure_inner_framing()
    checks = {
        "positive_integer_limits": all(type(v) is int and v > 0 for v in limits.values()),
        "ordered_budgets": 0 < limits["inner"] <= limits["chat"] < limits["json"],
        "inner_escape_headroom": limits["inner"] * 6 + framing <= limits["json"],
        "memory_share_within_inner": 0 < INNER_SIR_MEMORY_BYTE_BUDGET <= limits["inner"] // 4,
    }
    return {
        "module": "context_limits",
        "domain": "UTF-8 prompt budgeting JSON serialization context boundaries",
        "current_version": "1.0.0",
        "known_limitations": [
            "Budgets are bytes, not model tokens.",
            "The inner escaping bound excludes accumulated history; serialized transport guards remain authoritative.",
        ],
        "improvement_directions": [
            "Keep producer and consumer boundary tests aligned with framing changes."
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
        "limits": limits,
        "checks": checks,
        "ok": all(checks.values()),
    }
