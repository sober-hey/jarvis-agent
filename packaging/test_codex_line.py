"""Codex 线路：事件判定、节奏、锁、限流、脱敏、bwrap 牢笼、CEO 换线与中途用尽。

全部用假 codex 脚本，不连真实服务、不碰任何登录文件，也不要求真的 bwrap：
``sandbox_argv`` 在不需要验证挂载的用例里被替换成恒等函数。
"""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import codex_line  # noqa: E402
import sandbox_backend  # noqa: E402

# --------------------------------------------------------------------------- 假 CLI


def _jsonl(*events: dict) -> str:
    return "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events)


def ok_events(reply: str = "ok") -> str:
    """真实 codex 0.162 成功事件的样子（thread/turn/item/turn.completed）。"""
    return _jsonl(
        {"type": "thread.started", "thread_id": "t-1"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": reply}},
        {"type": "turn.completed"},
    )


def exhausted_events(message: str | None = None) -> str:
    message = message or ("You've hit your usage limit. Upgrade to Pro "
                          "or try again at Nov 4th, 2026 2:36 PM.")
    return _jsonl(
        {"type": "thread.started", "thread_id": "t-1"},
        {"type": "error", "message": message},
        {"type": "turn.failed", "error": {"message": message}},
    )


def _fake_codex(tmp_path: Path, *, rc: int = 0, stdout: str = "", stderr: str = "",
                sleep: float = 0.0, spawn_child: bool = False,
                ignore_child_term: bool = False) -> tuple[Path, Path, Path, Path]:
    """写一个假 codex：把 env/argv 落盘、计次，再按配置输出。"""
    cfg_path = tmp_path / "fake.json"
    env_out = tmp_path / "env.json"
    argv_out = tmp_path / "argv.json"
    counter = tmp_path / "counter.txt"
    child_pid = tmp_path / "child.pid"
    script = tmp_path / "codex"
    script.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, os, subprocess, sys, time
            cfg = json.load(open({str(cfg_path)!r}))
            with open(cfg["env_out"], "w") as fh:
                json.dump(dict(os.environ), fh, sort_keys=True)
            with open(cfg["argv_out"], "w") as fh:
                json.dump(sys.argv[1:], fh)
            with open(cfg["counter"], "a") as fh:
                fh.write("x\\n")
            if cfg.get("spawn_child"):
                child_code = ("import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                              "time.sleep(120)" if cfg.get("ignore_child_term")
                              else "import time; time.sleep(120)")
                child = subprocess.Popen([sys.executable, "-c", child_code])
                with open(cfg["child_pid"], "w") as fh:
                    fh.write(str(child.pid))
            if cfg.get("sleep"):
                time.sleep(cfg["sleep"])
            sys.stdout.write(cfg.get("stdout") or "")
            sys.stderr.write(cfg.get("stderr") or "")
            sys.exit(int(cfg.get("rc") or 0))
            """
        ),
        encoding="utf-8",
    )
    script.chmod(0o755)
    cfg_path.write_text(json.dumps({
        "env_out": str(env_out), "argv_out": str(argv_out), "counter": str(counter),
        "child_pid": str(child_pid), "rc": rc, "stdout": stdout, "stderr": stderr,
        "sleep": sleep, "spawn_child": spawn_child,
        "ignore_child_term": ignore_child_term,
    }), encoding="utf-8")
    return script, env_out, argv_out, counter


def _env(script: Path, tmp_path: Path, **extra: str) -> dict:
    env = {
        "PATH": f"{script.parent}:/usr/local/bin:/usr/bin:/bin",
        "JARVIS_CODEX_BIN": str(script),
        "JARVIS_CODEX_HOME": str(tmp_path / "codex-home"),
        "JARVIS_CODEX_MODEL": "gpt-6-astra",
    }
    env.update({key: str(value) for key, value in extra.items()})
    return env


def _identity_sandbox(monkeypatch) -> None:
    """不需要验证挂载的用例：把牢笼构造函数换成恒等函数。"""
    monkeypatch.setattr(codex_line, "sandbox_argv", lambda argv, **kwargs: list(argv))


def _count(counter: Path) -> int:
    if not counter.is_file():
        return 0
    return len([line for line in counter.read_text(encoding="utf-8").splitlines() if line.strip()])


def _workdir(tmp_path: Path) -> tuple[Path, Path]:
    """工作区必须落在 data_root/tasks 下（与生产一致）。"""
    root = tmp_path / "data"
    work = root / "tasks" / "work"
    work.mkdir(parents=True)
    return root, work


# --------------------------------------------------------------------------- 判定


@pytest.mark.parametrize("stdout,rc,probe,expected", [
    (exhausted_events(), 0, False, "exhausted"),
    (exhausted_events("Usage Limit reached"), 1, False, "exhausted"),
    (ok_events("ok"), 0, False, "available"),
    (ok_events("done"), 0, False, "available"),
    (ok_events("ok"), 0, True, "available"),
    (ok_events("OK"), 0, True, "available"),
    (ok_events("sure thing"), 0, True, "unknown"),
    # 任务正文/工具输出里出现 usage limit 不算额度用尽
    (ok_events("the usage limit is 20 runs per hour"), 0, False, "available"),
    # 没有 turn.completed 就不能算可用
    (_jsonl({"type": "thread.started"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}),
     0, False, "unknown"),
    # 有 error/turn.failed 就不能算可用
    (_jsonl({"type": "turn.completed"},
            {"type": "error", "message": "model overloaded"}), 0, False, "unknown"),
    # rc 不为 0 就不能算可用
    (ok_events("ok"), 1, False, "unknown"),
    # 没有 agent_message 的空转不算可用
    (_jsonl({"type": "turn.started"}, {"type": "turn.completed"}), 0, False, "unknown"),
    # 纯文本（旧实现靠整段子串）现在必须读不懂 → unknown（负控 ①）
    ("usage limit reached; try again at 2030-01-01T00:00:00Z", 0, False, "unknown"),
    ("ok", 0, False, "unknown"),
    ("", 0, False, "unknown"),
    (None, 0, False, "unknown"),
])
def test_classify_output_table(stdout, rc, probe, expected):
    assert codex_line.classify_events(stdout, rc, probe=probe)["state"] == expected


def test_classify_priority_exhausted_beats_rc_zero():
    assert codex_line.classify_events(exhausted_events(), 0)["state"] == "exhausted"


def test_agent_message_is_extracted_as_reply():
    verdict = codex_line.classify_events(ok_events("hello\nworld"), 0)
    assert verdict["reply"] == "hello\nworld"


def test_unknown_event_types_are_ignored():
    stdout = _jsonl(
        {"type": "thread.started", "thread_id": "t"},
        {"type": "turn.started"},
        {"type": "future.event", "payload": {"whatever": 1}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
        {"type": "turn.completed"},
    )
    assert codex_line.classify_events(stdout, 0, probe=True)["state"] == "available"


def test_reported_reset_is_recorded_not_judged():
    assert codex_line.reported_reset(
        "usage limit reached, try again at 2030-01-01T00:00:00Z") == "2030-01-01T00:00:00Z"
    assert codex_line.reported_reset("try again at 2030-02-30T00:00:00Z") == ""
    assert codex_line.reported_reset("try again at 2030-01-01T00:00:00Zleaked") == ""
    assert codex_line.reported_reset("nothing here") == ""
    assert codex_line.reported_reset(None) == ""


def test_invalid_reported_reset_matches_returned_and_persisted_state(tmp_path: Path):
    root = tmp_path / "data"
    result = codex_line.note_result(
        root, exhausted_events("usage limit, try again at 2030-02-30T00:00:00Z"), 1,
        now=2.0,
    )

    assert result["reported_reset"] == ""
    stored = codex_line.read_state(root)
    assert stored is not None
    assert stored["reported_reset"] == result["reported_reset"]


# --------------------------------------------------------------------------- 节奏


def test_reported_reset_in_future_still_probes_on_schedule(tmp_path, monkeypatch):
    """Sir 的核心要求：官方给的恢复时刻再远，也按自己的节奏探。"""
    script, _, _, counter = _fake_codex(tmp_path, rc=1, stdout=exhausted_events(
        "usage limit reached, try again at 2099-12-31T23:59:59Z"))
    env = _env(script, tmp_path)
    root = tmp_path / "data"
    t0 = 1_800_000_000.0
    _identity_sandbox(monkeypatch)

    first = codex_line.probe(root, now=t0, environ=env)
    assert first["state"] == "exhausted" and first["checked"] is True
    assert "2099" in first["reported_reset"]
    assert first["next_probe_at_epoch"] == t0 + codex_line.DEFAULT_PROBE_MINUTES * 60

    early = codex_line.probe(root, now=t0 + 29 * 60, environ=env)
    assert early["checked"] is False and early["skipped"] == "not_due"
    assert _count(counter) == 1

    due = codex_line.probe(root, now=t0 + 30 * 60, environ=env)
    assert due["checked"] is True and due["state"] == "exhausted"
    assert _count(counter) == 2


def test_probe_minutes_env_and_floor(tmp_path):
    script, _, _, _ = _fake_codex(tmp_path)
    env = _env(script, tmp_path, JARVIS_CODEX_PROBE_MINUTES="1")
    assert codex_line.probe_minutes(env) == codex_line.MIN_PROBE_MINUTES
    env["JARVIS_CODEX_PROBE_MINUTES"] = "45"
    assert codex_line.probe_minutes(env) == 45
    env["JARVIS_CODEX_PROBE_MINUTES"] = "nonsense"
    assert codex_line.probe_minutes(env) == codex_line.DEFAULT_PROBE_MINUTES


def test_probe_requires_exact_ok_reply(tmp_path, monkeypatch):
    script, _, _, _ = _fake_codex(tmp_path, stdout=ok_events("all good"))
    env = _env(script, tmp_path)
    _identity_sandbox(monkeypatch)
    result = codex_line.probe(tmp_path / "data", now=1.0, environ=env)
    assert result["state"] == "unknown"


def test_probe_ignores_stderr_banner(tmp_path, monkeypatch):
    """stderr 里的横幅不是回复，也不能把线路判成可用。"""
    script, _, _, _ = _fake_codex(
        tmp_path, stdout=_jsonl({"type": "turn.started"}, {"type": "turn.completed"}),
        stderr="ok\n")
    env = _env(script, tmp_path)
    _identity_sandbox(monkeypatch)
    result = codex_line.probe(tmp_path / "data", now=1.0, environ=env)
    assert result["state"] == "unknown"


def test_available_is_not_probed_again(tmp_path, monkeypatch):
    script, _, _, counter = _fake_codex(tmp_path, stdout=ok_events("ok"))
    env = _env(script, tmp_path)
    root = tmp_path / "data"
    t0 = 1_800_000_000.0
    _identity_sandbox(monkeypatch)

    first = codex_line.probe(root, now=t0, environ=env)
    assert first["state"] == "available" and codex_line.available(root, environ=env) is True
    assert first["next_probe_at_epoch"] is None

    later = codex_line.probe(root, now=t0 + 7 * 86400, environ=env)
    assert later["checked"] is False and later["skipped"] == "available"
    assert _count(counter) == 1


def test_unknown_state_reprobes_on_schedule(tmp_path, monkeypatch):
    script, _, _, counter = _fake_codex(tmp_path, rc=127, stdout="boom\n")
    env = _env(script, tmp_path)
    root = tmp_path / "data"
    t0 = 1_800_000_000.0
    _identity_sandbox(monkeypatch)
    first = codex_line.probe(root, now=t0, environ=env)
    assert first["state"] == "unknown"
    assert first["next_probe_at_epoch"] == t0 + 30 * 60
    again = codex_line.probe(root, now=t0 + 31 * 60, environ=env)
    assert again["checked"] is True
    assert _count(counter) == 2


# --------------------------------------------------------------------------- 状态文件 / 锁


def test_state_file_is_0600_and_atomic(tmp_path, monkeypatch):
    script, _, _, _ = _fake_codex(tmp_path, stdout=ok_events("ok"))
    root = tmp_path / "data"
    _identity_sandbox(monkeypatch)
    codex_line.probe(root, now=1.0, environ=_env(script, tmp_path))
    path = root / codex_line.STATE_FILENAME
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert set(payload) >= {"state", "checked_at", "next_probe_at", "reported_reset"}
    assert payload["state"] == "available"
    assert not list(root.glob(".codex-line.*"))


@pytest.mark.parametrize("body", [
    "{not json",
    "[]",
    '{"state": "maybe"}',
    "",
])
def test_corrupt_state_fails_closed(tmp_path, body):
    root = tmp_path / "data"
    root.mkdir()
    (root / codex_line.STATE_FILENAME).write_text(body, encoding="utf-8")
    assert codex_line.read_state(root) is None
    assert codex_line.available(root) is False


def test_missing_state_fails_closed(tmp_path):
    assert codex_line.available(tmp_path / "nope") is False


def test_unopenable_lock_is_skipped_not_fatal(tmp_path):
    """锁文件被 root 建成打不开的东西时：记日志、跳过本次，绝不崩。"""
    script, _, _, counter = _fake_codex(tmp_path, stdout=ok_events("ok"))
    root = tmp_path / "data"
    root.mkdir()
    (root / codex_line.LOCK_FILENAME).mkdir()  # open("a+") 会抛 IsADirectoryError
    result = codex_line.probe(root, now=1.0, environ=_env(script, tmp_path))
    assert result["checked"] is False and result["skipped"] == "locked"
    assert _count(counter) == 0


def test_probe_does_not_hold_state_lock_or_overwrite_task_result(tmp_path, monkeypatch):
    script, _, _, _ = _fake_codex(tmp_path, stdout=ok_events("ok"))
    env = _env(script, tmp_path)
    root = tmp_path / "data"
    entered = threading.Event()
    release = threading.Event()
    task_done = threading.Event()
    probe_result = {}
    task_state = {}
    state_lock_available_during_cli = []

    def runner(argv, child_env, timeout, cwd):
        with codex_line._state_lock(root) as acquired:
            state_lock_available_during_cli.append(acquired)
        entered.set()
        assert release.wait(10)
        return 0, ok_events("ok"), False

    def record_task_result():
        try:
            task_state.update(codex_line.note_result(
                root, exhausted_events(), 1, started_at=1.5, now=2.0, environ=env))
        finally:
            task_done.set()

    _identity_sandbox(monkeypatch)
    worker = threading.Thread(target=lambda: probe_result.update(
        codex_line.probe(root, runner=runner, now=1.0, environ=env)))
    worker.start()
    assert entered.wait(10)
    task = threading.Thread(target=record_task_result)
    task.start()
    task_finished_during_cli = task_done.wait(2)
    release.set()
    task.join(timeout=10)
    worker.join(timeout=10)

    assert not worker.is_alive()
    assert not task.is_alive()
    assert task_finished_during_cli, "task exhaustion waited for the probe CLI to release the state lock"
    assert state_lock_available_during_cli == [True]
    assert task_state["state"] == "exhausted"
    state_path = codex_line.state_path(root)
    assert state_path.exists(), "task exhaustion should be committed to the shared state"
    with state_path.open(encoding="utf-8") as handle:
        assert json.load(handle)["state"] == "exhausted"
    assert not list(root.glob(f"{codex_line.PENDING_FILENAME}-*"))
    assert codex_line.read_state(root)["state"] == "exhausted"
    assert probe_result


def test_two_concurrent_probes_only_one_runs(tmp_path):
    script, _, _, counter = _fake_codex(tmp_path, stdout=ok_events("ok"), sleep=1.5)
    env = _env(script, tmp_path)
    root = tmp_path / "data"
    code = textwrap.dedent(
        f"""\
        import json, os, sys
        sys.path.insert(0, {str(HERE)!r})
        import codex_line
        codex_line.sandbox_argv = lambda argv, **kwargs: list(argv)
        env = json.loads(os.environ["PROBE_ENV"])
        out = codex_line.probe({str(root)!r}, environ=env)
        print(json.dumps(out))
        """
    )
    child_env = dict(os.environ)
    child_env["PROBE_ENV"] = json.dumps(env)
    first = subprocess.Popen([sys.executable, "-c", code], env=child_env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    time.sleep(0.6)
    second = subprocess.Popen([sys.executable, "-c", code], env=child_env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out1, err1 = first.communicate(timeout=60)
    out2, err2 = second.communicate(timeout=60)
    assert first.returncode == 0 and second.returncode == 0, (err1, err2)
    results = [json.loads(out1.strip().splitlines()[-1]), json.loads(out2.strip().splitlines()[-1])]
    assert _count(counter) == 1
    assert [str(item.get("skipped")) for item in results].count("locked") == 1
    assert any(item.get("checked") is True for item in results)


# --------------------------------------------------------------------------- 环境白名单


def test_probe_passes_only_whitelisted_env(tmp_path, monkeypatch):
    script, env_out, argv_out, _ = _fake_codex(tmp_path, stdout=ok_events("ok"))
    env = _env(script, tmp_path, SECRET_TOKEN="leak-me", LEAKY_VALUE="nope",
               HOME="/tmp/fake-home", HTTPS_PROXY="http://127.0.0.1:7890",
               HTTP_PROXY="http://127.0.0.1:7890", NO_PROXY="localhost,127.0.0.1")
    _identity_sandbox(monkeypatch)
    codex_line.probe(tmp_path / "data", now=1.0, environ=env)

    seen = json.loads(env_out.read_text(encoding="utf-8"))
    # 假 codex 自己也是 CPython，且跑在 macOS 上：解释器会补 LC_CTYPE（C locale
    # 下强制 C.UTF-8），CoreFoundation 会补 __CF_USER_TEXT_ENCODING——这两个都不是
    # 我们传的。除此之外必须严格是白名单（SCERET_TOKEN/LEAKY_VALUE 等一律不许出现）。
    injected = {"LC_CTYPE", "__CF_USER_TEXT_ENCODING"}
    assert set(seen) - injected <= set(codex_line.ENV_KEYS)
    assert "SECRET_TOKEN" not in seen and "LEAKY_VALUE" not in seen
    assert "JARVIS_CODEX_BIN" not in seen and "JARVIS_CODEX_MODEL" not in seen
    assert seen["CODEX_HOME"] == str(tmp_path / "codex-home")
    assert seen["HOME"] == "/tmp/fake-home"
    assert seen["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    assert seen["NO_PROXY"] == "localhost,127.0.0.1"

    argv = json.loads(argv_out.read_text(encoding="utf-8"))
    assert argv[:2] == ["exec", "--json"]
    assert "--ignore-user-config" in argv
    assert "-s" in argv and argv[argv.index("-s") + 1] == "read-only"
    assert 'web_search="disabled"' in argv
    assert "--skip-git-repo-check" in argv
    assert argv[-2:] == ["--", codex_line.PROBE_PROMPT]
    assert argv[argv.index("-m") + 1] == "gpt-6-astra"


def test_cli_env_ignores_extra_vars(monkeypatch):
    monkeypatch.setenv("SECRET_TOKEN", "leak-me")
    monkeypatch.setenv("JARVIS_CODEX_HOME", "/tmp/codex-home")
    env = codex_line.cli_env()
    assert set(env) <= set(codex_line.ENV_KEYS)
    assert "SECRET_TOKEN" not in env
    assert env["CODEX_HOME"] == "/tmp/codex-home"


def test_model_comes_from_env(tmp_path, monkeypatch):
    script, _, argv_out, _ = _fake_codex(tmp_path, stdout=ok_events("ok"))
    env = _env(script, tmp_path, JARVIS_CODEX_MODEL="gpt-custom")
    _identity_sandbox(monkeypatch)
    codex_line.probe(tmp_path / "data", now=1.0, environ=env)
    argv = json.loads(argv_out.read_text(encoding="utf-8"))
    assert argv[argv.index("-m") + 1] == "gpt-custom"


# --------------------------------------------------------------------------- argv / 注入


def test_step_argv_puts_prompt_after_double_dash():
    """负控 ③：prompt 以 - 开头也不能被当成选项。"""
    argv = codex_line.step_argv("/opt/codex-cli/bin/codex", "gpt-6-astra", "/tmp/w", "--dangerously-bypass")
    assert argv[-2:] == ["--", "--dangerously-bypass"]
    dash = argv.index("--")
    for flag in ("-s", "-c", "-C", "-m"):
        assert argv.index(flag) < dash
    assert argv[argv.index("-s") + 1] == "workspace-write"
    assert "sandbox_workspace_write.network_access=false" in argv
    assert 'web_search="disabled"' in argv
    assert "read-only" not in argv


def test_step_argv_has_json_flag():
    argv = codex_line.step_argv("codex", "m", "/tmp/w", "do it")
    assert argv[1:3] == ["exec", "--json"]


def test_step_argv_is_isolated(tmp_path):
    argv = codex_line.step_argv("/opt/codex-cli/bin/codex", "gpt-6-astra", "/tmp/w", "do it")
    assert argv[:3] == ["/opt/codex-cli/bin/codex", "exec", "--json"]
    assert argv[argv.index("-C") + 1] == "/tmp/w"
    assert argv[-2:] == ["--", "do it"]


# --------------------------------------------------------------------------- bwrap 牢笼


def test_sandbox_argv_blocks_production_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_line, "_sandbox_ready", lambda: True)
    root, work = _workdir(tmp_path)
    home = tmp_path / "codex-home"
    home.mkdir()
    argv = codex_line.sandbox_argv(["codex", "exec"], workdir=work, task_root=root,
                                   codex_home_dir=home)
    assert sandbox_backend.is_wrapped(argv), argv[:2]
    profile = "\n".join(argv)
    # 本机 127.0.0.1:7890 代理要走网络：seatbelt 下等价于「profile 里没有 (deny network*)」
    assert "(deny network*)" not in profile
    # 家目录整体禁读，但 codex 自己的登录态必须放行回来（否则 codex 起不来）
    assert f'(deny file-read* file-write* (subpath "{Path.home().resolve()}"))' in profile
    assert f'(allow file-read* (subpath "{home.resolve()}"))' in profile
    write_rules = [ln for ln in profile.splitlines() if "file-write*" in ln and ln.strip().startswith("(allow")]
    assert any(str(work.resolve()) in ln for ln in write_rules)
    assert any(str(home.resolve()) in ln for ln in write_rules)
    # 生产凭据/控制面目录绝不能被写成可写（结构性负控）
    for bad in ("/etc/jarvis", "/var/lib/jarvis", "/opt/jarvis", "/root", "/home"):
        assert not any(bad in ln for ln in write_rules), bad


def test_sandbox_argv_refuses_workdir_outside_task_root(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_line, "_sandbox_ready", lambda: True)
    root, _ = _workdir(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    with pytest.raises(codex_line.SandboxUnavailable):
        codex_line.sandbox_argv(["codex"], workdir=outside, task_root=root)


def test_run_step_fails_closed_when_bwrap_unavailable(tmp_path, monkeypatch):
    script, _, _, counter = _fake_codex(tmp_path, stdout=ok_events("ok"))
    root, work = _workdir(tmp_path)
    codex_line._write_state(root, "available", checked_at=0.0, next_probe_at=None, reported_reset="")
    monkeypatch.setattr(codex_line, "_sandbox_ready", lambda: False)
    out = codex_line.run_step("hi", workdir=work, data_root=root, environ=_env(script, tmp_path))
    assert out["ok"] is False and out["error"] == "bwrap_unavailable"
    assert _count(counter) == 0


def test_run_step_uses_sandbox_argv(tmp_path, monkeypatch):
    root, work = _workdir(tmp_path)
    codex_line._write_state(root, "available", checked_at=0.0, next_probe_at=None, reported_reset="")
    seen = {}

    def fake_sandbox(argv, **kwargs):
        seen.update(kwargs)
        seen["argv"] = list(argv)
        return ["/usr/bin/bwrap", "--", *argv]

    monkeypatch.setattr(codex_line, "sandbox_argv", fake_sandbox)
    env = {
        "JARVIS_CODEX_BIN": str(Path(sys.executable)),
        "PATH": "/usr/bin:/bin",
        "JARVIS_CODEX_HOME": str(tmp_path / "codex-home"),
    }
    out = codex_line.run_step("hi", workdir=work, data_root=root, environ=env,
                              runner=lambda a, e, t, c: (0, ok_events("done"), False))
    assert out["ok"] is True
    assert seen["workdir"] == work and seen["task_root"] == root
    assert seen["codex_home_dir"] == tmp_path / "codex-home"


# --------------------------------------------------------------------------- 限流


def test_rate_limit_counts_runs_not_probes(tmp_path, monkeypatch):
    script, _, _, _ = _fake_codex(tmp_path, stdout=ok_events("ok"))
    root, work = _workdir(tmp_path)
    env = _env(script, tmp_path, JARVIS_CODEX_MAX_RUNS_PER_HOUR="1")
    codex_line._write_state(root, "available", checked_at=0.0, next_probe_at=None, reported_reset="")
    _identity_sandbox(monkeypatch)

    assert codex_line.probe(root, now=time.time(), environ=env)["skipped"] == "available"
    assert codex_line.remaining_runs(root, environ=env) == 1

    assert codex_line.run_step("hi", workdir=work, data_root=root, environ=env)["ok"] is True
    assert codex_line.remaining_runs(root, environ=env) == 0
    assert codex_line.available(root, environ=env) is False
    second = codex_line.run_step("hi", workdir=work, data_root=root, environ=env)
    assert second["ok"] is False and second["error"] == "codex_line_unavailable"


def test_rate_limit_env_floor(monkeypatch):
    assert codex_line.max_runs_per_hour({}) == 20
    assert codex_line.max_runs_per_hour({"JARVIS_CODEX_MAX_RUNS_PER_HOUR": "0"}) == 20
    assert codex_line.max_runs_per_hour({"JARVIS_CODEX_MAX_RUNS_PER_HOUR": "5"}) == 5


# --------------------------------------------------------------------------- 脱敏


def test_step_output_is_redacted_before_return(tmp_path, monkeypatch):
    from subprocess_env import register_secret

    secret = "sk-live-abcdef1234567890"  # fake fixture value (not a real credential)
    register_secret(secret)
    script, _, _, _ = _fake_codex(tmp_path, stdout=ok_events(f"token={secret}"))
    root, work = _workdir(tmp_path)
    codex_line._write_state(root, "available", checked_at=0.0, next_probe_at=None, reported_reset="")
    _identity_sandbox(monkeypatch)
    out = codex_line.run_step("hi", workdir=work, data_root=root, environ=_env(script, tmp_path))
    assert out["ok"] is True
    assert secret not in out["text"]
    assert "[REDACTED]" in out["text"]


def test_redact_output_scrubs_structured_values_and_key_prefixes():
    text = '{"access_token":"json-value-123456789","api_key":"plain-value-123456789"} sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345 (fake) ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789'  # fake fixture value (not a real credential)
    result = codex_line.redact_output(text)
    for value in ("json-value-123456789", "plain-value-123456789",
                  "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ012345",  # fake fixture value (not a real credential)
                  "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"):
        assert value not in result
    # 结构化容器现在整块打掉（一个 [REDACTED] 盖整个对象），所以按“秘密全消失”判定，
    # 不按 [REDACTED] 出现次数（次数会随容器整块遮盖而变少，r30）
    assert result.count("[REDACTED]") >= 1


# --------------------------------------------------------------------------- 超时杀进程组


def test_timeout_kills_process_group(tmp_path, monkeypatch):
    script, _, _, _ = _fake_codex(tmp_path, stdout=ok_events("ok"), spawn_child=True,
                                  ignore_child_term=True, sleep=120)
    root, work = _workdir(tmp_path)
    codex_line._write_state(root, "available", checked_at=0.0, next_probe_at=None, reported_reset="")
    _identity_sandbox(monkeypatch)
    started = time.monotonic()
    out = codex_line.run_step("hi", workdir=work, data_root=root,
                              environ=_env(script, tmp_path), timeout=1.5)
    assert out["ok"] is False and out["error"] == "codex_unknown"
    assert time.monotonic() - started < 30
    pid_file = tmp_path / "child.pid"
    assert pid_file.is_file()
    pid = int(pid_file.read_text().strip())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        finally:
            pytest.fail("grandchild survived the timeout")


# --------------------------------------------------------------------------- 执行一步


def test_step_refuses_workdir_with_codex_dir(tmp_path, monkeypatch):
    root, work = _workdir(tmp_path)
    (work / ".codex").mkdir()
    _identity_sandbox(monkeypatch)
    out = codex_line.run_step("hi", workdir=work, data_root=root,
                              runner=lambda a, e, t, c: (0, ok_events("ok"), False))
    assert out["ok"] is False and out["error"] == "codex_dir_refused"


def test_step_refuses_codex_dir_in_ancestor(tmp_path, monkeypatch):
    root, work = _workdir(tmp_path)
    (root / "tasks" / ".codex").mkdir()
    _identity_sandbox(monkeypatch)
    out = codex_line.run_step("hi", workdir=work, data_root=root,
                              runner=lambda a, e, t, c: (0, ok_events("ok"), False))
    assert out["ok"] is False and out["error"] == "codex_dir_refused"


def test_step_refuses_agents_file_in_ancestor(tmp_path, monkeypatch):
    script, _, _, _ = _fake_codex(tmp_path, stdout=ok_events("ok"))
    root, work = _workdir(tmp_path)
    codex_line._write_state(root, "available", checked_at=0.0, next_probe_at=None,
                            reported_reset="")
    (root / "tasks" / "AGENTS.md").write_text("inherited instructions", encoding="utf-8")
    _identity_sandbox(monkeypatch)
    out = codex_line.run_step("hi", workdir=work, data_root=root, environ=_env(script, tmp_path),
                              runner=lambda a, e, t, c: (0, ok_events("ok"), False))
    assert out["ok"] is False and out["error"] == "project_context_refused"


def test_step_refuses_dangling_codex_symlink(tmp_path, monkeypatch):
    root, work = _workdir(tmp_path)
    (work / ".codex").symlink_to(tmp_path / "missing-target")
    _identity_sandbox(monkeypatch)
    out = codex_line.run_step("hi", workdir=work, data_root=root,
                              runner=lambda a, e, t, c: (0, ok_events("ok"), False))
    assert out["ok"] is False and out["error"] == "codex_dir_refused"


def test_step_exhaustion_lands_immediately(tmp_path, monkeypatch):
    root, work = _workdir(tmp_path)
    codex_line._write_state(root, "available", checked_at=0.0, next_probe_at=None, reported_reset="")
    script, _, _, _ = _fake_codex(tmp_path)
    env = _env(script, tmp_path)
    _identity_sandbox(monkeypatch)
    stdout = exhausted_events("usage limit reached, try again at 2099-01-01T00:00:00Z")
    out = codex_line.run_step("do it", workdir=work, data_root=root, environ=env,
                              runner=lambda argv, e, t, c: (0, stdout, False))
    assert out["ok"] is False and out["error"] == "codex_exhausted"
    state = codex_line.read_state(root)
    assert state["state"] == "exhausted"
    assert "2099" in state["reported_reset"]


def test_step_success_marks_available(tmp_path, monkeypatch):
    root, work = _workdir(tmp_path)
    codex_line._write_state(root, "available", checked_at=0.0, next_probe_at=None, reported_reset="")
    script, _, _, _ = _fake_codex(tmp_path)
    env = _env(script, tmp_path, JARVIS_CODEX_MODEL="gpt-6-astra")
    _identity_sandbox(monkeypatch)
    out = codex_line.run_step("do it", workdir=work, data_root=root, environ=env,
                              runner=lambda argv, e, t, c: (0, ok_events("done"), False))
    assert out["ok"] is True and out["model_verified"] is False
    assert out["requested_model_id"] == "gpt-6-astra"
    assert out["model_id"] == ""
    assert out["text"] == "done"
    assert codex_line.read_state(root)["state"] == "available"


def test_step_verifies_model_only_from_event_stream(tmp_path, monkeypatch):
    root, work = _workdir(tmp_path)
    codex_line._write_state(root, "available", checked_at=0.0, next_probe_at=None, reported_reset="")
    script, _, _, _ = _fake_codex(tmp_path)
    env = _env(script, tmp_path, JARVIS_CODEX_MODEL="requested-model")
    _identity_sandbox(monkeypatch)
    stdout = ok_events("done").replace('"type": "turn.completed"',
                                          '"type": "turn.completed", "model": "actual-model"')
    out = codex_line.run_step("do it", workdir=work, data_root=root, environ=env,
                              runner=lambda argv, e, t, c: (0, stdout, False))
    assert out["model_verified"] is True
    assert out["model_id"] == "actual-model"
    assert out["requested_model_id"] == "requested-model"


# --------------------------------------------------------------------------- note_result


def test_note_result_ignores_ordinary_failure(tmp_path):
    root = tmp_path / "data"
    codex_line._write_state(root, "exhausted", checked_at=100.0, next_probe_at=None, reported_reset="")
    codex_line.note_result(root, "boom\n", 1, now=200.0)
    assert codex_line.read_state(root)["state"] == "exhausted"
    codex_line.note_result(root, "", None, now=300.0)
    assert codex_line.read_state(root)["state"] == "exhausted"


def test_note_result_stale_success_cannot_undo_exhausted(tmp_path):
    root = tmp_path / "data"
    codex_line._write_state(root, "exhausted", checked_at=1000.0, next_probe_at=None, reported_reset="")
    codex_line.note_result(root, ok_events("ok"), 0, started_at=900.0, now=1100.0)
    assert codex_line.read_state(root)["state"] == "exhausted"
    codex_line.note_result(root, ok_events("ok"), 0, started_at=1050.0, now=1200.0)
    assert codex_line.read_state(root)["state"] == "available"


def test_note_result_stale_exhaustion_cannot_overwrite_newer_available(tmp_path):
    root = tmp_path / "data"
    codex_line._write_state(root, "available", checked_at=20.0, next_probe_at=None,
                            reported_reset="")

    state = codex_line.note_result(root, exhausted_events(), 1, started_at=10.0, now=30.0)

    assert state["state"] == "available"
    assert codex_line.read_state(root)["state"] == "available"


def test_note_result_unknown_does_not_overwrite_available(tmp_path):
    root = tmp_path / "data"
    codex_line._write_state(root, "available", checked_at=10.0, next_probe_at=None, reported_reset="")
    codex_line.note_result(root, "usage limit? no, just chatter", 0, now=20.0)
    assert codex_line.read_state(root)["state"] == "available"


# --------------------------------------------------------------------------- 部署单元


def test_note_result_lock_failure_preserves_exhaustion_receipt(tmp_path):
    root = tmp_path / "data"
    codex_line._write_state(root, "available", checked_at=1.0, next_probe_at=None,
                            reported_reset="")
    (root / codex_line.LOCK_FILENAME).mkdir()

    result = codex_line.note_result(root, exhausted_events(
        "usage limit reached, try again at 2030-01-01T00:00:00Z"), 1, now=2.0)

    assert result["state"] == "exhausted" and result["pending_receipt"] is True
    assert codex_line.read_state(root)["state"] == "exhausted"
    assert codex_line.read_state(root)["reported_reset"] == "2030-01-01T00:00:00Z"
    assert list(root.glob(f"{codex_line.PENDING_FILENAME}-*"))


@pytest.mark.parametrize("commit", ["task", "probe"])
@pytest.mark.parametrize("clear_fails", [False, True])
def test_equal_time_receipt_cannot_replay_after_commit(tmp_path, monkeypatch, commit, clear_fails):
    root = tmp_path / "data"
    codex_line._write_state(root, "available", checked_at=1.0, next_probe_at=None,
                            reported_reset="")
    lock = root / codex_line.LOCK_FILENAME
    lock.mkdir()
    codex_line.note_result(root, exhausted_events(), 1, now=2.0, environ={})
    lock.rmdir()
    assert codex_line.read_state(root)["state"] == "exhausted"
    receipts = list(root.glob(f"{codex_line.PENDING_FILENAME}-*"))
    assert len(receipts) == 1
    if clear_fails:
        original_unlink = Path.unlink

        def cannot_clear(path, *args, **kwargs):
            if path in receipts:
                raise PermissionError("receipt cleanup unavailable")
            return original_unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", cannot_clear)

    for clock in (2.0, 3.0):
        if commit == "task":
            result = codex_line.note_result(root, ok_events(), 0, now=clock, environ={})
        else:
            result = codex_line._finish_probe(
                root, "available", clock, {}, codex_line.read_state(root),
                skipped=None, reported="")
        assert result["state"] == "available"
        assert codex_line.read_state(root)["state"] == "available", "consumed receipt replayed"
        assert receipts[0].exists() is clear_fails


def test_same_time_new_exhaustion_receipt_is_preserved(tmp_path):
    root = tmp_path / "data"
    codex_line._write_state(root, "available", checked_at=2.0, next_probe_at=None,
                            reported_reset="")
    (root / codex_line.LOCK_FILENAME).mkdir()

    result = codex_line.note_result(root, exhausted_events(), 1, now=2.0, environ={})

    assert result["state"] == "exhausted" and result["pending_receipt"] is True
    assert codex_line.read_state(root)["state"] == "exhausted"
    assert list(root.glob(f"{codex_line.PENDING_FILENAME}-*"))


@pytest.mark.parametrize("commit", ["task", "probe"])
def test_newer_exhaustion_receipt_survives_older_commit(tmp_path, commit):
    root = tmp_path / "data"
    codex_line._write_state(root, "available", checked_at=1.0, next_probe_at=None,
                            reported_reset="")
    lock = root / codex_line.LOCK_FILENAME
    lock.mkdir()
    codex_line.note_result(root, exhausted_events(), 1, now=3.0, environ={})
    lock.rmdir()
    receipts = list(root.glob(f"{codex_line.PENDING_FILENAME}-*"))
    assert len(receipts) == 1

    if commit == "task":
        result = codex_line.note_result(root, ok_events(), 0, now=2.0, environ={})
    else:
        result = codex_line._finish_probe(
            root, "available", 2.0, {}, codex_line.read_state(root), skipped=None, reported="")

    assert result["state"] == "available"
    assert codex_line.read_state(root)["state"] == "exhausted"
    assert receipts[0].is_file()


@pytest.mark.parametrize("commit", ["task", "probe"])
def test_receipt_arriving_during_commit_is_not_consumed(tmp_path, monkeypatch, commit):
    root = tmp_path / "data"
    codex_line._write_state(root, "exhausted", checked_at=1.0, next_probe_at=None,
                            reported_reset="")
    original_write = codex_line._atomic_write

    def write_with_receipt(path, body):
        if path == codex_line.state_path(root):
            codex_line._write_pending_exhaustion(root, 2.0, {}, "2030-01-01T00:00:00Z")
        original_write(path, body)

    monkeypatch.setattr(codex_line, "_atomic_write", write_with_receipt)
    if commit == "task":
        result = codex_line.note_result(root, ok_events(), 0, now=2.0, environ={})
    else:
        result = codex_line._finish_probe(
            root, "available", 2.0, {}, codex_line.read_state(root), skipped=None, reported="")

    assert result["state"] == "available"
    assert codex_line.read_state(root)["state"] == "exhausted"
    assert codex_line.read_state(root)["reported_reset"] == "2030-01-01T00:00:00Z"
    assert list(root.glob(f"{codex_line.PENDING_FILENAME}-*"))


def test_probe_refuses_root(tmp_path, monkeypatch, capsys):
    import importlib.util

    script = HERE.parent / "scripts" / "codex_line_probe.py"
    spec = importlib.util.spec_from_file_location("codex_line_probe_test", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.os, "geteuid", lambda: 0)

    assert module.main(["--data-root", str(tmp_path), "--json"]) == 2
    assert "must run as jarvis" in capsys.readouterr().err


def test_systemd_unit_points_at_real_codex_home():
    unit = (HERE.parent / "deploy/systemd/jarvis-codex-line.service").read_text(encoding="utf-8")
    assert "JARVIS_CODEX_HOME=/var/lib/jarvis-codex" in unit
    assert "/var/lib/jarvis/codex-home" not in unit
    assert "ReadWritePaths=/var/lib/jarvis/loop-data /var/lib/jarvis-codex" in unit
    assert "PrivateDevices=true" in unit
    assert "ProtectHome=true" in unit
    assert "CapabilityBoundingSet=" in unit


# --------------------------------------------------------------------------- CEO / task_workers


def test_ceo_reroutes_unavailable_codex_step(tmp_path):
    import company_runner

    root = tmp_path / "data"  # 没有状态文件 = 不可用
    assert company_runner.codex_line_available(root) is False
    step = {"provider": "openai-codex", "model_id": "gpt-6-astra", "task": "x",
            "allow_write": False, "effort": "high"}
    seen: list = []

    def decide(actor, event, payload):
        seen.append((actor, event, payload))

    out = company_runner.reroute_codex_step(
        step, available=company_runner.codex_line_available(root), decide=decide)
    assert out["provider"] == "" and out["model_id"] == ""
    assert out["task"] == "x" and out["effort"] == "high"
    assert len(seen) == 1
    actor, event, payload = seen[0]
    assert actor == "ceo" and event == company_runner.CODEX_FALLBACK_DECISION
    assert payload["reason"] == "codex_line_unavailable"
    assert payload["planned"] == "openai-codex"
    # 执行前只写 planned：actual 要等真跑完（负控：这里出现 actual 就是提前记账）
    assert "actual" not in payload

    codex_line._write_state(root, "available", checked_at=1.0, next_probe_at=None, reported_reset="")
    assert company_runner.codex_line_available(root) is True
    untouched = company_runner.reroute_codex_step(step, available=True, decide=decide)
    assert untouched is step and len(seen) == 1


def test_ceo_reroute_propagates_ledger_failure():
    import company_runner

    step = {"provider": "openai-codex", "model_id": "gpt-6-astra"}

    def boom(*_args, **_kwargs):
        raise RuntimeError("ledger down")

    with pytest.raises(RuntimeError):
        company_runner.reroute_codex_step(step, available=False, decide=boom)


def test_ceo_actual_line_written_after_run():
    import company_runner

    seen: list = []
    company_runner.note_actual_line(
        lambda actor, event, payload: seen.append((actor, event, payload)),
        planned_model="codex:gpt-6-astra", actual_model="jarvis-77api/deepseek-v4.1-flash",
        actual_model_verified=True)
    assert len(seen) == 1
    _, _, payload = seen[0]
    assert payload["actual"] == "engine-default"
    assert payload["actual_model"] == "jarvis-77api/deepseek-v4.1-flash"
    assert payload["actual_model_verified"] is True
    assert payload["phase"] == "completed"


def test_ceo_actual_line_does_not_claim_unverified_model():
    import company_runner

    seen: list = []
    company_runner.note_actual_line(
        lambda actor, event, payload: seen.append((actor, event, payload)),
        planned_model="codex:gpt-6-astra", actual_model="requested-only-model",
        actual_model_verified=False)
    payload = seen[0][2]
    assert payload["actual_model"] == ""
    assert payload["actual_model_verified"] is False


def test_ceo_ignores_non_codex_steps(tmp_path):
    import company_runner

    seen: list = []
    step = {"provider": "jarvis-77api", "model_id": "deepseek-v4.1-flash"}
    assert company_runner.is_codex_step(step) is False
    assert company_runner.reroute_codex_step(step, available=False,
                                             decide=lambda *a: seen.append(a)) is step
    assert seen == []


def test_task_worker_refuses_unavailable_line(tmp_path, monkeypatch):
    import task_workers

    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path / "data"))
    with pytest.raises(Exception) as exc:
        task_workers.run_codex_step(None, "p", tmp_path, {"provider": "openai-codex"}, timeout=60)
    assert "codex_line_unavailable" in str(exc.value)


def test_task_worker_runs_when_available(tmp_path, monkeypatch):
    import task_workers

    root, work = _workdir(tmp_path)
    codex_line._write_state(root, "available", checked_at=0.0, next_probe_at=None, reported_reset="")
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(root))
    monkeypatch.setattr(codex_line, "sandbox_argv", lambda argv, **kwargs: list(argv))
    script, _, _, _ = _fake_codex(tmp_path)
    script.chmod(0o755)
    monkeypatch.setenv("JARVIS_CODEX_BIN", str(script))
    out = task_workers.run_codex_step(
        None, "p", work,
        {"provider": "openai-codex", "model_id": "codex:gpt-6-astra"},
        timeout=60, runner=lambda a, e, t, c: (0, ok_events("done"), False))
    assert out["text"] == "done"
    assert out["requested_model_id"] == "gpt-6-astra"
    assert out["model_id"] == ""
    assert out["model_verified"] is False
