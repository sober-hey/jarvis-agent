"""health_upload 的睡眠/站立小时投影（life-memory A 包 A4）。

上传里原来只把 quantity 记录投影进 senses 的 points；睡眠（类别记录）和站立
小时就只躺在 upload_records 里，健康日报读的 sleep 表永远是空的。这里守住：

 1. 一夜的 SleepAnalysis 记录汇总成 sleep 表一行（时长单位小时，与 HAE 导出
    一致），夜归属按 end_at 的上海日期；
 2. 重传同一批不再翻倍（整夜重算，幂等）；
 3. 站立小时（0/1 类别值）进 points。

Run from packaging/: python3 -m pytest test_health_upload_sleep.py -q
"""
from __future__ import annotations

import os
import sqlite3
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import health_upload as hu

SLEEP_TYPE = "HKCategoryTypeIdentifierSleepAnalysis"
STAND_TYPE = "HKCategoryTypeIdentifierAppleStandHour"
DEVICE = "phone-1"

# 生产 senses 健康库的 DDL（scripts/senses_hub/hub_lib.py SCHEMA 逐字）
SENSES_DDL = """
CREATE TABLE batches (
  file TEXT PRIMARY KEY, sha TEXT, received_at TEXT, n_metrics INTEGER, n_points INTEGER);
CREATE TABLE points (
  metric TEXT NOT NULL, ts TEXT NOT NULL, day TEXT NOT NULL,
  qty REAL, vmin REAL, vmax REAL, source TEXT,
  PRIMARY KEY (metric, ts));
CREATE INDEX points_day ON points(day, metric);
CREATE TABLE sleep (
  day TEXT PRIMARY KEY, sleep_start TEXT, sleep_end TEXT,
  total REAL, deep REAL, core REAL, rem REAL, awake REAL, in_bed REAL);
CREATE TABLE daily (
  day TEXT NOT NULL, metric TEXT NOT NULL, val REAL, val_min REAL, val_max REAL, n INTEGER,
  PRIMARY KEY (day, metric));
"""

# 一夜里的各段（相对夜起点的分钟数, 相对夜起点的结束分钟数, SleepAnalysis 值）
# 22:45 上床 -> 07:15 起床；值：0=inBed 1=asleepUnspecified 2=awake 3=core 4=deep 5=rem
NIGHT = (
    (0, 510, 0),      # inBed 8.5h
    (15, 135, 3),     # core 2.0h
    (135, 225, 4),    # deep 1.5h
    (225, 285, 5),    # rem 1.0h
    (285, 315, 1),    # asleepUnspecified 0.5h -> 并入 core
    (315, 330, 2),    # awake 0.25h
)


class SleepProjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory(prefix="health-sleep-")
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.db_path = root / "senses" / "health" / "health.db"
        self.db_path.parent.mkdir(mode=0o700, parents=True)
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.executescript(SENSES_DDL)
            conn.commit()
            conn.execute("PRAGMA journal_mode=WAL")
        finally:
            conn.close()
        os.chmod(self.db_path, 0o600)

        saved = {name: os.environ.get(name)
                 for name in ("JARVIS_WATCH_HEALTH_DB", "JARVIS_SENSES_HEALTH_DB")}
        self.addCleanup(lambda: [os.environ.pop(name, None) if value is None
                                else os.environ.__setitem__(name, value)
                                for name, value in saved.items()])
        os.environ.pop("JARVIS_WATCH_HEALTH_DB", None)
        os.environ["JARVIS_SENSES_HEALTH_DB"] = str(self.db_path)

        self.store = hu.HealthUpload(self.db_path)
        self.store.sync_status(DEVICE)      # 建表
        # 采集下限是首次建库的时刻；补传昨晚的历史就要把它往前挪。
        self._sql("UPDATE upload_owner_state SET collection_not_before=?",
                  (self.ms(self.now() - timedelta(days=3)),))
        # 夜的锚点：最近一次已经过去的 07:15（上海），整夜都在过去
        shanghai = self.now().astimezone(hu._SHANGHAI)
        anchor = shanghai.replace(hour=7, minute=15, second=0, microsecond=0)
        if anchor >= shanghai:
            anchor -= timedelta(days=1)
        self.night_day = anchor.date().isoformat()
        self.night_start = anchor - timedelta(minutes=510)

    # -- helpers ---------------------------------------------------------
    @staticmethod
    def now() -> datetime:
        return datetime.now(timezone.utc)

    @staticmethod
    def ms(moment: datetime) -> str:
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    def _sql(self, query: str, params: tuple[Any, ...] = ()) -> list[tuple]:
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        try:
            rows = conn.execute(query, params).fetchall()
            conn.commit()
            return rows
        finally:
            conn.close()

    def record(self, rtype: str, value: int, start: datetime, end: datetime) -> dict[str, Any]:
        return {"client_record_id": str(uuid.uuid4()), "type": rtype, "kind": "category",
                "value": value, "start_at": self.ms(start), "end_at": self.ms(end),
                "source": {"bundle_id": "com.example.healthkit.probe",
                           "device_ref": "probe-ref-9f3a"}}

    def night_records(self) -> list[dict[str, Any]]:
        return [self.record(SLEEP_TYPE, value,
                            self.night_start + timedelta(minutes=start),
                            self.night_start + timedelta(minutes=end))
                for start, end, value in NIGHT]

    def upload(self, records: list[dict[str, Any]]) -> dict[str, Any]:
        epoch = self.store.sync_status(DEVICE)["data_epoch"]
        envelope = {"schema_version": 1, "batch_id": str(uuid.uuid4()), "data_epoch": epoch,
                    "sent_at": self.ms(self.now()), "records": records}
        return self.store.upload(DEVICE, "phone", envelope)

    def sleep_row(self) -> tuple | None:
        rows = self._sql("SELECT day,sleep_start,sleep_end,total,deep,core,rem,awake,in_bed"
                         " FROM sleep WHERE day=?", (self.night_day,))
        return rows[0] if rows else None

    # -- 1 ---------------------------------------------------------------
    def test_one_night_lands_in_the_sleep_table(self) -> None:
        receipt = self.upload(self.night_records())
        self.assertEqual(receipt["accepted"], len(NIGHT), receipt)
        row = self.sleep_row()
        self.assertIsNotNone(row, "睡眠记录没有汇总进 sleep 表")
        day, start, end, total, deep, core, rem, awake, in_bed = row
        self.assertEqual(day, self.night_day)
        # 22:45 上床、07:15 起床（上海时间）
        self.assertTrue(start.endswith("+08:00"), start)
        self.assertEqual(start, (self.night_start).astimezone(hu._SHANGHAI)
                         .isoformat(timespec="seconds"))
        self.assertEqual(end, (self.night_start + timedelta(minutes=510))
                         .astimezone(hu._SHANGHAI).isoformat(timespec="seconds"))
        self.assertAlmostEqual(core, 2.5, places=3)      # 2.0 core + 0.5 unspecified
        self.assertAlmostEqual(deep, 1.5, places=3)
        self.assertAlmostEqual(rem, 1.0, places=3)
        self.assertAlmostEqual(awake, 0.25, places=3)
        self.assertAlmostEqual(in_bed, 8.5, places=3)
        self.assertAlmostEqual(total, 5.0, places=3)     # 睡着的时间

    def test_reupload_does_not_double_count(self) -> None:
        records = self.night_records()
        self.upload(records)
        first = self.sleep_row()
        # 同一批记录（client_record_id 也相同）、新的 batch_id 再传一次：
        # 全是重复，整夜重算一次，结果不变。
        again = self.upload(records)
        self.assertEqual(again["accepted"], 0, again)
        self.assertEqual(again["duplicates"], len(NIGHT), again)
        self.assertEqual(self.sleep_row(), first)

    def test_a_new_sleep_record_recomputes_the_whole_night(self) -> None:
        records = self.night_records()
        self.upload([record for record in records if record["value"] != 4])  # 先缺 deep 段
        before = self.sleep_row()
        self.assertIsNotNone(before)
        self.assertAlmostEqual(before[3], 3.5, places=3)     # core2.5 + rem1.0
        self.upload(records)                                 # 补上 deep 段（其余是重复）
        after = self.sleep_row()
        self.assertIsNotNone(after)
        self.assertAlmostEqual(after[3], 5.0, places=3)      # 整夜重算，不是相加
        self.assertAlmostEqual(after[4], 1.5, places=3)
        self.assertAlmostEqual(after[5], 2.5, places=3)

    def test_a_second_night_is_a_second_row(self) -> None:
        self.upload(self.night_records())
        previous = self.night_start - timedelta(days=1)   # 前一夜：整段都在过去
        self.upload([self.record(SLEEP_TYPE, 3, previous, previous + timedelta(hours=2))])
        rows = self._sql("SELECT day FROM sleep ORDER BY day")
        self.assertEqual(len(rows), 2, rows)

    # -- 2 ---------------------------------------------------------------
    def test_stand_hour_category_reaches_points(self) -> None:
        moment = self.night_start + timedelta(minutes=400)
        self.upload([self.record(STAND_TYPE, 1, moment, moment + timedelta(minutes=1))])
        rows = self._sql("SELECT metric,qty,source FROM points WHERE metric='apple_stand_hour'")
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0][1], 1.0)
        self.assertEqual(rows[0][2], "watch-upload:" + DEVICE)

    # -- 4 删除要连派生睡眠一起回收（复审阻断项 B3）----------------------
    def test_owner_deletion_removes_the_projected_sleep_row(self) -> None:
        self.upload(self.night_records())
        self.assertIsNotNone(self.sleep_row(), "前置：先要有一行睡眠")
        # 另一夜由别的来源（HAE 融合库）写进来的行，不该被我们删掉
        self._sql("INSERT INTO sleep(day,total) VALUES(?,?)", ("2026-01-02", 7.0))
        epoch = self.store.sync_status(DEVICE)["data_epoch"]
        body = {"schema_version": 1, "deletion_id": str(uuid.uuid4()),
                "scope": "owner", "expected_data_epoch": epoch}
        self.store.request_deletion(DEVICE, body)
        self.assertIsNone(self.sleep_row(), "删除健康数据后派生的睡眠行还在（B3）")
        self.assertEqual(
            self._sql("SELECT COUNT(*) FROM upload_sleep_nights")[0][0], 0,
            "夜标记没清掉，下次删除会误删别人的行")
        self.assertEqual(
            self._sql("SELECT COUNT(*) FROM sleep WHERE day=?", ("2026-01-02",))[0][0], 1,
            "不该删掉不是本次投影写的那一行")

    def test_foreign_night_is_never_overwritten(self) -> None:
        """观察项 O17：不是我们投影的夜，不许被一次上传覆盖。

        sleep 表没有 source 列；hub/HAE 已经写过的那一夜，手机再传同一夜不应改写它，
        否则一次健康补传会静默替换另一路来源的数据。
        """
        self._sql("INSERT INTO sleep(day,total,sleep_start,sleep_end)"
                  " VALUES(?,?,?,?)", (self.night_day, 6.5, "2026-01-01T23:00:00+08:00",
                                        "2026-01-02T05:30:00+08:00"))
        before = self._sql("SELECT total,sleep_start FROM sleep WHERE day=?", (self.night_day,))
        self.upload(self.night_records())
        after = self._sql("SELECT total,sleep_start FROM sleep WHERE day=?", (self.night_day,))
        self.assertEqual(after, before, "外来来源的睡眠行被手机上传覆盖了")
        self.assertEqual(self._sql("SELECT COUNT(*) FROM upload_sleep_nights")[0][0], 0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
