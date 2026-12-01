"""Offline controls for host observations and fail-closed Linux-only execution."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import sys as _sys
import pathlib as _pathlib
_src = str(_pathlib.Path(__file__).resolve().parents[1] / "src")
while _src in _sys.path:
    _sys.path.remove(_src)
_sys.path.insert(0, _src)
_j = _sys.modules.get("jarvis")
if _j is not None and not hasattr(_j, "__path__"):
    del _sys.modules["jarvis"]

from jarvis.k0.tasks.errors import TaskRejected
from jarvis.k0.tasks.handlers import sandbox_exec, system_maintain


def test_k0_bwrap_darwin_rejects_even_with_linux_tools(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "access", lambda *args: True)
    monkeypatch.setattr(os.path, "isdir", lambda *args: True)
    monkeypatch.setattr(sandbox_exec.shutil, "which", lambda *args: "/bin/sh")
    backend = sandbox_exec.BwrapBackend()
    assert not backend.available()
    with pytest.raises(sandbox_exec.PrivilegeDropError, match="Linux"):
        backend.command(["/bin/true"], bind_dir="/", workdir="/", network=False,
                        cpu_s=1, memory_mb=32, procs=1, fsize_bytes=1024)


def test_sysmaint_darwin_cannot_enqueue_even_existing_queue(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("JARVIS_SYSMAINT_QUEUE", str(tmp_path))
    assert not system_maintain.available()
    with pytest.raises(TaskRejected, match="Linux"):
        system_maintain.run(SimpleNamespace(params={"command": "check"}))
    assert list(tmp_path.iterdir()) == []




def test_darwin_memory_observation(monkeypatch):
    import host_platform as host
    monkeypatch.setattr(sys, "platform", "darwin")
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        if argv[-1] == "hw.memsize":
            return SimpleNamespace(returncode=0, stdout="17179869184\n")
        return SimpleNamespace(returncode=0, stdout='Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 100.\nPages inactive: 200.\nPages speculative: 50.\nPages purgeable: 999.\n')
    monkeypatch.setattr(subprocess, "run", run)
    assert host.memory_total_bytes() == 17179869184
    assert host.memory_available_bytes() == 350 * 16384
    assert len(calls) == 2


@pytest.mark.parametrize("text", ["", "page size of 4096 bytes\nPages free: -1.", "page size of 4096 bytes\nPages free: 1."])
def test_bad_memory_is_unknown(text, monkeypatch):
    import host_platform as host
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout=text))
    assert host.memory_available_bytes() is None


def test_unknown_memory_admits_no_worker(monkeypatch):
    import host_platform as host
    import task_workers
    monkeypatch.setattr(host, "memory_available_bytes", lambda: None)
    assert task_workers.admission(disk_free_mb=10000, max_workers=3) == 0
    monkeypatch.setattr(host, "memory_available_bytes", lambda: 4200 * 1024**2)
    assert task_workers.admission(disk_free_mb=7500, max_workers=3) == 3


def test_company_total_memory_uses_host(monkeypatch):
    import host_platform as host
    import company_policy
    monkeypatch.setattr(host, "memory_total_bytes", lambda: 123456)
    assert company_policy.server_memory_bytes() == 123456


def test_local_service_requires_bound_live_identity(tmp_path, monkeypatch):
    import host_platform as host
    monkeypatch.setattr(host, "process_start_identity", lambda pid: "start-1")
    monkeypatch.setattr(os, "kill", lambda pid, sig: None)
    (tmp_path / "daemon.pid").write_text("123")
    target = tmp_path / "daemon.status.json"
    target.write_text(json.dumps({"pid": 123, "state": "running", "process_start": "start-1"}))
    assert host.local_service_state("daemon", run_dir=tmp_path) == "active"
    for changes in ({"pid": 124}, {"process_start": "old"}, {"state": "banana"}):
        target.write_text(json.dumps({"pid": 123, "state": "running", "process_start": "start-1", **changes}))
        assert host.local_service_state("daemon", run_dir=tmp_path) == "unknown"


@pytest.mark.parametrize("name", ["../escape", "/etc/passwd", "foo/bar", "", "x\n"])
def test_service_name_cannot_escape(name, tmp_path):
    import host_platform as host
    with pytest.raises(ValueError):
        host.local_service_state(name, run_dir=tmp_path)


def test_missing_and_malformed_service_unknown(tmp_path):
    import host_platform as host
    assert host.local_service_state("daemon", run_dir=tmp_path) == "unknown"
    (tmp_path / "daemon.pid").write_text("-1")
    (tmp_path / "daemon.status.json").write_text("[]")
    assert host.local_service_state("daemon", run_dir=tmp_path) == "unknown"


def test_process_identity_actual_host():
    import host_platform as host
    identity = host.process_start_identity(os.getpid())
    assert identity and identity == host.process_start_identity(os.getpid())
    assert host.process_start_identity(-1) is None
    assert host.process_start_identity(2147483647) is None


def test_systemd_and_journal_are_explicitly_unsupported(monkeypatch):
    import host_platform as host
    monkeypatch.setattr(sys, "platform", "darwin")
    for feature in ("systemd-run", "journalctl", "seccomp", "sysmaint"):
        with pytest.raises(host.UnsupportedPlatform, match=feature):
            host.require_linux(feature)


def test_real_host_memory_and_local_service(tmp_path, monkeypatch):
    import host_platform as host
    assert host.memory_total_bytes() > 0
    assert host.memory_available_bytes() >= 0
    pid = os.getpid()
    (tmp_path / "self.pid").write_text(str(pid))
    (tmp_path / "self.status.json").write_text(json.dumps({
        "pid": pid, "state": "running", "process_start": host.process_start_identity(pid)}))
    monkeypatch.setenv("JARVIS_BASE", str(tmp_path.parent))
    assert host.local_service_state("self", run_dir=tmp_path) == "active"
    (tmp_path / "self.status.json").write_text(json.dumps({"pid": pid, "state": []}))
    assert host.local_service_state("self", run_dir=tmp_path) == "unknown"


def test_linux_memory_parser_and_identity_fixture(monkeypatch):
    import host_platform as host
    monkeypatch.setattr(sys, "platform", "linux")
    def read(path, **kwargs):
        if str(path) == "/proc/meminfo":
            return "MemTotal: 10000 kB\nMemAvailable: 5000 kB\n"
        if str(path).endswith("/stat"):
            return "42 (name ) with spaces) " + " ".join(["S"] + ["0"] * 18 + ["12345"])
        return "boot-fixture"
    monkeypatch.setattr(Path, "read_text", read)
    assert host.memory_total_bytes() == 10000 * 1024
    assert host.memory_available_bytes() == 5000 * 1024
    assert host.process_start_identity(42) == "linux:boot-fixture:12345"


def test_moa_legacy_bsd_identity_is_unknown_not_reclaimed(monkeypatch):
    import host_platform as host
    import moa_ceo
    monkeypatch.setattr(os, "kill", lambda *args: None)
    monkeypatch.setattr(host, "process_start_identity", lambda pid: "darwin:100:123")
    assert moa_ceo._slot_owner_status({"owner_pid": 123, "owner_start": "bsd:Thu Nov 5 12:00:00 2026"}) == "unknown"


def test_host_self_evaluation_has_contract():
    import host_platform as host
    result = host.self_evaluate()
    assert result["module"] == "host_platform"
    assert result["known_limitations"]
    assert result["last_evaluated_at"]


def test_hosted_systems_darwin_reads_local_status(monkeypatch):
    import host_platform as host
    import hosted_systems
    monkeypatch.setattr(sys, "platform", "darwin")
    seen = []
    monkeypatch.setattr(host, "local_service_state", lambda name: seen.append(name) or "active")
    monkeypatch.setattr(hosted_systems, "_systemctl", lambda: pytest.fail("must not run systemctl"))
    assert hosted_systems._probe_units(["jarvis-daemon.service"]) == {"jarvis-daemon.service": "运行中"}
    assert seen == ["jarvis-daemon"]


@pytest.mark.parametrize("script", ["jarvis_dev_run.sh", "jarvis_watchdog.sh", "jarvis_selfheal.sh"])
def test_linux_scripts_darwin_refuse_before_side_effects(script):
    if sys.platform != "darwin":
        pytest.skip("real macOS script refusal control")
    path = Path(__file__).resolve().parents[1] / "scripts" / script
    result = subprocess.run(["/bin/bash", str(path)], capture_output=True, text=True, timeout=5)
    assert result.returncode == 78
    assert "requires Linux" in result.stderr

