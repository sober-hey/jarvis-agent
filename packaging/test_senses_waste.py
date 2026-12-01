"""senses-waste：感知不得被重复投喂，且每轮要能按类别记账。

覆盖三件事：
1. 退避期内的感知不再进入提示（只等 next_at，不暂停整条思考链）；
2. 失败/投喂次数到上限的感知转终态（parked，保留数据与凭证），不再被选入；
3. turn-trace 新增 senses 字段（条数/类别/字节，不含原文），统计脚本能用它分摊。

负控见 docs/reports/SENSES_TOKEN_WASTE.md：撤掉 selectable_senses 的过滤、
或把 ModelOutcomeUnknown 重新计入 failures，本文件的对应测试必然变红。
"""

from __future__ import annotations

import importlib.util
import json
import unittest
import unittest.mock
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import chat_launcher
import turn_trace
from daemon_wiring import (
    PENDING_SENSE_LIMIT,
    SENSE_FAILURE_LIMIT,
    SENSE_FEED_LIMIT,
    UNKNOWN_OUTCOME_ERROR,
    FixtureModel,
    Wiring,
    is_channel_fault,
    sense_rows,
)
from evidence_support import private_scratch_base
from jarvis_daemon import CST
from senses import digest as digest_module
from senses.base import CursorStore
from senses.base import digest as digest_text
from senses.digest import (
    REPORT_DIRNAME,
    REPORT_MAX_REVISIONS,
    REPORT_SETTLE_SECONDS,
    DayDigestAdapter,
    DayReportStore,
    read_day_report,
)


def _load_report_script() -> Any:
    path = Path(__file__).resolve().parent.parent / "scripts" / "senses_token_report.py"
    spec = importlib.util.spec_from_file_location("senses_token_report_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DayReportTests(unittest.TestCase):
    """一天只定稿一次；补传才产生一条修订；定稿内容不进思考队列。"""

    DAY = "2026-10-27"

    def setUp(self) -> None:
        self.base = private_scratch_base()
        self.root = self.base / "senses"
        (self.root / "tracks").mkdir(parents=True)
        self.cursor = CursorStore(self.base / "cursor.db")
        self.addCleanup(lambda: self.cursor.connection.close())
        self.now = datetime(2026, 10, 30, 9, 0, tzinfo=CST).timestamp()
        self.write_day_points(self.DAY, [("09:00", 120.0, 30.0), ("09:05", 120.0001, 30.0)])
        self.adapter = DayDigestAdapter(self.root)
        self.adapter.reports.clock = lambda: self.now

    def write_day_points(self, day: str, points: list[tuple[str, float, float]]) -> None:
        body = {
            "locations": [
                {
                    "type": "Feature",
                    "properties": {"timestamp": f"{day}T{stamp}:00+08:00"},
                    "geometry": {"coordinates": [lon, lat]},
                }
                for stamp, lon, lat in points
            ]
        }
        (self.root / "tracks" / f"{day}.jsonl").write_text(
            json.dumps(body) + "\n", encoding="utf-8"
        )

    def append_stay(self, day: str) -> None:
        with (self.root / "tracks" / f"{day}.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "locations": [
                            {
                                "type": "Feature",
                                "properties": {"timestamp": f"{day}T15:00:00+08:00"},
                                "geometry": {"coordinates": [122.0, 32.0]},
                            },
                            {
                                "type": "Feature",
                                "properties": {"timestamp": f"{day}T15:05:00+08:00"},
                                "geometry": {"coordinates": [122.0001, 32.0]},
                            },
                        ]
                    }
                )
                + "\n"
            )

    def append_points(self, day: str, hour: int, lon: float) -> None:
        """Append a distinct two-point stay, so each call changes the input."""
        with (self.root / "tracks" / f"{day}.jsonl").open("a", encoding="utf-8") as handle:
            for minute in (0, 5):
                handle.write(
                    json.dumps(
                        {
                            "locations": [
                                {
                                    "type": "Feature",
                                    "properties": {
                                        "timestamp": f"{day}T{hour:02d}:{minute:02d}:00+08:00"
                                    },
                                    "geometry": {
                                        "coordinates": [lon + minute * 1e-4, 33.0]
                                    },
                                }
                            ]
                        }
                    )
                    + "\n"
                )

    def poll(self) -> list[Any]:
        return self.adapter.poll(self.cursor)

    def reports(self) -> list[Path]:
        return sorted((self.root / REPORT_DIRNAME).glob("*.json"))

    def test_same_day_is_finalized_once_across_many_refreshes(self) -> None:
        first = self.poll()
        self.assertEqual([event.kind for event in first], ["day_report_index"])
        self.assertTrue(str(first[0].payload["new"]).startswith(f"{self.DAY}@r1#"))

        for _ in range(5):
            self.now += 300
            self.assertEqual(self.poll(), [], "an unchanged day must not be re-emitted")
        self.assertEqual(len(self.reports()), 1)
        report = json.loads(self.reports()[0].read_text("utf-8"))
        self.assertEqual((report["day"], report["revision"], report["revised"]), (self.DAY, 1, False))
        self.assertEqual(report["content_sha256"], digest_text(report["text"]))
        self.assertTrue(report["text"])

    def test_backfill_produces_exactly_one_revision(self) -> None:
        self.poll()
        self.append_stay(self.DAY)
        # The input just changed: the settle window restarts, so a trickle of
        # new points during the night mints nothing.
        self.now += 60
        self.assertEqual(self.poll(), [])
        self.assertEqual(json.loads(self.reports()[0].read_text("utf-8"))["revision"], 1)

        # After the inputs have been quiet for the settle window, one revision
        # folds the late point in.
        self.now += int(REPORT_SETTLE_SECONDS) + 1
        events = self.poll()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, "day_report_index")
        self.assertTrue(str(events[0].payload["new"]).startswith(f"{self.DAY}@r2#"))

        report = read_day_report(self.root, self.DAY)
        assert report is not None
        self.assertEqual((report["revision"], report["revised"]), (2, True))
        self.assertEqual(report["content_sha256"], digest_text(report["text"]))
        self.assertGreater(len(report["text"]), 0)
        # The index event that carried it is recorded on the report.
        self.assertTrue(str(report["index_ident"]).startswith("index:"))

        # And it settles again: further polls of the same inputs stay silent.
        self.now += 600
        self.assertEqual(self.poll(), [])
        self.assertEqual(len(self.reports()), 1)

    def test_a_night_of_backfill_yields_one_record_not_a_revision_storm(self) -> None:
        """轨迹补传 8 小时、每 5 分钟一个点：只应产生一条记录。

        修复前 23:55 先定稿，之后每 30 分钟冷却一次，一夜能产生十几条修订与
        十几条索引事件。现在以"最后一次输入变化"为静默期起点，整夜只在数据
        静下来之后定稿一次。
        """
        day = self.DAY
        start = datetime(2026, 10, 28, 0, 1, tzinfo=CST)
        self.now = start.timestamp()
        self.assertEqual(self.poll(), [], "nothing is cut while the night is still moving")

        emitted: list[Any] = []
        stamp_base = datetime(2026, 10, 27, 0, 0, tzinfo=CST)
        for minute in range(5, 8 * 60 + 5, 5):
            # Late points for the finished day keep arriving during the night;
            # each one restarts the settle window.
            stamp = (stamp_base + timedelta(minutes=minute)).isoformat()
            with (self.root / "tracks" / f"{day}.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "locations": [
                                {
                                    "type": "Feature",
                                    "properties": {"timestamp": stamp},
                                    "geometry": {
                                        "coordinates": [120.0 + minute * 1e-4, 30.0 + minute * 1e-4]
                                    },
                                }
                            ]
                        }
                    )
                    + "\n"
                )
            self.now = start.timestamp() + minute * 60
            emitted.extend(self.poll())

        self.assertEqual(emitted, [], "each new point only restarts the settle window")
        self.assertEqual(self.reports(), [])

        self.now += int(REPORT_SETTLE_SECONDS) + 1
        settled = self.poll()
        self.assertEqual([event.kind for event in settled], ["day_report_index"])
        self.assertEqual(len(self.reports()), 1)
        report = read_day_report(self.root, day)
        assert report is not None
        self.assertEqual(report["revision"], 1)
        self.assertFalse(report["revised"])

    def test_revisions_are_capped_and_marked_while_data_is_still_arriving(self) -> None:
        self.poll()  # r1
        revisions = 1
        for hour in range(REPORT_MAX_REVISIONS):
            self.append_points(self.DAY, 10 + hour, 121.0 + hour * 0.01)
            # The daemon polls continuously: the change is observed now, and
            # only the following quiet window may act on it.
            self.assertEqual(self.poll(), [], "a fresh change is not cut immediately")
            self.now += int(REPORT_SETTLE_SECONDS) + 1
            self.assertEqual(len(self.poll()), 1)
            revisions += 1
        report = read_day_report(self.root, self.DAY)
        assert report is not None
        self.assertEqual(report["revision"], 1 + REPORT_MAX_REVISIONS)
        self.assertEqual(revisions, 1 + REPORT_MAX_REVISIONS)

        # Past the cap a further change is held, not re-cut; the report says why.
        self.append_points(self.DAY, 13, 122.0)
        self.assertEqual(self.poll(), [])
        self.now += int(REPORT_SETTLE_SECONDS) + 1
        self.assertEqual(self.poll(), [], "a capped day must not mint another revision")
        report = read_day_report(self.root, self.DAY)
        assert report is not None
        self.assertEqual(report["revision"], 1 + REPORT_MAX_REVISIONS)
        self.assertTrue(report["backfill_pending"])
        self.assertTrue(report["pending_input_sha256"])

        # Only a long quiet period turns the held change into one closing record.
        self.now += int(digest_module.REPORT_FINAL_SETTLE_SECONDS) + 1
        closing = self.poll()
        self.assertEqual(len(closing), 1)
        final = read_day_report(self.root, self.DAY)
        assert final is not None
        self.assertEqual(final["revision"], 2 + REPORT_MAX_REVISIONS)
        self.assertTrue(final["final"])
        self.assertFalse(final.get("backfill_pending", False))
        self.assertEqual(final["content_sha256"], digest_text(final["text"]))

    def test_final_report_never_mints_another_revision(self) -> None:
        """LOW：final 之后再补传、再静默 24h，修订号不变，只标 backfill_pending。"""
        self.poll()
        for n in range(REPORT_MAX_REVISIONS):
            self.append_points(self.DAY, 10 + n, 122.0 + n * 0.01)
            self.assertEqual(self.poll(), [], "a fresh change waits for its quiet window")
            self.now += int(REPORT_SETTLE_SECONDS) + 1
            self.assertEqual(len(self.poll()), 1)
        # Past the cap: the held change becomes exactly one closing record.
        self.append_stay(self.DAY)
        self.assertEqual(self.poll(), [])
        self.now += int(REPORT_SETTLE_SECONDS) + 1
        self.assertEqual(self.poll(), [], "a capped day holds its change")
        self.now += int(digest_module.REPORT_FINAL_SETTLE_SECONDS) + 1
        self.assertEqual(len(self.poll()), 1)
        final = read_day_report(self.root, self.DAY)
        assert final is not None
        self.assertTrue(final["final"])
        self.assertEqual(final["revision"], 2 + REPORT_MAX_REVISIONS)
        revision = final["revision"]

        # A later backfill after the closing record: marked, never re-cut.
        self.append_points(self.DAY, 20, 123.0)
        self.assertEqual(self.poll(), [])
        self.now += int(digest_module.REPORT_FINAL_SETTLE_SECONDS) + 1
        self.assertEqual(self.poll(), [], "a final day must not mint another revision")
        again = read_day_report(self.root, self.DAY)
        assert again is not None
        self.assertEqual(again["revision"], revision)
        self.assertTrue(again["final"])
        self.assertTrue(again["backfill_pending"])
        self.assertTrue(again["pending_input_sha256"])

        # And it stays that way on the next quiet window too.
        self.now += int(digest_module.REPORT_FINAL_SETTLE_SECONDS) + 1
        self.assertEqual(self.poll(), [])
        last = read_day_report(self.root, self.DAY)
        assert last is not None
        self.assertEqual(last["revision"], revision)

    def test_finalized_day_content_is_not_a_pending_perception(self) -> None:
        event = self.poll()[0]
        wiring = Wiring(
            chat_launcher.prepare_root(self.base / "data"),
            FixtureModel(),
            fixture=True,
            clock=lambda: self.now,
        )
        wiring.mind.ingest(
            "tool_result",
            {
                "daemon_event_id": "day-report-index",
                "sense_event": asdict(event),
                "timeline_id": wiring.timeline_id,
            },
            source=event.source,
        )
        pending = wiring.mind.context()["daemon_pending_senses"]
        kinds = [item["kind"] for item in pending]
        self.assertIn("day_report_index", kinds)
        self.assertNotIn("day_digest", kinds)
        report = read_day_report(self.root, self.DAY)
        assert report is not None
        self.assertNotIn(report["text"][:80], json.dumps(pending, ensure_ascii=False))

    def test_index_event_lost_to_a_crash_is_re_emitted(self) -> None:
        """定稿落盘后、索引事件发出前崩溃：重启后必须补发一次，且不重复。"""
        with unittest.mock.patch.object(
            DayDigestAdapter, "emit", side_effect=RuntimeError("crash before emit")
        ):
            with self.assertRaises(RuntimeError):
                self.poll()
        report = read_day_report(self.root, self.DAY)
        assert report is not None
        self.assertFalse(report.get("index_ident"), "the report exists but was never indexed")

        # Same inputs, so finalize() reports changed=False forever. Only the
        # recovery scan can notice the unindexed report.
        restarted = DayDigestAdapter(self.root)
        restarted.reports.clock = lambda: self.now
        events = restarted.poll(self.cursor)
        self.assertEqual([event.kind for event in events], ["day_report_index"])
        self.assertIn(f"{self.DAY}@r1", str(events[0].payload["new"]))
        marked = read_day_report(self.root, self.DAY)
        assert marked is not None
        self.assertTrue(str(marked["index_ident"]).startswith("index:"))

        # A later scan of an already-indexed report is silent (no duplicates).
        self.now += 60
        restarted.reports.clock = lambda: self.now
        restarted._last_index_scan = None
        self.assertEqual(restarted.poll(self.cursor), [])

    # -- negative controls -------------------------------------------------
    def test_negative_control_without_settle_window_a_trickle_mints_revisions(self) -> None:
        """把静默期撤成 0，60 秒后的补传立刻变成 r2 —— 静默期测试必然变红。"""
        with unittest.mock.patch.object(digest_module, "REPORT_SETTLE_SECONDS", 0.0):
            self.poll()
            self.append_stay(self.DAY)
            self.now += 60
            events = self.poll()
            self.assertEqual(len(events), 1)
            report = read_day_report(self.root, self.DAY)
            assert report is not None
            self.assertEqual(report["revision"], 2)

    def test_negative_control_without_input_hash_the_day_repeats(self) -> None:
        """撤掉输入指纹比较（同一份输入每次都当成新数据）→ 每轮都会重发。

        这正是修复前的行为：身份只由当轮重算的文本决定，没有"这份输入已经定稿
        过"的概念，所以每刷新一次就多一条感知。
        """
        original = DayReportStore.finalize
        calls = {"n": 0}

        def amnesiac(store: DayReportStore, day: str, **kwargs: Any) -> tuple[dict[str, Any], bool]:
            calls["n"] += 1
            kwargs["input_sha256"] = f"forced-{calls['n']}"
            return original(store, day, **kwargs)

        with unittest.mock.patch.object(DayReportStore, "finalize", amnesiac):
            self.poll()
            repeated = []
            for _ in range(3):
                self.now += 60
                repeated.append(self.poll())
        self.assertEqual([len(batch) for batch in repeated], [1, 1, 1])


class SenseWasteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = private_scratch_base()
        self.root = self.base / "data"
        self.root.mkdir(mode=0o700)
        self.now = datetime(2026, 10, 30, 9, 0, tzinfo=CST).timestamp()
        self.wiring = self.restart()

    def restart(self) -> Wiring:
        return Wiring(
            chat_launcher.prepare_root(self.root),
            FixtureModel(),
            fixture=True,
            clock=lambda: self.now,
        )

    # -- fixtures ---------------------------------------------------------
    def add_sense(
        self,
        key: str,
        *,
        source: str = "overland",
        kind: str = "location",
        summary: str = "synthetic perception",
        bulky: int = 0,
    ) -> str:
        entry = self.wiring.mind.ingest(
            "tool_result",
            {
                "daemon_event_id": key,
                "sense_event": {
                    "source": source,
                    "kind": kind,
                    "summary": summary,
                    "payload": {"synthetic": key, **({"note": "x" * bulky} if bulky else {})},
                },
            },
            source=source,
        )
        return str(entry["id"])

    def pending_ids(self) -> list[str]:
        return [str(row["id"]) for row in self.wiring.mind.context()["daemon_pending_senses"]]

    def retry_row(self, identity: str) -> tuple[Any, ...]:
        with self.wiring.connect() as db:
            row = db.execute(
                "SELECT failures,next_at,state,feeds,park_reason,solo FROM sense_retry"
                " WHERE event_id=?",
                (identity,),
            ).fetchone()
        self.assertIsNotNone(row, f"no sense_retry row for {identity}")
        assert row is not None
        return tuple(row)

    def assert_survives(self, identity: str) -> None:
        """The perception payload itself is never deleted, only retired."""
        self.assertIsNotNone(self.wiring.mind.store.get(identity))

    # -- 1. backoff -------------------------------------------------------
    def test_cooling_sense_is_not_offered_again(self) -> None:
        identity = self.add_sense("cool-1")
        self.assertEqual(self.pending_ids(), [identity])

        self.wiring.finish_round(
            self.wiring.mind.context()["daemon_pending_senses"],
            success=False,
            error_type="InvalidOrUnavailableThought:Envelope fields",
        )
        row = self.retry_row(identity)
        self.assertIsNotNone(row)
        self.assertEqual(row[0], 1)
        self.assertGreater(row[1], self.now)

        # The model must not see the same failed batch during its backoff...
        self.assertEqual(self.pending_ids(), [])
        # ...but it is still pending in mind.db: only the retry deadline hides it.
        self.assertEqual([r["id"] for r in sense_rows(self.wiring.mind.store, 8)], [identity])
        self.assert_survives(identity)

        # After next_at, the very same row is offered again (bounded retry).
        self.now += int(row[1] - self.now) + 1
        self.assertEqual(self.pending_ids(), [identity])

    def test_negative_control_without_retry_filter_the_sense_returns(self) -> None:
        """撤掉过滤（blocked_sense_ids 返回空）时，冷却中的感知立刻重新出现。"""
        identity = self.add_sense("cool-2")
        self.wiring.finish_round(
            self.wiring.mind.context()["daemon_pending_senses"], success=False, error_type="OSError"
        )
        self.assertEqual(self.pending_ids(), [])
        with unittest.mock.patch.object(self.wiring.mind, "blocked_senses", None):
            self.assertEqual(self.pending_ids(), [identity])

    # -- 2. failure limit -------------------------------------------------
    def test_failure_limit_parks_sense_and_stops_charging(self) -> None:
        identity = self.add_sense("poison-1")
        for _ in range(SENSE_FAILURE_LIMIT):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400  # past every backoff

        self.assertEqual(self.retry_row(identity)[2], "parked")
        self.assertEqual(self.pending_ids(), [])
        receipts = [
            r for r in self.wiring.mind.store.entries("daemon_sense_suspended")
            if r["payload"]["event_id"] == identity
        ]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["payload"]["reason"], "failure_limit")
        # Re-charging an already parked row (a stale selection from an older
        # build) must not add a second receipt or resurrect it.
        self.wiring.finish_round([{"id": identity}], success=False, error_type="OSError")
        self.assertEqual(self.retry_row(identity)[2], "parked")
        self.assertEqual(len(self.wiring.mind.store.entries("daemon_sense_suspended")), 1)
        self.assertEqual(self.pending_ids(), [])
        self.assert_survives(identity)

    def test_unknown_outcome_is_bounded_without_blaming_the_sense(self) -> None:
        identity = self.add_sense("unknown-1")
        for _ in range(SENSE_FEED_LIMIT):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type=UNKNOWN_OUTCOME_ERROR,
            )
            self.now += 400

        row = self.retry_row(identity)
        self.assertEqual(row[0], 0, "an unknown provider outcome is not the sense's failure")
        self.assertEqual(row[3], SENSE_FEED_LIMIT)
        self.assertEqual(row[2], "parked")
        receipts = [
            r for r in self.wiring.mind.store.entries("daemon_sense_suspended")
            if r["payload"]["event_id"] == identity
        ]
        self.assertEqual(receipts[0]["payload"]["reason"], "feed_limit")
        self.assertEqual(receipts[0]["payload"]["error_type"], UNKNOWN_OUTCOME_ERROR)

    def test_unknown_outcome_alone_never_reaches_the_failure_limit(self) -> None:
        """负控：把 ModelOutcomeUnknown 计入 failures 会让它在第 3 轮被当作毒数据封存。"""
        identity = self.add_sense("unknown-2")
        for _ in range(SENSE_FAILURE_LIMIT - 1):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type=UNKNOWN_OUTCOME_ERROR,
            )
            self.now += 400
        row = self.retry_row(identity)
        self.assertEqual(row[0], 0)
        self.assertEqual(row[2], "pending")
        self.assertEqual(self.pending_ids(), [identity])

    def test_compaction_keeps_backoff_and_does_not_resurface(self) -> None:
        """合并成 backlog_summary 时不能把退避重置成"新感知"。"""
        identity = self.add_sense("compact-1")
        self.wiring.finish_round(
            self.wiring.mind.context()["daemon_pending_senses"],
            success=False,
            error_type="InvalidOrUnavailableThought:Envelope fields",
        )
        first = self.retry_row(identity)
        self.assertEqual(first[0], 1)
        self.assertEqual(self.pending_ids(), [])

        for n in range(64):
            self.wiring.mind.ingest(
                "tool_result", {"daemon_event_id": f"bulk-{n}"}, source="overland"
            )
        self.wiring.compact_pending()

        summaries = [
            row
            for row in sense_rows(self.wiring.mind.store, 80)
            if row["payload"]["data"]["sense_event"].get("kind") == "backlog_summary"
        ]
        self.assertEqual(len(summaries), 1)
        inherited = self.retry_row(str(summaries[0]["id"]))
        self.assertEqual(inherited[0], 1)
        self.assertEqual(inherited[1], first[1])
        # The merged row inherits the cooldown, so it must not be offered now.
        self.assertEqual(self.pending_ids(), [])

    # -- 3. startup migration --------------------------------------------
    def _legacy_retry(
        self, identity: str, *, failures: int, reason: str, feeds: int = 0
    ) -> None:
        with self.wiring.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO sense_retry"
                "(event_id,failures,next_at,state,reason,feeds) VALUES(?,?,?,'pending',?,?)",
                (identity, failures, self.now - 1, reason, feeds),
            )

    def retry_row_for(self, wiring: Wiring, identity: str) -> tuple[Any, ...]:
        with wiring.connect() as db:
            row = db.execute(
                "SELECT failures,next_at,state,feeds FROM sense_retry WHERE event_id=?",
                (identity,),
            ).fetchone()
        self.assertIsNotNone(row, f"no sense_retry row for {identity}")
        assert row is not None
        return tuple(row)

    def legacy_upgrade(self, wiring: Wiring | None = None) -> None:
        """Put the database back in the state the upgrade migration exists for.

        ``retire_exhausted_senses`` is a one-shot migration (once_keys marker);
        the Wiring built by setUp() has already claimed it on the empty
        database. These tests inject rows that in production predate the new
        build, so the marker is cleared to simulate "first start after upgrade".
        """
        target = self.wiring if wiring is None else wiring
        # The marker lives in mind.db (daemon_reconcile_progress), the same table
        # checkpoint() writes; daemon.db has no such table.
        with target.mind.store.connection() as db:
            db.execute(
                "DELETE FROM daemon_reconcile_progress WHERE kind='sense_retry_retired_v1'"
            )

    def suspended(self, wiring: Wiring, identity: str) -> list[dict[str, Any]]:
        return [
            row["payload"]
            for row in wiring.mind.store.entries("daemon_sense_suspended")
            if row["payload"]["event_id"] == identity
        ]

    def test_retire_never_parks_legacy_unknown_outcome_records(self) -> None:
        """旧版 ModelOutcomeUnknown 的历史 failures 不是失败，迁移必须能重试。"""
        legacy = self.add_sense("legacy-unknown")
        poisoned = self.add_sense("legacy-poison")
        merged = self.add_sense("legacy-merged")
        self.wiring.mind.store.append(
            "daemon_sense_merged", {"event_id": merged, "summary_id": "summary-x"}, source="test"
        )
        self._legacy_retry(legacy, failures=SENSE_FAILURE_LIMIT, reason=UNKNOWN_OUTCOME_ERROR)
        self._legacy_retry(
            poisoned,
            failures=SENSE_FAILURE_LIMIT,
            reason="InvalidOrUnavailableThought:Envelope fields",
        )
        self._legacy_retry(merged, failures=SENSE_FAILURE_LIMIT, reason=UNKNOWN_OUTCOME_ERROR)

        self.legacy_upgrade()
        self.assertEqual(self.wiring.retire_exhausted_senses(), 2)
        self.assertEqual(self.wiring.retire_exhausted_senses(), 0)  # one-shot

        row = self.retry_row(legacy)
        self.assertEqual(row[0], 0, "historical unknown-outcome failures are not failures")
        self.assertEqual(row[2], "pending", "an unknown outcome must stay retryable")
        self.assertEqual(row[3], SENSE_FAILURE_LIMIT, "each past round was still a feed")
        self.assertEqual(self.pending_ids(), [legacy])
        self.assert_survives(legacy)

        self.assertEqual(self.retry_row(poisoned)[2], "parked")
        self.assertEqual(self.suspended(self.wiring, poisoned)[0]["reason"], "failure_limit")
        self.assert_survives(poisoned)

        # Already settled: completed bookkeeping, never a second receipt.
        self.assertEqual(self.retry_row(merged)[2], "completed")
        self.assertEqual(self.suspended(self.wiring, merged), [])
        accounting = self.wiring.queue_accounting()
        self.assertEqual(
            accounting["enqueued"],
            accounting["consumed"] + accounting["merged"] + accounting["suspended"] + accounting["pending"],
        )

        restarted = self.restart()
        self.assertEqual(
            [str(r["id"]) for r in restarted.mind.context()["daemon_pending_senses"]], [legacy]
        )
        self.assertEqual(restarted.retire_exhausted_senses(), 0)

    def test_retire_caps_converted_unknown_outcome_at_the_feed_limit(self) -> None:
        identity = self.add_sense("legacy-unknown-near-limit")
        self._legacy_retry(
            identity,
            failures=SENSE_FAILURE_LIMIT,
            feeds=SENSE_FEED_LIMIT - 2,
            reason=UNKNOWN_OUTCOME_ERROR,
        )
        self.legacy_upgrade()
        self.assertEqual(self.wiring.retire_exhausted_senses(), 1)
        row = self.retry_row(identity)
        self.assertEqual(row[0], 0)
        self.assertEqual(row[3], SENSE_FAILURE_LIMIT + SENSE_FEED_LIMIT - 2)
        self.assertEqual(row[2], "parked")
        receipt = self.suspended(self.wiring, identity)[0]
        self.assertEqual(receipt["reason"], "feed_limit")
        self.assertEqual(receipt["error_type"], UNKNOWN_OUTCOME_ERROR)

    def test_negative_control_treating_unknown_as_a_failure_parks_it(self) -> None:
        """负控：把 ModelOutcomeUnknown 当普通失败，legacy 行会立刻被 park。"""
        import daemon_wiring

        identity = self.add_sense("legacy-unknown-nc")
        self._legacy_retry(identity, failures=SENSE_FAILURE_LIMIT, reason=UNKNOWN_OUTCOME_ERROR)
        self.legacy_upgrade()
        with unittest.mock.patch.object(daemon_wiring, "UNKNOWN_OUTCOME_ERROR", "OtherBuild"):
            self.assertEqual(self.wiring.retire_exhausted_senses(), 1)
        self.assertEqual(self.retry_row(identity)[2], "parked")

    def test_negative_control_ignoring_receipts_parks_a_settled_row(self) -> None:
        """负控：不看 mind.db 凭证时，已合并结算的行会被误 park 并多写凭证。"""
        import daemon_wiring

        identity = self.add_sense("legacy-merged-nc")
        self.wiring.mind.store.append(
            "daemon_sense_merged", {"event_id": identity, "summary_id": "s"}, source="test"
        )
        self._legacy_retry(identity, failures=SENSE_FAILURE_LIMIT, reason="OSError")

        def no_receipts(store: Any, ids: list[str]) -> dict[str, str]:
            return {}

        self.legacy_upgrade()
        with unittest.mock.patch.object(daemon_wiring, "sense_receipt_categories", no_receipts):
            self.assertEqual(self.wiring.retire_exhausted_senses(), 1)
        self.assertEqual(self.retry_row(identity)[2], "parked")

    # -- 3b. two-database hand-off ---------------------------------------
    def _crash_before_retry_row(self, identity: str) -> None:
        """Walk a sense to the failure limit, then die after the receipt."""
        import sql_bounded_write

        for _ in range(SENSE_FAILURE_LIMIT - 1):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400
        original = sql_bounded_write.bounded_write

        def crash(db: Any, sql: str, params: tuple[Any, ...] = (), **kwargs: Any) -> Any:
            if kwargs.get("point") == "sense_retry.write":
                raise RuntimeError("synthetic crash between receipt and state")
            return original(db, sql, params, **kwargs)

        with unittest.mock.patch.object(sql_bounded_write, "bounded_write", crash):
            with self.assertRaises(RuntimeError):
                self.wiring.finish_round(
                    self.wiring.mind.context()["daemon_pending_senses"],
                    success=False,
                    error_type="InvalidOrUnavailableThought:Envelope fields",
                )

    def test_park_receipt_survives_a_crash_before_the_retry_row(self) -> None:
        identity = self.add_sense("crash-park")
        self._crash_before_retry_row(identity)

        # The torn state: the receipt landed, the retry row still says pending.
        self.assertEqual(len(self.suspended(self.wiring, identity)), 1)
        self.assertEqual(self.retry_row(identity)[2], "pending")
        self.assertEqual(self.pending_ids(), [], "the receipt alone already hides it")

        restarted = self.restart()
        self.assertEqual(self.retry_row_for(restarted, identity)[2], "parked")
        self.assertEqual(len(self.suspended(restarted, identity)), 1)
        self.assertEqual(
            [str(r["id"]) for r in restarted.mind.context()["daemon_pending_senses"]], []
        )

    def test_negative_control_without_repair_the_torn_row_stays_pending(self) -> None:
        """负控：关掉核对后，崩溃窗口里的行永远停在 pending（旧实现）。"""
        identity = self.add_sense("crash-park-nc")
        self._crash_before_retry_row(identity)
        with unittest.mock.patch.object(Wiring, "reconcile_sense_settlements", lambda self: {}), (
            unittest.mock.patch.object(Wiring, "retire_exhausted_senses", lambda self: 0)
        ):
            restarted = self.restart()
        self.assertEqual(self.retry_row_for(restarted, identity)[2], "pending")

    def test_parked_row_without_receipt_is_backfilled_once(self) -> None:
        """旧实现的另一种崩溃顺序：已 park 但没有凭证，启动时要补一条。"""
        identity = self.add_sense("legacy-parked-no-receipt")
        with self.wiring.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO sense_retry"
                "(event_id,failures,next_at,state,reason,feeds)"
                " VALUES(?,?,?,'parked','failure_limit',0)",
                (identity, SENSE_FAILURE_LIMIT, self.now - 1),
            )
        self.assertEqual(
            self.wiring.reconcile_sense_settlements(),
            {"parked": 0, "completed": 0, "receipts": 1, "reopened": 0, "labels": 0},
        )
        with self.wiring.connect() as db:
            label = db.execute(
                "SELECT park_reason FROM sense_retry WHERE event_id=?", (identity,)
            ).fetchone()
        self.assertEqual(label[0], "failure_limit", "the park budget is restored from the receipt")
        receipts = self.suspended(self.wiring, identity)
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["reason"], "failure_limit")
        self.assertEqual(self.retry_row(identity)[2], "parked")
        self.assertEqual(self.wiring.reconcile_sense_settlements()["receipts"], 0)
        self.assertEqual(self.pending_ids(), [])

    def test_negative_control_without_backfill_a_parked_row_has_no_receipt(self) -> None:
        """负控：不补凭证时，parked 行没有任何可审计的终态理由。"""
        identity = self.add_sense("legacy-parked-nc")
        with self.wiring.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO sense_retry"
                "(event_id,failures,next_at,state,reason,feeds)"
                " VALUES(?,?,?,'parked','failure_limit',0)",
                (identity, SENSE_FAILURE_LIMIT, self.now - 1),
            )
        with unittest.mock.patch.object(Wiring, "_park_sense", lambda *a, **k: None):
            repaired = self.wiring.reconcile_sense_settlements()
        self.assertEqual(repaired["receipts"], 1)
        self.assertEqual(self.suspended(self.wiring, identity), [])

    # -- 3b2. completed but not settled ----------------------------------
    def _torn_completed(self, identity: str) -> None:
        """Recreate the crash window: retry says completed, mind.db has no receipt."""
        with self.wiring.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO sense_retry"
                "(event_id,failures,next_at,state,reason,feeds)"
                " VALUES(?,0,?,'completed',NULL,0)",
                (identity, self.now + 3600),
            )

    def test_completed_without_a_receipt_is_never_silenced(self) -> None:
        """daemon.db 的 completed 不是结算凭证：既不能拦选取，也要在核对时恢复。"""
        identity = self.add_sense("torn-completed")
        self._torn_completed(identity)

        # Even before the restart, the label alone must not hide it.
        self.assertEqual(self.pending_ids(), [identity])

        restarted = self.restart()
        self.assertEqual(restarted.reconciled_senses["reopened"], 1)
        self.assertEqual(self.retry_row_for(restarted, identity)[2], "pending")
        self.assertEqual(
            [str(row["id"]) for row in restarted.mind.context()["daemon_pending_senses"]],
            [identity],
        )

        # And it can then be settled for real, with a receipt.
        restarted.mind.store.append(
            "daemon_sense_consumed", {"event_id": identity, "call_id": "call-1"}, source="test"
        )
        restarted.finish_round([{"id": identity}], success=True, error_type=None)
        self.assertEqual(self.retry_row_for(restarted, identity)[2], "completed")
        self.assertEqual(restarted.mind.context()["daemon_pending_senses"], [])

    def test_health_alert_completed_without_a_receipt_comes_back(self) -> None:
        """健康异常类感知同样不能被一个撕裂的 completed 永久静默。"""
        identity = self.add_sense(
            "torn-health",
            source="digest:health",
            kind="health_anomaly",
            summary="静息心率异常 120bpm",
        )
        self._torn_completed(identity)
        restarted = self.restart()
        self.assertEqual(restarted.reconciled_senses["reopened"], 1)
        self.assertEqual(
            [str(row["id"]) for row in restarted.mind.context()["daemon_pending_senses"]],
            [identity],
        )

    def test_success_round_never_completes_an_unreceipted_sense(self) -> None:
        """成功轮只结算 mind.db 有凭证的感知（提示里没它就不算读过）。"""
        identity = self.add_sense("unreceipted")
        self.wiring.finish_round(
            self.wiring.mind.context()["daemon_pending_senses"], success=True, error_type=None
        )
        self.assertEqual(self.retry_row(identity)[2], "pending")
        self.assertEqual(self.pending_ids(), [identity])

    def test_negative_control_completed_blocks_the_torn_sense(self) -> None:
        """负控：恢复旧过滤（completed 一律拦）时，这条感知永远不再出现。"""
        identity = self.add_sense("torn-completed-nc")
        self._torn_completed(identity)

        def old_filter(identities: list[str]) -> set[str]:
            placeholders = ",".join("?" for _ in identities)
            with self.wiring.connect() as db:
                rows = db.execute(
                    f"SELECT event_id FROM sense_retry WHERE event_id IN ({placeholders}) "
                    "AND (state!='pending' OR next_at>?)",
                    (*identities, self.now),
                ).fetchall()
            return {str(row[0]) for row in rows}

        with unittest.mock.patch.object(self.wiring.mind, "blocked_senses", old_filter):
            self.assertEqual(self.pending_ids(), [])

    # -- 3b3. channel faults and migration completeness -------------------
    def test_channel_faults_never_park_a_perception(self) -> None:
        self.assertTrue(is_channel_fault("OSError"))
        self.assertTrue(is_channel_fault("TimeoutError"))
        self.assertFalse(is_channel_fault("InvalidOrUnavailableThought:Envelope fields"))
        identity = self.add_sense(
            "health-channel", source="digest:health", kind="health_anomaly"
        )
        for _ in range(SENSE_FAILURE_LIMIT + 2):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type="OSError",
            )
            self.now += 400
        row = self.retry_row(identity)
        self.assertEqual(row[0], 0, "a transport fault is not the perception's failure")
        self.assertEqual(row[3], SENSE_FAILURE_LIMIT + 2)
        self.assertEqual(row[2], "pending")
        self.assertEqual(self.pending_ids(), [identity])

        import daemon_wiring

        with unittest.mock.patch.object(daemon_wiring, "is_channel_fault", lambda _e: False):
            for _ in range(SENSE_FAILURE_LIMIT):
                self.wiring.finish_round(
                    self.wiring.mind.context()["daemon_pending_senses"],
                    success=False,
                    error_type="OSError",
                )
                self.now += 400
        self.assertEqual(
            self.retry_row(identity)[2], "parked", "control: charging it as a failure parks it"
        )

    def test_partial_unknown_outcome_failures_are_migrated(self) -> None:
        """failures=1..2 的旧 ModelOutcomeUnknown 行也必须折算，否则会提前 park。"""
        identity = self.add_sense("legacy-unknown-2")
        self._legacy_retry(identity, failures=2, reason=UNKNOWN_OUTCOME_ERROR)
        self.legacy_upgrade()
        self.assertEqual(self.wiring.retire_exhausted_senses(), 0)
        row = self.retry_row(identity)
        self.assertEqual((row[0], row[3], row[2]), (0, 2, "pending"))

        self.wiring.finish_round(
            self.wiring.mind.context()["daemon_pending_senses"],
            success=False,
            error_type="InvalidOrUnavailableThought:Envelope fields",
        )
        self.assertEqual(self.retry_row(identity)[0], 1)
        self.assertEqual(self.retry_row(identity)[2], "pending")

    def test_negative_control_unmigrated_partial_failures_park_early(self) -> None:
        """负控：不折算时，2 次历史失败 + 1 次普通失败 = 3，立刻 park。"""
        identity = self.add_sense("legacy-unknown-2-nc")
        self._legacy_retry(identity, failures=2, reason=UNKNOWN_OUTCOME_ERROR)
        self.wiring.finish_round(
            self.wiring.mind.context()["daemon_pending_senses"],
            success=False,
            error_type="InvalidOrUnavailableThought:Envelope fields",
        )
        self.assertEqual(self.retry_row(identity)[2], "parked")

    def test_park_never_writes_a_second_receipt(self) -> None:
        identity = self.add_sense("dup-park")
        for _ in range(2):
            self.wiring._park_sense(
                identity,
                reason="failure_limit",
                error_type="InvalidOrUnavailableThought:x",
                failures=SENSE_FAILURE_LIMIT,
                feeds=0,
                already_settled=False,
            )
        self.assertEqual(len(self.suspended(self.wiring, identity)), 1)

    def test_settlement_lock_serialises_two_wirings(self) -> None:
        other = self.restart()
        with self.wiring.settlement_lock() as held:
            self.assertTrue(held)
            with other.settlement_lock() as second:
                self.assertFalse(second, "a concurrent writer must not backfill in parallel")
        with other.settlement_lock() as again:
            self.assertTrue(again)

    # -- 3c. byte budget for pending senses -------------------------------
    def raw_context(self) -> dict[str, Any]:
        """The UNBOUNDED daemon context, via the product's capture flag."""
        flag = self.root / "capture-requests.flag"
        flag.write_text("", encoding="utf-8")
        try:
            self.wiring.mind.context()
        finally:
            flag.unlink()
        lines = (self.root / "raw-context-capture.jsonl").read_text(encoding="utf-8").splitlines()
        return json.loads(lines[-1])["context"]

    def sense_cost(self, raw: dict[str, Any], identity: str) -> int:
        item = next(r for r in raw["daemon_pending_senses"] if r["id"] == identity)
        event = next(r for r in raw["events"] if r["id"] == identity)

        def size(value: Any) -> int:
            return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))

        return size(item) + size(event)

    def bulky_senses(self) -> tuple[list[str], list[str]]:
        # Health perceptions are ingested FIRST, so a plain newest-first queue
        # would drop them; priority must not depend on arrival order.
        health = [
            self.add_sense(
                f"health-{n}", source="digest:health", kind="health_hourly", bulky=400
            )
            for n in range(3)
        ]
        routine = [
            self.add_sense(f"day-{n}", source="digest:day", kind="day_digest", bulky=400)
            for n in range(5)
        ]
        return health, routine

    def test_byte_budget_keeps_health_senses_first_and_counts_the_rest(self) -> None:
        import inner_runtime

        health, routine = self.bulky_senses()
        raw = self.raw_context()
        # Priority order is already applied to the outgoing view: health first,
        # newest first inside each class.
        self.assertEqual([r["id"] for r in raw["daemon_pending_senses"]][:3], health[::-1])
        costs = {identity: self.sense_cost(raw, identity) for identity in health + routine}
        expected = health[::-1] + routine[::-1][:2]
        share = sum(costs[identity] for identity in expected) + 16
        with unittest.mock.patch.object(inner_runtime, "SENSE_CONTEXT_BYTES", share):
            context = self.wiring.mind.context()

        shown = [r["id"] for r in context["daemon_pending_senses"]]
        self.assertEqual(shown, expected, "health classes must win the byte share")
        self.assertEqual(context["context_omitted"]["daemon_pending_senses"], 3)
        self.assertEqual(
            context["daemon_pending_senses_note"], "另有 3 条未展开（digest:day 3）"
        )
        visible = {r["id"] for r in context["events"]}
        omitted = set(health + routine) - set(expected)
        for identity in omitted:
            self.assertNotIn(identity, visible, "an unshown sense must not keep its event row")

        # Feed accounting: only the senses that reached the prompt are charged.
        self.wiring.finish_round(
            context["daemon_pending_senses"],
            success=False,
            error_type="InvalidOrUnavailableThought:Envelope fields",
        )
        for identity in omitted:
            with self.wiring.connect() as db:
                row = db.execute(
                    "SELECT 1 FROM sense_retry WHERE event_id=?", (identity,)
                ).fetchone()
            self.assertIsNone(row, "an unshown sense must not consume its delivery budget")
        for identity in expected:
            self.assertEqual(self.retry_row(identity)[0], 1)
        # The omitted ones are still immediately selectable (no cooldown).
        self.assertEqual(set(self.pending_ids()), omitted)

    def test_negative_control_without_priority_health_senses_are_evicted(self) -> None:
        """负控：撤掉类别优先，共享字节预算只留下最新的日常摘要。"""
        import daemon_wiring
        import inner_runtime

        health, routine = self.bulky_senses()
        raw = self.raw_context()
        costs = {identity: self.sense_cost(raw, identity) for identity in health + routine}
        expected = health[::-1] + routine[::-1][:2]
        share = sum(costs[identity] for identity in expected) + 16

        def newest_only(item: dict[str, Any]) -> tuple[int, int]:
            return (0, 0)

        with unittest.mock.patch.object(daemon_wiring, "sense_context_priority", newest_only):
            with unittest.mock.patch.object(inner_runtime, "SENSE_CONTEXT_BYTES", share):
                context = self.wiring.mind.context()
        shown = {r["id"] for r in context["daemon_pending_senses"]}
        self.assertFalse(shown & set(health), "arrival order alone cannot keep health")
        self.assertEqual(len(shown), 5)

    def test_negative_control_zero_share_still_counts_the_dropped_batch(self) -> None:
        """负控（旧行为）：份额为 0 时整批感知先进提示，但至少留下计数与一行说明。"""
        import inner_runtime

        health, _routine = self.bulky_senses()
        with unittest.mock.patch.object(inner_runtime, "SENSE_CONTEXT_BYTES", 0):
            context = self.wiring.mind.context()
        self.assertEqual(context["daemon_pending_senses"], [])
        self.assertEqual(context["context_omitted"]["daemon_pending_senses"], 8)
        self.assertEqual(
            context["daemon_pending_senses_note"], "另有 8 条未展开（digest:day 5、digest:health 3）"
        )
        self.wiring.finish_round([], success=False, error_type="OSError")
        for identity in health:
            with self.wiring.connect() as db:
                row = db.execute(
                    "SELECT 1 FROM sense_retry WHERE event_id=?", (identity,)
                ).fetchone()
            self.assertIsNone(row)

    # -- 4. trace accounting ---------------------------------------------
    def _prompt_with_senses(self) -> str:
        return json.dumps(
            {
                "instructions": "synthetic",
                "daemon_pending_senses": [
                    {
                        "id": "evt-health",
                        "source": "health",
                        "kind": "heart_rate",
                        "payload": "SENSITIVE-PERCEPTION-TEXT",
                    },
                    {
                        "id": "evt-day",
                        "source": "digest:day",
                        "kind": "day_digest",
                        "payload": "SENSITIVE-PERCEPTION-TEXT",
                    },
                ],
                "events": [
                    {
                        "id": "evt-health",
                        "category": "event",
                        "payload": {"data": {"sense_event": {"summary": "SENSITIVE-PERCEPTION-TEXT"}}},
                    }
                ],
            },
            ensure_ascii=False,
        )

    def test_prompt_senses_counts_categories_and_never_copies_text(self) -> None:
        summary = turn_trace.prompt_senses(self._prompt_with_senses())
        self.assertIsNotNone(summary)
        assert summary is not None
        self.assertEqual(summary["count"], 2)
        self.assertEqual(summary["by_kind"], {"digest:day": 1, "health": 1})
        self.assertGreater(summary["bytes"], 0)
        self.assertEqual(sum(summary["by_kind_bytes"].values()), summary["bytes"])
        rendered = json.dumps(summary, ensure_ascii=False)
        self.assertNotIn("SENSITIVE-PERCEPTION-TEXT", rendered)
        self.assertNotIn("evt-health", rendered)

    def test_prompt_senses_ignores_non_daemon_prompts(self) -> None:
        self.assertIsNone(turn_trace.prompt_senses("谢谢你啦"))
        self.assertIsNone(turn_trace.prompt_senses(json.dumps({"instructions": "chat"})))
        self.assertIsNone(turn_trace.prompt_senses(None))

    def test_trace_record_carries_senses_in_shadow_mode(self) -> None:
        directory = self.root / turn_trace.RAW_CAPTURE_DIR_NAME
        directory.mkdir(mode=0o700, exist_ok=True)
        reference = "a" * 32
        (directory / f"{reference}.json").write_text(
            json.dumps(
                {
                    "phase": "inner",
                    "messages": [{"role": "user", "content": "synthetic"}],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 10},
                    "model": "fake-model",
                }
            ),
            encoding="utf-8",
        )
        written = chat_launcher._record_turn_traces(
            self.root,
            {"trace_ref": reference},
            "FAKE-KEY-NOT-IN-PAYLOAD",
            attempt_id="attempt-senses",
            route_id="route-1",
            persona_mode="inner",
            source_channel="daemon",
            prompt=self._prompt_with_senses(),
        )
        self.assertTrue(written)
        rows = [
            record
            for record in turn_trace._iter_raw(self.root)
            if record.get("attempt_id") == "attempt-senses"
        ]
        self.assertEqual(len(rows), 1)
        senses = rows[0]["senses"]
        self.assertEqual(senses["count"], 2)
        self.assertEqual(senses["by_kind"], {"digest:day": 1, "health": 1})
        self.assertNotIn("SENSITIVE-PERCEPTION-TEXT", json.dumps(rows[0], ensure_ascii=False))
        # A plain chat prompt gets no field at all: recorded, not asserted on a
        # hand-built dict.
        chat_reference = "b" * 32
        (directory / f"{chat_reference}.json").write_text(
            json.dumps(
                {
                    "phase": "inner",
                    "messages": [{"role": "user", "content": "谢谢"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 1},
                    "model": "fake-model",
                }
            ),
            encoding="utf-8",
        )
        self.assertTrue(
            chat_launcher._record_turn_traces(
                self.root,
                {"trace_ref": chat_reference},
                "FAKE-KEY-NOT-IN-PAYLOAD",
                attempt_id="attempt-chat",
                route_id="route-1",
                persona_mode="inner",
                source_channel="daemon",
                prompt="谢谢你啦",
            )
        )
        chat_rows = [
            record
            for record in turn_trace._iter_raw(self.root)
            if record.get("attempt_id") == "attempt-chat"
        ]
        self.assertEqual(len(chat_rows), 1)
        self.assertNotIn("senses", chat_rows[0])

    # -- 5. report script -------------------------------------------------
    def test_report_allocates_with_and_without_new_field(self) -> None:
        report_script = _load_report_script()
        rows = [
            {
                "id": "a",
                "ts": "2026-10-30T01:00:00+00:00",
                "phase": "inner",
                "usage": {"prompt_tokens": 1000, "completion_tokens": 0},
                "messages_bytes": 10000,
                "senses": {
                    "count": 2,
                    "by_kind": {"health": 1, "digest:day": 1},
                    "bytes": 2000,
                    "by_kind_bytes": {"health": 500, "digest:day": 1500},
                },
            },
            {
                "id": "b",
                "ts": "2026-10-30T02:00:00+00:00",
                "phase": "inner",
                "usage": {"prompt_tokens": 500, "completion_tokens": 0},
                "messages_bytes": 9000,
                "senses": {"count": 0, "by_kind": {}, "bytes": 0, "by_kind_bytes": {}},
            },
            {
                "id": "c",  # old record: no senses field
                "ts": "2026-10-30T03:00:00+00:00",
                "phase": "inner",
                "usage": {"prompt_tokens": 700, "completion_tokens": 0},
                "messages_bytes": 8000,
            },
        ]
        result = report_script.build_report(rows, phase="inner", since=None)
        by_category = {item["category"]: item for item in result["categories"]}
        self.assertEqual(by_category["health"]["est_prompt_tokens"], 50)  # 1000 x 0.2 x 0.25
        self.assertEqual(by_category["digest:day"]["est_prompt_tokens"], 150)  # 1000 x 0.2 x 0.75
        self.assertEqual(result["est_prompt_tokens_allocated"], 200)
        self.assertEqual(result["unaccounted"]["rounds"], 1)
        self.assertEqual(result["unaccounted"]["prompt_tokens"], 700)
        self.assertEqual(result["rounds_zero_sense_bytes"], 1)
        text = report_script.format_report(result)
        self.assertIn("估算", text)
        self.assertIn("未记账", text)

    # -- 6. 未发出的轮次、park 恢复、轮级退避 ------------------------------
    def test_undispatched_rounds_never_charge_a_sense(self) -> None:
        """HIGH：模型调用根本没发出时，13 轮也不许花掉投喂预算。

        旧实现把 ModelBudgetDeferred / NoThoughtCallDispatched 也算 feed，
        12 轮（约 23 分钟的退避序列）就把整批感知——含 digest:health 告警——
        永久 park，而模型一次都没读过它们。
        """
        identity = self.add_sense(
            "health-budget", source="digest:health", kind="health_anomaly"
        )
        for error_type in ("ModelBudgetDeferred", "NoThoughtCallDispatched"):
            for _ in range(SENSE_FEED_LIMIT + 2):
                self.wiring.finish_round(
                    self.wiring.mind.context()["daemon_pending_senses"],
                    success=False,
                    error_type=error_type,
                )
                self.now += 400
        with self.wiring.connect() as db:
            row = db.execute(
                "SELECT failures,feeds,state FROM sense_retry WHERE event_id=?", (identity,)
            ).fetchone()
        self.assertIsNone(row, "a round that never left must not even open a budget row")
        self.assertEqual(self.pending_ids(), [identity], "the health alert stays selectable")
        self.assertEqual(self.wiring.mind.store.entries("daemon_sense_suspended"), [])
        self.assertGreaterEqual(
            self.wiring.cognition_health()["consecutive_failures"], 3,
            "the rounds are recorded; only the charge is withheld",
        )

    def test_negative_control_charging_undispatched_rounds_parks_health(self) -> None:
        """负控：把未发出的轮次当失败，3 轮就把健康告警 park 掉（旧行为）。"""
        import daemon_wiring

        identity = self.add_sense(
            "health-budget-nc", source="digest:health", kind="health_anomaly"
        )
        with unittest.mock.patch.object(daemon_wiring, "is_undispatched", lambda _e: False):
            for _ in range(SENSE_FAILURE_LIMIT):
                self.wiring.finish_round(
                    self.wiring.mind.context()["daemon_pending_senses"],
                    success=False,
                    error_type="ModelBudgetDeferred",
                )
                self.now += 400
        self.assertEqual(self.retry_row(identity)[2], "parked")
        self.assertEqual(self.pending_ids(), [])

    def test_parked_health_perception_is_announced(self) -> None:
        """HIGH：健康/告警类被 park 时必须留下可见告警，而不是静默消失。"""
        health = self.add_sense(
            "park-alert", source="digest:health", kind="health_anomaly", summary="静息心率异常"
        )
        for _ in range(SENSE_FAILURE_LIMIT):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400
        routine = self.add_sense("park-quiet")
        for _ in range(SENSE_FAILURE_LIMIT):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400

        alarms = [
            row
            for row in self.wiring.mind.store.entries("event")
            if row["payload"].get("kind") == "daemon_sense_parked_alert"
        ]
        self.assertEqual(
            [row["payload"]["data"]["event_id"] for row in alarms],
            [health],
            "only the health/alert class raises an alarm",
        )
        self.assertEqual(alarms[0]["payload"]["data"]["reason"], "failure_limit")
        with self.wiring.connect() as db:
            logged = {
                json.loads(row[0])["event_id"]
                for row in db.execute("SELECT fields FROM log WHERE event='sense_parked'")
            }
        self.assertEqual(logged, {health, routine}, "every park is logged, health or not")

    def test_feed_limited_park_is_reopened_after_quarantine(self) -> None:
        """HIGH：投喂预算耗尽的 park 是隔离，不是无期；到期后凭凭证解封。"""
        import daemon_wiring

        identity = self.add_sense(
            "reopen-1", source="digest:health", kind="health_anomaly"
        )
        for _ in range(SENSE_FEED_LIMIT):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type=UNKNOWN_OUTCOME_ERROR,
            )
            self.now += 400
        self.assertEqual(self.retry_row(identity)[2], "parked")
        self.assertEqual(self.pending_ids(), [])

        # Inside the quarantine nothing is released, however often we scan.
        self.assertEqual(self.wiring.reopen_parked_senses(), 0)
        self.assertEqual(self.pending_ids(), [])

        self.now += int(daemon_wiring.SENSE_PARK_RECHECK_SECONDS) + 1
        self.assertEqual(self.wiring.reopen_parked_senses(), 1)
        row = self.retry_row(identity)
        self.assertEqual((row[0], row[3], row[2]), (0, 0, "pending"))
        self.assertEqual(self.pending_ids(), [identity], "the alert is readable again")
        vouchers = self.wiring.mind.store.entries("daemon_sense_reopened")
        self.assertEqual([v["payload"]["event_id"] for v in vouchers], [identity])
        self.assertEqual(vouchers[0]["payload"]["reopen"], 1)
        self.assertEqual(vouchers[0]["payload"]["feeds"], SENSE_FEED_LIMIT)
        # The park receipt is still in the ledger (append-only) and accounting
        # counts the event once, as pending.
        self.assertEqual(len(self.suspended(self.wiring, identity)), 1)
        accounting = self.wiring.queue_accounting()
        self.assertEqual((accounting["suspended"], accounting["pending"]), (0, 1))
        self.assertEqual(
            accounting["enqueued"],
            accounting["consumed"]
            + accounting["merged"]
            + accounting["suspended"]
            + accounting["pending"],
        )
        # A restart must not re-park a released event.
        restarted = self.restart()
        self.assertEqual(
            [str(r["id"]) for r in restarted.mind.context()["daemon_pending_senses"]],
            [identity],
        )

    def test_failure_limit_parks_and_reopens_are_bounded(self) -> None:
        """失败上限的 park 不重开；重开次数有上限，毒数据不会被无限放行。"""
        import daemon_wiring

        poison = self.add_sense("poison-reopen")
        for _ in range(SENSE_FAILURE_LIMIT):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400
        self.assertEqual(self.retry_row(poison)[2], "parked")
        self.now += int(daemon_wiring.SENSE_PARK_RECHECK_SECONDS) + 1
        self.assertEqual(self.wiring.reopen_parked_senses(), 0)

        # Delivery-budget park: released SENSE_REOPEN_LIMIT times, then closed.
        feeder = self.add_sense("reopen-cap")
        for cycle in range(daemon_wiring.SENSE_REOPEN_LIMIT + 1):
            for _ in range(SENSE_FEED_LIMIT):
                self.wiring.finish_round(
                    self.wiring.mind.context()["daemon_pending_senses"],
                    success=False,
                    error_type=UNKNOWN_OUTCOME_ERROR,
                )
                self.now += 400
            self.assertEqual(self.retry_row(feeder)[2], "parked", f"cycle {cycle}")
            self.now += int(daemon_wiring.SENSE_PARK_RECHECK_SECONDS) + 1
            expected = 1 if cycle < daemon_wiring.SENSE_REOPEN_LIMIT else 0
            self.assertEqual(self.wiring.reopen_parked_senses(), expected, f"cycle {cycle}")
        self.assertEqual(self.retry_row(feeder)[2], "parked")
        self.assertEqual(self.pending_ids(), [])

    def test_reopen_keeps_a_half_spent_failure_budget(self) -> None:
        """MEDIUM：重开 feed park 只免投喂预算，不能把真实失败清零。

        否则一条已有两次真实失败的毒批，可以借 feed_limit→重开 的循环每次都
        拿回完整失败预算，永远触发不了 failure_limit。
        """
        import daemon_wiring

        poison = self.add_sense("half-spent")
        # Two real rejections: the sense itself is suspect, budget half spent.
        for _ in range(SENSE_FAILURE_LIMIT - 1):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400
        row = self.retry_row(poison)
        self.assertEqual((row[0], row[3]), (SENSE_FAILURE_LIMIT - 1, SENSE_FAILURE_LIMIT - 1))

        # Then the channel goes dark until the delivery budget runs out.
        for _ in range(SENSE_FEED_LIMIT):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type=UNKNOWN_OUTCOME_ERROR,
            )
            self.now += 400
        row = self.retry_row(poison)
        self.assertEqual((row[2], row[0]), ("parked", SENSE_FAILURE_LIMIT - 1))
        receipts = self.suspended(self.wiring, poison)
        self.assertEqual(receipts[0]["reason"], "feed_limit")

        self.now += int(daemon_wiring.SENSE_PARK_RECHECK_SECONDS) + 1
        self.assertEqual(self.wiring.reopen_parked_senses(), 1)
        row = self.retry_row(poison)
        self.assertEqual(
            (row[0], row[3], row[2]),
            (SENSE_FAILURE_LIMIT - 1, 0, "pending"),
            "the delivery budget is forgiven, the real failures are not",
        )
        self.assertEqual(self.pending_ids(), [poison])

        # One more real rejection exhausts the failure budget it always had.
        self.wiring.finish_round(
            self.wiring.mind.context()["daemon_pending_senses"],
            success=False,
            error_type="InvalidOrUnavailableThought:Envelope fields",
        )
        self.assertEqual(self.retry_row(poison)[2], "parked")
        self.assertEqual(
            self.suspended(self.wiring, poison)[-1]["reason"], "failure_limit"
        )
        self.assertEqual(self.pending_ids(), [])

    def test_targeted_release_is_the_only_exit_from_a_failure_park(self) -> None:
        """MEDIUM：failure park 只能按 id 定向解封，force 不再顺手放回毒批。"""
        import daemon_wiring

        health = self.add_sense(
            "forced-health", source="digest:health", kind="health_anomaly", summary="血氧异常"
        )
        for _ in range(SENSE_FAILURE_LIMIT):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400
        self.assertEqual(self.retry_row(health)[2], "parked")
        self.assertEqual(self.suspended(self.wiring, health)[0]["reason"], "failure_limit")

        # Time alone never releases a failure park, however long the wait.
        self.now += 10 * int(daemon_wiring.SENSE_PARK_RECHECK_SECONDS)
        self.assertEqual(self.wiring.reopen_parked_senses(), 0)
        # force keeps its old meaning ("the channel is known good again") and
        # only ever sees feed parks: it must not put a rejected batch back.
        self.assertEqual(
            self.wiring.reopen_parked_senses(force=True), 0, "force only releases feed parks"
        )
        self.assertEqual(self.pending_ids(), [])

        # An unattributed release is refused outright.
        with self.assertRaises(ValueError):
            self.wiring.release_parked_senses([], actor="sir", reason="通道已恢复")
        with self.assertRaises(ValueError):
            self.wiring.release_parked_senses([health], actor="  ", reason="通道已恢复")
        with self.assertRaises(ValueError):
            self.wiring.release_parked_senses([health], actor="sir", reason="  ")

        # The operator can, for one named perception, and the voucher says who.
        self.assertEqual(
            self.wiring.release_parked_senses([health], actor="sir", reason="血氧异常需复验"),
            1,
        )
        row = self.retry_row(health)
        self.assertEqual((row[0], row[3], row[2]), (0, 0, "pending"))
        self.assertEqual(self.pending_ids(), [health])
        voucher = self.wiring.mind.store.entries("daemon_sense_reopened")[-1]["payload"]
        self.assertEqual(
            (
                voucher["reason"],
                voucher["scope"],
                voucher["park_reason"],
                voucher["forced"],
                voucher["actor"],
                voucher["justification"],
            ),
            ("operator", "operator", "failure_limit", True, "sir", "血氧异常需复验"),
        )
        self.assertEqual(voucher["failures"], SENSE_FAILURE_LIMIT)
        self.assertTrue(voucher["solo"], "a released alert is fed alone next round")

        # Releasing is bounded by its own budget.
        for cycle in range(daemon_wiring.SENSE_OPERATOR_RELEASE_LIMIT - 1):
            for _ in range(SENSE_FAILURE_LIMIT):
                self.wiring.finish_round(
                    self.wiring.mind.context()["daemon_pending_senses"],
                    success=False,
                    error_type="InvalidOrUnavailableThought:Envelope fields",
                )
                self.now += 400
            self.assertEqual(self.retry_row(health)[2], "parked", f"cycle {cycle}")
            self.assertEqual(
                self.wiring.release_parked_senses(
                    [health], actor="sir", reason=f"第 {cycle} 次复验"
                ),
                1,
                f"cycle {cycle}",
            )
        for _ in range(SENSE_FAILURE_LIMIT):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400
        self.assertEqual(self.retry_row(health)[2], "parked")
        self.assertEqual(
            self.wiring.release_parked_senses([health], actor="sir", reason="再来一次"),
            0,
            "the operator budget still holds",
        )
        self.assertEqual(self.retry_row(health)[2], "parked")
        self.assertEqual(self.pending_ids(), [])
        # Not silent: the refusal is announced, and the alarm is not a sense.
        denied = [
            row
            for row in self.wiring.mind.store.entries("event")
            if row["payload"].get("kind") == "daemon_sense_release_denied"
        ]
        self.assertEqual([row["payload"]["event_id"] for row in denied], [health])
        self.assertNotIn(str(denied[0]["id"]), self.pending_ids())
        self.assertNotIn(
            str(denied[0]["id"]), [str(r["id"]) for r in sense_rows(self.wiring.mind.store, 50)]
        )

    def test_release_is_targeted_and_leaves_the_poison_parked(self) -> None:
        """MEDIUM：定向解封只放被点名的那条，同批毒数据保持隔离。

        同批连坐是这条 bug 的核心：健康感知和毒数据一起 park，全量解封会把毒
        数据一起放回同一轮，健康告警随即再次被连坐。
        """
        health = self.add_sense(
            "target-health", source="digest:health", kind="health_anomaly", summary="血氧异常"
        )
        poison = self.add_sense("target-poison", source="digest:routine", kind="daily_digest")
        for _ in range(SENSE_FAILURE_LIMIT):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400
        self.assertEqual(
            (self.retry_row(health)[2], self.retry_row(poison)[2]), ("parked", "parked")
        )

        # Why a class-wide switch is not enough: the operator has to be able to
        # see which ids a class contains before naming one.
        listed = {row["event_id"]: row for row in self.wiring.parked_senses()}
        self.assertEqual(set(listed), {health, poison})
        self.assertEqual(listed[health]["park_reason"], "failure_limit")
        self.assertEqual(listed[health]["source"], "digest:health")
        self.assertEqual(listed[poison]["source"], "digest:routine")
        self.assertEqual(listed[health]["failures"], SENSE_FAILURE_LIMIT)

        self.assertEqual(
            self.wiring.release_parked_senses(
                [health], actor="sir", reason="同批连坐，先单独复验血氧"
            ),
            1,
        )
        self.assertEqual(self.pending_ids(), [health])
        self.assertEqual(self.retry_row(poison)[2], "parked", "the poison stays quarantined")
        self.assertEqual(self.retry_row(poison)[0], SENSE_FAILURE_LIMIT)

    def test_released_alert_is_fed_alone_for_one_round(self) -> None:
        """MEDIUM：解封后的健康告警单独投喂一轮，不与毒批同批。"""
        health = self.add_sense(
            "solo-health", source="digest:health", kind="health_anomaly", summary="血氧异常"
        )
        for _ in range(SENSE_FAILURE_LIMIT):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400
        # Two routine perceptions arrive while the alert is parked.
        first = self.add_sense("solo-routine-1", source="digest:routine", kind="daily_digest")
        second = self.add_sense("solo-routine-2", source="digest:routine", kind="daily_digest")
        self.assertEqual(set(self.pending_ids()), {first, second})

        self.assertEqual(
            self.wiring.release_parked_senses([health], actor="sir", reason="单独复验"), 1
        )
        self.assertEqual(self.pending_ids(), [health], "the released alert travels alone")

        # One dispatched round spends the solo request; the queue returns.
        self.wiring.finish_round(
            self.wiring.mind.context()["daemon_pending_senses"],
            success=False,
            error_type=UNKNOWN_OUTCOME_ERROR,
        )
        self.assertEqual(set(self.pending_ids()), {first, second})

    def test_released_alert_is_solo_even_behind_a_backlog_larger_than_the_window(self) -> None:
        """MEDIUM：solo 不能只在新感知窗口内生效，否则积压时告警又回毒批。

        解封一条被 park 的旧健康告警，然后涌入超过窗口（PENDING_SENSE_LIMIT +
        SENSE_SELECTION_OVERSCAN）的新感知。告警会被挤出 selectable_senses 的
        截断窗口；旧实现因此每轮都匹配不上 solo，保护等于失效，而因为它从未被
        派发，_book_round 也不会清掉 solo=1。
        """
        health = self.add_sense(
            "solo-backlog-health", source="digest:health", kind="health_anomaly", summary="血氧异常"
        )
        for _ in range(SENSE_FAILURE_LIMIT):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400
        self.assertEqual(self.retry_row(health)[2], "parked")

        # A backlog far beyond the selection window arrives while it is parked.
        backlog = [
            self.add_sense(f"solo-backlog-{index}", source="digest:routine", kind="daily_digest")
            for index in range(3 * PENDING_SENSE_LIMIT)
        ]
        self.assertEqual(
            self.wiring.release_parked_senses([health], actor="sir", reason="单独复验"), 1
        )
        self.assertEqual(self.wiring.solo_sense_id(), health)
        self.assertNotIn(
            health,
            [
                str(row["id"])
                for row in self.wiring.mind.selectable_senses(PENDING_SENSE_LIMIT)
            ],
            "the backlog must really push the alert out of the selection window",
        )

        self.assertEqual(self.pending_ids(), [health], "solo fires outside the window too")

        # One dispatched round spends the request; the backlog returns.
        self.wiring.finish_round(
            self.wiring.mind.context()["daemon_pending_senses"],
            success=False,
            error_type=UNKNOWN_OUTCOME_ERROR,
        )
        self.assertIsNone(self.wiring.solo_sense_id())
        after = self.pending_ids()
        self.assertNotIn(health, after)
        self.assertTrue(set(after).issubset(set(backlog)))

    def test_operator_release_budget_is_separate_from_feed_reopens(self) -> None:
        """MEDIUM：运维解封与自动 feed 重开各有额度，同一条感知也互不吞并。"""
        import daemon_wiring

        health = self.add_sense(
            "budget-health", source="digest:health", kind="health_anomaly", summary="血氧异常"
        )
        # A channel outage parks it once: one automatic reopen is spent.
        for _ in range(SENSE_FEED_LIMIT):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type=UNKNOWN_OUTCOME_ERROR,
            )
            self.now += 400
        self.assertEqual(self.retry_row(health)[2], "parked")
        self.now += int(daemon_wiring.SENSE_PARK_RECHECK_SECONDS) + 1
        self.assertEqual(self.wiring.reopen_parked_senses(), 1)

        # Three operator releases of the same sense (each re-parked by real
        # rejections) spend the operator budget and nothing else.
        for cycle in range(daemon_wiring.SENSE_OPERATOR_RELEASE_LIMIT):
            for _ in range(SENSE_FAILURE_LIMIT):
                self.wiring.finish_round(
                    self.wiring.mind.context()["daemon_pending_senses"],
                    success=False,
                    error_type="InvalidOrUnavailableThought:Envelope fields",
                )
                self.now += 400
            self.assertEqual(self.retry_row(health)[2], "parked", f"cycle {cycle}")
            self.assertEqual(
                self.wiring.release_parked_senses(
                    [health], actor="sir", reason=f"定向复验 {cycle}"
                ),
                1,
                f"cycle {cycle}",
            )

        # A later channel outage parks it again; the automatic budget still has
        # room because the operator releases never counted against it.
        for _ in range(SENSE_FEED_LIMIT):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type=UNKNOWN_OUTCOME_ERROR,
            )
            self.now += 400
        self.assertEqual(self.retry_row(health)[2], "parked", "feeds exhausted again")
        self.now += int(daemon_wiring.SENSE_PARK_RECHECK_SECONDS) + 1
        self.assertEqual(
            self.wiring.reopen_parked_senses(),
            1,
            "the operator budget must not consume the automatic one",
        )
        self.assertEqual(self.pending_ids(), [health])


    def test_stranded_health_park_is_reannounced_once_per_period(self) -> None:
        """HIGH：额度用尽的健康 park 每个周期提醒一次，同周期不重复。"""
        import daemon_wiring

        health = self.add_sense(
            "stranded-health", source="digest:health", kind="health_anomaly", summary="血氧异常"
        )
        routine = self.add_sense("stranded-routine", source="digest:routine", kind="daily_digest")
        batch = [{"id": health}, {"id": routine}]

        def fail_round() -> None:
            self.wiring.finish_round(
                batch,
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400

        # Spend both operator budgets through the real release path, then park
        # them again: this is the state a human is supposed to be reminded of.
        for cycle in range(daemon_wiring.SENSE_OPERATOR_RELEASE_LIMIT):
            for _ in range(SENSE_FAILURE_LIMIT):
                fail_round()
            self.assertEqual(self.retry_row(health)[2], "parked", f"cycle {cycle}")
            self.assertEqual(self.retry_row(routine)[2], "parked", f"cycle {cycle}")
            self.assertEqual(
                self.wiring.release_parked_senses(
                    [health, routine], actor="sir", reason=f"定向复验 {cycle}"
                ),
                2,
                f"cycle {cycle}",
            )
        for _ in range(SENSE_FAILURE_LIMIT):
            fail_round()
        self.assertEqual(self.retry_row(health)[2], "parked")
        self.assertEqual(self.retry_row(routine)[2], "parked")

        period = int(self.now // daemon_wiring.SENSE_PARK_RECHECK_SECONDS)
        self.assertEqual(
            self.wiring.announce_stranded_parks(),
            1,
            "only the health park deserves the recurring alarm",
        )
        denied = [
            row
            for row in self.wiring.mind.store.entries("event")
            if row["payload"].get("kind") == "daemon_sense_release_denied"
        ]
        self.assertEqual([row["payload"]["event_id"] for row in denied], [health])
        first = denied[0]["payload"]
        self.assertEqual(first["period"], period)
        self.assertEqual(first["data"]["next_alert_at"], self.now + daemon_wiring.SENSE_PARK_RECHECK_SECONDS)
        self.assertEqual(first["data"]["actor"], "daemon")

        # Same period: silence, the reminder is not a stream.
        self.assertEqual(self.wiring.announce_stranded_parks(), 0, "same period, no repeat")
        self.assertEqual(
            len(
                [
                    row
                    for row in self.wiring.mind.store.entries("event")
                    if row["payload"].get("kind") == "daemon_sense_release_denied"
                ]
            ),
            1,
        )

        # Next window: one new alarm, and the period names the new window.
        self.now += int(daemon_wiring.SENSE_PARK_RECHECK_SECONDS) + 1
        self.assertEqual(self.wiring.announce_stranded_parks(), 1)
        denied = [
            row
            for row in self.wiring.mind.store.entries("event")
            if row["payload"].get("kind") == "daemon_sense_release_denied"
        ]
        self.assertEqual([row["payload"]["event_id"] for row in denied], [health, health])
        self.assertEqual(
            [row["payload"]["period"] for row in denied], [period, period + 1]
        )
        self.assertEqual(self.wiring.announce_stranded_parks(), 0)
        # The alarm itself is never offered back to the model as a perception.
        self.assertEqual(self.pending_ids(), [])
        self.assertEqual(self.retry_row(health)[2], "parked")
        self.assertEqual(self.retry_row(routine)[2], "parked")

    def test_override_releases_a_stranded_park_and_records_it(self) -> None:
        """HIGH：override=True 是额度用尽后的最后出口，带 actor/reason 且留痕。"""
        import daemon_wiring

        health = self.add_sense(
            "override-health", source="digest:health", kind="health_anomaly", summary="心率异常"
        )

        def fail_round() -> None:
            self.wiring.finish_round(
                [{"id": health}],
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400

        for cycle in range(daemon_wiring.SENSE_OPERATOR_RELEASE_LIMIT):
            for _ in range(SENSE_FAILURE_LIMIT):
                fail_round()
            self.assertEqual(self.retry_row(health)[2], "parked", f"cycle {cycle}")
            self.assertEqual(
                self.wiring.release_parked_senses([health], actor="sir", reason=f"复验 {cycle}"),
                1,
                f"cycle {cycle}",
            )
        for _ in range(SENSE_FAILURE_LIMIT):
            fail_round()
        self.assertEqual(self.retry_row(health)[2], "parked")
        vouchers_before = len(self.wiring.mind.store.entries("daemon_sense_reopened"))

        # Without the override the budget still refuses, and says so.
        self.assertEqual(
            self.wiring.release_parked_senses([health], actor="sir", reason="再来一次"),
            0,
            "the operator budget still holds",
        )
        self.assertEqual(self.retry_row(health)[2], "parked")
        self.assertEqual(self.pending_ids(), [])
        self.assertEqual(
            len(self.wiring.mind.store.entries("daemon_sense_reopened")), vouchers_before
        )
        # The override is not a way around attribution.
        with self.assertRaises(ValueError):
            self.wiring.release_parked_senses([health], actor="  ", reason="复验", override=True)
        with self.assertRaises(ValueError):
            self.wiring.release_parked_senses([health], actor="sir", reason="  ", override=True)

        self.assertEqual(
            self.wiring.release_parked_senses(
                [health], actor="sir", reason="血氧异常必须复验", override=True
            ),
            1,
            "override is the last exit from a spent budget",
        )
        row = self.retry_row(health)
        self.assertEqual((row[0], row[3], row[2]), (0, 0, "pending"))
        self.assertEqual(self.pending_ids(), [health])
        voucher = self.wiring.mind.store.entries("daemon_sense_reopened")[-1]["payload"]
        self.assertEqual(
            (
                voucher["reason"],
                voucher["scope"],
                voucher["park_reason"],
                voucher["forced"],
                voucher["override"],
                voucher["actor"],
                voucher["justification"],
            ),
            ("operator", "operator", "failure_limit", True, True, "sir", "血氧异常必须复验"),
        )
        self.assertEqual(voucher["operator_release"], daemon_wiring.SENSE_OPERATOR_RELEASE_LIMIT + 1)
        self.assertTrue(voucher["solo"], "a released alert is fed alone next round")
        with self.wiring.connect() as db:
            overrides = db.execute(
                "SELECT fields FROM log WHERE event='sense_release_override'"
            ).fetchall()
        self.assertEqual(len(overrides), 1)
        self.assertEqual(json.loads(overrides[0][0])["event_id"], health)

    def test_reconcile_finishes_an_interrupted_feed_release(self) -> None:
        """MEDIUM：写完 feed 解封凭证、UPDATE 前中断，对账后 failures 必须保留。"""
        poison = self.add_sense("interrupted-feed")
        # Two real rejections, then the channel goes dark: feed_limit park.
        for _ in range(SENSE_FAILURE_LIMIT - 1):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400
        for _ in range(SENSE_FEED_LIMIT):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type=UNKNOWN_OUTCOME_ERROR,
            )
            self.now += 400
        row = self.retry_row(poison)
        self.assertEqual((row[2], row[0]), ("parked", SENSE_FAILURE_LIMIT - 1))

        # Crash between the voucher and the state update: only the voucher
        # exists, the retry row still says parked.
        self.wiring.mind.store.append(
            "daemon_sense_reopened",
            {
                "event_id": poison,
                "reason": "feed_limit",
                "scope": "feed",
                "park_reason": "feed_limit",
                "forced": False,
                "failures": SENSE_FAILURE_LIMIT - 1,
                "feeds": SENSE_FEED_LIMIT,
                "reopen": 1,
                "limit": 1,
            },
            source="daemon",
            refs=[poison],
        )
        repaired = self.wiring.reconcile_sense_settlements()
        self.assertEqual(repaired["reopened"], 1)
        row = self.retry_row(poison)
        self.assertEqual(
            (row[2], row[0], row[3]),
            ("pending", SENSE_FAILURE_LIMIT - 1, 0),
            "a feed release forgives the delivery budget only",
        )
        self.assertEqual(self.pending_ids(), [poison])
        self.assertEqual(len(self.suspended(self.wiring, poison)), 1, "no second receipt")

    def test_reconcile_finishes_an_interrupted_failure_release_from_the_voucher(self) -> None:
        """MEDIUM：中断的运维解封按凭证里的 park_reason 补完，不看 retry 行。"""
        health = self.add_sense(
            "interrupted-fail", source="digest:health", kind="health_anomaly", summary="血氧异常"
        )
        for _ in range(SENSE_FAILURE_LIMIT):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400
        self.assertEqual(self.retry_row(health)[2], "parked")
        # The interrupted writer left the row with no budget label at all: the
        # voucher is the only place the operator release is recorded.
        with self.wiring.connect() as db:
            db.execute("UPDATE sense_retry SET park_reason=NULL WHERE event_id=?", (health,))
        self.wiring.mind.store.append(
            "daemon_sense_reopened",
            {
                "event_id": health,
                "reason": "operator",
                "scope": "operator",
                "park_reason": "failure_limit",
                "forced": True,
                "solo": True,
                "actor": "sir",
                "justification": "血氧异常需复验",
                "failures": SENSE_FAILURE_LIMIT,
                "feeds": 0,
                "reopen": 1,
                "limit": 3,
            },
            source="daemon",
            refs=[health],
        )
        repaired = self.wiring.reconcile_sense_settlements()
        self.assertEqual(repaired["reopened"], 1)
        row = self.retry_row(health)
        self.assertEqual(
            (row[2], row[0], row[3]),
            ("pending", 0, 0),
            "the voucher says the operator release clears both budgets",
        )
        # MEDIUM：凭证里的 solo 必须补写回 retry 行，否则崩溃补完的解封告警
        # 会直接回到原来的毒批里同批投喂 —— 正好是 solo 要防的连坐。
        self.assertEqual(row[5], 1, "the voucher's solo request survives the repair")
        self.add_sense("interrupted-fail-routine", source="digest:routine", kind="daily_digest")
        self.assertEqual(self.pending_ids(), [health], "and it is still fed alone")

    def test_reconcile_keeps_failures_for_an_unlabeled_old_voucher(self) -> None:
        """MEDIUM：无标签的老凭证不得借行标签清掉真实 failures。"""
        poison = self.add_sense("unlabeled-voucher")
        for _ in range(SENSE_FAILURE_LIMIT):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400
        row = self.retry_row(poison)
        self.assertEqual((row[2], row[0], row[4]), ("parked", SENSE_FAILURE_LIMIT, "failure_limit"))

        # An old build wrote a feed reopen voucher without park_reason. The row
        # still carries failure_limit, which the fallback used to treat as the
        # voucher's statement -- forgiving the poison's real failures.
        self.wiring.mind.store.append(
            "daemon_sense_reopened",
            {
                "event_id": poison,
                "reason": "feed_limit",
                "scope": "feed",
                "forced": False,
                "failures": SENSE_FAILURE_LIMIT,
                "feeds": SENSE_FEED_LIMIT,
                "reopen": 1,
                "limit": 1,
            },
            source="daemon",
            refs=[poison],
        )
        repaired = self.wiring.reconcile_sense_settlements()
        self.assertEqual(repaired["reopened"], 1)
        row = self.retry_row(poison)
        self.assertEqual(
            (row[2], row[0], row[3]),
            ("pending", SENSE_FAILURE_LIMIT, 0),
            "a label-less voucher must never forgive a failure budget",
        )
        self.assertEqual(row[4], None)

    def test_legacy_unlabeled_failure_park_is_releasable(self) -> None:
        """MEDIUM：列表显示为 failure_limit 的遗留 park，定向解封必须真能解。

        park_reason 列是后加的：遗留行没有标签，只有 suspended 回执记着额度。
        列表接口会从回执推断出 failure_limit 并展示给运维，解封接口却只认行
        标签，于是这种 park 两条出口都走不通，健康告警永久静默。
        """
        health = self.add_sense(
            "legacy-park-health", source="digest:health", kind="health_anomaly", summary="血氧异常"
        )
        for _ in range(SENSE_FAILURE_LIMIT):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400
        # A legacy row: parked, receipt says failure_limit, no label on the row.
        with self.wiring.connect() as db:
            db.execute("UPDATE sense_retry SET park_reason=NULL WHERE event_id=?", (health,))
        listed = {row["event_id"]: row for row in self.wiring.parked_senses()}
        self.assertEqual(listed[health]["park_reason"], "failure_limit")

        self.assertEqual(
            self.wiring.release_parked_senses(
                [health], actor="sir", reason="遗留 park 手工解封"
            ),
            1,
            "a park the list calls failure_limit must be releasable",
        )
        row = self.retry_row(health)
        self.assertEqual((row[2], row[0], row[4]), ("pending", 0, None))
        self.assertEqual(self.pending_ids(), [health])
        vouchers = [
            entry["payload"]
            for entry in self.wiring.mind.store.entries("daemon_sense_reopened")
            if entry["payload"]["event_id"] == health
        ]
        self.assertEqual(vouchers[-1]["park_reason"], "failure_limit")

    def test_parked_alert_is_not_a_pending_sense(self) -> None:
        """MEDIUM：park 告警本身不能被当成感知选中、扣费、再 park。"""
        health = self.add_sense(
            "alert-not-sense", source="digest:health", kind="health_anomaly", summary="心率异常"
        )
        for _ in range(SENSE_FAILURE_LIMIT):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400
        alarms = [
            row
            for row in self.wiring.mind.store.entries("event")
            if row["payload"].get("kind") == "daemon_sense_parked_alert"
        ]
        self.assertEqual([row["payload"]["data"]["event_id"] for row in alarms], [health])
        alarm = str(alarms[0]["id"])
        # Even with the original park released, the alarm stays out of the queue:
        # it has no data.daemon_event_id, which is what SENSE_EVENT_SQL keys on.
        self.assertEqual(
            self.wiring.release_parked_senses([health], actor="sir", reason="复验心率"), 1
        )
        self.assertEqual(self.pending_ids(), [health])
        self.assertNotIn(alarm, self.pending_ids())
        self.assertNotIn(alarm, [str(r["id"]) for r in sense_rows(self.wiring.mind.store, 50)])
        self.assertNotIn(
            alarm, [str(r["id"]) for r in sense_rows(self.wiring.mind.store, 50, pending=False)]
        )
        self.assertEqual(
            [str(row["id"]) for row in self.wiring.mind.context()["daemon_pending_senses"]],
            [health],
        )

    def test_channel_outage_backs_the_round_off(self) -> None:
        """MEDIUM：通道故障期间轮级指数退避，模型调用次数有上界。"""
        import daemon_wiring

        self.add_sense("outage-1")
        for _ in range(3):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type="OSError",
            )
        self.assertEqual(
            self.wiring.channel_backoff_remaining(), 20.0, "5s x 2^(3-1) after three faults"
        )
        before = len(self.wiring.mind.store.entries("model_call"))
        self.assertFalse(self.wiring.think(), "inside the ladder no round is dispatched")
        self.assertEqual(len(self.wiring.mind.store.entries("model_call")), before)
        # The ladder doubles per consecutive channel fault and caps out.
        for _ in range(3):
            self.wiring.finish_round([], success=False, error_type="OSError")
        self.assertGreater(self.wiring.channel_backoff_remaining(), 5.0)
        with self.wiring.connect() as db:
            db.execute(
                "INSERT INTO cognitive_rounds(timestamp,success,error_type) VALUES(?,?,?)",
                (self.now, 1, None),
            )
        self.assertEqual(self.wiring.channel_backoff_remaining(), 0.0)

        with unittest.mock.patch.object(daemon_wiring, "ROUND_BACKOFF_BASE_SECONDS", 0.0):
            self.assertTrue(self.wiring.think(), "a successful round resets the ladder")
        self.assertGreater(len(self.wiring.mind.store.entries("model_call")), before)

    def test_negative_control_without_round_backoff_a_faulty_channel_is_hammered(self) -> None:
        """负控：退避基数归零（旧行为）时，故障通道每轮照发约 8.2k token 的基座提示。"""
        import daemon_wiring

        self.add_sense("outage-nc")
        for _ in range(3):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type="OSError",
            )
        with unittest.mock.patch.object(daemon_wiring, "ROUND_BACKOFF_BASE_SECONDS", 0.0):
            self.assertEqual(self.wiring.channel_backoff_remaining(), 0.0)
            before = len(self.wiring.mind.store.entries("model_call"))
            self.wiring.think()
            self.assertGreater(len(self.wiring.mind.store.entries("model_call")), before)

    def test_only_senses_in_the_dispatched_prompt_are_charged(self) -> None:
        """MEDIUM：两次构建上下文结果不同，只对真正进了 prompt 的感知记账。"""
        first = self.add_sense("build-a")
        second = self.add_sense("build-b")
        view = self.wiring.mind.context()
        calls = {"n": 0}

        def two_builds() -> dict[str, Any]:
            calls["n"] += 1
            context = dict(view)
            if calls["n"] > 1:
                context["daemon_pending_senses"] = [
                    item for item in view["daemon_pending_senses"] if item["id"] == second
                ]
            return context

        def faulty(prompt: str, phase: str = "thought", **kwargs: Any) -> Any:
            raise OSError("synthetic channel fault")

        original_model = self.wiring.model
        self.wiring.model = faulty
        self.addCleanup(setattr, self.wiring, "model", original_model)
        with unittest.mock.patch.object(self.wiring.mind, "context", two_builds):
            self.assertFalse(self.wiring.think())
        self.assertGreaterEqual(calls["n"], 2, "the round must build the context twice")

        with self.wiring.connect() as db:
            rows = {
                str(row[0]): (int(row[1]), int(row[2]))
                for row in db.execute("SELECT event_id,failures,feeds FROM sense_retry")
            }
        self.assertNotIn(first, rows, "a sense missing from the prompt is never charged")
        self.assertEqual(rows.get(second), (0, 1), "the sense the model received is charged")
        self.assertIn(first, self.pending_ids())

    def test_negative_control_charging_the_pre_round_batch_blames_the_missing_sense(self) -> None:
        """负控：按 think() 自己的那批记账，就会把没进 prompt 的感知记成失败。"""
        first = self.add_sense("build-a-nc")
        second = self.add_sense("build-b-nc")
        view = self.wiring.mind.context()
        calls = {"n": 0}

        def two_builds() -> dict[str, Any]:
            calls["n"] += 1
            context = dict(view)
            if calls["n"] > 1:
                context["daemon_pending_senses"] = [
                    item for item in view["daemon_pending_senses"] if item["id"] == second
                ]
            return context

        original_model = self.wiring.model

        def faulty(prompt: str, phase: str = "thought", **kwargs: Any) -> Any:
            raise OSError("synthetic channel fault")

        self.wiring.model = faulty
        self.addCleanup(setattr, self.wiring, "model", original_model)
        with unittest.mock.patch.object(self.wiring.mind, "context", two_builds):
            with unittest.mock.patch.object(
                Wiring, "dispatched_senses", lambda self, before, pending: pending
            ):
                self.assertFalse(self.wiring.think())
        with self.wiring.connect() as db:
            rows = {
                str(row[0]): int(row[1])
                for row in db.execute("SELECT event_id,feeds FROM sense_retry")
            }
        self.assertEqual(rows.get(first), 1, "the old accounting billed a sense never sent")

    def test_retire_migration_runs_once_and_never_resets_real_failures(self) -> None:
        """MEDIUM：迁移只在升级后第一次启动执行，真实失败计数不被清零。"""
        identity = self.add_sense("real-failures")
        for _ in range(2):
            self.wiring.finish_round(
                self.wiring.mind.context()["daemon_pending_senses"],
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400
        self.wiring.finish_round(
            self.wiring.mind.context()["daemon_pending_senses"],
            success=False,
            error_type=UNKNOWN_OUTCOME_ERROR,
        )
        self.assertEqual(self.retry_row(identity)[:1], (2,))

        # Every restart builds a Wiring (socket server / router / model child):
        # none of them may fold the two real failures into feeds.
        restarted = self.restart()
        self.assertEqual(restarted.retire_exhausted_senses(), 0)
        row = self.retry_row_for(restarted, identity)
        self.assertEqual((row[0], row[3], row[2]), (2, 3, "pending"))

        # Negative control: the old every-start migration folds them away.
        with unittest.mock.patch.object(Wiring, "migration_done", lambda self, key: False):
            self.assertEqual(self.wiring.retire_exhausted_senses(), 0)
        row = self.retry_row(identity)
        self.assertEqual((row[0], row[3]), (0, 5), "old behaviour: failures became feeds")


    def test_unlabeled_legacy_feed_park_is_reopened_after_quarantine(self) -> None:
        """MEDIUM：行标签和回执都没有的遗留 park 到期后必须自动重开。

        park_reason 列是后加的，遗留行既没有行标签也没有回执标签。重开扫描只
        认 park_reason='feed_limit'，于是这种 park 既不在定时解封里，也不在周期
        告警里：健康告警永久静默，而列表和解封接口都把它当 feed park。
        """
        import daemon_wiring

        identity = self.add_sense(
            "legacy-unlabeled-feed", source="digest:health", kind="health_anomaly", summary="血氧异常"
        )
        # The row a pre-park_reason build leaves behind: parked, no label of its
        # own, and no suspended receipt to infer one from.
        with self.wiring.connect() as db:
            db.execute(
                "INSERT INTO sense_retry(event_id,failures,next_at,state,reason,feeds,"
                "park_reason) VALUES(?,0,?,?,?,?,NULL)",
                (
                    identity,
                    self.now + int(daemon_wiring.SENSE_PARK_RECHECK_SECONDS),
                    "parked",
                    "feed_limit",
                    SENSE_FEED_LIMIT,
                ),
            )
        self.assertEqual(self.retry_row(identity)[2], "parked")
        self.assertEqual(self.suspended(self.wiring, identity), [], "no receipt to label it")
        self.assertEqual(
            [row["park_reason"] for row in self.wiring.parked_senses()],
            ["feed_limit"],
            "the list still calls it a feed park",
        )

        self.assertEqual(self.wiring.reopen_parked_senses(), 0, "quarantine still running")
        self.assertEqual(self.pending_ids(), [])
        self.now += int(daemon_wiring.SENSE_PARK_RECHECK_SECONDS) + 1
        self.assertEqual(
            self.wiring.reopen_parked_senses(),
            1,
            "an unlabeled legacy park is still a feed park: the timer must reopen it",
        )
        row = self.retry_row(identity)
        self.assertEqual((row[0], row[3], row[2]), (0, 0, "pending"))
        self.assertEqual(self.pending_ids(), [identity])

    def test_override_is_rate_limited_to_one_per_recheck_period(self) -> None:
        """MEDIUM：override 是人工最后出口，同一 event 每周期只能生效一次。

        无限制时，任何调用方都能把花完的额度变成无限放行循环，每一轮把同一批
        被模型拒绝的感知塞回去；拒绝还必须留日志，且提示只写"需要人工决策"。
        """
        import daemon_wiring

        health = self.add_sense(
            "override-window", source="digest:health", kind="health_anomaly", summary="血氧异常"
        )

        def fail_round() -> None:
            self.wiring.finish_round(
                [{"id": health}],
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400

        for cycle in range(daemon_wiring.SENSE_OPERATOR_RELEASE_LIMIT):
            for _ in range(SENSE_FAILURE_LIMIT):
                fail_round()
            self.assertEqual(self.retry_row(health)[2], "parked", f"cycle {cycle}")
            self.assertEqual(
                self.wiring.release_parked_senses([health], actor="sir", reason=f"复验 {cycle}"),
                1,
                f"cycle {cycle}",
            )
        for _ in range(SENSE_FAILURE_LIMIT):
            fail_round()
        self.assertEqual(self.retry_row(health)[2], "parked")

        self.assertEqual(
            self.wiring.release_parked_senses(
                [health], actor="sir", reason="第一次干预", override=True
            ),
            1,
            "the first override in this window is allowed",
        )
        # Parked again inside the same window: the second override must be refused.
        for _ in range(SENSE_FAILURE_LIMIT):
            fail_round()
        self.assertEqual(self.retry_row(health)[2], "parked")
        self.assertEqual(
            self.wiring.release_parked_senses(
                [health], actor="sir", reason="第二次干预", override=True
            ),
            0,
            "one override per event per recheck window",
        )
        self.assertEqual(self.retry_row(health)[2], "parked")
        self.assertEqual(self.pending_ids(), [])
        with self.wiring.connect() as db:
            denied = db.execute(
                "SELECT fields FROM log WHERE event='sense_release_override_denied'"
            ).fetchall()
        self.assertEqual(len(denied), 1)
        self.assertEqual(json.loads(denied[0][0])["event_id"], health)

        # The refusal is a request for a human decision, not a manual page.
        alarms = [
            row["payload"]
            for row in self.wiring.mind.store.entries("event")
            if row["payload"].get("kind") == "daemon_sense_release_denied"
        ]
        self.assertEqual([row["event_id"] for row in alarms], [health])
        note = alarms[0]["data"]["note"]
        self.assertIn("人工决策", note)
        self.assertNotIn("override", note, "the alarm must not advertise the exit")
        self.assertNotIn("release_parked_senses", note)

        # Next window: the last exit is usable again.
        self.now += int(daemon_wiring.SENSE_PARK_RECHECK_SECONDS) + 1
        self.assertEqual(
            self.wiring.release_parked_senses(
                [health], actor="sir", reason="下一周期干预", override=True
            ),
            1,
            "a new window restores the last exit",
        )
        self.assertEqual(self.retry_row(health)[2], "pending")

    def test_stranded_alarm_is_not_blocked_by_a_backlog_of_ordinary_parks(self) -> None:
        """MEDIUM：200 条普通 park 排在前面时，健康 park 仍必须被告警。

        旧扫描是 ORDER BY next_at LIMIT 200 的全部 park：积压的普通 park
        （next_at 更老）会占满窗口，真正要提醒的健康 park 永远不在窗口里。
        """
        health = self.add_sense(
            "backlog-health", source="digest:health", kind="health_anomaly", summary="血氧异常"
        )
        routine = self.add_sense("backlog-routine", source="digest:routine", kind="daily_digest")
        batch = [{"id": health}, {"id": routine}]

        def fail_round() -> None:
            self.wiring.finish_round(
                batch,
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400

        for cycle in range(3):
            for _ in range(SENSE_FAILURE_LIMIT):
                fail_round()
            self.assertEqual(self.retry_row(health)[2], "parked", f"cycle {cycle}")
            self.assertEqual(
                self.wiring.release_parked_senses(
                    [health, routine], actor="sir", reason=f"定向复验 {cycle}"
                ),
                2,
                f"cycle {cycle}",
            )
        for _ in range(SENSE_FAILURE_LIMIT):
            fail_round()
        self.assertEqual(self.retry_row(health)[2], "parked")

        # 205 ordinary parks, every one older than the health park's next_at --
        # exactly the backlog that used to fill the 200-row window.
        with self.wiring.connect() as db:
            for index in range(205):
                db.execute(
                    "INSERT INTO sense_retry(event_id,failures,next_at,state,reason,feeds,"
                    "park_reason) VALUES(?,?,?,?,?,?,?)",
                    (
                        f"ordinary-backlog-{index:03d}",
                        SENSE_FAILURE_LIMIT,
                        self.now - 10_000 + index,
                        "parked",
                        "failure_limit",
                        0,
                        "failure_limit",
                    ),
                )
        self.assertEqual(
            self.wiring.announce_stranded_parks(),
            1,
            "the health park is behind 205 rows and must still announce",
        )
        alarms = [
            row["payload"]
            for row in self.wiring.mind.store.entries("event")
            if row["payload"].get("kind") == "daemon_sense_release_denied"
        ]
        self.assertEqual([row["event_id"] for row in alarms], [health])

    def test_reopen_failure_does_not_silence_the_stranded_alarm(self) -> None:
        """LOW：reopen 抛异常时周期告警仍发出，两类失败各记各的日志。

        两者共用一个 try 时，重开的任何异常都会顺手吞掉告警：恢复坏掉的那一刻，
        正是最需要提醒人工决策的时刻。
        """
        health = self.add_sense(
            "isolation-health", source="digest:health", kind="health_anomaly", summary="血氧异常"
        )

        def fail_round() -> None:
            self.wiring.finish_round(
                [{"id": health}],
                success=False,
                error_type="InvalidOrUnavailableThought:Envelope fields",
            )
            self.now += 400

        for cycle in range(3):
            for _ in range(SENSE_FAILURE_LIMIT):
                fail_round()
            self.assertEqual(
                self.wiring.release_parked_senses([health], actor="sir", reason=f"复验 {cycle}"),
                1,
                f"cycle {cycle}",
            )
        for _ in range(SENSE_FAILURE_LIMIT):
            fail_round()
        self.assertEqual(self.retry_row(health)[2], "parked")

        with unittest.mock.patch.object(
            Wiring, "reopen_parked_senses", side_effect=RuntimeError("boom")
        ):
            self.wiring.think()

        alarms = [
            row["payload"]
            for row in self.wiring.mind.store.entries("event")
            if row["payload"].get("kind") == "daemon_sense_release_denied"
        ]
        self.assertEqual(
            [row["event_id"] for row in alarms],
            [health],
            "a broken reopen must not swallow the alarm",
        )
        with self.wiring.connect() as db:
            reopen_logs = db.execute(
                "SELECT fields FROM log WHERE event='sense_retry_reopen_failed'"
            ).fetchall()
            announce_logs = db.execute(
                "SELECT fields FROM log WHERE event='sense_stranded_announce_failed'"
            ).fetchall()
        self.assertEqual(len(reopen_logs), 1)
        self.assertEqual(json.loads(reopen_logs[0][0])["error_type"], "RuntimeError")
        self.assertEqual(announce_logs, [], "the alarm path itself did not fail")
