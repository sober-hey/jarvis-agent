"""Negative controls for the suite-wide review I/O guard (no real egress)."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "operation",
    [
        "socket.getaddrinfo('api.deepseek.com', 443)",
        "socket.getaddrinfo('77api.example', 443)",
        "socket.socket().connect(('203.0.113.5', 443))",
    ],
)
def test_external_review_io_fails_even_if_caller_swallows(tmp_path, operation):
    guard = Path(__file__).parents[1] / "conftest.py"
    code = (
        "import importlib.util,socket\n"
        f"spec=importlib.util.spec_from_file_location('guard', {str(guard)!r})\n"
        "guard=importlib.util.module_from_spec(spec); spec.loader.exec_module(guard)\n"
        "try:\n"
        f"    {operation}\n"
        "except AssertionError as exc:\n"
        "    print(str(exc))\n"
        "else:\n"
        "    raise SystemExit('guard did not block')\n"
        "assert len(guard._guard.violations())==1, guard._guard.violations()\n"
    )
    result, log = isolated_python(tmp_path, code)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "external network forbidden in tests:" in result.stdout


GUARD_DIR = Path(__file__).parents[1]


def isolated_python(tmp_path, code):
    """Keep intentional child violations out of the enclosing pytest ledger."""
    import os

    log = tmp_path / "probe.jsonl"
    env = dict(os.environ, JARVIS_TEST_IO_LOG=str(log))
    env["PYTHONPATH"] = str(GUARD_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=20
    )
    return result, log


@pytest.mark.parametrize(
    "operation",
    [
        "socket.gethostbyname('dns.invalid')",
        "socket.gethostbyname_ex('dns.invalid')",
        "socket.gethostbyaddr('203.0.113.5')",
        "socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b'x', ('203.0.113.5', 9))",
        "getattr(socket.socket(socket.AF_INET, socket.SOCK_DGRAM), 'sendmsg')([b'x'], [], 0, ('203.0.113.5', 9))",
    ],
)
def test_dns_and_datagram_audit_blocks_and_records(tmp_path, operation):
    import json

    if "sendmsg" in operation and not hasattr(__import__("socket").socket, "sendmsg"):
        pytest.skip("sendmsg unavailable")
    result, log = isolated_python(
        tmp_path,
        "import socket\ntry:\n    "
        + operation
        + '\nexcept AssertionError as exc:\n    print(exc)\nelse:\n    raise SystemExit("unblocked")\n',
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "external network forbidden in tests:" in result.stdout
    entries = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(entries) == 1
    assert entries[0]["event"].startswith("socket.")


def test_python_grandchild_with_explicit_env_is_guarded(tmp_path):
    import json

    child = (
        'import socket\ntry:\n socket.gethostbyname("child.invalid")\n'
        'except AssertionError:\n pass\nelse:\n raise SystemExit("unblocked")\n'
    )
    result, log = isolated_python(
        tmp_path,
        "import os,subprocess,sys\n"
        'for key in ("http_proxy","https_proxy","HTTP_PROXY","HTTPS_PROXY"):\n'
        ' assert os.environ[key] == "http://127.0.0.1:9"\n'
        'assert os.environ["NO_PROXY"] == "localhost,127.0.0.1,::1"\n'
        f'p=subprocess.run([sys.executable,"-c",{child!r}], env={{"PATH":os.defpath}})\n'
        "assert p.returncode == 0\n",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert len([json.loads(line) for line in log.read_text().splitlines()]) == 1


def test_non_python_children_receive_dead_proxies_with_explicit_env(tmp_path):
    result, log = isolated_python(
        tmp_path,
        "import subprocess\n"
        'p=subprocess.run(["/bin/sh","-c",'
        '\'test "$http_proxy" = http://127.0.0.1:9 && '
        'test "$HTTPS_PROXY" = http://127.0.0.1:9 && '
        'test "$no_proxy" = localhost,127.0.0.1,::1\'], env={})\n'
        "assert p.returncode == 0\n",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not log.exists() or not log.read_text()


@pytest.mark.parametrize("flag", ["-I", "-S"])
def test_python_isolation_flags_are_documented_audit_bypass(tmp_path, flag):
    # A synthetic event proves the limitation without allowing DNS/network I/O.
    child = (
        "import os,sys; "
        'assert os.environ["https_proxy"] == "http://127.0.0.1:9"; '
        'assert "review_io_guard" not in sys.modules; '
        'sys.audit("socket.gethostbyname", "bypass.invalid")'
    )
    result, log = isolated_python(
        tmp_path,
        "import subprocess,sys\n"
        f'p=subprocess.run([sys.executable,{flag!r},"-c",{child!r}])\n'
        "assert p.returncode == 0\n",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not log.exists() or not log.read_text()


def test_loopback_dns_and_unix_sockets_remain_available(tmp_path):
    result, log = isolated_python(
        tmp_path,
        "import socket\n"
        'assert socket.gethostbyname("localhost")\n'
        'socket.gethostbyname_ex("localhost")\n'
        'socket.gethostbyaddr("127.0.0.1")\n'
        'r=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); r.bind(("127.0.0.1",0))\n'
        "s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)\n"
        's.sendto(b"x",r.getsockname()); assert r.recv(1)==b"x"\n'
        'a,b=socket.socketpair(); a.send(b"x"); assert b.recv(1)==b"x"\n',
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not log.exists() or not log.read_text()


@pytest.mark.parametrize(
    "event,args",
    [
        ("socket.gethostbyname", '("negative.invalid",)'),
        ("socket.sendto", '(socket.socket(socket.AF_INET,socket.SOCK_DGRAM),("203.0.113.5",9))'),
    ],
)
def test_dns_datagram_negative_control_detects_missing_event(tmp_path, event, args):
    # Mutate only event classification, then require the unchanged fail-closed
    # oracle to fail. Invoke a synthetic audit event: never perform real egress.
    result, log = isolated_python(
        tmp_path,
        "import socket,review_io_guard as g\n"
        "original=g._reason\n"
        f"g._reason=lambda event,args: None if event=={event!r} else original(event,args)\n"
        "blocked=False\n"
        "try:\n"
        f" g._audit({event!r},{args})\n"
        "except AssertionError:\n blocked=True\n"
        'assert blocked, "negative control: missing event went undetected"\n',
    )
    assert result.returncode != 0
    assert "negative control: missing event went undetected" in result.stderr
    with (Path(__import__("os").environ["TMPDIR"]) / "guard-negative.log").open("a") as evidence:
        evidence.write(result.stderr)
    assert not log.exists() or not log.read_text()


def test_subprocess_negative_control_detects_proxy_scrubbing(tmp_path):
    result, log = isolated_python(
        tmp_path,
        "import os,subprocess,sys,review_io_guard as g\n"
        "# Mutate away env reinforcement; the ordinary-child oracle must fail.\n"
        "subprocess.Popen.__init__=g._original_popen_init\n"
        'p=subprocess.run([sys.executable,"-c",'
        "\"import os; assert os.environ.get('https_proxy') == 'http://127.0.0.1:9'\"],"
        'env={"PATH":os.defpath})\n'
        'assert p.returncode == 0, "negative control: child guard missing"\n',
    )
    assert result.returncode != 0
    assert "negative control: child guard missing" in result.stderr
    with (Path(__import__("os").environ["TMPDIR"]) / "guard-negative.log").open("a") as evidence:
        evidence.write(result.stderr)
    assert not log.exists() or not log.read_text()


@pytest.mark.parametrize(
    "disable_session_gate", [False, True], ids=["guard", "negative-control-no-session-gate"]
)
def test_session_keeps_background_violation_after_test_teardown(tmp_path, disable_session_gate):
    nested = tmp_path / "nested"
    nested.mkdir()
    conftest = (GUARD_DIR / "conftest.py").read_text()
    if disable_session_gate:
        conftest = conftest.replace(
            "    violations = _guard.violations()\n    if violations:",
            "    violations = []\n    if violations:",
        )
    (nested / "conftest.py").write_text(conftest)
    (nested / "test_late.py").write_text(
        "import socket,threading,pytest\n"
        "go=threading.Event(); done=threading.Event()\n"
        '@pytest.fixture(scope="session",autouse=True)\n'
        "def release_late():\n"
        " yield\n"
        " go.set(); assert done.wait(3)\n"
        "def test_late():\n"
        " def background():\n"
        "  go.wait()\n"
        '  try: socket.gethostbyname("late.invalid")\n'
        "  except AssertionError: pass\n"
        "  finally: done.set()\n"
        " threading.Thread(target=background,daemon=True).start()\n"
    )
    result, log = isolated_python(
        tmp_path,
        f'import pytest\nraise SystemExit(pytest.main(["-q", "-p", "no:cacheprovider", {str(nested)!r}]))\n',
    )
    assert log.read_text().count("late.invalid") == 1
    if disable_session_gate:
        # Negative control: removing only the session check makes the unchanged
        # fail-closed oracle fail (the intentional late event still exists).
        with pytest.raises(AssertionError):
            assert result.returncode == 1, result.stdout + result.stderr
        assert result.returncode == 0, result.stdout + result.stderr
        with (Path(__import__("os").environ["TMPDIR"]) / "guard-negative.log").open(
            "a"
        ) as evidence:
            evidence.write(
                "NEGATIVE no session gate: late violation exit=0\n" + result.stdout + result.stderr
            )
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        assert "forbidden test I/O" in result.stdout + result.stderr


def test_guard_documents_non_sandbox_boundaries():
    source = (GUARD_DIR / "review_io_guard.py").read_text()
    for boundary in ("-I", "-S", "non-Python", "not a sandbox"):
        assert boundary in source
