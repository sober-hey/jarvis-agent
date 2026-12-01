"""生活记忆日报段（life-memory E 包）：有卡时出段、无卡/关掉时日报逐字不变。

不联网：``life_memory``（D 包）用 sys.modules 打桩。
"""

from __future__ import annotations

import re
import sys
import tempfile
import types
from datetime import datetime
from pathlib import Path

import pytest

import daily_life_section
import mode_flags
from item_ledger import ItemLedger
from reminder_engine import CST, ReminderEngine

NOW = datetime(2025, 11, 22, 19, 0, tzinfo=CST).timestamp()

#: ts-r5（cfa69d27 基线）上同一固定 clock、同一空账本 compose_digest 的原样输出。
BASELINE_DIGEST = (
    "JARVIS 日报 2025-11-22\n"
    "今天要拍板的事：0 项\n"
    "紧急事项：0 项\n"
    "重要事项：0 项\n"
    "停滞提醒与推动建议：0 项\n"
    "普通待办：0 项\n"
    "待确认的新事项：0 项"
)

CARD = {
    "inbox_id": "q-0123456789ab",
    "title": "2025-11-23 定位分析确认",
    "question": ("我对 11月23日 的判断，对的回“对”，不对直接告诉我真实情况：\n"
                 "1. 14:10-16:00 在华阳国际商场附近（置信 0.62），可能在逛街"),
    "hours_left": 41,
    "domain": "location",
    "day": "2025-11-23",
}


@pytest.fixture()
def data_root(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="jarvis-lm-digest-") as temp:
        base = Path(temp).resolve()
        (base / "t").mkdir(mode=0o700)
        root = base / "t" / "acceptance-lm-digest"
        root.mkdir(mode=0o700)
        monkeypatch.setenv("JARVIS_ACCEPTANCE_BASE", str(base))
        monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
        yield root


def _engine(root):
    return ReminderEngine(root, ItemLedger(root), clock=lambda: NOW)


def _switch(monkeypatch, value="on"):
    """模拟 D 包登记 JARVIS_LIFE_MEMORY_MODE（E 不登记开关，只读它）。"""
    monkeypatch.setitem(mode_flags.REGISTERED, "JARVIS_LIFE_MEMORY_MODE", (mode_flags.MODES, "on"))
    monkeypatch.setenv("JARVIS_LIFE_MEMORY_MODE", value)


def _stub_life_memory(monkeypatch, *, report=(), cards=(), boom=False):
    module = types.ModuleType("life_memory")

    def report_lines(root, *, now):
        if boom:
            raise RuntimeError("life_memory down")
        return list(report)

    def pending_cards(root, *, now):
        if boom:
            raise RuntimeError("life_memory down")
        return list(cards)

    module.report_lines = report_lines
    module.pending_cards = pending_cards
    monkeypatch.setitem(sys.modules, "life_memory", module)
    return module


def test_section_renders_finalized_lines_and_cards(data_root, monkeypatch):
    _switch(monkeypatch)
    _stub_life_memory(monkeypatch, report=["昨天定位：家 ↔ 公司，离家 08:40，到家 19:05"], cards=[CARD])
    text, numbers = _engine(data_root).compose_digest(NOW)

    assert "昨天定位：家 ↔ 公司" in text
    assert "待确认 #q-0123456789ab：2025-11-23 定位分析确认（还剩 41 小时）" in text
    assert "14:10-16:00 在华阳国际商场附近（置信 0.62），可能在逛街" in text
    assert text.rstrip().endswith("直接回这封邮件就行，带上 #编号。")
    assert numbers["41"] == "life.hours_left"
    # 日报每个数字仍要能溯源；num() 走 int()，所以零填充的时刻（08:40）以规范形式 "8" 登记。
    for token in re.findall(r"\d+", text):
        assert token in numbers or str(int(token)) in numbers, f"number {token} not traceable"


def test_switch_off_adds_nothing(data_root, monkeypatch):
    _switch(monkeypatch, "off")
    _stub_life_memory(monkeypatch, report=["不该出现"], cards=[CARD])
    text, _ = _engine(data_root).compose_digest(NOW)
    assert text == BASELINE_DIGEST
    assert daily_life_section.build_section(data_root, NOW, lambda v, s: str(v)) == []


def test_no_cards_keeps_digest_verbatim(data_root, monkeypatch):
    _switch(monkeypatch)
    _stub_life_memory(monkeypatch)
    text, _ = _engine(data_root).compose_digest(NOW)
    assert text == BASELINE_DIGEST


def test_life_memory_failure_keeps_digest_verbatim(data_root, monkeypatch):
    _switch(monkeypatch)
    _stub_life_memory(monkeypatch, boom=True)
    text, _ = _engine(data_root).compose_digest(NOW)
    assert text == BASELINE_DIGEST


def test_missing_life_memory_module_is_silent(data_root, monkeypatch):
    """D 包还没合并（模块不存在）时，日报照旧发出一字不改。"""
    _switch(monkeypatch)
    monkeypatch.setitem(sys.modules, "life_memory", None)  # import 直接失败
    text, _ = _engine(data_root).compose_digest(NOW)
    assert text == BASELINE_DIGEST
