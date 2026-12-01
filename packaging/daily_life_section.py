"""19:00 日报里的「生活记忆」段（life-memory E 包）。

只读：本模块不建卡、不写库、不联网。定稿摘要与待确认卡都由 ``life_memory``（D 包）给出，
这里只负责渲染成日报行、把数字登记进 ``numbers``。任何失败都返回空列表——日报主体逐字不变。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Callable

MODULE = "daily_life_section"
VERSION = "1.0"

#: 整套生活记忆的总开关（D 包在 mode_flags.REGISTERED 登记）
SWITCH = "JARVIS_LIFE_MEMORY_MODE"


def enabled() -> bool:
    """开关 on 才出段；未登记（D 包还没上线）或读不到一律按关处理。"""
    try:
        import mode_flags

        return mode_flags.mode(SWITCH) == "on"
    except Exception:  # noqa: BLE001
        return False


def build_section(root: Path | str | None, now: float, num: Callable[[int, str], str]) -> list[str]:
    """返回要追加到日报的行；开关 off、无内容或出错都返回 ``[]``。"""
    if not enabled():
        return []
    try:
        import life_memory

        lines = [str(line) for line in (life_memory.report_lines(root, now=now) or [])]
        cards = list(life_memory.pending_cards(root, now=now) or [])
        mine: set[str] = set()  # 本模块自己登记过的数字，别再被按正文覆盖出处
        for card in cards:
            hours = card.get("hours_left")
            if isinstance(hours, (int, float)):
                hours_txt = num(int(round(float(hours))), "life.hours_left")
                mine.add(hours_txt)
            else:
                hours_txt = str(hours)
            lines.append(f"待确认 #{card['inbox_id']}：{card['title']}（还剩 {hours_txt} 小时）")
            lines.extend(str(card.get("question") or "").splitlines())
        if cards:
            lines.append("直接回这封邮件就行，带上 #编号。")
        # 定稿摘要与卡片正文里的时刻/序号/置信度也要能溯源，写法同日报的「归档建议」段
        for token in re.findall(r"\d+", "\n".join(lines)):
            if token not in mine:
                num(int(token), "life.text")
        return lines
    except Exception:  # noqa: BLE001 - 生活段少了不能影响 Sir 的日报
        return []


def self_evaluate() -> dict[str, object]:
    """Static metadata only（供 integration_registry 的接线合同检查）。"""
    return {
        "module": MODULE,
        "domain": "daily_life_section",
        "current_version": VERSION,
        "switch": SWITCH,
        "known_limitations": [
            "只渲染 life_memory 给出的定稿摘要与待确认卡，自己不建卡、不写库、不联网",
            "开关未登记（D 包未上线）或读不到时按关处理，日报一行都不加",
            "任何异常都返回空列表：宁可少一段，也不能打断 19:00 日报主体",
        ],
    }
