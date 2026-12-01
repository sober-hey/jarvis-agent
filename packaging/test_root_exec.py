"""root.exec K0 handler and root-broker safety-gate tests.

Everything runs against temporary directories.  Backups, Baidu uploads and root
command execution are injected fakes: no test talks to Baidu or runs a root
command.  The broker is a deployed script without ``.py``, so it is loaded by
path.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Any

import pytest

# 本文件在 packaging/ 下，但测的是内核包 src/jarvis/k0；G1-c 用 PYTHONPATH=packaging:src:.，
# 此时 `jarvis` 会解析到 packaging/jarvis.py（产品 CLI）→ `jarvis.k0` 不存在。
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jarvis.k0.tasks.handlers import root_exec  # noqa: E402 - after sys.path bootstrap
from jarvis.k0.tasks.kinds import KINDS  # noqa: E402 - after sys.path bootstrap
from jarvis.k0.tasks.runner import TaskRunner  # noqa: E402 - after sys.path bootstrap

ROOT = Path(__file__).resolve().parent.parent
BROKER_PATH = ROOT / "scripts" / "jarvis-root-broker"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def load_broker():
    loader = SourceFileLoader("jarvis_root_broker_under_test", str(BROKER_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module  # dataclasses needs the module registered
    loader.exec_module(module)
    return module


BROKER = load_broker()
def _current_user() -> str:
    """当前用户名；容器/沙箱里 uid 可能没有 passwd 条目（本机 uid 501 就是）。

    原来是收集期裸调 ``pwd.getpwuid``，一旦 KeyError 整个文件 9 条用例全部
    **在收集阶段** ERROR，看起来像"9 个失败"，其实是环境差异。
    """
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        import getpass

        try:
            return getpass.getuser()
        except Exception:  # noqa: BLE001 - 最后兜底，不能让收集失败
            return os.environ.get("USER") or os.environ.get("LOGNAME") or "unknown"


CURRENT_USER = _current_user()


def request(
    kind: str, params: dict[str, object], suffix: str = "a", **extra: object
) -> dict[str, object]:
    payload: dict[str, object] = {
        "job_id": "k0root-" + suffix * 20,
        "kind": kind,
        "params": params,
    }
    payload.update(extra)
    return payload


def enable(monkeypatch: pytest.MonkeyPatch, root: Path, *kinds: str) -> Path:
    live = root / "LIVE"
    live.write_text("\n".join(kinds) + "\n", encoding="utf-8")
    protected = root / "protected.txt"
    protected.write_text("# temporary test list\n", encoding="utf-8")
    monkeypatch.setenv("JARVIS_K0_LIVE_FILE", str(live))
    monkeypatch.setenv("JARVIS_K0_PROTECTED_ROOTS_FILE", str(protected))
    return protected


def fake_root_broker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: Any,
) -> tuple[Path, Path]:
    """A thread that answers every root.exec request exactly once."""

    queue, results = tmp_path / "root-queue", tmp_path / "root-results"
    queue.mkdir()
    results.mkdir()
    monkeypatch.setenv("JARVIS_ROOT_EXEC_QUEUE", str(queue))
    monkeypatch.setenv("JARVIS_ROOT_EXEC_RESULTS", str(results))

    def serve() -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            for path in queue.glob("*.json"):
                body = json.loads(path.read_text(encoding="utf-8"))
                path.unlink()
                payload = answer(body)
                payload.setdefault("schema", root_exec.RESULT_SCHEMA)
                payload.setdefault("id", body["id"])
                (results / path.name).write_text(json.dumps(payload), encoding="utf-8")
                return
            time.sleep(0.05)

    threading.Thread(target=serve, daemon=True).start()
    return queue, results


# ---------------------------------------------------------------------------
# handler: contract and validation
# ---------------------------------------------------------------------------
def test_kind_is_registered_but_stays_shadow() -> None:
    spec = KINDS["root.exec"]
    assert spec.name == "root.exec"
    assert spec.release == "shadow"
    assert spec.max_timeout_s > spec.default_timeout_s
    from jarvis.k0.tasks.handlers import module_for

    assert module_for("root.exec") is root_exec


def test_validate_accepts_minimal_and_full_params() -> None:
    root_exec.validate({"argv": ["/usr/bin/id"], "reason": "look"}, max_output_bytes=1024)
    root_exec.validate(
        {
            "argv": ["systemctl", "restart", "nginx"],
            "reason": "reload after config",
            "timeout_s": 30,
            "handoff": "我改了 nginx 配置；失败就从备份恢复。",
        },
        max_output_bytes=1024,
    )


@pytest.mark.parametrize(
    "params",
    [
        {"reason": "missing argv"},
        {"argv": [], "reason": "empty"},
        {"argv": "systemctl restart nginx", "reason": "string is not a list"},
        {"argv": ["ok", 3], "reason": "non-string item"},
        {"argv": ["ok", ""], "reason": "empty item"},
        {"argv": ["ok"], "reason": ""},
        {"argv": ["ok"], "reason": 42},
        {"argv": ["ok"], "reason": "fine", "timeout_s": 0},
        {"argv": ["ok"], "reason": "fine", "timeout_s": 99999},
        {"argv": ["ok"], "reason": "fine", "timeout_s": True},
        {"argv": ["ok"], "reason": "fine", "handoff": 5},
        {"argv": ["ok"], "reason": "fine", "sudo": True},
    ],
)
def test_validate_refuses_bad_params(params: dict[str, object]) -> None:
    from jarvis.k0.tasks.errors import TaskRejected

    with pytest.raises(TaskRejected):
        root_exec.validate(params, max_output_bytes=1024)


def test_not_live_without_queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jarvis.k0.tasks.live import is_live

    monkeypatch.setenv("JARVIS_ROOT_EXEC_QUEUE", str(tmp_path / "missing-queue"))
    enable(monkeypatch, tmp_path, "root.exec")
    assert not is_live(tmp_path, "root.exec")


def test_live_receipt_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []

    def answer(body: dict[str, Any]) -> dict[str, Any]:
        seen.append(body)
        return {
            "ok": True,
            "executed": True,
            "rc": 0,
            "stdout": "nginx is active\n",
            "stderr": "",
            "duration_s": 0.2,
            "risk": {"level": "high", "profile": "config", "hits": []},
            "backup": {"ok": True, "name": "jarvis-test"},
            "handoff": {"ok": True, "remote": "/apps/x/HANDOFF.md"},
        }

    fake_root_broker(tmp_path, monkeypatch, answer)
    enable(monkeypatch, tmp_path, "root.exec")
    runner = TaskRunner(tmp_path)
    queued = runner.submit(
        request(
            "root.exec",
            {
                "argv": ["systemctl", "restart", "nginx"],
                "reason": "restart after config change",
                "timeout_s": 20,
                "handoff": "见备份",
            },
            "b",
            timeout_s=30,
        ),
    )
    assert queued["release"] == KINDS["root.exec"].release
    runner.run(queued["job_id"])
    assert runner.wait_redteam(10)
    done = runner.status(queued["job_id"])
    assert done is not None
    assert done["state"] == "SUCCEEDED", done
    assert done["result"]["rc"] == 0
    assert done["result"]["stdout"] == "nginx is active\n"
    assert done["result"]["backup"]["name"] == "jarvis-test"
    assert seen and seen[0]["job_id"] == queued["job_id"]
    assert seen[0]["argv"] == ["systemctl", "restart", "nginx"]
    assert seen[0]["timeout_s"] == 20.0
    assert seen[0]["handoff"] == "见备份"


def test_refused_request_is_reported_as_not_executed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_root_broker(
        tmp_path,
        monkeypatch,
        lambda body: {"ok": False, "executed": False, "error": "backup_failed:upload_exit_1"},
    )
    enable(monkeypatch, tmp_path, "root.exec")
    runner = TaskRunner(tmp_path)
    queued = runner.submit(
        request("root.exec", {"argv": ["systemctl", "daemon-reload"], "reason": "x"}, "c")
    )
    done = runner.run(queued["job_id"])
    assert done["state"] == "FAILED"
    assert done["error_code"] == "root_exec_refused"
    assert done["result"]["executed"] is False
    assert done["result"]["error"].startswith("backup_failed")


def test_nonzero_exit_keeps_rc_and_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_root_broker(
        tmp_path,
        monkeypatch,
        lambda body: {
            "ok": False,
            "executed": True,
            "rc": 3,
            "stdout": "boom\n",
            "stderr": "bad\n",
            "duration_s": 0.1,
            "error": "exit_3",
        },
    )
    enable(monkeypatch, tmp_path, "root.exec")
    runner = TaskRunner(tmp_path)
    queued = runner.submit(request("root.exec", {"argv": ["/bin/false"], "reason": "x"}, "d"))
    done = runner.run(queued["job_id"])
    assert done["state"] == "FAILED"
    assert done["error_code"] == "root_exec_failed"
    assert done["result"]["rc"] == 3
    assert done["result"]["stdout"] == "boom\n"
    assert done["result"]["stderr"] == "bad\n"


def test_large_output_is_truncated_below_job_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_root_broker(
        tmp_path,
        monkeypatch,
        lambda body: {
            "ok": True,
            "executed": True,
            "rc": 0,
            "stdout": "x" * 100_000,
            "stderr": "y" * 50_000,
        },
    )
    enable(monkeypatch, tmp_path, "root.exec")
    runner = TaskRunner(tmp_path)
    queued = runner.submit(
        request(
            "root.exec",
            {"argv": ["/bin/true"], "reason": "x"},
            "e",
            max_output_bytes=4096,
            timeout_s=30,
        )
    )
    runner.run(queued["job_id"])
    assert runner.wait_redteam(10)
    done = runner.status(queued["job_id"])
    assert done is not None
    assert done["state"] == "SUCCEEDED", done
    assert done["result"]["stdout_truncated"] is True
    assert done["result"]["stderr_truncated"] is True
    assert len(done["result"]["stdout"]) <= 4096
    assert done["output_bytes"] <= 4096


def test_live_guard_allows_system_paths_for_root_exec_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_root_broker(
        tmp_path,
        monkeypatch,
        lambda body: {"ok": True, "executed": True, "rc": 0, "stdout": "", "stderr": ""},
    )
    enable(monkeypatch, tmp_path, "root.exec", "sandbox.exec")
    runner = TaskRunner(tmp_path)
    allowed = runner.submit(
        request(
            "root.exec",
            {"argv": ["/bin/cp", "/tmp/x", "/opt/jarvis/maintenance.flag"], "reason": "deploy"},
            "f",
            timeout_s=30,
        ),
    )
    runner.run(allowed["job_id"])
    assert runner.wait_redteam(10)
    done = runner.status(allowed["job_id"])
    assert done is not None
    assert done["state"] == "SUCCEEDED"
    denied = runner.submit(
        request(
            "sandbox.exec",
            {"argv": ["/bin/cat", "/opt/jarvis/source.py"]},
            "g",
            timeout_s=30,
        )
    )
    assert runner.run(denied["job_id"])["error_code"] == "selfdev_tree_forbidden"


# ---------------------------------------------------------------------------
# broker: risk table
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("argv", "rule"),
    [
        (["cp", "/tmp/x", "/opt/jarvis/y"], "path:/opt/jarvis"),
        (["cat", "/etc/systemd/system/jarvis.service"], "path:/etc/systemd"),
        (["tee", "/etc/jarvis/config.json"], "path:/etc/jarvis"),
        (["cp", "/tmp/x", "/etc/nginx/conf.d/x.conf"], "path:/etc/nginx"),
        (["cp", "/tmp/x", "/usr/local/libexec/tool"], "path:/usr/local/libexec"),
        (["sqlite3", "/var/lib/jarvis/loop-data/mind.db", ".tables"], "path:/var/lib/jarvis"),
        (["cp", "/tmp/x", "/boot/grub2/grub.cfg"], "path:/boot"),
        (["grubby", "--update-kernel=ALL"], "boot-command"),
        (["reboot"], "boot-command"),
        (["kexec", "-e"], "boot-command"),
        (["dnf", "upgrade", "-y"], "package"),
        (["rpm", "-Uvh", "pkg.rpm"], "package"),
        (["pip", "install", "requests"], "package-pip"),
        (["npm", "install", "-g", "x"], "package"),
        (["systemd-run", "--unit=x", "/bin/true"], "opaque-interpreter"),
        (["docker", "run", "--privileged", "x"], "opaque-interpreter"),
        (["systemctl", "restart", "nginx"], "systemctl-mutating"),
        (["systemctl", "stop", "jarvis-daemon"], "systemctl-mutating"),
        (["systemctl", "daemon-reload"], "systemctl-mutating"),
        (["systemctl", "reboot"], "systemctl-boot"),
        (["useradd", "someone"], "privilege-command"),
        (["chmod", "-R", "755", "/tmp/x"], "permission-recursive"),
        (["chown", "-hR", "root:root", "/tmp/x"], "permission-recursive"),
        (["visudo"], "privilege-command"),
        (["firewall-cmd", "--reload"], "firewall"),
        (["iptables", "-F"], "firewall"),
        (["bash", "-c", "echo hi"], "opaque-interpreter"),
        (["python3", "-c", "print(1)"], "opaque-interpreter"),
        (["find", "/tmp", "-delete"], "opaque-find-exec"),
        (["rm", "-rf", "/etc"], "destructive-top-level"),
        (["rm", "-rf", "/var/log/jarvis"], "destructive-rm"),
        (["mv", "/var/log/syslog", "/tmp/"], "destructive-mv"),
        (["mv", "/etc", "/tmp/etc"], "destructive-top-level"),
        (["cp", "/tmp/hosts", "/etc/hosts"], "etc-write"),
        (["cp", "--target-directory=/etc", "/tmp/hosts"], "etc-write"),
        (["/tmp/evil"], "untrusted-argv0"),
        (["mount", "/dev/sdb1", "/mnt"], "kernel-command"),
        (["sysctl", "-w", "vm.swappiness=10"], "kernel-command"),
        (["cp", "/tmp/x", "/etc/passwd"], "path:/etc/passwd"),
        (["cat", "/etc/ssh/sshd_config"], "path:/etc/ssh"),
    ],
)
def test_risk_table_flags_system_changes(argv: list[str], rule: str) -> None:
    risk = BROKER.classify(argv)
    assert risk.level == "high"
    assert rule in {hit.rule for hit in risk.hits}, risk.hits


@pytest.mark.parametrize(
    "argv",
    [
        ["uptime"],
        ["id"],
        ["/usr/bin/id"],
        ["systemctl", "status", "nginx"],
        ["systemctl", "show", "jarvis-daemon", "-p", "MainPID"],
        ["journalctl", "-u", "jarvis-daemon", "-n", "50"],
        ["df", "-h"],
        ["ls", "-l", "/opt"],
        ["cat", "/etc/hosts"],
        ["sqlite3", "/var/lib/jarvis/loop-data/mind.db", "select", "1"],
    ],
)
def test_risk_table_does_not_flag_read_only_commands(argv: list[str]) -> None:
    # 读 /var/lib/jarvis 是“涉及数据”，按路径规则会命中；其余必须保持低风险。
    risk = BROKER.classify(argv)
    if argv[:2] == ["sqlite3", "/var/lib/jarvis/loop-data/mind.db"]:
        assert risk.level == "high"
    else:
        assert risk.level == "low", (argv, risk.hits)


def test_risk_profile_full_for_code_and_data() -> None:
    assert BROKER.classify(["/bin/cp", "/tmp/x", "/opt/jarvis/y"]).profile == "full"
    assert BROKER.classify(["sqlite3", "/var/lib/jarvis/a.db", ".tables"]).profile == "full"
    assert BROKER.classify(["bash", "-c", "true"]).profile == "full"
    assert BROKER.classify(["systemctl", "restart", "nginx"]).profile == "config"
    assert BROKER.classify(["useradd", "x"]).profile == "config"


# ---------------------------------------------------------------------------
# broker: 只读白名单（红队第 1 轮 high-1：黑名单可被解释器绕过）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "argv",
    [
        # 解释器：awk system() / sed 的 e 命令 / vim -c / less 的 ! / git -c pager
        ["awk", "BEGIN {system(\"rm -rf /opt/jarvis\")}"],
        ["awk", "1"],
        ["gawk", "BEGIN{system(\"id\")}"],
        ["sed", "-i", "s/a/b/", "/tmp/x"],
        ["sed", "/x/e", "id"],
        ["vim", "-c", "!id", "/tmp/x"],
        ["less", "/etc/hosts"],
        ["git", "-c", "core.pager=id", "log"],
        # 别人家的 --to-command
        ["tar", "--to-command=sh", "-cf", "/tmp/x.tar", "/tmp"],
        ["tar", "--checkpoint=1", "--checkpoint-action=exec=sh", "-cf", "/tmp/x.tar", "/tmp"],
        # 任意写/任意执行（用不可能存在的固定名，避免机器上恰好有同名符号链接）
        ["tee", "/tmp/jarvis-rg-tee"],
        ["install", "-m", "4755", "/tmp/jarvis-rg-src", "/tmp/jarvis-rg-dst"],
        ["cp", "/tmp/jarvis-rg-a", "/tmp/jarvis-rg-b"],
        ["mv", "/tmp/jarvis-rg-a", "/tmp/jarvis-rg-b"],
        ["rm", "-rf", "/tmp/jarvis-rg-work/old"],
        ["mkdir", "/tmp/jarvis-rg-newdir"],
        ["truncate", "-s", "0", "/tmp/jarvis-rg-trunc"],
        ["chmod", "755", "/tmp/jarvis-rg-chmod"],
        ["sort", "-o", "/tmp/jarvis-rg-sorted", "/etc/hosts"],
        ["uniq", "/etc/hosts", "/tmp/jarvis-rg-uniq"],
        ["curl", "-o", "/tmp/jarvis-rg-curl", "http://127.0.0.1/"],
        ["ssh", "-o", "ProxyCommand=id", "host"],
        ["make", "-C", "/tmp"],
        ["xargs", "rm"],
    ],
)
def test_unanchored_tools_never_reach_low(argv: list[str]) -> None:
    risk = BROKER.classify(argv)
    assert risk.level == "high", (argv, risk.hits)
    assert risk.hits


@pytest.mark.parametrize(
    "argv",
    [
        # 文件/文本
        ["cat", "/etc/hosts"],
        ["head", "-n", "5", "/var/log/messages"],
        ["tail", "-n", "20", "/var/log/messages"],
        ["ls", "-l", "/opt"],
        ["stat", "/etc/hosts"],
        ["grep", "-i", "x", "/etc/hosts"],
        ["wc", "-l", "/etc/hosts"],
        ["file", "/bin/ls"],
        ["find", "/tmp", "-name", "*.log"],
        # 系统状态
        ["ps", "-eo", "pid,comm"],
        ["free", "-m"],
        ["uptime"],
        ["uname", "-r"],
        ["id"],
        ["/usr/bin/id"],
        ["whoami"],
        ["df", "-h"],
        ["du", "-sh", "/var/log"],
        ["ss", "-lntp"],
        ["ip", "addr", "show"],
        ["ip", "-br", "a"],
        ["getenforce"],
        ["sestatus"],
        ["date", "+%s"],
        ["date", "-d", "@0", "+%F"],
        ["hostname", "-f"],
        # 有守卫的只读用法
        ["systemctl", "status", "nginx"],
        ["systemctl", "is-active", "jarvis-daemon"],
        ["systemctl", "list-units", "--type=service"],
        ["systemctl", "show", "jarvis-daemon", "-p", "MainPID"],
        ["journalctl", "-u", "jarvis-daemon", "-n", "50"],
        ["journalctl", "-n", "1", "--no-hostname"],
        ["rpm", "-q", "kernel"],
        ["rpm", "-qa"],
        ["dnf", "list", "installed"],
        ["dnf", "info", "kernel"],
        ["yum", "check-update"],
        ["firewall-cmd", "--state"],
        ["firewall-cmd", "--list-all"],
    ],
)
def test_allowlisted_read_only_commands_stay_low(argv: list[str]) -> None:
    risk = BROKER.classify(argv)
    assert risk.level == "low", (argv, risk.hits)
    assert risk.profile == "none"


@pytest.mark.parametrize(
    "argv",
    [
        # 白名单命令的写/逃逸参数
        ["journalctl", "--vacuum-time=1s"],
        ["journalctl", "--rotate"],
        ["journalctl", "--flush"],
        ["systemctl", "--root=/mnt/x", "status"],
        ["systemctl", "-H", "root@elsewhere", "status"],
        ["systemctl", "--machine=m1", "status"],
        ["rpm", "-e", "kernel"],
        ["rpm", "-i", "x.rpm"],
        ["dnf", "install", "x"],
        ["ip", "link", "set", "dev", "eth0", "down"],
        ["ip", "addr", "add", "10.0.0.1/32", "dev", "eth0"],
        ["date", "-s", "2020-01-01"],
        ["date", "--set=2020-01-01"],
        ["hostname", "evil"],
        ["hostname", "-F", "/tmp/h"],
        ["firewall-cmd", "--reload"],
        ["firewall-cmd", "--add-port=8080/tcp"],
        ["find", "/tmp", "-fprintf", "/tmp/out", "%p"],
        ["find", "/tmp", "-exec", "rm", "{}", ";"],
        # file -C 会写 <magic>.mgc；ss -K 杀连接；包工具能把写入目标搬走
        ["file", "-C", "-m", "/tmp/jarvis-rg-magic"],
        ["ss", "-K", "dst", "10.0.0.1"],
        ["dnf", "--installroot=/tmp/jarvis-rg-root", "list"],
        ["rpm", "--root=/tmp/jarvis-rg-root", "-qa"],
        ["systemctl", "help", "nginx"],
    ],
)
def test_allowlisted_commands_with_writing_arguments_are_high(argv: list[str]) -> None:
    risk = BROKER.classify(argv)
    assert risk.level == "high", (argv, risk.hits)


# ---------------------------------------------------------------------------
# broker: 参数正向白名单（红队第 3 轮 high-1/2/3）
# ---------------------------------------------------------------------------
def test_short_option_groups_are_expanded_like_getopt() -> None:
    assert BROKER.split_short_options("-abc") == ["-a", "-b", "-c"]
    assert BROKER.split_short_options("-l") == ["-l"]
    assert BROKER.split_short_options("--long") == ["--long"]
    assert BROKER.split_short_options("-") == ["-"]
    assert BROKER.split_short_options("/etc/hosts") == ["/etc/hosts"]


def test_long_option_key_and_value_are_split() -> None:
    assert BROKER.split_long_option("--type=service") == ("--type", "service")
    assert BROKER.split_long_option("--type") == ("--type", None)


def test_registry_is_an_explicit_option_table() -> None:
    """白名单就是登记表：每条登记都必须写出它允许的选项形状。"""

    assert BROKER.READ_ONLY_COMMANDS == frozenset(BROKER.READ_ONLY_SPECS)
    for name, spec in BROKER.READ_ONLY_SPECS.items():
        assert not (spec.flags & spec.values), name
        for option in (*spec.flags, *spec.values):
            assert option.startswith("-"), (name, option)
        if name not in {"whoami", "lsmod", "getenforce"}:
            assert spec.flags or spec.values or spec.whole_arg_re is not None, name


# ---------------------------------------------------------------------------
# broker: 选项级审计（红队第 4 轮 critical / medium）
# ---------------------------------------------------------------------------
def test_dangerous_fragment_list_is_the_agreed_one() -> None:
    """危险词表被钉死：把它改小等于悄悄放走 --pre 这类选项。"""

    assert set(BROKER.DANGEROUS_OPTION_FRAGMENTS) == {
        "pre",
        "pager",
        "exec",
        "command",
        "output",
        "save",
        "log",
        "cursor",
        "config",
        "editor",
        "shell",
        "script",
        "hook",
        "plugin",
        "load",
    }


def test_registry_has_no_dangerous_option_names() -> None:
    """任何登记选项的名字命中危险词表即失败（红队第 4 轮 critical）。

    `rg --pre='id'` 能借一条 low 风险请求拿到 root 执行权，说明“登记了但没看懂”的
    选项就是后门。这条网对 flags/values 里的每个选项名（短名长名都算）生效，
    专门拦住以后往登记表里顺手加选项的编辑。
    """

    offenders = [
        (name, option, fragment)
        for name, spec in BROKER.READ_ONLY_SPECS.items()
        for option in sorted(spec.flags | spec.values)
        for fragment in BROKER.DANGEROUS_OPTION_FRAGMENTS
        if fragment in option
    ]
    assert offenders == [], offenders


def _documented_option_table() -> dict[str, set[str]]:
    """解析 docs/k0/root_exec.md §5.3 的逐命令审计表。"""

    text = (ROOT / "docs" / "k0" / "root_exec.md").read_text(encoding="utf-8")
    start = text.index("<!-- ROOT_EXEC_OPTION_TABLE_START -->")
    end = text.index("<!-- ROOT_EXEC_OPTION_TABLE_END -->")
    table: dict[str, set[str]] = {}
    for line in text[start:end].splitlines():
        if not line.startswith("| `"):
            continue
        cells = line.split("|")
        name = cells[1].strip().strip("`")
        assert name not in table, name
        table[name] = set(re.findall(r"`(-[^`]*)`", cells[2]))
    return table


def test_documented_audit_table_matches_the_registry() -> None:
    """文档里的选项审计表必须与代码完全一致（防漂移）。

    逐命令表是这次“每个命令的每个选项为什么安全”的结论，代码改了表没改就应该红。
    """

    documented = _documented_option_table()
    assert set(documented) == set(BROKER.READ_ONLY_SPECS)
    drift: dict[str, dict[str, list[str]]] = {}
    for name, spec in BROKER.READ_ONLY_SPECS.items():
        want = set(spec.flags) | set(spec.values)
        if documented[name] != want:
            drift[name] = {
                "missing_in_docs": sorted(want - documented[name]),
                "extra_in_docs": sorted(documented[name] - want),
            }
    assert drift == {}, drift


@pytest.mark.parametrize(
    "argv",
    [
        # critical：--pre 以当前权限执行任意外部程序（等号形式与两 token 形式都要堵）
        ["rg", "--pre=id", "/tmp/jarvis-rg-notes"],
        ["rg", "--pre", "id", "/tmp/jarvis-rg-notes"],
        ["rg", "--pre-glob", "*.txt", "/tmp/jarvis-rg-notes"],
        ["rg", "--pre-glob=*.txt", "/tmp/jarvis-rg-notes"],
        # fork 外部解压程序 / 直接读设备
        ["file", "-z", "/tmp/jarvis-rg.gz"],
        ["file", "--uncompress", "/tmp/jarvis-rg.gz"],
        ["file", "-s", "/dev/jarvis-rg-dev"],
        # 写缓存文件
        ["blkid", "-c", "/tmp/jarvis-rg-cache"],
        ["blkid", "--cache-file=/tmp/jarvis-rg-cache"],
        # 阻塞型：事件模式 / 无限重复
        ["ss", "-E"],
        ["ss", "--events"],
        ["lsof", "-r", "/tmp/jarvis-rg-lsof"],
    ],
)
def test_executing_or_blocking_options_are_high(argv: list[str]) -> None:
    """这些选项能从“只读”变成“执行/写入/阻塞”，必须被正向表拒掉。"""

    risk = BROKER.classify(argv)
    assert risk.level == "high", (argv, risk.hits)
    assert "unregistered-option" in {hit.rule for hit in risk.hits}, risk.hits


@pytest.mark.parametrize(
    "argv",
    [["vmstat", "1"], ["iostat", "1"], ["mpstat", "1"], ["pidstat", "1"]],
)
def test_periodic_sampling_without_count_is_high(argv: list[str]) -> None:
    """`vmstat 1` 永不退出：只允许一次性采样，位置参数一律拒绝。"""

    risk = BROKER.classify(argv)
    assert risk.level == "high", (argv, risk.hits)


def test_one_shot_sampling_stays_low() -> None:
    for argv in (["vmstat"], ["iostat", "-x"], ["mpstat", "-P", "ALL"], ["pidstat", "-u"]):
        assert BROKER.classify(argv).level == "low", argv


@pytest.mark.parametrize(
    ("argv", "rule"),
    [
        # high-1：--cursor-file 能在 low 风险路径写任意文件，绕过备份闸门
        (["journalctl", "--cursor-file=/tmp/jarvis-rg-cursor"], "unregistered-option"),
        (["journalctl", "--cursor-file", "/tmp/jarvis-rg-cursor"], "unregistered-option"),
        (["journalctl", "--root=/tmp/jarvis-rg-root", "-n", "1"], "unregistered-option"),
        (["journalctl", "--setup-keys"], "unregistered-option"),
        # high-2：getopt 拼接形式（-F/tmp/name 会被拆成 -F 带值）
        (["hostname", "-F/tmp/jarvis-rg-name"], "unregistered-option"),
        (["hostname", "-F", "/tmp/jarvis-rg-name"], "unregistered-option"),
        (["hostname", "--file=/tmp/jarvis-rg-name"], "unregistered-option"),
        (["hostname", "-b"], "unregistered-option"),
        (["hostname", "-fq"], "unregistered-option"),
        # high-3：会刷写 root 缓存/跑插件的包管理器参数
        (["dnf", "list", "--refresh"], "unregistered-option"),
        (["dnf", "list", "--refresh", "--installed"], "unregistered-option"),
        (["yum", "info", "kernel", "--refresh"], "unregistered-option"),
        (["dnf", "list", "--setopt=cachedir=/tmp/jarvis-rg-dnf"], "unregistered-option"),
        (["dnf", "list", "--cacheonly=1"], "unregistered-option"),
        # 未登记的选项一律 high（不猜它的副作用）
        (["ls", "--color=always", "/opt"], "unregistered-option"),
        (["cat", "--output=/tmp/jarvis-rg-out", "/etc/hosts"], "unregistered-option"),
        # 红队第 4 轮：输出格式选项也收窄了（长名命中危险词表）
        (["journalctl", "-o", "json", "-n", "1"], "unregistered-option"),
        (["journalctl", "--output=json", "-n", "1"], "unregistered-option"),
        (["ta1", "--anything"], "not-allowlisted"),
    ],
)
def test_unregistered_options_are_high(argv: list[str], rule: str) -> None:
    # 命令本身可能已经命中别的规则（如 dnf→package），所以“为什么是 high”只从闸门本身断言
    risk = BROKER.classify(argv)
    assert risk.level == "high", (argv, risk.hits)
    assert rule == BROKER.guard_read_only(argv[0], argv[1:])[0], argv


@pytest.mark.parametrize(
    ("base", "args"),
    [
        ("journalctl", ["--cursor-file=/tmp/jarvis-rg-cursor"]),
        ("journalctl", ["--vacuum-size=1K"]),
        ("hostname", ["-F/tmp/jarvis-rg-name"]),
        ("hostname", ["--file=/tmp/jarvis-rg-name"]),
        ("dnf", ["list", "--refresh"]),
        ("yum", ["info", "kernel", "--refresh"]),
        ("ls", ["--color=always", "/opt"]),
        ("cat", ["--output=/tmp/x", "/etc/hosts"]),
    ],
)
def test_guard_read_only_names_the_rejected_option(base: str, args: list[str]) -> None:
    verdict = BROKER.guard_read_only(base, args)
    assert verdict is not None
    assert verdict[0] == "unregistered-option"
    assert "--" in verdict[1] or "-" in verdict[1]


def test_value_options_accept_group_tail_and_next_token() -> None:
    # `-n50` 的 50 是 -n 的值；`-eo pid,comm` 的 pid,comm 是 -o 的值
    assert BROKER.classify(["head", "-n50", "/var/log/messages"]).level == "low"
    assert BROKER.classify(["ps", "-eo", "pid,comm"]).level == "low"
    assert BROKER.classify(["ls", "-lw", "80", "/opt"]).level == "low"


def test_value_option_without_value_is_high() -> None:
    assert BROKER.classify(["head", "-n"]).level == "high"
    assert BROKER.classify(["journalctl", "-u"]).level == "high"


def test_value_option_rejects_hyphen_prefixed_value() -> None:
    """值不能以 - 开头：否则等于把另一个选项塞进了取值位置。"""

    assert BROKER.classify(["journalctl", "--since", "-1h"]).level == "high"


def test_path_only_positionals_reject_bare_names() -> None:
    assert BROKER.classify(["cat", "./notes.txt"]).level == "low"
    assert BROKER.classify(["cat", "/tmp/jarvis-rg-notes"]).level == "low"
    assert BROKER.classify(["cat", "notes.txt"]).level == "high"


def test_commands_without_positionals_reject_them() -> None:
    assert BROKER.classify(["hostname", "jarvis-rg-evil"]).level == "high"
    assert BROKER.classify(["journalctl", "jarvis-rg-garbage"]).level == "high"
    assert BROKER.classify(["uptime", "x"]).level == "high"


def test_allowlisted_read_only_forms_survive_the_positive_table() -> None:
    """收窄白名单不等于把常用只读用法全打掉。"""

    for argv in (
        ["rpm", "-qa"],
        ["rpm", "-q", "kernel"],
        ["find", "/tmp", "-maxdepth", "2", "-name", "*.log", "-print"],
        ["ls", "-la", "/opt"],
        ["grep", "-rn", "jarvis", "/var/log"],
        ["systemctl", "--version"],
        ["ip", "-br", "a"],
        ["du", "-sh", "/var/log"],
    ):
        assert BROKER.classify(argv).level == "low", argv


def test_symlink_argument_is_resolved_before_classification(tmp_path: Path) -> None:
    link = tmp_path / "shadow-link"
    link.symlink_to("/etc/shadow")
    risk = BROKER.classify(["cat", str(link)])
    assert risk.level == "high", risk.hits
    assert "symlink-path:/etc/shadow" in {hit.rule for hit in risk.hits}


def test_symlinked_directory_component_is_resolved(tmp_path: Path) -> None:
    linked = tmp_path / "etcdir"
    linked.symlink_to("/etc")
    risk = BROKER.classify(["ls", "-l", str(linked / "passwd")])
    assert risk.level == "high", risk.hits
    assert any(hit.rule.startswith("symlink-path:") for hit in risk.hits)


def test_symlink_into_code_tree_is_resolved(tmp_path: Path) -> None:
    link = tmp_path / "jarvis"
    link.symlink_to("/opt/jarvis")
    assert BROKER.classify(["ls", "-l", str(link)]).level == "high"


def test_symlink_to_missing_protected_path_is_still_resolved(tmp_path: Path) -> None:
    link = tmp_path / "ghost"
    link.symlink_to("/etc/sudoers.d/does-not-exist")
    risk = BROKER.classify(["cat", str(link)])
    assert risk.level == "high", risk.hits


def test_plain_temp_paths_stay_low(tmp_path: Path) -> None:
    note = tmp_path / "notes.txt"
    note.write_text("x", encoding="utf-8")
    assert BROKER.classify(["ls", "-l", str(tmp_path)]).level == "low"
    assert BROKER.classify(["cat", str(note)]).level == "low"


def test_symlinked_write_target_is_flagged(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_text("x", encoding="utf-8")
    link = tmp_path / "link"
    link.symlink_to(target)
    risk = BROKER.classify(["cp", "/etc/hosts", str(link)])
    assert risk.level == "high"
    assert "symlink-write-target" in {hit.rule for hit in risk.hits}


# ---------------------------------------------------------------------------
# broker: argv[0] 路径穿越（红队第 5 轮 critical）
# ---------------------------------------------------------------------------
def _fake_executable(directory: Path, name: str = "id") -> Path:
    path = directory / name
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def test_traversal_argv0_borrowing_allowlisted_basename_is_high(tmp_path: Path) -> None:
    """`/usr/bin/../tmp/id` 以前靠 basename=id 拿 low；现在必须是 high。"""

    _fake_executable(tmp_path)
    argv = [f"/usr/bin/../..{tmp_path}/id"]
    risk = BROKER.classify(argv)
    assert risk.level == "high", risk.hits
    assert "untrusted-argv0" in {hit.rule for hit in risk.hits}


def test_traversal_argv0_is_refused_without_backup_or_exec(tmp_path: Path) -> None:
    _fake_executable(tmp_path)
    settings = broker_settings(tmp_path)
    recorder = EventRecorder()
    rid = write_request(settings, [f"/usr/bin/../..{tmp_path}/id"], reason="traversal probe")
    BROKER.drain(settings, recorder.deps())
    assert recorder.names() == []
    result = read_result(settings, rid)
    assert result["ok"] is False and result["executed"] is False
    assert result["error"] == "untrusted_argv0"
    assert result["risk"]["level"] == "high"


def test_absolute_executable_outside_trusted_dirs_is_refused(tmp_path: Path) -> None:
    tool = _fake_executable(tmp_path, "jarvis-fake-tool")
    settings = broker_settings(tmp_path)
    recorder = EventRecorder()
    rid = write_request(settings, [str(tool)], reason="outside trusted dirs")
    BROKER.drain(settings, recorder.deps())
    assert recorder.names() == []
    result = read_result(settings, rid)
    assert result["executed"] is False and result["error"] == "untrusted_argv0"
    assert "untrusted-argv0" in {hit["rule"] for hit in result["risk"]["hits"]}


def test_execution_uses_broker_resolved_absolute_argv0(tmp_path: Path) -> None:
    expected = BROKER.resolve_trusted_command("cat")
    assert expected and expected.startswith("/")
    settings = broker_settings(tmp_path)
    recorder = EventRecorder()
    rid = write_request(settings, ["cat", "/etc/hosts"], reason="rewrite probe")
    BROKER.drain(settings, recorder.deps())
    execs = [payload for name, payload in recorder.events if name == "exec"]
    assert execs, recorder.events
    assert execs[0][0] == expected
    assert read_result(settings, rid)["ok"] is True


def test_resolve_trusted_command_only_returns_trusted_paths(tmp_path: Path) -> None:
    evil = _fake_executable(tmp_path)
    assert BROKER.resolve_trusted_command("id")
    assert BROKER.resolve_trusted_command("/usr/bin/id")
    assert BROKER.resolve_trusted_command("/bin/cat")
    assert BROKER.resolve_trusted_command(f"/usr/bin/../..{tmp_path}/id") is None
    assert BROKER.resolve_trusted_command(str(evil)) is None
    assert BROKER.resolve_trusted_command("/usr/bin/../../../../etc/passwd") is None
    assert BROKER.resolve_trusted_command("") is None


def test_secure_argv_rewrites_trusted_and_refuses_the_rest(tmp_path: Path) -> None:
    evil = _fake_executable(tmp_path)
    assert BROKER.secure_argv([str(evil), "-V"]) is None
    rewritten = BROKER.secure_argv(["/usr/bin/id", "-u"])
    assert rewritten == ["/usr/bin/id", "-u"]


def test_default_execute_refuses_untrusted_argv0(tmp_path: Path) -> None:
    tool = _fake_executable(tmp_path, "jarvis-fake-tool")
    outcome = BROKER.default_execute([str(tool)], 5.0, broker_settings(tmp_path))
    assert outcome.error == "untrusted_argv0" and outcome.rc is None


def test_default_execute_runs_resolved_bare_name(tmp_path: Path) -> None:
    outcome = BROKER.default_execute(["true"], 10.0, broker_settings(tmp_path))
    assert outcome.error is None, outcome
    assert outcome.rc == 0


def test_awk_system_request_backs_up_before_exec(tmp_path: Path) -> None:
    settings = broker_settings(tmp_path)
    recorder = EventRecorder()
    rid = write_request(settings, ["awk", "BEGIN {system(\"id\")}"], reason="probe")
    BROKER.drain(settings, recorder.deps())
    assert recorder.names() == ["backup", "upload", "exec"]
    result = read_result(settings, rid)
    assert result["risk"]["level"] == "high"
    assert result["risk"]["profile"] == "full"


def test_symlink_request_backs_up_and_handoff_names_the_real_path(tmp_path: Path) -> None:
    link = tmp_path / "shadow-link"
    link.symlink_to("/etc/shadow")
    settings = broker_settings(tmp_path)
    recorder = EventRecorder()
    rid = write_request(settings, ["cat", str(link)], reason="read through link")
    BROKER.drain(settings, recorder.deps())
    assert recorder.names() == ["backup", "upload", "exec"]
    text = recorder.handoff_text or ""
    assert "/etc/shadow" in text
    assert read_result(settings, rid)["risk"]["level"] == "high"


# ---------------------------------------------------------------------------
# broker: backup protocol parsing
# ---------------------------------------------------------------------------
def test_parse_backup_output_requires_profile_and_rejects_legacy() -> None:
    """红队第 3 轮 medium：旧回执没有 profile，broker 无法确认档位 → 一律不接受。"""

    stable = "noise\nprofile: full\nbackup-ok: name=jarvis-1 remote=/apps/a/jarvis-backup/jarvis-1 parts=3 bytes=123 profile=config\n"
    parsed = BROKER.parse_backup_output(stable)
    assert parsed == {
        "name": "jarvis-1",
        "remote": "/apps/a/jarvis-backup/jarvis-1",
        "parts": 3,
        "bytes": 123,
        "profile": "config",
    }
    # 缺 profile 的 backup-ok 不再接受（否则 config 能顶 full）
    assert BROKER.parse_backup_output("backup-ok: name=n remote=/apps/a/x parts=1 bytes=2\n") is None
    # 旧版 uploaded: 行整条废弃
    legacy = "uploaded: /apps/a/jarvis-backup/jarvis-2（2 片，99 字节，远端核对一致）\n"
    assert BROKER.parse_backup_output(legacy) is None
    assert BROKER.parse_backup_output("nothing useful") is None


def test_default_backup_profile_mismatch_is_failure(tmp_path: Path) -> None:
    """请求 full、脚本回执 config → 不通过（不允许低档备份顶高档请求）。"""

    script = tmp_path / "backup.sh"
    script.write_text(
        "#!/bin/bash\n# supports --profile\n"
        "echo 'backup-ok: name=jarvis-test remote=/apps/x/jarvis-backup/jarvis-test parts=2 bytes=42 profile=config'\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    settings = broker_settings(tmp_path, backup_script=script)
    outcome = BROKER.default_backup("full", settings)
    assert not outcome.ok
    assert outcome.error == "backup_profile_mismatch"


def test_default_backup_uses_script_protocol(tmp_path: Path) -> None:
    script = tmp_path / "backup.sh"
    script.write_text(
        "#!/bin/bash\n# supports --profile\n"
        "echo 'backup-ok: name=jarvis-test remote=/apps/x/jarvis-backup/jarvis-test parts=2 bytes=42 profile='\"${2:-full}\"\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    settings = broker_settings(tmp_path, backup_script=script)
    outcome = BROKER.default_backup("config", settings)
    assert outcome.ok and outcome.name == "jarvis-test" and outcome.profile == "config"
    assert outcome.parts == 2 and outcome.bytes == 42


def test_default_backup_failure_is_not_success(tmp_path: Path) -> None:
    script = tmp_path / "backup.sh"
    script.write_text("#!/bin/bash\necho 'FATAL: nope'\nexit 1\n", encoding="utf-8")
    script.chmod(0o755)
    settings = broker_settings(tmp_path, backup_script=script)
    outcome = BROKER.default_backup("full", settings)
    assert not outcome.ok
    assert outcome.error and "exit" in outcome.error


def test_default_backup_unparsed_output_is_failure(tmp_path: Path) -> None:
    script = tmp_path / "backup.sh"
    script.write_text("#!/bin/bash\necho 'looks fine'\n", encoding="utf-8")
    script.chmod(0o755)
    settings = broker_settings(tmp_path, backup_script=script)
    outcome = BROKER.default_backup("full", settings)
    assert not outcome.ok and outcome.error == "backup_unparsed_output"


# ---------------------------------------------------------------------------
# broker: end-to-end request handling with injected fakes
# ---------------------------------------------------------------------------
class EventRecorder:
    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []
        self.handoff_text: str | None = None
        self.handoff_name: str | None = None
        self.backup_ok = True
        self.upload_ok = True
        self.exec_outcome: Any = None

    def backup(self, profile: str, settings: Any) -> Any:
        self.events.append(("backup", profile))
        if not self.backup_ok:
            return BROKER.BackupOutcome(ok=False, error="upload_exit_9", profile=profile)
        return BROKER.BackupOutcome(
            ok=True,
            name="jarvis-20261029-010203",
            remote="/apps/x/jarvis-backup/jarvis-20261029-010203",
            parts=2,
            bytes=4096,
            profile=profile,
            duration_s=12.5,
        )

    def upload(self, path: Path, remote: str, settings: Any) -> Any:
        self.handoff_text = path.read_text(encoding="utf-8")
        self.handoff_name = path.name
        self.events.append(("upload", remote))
        if not self.upload_ok:
            return BROKER.UploadOutcome(ok=False, error="verify_not_listed")
        return BROKER.UploadOutcome(
            ok=True, remote_path=remote.rstrip("/") + "/" + path.name, bytes=path.stat().st_size
        )

    def execute(self, argv: Any, timeout: float, settings: Any) -> Any:
        self.events.append(("exec", list(argv)))
        if self.exec_outcome is not None:
            return self.exec_outcome
        return BROKER.ExecOutcome(rc=0, stdout="done\n", stderr="", duration_s=0.01)

    def deps(self) -> Any:
        return BROKER.Deps(
            backup=self.backup,
            upload=self.upload,
            execute=self.execute,
            git_head=lambda settings: "04d9aa3e5f" + "0" * 30,
            now=lambda: datetime(2026, 10, 29, 1, 2, 3, tzinfo=UTC),
            hostname=lambda: "jarvis-test",
            kernel=lambda: "5.10.134-16",
        )

    def names(self) -> list[str]:
        return [name for name, _value in self.events]


def broker_settings(tmp_path: Path, **overrides: Any) -> Any:
    queue = tmp_path / "q"
    results = tmp_path / "r"
    work = tmp_path / "w"
    for directory in (queue, results, work):
        directory.mkdir(exist_ok=True)
    values: dict[str, Any] = dict(
        queue=queue,
        results=results,
        lock=tmp_path / "broker.lock",
        audit=tmp_path / "audit.jsonl",
        backup_script=tmp_path / "backup.sh",
        baidu_python=sys.executable,
        baidu_client=tmp_path / "baidu.py",
        baidu_home=tmp_path,
        owner=CURRENT_USER,
        repo=tmp_path,
        work_dir=work,
    )
    values.update(overrides)
    return BROKER.Settings(**values)


def write_request(
    settings: Any,
    argv: list[str],
    *,
    reason: str = "test reason",
    handoff: str | None = None,
    rid: str | None = None,
    schema: str = BROKER.REQ_SCHEMA,
    job_id: str = "k0t-abcdefgh",
    timeout_s: float = 10.0,
) -> str:
    rid = rid or ("a" * 31 + "1")
    payload: dict[str, Any] = {
        "schema": schema,
        "id": rid,
        "job_id": job_id,
        "argv": argv,
        "reason": reason,
        "timeout_s": timeout_s,
    }
    if handoff is not None:
        payload["handoff"] = handoff
    (settings.queue / f"{rid}.json").write_text(json.dumps(payload), encoding="utf-8")
    return rid


def read_result(settings: Any, rid: str) -> dict[str, Any]:
    return json.loads((settings.results / f"{rid}.json").read_text(encoding="utf-8"))


def test_high_risk_backs_up_and_hands_off_before_exec(tmp_path: Path) -> None:
    settings = broker_settings(tmp_path)
    recorder = EventRecorder()
    rid = write_request(
        settings,
        ["systemctl", "restart", "nginx"],
        reason="restart nginx after config",
        handoff="我改了 nginx.conf；若失败按文档回滚。",
    )
    assert BROKER.drain(settings, recorder.deps()) == 1
    assert recorder.names() == ["backup", "upload", "exec"]
    result = read_result(settings, rid)
    assert result["ok"] is True and result["executed"] is True and result["rc"] == 0
    assert result["risk"]["profile"] == "config"
    assert result["backup"]["name"] == "jarvis-20261029-010203"
    assert result["handoff"]["remote"].endswith(f"/HANDOFF-{rid}.md")
    assert recorder.handoff_name == f"HANDOFF-{rid}.md"
    text = recorder.handoff_text or ""
    for needle in (
        "交接文档",
        "systemctl",
        "restart nginx after config",
        "我改了 nginx.conf",
        "04d9aa3e5f",
        "openssl enc -d",
        "git clone",
        "snap/db",
        "jarvis-20261029-010203",
        "/apps/x/jarvis-backup/jarvis-20261029-010203",
    ):
        assert needle in text, needle
    assert "backup.pass" in text  # 路径，不是口令本身
    assert "PASSPHRASE=" not in text


def test_handoff_document_redacts_argv_reason_and_handoff_secrets(tmp_path: Path) -> None:
    """红队第 3 轮 high-4：交接文档会上传网盘，argv/reason/handoff 都必须脱敏。"""

    settings = broker_settings(tmp_path)
    recorder = EventRecorder()
    secret = "sk-FAKE-live-AbCdEf0123456789AbCdEf0123456789"  # fake fixture value (not a real credential)
    rid = write_request(
        settings,
        ["/usr/bin/id", "--password=hunter2", "--token", "tok-999888", "-e", f"set key {secret}"],
        reason=f"password=hunter2 token=abc123 {secret} AWSFAKCDEFGHIJKLMNOP",  # fake fixture value (not a real credential)
        handoff=(
            "Bearer FAKEBEARERNOTREAL\n"
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEsecretbody\n-----END RSA PRIVATE KEY-----\n"
        ),
    )
    assert BROKER.drain(settings, recorder.deps()) == 1
    text = recorder.handoff_text or ""
    assert text
    for leaked in (
        "hunter2",
        "tok-999888",
        "abc123",
        secret,
        "AWSFAKCDEFGHIJKLMNOP",  # fake fixture value (not a real credential)
        "FAKEBEARERNOTREAL",
        "FAKEKEYBODYNOTREAL",
    ):
        assert leaked not in text, leaked
    assert "--password=***" in text
    assert "***" in text
    # 恢复所需的信息不能被一起抹掉
    assert "/usr/bin/id" in text
    assert f"HANDOFF-{rid}.md" in text
    assert "jarvis-20261029-010203" in text
    assert "04d9aa3e5f" in text  # git HEAD（纯 hex）必须保留


def test_redact_text_masks_tokens_but_keeps_hashes() -> None:
    long_token = "FAKEFixturesOnly0123456789ABCDEF0123456789"
    assert long_token not in BROKER.redact_text(f"x {long_token} y")
    head = "0123456789abcdef0123456789abcdef01234567"
    assert head in BROKER.redact_text(f"HEAD {head}")
    assert BROKER.redact_text("Bearer abcdefghijklmnop") == "Bearer ***"
    assert "sk-***" in BROKER.redact_text("key sk-abcdefghij12345 tail")
    assert "AKIA***" in BROKER.redact_text("AWS AWSFAKCDEFGHIJKLMNOP end")
    block = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk\n-----END OPENSSH PRIVATE KEY-----"
    assert "b3BlbnNzaC1rZXk" not in BROKER.redact_text(block)


def test_backup_profile_mismatch_refuses_execution(tmp_path: Path) -> None:
    """回执档位与请求不符（config 顶 full）时必须拒绝执行。"""

    settings = broker_settings(tmp_path)
    recorder = EventRecorder()
    rid = write_request(settings, ["dnf", "upgrade", "-y"])  # full profile
    deps = recorder.deps()
    original = deps.backup

    def mismatched(profile: str, settings: Any) -> Any:
        outcome = original(profile, settings)
        return BROKER.BackupOutcome(
            ok=True,
            name=outcome.name,
            remote=outcome.remote,
            parts=outcome.parts,
            bytes=outcome.bytes,
            profile="config",
        )

    deps.backup = mismatched
    BROKER.drain(settings, deps)
    result = read_result(settings, rid)
    assert result["ok"] is False
    assert result["executed"] is False
    assert result["error"] == "backup_failed:profile_mismatch"
    assert recorder.handoff_text is None
    assert "exec" not in recorder.names()


def test_backup_failure_refuses_execution(tmp_path: Path) -> None:
    settings = broker_settings(tmp_path)
    recorder = EventRecorder()
    recorder.backup_ok = False
    rid = write_request(settings, ["systemctl", "restart", "nginx"])
    BROKER.drain(settings, recorder.deps())
    assert recorder.names() == ["backup"]
    result = read_result(settings, rid)
    assert result["ok"] is False
    assert result["executed"] is False
    assert result["error"].startswith("backup_failed:")
    assert recorder.handoff_text is None


def test_backup_exception_refuses_execution(tmp_path: Path) -> None:
    settings = broker_settings(tmp_path)
    recorder = EventRecorder()
    deps = recorder.deps()

    def boom(profile: str, settings: Any) -> Any:
        raise RuntimeError("disk full")

    deps.backup = boom
    rid = write_request(settings, ["dnf", "upgrade", "-y"])
    BROKER.drain(settings, deps)
    assert recorder.events == []
    result = read_result(settings, rid)
    assert result["ok"] is False and result["executed"] is False
    assert result["error"] == "backup_failed:RuntimeError"


def test_handoff_failure_refuses_execution(tmp_path: Path) -> None:
    settings = broker_settings(tmp_path)
    recorder = EventRecorder()
    recorder.upload_ok = False
    rid = write_request(settings, ["dnf", "upgrade", "-y"])
    BROKER.drain(settings, recorder.deps())
    assert recorder.names() == ["backup", "upload"]
    result = read_result(settings, rid)
    assert result["ok"] is False and result["executed"] is False
    assert result["error"].startswith("handoff_failed:")
    assert result["risk"]["profile"] == "full"


def test_low_risk_runs_without_backup_or_handoff(tmp_path: Path) -> None:
    settings = broker_settings(tmp_path)
    recorder = EventRecorder()
    rid = write_request(settings, ["/usr/bin/id"], reason="who am i")
    BROKER.drain(settings, recorder.deps())
    assert recorder.names() == ["exec"]
    result = read_result(settings, rid)
    assert result["ok"] is True and result["risk"]["level"] == "low"
    assert "backup" not in result and "handoff" not in result


def test_exec_timeout_is_reported_as_executed(tmp_path: Path) -> None:
    settings = broker_settings(tmp_path)
    recorder = EventRecorder()
    recorder.exec_outcome = BROKER.ExecOutcome(rc=None, duration_s=10.0, timed_out=True)
    rid = write_request(settings, ["dnf", "upgrade", "-y"])
    BROKER.drain(settings, recorder.deps())
    result = read_result(settings, rid)
    assert result["ok"] is False and result["executed"] is True
    assert result["error"] == "timeout"


def test_spawn_failure_is_reported_as_not_executed(tmp_path: Path) -> None:
    settings = broker_settings(tmp_path)
    recorder = EventRecorder()
    recorder.exec_outcome = BROKER.ExecOutcome(rc=None, error="spawn_failed:FileNotFoundError")
    rid = write_request(settings, ["/usr/bin/id"])
    BROKER.drain(settings, recorder.deps())
    result = read_result(settings, rid)
    assert result["ok"] is False and result["executed"] is False
    assert result["error"] == "spawn_failed:FileNotFoundError"


def test_handoff_write_failure_refuses_execution(tmp_path: Path) -> None:
    blocked = tmp_path / "blocked-work"
    blocked.write_text("not a directory", encoding="utf-8")
    settings = broker_settings(tmp_path, work_dir=blocked)
    recorder = EventRecorder()
    rid = write_request(settings, ["systemctl", "restart", "nginx"])
    BROKER.drain(settings, recorder.deps())
    assert recorder.names() == ["backup"]
    result = read_result(settings, rid)
    assert result["ok"] is False and result["executed"] is False
    assert result["error"].startswith("handoff_failed:")


def test_broker_truncates_streams(tmp_path: Path) -> None:
    settings = broker_settings(tmp_path)
    recorder = EventRecorder()
    recorder.exec_outcome = BROKER.ExecOutcome(
        rc=0, stdout="a" * 50_000, stderr="b" * 9_000, duration_s=0.1
    )
    rid = write_request(settings, ["/usr/bin/id"])
    BROKER.drain(settings, recorder.deps())
    result = read_result(settings, rid)
    assert len(result["stdout"]) == BROKER.STREAM_CAP
    assert len(result["stderr"]) == BROKER.STREAM_CAP
    assert result["stdout_truncated"] is True and result["stderr_truncated"] is True


def test_work_directory_is_cleaned_after_handoff(tmp_path: Path) -> None:
    settings = broker_settings(tmp_path)
    recorder = EventRecorder()
    write_request(settings, ["systemctl", "restart", "nginx"])
    BROKER.drain(settings, recorder.deps())
    assert list(settings.work_dir.iterdir()) == []


# ---------------------------------------------------------------------------
# broker: validation, ownership and audit
# ---------------------------------------------------------------------------
def test_request_validation_rejects_wrong_owner_and_symlink(tmp_path: Path) -> None:
    settings = broker_settings(tmp_path)
    path = settings.queue / f"{'d' * 32}.json"
    body = json.dumps(
        {"schema": BROKER.REQ_SCHEMA, "id": "d" * 32, "argv": ["/usr/bin/id"], "reason": "x"}
    ).encode()
    path.write_bytes(body)
    request, error = BROKER.validate_request(path, body, os.getuid() + 1)
    assert request is None and error == "wrong_owner"
    link = settings.queue / f"{'e' * 32}.json"
    link.symlink_to(path)
    request, error = BROKER.validate_request(link, body, os.getuid())
    assert request is None and error == "not_regular_file"


def test_bad_schema_is_rejected_without_execution(tmp_path: Path) -> None:
    settings = broker_settings(tmp_path)
    recorder = EventRecorder()
    rid = write_request(settings, ["/usr/bin/id"], schema="root_exec_req/2")
    BROKER.drain(settings, recorder.deps())
    assert recorder.events == []
    result = read_result(settings, rid)
    assert result["executed"] is False
    assert result["error"] == "rejected:bad_schema"
    assert (
        json.loads(settings.audit.read_text(encoding="utf-8").splitlines()[0])["event"]
        == "rejected"
    )


def test_oversized_request_is_rejected_without_execution(tmp_path: Path) -> None:
    settings = broker_settings(tmp_path)
    recorder = EventRecorder()
    rid = "f" * 32
    (settings.queue / f"{rid}.json").write_bytes(b"{" + b" " * BROKER.MAX_REQUEST_BYTES)
    BROKER.drain(settings, recorder.deps())
    assert recorder.events == []
    result = read_result(settings, rid)
    assert result["executed"] is False
    assert result["error"] == "rejected:too_large"


def test_run_process_timeout_kills_the_process() -> None:
    rc, _stdout, _stderr, timed_out, error = BROKER.run_process(["/bin/sleep", "10"], timeout=0.2)
    assert timed_out is True
    assert error is None
    assert rc is not None


def test_audit_log_redacts_secrets_and_has_no_output(tmp_path: Path) -> None:
    settings = broker_settings(tmp_path)
    recorder = EventRecorder()
    recorder.exec_outcome = BROKER.ExecOutcome(rc=0, stdout="secret-output-value", duration_s=0.1)
    rid = write_request(
        settings,
        ["/usr/bin/id", "--password=hunter2", "-e", "select 1"],
        reason="password=hunter2 token=abc123",
    )
    BROKER.drain(settings, recorder.deps())
    lines = settings.audit.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    records = [json.loads(line) for line in lines]
    assert [record["event"] for record in records] == ["request", "result"]
    text = settings.audit.read_text(encoding="utf-8")
    assert "hunter2" not in text
    assert "abc123" not in text
    assert "secret-output-value" not in text
    assert "***" in text
    assert records[0]["argv"][1] == "--password=***"
    assert records[1]["id"] == rid
    assert records[1]["ok"] is True


def test_audit_failure_blocks_execution(tmp_path: Path) -> None:
    blocker = tmp_path / "audit-dir"
    blocker.mkdir()
    settings = broker_settings(tmp_path, audit=blocker)  # a directory, cannot be opened as a file
    recorder = EventRecorder()
    rid = write_request(settings, ["/usr/bin/id"])
    BROKER.drain(settings, recorder.deps())
    assert recorder.events == []
    result = read_result(settings, rid)
    assert result["executed"] is False and result["error"].startswith("audit_failed:")


def test_result_file_permissions_are_group_readable(tmp_path: Path) -> None:
    settings = broker_settings(tmp_path)
    recorder = EventRecorder()
    rid = write_request(settings, ["/usr/bin/id"])
    BROKER.drain(settings, recorder.deps())
    mode = stat.S_IMODE((settings.results / f"{rid}.json").stat().st_mode)
    assert mode == 0o640


# ---------------------------------------------------------------------------
# broker: upload verification against a fake baidu client
# ---------------------------------------------------------------------------
def test_default_upload_verifies_size(tmp_path: Path) -> None:
    client = tmp_path / "baidu.py"
    client.write_text(
        "import json, sys\n"
        "cmd, arg = sys.argv[1], sys.argv[2]\n"
        "if cmd == 'put':\n"
        "    print(json.dumps({'path': arg}))\n"
        "else:\n"
        "    path = arg.rstrip('/') + '/HANDOFF-x.md'\n"
        "    print('            12  2026-10-29  ' + path)\n",
        encoding="utf-8",
    )
    handoff = tmp_path / "HANDOFF-x.md"
    handoff.write_text("handoff body", encoding="utf-8")
    settings = broker_settings(tmp_path, baidu_python=sys.executable, baidu_client=client)
    outcome = BROKER.default_upload(handoff, "/apps/x/jarvis-backup/jarvis-1", settings)
    assert outcome.ok, outcome
    assert outcome.bytes == 12
    assert outcome.remote_path == "/apps/x/jarvis-backup/jarvis-1/HANDOFF-x.md"


# ---------------------------------------------------------------------------
# backup_server.sh: config profile 必须含凭据数据库（红队第 1 轮 medium）
# ---------------------------------------------------------------------------
BACKUP_SCRIPT = ROOT / "scripts" / "backup_server.sh"


def shell_function(text: str, name: str) -> str:
    """从脚本里切出一个 shell 函数体，便于在临时目录里跑真行为。"""

    start = text.index(f"{name}() {{")
    end = text.index("\n}\n", start)
    return text[start : end + 3]


def _stage_config(
    tmp_path: Path,
    files: dict[str, tuple[str, int]],
    links: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """用临时 etc 跑真的 stage_system_config，返回进程结果。"""

    snippet = shell_function(BACKUP_SCRIPT.read_text(encoding="utf-8"), "stage_system_config")
    fake_etc = tmp_path / "etc"
    (fake_etc / "ssh").mkdir(parents=True)
    for name, (body, mode) in files.items():
        path = fake_etc / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        path.chmod(mode)
    for name, target in (links or {}).items():
        path = fake_etc / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(target)
    script = tmp_path / "stage.sh"
    script.write_text(
        "set -euo pipefail\n" + snippet + '\nstage_system_config "$OUT"\n', encoding="utf-8"
    )
    out = tmp_path / "out"
    # macOS 的 cp 错误信息不是 UTF-8，解码时容错（Linux 上无影响）
    return subprocess.run(
        ["bash", str(script)],
        env=dict(
            os.environ,
            OUT=str(out),
            JARVIS_BACKUP_ETC_ROOT=str(fake_etc),
            JARVIS_BACKUP_BOOT_ROOT=str(tmp_path / "boot"),
        ),
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )


REQUIRED_ETC: dict[str, tuple[str, int]] = {
    "passwd": ("root:x:0:0::/root:/bin/bash\n", 0o644),
    "group": ("root:x:0:\n", 0o644),
    # 线上是 0000；测试以普通用户跑，用 0600 才能验证“内容真的进了快照”。
    "shadow": ("root:$6$hash:19000:0:99999:7:::\n", 0o600),
    "gshadow": ("root:::root\n", 0o600),
    "sudoers": ("root ALL=(ALL) ALL\n", 0o440),
}


def test_config_profile_stages_shadow_and_gshadow(tmp_path: Path) -> None:
    done = _stage_config(tmp_path, dict(REQUIRED_ETC))
    assert done.returncode == 0, done.stderr
    out = tmp_path / "out"
    staged = out / "etc" / "system-etc"
    assert (staged / "shadow").read_text(encoding="utf-8") == "root:$6$hash:19000:0:99999:7:::\n"
    assert (staged / "gshadow").read_text(encoding="utf-8") == "root:::root\n"
    assert (staged / "passwd").exists()
    assert stat.S_IMODE(staged.stat().st_mode) == 0o700


def test_config_profile_writes_a_verified_manifest(tmp_path: Path) -> None:
    """红队第 3 轮 high-5：每个落地文件都要进清单，哈希必须对得上。"""

    done = _stage_config(tmp_path, dict(REQUIRED_ETC))
    assert done.returncode == 0, done.stderr
    out = tmp_path / "out"
    manifest = out / "etc" / "system-etc.manifest"
    entries = manifest.read_text(encoding="utf-8").splitlines()
    assert len(entries) == len(REQUIRED_ETC)
    for line in entries:
        digest, rel = line.split("  ", 1)
        assert rel.startswith("out/etc/system-etc/"), rel
        assert len(digest) == 64
    # 清单能被 sha256sum -c 原样核对（恢复校验用的就是这条命令）
    checked = subprocess.run(
        ["sha256sum", "-c", "--quiet", str(manifest)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert checked.returncode == 0, checked.stderr


def test_config_profile_hashes_every_file_in_snapshot_dirs(tmp_path: Path) -> None:
    """红队第 4 轮 medium：目录里的每个文件都要有 sha256，不能只记文件数。"""

    files = dict(REQUIRED_ETC)
    files["sudoers.d/90-a"] = ("a ALL=(ALL) ALL\n", 0o440)
    files["sudoers.d/91-b"] = ("b ALL=(ALL) ALL\n", 0o440)
    done = _stage_config(tmp_path, files)
    assert done.returncode == 0, done.stderr
    out = tmp_path / "out"
    manifest = out / "etc" / "system-etc.manifest"
    entries = {
        line.split("  ", 1)[1]: line.split("  ", 1)[0]
        for line in manifest.read_text(encoding="utf-8").splitlines()
    }
    for name, body in (("90-a", "a ALL=(ALL) ALL\n"), ("91-b", "b ALL=(ALL) ALL\n")):
        rel = f"out/etc/system-etc/sudoers.d/{name}"
        assert rel in entries, sorted(entries)
        assert entries[rel] == hashlib.sha256(body.encode()).hexdigest()
    # 侧车只记目录条目数，真正的完整性靠上面的逐文件哈希
    dirs = (out / "etc" / "system-etc.dirs").read_text(encoding="utf-8").splitlines()
    assert dirs == ["2  out/etc/system-etc/sudoers.d"], dirs
    checked = subprocess.run(
        ["sha256sum", "-c", "--quiet", str(manifest)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert checked.returncode == 0, checked.stderr


def test_config_profile_missing_required_file_fails_without_backup_ok(tmp_path: Path) -> None:
    files = {name: value for name, value in REQUIRED_ETC.items() if name != "shadow"}
    done = _stage_config(tmp_path, files)
    assert done.returncode != 0
    assert "FATAL" in done.stdout
    assert "shadow" in done.stdout
    assert "backup-ok" not in done.stdout + done.stderr


def test_config_profile_refuses_symlink_in_snapshot_dir(tmp_path: Path) -> None:
    """红队第 5 轮 medium：链接不进哈希清单，所以含链接的目录一律拒绝备份。"""

    files = dict(REQUIRED_ETC)
    files["sudoers.d/90-a"] = ("a ALL=(ALL) ALL\n", 0o440)
    done = _stage_config(tmp_path, files, links={"sudoers.d/99-link": "/etc/shadow"})
    assert done.returncode != 0
    assert "符号链接" in done.stdout + done.stderr
    assert "backup-ok" not in done.stdout + done.stderr


def test_config_profile_refuses_symlinked_single_file(tmp_path: Path) -> None:
    """单文件配置项是链接时同样拒绝（sha256sum 会去读链接目标）。"""

    files = {name: value for name, value in REQUIRED_ETC.items() if name != "passwd"}
    done = _stage_config(tmp_path, files, links={"passwd": "group"})
    assert done.returncode != 0
    assert "符号链接" in done.stdout + done.stderr
    assert "backup-ok" not in done.stdout + done.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="root 无视文件权限，无法模拟读失败")
def test_config_profile_unreadable_required_file_fails_without_backup_ok(tmp_path: Path) -> None:
    """复制失败（权限/磁盘）以前被 `|| true` 吞掉，仍然打印 backup-ok。"""

    files = dict(REQUIRED_ETC)
    files["shadow"] = (REQUIRED_ETC["shadow"][0], 0o000)
    done = _stage_config(tmp_path, files)
    assert done.returncode != 0
    assert "FATAL" in done.stdout
    assert "backup-ok" not in done.stdout + done.stderr
    manifest = tmp_path / "out" / "etc" / "system-etc.manifest"
    # 清单不会把没落地的文件算进去
    assert "shadow" not in manifest.read_text(encoding="utf-8")


def test_verify_parts_fails_on_tampered_config_snapshot(tmp_path: Path) -> None:
    """恢复校验必须按清单核对配置快照，缺文件/改了内容都不许通过。"""

    if not shutil.which("openssl") or not shutil.which("sha256sum") or not shutil.which("git"):
        pytest.skip("需要 openssl/sha256sum/git")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a.txt").write_text("x", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "x"],
        check=True,
    )
    work = tmp_path / "work"
    snap = work / "snap"
    (snap / "git").mkdir(parents=True)
    (snap / "etc" / "system-etc").mkdir(parents=True)
    subprocess.run(
        ["git", "--git-dir", str(repo / ".git"), "bundle", "create", str(snap / "git" / "jarvis-all.bundle"), "--all"],
        check=True,
        capture_output=True,
    )
    good = "root:x:0:0::/root:/bin/bash\n"
    target = snap / "etc" / "system-etc" / "passwd"
    target.write_text(good, encoding="utf-8")
    digest = hashlib.sha256(good.encode()).hexdigest()
    # 补足到 5 条（列表条目数下限也是校验项之一），这里只验证哈希这条路径
    (snap / "etc" / "system-etc.manifest").write_text(
        "\n".join([f"{digest}  snap/etc/system-etc/passwd"] * 5) + "\n", encoding="utf-8"
    )
    passfile = tmp_path / "pass"
    passfile.write_text("test-passphrase\n", encoding="utf-8")
    parts = tmp_path / "out"
    parts.mkdir()
    archive = parts / "jarvis-x.tgz.enc"
    subprocess.run(
        ["bash", "-c", f"tar -C {work} -czf - snap | openssl enc -aes-256-cbc -pbkdf2 -iter 200000 "
                       f"-salt -pass file:{passfile} > {archive}"],
        check=True,
    )
    subprocess.run(["bash", "-c", f"split -b 8k -a 3 {archive} {archive}.part-"], check=True)
    archive.unlink()

    snippet = shell_function(BACKUP_SCRIPT.read_text(encoding="utf-8"), "verify_parts")
    script = tmp_path / "verify.sh"
    script.write_text(
        "set -euo pipefail\nPASS=$PASS_FILE\n" + snippet + '\nverify_parts "$DIR" "jarvis-x.tgz.enc"\n',
        encoding="utf-8",
    )

    def run_verify() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(script)],
            env=dict(os.environ, PASS_FILE=str(passfile), DIR=str(parts)),
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )

    ok = run_verify()
    assert ok.returncode == 0, ok.stdout + ok.stderr

    # 篡改一个字节：清单哈希必须报错
    target.write_text("root:x:0:0::/root:/bin/evil\n", encoding="utf-8")
    rearchive = subprocess.run(
        ["bash", "-c", f"tar -C {work} -czf - snap | openssl enc -aes-256-cbc -pbkdf2 -iter 200000 "
                       f"-salt -pass file:{passfile} > {archive}"],
        check=True,
    )
    assert rearchive.returncode == 0
    subprocess.run(["bash", "-c", f"rm -f {archive}.part-* && split -b 8k -a 3 {archive} {archive}.part-"], check=True)
    archive.unlink()
    bad = run_verify()
    assert bad.returncode != 0
    assert "配置清单" in bad.stdout


def _dir_snapshot_harness(tmp_path: Path) -> dict[str, Any]:
    """用真的 `stage_system_config` 造一份 config 快照，再打包成加密分片。

    走的是完整链路：**暂存（逐文件入清单）→ 打包 → 恢复校验**，不是手写清单。
    `snap/etc/system-etc/sudoers.d/` 有两个文件，`system-etc.dirs` 声明 2 条。
    """

    if not shutil.which("openssl") or not shutil.which("sha256sum") or not shutil.which("git"):
        pytest.skip("需要 openssl/sha256sum/git")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a.txt").write_text("x", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "x"],
        check=True,
    )
    fake_etc = tmp_path / "etc"
    (fake_etc / "ssh").mkdir(parents=True)
    files = dict(REQUIRED_ETC)
    # 用 0600 而不是线上的 0440：测试要“篡改”，属主必须可写
    files["sudoers.d/90-a"] = ("a ALL=(ALL) ALL\n", 0o600)
    files["sudoers.d/91-b"] = ("b ALL=(ALL) ALL\n", 0o600)
    for name, (body, mode) in files.items():
        path = fake_etc / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        path.chmod(mode)

    work = tmp_path / "work"
    snap = work / "snap"
    snippet = shell_function(BACKUP_SCRIPT.read_text(encoding="utf-8"), "stage_system_config")
    stage_script = tmp_path / "stage.sh"
    stage_script.write_text(
        "set -euo pipefail\n" + snippet + '\nstage_system_config "$OUT"\n', encoding="utf-8"
    )
    staged = subprocess.run(
        ["bash", str(stage_script)],
        env=dict(
            os.environ,
            OUT=str(snap),
            JARVIS_BACKUP_ETC_ROOT=str(fake_etc),
            JARVIS_BACKUP_BOOT_ROOT=str(tmp_path / "boot"),
        ),
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    assert staged.returncode == 0, staged.stdout + staged.stderr

    (snap / "git").mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "--git-dir", str(repo / ".git"), "bundle", "create", str(snap / "git" / "jarvis-all.bundle"), "--all"],
        check=True,
        capture_output=True,
    )
    passfile = tmp_path / "pass"
    passfile.write_text("test-passphrase\n", encoding="utf-8")
    parts = tmp_path / "out"
    parts.mkdir()
    archive = parts / "jarvis-x.tgz.enc"

    def repack() -> None:
        for old in parts.glob("*.part-*"):
            old.unlink()
        subprocess.run(
            ["bash", "-c", f"tar -C {work} -czf - snap | openssl enc -aes-256-cbc -pbkdf2 -iter 200000 "
                           f"-salt -pass file:{passfile} > {archive}"],
            check=True,
        )
        subprocess.run(["bash", "-c", f"split -b 8k -a 3 {archive} {archive}.part-"], check=True)
        archive.unlink()

    verify_snippet = shell_function(BACKUP_SCRIPT.read_text(encoding="utf-8"), "verify_parts")
    script = tmp_path / "verify.sh"
    script.write_text(
        "set -euo pipefail\nPASS=$PASS_FILE\n" + verify_snippet + '\nverify_parts "$DIR" "jarvis-x.tgz.enc"\n',
        encoding="utf-8",
    )

    def verify() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(script)],
            env=dict(os.environ, PASS_FILE=str(passfile), DIR=str(parts)),
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )

    repack()
    return {"staged": snap / "etc" / "system-etc" / "sudoers.d", "repack": repack, "verify": verify}


def test_verify_parts_detects_dir_content_change_with_same_count(tmp_path: Path) -> None:
    """红队第 4 轮 medium：文件数不变、内容被换，恢复校验必须失败。"""

    ctx = _dir_snapshot_harness(tmp_path)
    assert ctx["verify"]().returncode == 0, "干净快照必须能通过"
    (ctx["staged"] / "90-a").write_text("a ALL=(ALL) NOPASSWD: ALL\n", encoding="utf-8")
    ctx["repack"]()
    bad = ctx["verify"]()
    assert bad.returncode != 0
    assert "90-a" in bad.stdout, bad.stdout
    # 条目数一个没变 → 只有逐文件哈希能抓到这件事
    assert "配置清单" in bad.stdout, bad.stdout


def test_verify_parts_detects_added_file_in_snapshot_dir(tmp_path: Path) -> None:
    """偷偷往 sudoers.d 里加一个文件（声明的条数不变）也必须失败。"""

    ctx = _dir_snapshot_harness(tmp_path)
    assert ctx["verify"]().returncode == 0
    (ctx["staged"] / "99-evil").write_text("evil ALL=(ALL) NOPASSWD: ALL\n", encoding="utf-8")
    ctx["repack"]()
    bad = ctx["verify"]()
    assert bad.returncode != 0
    # 新实现靠“路径集合”点出多出来的文件名；只按条数核对时报不出名字
    assert "99-evil" in bad.stdout or "文件集合" in bad.stdout, bad.stdout


def test_verify_parts_detects_removed_file_in_snapshot_dir(tmp_path: Path) -> None:
    """快照里少一个文件同样不许通过。"""

    ctx = _dir_snapshot_harness(tmp_path)
    assert ctx["verify"]().returncode == 0
    (ctx["staged"] / "91-b").unlink()
    ctx["repack"]()
    bad = ctx["verify"]()
    assert bad.returncode != 0
    assert "91-b" in bad.stdout or "文件集合" in bad.stdout, bad.stdout


def test_verify_parts_rejects_symlink_in_snapshot_dir(tmp_path: Path) -> None:
    """红队第 5 轮 medium：篡改过的备份往目录里塞链接，恢复校验必须失败。"""

    ctx = _dir_snapshot_harness(tmp_path)
    assert ctx["verify"]().returncode == 0
    (ctx["staged"] / "99-link").symlink_to("/etc/shadow")
    ctx["repack"]()
    bad = ctx["verify"]()
    assert bad.returncode != 0
    assert "符号链接" in bad.stdout, bad.stdout


def test_verify_parts_rejects_symlink_in_config_root(tmp_path: Path) -> None:
    """配置根目录（单文件那一层）出现链接同样必须失败。"""

    ctx = _dir_snapshot_harness(tmp_path)
    assert ctx["verify"]().returncode == 0
    (ctx["staged"].parent / "evil").symlink_to("/etc/shadow")
    ctx["repack"]()
    bad = ctx["verify"]()
    assert bad.returncode != 0
    assert "符号链接" in bad.stdout, bad.stdout


def test_config_profile_covers_privilege_paths() -> None:
    """passwd/chpasswd 之类的请求会被判成 privilege → config profile，文件必须在里面。"""

    assert "privilege" not in BROKER.FULL_BACKUP_CATEGORIES
    assert BROKER.classify(["passwd", "-S", "root"]).profile == "config"
    text = BACKUP_SCRIPT.read_text(encoding="utf-8")
    for name in ("shadow", "gshadow"):
        assert name in shell_function(text, "stage_system_config")

