"""Regression tests for the company go-live red-team round on a30f0916 (items 2+7, 4, 5, 6; item 1 lives in test_ceo.py).

2+7 cleanup that cannot prove process identity: root-pid fallback killpg (only while the Popen root is
    unreaped) and the task is failed with ``cleanup_unverified`` (never left ``done``)
4   _alarm_seconds: OverflowError/TypeError -> ValueError, finite upper bound
5   darwin wrapped check: argv[2] must equal the profile mac_sandbox regenerates for that job
6   linux wrapped check: argv[0] must equal linux_sandbox.BWRAP (absolute path)
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import types
from pathlib import Path

import delegation_lane as lane
import mac_sandbox
import pytest
import redteam_gate as rg

darwin_only = pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt exists only on macOS")
ENV = {"PATH": "/usr/bin:/bin"}


def alive(pid):
    row = subprocess.run(
        ["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    return bool(row) and not row.startswith("Z")


def wait_dead(pid, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if not alive(pid):
            return True
        time.sleep(0.1)
    return not alive(pid)


def _settings(root: Path) -> lane.Settings:
    engine_home = root / "engine-home"
    engine_home.mkdir(parents=True, exist_ok=True)
    (engine_home / "config.yaml").write_text("model: deepseek-flash\n", encoding="utf-8")
    return lane.Settings(
        mode="shadow",
        delegation_root=root / "deleg",
        engine_home=engine_home,
        engine_root=root / "engine",
        python=sys.executable,
        budget_seconds=60.0,
        per_task_cost_usd=1.5,
        max_parallel=1,
        key_files={},
    )


# ------------------------------------------------------------ 2+7: status


def _run_with_cleanup_error(tmp_path, *, exit_code=0, timed_out=False, result_text="ok"):
    settings = _settings(tmp_path)

    def runner(**kwargs):
        if result_text is not None:
            (kwargs["job_dir"] / "result.md").write_text(result_text, encoding="utf-8")
        return lane.ChildResult(
            exit_code=exit_code,
            timed_out=timed_out,
            stderr="boom" if exit_code else "",
            cleanup_error="process_table_unavailable: ps_failed",
        )

    outcome = lane.run(
        "查公告", settings=settings, runner=runner, lanes=1, require_sandbox=False, run_id="run-r4"
    )
    events = (settings.delegation_root / "run-r4" / "events.jsonl").read_text(encoding="utf-8")
    return outcome.tasks[0], events


def test_b_cleanup_unverified_turns_done_task_into_failed(tmp_path):
    task, events = _run_with_cleanup_error(tmp_path)
    assert task.status == "failed" and task.error == "cleanup_unverified"
    assert '"kind": "task_cleanup_failed"' in events and "process_table_unavailable" in events
    assert '"status": "failed"' in events  # task_finished reports the downgraded status


def test_b_cleanup_unverified_is_appended_to_an_existing_failure(tmp_path):
    task, _events = _run_with_cleanup_error(tmp_path, exit_code=3)
    assert (
        task.status == "failed"
        and task.error
        and task.error.endswith("cleanup_unverified")
        and "boom" in task.error
    )


def test_b_cleanup_unverified_keeps_exhausted_budget_status_but_records_it(tmp_path):
    task, _events = _run_with_cleanup_error(tmp_path, timed_out=True)
    assert task.status == "exhausted" and "cleanup_unverified" in (task.error or "")


def test_b_no_cleanup_error_still_done(tmp_path):
    settings = _settings(tmp_path)

    def runner(**kwargs):
        (kwargs["job_dir"] / "result.md").write_text("ok", encoding="utf-8")
        return lane.ChildResult(exit_code=0)

    outcome = lane.run("查公告", settings=settings, runner=runner, lanes=1, require_sandbox=False)
    assert outcome.tasks[0].status == "done" and outcome.tasks[0].error is None


# ------------------------------------------------------------ 2+7: root-pid fallback


@pytest.mark.skipif(
    not __import__("mac_sandbox").process_table_available(),
    reason="宿主挡住 ps（进程表读不到）：回收/看门狗类用例没有物理条件可测",
)
def test_b_tracker_last_error_clears_after_a_good_poll(monkeypatch):
    tracker = mac_sandbox.ProcessTracker(os.getpid() + 1)
    monkeypatch.setattr(
        mac_sandbox,
        "process_table",
        lambda: (_ for _ in ()).throw(mac_sandbox.ProcessTableError("ps_failed")),
    )
    assert tracker.poll() and tracker.last_error
    monkeypatch.undo()
    assert tracker.poll() is None and tracker.last_error is None


def test_b_killpg_if_unreaped_signals_only_while_root_is_not_reaped(monkeypatch):
    sent = []
    monkeypatch.setattr(os, "killpg", lambda *a: sent.append(a))
    live = types.SimpleNamespace(pid=4242, returncode=None)
    reaped = types.SimpleNamespace(pid=4242, returncode=0)
    assert lane._killpg_if_unreaped(live) is True and sent == [(4242, signal.SIGKILL)]
    sent.clear()
    assert lane._killpg_if_unreaped(reaped) is False and sent == []  # pid may be reused once reaped


@darwin_only
@pytest.mark.skipif(
    not __import__("mac_sandbox").process_table_available(),
    reason="宿主挡住 ps（进程表读不到）：回收/看门狗类用例没有物理条件可测",
)
def test_b_ps_failure_with_unreaped_root_falls_back_to_killpg_of_own_group(tmp_path, monkeypatch):
    """ps dies, the root has not been wait()ed: its own setsid group is killed anyway (pgid == root pid)."""
    job_dir = mac_sandbox.make_job_dir(tmp_path / "job")
    argv = mac_sandbox.wrap(["/bin/sleep", "60"], writable=(job_dir,), chdir=job_dir)
    spawned = []
    real_popen = subprocess.Popen
    monkeypatch.setattr(
        subprocess, "Popen", lambda *a, **k: (spawned.append(real_popen(*a, **k)), spawned[-1])[1]
    )
    monkeypatch.setattr(lane, "_kill_process_group", lambda *a, **k: None)  # nothing else kills it
    monkeypatch.setattr(
        mac_sandbox,
        "process_table",
        lambda: (_ for _ in ()).throw(mac_sandbox.ProcessTableError("ps_failed")),
    )

    def stop():
        raise RuntimeError("stop_probe_exploded")

    try:
        with pytest.raises(RuntimeError, match="stop_probe_exploded"):
            lane.default_runner(
                argv=argv, env=ENV, job_dir=job_dir, timeout=60, stop_requested=stop
            )
        assert wait_dead(spawned[0].pid), (
            "root of a lane whose cleanup cannot be verified must still be killed"
        )
    finally:
        for proc in spawned:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)


@darwin_only
@pytest.mark.skipif(
    not __import__("mac_sandbox").process_table_available(),
    reason="宿主挡住 ps（进程表读不到）：回收/看门狗类用例没有物理条件可测",
)
def test_b_ps_failure_on_timeout_kills_a_sigterm_ignoring_descendant(tmp_path, monkeypatch):
    """Root dies on SIGTERM, a same-group descendant ignores it; with ps down the group must still die."""
    marker = tmp_path / "grandchild.pid"
    code = (
        "import os,signal,time,pathlib\n"
        f"m=pathlib.Path({str(marker)!r})\n"
        "pid=os.fork()\n"
        "if pid==0:\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "    m.write_text(str(os.getpid())); time.sleep(120); os._exit(0)\n"
        "time.sleep(120)\n"
    )
    job_dir = mac_sandbox.make_job_dir(tmp_path / "job")
    marker2 = job_dir / "grandchild.pid"
    code = code.replace(str(marker), str(marker2))
    argv = mac_sandbox.wrap([sys.executable, "-B", "-c", code], writable=(job_dir,), chdir=job_dir)
    monkeypatch.setattr(
        mac_sandbox,
        "process_table",
        lambda: (_ for _ in ()).throw(mac_sandbox.ProcessTableError("ps_failed")),
    )
    grandchild = None
    try:
        result = lane.default_runner(
            argv=argv, env=ENV, job_dir=job_dir, timeout=1, stop_requested=lambda: marker2.exists()
        )
        assert marker2.exists()
        grandchild = int(marker2.read_text())
        assert result.timed_out and result.cleanup_error and "process_table" in result.cleanup_error
        assert wait_dead(grandchild), "descendant that ignores SIGTERM survived a ps-less cleanup"
    finally:
        if grandchild is not None and alive(grandchild):
            os.kill(grandchild, signal.SIGKILL)


@darwin_only
@pytest.mark.skipif(
    not __import__("mac_sandbox").process_table_available(),
    reason="宿主挡住 ps（进程表读不到）：回收/看门狗类用例没有物理条件可测",
)
def test_b_final_scan_failure_is_reported_as_cleanup_error(tmp_path, monkeypatch):
    job_dir = mac_sandbox.make_job_dir(tmp_path / "job")
    argv = mac_sandbox.wrap(["/usr/bin/true"], writable=(job_dir,), chdir=job_dir)
    monkeypatch.setattr(mac_sandbox.ProcessTracker, "final_scan", lambda self: "ps_failed")
    result = lane.default_runner(argv=argv, env=ENV, job_dir=job_dir, timeout=30)
    assert (
        result.exit_code == 0
        and result.cleanup_error
        and "final_scan_failed" in result.cleanup_error
    )


# ------------------------------------------------------------ 4: alarm bounds


@pytest.mark.parametrize(
    "bad",
    [
        10**400,
        -(10**400),
        1e300,
        float("nan"),
        float("inf"),
        float("-inf"),
        0,
        -1,
        0.0,
        7211,
        7210.5,
        2**31,
        2**63,
    ],
)
def test_d_alarm_seconds_overflow_and_out_of_range_are_value_error(bad):
    with pytest.raises(ValueError):
        mac_sandbox._alarm_seconds(bad)


def test_d_alarm_seconds_upper_bound_is_inclusive_and_covers_lane_budget():
    assert mac_sandbox.MAX_WALL_CLOCK_SECONDS == 7210
    assert (
        mac_sandbox._alarm_seconds(mac_sandbox.MAX_WALL_CLOCK_SECONDS)
        == mac_sandbox.MAX_WALL_CLOCK_SECONDS
    )
    assert (
        mac_sandbox.MAX_WALL_CLOCK_SECONDS >= mac_sandbox.MAX_LANE_BUDGET_SECONDS + 10
    )  # default_runner adds 10 s
    assert mac_sandbox._alarm_seconds(1800 + 10) == 1810


def test_d_lane_budget_env_cap_uses_the_shared_constant():
    s = lane.settings_from_env({"JARVIS_DELEGATION_BUDGET_SECONDS": "99999999"})
    assert s.budget_seconds == mac_sandbox.MAX_LANE_BUDGET_SECONDS == 7200


@darwin_only
@pytest.mark.parametrize("bad", [10**400, 1e300, float("nan"), float("inf"), 0, -1])
def test_d_wrap_and_arm_wall_clock_raise_value_error_on_overflow_inputs(tmp_path, bad):
    job = tmp_path / "j"
    job.mkdir()
    with pytest.raises(ValueError):
        mac_sandbox.wrap(["/bin/true"], writable=(job,), chdir=job, wall_clock=bad)
    good = mac_sandbox.wrap(["/bin/true"], writable=(job,), chdir=job, wall_clock=5)
    with pytest.raises(ValueError):
        mac_sandbox.arm_wall_clock(good, bad)


# ------------------------------------------------------------ 5: darwin profile equality


def _real_wrapped_argv(tmp_path):
    job_dir = tmp_path / "job"
    job_dir.mkdir(exist_ok=True)
    settings = lane.Settings(
        mode="shadow",
        engine_home=tmp_path,
        engine_root=tmp_path / "engine",
        python="/usr/bin/python3",
        delegation_root=tmp_path / "deleg",
    )
    task = lane.plan("查公告", lanes=1)[0]
    return settings, task, job_dir, lane.build_bwrap_argv(settings, task, job_dir)


@darwin_only
@pytest.mark.parametrize(
    "variant",
    [
        "allow_default_only",
        "no_deny_file_write",
        "no_deny_file_link",
        "other_writable_dir",
        "extra_allow_root",
        "trailing_whitespace",
        "network_denied",
        "wrong_launcher",
        "perl_swapped",
    ],
)
def test_e_darwin_forged_profile_is_rejected(tmp_path, monkeypatch, variant):
    settings, task, job_dir, real = _real_wrapped_argv(tmp_path)
    prof = real[2]
    other = tmp_path / "other"
    other.mkdir()
    forged_profile = {
        "allow_default_only": "(version 1)(allow default)",
        "no_deny_file_write": prof.replace("(deny file-write*)\n", ""),
        "no_deny_file_link": prof.replace("(deny file-link)\n", ""),
        "other_writable_dir": mac_sandbox.build_profile((other,), network=True),
        "extra_allow_root": prof + '(allow file-write* (subpath "/"))\n',
        "trailing_whitespace": prof + " ",
        "network_denied": mac_sandbox.build_profile((job_dir,), network=False),
    }.get(variant, prof)
    forged = [real[0], real[1], forged_profile, *real[3:]]
    if variant == "wrong_launcher":
        forged[5] = "exec @ARGV;"
    if variant == "perl_swapped":
        forged[3] = "/bin/sh"
    monkeypatch.setattr(mac_sandbox, "available", lambda: True)
    monkeypatch.setattr(lane, "build_bwrap_argv", lambda *a, **k: list(forged))
    with pytest.raises(rg.ReviewUnavailable) as raised:
        rg._sandbox_argv(lane, settings, task, job_dir)
    assert raised.value.reason == "moa_sandbox_not_wrapped"


@darwin_only
def test_e_darwin_real_wrap_argv_is_accepted_and_profile_equals_regenerated(tmp_path, monkeypatch):
    settings, task, job_dir, real = _real_wrapped_argv(tmp_path)
    monkeypatch.setattr(mac_sandbox, "available", lambda: True)
    got = rg._sandbox_argv(lane, settings, task, job_dir)
    assert got == real
    assert got[2] == mac_sandbox.build_profile(
        (job_dir,),
        network=True,
        deny_read=mac_sandbox.deny_read_roots(),
        allow_read=mac_sandbox.execution_read_roots(),
    )


# ------------------------------------------------------------ 6: linux full path


def _linux_check(monkeypatch, head):
    import sandbox_backend as linux_sandbox

    monkeypatch.setattr(linux_sandbox, "available", lambda: True)
    monkeypatch.setattr(
        lane,
        "build_bwrap_argv",
        lambda *a, **k: [head, "--ro-bind", "/", "/", "--", "/usr/bin/true"],
    )
    monkeypatch.setattr(
        rg, "sys", types.SimpleNamespace(platform="linux", executable=sys.executable)
    )
    return rg._sandbox_argv(lane, None, None, Path("/tmp"))


def test_f_linux_production_bwrap_head_is_an_absolute_path():
    pytest.skip("Linux bwrap backend removed 2026-11-25; macOS is the only deployment platform")


@pytest.mark.parametrize(
    "head",
    ["/tmp/x/bwrap", "bwrap", "./bwrap", "/usr/local/bin/bwrap", "", "/usr/bin/bwrap/../bwrap"],
)
def test_f_linux_forged_bwrap_head_is_rejected(monkeypatch, head):
    with pytest.raises(rg.ReviewUnavailable) as raised:
        _linux_check(monkeypatch, head)
    assert raised.value.reason == "moa_sandbox_not_wrapped"


def test_f_linux_exact_bwrap_path_is_accepted(monkeypatch):
    pytest.skip("Linux bwrap backend removed 2026-11-25; macOS is the only deployment platform")
