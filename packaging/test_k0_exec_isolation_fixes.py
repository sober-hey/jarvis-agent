"""K0 sandbox.exec 的三处修复测试（2026-11-22）。

对应「K0 命令通道只有 13% 成功率」里那 266 条失败的三个可修原因：

1. ``cwd="."`` 被 path guard 判成 ``path_escape``（48 条）——"." 就是作业自己的
   目录，结果里回显的 ``"cwd": "."`` 会被下一轮原样带回来，于是自锁；
2. 交付里只有 ``stdout`` 的路径与字节数、没有正文（红队因此拒了 110 条：「无法验证」）；
3. ``fork: Resource temporarily unavailable``（uid 进程表被挤爆，55 条）被当成
   命令失败上报——它是瞬时状态，等一会儿让位重跑就行。

全部用例走假后端 + 真子进程，不碰真沙箱、不连外网。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

SRC = str(Path(__file__).resolve().parent.parent / "src")
if sys.path[:1] != [SRC]:
    sys.path.insert(0, SRC)

import sys as _sys
import pathlib as _pathlib
_src = str(_pathlib.Path(__file__).resolve().parents[1] / "src")
while _src in _sys.path:
    _sys.path.remove(_src)
_sys.path.insert(0, _src)
_j = _sys.modules.get("jarvis")
if _j is not None and not hasattr(_j, "__path__"):
    del _sys.modules["jarvis"]

from jarvis.k0.tasks.handlers import sandbox_exec  # noqa: E402 - 先改 sys.path


class FakePrivate:
    """作业私有目录：只要存在性判断、路径换算与两个写接口。"""

    def __init__(self, root: Path) -> None:
        self.root = root

    def exists(self, rel: str) -> bool:
        return (self.root / rel).exists()

    def path_of(self, rel: str) -> str:
        return str(self.root / rel)

    def ensure_dir(self, rel: str) -> None:
        (self.root / rel).mkdir(parents=True, exist_ok=True)

    def write(self, rel: str, data: bytes, mode: str = "upsert") -> None:
        target = self.root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def full(self, rel: str) -> str:
        return str(self.root / rel)


class FakeBackend:
    """最小沙箱后端：只记录被要求的 workdir，并返回我给的 argv。"""

    name = "fake"
    unenforced_limits: tuple[str, ...] = ()

    def __init__(self, argv: list[str]) -> None:
        self.argv = argv
        self.calls: list[dict[str, object]] = []

    def available(self) -> bool:
        return True

    def command(self, argv, **kwargs):  # noqa: ANN001 - 测试替身
        self.calls.append({"argv": list(argv), **kwargs})
        return list(self.argv)


class FakeContext:
    def __init__(self, job_dir: Path, argv: list[str], *, network: bool = False) -> None:
        self.params = {"argv": argv, "cwd": params_cwd(argv)}
        self.job_dir = job_dir
        self.private = FakePrivate(job_dir)
        self.network = network
        self.max_output_bytes = 65536
        self.marked = 0

    def remaining(self) -> float:
        return 30.0

    def mark_effect(self) -> None:
        self.marked += 1

    def check_cancel(self) -> bool:
        return False


def params_cwd(argv: list[str]) -> str:
    """argv 里用 ``cwd=...`` 传 cwd 便于同一夹具复用。"""
    for item in argv:
        if item.startswith("cwd="):
            return item.split("=", 1)[1]
    return ""


def run_case(argv: list[str], *, command: list[str], network: bool = False):
    folder = tempfile.TemporaryDirectory(prefix="k0exec-test-")
    job_dir = Path(folder.name)
    context = FakeContext(job_dir, argv, network=network)
    backend = FakeBackend(command)
    context.sandbox = backend
    try:
        result = sandbox_exec.run(context)
    finally:
        folder.cleanup()
    return result, backend


class CwdDotTests(unittest.TestCase):
    """"." = 作业自己的目录，不是越界。"""

    def test_dot_cwd_runs_in_the_job_dir(self) -> None:
        result, backend = run_case(["cwd=."], command=["/bin/sh", "-c", "printf hi"])
        self.assertEqual(
            os.path.realpath(str(backend.calls[0]["workdir"])),
            os.path.realpath(str(backend.calls[0]["bind_dir"])),
        )
        # 回显仍是 "."，保持上一轮调用方看到的形状
        self.assertEqual(result.result["cwd"], ".")

    def test_dot_slash_prefix_is_normalised(self) -> None:
        _result, backend = run_case(["cwd=./"], command=["/bin/sh", "-c", "printf hi"])
        self.assertEqual(
            os.path.realpath(str(backend.calls[0]["workdir"])),
            os.path.realpath(str(backend.calls[0]["bind_dir"])),
        )

    def test_real_traversal_is_still_refused(self) -> None:
        with self.assertRaises(Exception) as caught:
            run_case(["cwd=../"], command=["/bin/sh", "-c", "printf hi"])
        self.assertIn("cwd", str(caught.exception).lower())


class StdoutTextTests(unittest.TestCase):
    """交付里必须带正文，否则复核无法验证。"""

    def test_stdout_text_is_included(self) -> None:
        result, _backend = run_case([], command=["/bin/sh", "-c", "printf 'hello-jarvis'"])
        stdout = result.result["stdout"]
        self.assertEqual(stdout["text"], "hello-jarvis")
        self.assertEqual(stdout["bytes"], len("hello-jarvis"))
        self.assertTrue(stdout["rel"].endswith("stdout.txt"))

    def test_stderr_text_is_included_and_bounded(self) -> None:
        result, _backend = run_case([], command=["/bin/sh", "-c", "printf '%0.sx' $(seq 1 4000) >&2"])
        stderr = result.result["stderr"]
        self.assertTrue(stderr["text"])
        self.assertLessEqual(len(stderr["text"]), sandbox_exec.STDERR_EXCERPT_CHARS)

    def test_excerpt_handles_broken_utf8(self) -> None:
        self.assertEqual(sandbox_exec._excerpt(b"", 10), "")
        self.assertTrue(sandbox_exec._excerpt(b"\xff\xfe", 10))


class ForkRetryTests(unittest.TestCase):
    """进程表被挤爆是瞬时的：等一会儿重跑，别当命令失败。"""

    def test_fork_exhaustion_is_retried_then_succeeds(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="k0fork-")
        icky = Path(folder.name) / "attempts"
        script = (
            f"if [ -f {icky} ]; then printf done; else : > {icky}; "
            "printf 'sh: fork: Resource temporarily unavailable' >&2; exit 128; fi"
        )
        try:
            result, backend = run_case([], command=["/bin/sh", "-c", script])
            self.assertTrue(icky.exists(), "应当真的重跑过")
            self.assertEqual(result.result["exit_code"], 0)
            self.assertEqual(result.result["stdout"]["text"], "done")
            self.assertEqual(len(backend.calls), 1, "后端只被调用一次，重试在 handler 内部")
        finally:
            folder.cleanup()

    def test_fork_predicate_is_specific(self) -> None:
        exhausted = b"sh: fork: Resource temporarily unavailable"
        self.assertTrue(sandbox_exec._fork_exhausted(128, "", b"", exhausted))
        self.assertFalse(sandbox_exec._fork_exhausted(0, "", b"", exhausted), "成功不算")
        self.assertFalse(sandbox_exec._fork_exhausted(128, "timeout", b"", exhausted), "超时不算")
        self.assertFalse(
            sandbox_exec._fork_exhausted(128, "", b"output", exhausted), "已经出过输出就不算"
        )


if __name__ == "__main__":
    unittest.main()
