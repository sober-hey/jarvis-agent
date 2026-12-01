"""Offline SQLite regressions for historical belief-origin write suppression."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from curiosity import Curiosity
from inner_loop import MindStore
import memory_growth


class HistoricalOriginGrowthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"])
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.root.chmod(0o700)
        # TMPDIR is inside host Hermes; only this disposable test root is opened.
        guard = patch("product_home.protected_paths", return_value=())
        guard.start()
        self.addCleanup(guard.stop)
        self.store = MindStore(self.root)
        self.curiosity = Curiosity(self.store)

    def origin(self, *, source="overland", kind="location", outer_kind="tool_result", extra=None):
        sense = {"source": source, "kind": kind, "id": os.urandom(8).hex(),
                 "payload": {"status": "available", "sampled_at": "2020-01-01T00:00:00+00:00"}}
        return self.store.append("event", {"kind": outer_kind, "data": {"sense_event": sense, **(extra or {})}},
                                 source="senses:" + str(source))

    def acknowledge(self, origin, belief="belief-a"):
        self.curiosity._acknowledge_historical([(origin["id"], belief)])

    def receipts(self):
        return self.store.entries("belief_origin")

    def test_same_semantics_different_point_ids_writes_once(self):
        for _ in range(12):
            self.acknowledge(self.origin())
        self.assertEqual(len(self.receipts()), 1)
        with self.store.connection() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append only"):
                db.execute("DELETE FROM entries")

    def test_belief_source_sense_kind_and_origin_kind_remain_distinct(self):
        self.acknowledge(self.origin())
        self.acknowledge(self.origin(), "belief-b")
        self.acknowledge(self.origin(source="health"))
        self.acknowledge(self.origin(kind="region"))
        self.acknowledge(self.origin(outer_kind="conversation"))
        self.assertEqual(len(self.receipts()), 5)

    def test_stable_observation_payload_differences_do_not_collapse(self):
        first = self.store.append("event", {
            "kind": "tool_result", "data": {"sense_event": {
                "source": "sample", "kind": "sample", "id": "one",
                "payload": {"status": "available", "sampled_at": "2020-01-01"}}}}, source="senses:sample")
        second = self.store.append("event", {
            "kind": "tool_result", "data": {"sense_event": {
                "source": "sample", "kind": "sample", "id": "two",
                "payload": {"status": "unavailable", "sampled_at": "2020-01-02"}}}}, source="senses:sample")
        self.acknowledge(first)
        self.acknowledge(second)
        self.assertEqual(len(self.receipts()), 2)

    def test_unknown_sources_are_preserved(self):
        for source, kind in [(None, "location"), ("", "location"), ("overland", None), ("overland", "")]:
            self.acknowledge(self.origin(source=source, kind=kind))
            self.acknowledge(self.origin(source=source, kind=kind))
        self.acknowledge({"id": "missing-origin-1"})
        self.acknowledge({"id": "missing-origin-2"})
        self.assertEqual(len(self.receipts()), 10)

    def test_restart_seeds_existing_receipt_without_rewriting_entries(self):
        first = self.origin()
        receipt = self.store.append("belief_origin", {"origin_id": first["id"], "belief_id": "belief-a",
                                    "status": "historical_or_duplicate"}, source="curiosity",
                                    refs=[first["id"], "belief-a"])
        self.curiosity = Curiosity(MindStore(self.root))
        self.acknowledge(self.origin())
        self.assertEqual([r["id"] for r in self.receipts()], [receipt["id"]])
        self.assertEqual(self.receipts()[0]["payload"], receipt["payload"])

    def test_attempted_and_updated_receipts_are_not_semantically_collapsed(self):
        for status in ("attempted_no_evidence", None):
            for _ in range(2):
                event = self.origin()
                payload = {"origin_id": event["id"], "belief_id": "belief-a"}
                if status:
                    payload["status"] = status
                self.store.append("belief_origin", payload, source="curiosity")
        self.acknowledge(self.origin())
        self.acknowledge(self.origin())
        self.assertEqual(len(self.receipts()), 5)

    def test_suppressed_origins_stay_handled_after_cursor_and_catalog_reset(self):
        events = [self.origin() for _ in range(3)]
        for event in events:
            self.acknowledge(event)
        # Real event_evidence recognizes this source without any model calls.
        catalog = [{"id": "location", "call": {"arguments": {"source": "overland"}}}]
        self.assertEqual(list(self.curiosity._pending_events(catalog)), [])
        with self.store.connection() as db:
            db.execute("DELETE FROM curiosity_cursor_v1")
            db.execute("DELETE FROM curiosity_pending_v1")
        restarted = Curiosity(MindStore(self.root))
        self.assertEqual(list(restarted._pending_events(catalog + [{"id": "other"}])), [])
        self.assertEqual(len(self.receipts()), 1)

    def test_new_unhandled_observation_remains_pending(self):
        self.acknowledge(self.origin())
        fresh = self.origin()
        catalog = [{"id": "location", "call": {"arguments": {"source": "overland"}}}]
        self.assertEqual([r["id"] for r in self.curiosity._pending_events(catalog)], [fresh["id"]])

    def test_attempted_same_origin_does_not_seed_historical_semantic_key(self):
        first = self.origin()
        self.store.append("belief_origin", {"origin_id": first["id"], "belief_id": "belief-a",
                          "status": "attempted_no_evidence"}, source="curiosity")
        self.acknowledge(first)
        self.acknowledge(self.origin())
        self.assertEqual([r["payload"].get("status") for r in self.receipts()],
                         ["attempted_no_evidence", "historical_or_duplicate"])

    def test_same_transaction_batch_and_concurrent_connections_write_once(self):
        from concurrent.futures import ThreadPoolExecutor
        events = [self.origin() for _ in range(8)]
        self.curiosity._acknowledge_historical([(e["id"], "belief-a") for e in events[:4]])
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(self.acknowledge, events[4:]))
        self.assertEqual(len(self.receipts()), 1)

    def test_failure_rolls_back_receipt_and_projection_together(self):
        import memory_growth
        first = self.origin()
        with patch.object(memory_growth, "remember_origin", side_effect=RuntimeError("injected")):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                self.acknowledge(first)
        self.assertEqual(self.receipts(), [])
        self.acknowledge(first)
        self.acknowledge(self.origin())
        self.assertEqual(len(self.receipts()), 1)

    def test_switch_off_is_a_real_negative_control(self):
        with patch.dict(os.environ, {"JARVIS_MEMORY_STOP_GROWTH": "off"}):
            for _ in range(4):
                self.acknowledge(self.origin())
        self.assertEqual(len(self.receipts()), 4)
        self.acknowledge(self.origin())
        self.assertEqual(len(self.receipts()), 4)


if __name__ == "__main__":
    unittest.main()


class StablePayloadDepthTests(unittest.TestCase):
    """rrel16j: nested business ids distinguish observations; envelope ids do not."""
    def test_nested_business_id_is_kept_envelope_ids_dropped(self):
        a = {"id": "e1", "data": {"event_id": "x1", "sense_event": {"source": "s", "kind": "k", "item": {"id": "A"}}}}
        b = {"id": "e2", "data": {"event_id": "x2", "sense_event": {"source": "s", "kind": "k", "item": {"id": "B"}}}}
        c = {"id": "e3", "data": {"event_id": "x3", "sense_event": {"source": "s", "kind": "k", "item": {"id": "A"}}}}
        self.assertNotEqual(memory_growth._stable_payload(a), memory_growth._stable_payload(b))
        self.assertEqual(memory_growth._stable_payload(a), memory_growth._stable_payload(c))

    def test_sync_origins_skips_unreadable_receipt(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript("""CREATE TABLE entries(seq INTEGER PRIMARY KEY, id TEXT, category TEXT, payload TEXT, source TEXT);
            CREATE TABLE memory_origin_cursor_v1(singleton INTEGER PRIMARY KEY, seq INTEGER);
            INSERT INTO memory_origin_cursor_v1 VALUES(1,0);
            CREATE TABLE memory_origin_keys_v1(semantic_key TEXT PRIMARY KEY, receipt_id TEXT);""")
        db.execute("INSERT INTO entries(id,category,payload,source) VALUES('r1','belief_origin','not json','x')")
        memory_growth.sync_origins(db)
        self.assertEqual(db.execute("SELECT seq FROM memory_origin_cursor_v1").fetchone()[0], 1)

    def test_origin_key_rejects_mapping_without_category(self):
        self.assertIsNone(memory_growth.origin_key({"payload": "{}"}, "belief-a"))
        self.assertIsNone(memory_growth.origin_key({"category": "event"}, "belief-a"))

    def test_origin_key_non_finite_number_returns_none(self):
        origin = {"category": "event", "source": "s",
                  "payload": '{"data":{"sense_event":{"source":"s","kind":"k","v":NaN}}}'}
        self.assertIsNone(memory_growth.origin_key(origin, "belief-a"))
