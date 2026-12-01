"""``cron_runner`` 的行为钉子：自带 cron 通道必须钉在 JARVIS 自己的数据根里，且一跳出错不打死进程。

测试不加载真引擎（引擎要 3.14 + 自己的 venv），而是往 ``sys.modules`` 里注入同名假模块——
这样被测的是**本文件自己的契约**：布局、幂等登记、错误记账、心跳。
"""

from __future__ import annotations

import json
import os
import stat
import sys
import types
from pathlib import Path

import pytest

import cron_runner


@pytest.fixture
def fake_engine(monkeypatch):
    """注入假 cron.jobs / cron.scheduler_tick，记录调用并允许指定 tick 行为。"""
    state = {"jobs": [], "created": [], "tick_calls": 0, "tick_effect": None}

    package = types.ModuleType("cron")
    jobs = types.ModuleType("cron.jobs")
    tick = types.ModuleType("cron.scheduler_tick")

    def load_jobs():
        return list(state["jobs"])

    def create_job(prompt, schedule, **kwargs):
        record = {"prompt": prompt, "schedule": schedule, **kwargs}
        state["jobs"].append(record)
        state["created"].append(record["name"])
        return record

    import contextlib

    @contextlib.contextmanager
    def use_cron_store(home):
        state["store"] = home
        yield

    def get_cron_output_dir():
        return str(Path(state["store"]) / "cron" / "output")

    def tick_hook(verbose=False):  # noqa: ARG001
        state["tick_calls"] += 1
        effect = state["tick_effect"]
        if isinstance(effect, BaseException):
            raise effect
        return effect or 0

    jobs.load_jobs = load_jobs
    jobs.create_job = create_job
    jobs.use_cron_store = use_cron_store
    jobs.get_cron_output_dir = get_cron_output_dir
    tick.tick = tick_hook
    package.jobs = jobs
    package.scheduler_tick = tick

    monkeypatch.setitem(sys.modules, "cron", package)
    monkeypatch.setitem(sys.modules, "cron.jobs", jobs)
    monkeypatch.setitem(sys.modules, "cron.scheduler_tick", tick)
    return state


def test_refuses_host_hermes_home(tmp_path):
    """定时状态落在宿主 Hermes 里就等于又用了电脑上的 hermes —— 必须拒绝。"""
    with pytest.raises(RuntimeError):
        cron_runner.assert_not_host_home(Path.home() / ".hermes" / "cron-home")
    with pytest.raises(RuntimeError):
        cron_runner.assert_not_host_home(Path("/Volumes/扩展硬盘/hermes/.hermes/cron-home"))
    cron_runner.assert_not_host_home(tmp_path / "cron-home")  # 自己的数据根放行


def test_layout_is_private_and_complete(tmp_path):
    home = cron_runner.cron_home(tmp_path)
    cron_runner.ensure_layout(home)
    for path in (home, home / "scripts", home / "cron"):
        assert path.is_dir()
        assert stat.S_IMODE(path.stat().st_mode) == 0o700


def test_install_scripts_copies_executable_and_refuses_symlink(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    script = source / "job.sh"
    script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    home = cron_runner.cron_home(tmp_path)
    cron_runner.ensure_layout(home)
    assert cron_runner.install_scripts(home, source) == ["job.sh"]
    target = home / "scripts" / "job.sh"
    assert target.read_text(encoding="utf-8") == script.read_text(encoding="utf-8")
    assert stat.S_IMODE(target.stat().st_mode) == 0o700

    linked = source / "evil.sh"
    linked.symlink_to("/etc/passwd")
    with pytest.raises(RuntimeError):
        cron_runner.install_scripts(home, source)


def test_ensure_jobs_is_idempotent(tmp_path, fake_engine):
    home = cron_runner.cron_home(tmp_path)
    cron_runner.ensure_layout(home)
    declarations = (cron_runner.JobDeclaration(name="demo", schedule="every 30m", script="demo.sh"),)
    assert cron_runner.ensure_jobs(home, declarations) == ["demo"]
    assert cron_runner.ensure_jobs(home, declarations) == []  # 第二次不重建
    assert fake_engine["created"] == ["demo"]
    job = fake_engine["jobs"][0]
    assert job["no_agent"] is True and job["deliver"] == "local" and job["script"] == "demo.sh"
    assert fake_engine["store"] == str(home)


def test_step_counts_failures_by_type_only(tmp_path, fake_engine):
    """一跳出错只记类型：异常消息可能带秘密，绝不能进心跳。"""
    home = cron_runner.cron_home(tmp_path)
    cron_runner.ensure_layout(home)
    ticker = cron_runner.Ticker(tmp_path, home, interval=30.0)

    fake_engine["tick_effect"] = RuntimeError("password=hunter2 at /secret/path")
    ticker.step()
    assert ticker.consecutive_failures == 1
    assert ticker.last_error_type == "RuntimeError"
    payload = json.loads(cron_runner.heartbeat_path(tmp_path).read_text(encoding="utf-8"))
    assert payload["last_error_type"] == "RuntimeError"
    assert "hunter2" not in json.dumps(payload)
    assert stat.S_IMODE(cron_runner.heartbeat_path(tmp_path).stat().st_mode) == 0o600
    assert payload["pid"] == os.getpid()

    fake_engine["tick_effect"] = 2
    ticker.step()
    assert ticker.consecutive_failures == 0 and ticker.last_error_type is None
    assert ticker.ticks == 2 and ticker.executed == 2


def test_store_outside_home_is_refused(tmp_path, fake_engine):
    """回归钉子：存储一旦不落在自己的 cron home 里（例如退回宿主 ~/.hermes），必须拒绝执行。"""
    home = cron_runner.cron_home(tmp_path)
    cron_runner.ensure_layout(home)
    import contextlib
    import sys as _sys

    # 模拟真实的失败方式：store 上下文没生效（引擎退回宿主 ~/.hermes）
    @contextlib.contextmanager
    def _noop(_home):
        yield

    _sys.modules["cron.jobs"].use_cron_store = _noop
    fake_engine["store"] = str(Path.home() / ".hermes")
    with pytest.raises(RuntimeError):
        cron_runner.ensure_jobs(
            home, (cron_runner.JobDeclaration(name="demo", schedule="every 30m", script="demo.sh"),)
        )
    assert fake_engine["created"] == []

    ticker = cron_runner.Ticker(tmp_path, home)
    ticker.step()
    assert ticker.last_error_type == "RuntimeError"
    assert ticker.consecutive_failures == 1
    payload = json.loads(cron_runner.heartbeat_path(tmp_path).read_text(encoding="utf-8"))
    assert payload["last_error_type"] == "RuntimeError"


def test_system_exit_from_engine_does_not_kill_ticker(tmp_path, fake_engine):
    home = cron_runner.cron_home(tmp_path)
    cron_runner.ensure_layout(home)
    ticker = cron_runner.Ticker(tmp_path, home)
    fake_engine["tick_effect"] = SystemExit(2)
    ticker.step()
    assert ticker.last_error_type == "SystemExit"
    assert ticker.consecutive_failures == 1


def test_once_mode_runs_single_tick(tmp_path, fake_engine):
    fake_engine["tick_effect"] = 1
    assert cron_runner.main(["--data-root", str(tmp_path), "--once"]) == 0
    payload = json.loads(cron_runner.heartbeat_path(tmp_path).read_text(encoding="utf-8"))
    assert payload["ticks"] == 1 and payload["jobs_executed"] == 1
    assert fake_engine["tick_calls"] == 1
    assert os.environ["HERMES_HOME"] == str(cron_runner.cron_home(tmp_path))


def test_layout_refuses_symlinked_subdir(tmp_path):
    """既有符号链接目录会被 mkdir(exist_ok) 接受，随后 chmod 跟随链接改外部权限 —— 必须拒绝。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    home = cron_runner.cron_home(tmp_path)
    home.mkdir()
    (home / "scripts").symlink_to(outside)
    before = stat.S_IMODE(outside.stat().st_mode)
    with pytest.raises(RuntimeError):
        cron_runner.ensure_layout(home)
    assert stat.S_IMODE(outside.stat().st_mode) == before


def test_install_scripts_refuses_symlinked_target(tmp_path):
    """目标同名文件是符号链接时，copyfile 会跟着写进链接目标 —— 必须拒绝，且外部文件不变。"""
    outside = tmp_path / "victim.sh"
    outside.write_text("untouched\n", encoding="utf-8")
    source = tmp_path / "src"
    source.mkdir()
    (source / "job.sh").write_text("#!/bin/sh\necho new\n", encoding="utf-8")
    home = cron_runner.cron_home(tmp_path)
    cron_runner.ensure_layout(home)
    (home / "scripts" / "job.sh").symlink_to(outside)
    with pytest.raises(RuntimeError):
        cron_runner.install_scripts(home, source)
    assert outside.read_text(encoding="utf-8") == "untouched\n"


def test_non_script_job_blocks_the_tick(tmp_path, fake_engine):
    """存储里有启用的模型作业时整跳拒绝：判断不进定时器，也不能让遗留作业跑去要密钥。"""
    home = cron_runner.cron_home(tmp_path)
    cron_runner.ensure_layout(home)
    fake_engine["jobs"].append({"id": "legacy1", "name": "model-job", "no_agent": False, "script": ""})
    ticker = cron_runner.Ticker(tmp_path, home)
    ticker.step()
    assert ticker.last_error_type == "RuntimeError"
    assert ticker.consecutive_failures == 1
    assert fake_engine["tick_calls"] == 0


def test_heartbeat_write_failure_does_not_kill_the_ticker(tmp_path, fake_engine, monkeypatch):
    home = cron_runner.cron_home(tmp_path)
    cron_runner.ensure_layout(home)
    ticker = cron_runner.Ticker(tmp_path, home)

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(cron_runner, "_write_heartbeat", boom)
    ticker.step()  # 不能抛
    assert ticker.ticks == 1
    assert ticker.last_error_type == "HeartbeatWriteFailed"


def test_second_instance_does_not_register_anything(tmp_path, fake_engine):
    """锁在登记之前：另一实例持锁时，本实例既不登记也不 tick（先查后建会双建）。"""
    import fcntl

    cron_runner.JOB_DECLARATIONS = (
        cron_runner.JobDeclaration(name="demo", schedule="every 30m", script="demo.sh"),
    )
    try:
        cron_runner.ensure_layout(cron_runner.cron_home(tmp_path))
        holder = open(cron_runner.lock_path(tmp_path), "a+")
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert cron_runner.main(["--data-root", str(tmp_path), "--once"]) == 0
        assert fake_engine["created"] == [] and fake_engine["tick_calls"] == 0
        fcntl.flock(holder, fcntl.LOCK_UN)
        holder.close()
    finally:
        cron_runner.JOB_DECLARATIONS = ()


def test_lock_file_symlink_is_refused(tmp_path, fake_engine):
    """锁文件被预置成符号链接时，truncate/write 会清空外部文件 —— 必须拒绝拿锁。"""
    outside = tmp_path / "victim.txt"
    outside.write_text("keep me\n", encoding="utf-8")
    data_root = tmp_path / "root"
    data_root.mkdir()
    cron_runner.lock_path(data_root).symlink_to(outside)
    # 安全拒绝必须非零退出：这一跳根本没跑，不能按成功算
    assert cron_runner.main(["--data-root", str(data_root), "--once"]) == 3
    assert outside.read_text(encoding="utf-8") == "keep me\n"
    assert fake_engine["tick_calls"] == 0


def test_home_swap_is_detected(tmp_path, fake_engine):
    """cron home 在运行中被换成符号链接（inode 变化）时，本跳必须拒绝而不是落到宿主/外部。"""
    home = cron_runner.cron_home(tmp_path)
    cron_runner.ensure_layout(home)
    ticker = cron_runner.Ticker(tmp_path, home)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    moved = tmp_path / "cron-home-moved"
    home.rename(moved)
    home.symlink_to(elsewhere)
    ticker.step()
    assert ticker.last_error_type == "RuntimeError"
    assert fake_engine["tick_calls"] == 0


def test_heartbeat_ignores_preplaced_temp_symlink(tmp_path):
    """固定名临时文件可被预置成符号链接；现在用 mkstemp(O_EXCL) + 随机名，外部文件不受影响。"""
    outside = tmp_path / "victim.json"
    outside.write_text("untouched\n", encoding="utf-8")
    data_root = tmp_path / "root"
    data_root.mkdir()
    (data_root / ".cron-ticker.heartbeat.tmp").symlink_to(outside)
    cron_runner._write_heartbeat(data_root, {"ticks": 1})
    assert outside.read_text(encoding="utf-8") == "untouched\n"
    payload = json.loads(cron_runner.heartbeat_path(data_root).read_text(encoding="utf-8"))
    assert payload["ticks"] == 1


def test_missing_data_root_is_created(tmp_path, fake_engine):
    data_root = tmp_path / "not" / "there" / "yet"
    assert cron_runner.main(["--data-root", str(data_root), "--once"]) == 0
    assert data_root.is_dir()
    assert fake_engine["tick_calls"] == 1


def test_step_returns_this_ticks_count(tmp_path, fake_engine):
    home = cron_runner.cron_home(tmp_path)
    cron_runner.ensure_layout(home)
    ticker = cron_runner.Ticker(tmp_path, home)
    fake_engine["tick_effect"] = 1
    assert ticker.step() == 1
    assert ticker.step() == 1  # 返回“本跳”而不是累计值
    assert ticker.executed == 2


def test_heartbeat_failure_counts_as_failure(tmp_path, fake_engine, monkeypatch):
    home = cron_runner.cron_home(tmp_path)
    cron_runner.ensure_layout(home)
    ticker = cron_runner.Ticker(tmp_path, home)

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(cron_runner, "_write_heartbeat", boom)
    ticker.step()
    ticker.step()
    # 持续写不出心跳时计数必须持续增长，不能被下一跳的成功 tick 归零
    assert ticker.consecutive_failures >= 2


def test_lock_file_hardlink_is_refused(tmp_path, fake_engine):
    """预置硬链接同样能让 truncate 清空外部普通文件 —— 只拒符号链接不够。"""
    outside = tmp_path / "victim.txt"
    outside.write_text("keep me\n", encoding="utf-8")
    data_root = tmp_path / "root"
    data_root.mkdir()
    os.link(outside, cron_runner.lock_path(data_root))
    assert cron_runner.main(["--data-root", str(data_root), "--once"]) == 3
    assert outside.read_text(encoding="utf-8") == "keep me\n"
    assert fake_engine["tick_calls"] == 0


def test_script_install_does_not_truncate_hardlinked_target(tmp_path):
    """目标脚本若是外部文件的硬链接，覆盖时不能顺着 inode 改外部内容。"""
    outside = tmp_path / "external.sh"
    outside.write_text("external\n", encoding="utf-8")
    source = tmp_path / "src"
    source.mkdir()
    (source / "job.sh").write_text("#!/bin/sh\necho new\n", encoding="utf-8")
    home = cron_runner.cron_home(tmp_path)
    cron_runner.ensure_layout(home)
    os.link(outside, home / "scripts" / "job.sh")
    cron_runner.install_scripts(home, source)
    assert outside.read_text(encoding="utf-8") == "external\n"  # 外部 inode 没被动
    assert (home / "scripts" / "job.sh").read_text(encoding="utf-8").startswith("#!/bin/sh\necho new")


def test_heartbeat_failure_then_success_resets(tmp_path, fake_engine, monkeypatch):
    """心跳失败后必须能恢复：下一次写成功要清零，不能永久挂着 HeartbeatWriteFailed。"""
    home = cron_runner.cron_home(tmp_path)
    cron_runner.ensure_layout(home)
    ticker = cron_runner.Ticker(tmp_path, home)

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    real = cron_runner._write_heartbeat
    monkeypatch.setattr(cron_runner, "_write_heartbeat", boom)
    ticker.step()
    assert ticker.consecutive_failures == 1 and ticker.last_error_type == "HeartbeatWriteFailed"
    monkeypatch.setattr(cron_runner, "_write_heartbeat", real)
    ticker.step()
    assert ticker.consecutive_failures == 0 and ticker.last_error_type is None


def test_install_scripts_refuses_dangling_symlink_target(tmp_path):
    """悬空符号链接 exists() 为假，会绕过“存在就查”的旧检查 —— lstat 必须拒。"""
    source = tmp_path / "src"
    source.mkdir()
    (source / "job.sh").write_text("#!/bin/sh\necho new\n", encoding="utf-8")
    home = cron_runner.cron_home(tmp_path)
    cron_runner.ensure_layout(home)
    (home / "scripts" / "job.sh").symlink_to(tmp_path / "does-not-exist")
    with pytest.raises(RuntimeError):
        cron_runner.install_scripts(home, source)


def test_once_mode_returns_nonzero_when_the_tick_failed(tmp_path, fake_engine):
    """探针靠退出码分辨真成功：本跳失败必须非零。"""
    fake_engine["tick_effect"] = RuntimeError("engine boom")
    assert cron_runner.main(["--data-root", str(tmp_path), "--once"]) == 1


def test_install_scripts_writes_complete_files(tmp_path):
    """短写不许当成写完：装完的脚本内容必须与源文件逐字节一致。"""
    source = tmp_path / "src"
    source.mkdir()
    body = "#!/bin/sh\n" + ("echo " + "x" * 200 + "\n") * 50
    (source / "big.sh").write_text(body, encoding="utf-8")
    home = cron_runner.cron_home(tmp_path)
    cron_runner.ensure_layout(home)
    cron_runner.install_scripts(home, source)
    assert (home / "scripts" / "big.sh").read_text(encoding="utf-8") == body


def test_home_swap_during_tick_is_detected(tmp_path, fake_engine):
    """tick 期间目录被换掉：跳前检查通过、跳后必须发现并记失败（不能静默按成功）。"""
    home = cron_runner.cron_home(tmp_path)
    cron_runner.ensure_layout(home)
    ticker = cron_runner.Ticker(tmp_path, home)
    moved = tmp_path / "cron-home-original"

    def swap_then_tick(verbose=False):  # noqa: ARG001
        home.rename(moved)
        home.symlink_to(tmp_path / "elsewhere")
        return 0

    fake_engine["tick_effect"] = None
    import sys as _sys
    _sys.modules["cron.scheduler_tick"].tick = swap_then_tick
    ticker.step()
    assert ticker.last_error_type == "RuntimeError"
    assert ticker.consecutive_failures == 1


def test_no_declared_jobs_means_nothing_to_register():
    """空声明表也是答案：当前 JARVIS 内部没有需要搬的纯定时活（审计结论文档在 run/acceptance）。"""
    assert cron_runner.JOB_DECLARATIONS == ()
