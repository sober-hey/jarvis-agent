"""A backend that cannot honour the requested limits must reject cleanly."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

# 本文件在 packaging/ 下，但测的是内核包 src/jarvis/k0。G1-c 用 PYTHONPATH=packaging:src:.，
# 此时 `jarvis` 会解析到 packaging/jarvis.py（产品 CLI，一个模块）→ `jarvis.k0` 不存在，
# 整个文件收集期就 ModuleNotFoundError。把 src 顶到最前面才能拿到内核包。
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jarvis.k0.tasks.errors import TaskRejected  # noqa: E402 - after sys.path bootstrap

from jarvis.k0.tasks.handlers import sandbox_exec  # noqa: E402 - after sys.path bootstrap


class _RefusingBackend:
    name = "seatbelt-fixture"

    def available(self) -> bool:
        return True

    def privilege_mode(self, run_as_uid):
        return "already-nonroot"

    def command(self, argv, *, bind_dir, workdir, network, cpu_s, memory_mb, procs, fsize_bytes, **_):
        raise RuntimeError("seatbelt cannot enforce memory/process/file-size limits")


class RejectionMappingTests(unittest.TestCase):
    def test_unenforceable_limits_become_isolation_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as job_dir:
            context = SimpleNamespace(
                params={"argv": ["echo", "hi"], "cwd": "", "stdin": ""},
                sandbox=_RefusingBackend(),
                job_dir=Path(job_dir),
                network=False,
                max_output_bytes=64 * 1024,
                timeout_s=10.0,
                remaining=lambda: 9.5,
                private=SimpleNamespace(exists=lambda rel: False, path_of=lambda rel: job_dir),
            )
            with self.assertRaises(TaskRejected) as raised:
                sandbox_exec.run(context)
        self.assertEqual(raised.exception.code, "isolation_unavailable")
        self.assertIn("seatbelt-fixture", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
