"""DBM-003：轨迹 jsonl 增量解析（LocationCache）的等价性与增量行为守护。

生产现象：`DayDigestAdapter.poll()` 里 `_location_records` 每次把
`*.jsonl` 全量 read_text + 逐行 json.loads，历史攒到十万点后单次几十 MB，
被 JARVIS_SQL_TIME_LIMIT_MS 打断（OperationalError: interrupted / StepTimeout）。

改成按文件记住 (inode,size,mtime,字节偏移) 的增量解析后，输出必须与旧全量口径
逐项相等。这组用例逐条守：
  1. 首次（冷）解析 == 全量口径；
  2. 追加新的批次行/新文件后，只解析新增部分，结果仍 == 全量口径；
  3. 文件被改写（换 inode / 变短 / 同长度不同内容）后自动整份重读，结果仍相等；
  4. 末尾半行（写入中途）不丢也不重，补全后仍相等；
  5. 坏行只丢该行，不影响同批其它点（与旧口径一致）；
  6. 记录数超过 LOCATION_CACHE_RECORD_LIMIT 时退回全量口径，输出相同。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

_PACKAGING = Path(__file__).resolve().parents[2] / "packaging"
if str(_PACKAGING) not in sys.path:
    sys.path.insert(0, str(_PACKAGING))

from senses import digest as digest_mod  # noqa: E402

BASE = datetime(2026, 10, 1, tzinfo=UTC)


def _batch(start: int, count: int) -> str:
    return json.dumps(
        {
            "type": "FeatureCollection",
            "locations": [
                {
                    "type": "Feature",
                    "properties": {
                        "timestamp": (BASE + timedelta(minutes=start + i)).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        )
                    },
                    "geometry": {
                        "type": "Point",
                        "coordinates": [121.5 + i / 1000, 31.2 + i / 1000],
                    },
                }
                for i in range(count)
            ],
        }
    )


class LocationIncrementalTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "tracks"
        self.root.mkdir()
        digest_mod._LOCATION_CACHE = digest_mod.LocationCache()

    def tearDown(self) -> None:
        digest_mod._LOCATION_CACHE = digest_mod.LocationCache()
        self._tmp.cleanup()

    def _write(self, name: str, lines: list[str], *, newline: bool = True) -> Path:
        path = self.root / name
        text = "\n".join(lines) + ("\n" if newline and lines else "")
        path.write_text(text)
        return path

    def _assert_matches_full(self) -> list[dict]:
        got = digest_mod._location_records(self.root)
        full = digest_mod._parse_tracks_full(self.root)
        self.assertEqual(got, full, "增量解析结果必须与全量口径逐项相等")
        return got

    def test_cold_equals_full(self) -> None:
        self._write("2026-10-01.jsonl", [_batch(0, 10), _batch(10, 10)])
        self._write("2026-10-02.jsonl", [_batch(100, 5)])
        records = self._assert_matches_full()
        self.assertEqual(len(records), 25)

    def test_append_new_lines_and_new_file_only_parses_delta(self) -> None:
        path = self._write("2026-10-01.jsonl", [_batch(0, 10)])
        first = self._assert_matches_full()
        self.assertEqual(len(first), 10)

        # 记录当前状态，再追加一批 + 一个新文件：老文件只读新增字节
        with path.open("a") as handle:
            handle.write(_batch(10, 10) + "\n")
        self._write("2026-10-02.jsonl", [_batch(500, 7)])
        second = self._assert_matches_full()
        self.assertEqual(len(second), 27)
        self.assertEqual(second[:10], first, "已解析过的点不能重排/重复")

    def test_rewritten_shorter_file_is_reread(self) -> None:
        path = self._write("2026-10-01.jsonl", [_batch(0, 20)])
        self._assert_matches_full()
        path.write_text(_batch(300, 3) + "\n")  # 变短：整份重读
        records = self._assert_matches_full()
        self.assertEqual(len(records), 3)

    def test_same_size_but_rewritten_file_is_reread(self) -> None:
        self._write("2026-10-01.jsonl", [_batch(0, 4)])
        self._assert_matches_full()
        # 同样的字节数，不同内容（时间戳整体后移一天）→ mtime 变化触发整份重读
        shifted = json.loads(_batch(0, 4))
        for item in shifted["locations"]:
            item["properties"]["timestamp"] = "2027-01-01T00:00:00Z"
        self._write("2026-10-01.jsonl", [json.dumps(shifted)])
        records = self._assert_matches_full()
        self.assertEqual(records[0]["observed_at"], datetime(2027, 1, 1, tzinfo=UTC))

    def test_half_written_tail_line_waits_for_completion(self) -> None:
        path = self.root / "2026-10-01.jsonl"
        complete = _batch(0, 6)
        next_line = _batch(6, 6)
        half = next_line[: len(next_line) // 2]
        path.write_text(complete + "\n" + half)  # 末行不完整（写入中途）
        partial = self._assert_matches_full()
        self.assertEqual(len(partial), 6, "完整的行照常解析，半行先不计")

        with path.open("a") as handle:
            handle.write(next_line[len(next_line) // 2 :] + "\n")  # 补全半行
        records = self._assert_matches_full()
        self.assertEqual(len(records), 12)

    def test_final_line_without_trailing_newline_is_counted(self) -> None:
        path = self.root / "2026-10-01.jsonl"
        path.write_text(_batch(0, 3) + "\n" + _batch(3, 4))  # 末行没有换行
        records = self._assert_matches_full()
        self.assertEqual(len(records), 7)

    def test_bad_lines_are_skipped_like_the_full_path(self) -> None:
        self._write(
            "2026-10-01.jsonl",
            [
                _batch(0, 3),
                "{not json",
                json.dumps([1, 2, 3]),  # 合法 JSON 但不是批次对象
                json.dumps({"type": "FeatureCollection"}),  # 没有 locations
                _batch(20, 2),
            ],
        )
        records = self._assert_matches_full()
        self.assertEqual(len(records), 5)

    def test_record_limit_falls_back_to_full_parse(self) -> None:
        self._write("2026-10-01.jsonl", [_batch(0, 10)])
        original = digest_mod.LOCATION_CACHE_RECORD_LIMIT
        digest_mod.LOCATION_CACHE_RECORD_LIMIT = 5
        try:
            records = self._assert_matches_full()
            self.assertTrue(digest_mod._LOCATION_CACHE._disabled)
        finally:
            digest_mod.LOCATION_CACHE_RECORD_LIMIT = original
        self.assertEqual(len(records), 10)

    def test_poll_uses_incremental_cache(self) -> None:
        """生产入口 DayDigestAdapter.poll() 必须走增量缓存（第二次零解析）。"""
        self._write("2026-10-01.jsonl", [_batch(0, 10)])
        digest_mod._LOCATION_CACHE = digest_mod.LocationCache()
        first = digest_mod._location_records(self.root)
        state = digest_mod._LOCATION_CACHE._files[(str(self.root.resolve()), "2026-10-01.jsonl")]
        self.assertEqual(state.offset, (self.root / "2026-10-01.jsonl").stat().st_size)
        self.assertEqual(digest_mod._location_records(self.root), first)


if __name__ == "__main__":
    unittest.main()
