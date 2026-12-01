"""test_resource_monitor —— F6.1 资源采样的单元测试（S6.1.1 起逐步追加）。"""

from __future__ import annotations

import json


def _count(root):
    import resource_monitor as rm

    ledger = rm.open_ledger(root)
    rows = ledger.read("SELECT count(*) AS n FROM resource_snapshots")
    return rows[0]["n"]


# --------------------------------------------------------------- S6.1.1

def test_collect_writes_one_snapshot_and_self_cpu_under_one_percent(tmp_path):
    import resource_monitor as rm

    row = rm.collect_snapshot(tmp_path)
    assert isinstance(row, dict)
    assert row["snap_id"].startswith("rs-")
    assert row["pressure"] in rm.PRESSURE_LEVELS
    assert _count(tmp_path) == 1
    # 采集自身 CPU 占本次采样的比例应远小于 1%（容差 1.5%）
    assert row.get("cpu_self_pct") is None or row["cpu_self_pct"] <= 1.5


def test_collect_survives_full_disk_and_missing_psutil(tmp_path, monkeypatch):
    import sys

    import resource_monitor as rm

    # psutil 不可用：让 import psutil 抛 ImportError（模块设 None）
    monkeypatch.setitem(sys.modules, "psutil", None)

    def _boom(*a, **k):
        raise RuntimeError("disk full / probe failed")

    # fsync 只被 disk 写入探测用到；让探测抛异常 → disk_write_ms 置 None
    monkeypatch.setattr(rm.os, "fsync", _boom)
    row = rm.collect_snapshot(tmp_path)
    assert row["pressure"] in rm.PRESSURE_LEVELS
    assert row.get("disk_write_ms") is None
    assert _count(tmp_path) == 1


def test_collect_never_raises_when_model_group_unavailable(tmp_path, monkeypatch):
    import model_group

    import resource_monitor as rm

    monkeypatch.setenv("JARVIS_MODEL_CONFIG_PATH", str(tmp_path / "no-such-config.toml"))

    def _boom(*a, **k):
        raise RuntimeError("model group unavailable")

    monkeypatch.setattr(model_group, "load_group", _boom)
    row = rm.collect_snapshot(tmp_path)
    assert row["pressure"] in rm.PRESSURE_LEVELS
    assert row["net_json"] == "{}"


# --------------------------------------------------------------- S6.1.2

def test_pressure_levels_map_from_thresholds():
    import resource_monitor as rm

    base = dict(core_count=10, mem_total_bytes=100, mem_available_bytes=80,
                cpu_pct=10.0, disk_free_mb=100000, load_1m=1.0)
    assert rm.pressure_level(base) == "normal"

    elevated = dict(base, load_1m=12.0)  # > core(10)
    assert rm.pressure_level(elevated) == "elevated"

    tense = dict(base, cpu_pct=90.0)  # > PRESSURE_CPU_HIGH(0.85*100)
    assert rm.pressure_level(tense) == "tense"

    critical = dict(base, disk_free_mb=1000)  # < PRESSURE_DISK_LOW_MB(2000)
    assert rm.pressure_level(critical) == "critical"

    # 关键字段缺失 → 不升级
    assert rm.pressure_level({"pressure": None}) == "normal"


def test_role_status_marks_ceo_offline_shows_fallback(tmp_path, monkeypatch):
    import ceo_pin
    import model_roster

    import resource_monitor as rm

    class _Roster:
        active_roles = {"ceo": ceo_pin.MODEL}

    monkeypatch.setattr(model_roster, "load", lambda root: _Roster())
    monkeypatch.setattr(model_roster, "model_routes", lambda root, model: [])
    roles = rm.role_status(tmp_path)
    assert "ceo" in roles
    assert roles["ceo"]["state"] in ("degraded", "offline")
    assert roles["ceo"]["in_use"] == ceo_pin.FALLBACK_MODEL


def test_prune_deletes_only_expired(tmp_path):
    import resource_monitor as rm

    rm.collect_snapshot(tmp_path, now=1000.0)
    rm.collect_snapshot(tmp_path, now=10 ** 9)
    removed = rm.prune_snapshots(tmp_path, now=10 ** 9, retain_days=7)
    assert removed == 1
    assert _count(tmp_path) == 1


def test_upkeep_tick_throttles_and_is_single_instance(tmp_path, monkeypatch):
    import fcntl
    import os

    import resource_monitor as rm

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")

    # 节流：同一采样周期内连续两次 tick 只起一次
    clock_value = {"t": 5000.0}
    up = rm.ResourceUpkeep(tmp_path, clock=lambda: clock_value["t"])
    spawns = {"n": 0}
    monkeypatch.setattr(up, "_spawn", lambda: spawns.__setitem__("n", spawns["n"] + 1))
    up.tick()
    up.tick()
    assert spawns["n"] == 1

    # 单实例：锁被别人持有时 _run_once 跳过、不采样
    lock_dir = tmp_path / "state" / "coord"
    lock_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_dir / "resource_monitor.lock", os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        sampled = up._run_once()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert sampled is False
    assert _count(tmp_path) == 0


# --------------------------------------------------------------- S6.1.3

def test_self_evaluate_has_contract():
    import resource_monitor as rm

    meta = rm.self_evaluate()
    for key in ("module", "domain", "current_version", "known_limitations"):
        assert key in meta
    assert meta["module"] == "resource_monitor"


# --------------------------------------------------------------- S6.8.1

def test_upkeep_work_backfills_effects(tmp_path, monkeypatch):
    import agent_quota
    import resource_monitor as rm

    monkeypatch.setenv("JARVIS_RESOURCE_MODE", "on")
    calls = {"n": 0}
    monkeypatch.setattr(agent_quota, "backfill_effects",
                        lambda root, now=None: calls.__setitem__("n", calls["n"] + 1) or 0)
    up = rm.ResourceUpkeep(tmp_path)
    sampled = up._run_once()
    assert sampled is True
    assert calls["n"] >= 1
