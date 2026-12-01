"""learning_ledger: shadow collection, de-identification, bounds and failure isolation."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import tempfile
import threading
import unittest
from datetime import UTC
from pathlib import Path
from unittest.mock import patch

import learning_ledger as ledger

# A string that cannot occur by accident in schema text, timestamps or labels.
SECRET = "Sir的独一无二密语-QX7-9zebra-请勿落盘"


class LedgerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"], prefix="learning-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.root.chmod(0o700)
        self.addCleanup(ledger.reset_warnings)
        patcher = patch.dict(os.environ, {ledger.ENV_MODE: "shadow"})
        patcher.start()
        self.addCleanup(patcher.stop)
        ledger.reset_warnings()

    def db(self) -> Path:
        return self.root / ledger.DB_NAME

    def all_bytes(self) -> bytes:
        chunks = []
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(self.db()) + suffix)
            if path.exists():
                chunks.append(path.read_bytes())
        return b"".join(chunks)

    def dump_all_cells(self) -> str:
        """Every text value in every table, independent of the file encoding."""
        with sqlite3.connect(self.db()) as db:
            tables = [
                str(row[0])
                for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            ]
            cells = []
            for table in tables:
                for row in db.execute(f"SELECT * FROM {table}"):
                    cells.append(repr(row))
            return "\n".join(cells)


class ModeTests(LedgerTestCase):
    def test_default_mode_is_shadow(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ledger.ENV_MODE, None)
            self.assertEqual(ledger.configured_mode(), "shadow")
            self.assertEqual(ledger.mode(), "shadow")
            self.assertTrue(ledger.enabled())

    def test_off_mode_writes_nothing_and_creates_no_file(self) -> None:
        with patch.dict(os.environ, {ledger.ENV_MODE: "off"}):
            self.assertEqual(ledger.mode(), "off")
            self.assertFalse(ledger.enabled())
            self.assertIsNone(
                ledger.record_judgment(
                    self.root, task="dialogue_intent", label="normal", input_text=SECRET
                )
            )
            self.assertFalse(
                ledger.record_observation(self.root, series="tokens_spent", value=1, unit="tokens")
            )
            self.assertIsNone(
                ledger.record_model(
                    self.root, task="dialogue_intent", kind="setfit", metrics={}, baseline={}
                )
            )
            self.assertFalse(ledger.record_outcome(self.root, 1, "normal"))
            self.assertEqual(ledger.export_task(self.root, "dialogue_intent"), [])
            self.assertEqual(ledger.prune(self.root, 1)["judgments"], 0)
            self.assertFalse(ledger.stats(self.root)["database"])
            self.assertEqual(list(self.root.iterdir()), [])

    def test_active_is_rejected_instead_of_silently_degraded(self) -> None:
        """已申报的语义变化（A-R2-3.2）：active / on / 未知值一律抛错，不再静默降级成 shadow。

        旧语义是“把 active 当 shadow 继续跑”，结果是开关看着生效、实际没生效（D2 根因）。
        现在由 mode_flags 抛 ModeFlagError，三个服务入口的 validate_all 会在启动时拒绝。
        """
        import mode_flags

        for value in ("active", "on", "banana"):
            with patch.dict(os.environ, {ledger.ENV_MODE: value}):
                self.assertEqual(ledger.configured_mode(), value)
                with self.assertRaises(mode_flags.ModeFlagError, msg=value):
                    ledger.mode()
        # 合法值照旧：off 停收集，shadow 收集不推断。
        with patch.dict(os.environ, {ledger.ENV_MODE: "shadow"}):
            self.assertEqual(ledger.mode(), "shadow")
            self.assertTrue(ledger.enabled())


class JudgmentTests(LedgerTestCase):
    def test_judgment_round_trip_keeps_features_and_hash_only(self) -> None:
        row_id = ledger.record_judgment(
            self.root,
            task="dialogue_intent",
            label="normal",
            features={"intent": {"comply": True}, "style": {"formality": 0.65}},
            confidence=0.8,
            source="engine",
            input_text=SECRET,
        )
        self.assertIsInstance(row_id, int)
        [sample] = ledger.export_task(self.root, "dialogue_intent")
        self.assertEqual(sample["label"], "normal")
        self.assertEqual(sample["features"]["intent"], {"comply": True})
        self.assertEqual(sample["confidence"], 0.8)
        self.assertEqual(sample["source"], "engine")
        self.assertNotIn("input_sha256", sample)
        with sqlite3.connect(self.db()) as db:
            digest = db.execute("SELECT input_sha256 FROM judgments").fetchone()[0]
        self.assertRegex(digest, r"^[0-9a-f]{64}$")

    def test_raw_input_is_never_stored_anywhere(self) -> None:
        ledger.record_judgment(
            self.root,
            task="dialogue_intent",
            label="normal",
            features={"note": "structured only"},
            input_text=SECRET,
        )
        ledger.record_judgment(
            self.root, task="health_rule", label="no_alert", features={"metric": "sleep"}
        )
        ledger.record_observation(self.root, series="tokens_spent", value=3, unit="tokens")
        raw = self.all_bytes()
        for encoding in ("utf-8", "utf-16-le", "utf-16-be"):
            with self.subTest(encoding=encoding):
                self.assertNotIn(SECRET.encode(encoding), raw)
        self.assertNotIn(SECRET, self.dump_all_cells())
        self.assertNotIn("QX7", raw.decode("utf-8", "ignore"))

    def test_unstructured_feature_values_are_dropped_not_stringified(self) -> None:
        class Opaque:
            def __repr__(self) -> str:
                return SECRET

        ledger.record_judgment(
            self.root,
            task="dialogue_intent",
            label="normal",
            features={"opaque": Opaque(), "nested": {"deep": {"deeper": {"x": SECRET}}}},
        )
        raw = self.all_bytes()
        self.assertNotIn(SECRET.encode(), raw)

    def test_feature_payload_is_bounded(self) -> None:
        ledger.record_judgment(
            self.root,
            task="dialogue_intent",
            label="normal",
            features={f"k{index}": "x" * 500 for index in range(60)},
        )
        [sample] = ledger.export_task(self.root, "dialogue_intent")
        body = json.dumps(sample["features"], ensure_ascii=False)
        self.assertLessEqual(len(body.encode("utf-8")), ledger.MAX_FEATURES_BYTES + 512)
        for value in sample["features"].values():
            if isinstance(value, str):
                self.assertLessEqual(len(value), ledger.MAX_FEATURE_STRING)

    def test_invalid_rows_are_rejected_without_raising(self) -> None:
        for kwargs in (
            {"task": "Bad Task", "label": "x"},
            {"task": "dialogue_intent", "label": ""},
            {"task": "dialogue_intent", "label": "x" * 500},
            {"task": "dialogue_intent", "label": "x", "source": "not a name"},
            {"task": "dialogue_intent", "label": "x", "input_sha256": "zz"},
            {"task": "dialogue_intent", "label": "x", "confidence": float("nan")},
        ):
            with self.subTest(kwargs=kwargs):
                self.assertIsNone(ledger.record_judgment(self.root, **kwargs))

    def test_outcome_attaches_once(self) -> None:
        row_id = ledger.record_judgment(self.root, task="health_rule", label="sleep_low")
        self.assertTrue(ledger.record_outcome(self.root, row_id, "sleep_low"))
        self.assertFalse(ledger.record_outcome(self.root, row_id, "no_alert"))
        [sample] = ledger.export_task(self.root, "health_rule")
        self.assertEqual(sample["outcome"], "sleep_low")

    def test_dedupe_reuses_the_same_hash_and_label(self) -> None:
        first = ledger.record_judgment(
            self.root, task="dialogue_intent", label="normal", input_text="你好", dedupe=True
        )
        second = ledger.record_judgment(
            self.root, task="dialogue_intent", label="normal", input_text="你好", dedupe=True
        )
        other = ledger.record_judgment(
            self.root, task="dialogue_intent", label="defer", input_text="你好", dedupe=True
        )
        self.assertEqual(first, second)
        self.assertNotEqual(first, other)


class ObservationTests(LedgerTestCase):
    def test_observation_is_idempotent_per_series_and_hour(self) -> None:
        self.assertTrue(
            ledger.record_observation(
                self.root, series="tokens_spent", value=10, unit="tokens",
                created_at="2026-10-25T01:00:00+00:00",
            )
        )
        self.assertFalse(
            ledger.record_observation(
                self.root, series="tokens_spent", value=11, unit="tokens",
                created_at="2026-10-25T01:00:00+00:00",
            )
        )
        [point] = ledger.export_series(self.root, "tokens_spent")
        self.assertEqual(point["value"], 10.0)
        self.assertEqual(point["unit"], "tokens")

    def test_observation_rejects_non_finite_values(self) -> None:
        for value in (float("nan"), float("inf"), True, "3"):
            with self.subTest(value=value):
                self.assertFalse(
                    ledger.record_observation(
                        self.root,
                        series="errors",
                        value=value,  # type: ignore[arg-type]
                        unit="count",
                    )
                )

    def test_hourly_collection_copies_only_real_numbers(self) -> None:
        from datetime import datetime

        moment = datetime(2026, 10, 25, 4, 30, tzinfo=UTC)
        self.assertEqual(ledger.collect_hourly(self.root, now=moment), {})
        self.assertFalse(self.db().exists())

        # Existing token meter for today, in the same shape semantic_memory writes.
        (self.root / "semantic_usage.json").write_text(
            json.dumps({"day": moment.astimezone().date().isoformat(), "tokens": 4242}),
            encoding="utf-8",
        )
        with sqlite3.connect(self.root / "daemon.db") as db:
            db.execute(
                "CREATE TABLE cognitive_rounds("
                "seq INTEGER PRIMARY KEY, timestamp REAL, success INTEGER, error_type TEXT)"
            )
            hour = datetime(2026, 10, 25, 4, 0, tzinfo=UTC).timestamp()
            db.executemany(
                "INSERT INTO cognitive_rounds(timestamp,success) VALUES(?,?)",
                [(hour + 60, 1), (hour + 120, 1), (hour + 180, 0), (hour - 60, 1)],
            )
        written = ledger.collect_hourly(self.root, now=moment)
        self.assertEqual(written["tokens_spent"], 4242.0)
        self.assertEqual(written["tasks_completed"], 2.0)
        self.assertEqual(written["errors"], 1.0)
        # Running twice in the same hour must not double-count.
        self.assertEqual(ledger.collect_hourly(self.root, now=moment), {})

    def test_hourly_collection_skips_stale_or_malformed_meter(self) -> None:
        from datetime import datetime

        moment = datetime(2026, 10, 25, 4, 30, tzinfo=UTC)
        (self.root / "semantic_usage.json").write_text(
            json.dumps({"day": "2000-01-01", "tokens": 99}), encoding="utf-8"
        )
        self.assertNotIn("tokens_spent", ledger.collect_hourly(self.root, now=moment))
        (self.root / "semantic_usage.json").write_text("{not json", encoding="utf-8")
        self.assertNotIn("tokens_spent", ledger.collect_hourly(self.root, now=moment))


class SafetyTests(LedgerTestCase):
    def test_database_is_private_and_owned(self) -> None:
        ledger.record_judgment(self.root, task="dialogue_intent", label="normal")
        info = self.db().stat()
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
        self.assertEqual(info.st_uid, os.getuid())

    def test_symlinked_database_is_refused_without_writing_through(self) -> None:
        target = self.root / "elsewhere.db"
        target.write_bytes(b"")
        self.db().symlink_to(target)
        self.assertIsNone(
            ledger.record_judgment(self.root, task="dialogue_intent", label="normal")
        )
        self.assertEqual(target.read_bytes(), b"")

    def test_corrupt_database_never_raises(self) -> None:
        self.db().write_bytes(b"this is not sqlite" * 100)
        self.assertIsNone(
            ledger.record_judgment(self.root, task="dialogue_intent", label="normal")
        )
        self.assertIsNone(
            ledger.record_judgment(self.root, task="dialogue_intent", label="normal")
        )
        self.assertEqual(ledger.export_task(self.root, "dialogue_intent"), [])
        self.assertIsInstance(ledger.stats(self.root), dict)

    def test_world_readable_root_is_refused(self) -> None:
        self.root.chmod(0o755)
        self.addCleanup(self.root.chmod, 0o700)
        self.assertIsNone(
            ledger.record_judgment(self.root, task="dialogue_intent", label="normal")
        )
        self.assertFalse(self.db().exists())

    def test_missing_root_is_not_created(self) -> None:
        missing = self.root / "nope"
        self.assertIsNone(
            ledger.record_judgment(missing, task="dialogue_intent", label="normal")
        )
        self.assertFalse(missing.exists())

    def test_concurrent_writers_all_land(self) -> None:
        errors: list[BaseException] = []

        def writer(index: int) -> None:
            try:
                for _ in range(5):
                    ledger.record_judgment(
                        self.root, task="dialogue_intent", label=f"action_{index}"
                    )
            except BaseException as exc:  # pragma: no cover - reported below
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        counts = ledger.stats(self.root)["judgments"]
        self.assertEqual(counts.get("dialogue_intent"), 30)

    def test_row_caps_trim_the_oldest_rows(self) -> None:
        with (
            patch.object(ledger, "MAX_JUDGMENTS", 5),
            patch.object(ledger, "CAP_CHECK_EVERY", 1),
            patch.dict(ledger._CAP_TABLES, {"judgments": 5}),  # noqa: SLF001 - cap table
        ):
            for index in range(12):
                ledger.record_judgment(
                    self.root, task="dialogue_intent", label=f"l{index}"
                )
        with sqlite3.connect(self.db()) as db:
            total = db.execute("SELECT COUNT(*) FROM judgments").fetchone()[0]
            newest = db.execute("SELECT label FROM judgments ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(total, 5)
        self.assertEqual(newest[0], "l11")

    def test_prune_removes_only_old_rows(self) -> None:
        ledger.record_judgment(
            self.root, task="dialogue_intent", label="old", created_at="2020-01-01T00:00:00+00:00"
        )
        ledger.record_judgment(self.root, task="dialogue_intent", label="new")
        result = ledger.prune(self.root, 30)
        self.assertEqual(result["judgments"], 1)
        remaining = ledger.export_task(self.root, "dialogue_intent")
        self.assertEqual([s["label"] for s in remaining], ["new"])
        self.assertEqual(ledger.prune(self.root, 0)["judgments"], 0)

    def test_self_evaluate_is_read_only(self) -> None:
        # Same contract as the shared assert_evaluation helper (which lives in a
        # file another engineer currently has mid-edit), inlined here.
        from datetime import datetime

        started = datetime.now(UTC)
        with (
            patch("builtins.open", side_effect=AssertionError("hook performed I/O")),
            patch.object(Path, "open", side_effect=AssertionError("hook performed I/O")),
            patch("sqlite3.connect", side_effect=AssertionError("hook opened a database")),
            patch("subprocess.run", side_effect=AssertionError("hook invoked hardware")),
            patch("urllib.request.build_opener", side_effect=AssertionError("hook used network")),
        ):
            report = ledger.self_evaluate()
        self.assertEqual(
            set(report),
            {
                "module",
                "domain",
                "current_version",
                "known_limitations",
                "improvement_directions",
                "last_evaluated_at",
            },
        )
        self.assertEqual(report["module"], "learning_ledger")
        for key in ("known_limitations", "improvement_directions"):
            self.assertTrue(report[key])
            self.assertTrue(all(isinstance(item, str) and item.strip() for item in report[key]))
        self.assertGreaterEqual(datetime.fromisoformat(report["last_evaluated_at"]), started)
        self.assertIn("original text", " ".join(report["known_limitations"]))


class ModelRegistryTests(LedgerTestCase):
    def test_only_candidate_status_is_accepted(self) -> None:
        self.assertIsNone(
            ledger.record_model(
                self.root, task="dialogue_intent", kind="setfit", metrics={}, baseline={},
                status="active",
            )
        )
        model_id = ledger.record_model(
            self.root, task="dialogue_intent", kind="setfit", metrics={"acc": 0.8}, baseline={}
        )
        self.assertIsInstance(model_id, int)
        record = ledger.model_record(self.root, model_id)  # type: ignore[arg-type]
        assert record is not None
        self.assertEqual(record["status"], "candidate")
        self.assertEqual(record["metrics"], {"acc": 0.8})


if __name__ == "__main__":
    unittest.main()
