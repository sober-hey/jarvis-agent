"""presenter：三类亲批一定 immediate；内部来源一定不调 outreach；日报两段；
consume 游标幂等。"""
from __future__ import annotations

import time

import pytest

import escalation_gate
import internal_bus
import outreach
import presenter
import task_workers


def _patch_all(monkeypatch, leaf: str, attr: str, value) -> int:
    """把 sys.modules 里所有名为 <x> 或 <pkg>.<x> 的模块副本的 attr 一起换掉。

    与 test_internal_split_acceptance._patch_all 同法：packaging/ 既是顶层模块目录又是
    python 包，同一次 pytest 会话里可能同时存在 `outreach` 与 `packaging.outreach` 两个
    模块对象；只 patch 一个会让断言在跨文件同跑时失明（复审 L8-7）。返回命中的模块数。
    """
    import sys
    hits = 0
    for name, mod in list(sys.modules.items()):
        if mod is None or not (name == leaf or name.endswith("." + leaf)):
            continue
        try:
            monkeypatch.setattr(mod, attr, value)
            hits += 1
        except Exception:  # noqa: BLE001 - 某些影子模块不允许 setattr，跳过
            continue
    return hits


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("JARVIS_INTERNAL_BUS_DB", str(tmp_path / "internal-bus.db"))
    calls = []
    timelines = []

    class _FakeOutreach:
        def __init__(self, *a, **k):
            pass

        def enqueue_intent(self, intent, *, now=None):
            calls.append(("intent", intent))
            return intent["id"]

        def enqueue(self, text, **k):
            calls.append(("enqueue", text))
            return "mid"

    # 按模块名批量替换（与 test_internal_split_acceptance._patch_all 同法）：packaging/ 既
    # 是顶层模块目录又是包，同一次 pytest 会话里可能同时存在 `outreach` 与
    # `packaging.outreach`；只 patch 本文件 import 到的那个对象，会在与 test_outreach.py
    # 同会话时失明（test_outreach 在 import 期重绑 sys.modules['outreach']），presenter
    # 里 `import outreach` 拿到的不是被替换的那个（复审 L8-7）。
    _patch_all(monkeypatch, "outreach", "Outreach", _FakeOutreach)
    _patch_all(monkeypatch, "task_workers", "append_timeline",
               lambda *a, **k: timelines.append((a, k)))
    return tmp_path, calls, timelines


def test_sir_categories_always_immediate(env):
    root, calls, timelines = env
    for cat in ("spend", "irreversible_delete", "direction_change"):
        verdict = presenter.notify_sir(root, kind="decision", text=f"需要你拍板 {cat}",
                                       source="internal_hold", category=cat, severity="high")
        assert verdict == "immediate"
    # 每次都真投递了 outreach + 镜像时间线
    assert len([c for c in calls if c[0] == "intent"]) == 3
    assert len(timelines) == 3


def test_internal_source_never_calls_outreach(env):
    root, calls, timelines = env
    verdict = presenter.notify_sir(root, kind="evolution_proposal",
                                   text="自进化提案", source="evolution")
    assert verdict == "internal"
    assert calls == []                       # 内部来源绝不调 outreach（负控 ② 守此断言）
    assert timelines == []
    # 写了日报账（internal）+ 总线（note）
    assert escalation_gate.read_today(root, "internal")
    assert internal_bus.read(root, consumer="probe")


def test_digest_source_recorded_not_pushed(env):
    root, calls, timelines = env
    verdict = presenter.notify_sir(root, kind="retry_exhausted", text="重试耗尽",
                                   source="retry_policy")
    assert verdict == "digest"
    assert calls == []
    assert escalation_gate.read_today(root, "digest")


def test_digest_sections_two_parts(env, monkeypatch):
    root, calls, timelines = env
    day = time.strftime("%Y-%m-%d")
    now = time.time()
    for i in range(presenter.PRESENTER_DIGEST_MAX + 2):
        escalation_gate._append(root, "internal", {"at": now, "text": f"内部{i}"})
        escalation_gate._append(root, "digest", {"at": now, "text": f"摘要{i}"})
    sec = presenter.digest_sections(root, day)
    assert sec["internal_total"] == presenter.PRESENTER_DIGEST_MAX + 2
    assert len(sec["internal"]) == presenter.PRESENTER_DIGEST_MAX      # 上限
    assert len(sec["digest"]) == presenter.PRESENTER_DIGEST_MAX
    assert sec["internal"][0] == "内部0"


def test_consume_cursor_idempotent(env, monkeypatch):
    root, calls, timelines = env
    seen = []
    monkeypatch.setattr(presenter, "notify_sir",
                        lambda r, **k: seen.append(k) or "internal")
    internal_bus.publish(root, topic="internal.task.done", sender="a", kind="note",
                         body={"text": "一"}, recipient="presenter")
    internal_bus.publish(root, topic="internal.task.failed", sender="b", kind="escalation",
                         body={"text": "二"}, recipient="presenter")
    assert presenter.consume(root) == 2
    assert len(seen) == 2
    assert presenter.consume(root) == 0     # 游标已推进，不重复
    assert len(seen) == 2


def test_deliver_digest_uses_aware_datetime(env):
    """deliver_digest 必须给 outreach 一个 tz-aware 的 now（outreach._now 拒绝 naive）。"""
    root, calls, timelines = env
    seen = []

    class _Fake:
        def __init__(self, *a, **k):
            pass

        def enqueue(self, text, **kw):
            seen.append(kw)
            return "mid"

    import outreach as _o
    import presenter as _p
    original = _o.Outreach
    _o.Outreach = _Fake
    try:
        out = _p.deliver_digest(root, text="日报", day="2026-11-24", now=1764000000.0)
    finally:
        _o.Outreach = original
    assert out == "mid"
    assert seen and seen[0]["now"].tzinfo is not None


def test_self_evaluate():
    assert presenter.self_evaluate()["module"] == "presenter"


# ---- dedupe_key：同 key 同自然日（Asia/Shanghai）只记一次 digest/总线；三类不去重 ----

def _records_with_key(root, account, key):
    import json
    from pathlib import Path
    path = escalation_gate.account_dir(root) / f"{account}.jsonl"
    if not Path(path).exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        if isinstance(rec, dict) and rec.get("dedupe_key") == key:
            out.append(rec)
    return out


def _shanghai_noon(day):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime(2026, 11, day, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()


def test_dedupe_same_key_same_day_records_once(env):
    root, calls, timelines = env
    ts = _shanghai_noon(24)
    for _ in range(2):
        verdict = presenter.notify_sir(root, kind="retry_exhausted", text="重试耗尽",
                                       source="retry_policy", dedupe_key="retry_exhausted:s1",
                                       now=ts)
        assert verdict == "digest"
    assert len(_records_with_key(root, "digest", "retry_exhausted:s1")) == 1  # 只记一次
    assert calls == []  # 不推送 Sir


def test_dedupe_same_key_different_day_records_twice(env):
    root, calls, timelines = env
    for day in (24, 25):
        presenter.notify_sir(root, kind="retry_exhausted", text="重试耗尽",
                             source="retry_policy", dedupe_key="retry_exhausted:s2",
                             now=_shanghai_noon(day))
    assert len(_records_with_key(root, "digest", "retry_exhausted:s2")) == 2  # 不同日两条


def test_dedupe_not_applied_to_immediate(env):
    root, calls, timelines = env
    ts = _shanghai_noon(24)
    for _ in range(2):
        verdict = presenter.notify_sir(root, kind="decision", text="需要你拍板 spend",
                                       source="internal_hold", category="spend",
                                       severity="high", dedupe_key="dup-spend", now=ts)
        assert verdict == "immediate"
    # 三类每次都必须到 Sir 面前：2 次 intent，且不去重
    assert len([c for c in calls if c[0] == "intent"]) == 2


def test_dedupe_none_not_applied(env):
    root, calls, timelines = env
    ts = _shanghai_noon(24)
    for _ in range(2):
        presenter.notify_sir(root, kind="retry_exhausted", text="重试耗尽",
                             source="retry_policy", now=ts)
    # dedupe_key 默认 None = 不去重：两条 digest 都记
    assert len(escalation_gate.read_today(root, "digest", now=ts)) == 2
