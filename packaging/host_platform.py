"""Read-only host observations; Linux security primitives never degrade to bare execution."""
from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

try:
    from site_paths import RUN_ROOT
except ImportError:
    from packaging.site_paths import RUN_ROOT


class UnsupportedPlatform(RuntimeError):
    """The requested kernel/service-manager guarantee is unavailable."""


def require_linux(feature: str) -> None:
    if not sys.platform.startswith("linux"):
        raise UnsupportedPlatform(f"{feature} requires Linux; unsupported on {sys.platform}; refusing execution")


def _output(argv: list[str]) -> str | None:
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=2,
                                check=False, env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C"})
        return result.stdout if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _linux_memory(key: str) -> int | None:
    try:
        text = Path("/proc/meminfo").read_text(encoding="ascii")
    except (OSError, UnicodeError):
        return None
    match = re.search(rf"^{key}:\s+(\d+) kB$", text, re.M)
    return int(match[1]) * 1024 if match else None


def memory_total_bytes() -> int | None:
    if sys.platform.startswith("linux"):
        return _linux_memory("MemTotal")
    if sys.platform == "darwin":
        text = _output(["/usr/sbin/sysctl", "-n", "hw.memsize"])
        if text and text.strip().isdigit() and int(text.strip()) > 0:
            return int(text.strip())
    return None


def memory_available_bytes() -> int | None:
    """Darwin: conservative reclaimable pages, excluding active/compressed/purgeable overlap."""
    if sys.platform.startswith("linux"):
        return _linux_memory("MemAvailable")
    if sys.platform != "darwin":
        return None
    text = _output(["/usr/bin/vm_stat"])
    if text is None:
        return None
    page_size = re.search(r"page size of (\d+) bytes", text)
    if not page_size or int(page_size[1]) <= 0:
        return None
    pages = []
    for name in ("free", "inactive", "speculative"):
        match = re.search(rf"^Pages {name}:\s+(\d+)\.?\s*$", text, re.M)
        if not match:
            return None
        pages.append(int(match[1]))
    return sum(pages) * int(page_size[1])


class _ProcBSDInfo(ctypes.Structure):
    # Darwin libproc.h proc_bsdinfo; assert the returned size and pid before trusting birth time.
    _fields_ = [(name, ctypes.c_uint32) for name in (
        "flags", "status", "xstatus", "pid", "ppid", "uid", "gid", "ruid", "rgid", "svuid", "svgid", "reserved")]
    _fields_ += [("comm", ctypes.c_char * 16), ("name", ctypes.c_char * 32)]
    _fields_ += [(name, ctypes.c_uint32) for name in ("nfiles", "pgid", "pjobc", "e_tdev", "e_tpgid", "nice")]
    _fields_ += [("start_sec", ctypes.c_uint64), ("start_usec", ctypes.c_uint64)]


def process_start_identity(pid: int) -> str | None:
    """Kernel birth identity for PID reuse protection; never substitute PID or coarse ps time."""
    if type(pid) is not int or not 0 < pid <= 2147483647:
        return None
    if sys.platform.startswith("linux"):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            start = stat[stat.rfind(")") + 2:].split()[19]
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            return f"linux:{boot}:{start}" if start.isdigit() and boot else None
        except (OSError, UnicodeError, IndexError):
            return None
    if sys.platform == "darwin":
        try:
            lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
            fn = lib.proc_pidinfo
            fn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
            fn.restype = ctypes.c_int
            info = _ProcBSDInfo()
            size = fn(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info))  # PROC_PIDTBSDINFO
            if size == ctypes.sizeof(info) and info.pid == pid and info.start_sec > 0 and info.start_usec < 1000000:
                return f"darwin:{info.start_sec}:{info.start_usec}"
        except (OSError, AttributeError):
            pass
    return None


def local_service_state(service: str, *, run_dir: Path | None = None) -> str:
    """Read BASE/run/<service>.{pid,status.json}; unknown is never reported healthy.

    Status contract: {pid: positive int, state: running|starting|stopped|failed,
    process_start: process_start_identity(pid)}. A live process must match all
    three observations; a missing PID is unknown, not proof of inactivity.
    """
    if not isinstance(service, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9@._-]{0,63}", service):
        raise ValueError("invalid service name")
    if run_dir is None:
        base = os.environ.get("JARVIS_BASE")
        if not base or not Path(base).is_absolute():
            return "unknown"
        run_dir = RUN_ROOT
    try:
        pid_path, status_path = run_dir / f"{service}.pid", run_dir / f"{service}.status.json"
        if any(p.is_symlink() or p.stat().st_size > 65536 for p in (pid_path, status_path)):
            return "unknown"
        pid = int(pid_path.read_text(encoding="ascii").strip())
        status = json.loads(status_path.read_text(encoding="utf-8"))
        if not isinstance(status, dict) or type(status.get("pid")) is not int or status["pid"] != pid or pid <= 0:
            return "unknown"
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return "inactive"
        current = process_start_identity(pid)
        if current is None or status.get("process_start") != current:
            return "unknown"
        state = status.get("state")
        return {"running": "active", "starting": "activating", "failed": "failed"}.get(state, "unknown") if isinstance(state, str) else "unknown"
    except (OSError, ValueError, UnicodeError, OverflowError):
        return "unknown"


def self_evaluate() -> dict[str, object]:
    """Metadata only: no host inspection, process spawn, file or model IO."""
    return {
        "module": "host_platform",
        "domain": "read-only Linux/macOS host observations and explicit unsupported platform refusal",
        "current_version": "1: libproc birth identity, sysctl/vm_stat memory, bound local pid/status files",
        "known_limitations": [
            "No macOS replacement for bwrap, seccomp, privileged sysmaint or systemd-run is promised.",
            "Darwin available memory is a conservative free+inactive+speculative page estimate, not Linux MemAvailable.",
            "Service state requires matching pid and process_start in status JSON; missing or ambiguous data is unknown.",
            "A matching live PID is not an application-level health check.",
        ],
        "improvement_directions": ["Independently validate sandbox alternatives before enabling macOS execution."],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
    }
