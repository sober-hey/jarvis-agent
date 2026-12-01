"""Regression tests for the company go-live red-team round on 677d62ea (items a-i).

a  verify_job_tree fails closed (unreadable subdir / missing dir / symlink root)
b  reap never killpg's a pgid without a recorded (pid, lstart) member; ps failure is a marker
c  Seatbelt profile allows only literal /dev/null and /dev/tty (no tty* wildcard)
d  redteam_gate wrapped-check compares the full sandbox-exec path and requires -p <profile>
e  wall_clock / arm_wall_clock reject non-finite or non-positive values (ValueError, no clamp)
f  default_runner kills the process group on any abnormal exit, tracker creation inside try
g  _finish_task: missing result keeps old behaviour, rejected result -> failed/result_rejected
i  final full-table scan before reap + the fork+setsid polling gap is a documented limitation
n  EngineExecutor sandbox-unavailable -> NotDispatched (named test; message names the backend)
"""

from __future__ import annotations

import errno
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import delegation_lane as lane
import mac_sandbox
import redteam_gate as rg

darwin_only = pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt exists only on macOS")
ENV = {"PATH": "/usr/bin:/bin"}


def alive(pid):
    row = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(row) and not row.startswith("Z")


def wait_dead(pid, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if not alive(pid):
            return True
        time.sleep(0.1)
    return not alive(pid)


# ------------------------------------------------------------------ a


def test_a_verify_job_tree_unreadable_subdir_is_refused(tmp_path):
    job = tmp_path / "job"
    sub = job / "sub"
    sub.mkdir(parents=True)
    (sub / "x").write_text("x")
    os.chmod(sub, 0)
    try:
        with pytest.raises(PermissionError):
            mac_sandbox.verify_job_tree(job)
    finally:
        os.chmod(sub, 0o700)


def test_a_verify_job_tree_missing_dir_symlink_and_file_are_refused(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    (tmp_path / "file").write_text("x")
    for bad in (tmp_path / "missing", tmp_path / "link", tmp_path / "file"):
        with pytest.raises(PermissionError):
            mac_sandbox.verify_job_tree(bad)


def test_a_verify_job_tree_clean_tree_and_hardlink_control(tmp_path):
    job = tmp_path / "job"
    (job / "d").mkdir(parents=True)
    (job / "d" / "f").write_text("x")
    mac_sandbox.verify_job_tree(job)  # positive control
    os.link(job / "d" / "f", job / "d" / "g")
    with pytest.raises(PermissionError):
        mac_sandbox.verify_job_tree(job)


# ------------------------------------------------------------------ b


@darwin_only
@pytest.mark.skipif(not __import__("mac_sandbox").process_table_available(),
                    reason="宿主挡住 ps（进程表读不到）：回收/看门狗类用例没有物理条件可测")
def test_b_reap_does_not_killpg_a_pgid_without_a_recorded_member():
    bystander = subprocess.Popen(["/bin/sleep", "120"], start_new_session=True)  # pgid == pid, not recorded
    try:
        assert mac_sandbox.identity_of(bystander.pid) is not None
        stale = (bystander.pid + 100000, "Mon Jan 1 00:00:00 2001")  # recorded identity of a dead lane
        assert list(mac_sandbox.reap([stale], pgid=bystander.pid)) == []
        time.sleep(0.3)
        assert alive(bystander.pid), "pgid reused by an unrelated process group must not be signalled"
    finally:
        bystander.kill()
        bystander.wait()


@darwin_only
@pytest.mark.skipif(not __import__("mac_sandbox").process_table_available(),
                    reason="宿主挡住 ps（进程表读不到）：回收/看门狗类用例没有物理条件可测")
def test_b_reap_killpg_still_kills_group_with_recorded_identity():
    victim = subprocess.Popen(["/bin/sleep", "120"], start_new_session=True)
    try:
        ident = mac_sandbox.identity_of(victim.pid)
        assert ident is not None
        mac_sandbox.reap([ident], pgid=victim.pid)
        victim.wait(timeout=10)
        assert victim.returncode == -signal.SIGKILL
    finally:
        if victim.poll() is None:
            victim.kill()
            victim.wait()


def test_b_process_table_failure_is_explicit_and_reap_returns_failure_marker(monkeypatch):
    def broken(*_a, **_k):
        raise subprocess.TimeoutExpired("ps", 10)

    monkeypatch.setattr(mac_sandbox.subprocess, "run", broken)
    with pytest.raises(mac_sandbox.ProcessTableError):
        mac_sandbox.process_table()
    killed = []
    monkeypatch.setattr(os, "kill", lambda *a: killed.append(a))
    monkeypatch.setattr(os, "killpg", lambda *a: killed.append(a))
    outcome = mac_sandbox.reap([(os.getpid() + 7, "x")], pgid=os.getpid() + 9)
    assert list(outcome) == [] and outcome.failed and "process_table" in outcome.failed
    assert killed == []  # no identity proof -> no signal


def test_b_tracker_poll_survives_ps_failure_and_records_it(monkeypatch):
    def broken():
        raise mac_sandbox.ProcessTableError("ps_failed")

    monkeypatch.setattr(mac_sandbox, "process_table", broken)
    tracker = mac_sandbox.ProcessTracker(os.getpid() + 1)
    tracker.poll()  # must not raise (background thread must survive)
    assert tracker.last_error and "ps_failed" in tracker.last_error


@darwin_only
@pytest.mark.skipif(not __import__("mac_sandbox").process_table_available(),
                    reason="宿主挡住 ps（进程表读不到）：回收/看门狗类用例没有物理条件可测")
def test_b_default_runner_reports_cleanup_failure_without_crashing(tmp_path, monkeypatch):
    job_dir = mac_sandbox.make_job_dir(tmp_path / "job")
    argv = mac_sandbox.wrap(["/usr/bin/true"], writable=(job_dir,), chdir=job_dir)

    def broken():
        raise mac_sandbox.ProcessTableError("ps_failed")

    monkeypatch.setattr(mac_sandbox, "process_table", broken)
    result = lane.default_runner(argv=argv, env=ENV, job_dir=job_dir, timeout=30)
    assert result.exit_code == 0
    assert result.cleanup_error and "process_table" in result.cleanup_error


def test_b_run_records_cleanup_failure_as_task_event(tmp_path):
    engine_home = tmp_path / "engine-home"
    engine_home.mkdir()
    (engine_home / "config.yaml").write_text("model: deepseek-flash\n", encoding="utf-8")
    settings = lane.Settings(mode="shadow", delegation_root=tmp_path / "deleg", engine_home=engine_home,
                             engine_root=tmp_path / "engine", python=sys.executable, budget_seconds=60.0,
                             per_task_cost_usd=1.5, max_parallel=1, key_files={})

    def runner(**kwargs):
        (kwargs["job_dir"] / "result.md").write_text("ok", encoding="utf-8")
        return lane.ChildResult(exit_code=0, cleanup_error="reap_failed: process_table_unavailable")

    outcome = lane.run("查公告", settings=settings, runner=runner, lanes=1, require_sandbox=False, run_id="run-b")
    # r4 contract (supersedes r3 "stays done"): unproven cleanup must not leave the task done.
    assert outcome.tasks[0].status == "failed" and outcome.tasks[0].error == "cleanup_unverified"
    events = (settings.delegation_root / "run-b" / "events.jsonl").read_text(encoding="utf-8")
    assert '"kind": "task_cleanup_failed"' in events and "process_table_unavailable" in events


# ------------------------------------------------------------------ c


def test_c_profile_has_no_tty_wildcard_only_literal_dev_null_and_dev_tty(tmp_path):
    root = tmp_path / "w"
    root.mkdir()
    profile = mac_sandbox.build_profile([root])
    assert "regex" not in profile and "tty*" not in profile and "tty[" not in profile
    assert '(literal "/dev/null")' in profile and '(literal "/dev/tty")' in profile
    assert "/dev/ttys" not in profile


@darwin_only
@pytest.mark.skipif(not __import__("mac_sandbox").process_table_available(),
                    reason="宿主挡住 ps（进程表读不到）：回收/看门狗类用例没有物理条件可测")
def test_c_real_sandbox_denies_other_ttys_but_keeps_devnull_and_dev_tty(tmp_path):
    job_dir = mac_sandbox.make_job_dir(tmp_path / "job")
    ttys = sorted(p for p in os.listdir("/dev") if p.startswith("ttys"))
    assert ttys, "need at least one /dev/ttysN device to prove the denial"
    code = textwrap.dedent(f"""
        import errno, os, json
        out = {{}}
        def probe(path):
            try:
                fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK | os.O_NOCTTY)
                os.close(fd); return 0
            except OSError as exc:
                return exc.errno
        out['null'] = probe('/dev/null')
        out['tty'] = probe('/dev/tty')
        out['ttys'] = probe('/dev/{ttys[0]}')
        print(json.dumps(out))
    """)
    argv = mac_sandbox.wrap([sys.executable, "-B", "-c", code], writable=(job_dir,), chdir=job_dir)
    result = lane.default_runner(argv=argv, env=ENV, job_dir=job_dir, timeout=60)
    import json
    got = json.loads(result.stdout.strip().splitlines()[-1])
    assert got["null"] == 0
    assert got["ttys"] == errno.EPERM
    assert got["tty"] != errno.EPERM  # allowed by policy (ENXIO without a controlling tty, 0 with one)


# ------------------------------------------------------------------ d


def _real_wrapped_argv(tmp_path):
    job_dir = tmp_path / "job"
    job_dir.mkdir(exist_ok=True)
    settings = lane.Settings(mode="shadow", engine_home=tmp_path, engine_root=tmp_path / "engine",
                             python="/usr/bin/python3", delegation_root=tmp_path / "deleg")
    task = lane.plan("查公告", lanes=1)[0]
    return settings, task, job_dir, lane.build_bwrap_argv(settings, task, job_dir)


@darwin_only
@pytest.mark.parametrize("variant", ["fake_path", "no_dash_p", "empty_profile", "missing_profile", "basename_only",
                                     "relative_head"])
def test_d_wrapped_check_rejects_forged_sandbox_exec_argv(tmp_path, monkeypatch, variant):
    settings, task, job_dir, real = _real_wrapped_argv(tmp_path)
    forged = {
        "fake_path": ["/tmp/x/sandbox-exec", *real[1:]],
        "no_dash_p": [real[0], "-n", *real[2:]],
        "empty_profile": [real[0], "-p", "  ", *real[3:]],
        "missing_profile": [real[0], "-p"],
        "basename_only": ["sandbox-exec", *real[1:]],
        "relative_head": ["./usr/bin/sandbox-exec", *real[1:]],
    }[variant]
    monkeypatch.setattr(mac_sandbox, "available", lambda: True)
    monkeypatch.setattr(lane, "build_bwrap_argv", lambda *a, **k: list(forged))
    with pytest.raises(rg.ReviewUnavailable) as raised:
        rg._sandbox_argv(lane, settings, task, job_dir)
    assert raised.value.reason == "moa_sandbox_not_wrapped"


@darwin_only
def test_d_wrapped_check_accepts_the_real_wrap_argv(tmp_path, monkeypatch):
    settings, task, job_dir, real = _real_wrapped_argv(tmp_path)
    monkeypatch.setattr(mac_sandbox, "available", lambda: True)
    got = rg._sandbox_argv(lane, settings, task, job_dir)
    assert got[0] == mac_sandbox.SANDBOX_EXEC and got[1] == "-p" and got[2].strip()


# ------------------------------------------------------------------ e


@pytest.mark.parametrize("bad", [0, -1, 0.0, -0.5, float("inf"), float("-inf"), float("nan"), True, "5", [1]])
def test_e_alarm_seconds_rejects_non_finite_or_non_positive(bad):
    with pytest.raises(ValueError):
        mac_sandbox._alarm_seconds(bad)


def test_e_alarm_seconds_accepts_positive_finite_and_none():
    assert mac_sandbox._alarm_seconds(None, allow_none=True) == 0
    assert mac_sandbox._alarm_seconds(2) == 2
    assert mac_sandbox._alarm_seconds(0.2) == 1  # positive fraction rounds UP, never to 0
    assert mac_sandbox._alarm_seconds(2.1) == 3


@darwin_only
@pytest.mark.parametrize("bad", [0, -3, float("inf"), float("nan")])
def test_e_wrap_and_arm_wall_clock_raise_value_error(tmp_path, bad):
    job = tmp_path / "j"
    job.mkdir()
    with pytest.raises(ValueError):
        mac_sandbox.wrap(["/bin/true"], writable=(job,), chdir=job, wall_clock=bad)
    good = mac_sandbox.wrap(["/bin/true"], writable=(job,), chdir=job, wall_clock=5)
    with pytest.raises(ValueError):
        mac_sandbox.arm_wall_clock(good, bad)
    assert mac_sandbox.arm_wall_clock(good, 7)[7] == "7"


# ------------------------------------------------------------------ f


@darwin_only
@pytest.mark.skipif(not __import__("mac_sandbox").process_table_available(),
                    reason="宿主挡住 ps（进程表读不到）：回收/看门狗类用例没有物理条件可测")
def test_f_tracker_start_failure_kills_the_already_running_child(tmp_path, monkeypatch):
    job_dir = mac_sandbox.make_job_dir(tmp_path / "job")
    argv = mac_sandbox.wrap(["/bin/sleep", "60"], writable=(job_dir,), chdir=job_dir)
    spawned = []
    real_popen = subprocess.Popen

    def recording(*a, **k):
        proc = real_popen(*a, **k)
        spawned.append(proc)
        return proc

    def boom(self, *a, **k):
        raise RuntimeError("tracker_start_failed")

    monkeypatch.setattr(subprocess, "Popen", recording)
    monkeypatch.setattr(mac_sandbox.ProcessTracker, "start", boom)
    try:
        with pytest.raises(RuntimeError, match="tracker_start_failed"):
            lane.default_runner(argv=argv, env=ENV, job_dir=job_dir, timeout=60)
        assert len(spawned) == 1
        assert wait_dead(spawned[0].pid), "child must not outlive a failed tracker start"
    finally:
        for proc in spawned:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)


@darwin_only
@pytest.mark.skipif(not __import__("mac_sandbox").process_table_available(),
                    reason="宿主挡住 ps（进程表读不到）：回收/看门狗类用例没有物理条件可测")
def test_f_non_timeout_exception_kills_group_before_reap(tmp_path, monkeypatch):
    job_dir = mac_sandbox.make_job_dir(tmp_path / "job")
    argv = mac_sandbox.wrap(["/bin/sleep", "60"], writable=(job_dir,), chdir=job_dir)
    spawned = []
    real_popen = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: (spawned.append(real_popen(*a, **k)), spawned[-1])[1])
    order = []
    real_kill = lane._kill_process_group
    monkeypatch.setattr(lane, "_kill_process_group", lambda *a, **k: (order.append("kill"), real_kill(*a, **k))[1])
    real_reap = mac_sandbox.reap
    monkeypatch.setattr(mac_sandbox, "reap", lambda *a, **k: (order.append("reap"), real_reap(*a, **k))[1])

    def stop():
        raise RuntimeError("stop_probe_exploded")

    try:
        with pytest.raises(RuntimeError, match="stop_probe_exploded"):
            lane.default_runner(argv=argv, env=ENV, job_dir=job_dir, timeout=60, stop_requested=stop)
        assert wait_dead(spawned[0].pid)
        assert order[:2] == ["kill", "reap"]
    finally:
        for proc in spawned:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)


# ------------------------------------------------------------------ g


def _task_with_result(path):
    task = lane.Task("t1", "obj")
    task.result_path = path
    return task


def _finish(task):
    lane._finish_task(task, lane.ChildResult(exit_code=0), {}, lane.Settings())
    return task


def test_g_missing_result_keeps_old_behaviour(tmp_path):
    task = _finish(_task_with_result(tmp_path / "result.md"))
    assert task.status == "done" and task.error is None and task.summary == ""


def test_g_good_result_still_collected(tmp_path):
    (tmp_path / "result.md").write_text("结论 ok", encoding="utf-8")
    task = _finish(_task_with_result(tmp_path / "result.md"))
    assert task.status == "done" and task.summary == "结论 ok"


@pytest.mark.parametrize("kind", ["symlink", "dangling_symlink", "hardlink", "fifo", "directory", "oversize"])
def test_g_rejected_result_fails_task_with_result_rejected(tmp_path, kind):
    target = tmp_path / "result.md"
    outside = tmp_path / "outside.txt"
    outside.write_text("host secret", encoding="utf-8")
    if kind == "symlink":
        target.symlink_to(outside)
    elif kind == "dangling_symlink":
        target.symlink_to(tmp_path / "nope")
    elif kind == "hardlink":
        os.link(outside, target)
    elif kind == "fifo":
        os.mkfifo(target)
    elif kind == "directory":
        target.mkdir()
    else:
        with open(target, "wb") as fh:
            fh.truncate((1 << 20) + 1)
    task = _finish(_task_with_result(target))
    assert task.status == "failed" and task.error == "result_rejected"
    assert "host secret" not in task.summary


def test_g_rejected_result_overrides_otherwise_done_but_missing_does_not(tmp_path):
    (tmp_path / "ok").mkdir()
    task = _finish(_task_with_result(tmp_path / "ok" / "nope.md"))
    assert task.status == "done"


def test_g_read_regular_nofollow_oversize_strict_mode(tmp_path):
    big = tmp_path / "big"
    big.write_bytes(b"x" * 10)
    assert mac_sandbox.read_regular_nofollow(big, limit=4) == b"xxxx"  # lenient default unchanged
    with pytest.raises(OSError):
        mac_sandbox.read_regular_nofollow(big, limit=4, reject_oversize=True)
    assert mac_sandbox.read_regular_nofollow(big, limit=10, reject_oversize=True) == b"x" * 10


# ------------------------------------------------------------------ i


@darwin_only
def test_i_final_scan_runs_before_reap_in_default_runner(tmp_path, monkeypatch):
    job_dir = mac_sandbox.make_job_dir(tmp_path / "job")
    argv = mac_sandbox.wrap(["/usr/bin/true"], writable=(job_dir,), chdir=job_dir)
    order = []
    real_scan = mac_sandbox.ProcessTracker.final_scan
    monkeypatch.setattr(mac_sandbox.ProcessTracker, "final_scan",
                        lambda self: (order.append("scan"), real_scan(self))[1])
    real_reap = mac_sandbox.reap
    monkeypatch.setattr(mac_sandbox, "reap", lambda *a, **k: (order.append("reap"), real_reap(*a, **k))[1])
    lane.default_runner(argv=argv, env=ENV, job_dir=job_dir, timeout=30)
    assert order == ["scan", "reap"]


@darwin_only
@pytest.mark.skipif(not __import__("mac_sandbox").process_table_available(),
                    reason="宿主挡住 ps（进程表读不到）：回收/看门狗类用例没有物理条件可测")
def test_i_final_scan_picks_up_descendant_missed_by_polling(tmp_path):
    go = tmp_path / "go"
    code = ("import os,time,pathlib\n"
            f"go=pathlib.Path({str(go)!r})\n"
            "while not go.exists(): time.sleep(0.02)\n"
            "pid=os.fork()\n"
            "if pid==0:\n"
            "    os.setpgid(0,0); time.sleep(60); os._exit(0)\n"
            "time.sleep(60)\n")
    proc = subprocess.Popen([sys.executable, "-B", "-c", code], start_new_session=True, env=ENV)
    tracker = mac_sandbox.ProcessTracker(proc.pid)
    try:
        tracker.start(interval=3600)  # the only poll runs now, before the fork
        before = {pid for pid, _ in tracker.identities()}
        assert before == {proc.pid}
        go.write_text("1")
        time.sleep(1.0)  # child forked and left the process group AFTER the only poll
        assert {pid for pid, _ in tracker.identities()} == before
        assert tracker.final_scan() is None
        after = {pid for pid, _ in tracker.identities()}
        assert proc.pid in after and len(after) == 2
        tracker.stop()
        mac_sandbox.reap(tracker.identities(), pgid=proc.pid)
        proc.wait(timeout=10)
        assert all(wait_dead(pid) for pid in after)
    finally:
        tracker.stop()
        for pid, _ in tracker.identities():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_i_fork_setsid_polling_gap_is_in_known_limitations():
    text = " ".join(mac_sandbox.self_evaluate()["known_limitations"]).lower()
    assert "setsid" in text and "poll" in text and "ppid" in text


# ------------------------------------------------------------------ n


@pytest.mark.parametrize("seatbelt,label", [(True, "seatbelt"), (False, "bwrap")])
def test_n_engine_executor_not_dispatched_when_sandbox_unavailable(tmp_path, monkeypatch, seatbelt, label):
    import chat_launcher
    import task_workers as tw

    monkeypatch.setattr(lane, "use_seatbelt", lambda: seatbelt)
    monkeypatch.setattr(lane, "sandbox_available", lambda: False)
    settings = lane.Settings(engine_home=tmp_path, key_files={}, engine_root=tmp_path / "engine")
    ran = []
    executor = tw.EngineExecutor(settings, lambda **kw: ran.append(kw))
    task = type("T", (), {"id": "t-n", "delivery_json": "{}", "text": "x", "metadata": {}})()
    job = tmp_path / "job"
    job.mkdir()

    class Allowed:
        day = "2026-11-09"

        def allows(self, purpose, priority="normal"):
            return True

    with pytest.raises(chat_launcher.NotDispatched) as raised:
        executor(task, "prompt", job, Allowed())
    assert label in str(raised.value) and "unavailable" in str(raised.value)
    assert ran == []
