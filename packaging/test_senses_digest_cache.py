"""Mac 感知摘要的解析缓存测试（2026-11-22）。

背景：每小时一个 ``mac-*.json``，永不过期，而 poll 每几秒就调一次 ``read_all``。
11-22 当天 1,023 次阶段超时里有 784 次死在 ``read_all``——把 15 秒的 poll 预算
全花在重读历史文件上。这里锁住修复后的行为：稳态只 stat 不解析，文件变了才重读。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from senses import digest as digest_module
from senses.digest import MacDigestAdapter


def digest_row(hour: int) -> dict:
    return {
        "schema": "mac_digest/1",
        "host": "mac",
        "start": f"2026-10-28T{hour:02d}:00:00+08:00",
        "end": f"2026-10-28T{hour + 1:02d}:00:00+08:00",
        "active_seconds": 3000,
        "afk_seconds": 600,
        "apps": [{"app": "Terminal", "seconds": 3000}],
        "categories": [],
        "web_domains": [],
        "voice": {"clips": 0, "seconds": 0, "snippets": []},
        "redaction": {"window_titles": "omitted", "urls": "domain_only"},
    }


class MacDigestCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory(prefix="macdigest-")
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.path = self.root / "mac-2026102808.json"
        self.path.write_text(json.dumps(digest_row(8)), encoding="utf-8")
        self.parses = 0
        self.original = json.loads

        def counting(text, *args, **kwargs):  # noqa: ANN001 - 测试替身
            self.parses += 1
            return self.original(text, *args, **kwargs)

        json.loads = counting
        self.addCleanup(setattr, json, "loads", self.original)

    def test_second_read_reuses_parsed_event(self) -> None:
        adapter = MacDigestAdapter(self.root)
        first = adapter.read_all()
        self.assertEqual(len(first), 1)
        self.assertEqual(self.parses, 1)
        second = adapter.read_all()
        self.assertEqual(len(second), 1)
        self.assertEqual(self.parses, 1, "文件没变就不该再解析")
        self.assertEqual(second[0].payload, first[0].payload)

    def test_touched_file_is_reparsed(self) -> None:
        adapter = MacDigestAdapter(self.root)
        adapter.read_all()
        row = digest_row(8)
        row["active_seconds"] = 1234
        self.path.write_text(json.dumps(row), encoding="utf-8")
        os.utime(self.path, (1, 1))
        events = adapter.read_all()
        self.assertEqual(self.parses, 2, "文件变了要重读")
        self.assertEqual(events[0].payload["active_seconds"], 1234)

    def test_bad_file_is_remembered_not_retried(self) -> None:
        bad = self.root / "mac-2026102809.json"
        bad.write_text("not json", encoding="utf-8")
        adapter = MacDigestAdapter(self.root)
        adapter.read_all()
        parses_before = self.parses
        adapter.read_all()
        self.assertEqual(self.parses, parses_before, "坏文件也不该每轮重解析")
        self.assertEqual(adapter.bad_files, 1)

    def test_vanished_file_drops_out_of_the_cache(self) -> None:
        adapter = MacDigestAdapter(self.root)
        adapter.read_all()
        self.path.unlink()
        self.assertEqual(adapter.read_all(), [])
        self.assertEqual(adapter._cache, {})

    def test_missing_directory_is_still_empty(self) -> None:
        adapter = MacDigestAdapter(self.root / "nope")
        self.assertEqual(adapter.read_all(), [])
        self.assertTrue(hasattr(digest_module, "MacDigestAdapter"))


if __name__ == "__main__":
    unittest.main()
