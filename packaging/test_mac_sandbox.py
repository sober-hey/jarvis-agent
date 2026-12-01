"""Real macOS Seatbelt (``sandbox-exec``) tests for the delegation-lane backend.

These run the real binary on macOS.  On Linux only the platform-selection and
profile tests run: the bwrap argv must be byte-identical to before.

Residual risks documented in ``mac_sandbox``: (1) same-UID host process adding a
hard link inside the job dir at run time; (2) setsid descendants may outlive a
SIGKILLed parent briefly (still file-sandboxed, direct child has an alarm).
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time

import delegation_lane as lane
import mac_sandbox
import pytest

darwin_only = pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt exists only on macOS")
ENV = {"PATH": "/usr/bin:/bin"}


@pytest.fixture
def job(tmp_path):
    job_dir = mac_sandbox.make_job_dir(tmp_path / "job")
    outside = tmp_path / "outside"
    outside.mkdir()
    return job_dir, outside


def run_in_sandbox(job_dir, code, *, timeout=60, wall_clock=None):
    argv = mac_sandbox.wrap(
        [sys.executable, "-B", "-c", code],
        writable=(job_dir,),
        chdir=job_dir,
        wall_clock=wall_clock,
    )
    return lane.default_runner(argv=argv, env=ENV, job_dir=job_dir, timeout=timeout)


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


# ----------------------------------------------------------------- real Seatbelt


@darwin_only
def test_available_on_this_mac():
    assert mac_sandbox.available() is True


@darwin_only
def test_job_write_ok_and_outside_write_eperm(job):
    job_dir, outside = job
    target = outside / "x.txt"
    code = textwrap.dedent(f"""
        import errno, pathlib
        pathlib.Path('inside.txt').write_text('ok')
        try:
            pathlib.Path({str(target)!r}).write_text('x'); print('ESCAPED')
        except OSError as e:
            print('EPERM' if e.errno == errno.EPERM else 'OTHER', e.errno)
    """)
    result = run_in_sandbox(job_dir, code)
    assert result.exit_code == 0, result.stderr
    assert "EPERM" in result.stdout
    assert (job_dir / "inside.txt").read_text() == "ok"
    assert not target.exists()


@darwin_only
def test_fork_exec_setsid_descendant_still_eperm(job):
    job_dir, outside = job
    target = outside / "child.txt"
    code = textwrap.dedent(f"""
        import os, subprocess, sys
        script = "import errno\\ntry:\\n open({str(target)!r},'w').write('x'); print('ESCAPED')\\nexcept OSError as e:\\n print('EPERM' if e.errno==errno.EPERM else 'OTHER')"
        out = subprocess.run([sys.executable, '-B', '-c', script], capture_output=True, text=True,
                             start_new_session=True).stdout.strip()
        r, w = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.setsid()
            os.close(r)
            try:
                open({str(target)!r}, 'w').write('x'); os.write(w, b'ESCAPED')
            except OSError as e:
                os.write(w, b'EPERM' if e.errno == 1 else b'OTHER')
            os._exit(0)
        os.close(w); forked = os.read(r, 20).decode(); os.waitpid(pid, 0)
        print('exec:' + out, 'fork:' + forked)
    """)
    result = run_in_sandbox(job_dir, code)
    assert result.exit_code == 0, result.stderr
    assert "exec:EPERM" in result.stdout and "fork:EPERM" in result.stdout, result.stdout
    assert not target.exists()


@darwin_only
def test_hard_link_creation_denied(job):
    job_dir, outside = job
    secret = outside / "secret.txt"
    secret.write_text("original")
    code = textwrap.dedent(f"""
        import os, subprocess
        res = []
        for link in ({str(job_dir / "l1")!r}, {str(outside / "l2")!r}):
            try:
                os.link({str(secret)!r}, link); res.append('LINKED')
            except OSError as e:
                res.append('DENIED%d' % e.errno)
        p = subprocess.run(['/bin/ln', {str(secret)!r}, {str(job_dir / "l3")!r}], capture_output=True)
        res.append('ln-exit%d' % p.returncode)
        print(' '.join(res))
    """)
    result = run_in_sandbox(job_dir, code)
    assert result.exit_code == 0, result.stderr
    assert "LINKED" not in result.stdout and "ln-exit0" not in result.stdout, result.stdout
    assert "DENIED" in result.stdout
    assert secret.stat().st_nlink == 1
    assert list(job_dir.iterdir()) == []


@darwin_only
def test_preseeded_hardlink_in_job_tree_is_refused(job):
    job_dir, outside = job
    secret = outside / "secret.txt"
    secret.write_text("original")
    os.link(secret, job_dir / "result.md")
    assert secret.stat().st_nlink == 2
    with pytest.raises(PermissionError):
        mac_sandbox.verify_job_tree(job_dir)
    # the runner refuses before spawning anything
    argv = mac_sandbox.wrap(
        [sys.executable, "-c", "open('result.md','w').write('PWNED')"],
        writable=(job_dir,),
        chdir=job_dir,
    )
    with pytest.raises(PermissionError):
        lane.default_runner(argv=argv, env=ENV, job_dir=job_dir, timeout=30)
    assert secret.read_text() == "original"


@darwin_only
def test_result_collection_rejects_nlink_symlink_special(job):
    job_dir, outside = job
    secret = outside / "secret.txt"
    secret.write_text("original")
    good = job_dir / "good.md"
    good.write_text("fine")
    assert mac_sandbox.read_regular_nofollow(good) == b"fine"
    os.link(good, job_dir / "linked.md")  # nlink 2 on both names
    for name in ("good.md", "linked.md"):
        with pytest.raises(OSError):
            mac_sandbox.read_regular_nofollow(job_dir / name)
    os.symlink(secret, job_dir / "sym.md")
    with pytest.raises(OSError):
        mac_sandbox.read_regular_nofollow(job_dir / "sym.md")
    os.mkfifo(job_dir / "fifo.md")
    with pytest.raises(OSError):
        mac_sandbox.read_regular_nofollow(job_dir / "fifo.md")
    # lane-level consumers inherit the same rule
    (job_dir / "usage.json").write_text('{"api_calls": 3}')
    assert lane._read_usage(job_dir / "usage.json") == {"api_calls": 3}
    os.link(job_dir / "usage.json", outside / "usage-alias")
    assert lane._read_usage(job_dir / "usage.json") == {}
    task = lane.Task("t1", "obj")
    task.result_path = job_dir / "linked.md"
    lane._finish_task(task, lane.ChildResult(exit_code=0), {}, lane.Settings())
    assert not task.summary  # hard-linked result is not collected


@darwin_only
def test_job_dir_is_fresh_private_and_never_reused(tmp_path):
    path = tmp_path / "jobs" / "a"
    made = mac_sandbox.make_job_dir(path)
    assert made.stat().st_mode & 0o777 == 0o700 and list(made.iterdir()) == []
    with pytest.raises(FileExistsError):
        mac_sandbox.make_job_dir(path)


@darwin_only
def test_wall_clock_alarm_self_exits_without_parent_help(job):
    job_dir, _ = job
    argv = mac_sandbox.wrap(["/bin/sleep", "60"], writable=(job_dir,), chdir=job_dir, wall_clock=2)
    started = time.monotonic()
    proc = subprocess.Popen(
        argv, env=ENV, cwd=job_dir, stdin=subprocess.DEVNULL, start_new_session=True
    )
    try:
        proc.wait(timeout=20)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    assert time.monotonic() - started < 15
    assert proc.returncode == -signal.SIGALRM


@darwin_only
def test_timeout_kills_group_and_recorded_descendants_only(job):
    job_dir, _ = job
    bystander = subprocess.Popen(["/bin/sleep", "120"], start_new_session=True)
    try:
        code = textwrap.dedent("""
            import os, time, pathlib
            pid = os.fork()
            if pid == 0:
                os.setsid()
                pathlib.Path('detached.pid').write_text(str(os.getpid()))
                time.sleep(120); os._exit(0)
            pathlib.Path('child.pid').write_text(str(pid))
            time.sleep(120)
        """)
        started = time.monotonic()
        result = run_in_sandbox(job_dir, code, timeout=3)
        assert result.timed_out is True
        assert time.monotonic() - started < 40
        child = int((job_dir / "child.pid").read_text())
        detached = int((job_dir / "detached.pid").read_text())
        assert child == detached
        assert wait_dead(detached), "detached (setsid) descendant must be reaped by identity"
        assert alive(bystander.pid), "unrelated process must not be touched"
    finally:
        bystander.kill()
        bystander.wait()


@darwin_only
def test_reap_ignores_recycled_pid_identity():
    other = subprocess.Popen(["/bin/sleep", "120"], start_new_session=True)
    try:
        real = mac_sandbox.identity_of(other.pid)
        assert real is not None
        wrong = (other.pid, "Mon Jan 1 00:00:00 2001")
        assert mac_sandbox.reap([wrong]) == []
        assert alive(other.pid)
        assert mac_sandbox.reap([real]) == [other.pid]
        other.wait(timeout=10)
        assert other.returncode == -signal.SIGKILL
    finally:
        if other.poll() is None:
            other.kill()
            other.wait()


# ----------------------------------------------------------------- profile injection


@pytest.mark.parametrize(
    "bad",
    [
        '/tmp/a"b',
        "/tmp/a\nb",
        "/tmp/a\rb",
        "/tmp/a\x00b",
        "relative/path",
        "",
        '/tmp/x") (allow file-write* (subpath "/',
    ],
)
def test_profile_rejects_injected_paths(bad):
    with pytest.raises(mac_sandbox.ProfileError):
        mac_sandbox.quote_path(bad)


def test_build_profile_rejects_injection_and_bad_roots(tmp_path):
    for bad in ('/tmp/evil"\n(allow file-write*)', "relative"):
        with pytest.raises(mac_sandbox.ProfileError):
            mac_sandbox.build_profile([bad])
    with pytest.raises(mac_sandbox.ProfileError):
        mac_sandbox.build_profile(["/"])
    with pytest.raises(OSError):
        mac_sandbox.build_profile([tmp_path / "does-not-exist"])


def test_profile_shape(tmp_path):
    profile = mac_sandbox.build_profile([tmp_path])
    lines = profile.splitlines()
    assert lines.index("(allow default)") < lines.index("(deny file-write*)")
    assert "(deny file-link)" in lines
    assert "(deny network*)" not in profile  # network stays on, same as bwrap
    assert str(tmp_path.resolve()) in profile
    assert "(deny network*)" in mac_sandbox.build_profile([tmp_path], network=False)


# ----------------------------------------------------------------- platform selection


def test_darwin_branch_uses_sandbox_exec_and_blocks_when_unavailable(tmp_path, monkeypatch):
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    settings = lane.Settings(
        mode="shadow",
        engine_home=tmp_path,
        engine_root=tmp_path / "engine",
        python="/usr/bin/python3",
        delegation_root=tmp_path / "deleg",
    )
    task = lane.plan("查公告", lanes=1)[0]
    argv = lane.build_bwrap_argv(settings, task, job_dir)
    assert argv[:2] == ["/usr/bin/sandbox-exec", "-p"]
    assert str(job_dir.resolve()) in argv[2] and "(deny file-link)" in argv[2]
    assert argv[-len(lane.build_child_argv(settings, task, job_dir)) :] == lane.build_child_argv(
        settings, task, job_dir
    )
    # fail closed, never a bare process
    monkeypatch.setattr(mac_sandbox, "available", lambda: False)
    runner_calls = []
    outcome = lane.run(
        "查公告",
        settings=settings,
        runner=lambda **kw: runner_calls.append(kw),
        lanes=1,
        require_sandbox=True,
    )
    assert outcome.status == "blocked" and runner_calls == []
    assert "seatbelt" in (outcome.error or "")


# --- 金字塔分层：Seatbelt 禁读 <BASE>/etc（只读读文件步凭据读不到） ---


def test_profile_unchanged_without_deny_read(tmp_path):
    a = mac_sandbox.build_profile([tmp_path])
    b = mac_sandbox.build_profile([tmp_path], deny_read=())
    assert a == b and "file-read" not in a


def test_deny_read_roots_from_base(tmp_path):
    (tmp_path / "etc").mkdir()
    assert mac_sandbox.deny_read_roots({"JARVIS_BASE": str(tmp_path)}) == (
        str((tmp_path / "etc").resolve()),
    )
    assert mac_sandbox.deny_read_roots({}) == (
        "/Users",
        "/private/var/root",
        "/Volumes",
    )
    # 不合规 BASE 一律返回空（不抛错），且此时 profile 与旧版逐字一致。
    for bad in ("relative/path", "../escape", str(tmp_path / "missing")):
        assert mac_sandbox.deny_read_roots({"JARVIS_BASE": bad}) == (), bad
        assert mac_sandbox.build_profile(
            [tmp_path], deny_read=mac_sandbox.deny_read_roots({"JARVIS_BASE": bad})
        ) == mac_sandbox.build_profile([tmp_path])
    assert mac_sandbox.deny_read_roots({"JARVIS_BASE": "   "}) == mac_sandbox.deny_read_roots({})
    with pytest.raises(mac_sandbox.ProfileError):
        mac_sandbox.build_profile([tmp_path], deny_read=["/"])


@pytest.mark.skipif(
    sys.platform != "darwin" or not mac_sandbox.available(), reason="needs macOS Seatbelt"
)
def test_seatbelt_deny_read_blocks_direct_symlink_and_listing(tmp_path):
    secret = tmp_path / "base" / "etc"
    secret.mkdir(parents=True)
    (secret / "x.key").write_text("TOPSECRET", encoding="utf-8")
    other = tmp_path / "base" / "data"
    other.mkdir()
    (other / "ok.txt").write_text("ok", encoding="utf-8")
    os.symlink(secret / "x.key", other / "link.txt")
    job = tmp_path / "job"
    job.mkdir()

    def run(*cmd, env_base=True):
        env = {"JARVIS_BASE": str(tmp_path / "base")} if env_base else {}
        argv = mac_sandbox.wrap(list(cmd), writable=(job,), chdir=job) if not env_base else None
        old = os.environ.get("JARVIS_BASE")
        os.environ.update(env) if env_base else os.environ.pop("JARVIS_BASE", None)
        try:
            argv = mac_sandbox.wrap(list(cmd), writable=(job,), chdir=job)
        finally:
            if old is None:
                os.environ.pop("JARVIS_BASE", None)
            else:
                os.environ["JARVIS_BASE"] = old
        return subprocess.run(argv, capture_output=True, text=True, timeout=30)

    assert run("/bin/cat", str(other / "ok.txt")).stdout == "ok"
    for target in (str(secret / "x.key"), str(other / "link.txt")):
        got = run("/bin/cat", target)
        assert got.returncode != 0 and "TOPSECRET" not in got.stdout
    assert run("/bin/ls", str(secret)).returncode != 0
    # 负控：不设 JARVIS_BASE 时同一读取能成功（证明是禁读规则挡的）
    assert run("/bin/cat", str(secret / "x.key"), env_base=False).stdout == "TOPSECRET"
