"""审计写入必须写全、必须落盘（审计 B2 finding 37）。"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import tool_policy


class AuditShortWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "audit.jsonl"
        self.log = tool_policy.AuditLog(self.path)

    def test_partial_writes_are_retried_until_the_line_is_complete(self) -> None:
        real_write = os.write

        def chunky(fd: int, data: bytes) -> int:
            # 每轮只写 5 字节，模拟短写
            return real_write(fd, bytes(data[:5]))

        with patch.object(tool_policy.os, "write", chunky):
            self.log.record("plan", decision="allow")

        line = self.path.read_text(encoding="utf-8").strip()
        self.assertIn("plan", line)
        self.assertTrue(line.endswith("}"), f"审计行被写断了: {line!r}")

    def test_zero_length_write_is_an_error_not_a_silent_success(self) -> None:
        with patch.object(tool_policy.os, "write", lambda fd, data: 0):
            with self.assertRaises(tool_policy.PolicyError):
                self.log.record("plan", decision="allow")

    def test_record_fsyncs_before_reporting_success(self) -> None:
        calls: list[int] = []
        real_fsync = os.fsync

        def spy(fd: int) -> None:
            calls.append(fd)
            real_fsync(fd)

        with patch.object(tool_policy.os, "fsync", spy):
            self.log.record("plan", decision="allow")
        self.assertTrue(calls, "记账成功前必须 fsync")


if __name__ == "__main__":
    unittest.main()
