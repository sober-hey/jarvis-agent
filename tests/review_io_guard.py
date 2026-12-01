"""Best-effort test I/O guard, not a sandbox.

Ordinary Python children inherit sitecustomize + this audit hook, including when
Popen receives an explicit env. Proxy-aware non-Python children get dead loopback
proxies. Python -I/-S, native code, exec/spawn bypasses and uncooperative processes
can bypass this: use OS isolation for a security boundary. No process is killed.
The ledger stays active through pytest_sessionfinish, including background threads.
"""

import ipaddress
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

_lock = threading.RLock()
_records = []
_installed = False
_log = None
_original_popen_init = subprocess.Popen.__init__


def _local(host):
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    host = str(host)
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return host.lower().rstrip(".") == "localhost"


def _reason(event, args):
    if event == "open":
        raw = args[0]
        if isinstance(raw, (str, bytes)):
            path = Path(os.fsdecode(raw))
            if str(path).startswith("/etc/jarvis/") and path.suffix == ".key":
                return "production credential read forbidden in tests"
        return None
    host = None
    if event in {"socket.connect", "socket.sendto", "socket.sendmsg"}:
        sock, address = args[:2]
        if sock.family not in {socket.AF_INET, socket.AF_INET6}:
            return None
        # Connected UDP sendmsg uses None: its connect was already audited.
        if address is not None:
            host = address[0]
    # gethostbyname_ex emits the same CPython audit event as gethostbyname.
    elif event in {
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "socket.gethostbyname_ex",
        "socket.gethostbyaddr",
    }:
        host = args[0]
    if not _local(host):
        return f"external network forbidden in tests: {host}"
    return None


def _audit(event, args):
    reason = _reason(event, args)
    if reason is None:
        return
    entry = {"pid": os.getpid(), "event": event, "reason": reason}
    # Serialize the ledger write and append; no deactivation between test fixtures.
    with _lock:
        _records.append(entry)
        if _log is not None:
            fd = os.open(_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, (json.dumps(entry) + "\n").encode())
            finally:
                os.close(fd)
    raise AssertionError(reason)


def violations():
    with _lock:
        records = list(_records)
        if _log is not None and Path(_log).exists():
            # Child writes are one O_APPEND write each. Sessionfinish also checks
            # the file, so a child swallowing an exception cannot hide the event.
            records = [json.loads(line) for line in Path(_log).read_text().splitlines()]
        return records


def child_env(env=None):
    result = dict(os.environ if env is None else env)
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        result[key] = "http://127.0.0.1:9"
    for key in ("no_proxy", "NO_PROXY"):
        result[key] = "localhost,127.0.0.1,::1"
    bootstrap = str(Path(__file__).resolve().parent / "review_io_bootstrap")
    guard_dir = str(Path(__file__).resolve().parent)
    paths = [bootstrap, guard_dir]
    paths.extend(p for p in result.get("PYTHONPATH", "").split(os.pathsep) if p and p not in paths)
    result["PYTHONPATH"] = os.pathsep.join(paths)
    if _log is not None:
        # A distinct ledger is allowed only for deliberate nested guard probes.
        result.setdefault("JARVIS_TEST_IO_LOG", _log)
    return result


def _popen_init(self, *args, **kwargs):
    # env is positional argument 11 on the supported Popen API. Preserve callers
    # using positional env instead of passing it twice.
    args = list(args)
    if len(args) > 10:
        args[10] = child_env(args[10])
    else:
        kwargs["env"] = child_env(kwargs.get("env"))
    return _original_popen_init(self, *args, **kwargs)


def install(log_path=None):
    global _installed, _log
    with _lock:
        chosen = log_path or os.environ.get("JARVIS_TEST_IO_LOG")
        if chosen is not None:
            _log = str(chosen)
        if not _installed:
            sys.addaudithook(_audit)
            subprocess.Popen.__init__ = _popen_init
            _installed = True
        os.environ.update(child_env())
