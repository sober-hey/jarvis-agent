"""Regression tests for the company go-live red-team round on 705ad1f4 (F3-F7).

F5 default_runner fail-closed when Seatbelt is required but argv is not wrapped
F6 pre-existing job dir becomes a failed task (job_dir_exists), never reused/crashing
F7 timeout cleanup runs mac_sandbox.reap exactly once
F4 read_regular_nofollow raises only OSError
F3 linux platform: delegation_lane/mac_sandbox import and bwrap argv byte-identical to f3b26d95
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import delegation_lane as lane
import mac_sandbox

PACKAGING = Path(__file__).resolve().parent
darwin_only = pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt exists only on macOS")


def _settings(root: Path) -> lane.Settings:
    engine_home = root / "engine-home"
    engine_home.mkdir(parents=True, exist_ok=True)
    (engine_home / "config.yaml").write_text("model: deepseek-flash\n", encoding="utf-8")
    return lane.Settings(mode="shadow", delegation_root=root / "deleg", engine_home=engine_home,
                         engine_root=root / "engine", python=sys.executable, budget_seconds=60.0,
                         per_task_cost_usd=1.5, max_parallel=1, key_files={})


# ------------------------------------------------------------------ F5


@pytest.mark.parametrize("head", ["/bin/echo", "sandbox-exec", "/usr/local/bin/sandbox-exec", ""])
def test_f5_seatbelt_host_refuses_unwrapped_argv_without_spawning(tmp_path, monkeypatch, head):
    monkeypatch.setattr(lane, "use_seatbelt", lambda: True)
    spawned = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: spawned.append((a, k)))
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    argv = [head, "hi"] if head else []
    with pytest.raises(lane.SandboxNotWrapped):
        lane.default_runner(argv=argv, env={"PATH": "/usr/bin:/bin"}, job_dir=job_dir, timeout=5)
    assert spawned == []


def test_f5_run_turns_unwrapped_seatbelt_argv_into_failed_task(tmp_path, monkeypatch):
    monkeypatch.setattr(lane, "use_seatbelt", lambda: True)
    monkeypatch.setattr(lane, "build_bwrap_argv", lambda settings, task, job_dir: ["/bin/echo", "unwrapped"])
    spawned = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: spawned.append((a, k)))
    outcome = lane.run("查公告", settings=_settings(tmp_path), lanes=1, require_sandbox=False)
    assert spawned == []
    assert outcome.tasks[0].status == "failed"
    assert "sandbox_not_wrapped" in (outcome.tasks[0].error or "")


# ------------------------------------------------------------------ F6


def test_f6_existing_job_dir_fails_that_task_and_is_not_reused(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    fixed = lane.Task("t1-fixed", "查公告")
    monkeypatch.setattr(lane, "plan", lambda *a, **k: [fixed])
    stale = settings.delegation_root / "run-x" / "t1-fixed"
    stale.mkdir(parents=True)
    (stale / "stale.txt").write_text("old", encoding="utf-8")
    calls = []

    def runner(**kwargs):
        calls.append(kwargs)
        return lane.ChildResult(exit_code=0)

    outcome = lane.run("查公告", settings=settings, runner=runner, lanes=1, require_sandbox=False, run_id="run-x")
    assert calls == []
    assert outcome.status == "failed"
    assert outcome.tasks[0].status == "failed"
    assert outcome.tasks[0].error == "job_dir_exists"
    assert sorted(p.name for p in stale.iterdir()) == ["stale.txt"]  # untouched, nothing staged inside


# ------------------------------------------------------------------ F7


@darwin_only
@pytest.mark.skipif(not __import__("mac_sandbox").available(),
                    reason="本机没有可用的 sandbox-exec（宿主拦在程序策略检查上）")
def test_f7_timeout_path_reaps_exactly_once(tmp_path, monkeypatch):
    job_dir = mac_sandbox.make_job_dir(tmp_path / "job")
    argv = mac_sandbox.wrap(["/bin/sleep", "60"], writable=(job_dir,), chdir=job_dir)
    real = mac_sandbox.reap
    calls = []

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(mac_sandbox, "reap", counting)
    result = lane.default_runner(argv=argv, env={"PATH": "/usr/bin:/bin"}, job_dir=job_dir, timeout=1)
    assert result.timed_out is True
    assert len(calls) == 1


@darwin_only
@pytest.mark.skipif(not __import__("mac_sandbox").available(),
                    reason="本机没有可用的 sandbox-exec（宿主拦在程序策略检查上）")
def test_f7_normal_exit_reaps_exactly_once(tmp_path, monkeypatch):
    job_dir = mac_sandbox.make_job_dir(tmp_path / "job")
    argv = mac_sandbox.wrap(["/usr/bin/true"], writable=(job_dir,), chdir=job_dir)
    real = mac_sandbox.reap
    calls = []
    monkeypatch.setattr(mac_sandbox, "reap", lambda *a, **k: (calls.append(1), real(*a, **k))[1])
    result = lane.default_runner(argv=argv, env={"PATH": "/usr/bin:/bin"}, job_dir=job_dir, timeout=30)
    assert result.exit_code == 0
    assert len(calls) == 1


# ------------------------------------------------------------------ F4


def test_f4_read_regular_nofollow_raises_only_oserror(tmp_path):
    good = tmp_path / "good.md"
    good.write_bytes(b"\xff\xfe not utf8")
    assert mac_sandbox.read_regular_nofollow(good, limit=1 << 40) == b"\xff\xfe not utf8"  # huge limit is fine
    assert mac_sandbox.read_regular_nofollow(good, limit=0) == b""
    (tmp_path / "dir").mkdir()
    cases = [
        (tmp_path / "dir", {}),                      # directory
        (tmp_path / "missing", {}),                  # missing
        (str(tmp_path / "nul\0byte"), {}),            # embedded NUL
        (good, {"limit": -1}),                       # negative limit
        (good, {"limit": "5"}),                      # wrong type
        (good, {"limit": 1.5}),
        (good, {"limit": None}),
        (b"relative\0", {}),                          # bytes path with NUL
        (12345678901234567890, {}),                  # bad path type
    ]
    for path, kwargs in cases:
        with pytest.raises(OSError):
            mac_sandbox.read_regular_nofollow(path, **kwargs)


def test_f4_finish_task_never_raises_on_odd_result_path(tmp_path):
    for odd in (Path("a\0b"), tmp_path / "dir"):
        (tmp_path / "dir").mkdir(exist_ok=True)
        task = lane.Task("t1", "obj")
        task.result_path = odd
        lane._finish_task(task, lane.ChildResult(exit_code=0), {}, lane.Settings())
        assert task.summary == ""
    assert lane._read_usage(Path("u\0sage.json")) == {}


# ------------------------------------------------------------------ F3

_LINUX_PROBE = textwrap.dedent(
    """
    import json, sys
    sys.platform = "linux"
    import delegation_lane as lane, mac_sandbox, linux_sandbox
    from pathlib import Path
    root = Path(sys.argv[1]); job = root / "job"
    settings = lane.Settings(engine_home=root / "eh", engine_root=root / "engine", python="/usr/bin/python3")
    task = lane.Task("t1-fixed", "查公告", angle="整体")
    argv = lane.build_bwrap_argv(settings, task, job)
    print(json.dumps({"use_seatbelt": lane.use_seatbelt(), "label": lane.sandbox_label(),
                      "mac_available": mac_sandbox.available(), "argv": argv}, ensure_ascii=False))
    """
)

# Captured by running the unmodified f3b26d95 delegation_lane.build_bwrap_argv under sys.platform="linux";
# <ROOT> / <PKG> are substituted for the per-run temp root and the packaging dir.
_BASELINE_F3B26D95_ARGV = json.loads(
    r"""[
 "/usr/bin/bwrap",
 "--ro-bind",
 "/",
 "/",
 "--dev",
 "/dev",
 "--unshare-pid",
 "--proc",
 "/proc",
 "--die-with-parent",
 "--new-session",
 "--bind",
 "<ROOT>/job",
 "<ROOT>/job",
 "--chdir",
 "<ROOT>/job",
 "--",
 "/usr/bin/python3",
 "-B",
 "-s",
 "<PKG>/delegation_child.py",
 "--task",
 "<ROOT>/job/task.json",
 "--out",
 "<ROOT>/job/result.md",
 "--usage",
 "<ROOT>/job/usage.json",
 "--engine-root",
 "<ROOT>/engine"
]"""
)


@pytest.mark.skip(reason=(
    "Linux bwrap 后端已于 2026-11-25 移除（mac_sandbox 文件头：macOS 成为唯一部署平台），"
    "linux_sandbox 模块已删除；本用例测的是被移除的能力，保留作历史记录。"
))
def test_f3_linux_platform_imports_and_bwrap_argv_matches_baseline(tmp_path):
    root = tmp_path.resolve()
    (root / "job").mkdir()
    done = subprocess.run(
        [sys.executable, "-B", "-c", _LINUX_PROBE, str(root)],
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(PACKAGING), "PYTHONDONTWRITEBYTECODE": "1",
             "HOME": str(root)},
        capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    got = json.loads(done.stdout.strip().splitlines()[-1])
    assert got["use_seatbelt"] is False and got["label"] == "bwrap" and got["mac_available"] is False
    expected = [item.replace("<PKG>", str(PACKAGING)).replace("<ROOT>", str(root))
                for item in _BASELINE_F3B26D95_ARGV]
    assert got["argv"] == expected
    assert got["argv"][0] == "/usr/bin/bwrap"
