"""MemoryUpkeep「on 档上线」回归测试（工作流 A）。

覆盖：
1. 全 on 环境下 tick 只在主线程判到点、起后台线程，主线程耗时 < 50ms（不阻塞 daemon）。
2. 积压 500 条、模型每次 sleep 0.05s：单轮模型调用不超过 MEMORY_SWEEP_MODEL_CAP，且水位推进。
3. 中途抛 BaseException（模拟 StepTimeout）：已处理水位不回退，下轮从断点继续。
4. 首次上线只自动回扫最近 MEMORY_BACKFILL_HOURS（72h），更早历史不自动回扫。
5. memory_distiller 的 last_distilled_at 兼容 ISO 串（生产格式），坏值当 0，不崩。

全部用 monkeypatch 替换模型与（必要时）时钟，不联网、不打开生产库。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

import light_judge
import memory_bus
import memory_distiller
import memory_index

ALL_ON_SWITCHES = (
    "JARVIS_SESSION_MODE",
    "JARVIS_SESSION_ROUTER_MODE",
    "JARVIS_SESSION_ARCHIVE_MODE",
    "JARVIS_MEMORY_BUS_MODE",
    "JARVIS_KNOWLEDGE_MODE",
    "JARVIS_COORD_MODE",
    "JARVIS_ITEMS_MODE",
    "JARVIS_REMINDER_MODE",
    "JARVIS_AUTONOMY_MODE",
    "JARVIS_RESOURCE_MODE",
    "JARVIS_ROUTER_MODEL_MODE",
    "JARVIS_CONFIRM_POLICY_MODE",
)


# --------------------------------------------------------------------------- #
# fixtures / helpers
# --------------------------------------------------------------------------- #
@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "data"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(base))
    return base


@pytest.fixture()
def all_on(monkeypatch):
    """12 个开关全 on，GLINER/LEARNING=shadow。"""
    for name in ALL_ON_SWITCHES:
        monkeypatch.setenv(name, "on")
    monkeypatch.setenv("JARVIS_GLINER_MODE", "shadow")
    monkeypatch.setenv("JARVIS_LEARNING_MODE", "shadow")
    return True


def _make_state_db(root: Path, messages) -> None:
    """messages: list of (id, session_id, role, content, timestamp)。"""
    d = root / "engine-home"
    d.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(d / "state.db")
    db.execute("CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, "
               " session_id TEXT, role TEXT, content TEXT, timestamp REAL)")
    for mid, sid, role, content, ts in messages:
        db.execute("INSERT INTO messages(id,session_id,role,content,timestamp) VALUES(?,?,?,?,?)",
                   (mid, sid, role, content, ts))
    db.commit()
    db.close()


def _seed_user_messages(root: Path, count: int, *, base_ts: float | None = None) -> list[int]:
    """Seed `count` user messages whose text matches no rule; returns their ids."""
    now = base_ts if base_ts is not None else time.time()
    msgs = [(i, "s-1", "user", f"随便说一句不相关的话 第{i}号", now) for i in range(1, count + 1)]
    _make_state_db(root, msgs)
    return [m[0] for m in msgs]


def _read_watermark(root: Path) -> int | None:
    db = sqlite3.connect(str(root / "state" / "memory" / "memory_index.db"))
    try:
        row = db.execute("SELECT last_seq FROM index_cursor WHERE stream='turn_watermark'").fetchone()
        return int(row[0]) if row else None
    finally:
        db.close()


def _no_rules(monkeypatch) -> None:
    monkeypatch.setattr(memory_bus, "extract_rules", lambda *a, **k: [])


class _CountingJudge:
    """返回空 items 的计数桩；可选每次调用先 sleep `delay` 秒。"""

    def __init__(self, *, delay: float = 0.0) -> None:
        self.calls = 0
        self.delay = delay

    def __call__(self, *args, **kwargs):
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        return {"items": []}


class StepTimeout(BaseException):
    """模拟 daemon 的 SIGALRM 超时：BaseException 子类，逃过 except Exception。"""


# --------------------------------------------------------------------------- #
# 1. tick 主线程 <50ms（线程化）
# --------------------------------------------------------------------------- #
def test_tick_mainthread_fast_under_all_on(root, all_on, monkeypatch):
    _no_rules(monkeypatch)
    # 20 条消息 × 每次模型 0.02s = 同步跑 0.4s，远超 50ms；线程化则主线程立即返回。
    _seed_user_messages(root, 20)
    stub = _CountingJudge(delay=0.02)
    monkeypatch.setattr(light_judge, "judge", stub)

    upkeep = memory_index.MemoryUpkeep(root)
    t0 = time.monotonic()
    upkeep.tick()
    elapsed = time.monotonic() - t0
    assert elapsed < 0.05, f"tick 主线程 {elapsed*1000:.1f}ms 超过 50ms 预算（说明未线程化）"

    # 后台线程确实接手了活：等它跑完，水位应已推进。
    assert upkeep._last_thread is not None
    upkeep._last_thread.join(timeout=10)
    assert upkeep._last_thread.is_alive() is False
    assert _read_watermark(root) is not None


def test_tick_single_instance_no_reentry(root, all_on, monkeypatch):
    """上一轮还没跑完时，再次 tick 不得重入（不启动第二个后台线程）。"""
    _no_rules(monkeypatch)
    _seed_user_messages(root, 5)
    gate = threading.Event()

    def blocking_judge(*a, **k):
        gate.wait(timeout=5)
        return {"items": []}

    monkeypatch.setattr(light_judge, "judge", blocking_judge)
    upkeep = memory_index.MemoryUpkeep(root)
    upkeep.tick()  # 起线程，线程会卡在 blocking_judge
    first = upkeep._last_thread
    time.sleep(0.05)  # 让线程进入 blocking_judge 并持锁
    # 第二次 tick：上一轮未完 → 应直接跳过，不换线程
    upkeep.tick()
    assert upkeep._last_thread is first
    gate.set()
    first.join(timeout=10)
    assert first.is_alive() is False


# --------------------------------------------------------------------------- #
# 2. 积压 500 条：单轮模型调用受上限约束，水位推进
# --------------------------------------------------------------------------- #
def test_backlog_model_cap_and_watermark(root, all_on, monkeypatch):
    monkeypatch.setenv("MEMORY_SWEEP_MODEL_CAP", "40")
    monkeypatch.setenv("MEMORY_SWEEP_BUDGET_S", "60")
    _no_rules(monkeypatch)
    _seed_user_messages(root, 500)
    stub = _CountingJudge(delay=0.05)
    monkeypatch.setattr(light_judge, "judge", stub)

    upkeep = memory_index.MemoryUpkeep(root)
    upkeep.run_once()

    assert stub.calls <= 40, f"单轮模型调用 {stub.calls} 超过硬上限 40"
    assert stub.calls == 40, f"应恰好用满上限 40，实际 {stub.calls}"
    wm = _read_watermark(root)
    assert wm is not None and 0 < wm <= 500, f"水位未推进：{wm}"
    assert wm == 40, f"处理 40 条后水位应为 40，实际 {wm}"


# --------------------------------------------------------------------------- #
# 3. 中途 BaseException：水位不回退，下轮从断点继续
# --------------------------------------------------------------------------- #
def test_baseexception_keeps_watermark_and_resumes(root, all_on, monkeypatch):
    _no_rules(monkeypatch)
    _seed_user_messages(root, 20)
    state = {"n": 0}

    def flaky_judge(*a, **k):
        state["n"] += 1
        if state["n"] > 4:
            raise StepTimeout("simulated SIGALRM")
        return {"items": []}

    monkeypatch.setattr(light_judge, "judge", flaky_judge)
    upkeep = memory_index.MemoryUpkeep(root)
    # run_once 内部捕获 BaseException，不应把异常抛给调用方（后台线程更不能崩）
    upkeep.run_once()
    wm1 = _read_watermark(root)
    assert wm1 == 4, f"已处理 4 条后水位应为 4（异常不得让它回退/丢失），实际 {wm1}"

    # 下轮：换成正常桩，应从断点(4)继续
    state["n"] = 0
    stub = _CountingJudge()
    monkeypatch.setattr(light_judge, "judge", stub)
    upkeep.run_once()
    wm2 = _read_watermark(root)
    assert wm2 is not None and wm2 > wm1, f"下轮未从断点继续：{wm1} -> {wm2}"
    assert wm2 == 20, f"应追平到 20，实际 {wm2}"
    # 断点之后才处理，说明前 4 条没有重扫（重扫的话总调用会 > 16）
    assert stub.calls <= 16


# --------------------------------------------------------------------------- #
# 4. 首次上线只回扫 72 小时
# --------------------------------------------------------------------------- #
def test_first_on_only_backfills_72h(root, all_on, monkeypatch):
    monkeypatch.setenv("MEMORY_BACKFILL_HOURS", "72")
    _no_rules(monkeypatch)
    now = time.time()
    old_ts = now - 100 * 3600  # 100 小时前：超出 72h，不应自动回扫
    recent_ts = now - 1 * 3600  # 1 小时前：在窗口内，应回扫
    _make_state_db(root, [
        (1, "s-1", "user", "很久以前的话一", old_ts),
        (2, "s-1", "user", "很久以前的话二", old_ts),
        (3, "s-1", "user", "最近的话三", recent_ts),
        (4, "s-1", "user", "最近的话四", recent_ts),
        (5, "s-1", "user", "最近的话五", recent_ts),
    ])
    stub = _CountingJudge()
    monkeypatch.setattr(light_judge, "judge", stub)

    memory_index.MemoryUpkeep(root).run_once()

    # 只有 3 条最近的进了模型（旧的两条不回扫）
    assert stub.calls == 3, f"只应回扫 72h 内 3 条，实际模型调用 {stub.calls}"
    wm = _read_watermark(root)
    assert wm == 5, f"水位应推进到最新 5，实际 {wm}"


# --------------------------------------------------------------------------- #
# 5. distiller：last_distilled_at 兼容 ISO 串，坏值当 0，不崩
# --------------------------------------------------------------------------- #
class _DummyProfile:  # get_trigger_check 用不到
    pass


class _DummyHypotheses:
    pass


def _make_distillable_mind_db(root: Path) -> None:
    db = sqlite3.connect(str(root / "mind.db"))
    db.execute(
        "CREATE TABLE entries (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, "
        "category TEXT NOT NULL, created_at TEXT NOT NULL, source TEXT NOT NULL, "
        "payload TEXT NOT NULL, refs TEXT NOT NULL)")
    db.execute(
        "INSERT INTO entries(id,category,created_at,source,payload,refs) VALUES(?,?,?,?,?,?)",
        ("e1", "memory.fact", "2026-01-01T00:00:00+00:00", "unit",
         '{"text":"x"}', "[]"))
    db.commit()
    db.close()


def _write_distil_state(root: Path, last_distilled_at) -> None:
    import json

    (root / "distillation_log.json").write_text(
        json.dumps({"last_entry_seq": 0, "last_distilled_at": last_distilled_at}),
        encoding="utf-8")


def test_epoch_seconds_parses_float_iso_and_bad():
    fn = memory_distiller._epoch_seconds
    assert fn(1234.5) == 1234.5
    assert fn("1234.5") == 1234.5
    iso = "2026-11-23T08:05:18.705266+00:00"
    assert abs(fn(iso) - datetime.fromisoformat(iso).timestamp()) < 1e-6
    assert fn("2026-11-23T08:05:18Z") > 0
    assert fn("2026-11-23T08:05:18") > 0  # 无时区按 UTC
    for bad in (None, "", "not-a-date", [], {}, True):
        assert fn(bad) == 0.0


def test_distiller_trigger_check_tolerates_iso_string(root, all_on):
    _make_distillable_mind_db(root)
    distiller = memory_distiller.MemoryDistiller(
        root, _DummyProfile(), _DummyHypotheses(), max_entries=10)

    # 最近蒸馏过（ISO 串）：间隔未到 → False，且绝不抛 ValueError
    _write_distil_state(root, datetime.now(UTC).isoformat())
    assert distiller.get_trigger_check() is False

    # 很久以前（ISO 串）：间隔已过 → True
    _write_distil_state(root, "2020-01-01T00:00:00+00:00")
    assert distiller.get_trigger_check() is True

    # 坏值：当成 0（久远）→ True，不崩
    _write_distil_state(root, "garbage-date")
    assert distiller.get_trigger_check() is True
