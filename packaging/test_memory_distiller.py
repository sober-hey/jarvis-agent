from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest import mock

import context_limits
import memory_distiller
from memory_distiller import (
    STRICT_JSON_SUFFIX,
    MemoryDistiller,
    ModelOutputError,
    assess_support,
    evidence_text,
    parse_model_json,
)


def extraction(*, key: str = "bedtime", refs: list[str] | None = None) -> str:
    return json.dumps(
        {
            "preferences": [{"key": key, "value": "23:00", "evidence_ids": refs or []}],
            "hypotheses": [],
            "patterns": [],
        }
    )


class FakeProfile:
    def __init__(self) -> None:
        self.facts: list[dict[str, object]] = []

    @contextmanager
    def connection(self, write: bool = False):
        yield None

    def upsert(self, **fields: object) -> dict[str, object]:
        self.facts.append(fields)
        return {"applied": True}

    def upsert_in_transaction(self, db: object, **fields: object) -> dict[str, object]:
        self.facts.append(fields)
        return {"applied": True}


class FakeHypotheses:
    def __init__(self) -> None:
        self.items: list[dict[str, object]] = []

    def propose(self, **fields: object) -> None:
        self.items.append(fields)


class ParseModelJsonTests(unittest.TestCase):
    def test_strict_object_and_null_are_accepted(self) -> None:
        self.assertEqual(parse_model_json('{"a": 1}'), {"a": 1})
        self.assertIsNone(parse_model_json("null"))

    def test_fence_preamble_and_trailing_prose_are_tolerated(self) -> None:
        text = 'Here is the result:\n```json\n{"preferences": [], "hypotheses": []}\n```\nDone.'
        self.assertEqual(parse_model_json(text), {"preferences": [], "hypotheses": []})
        self.assertEqual(parse_model_json('Result: {"a": 1} — hope that helps'), {"a": 1})

    def test_trailing_commas_are_repaired_without_touching_strings(self) -> None:
        text = '{"a": ",}", "b": [1, 2,],}'
        self.assertEqual(parse_model_json(text), {"a": ",}", "b": [1, 2]})

    def test_prose_and_trailing_commas_can_be_combined(self) -> None:
        text = 'Result follows: {"a": ",}", "b": [1, 2,],} End of result.'
        self.assertEqual(parse_model_json(text), {"a": ",}", "b": [1, 2]})

    def test_truncated_output_reports_a_safe_reason(self) -> None:
        for text in ('{"preferences": [', '{"preferences": [{"key": "private-data'):
            with self.subTest(text=text):
                with self.assertRaisesRegex(ModelOutputError, "truncated") as raised:
                    parse_model_json(text)
                self.assertNotIn("private-data", str(raised.exception))

    def test_control_characters_inside_strings_are_tolerated(self) -> None:
        self.assertEqual(parse_model_json('{"a": "line\nbreak"}'), {"a": "line\nbreak"})

    def test_bom_is_ignored(self) -> None:
        self.assertEqual(parse_model_json('\ufeff{"a": 1}'), {"a": 1})

    def test_unparseable_output_raises_model_output_error(self) -> None:
        for text in ('{"preferences": [', "not json at all", "", '{"a": NaN}'):
            with self.subTest(text=text):
                with self.assertRaises(ModelOutputError):
                    parse_model_json(text)

    def test_truncated_outer_document_is_never_salvaged_from_nested_object(self) -> None:
        with self.assertRaisesRegex(ModelOutputError, "truncated"):
            parse_model_json('{"preferences": [], "hypotheses": [], "partial": {"ok": true}')

    def test_escaped_quotes_and_delimiters_inside_strings_are_preserved(self) -> None:
        value = {"text": 'quote " and backslash \\ and comma ,} and bracket ]'}
        self.assertEqual(parse_model_json("Result: " + json.dumps(value)[:-1] + ",} Done."), value)

    def test_non_text_output_is_rejected(self) -> None:
        with self.assertRaises(ModelOutputError):
            parse_model_json(None)  # type: ignore[arg-type]


class MemoryDistillerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="distill-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.root.chmod(0o700)
        self.db = sqlite3.connect(self.root / "mind.db")
        self.db.execute(
            "CREATE TABLE entries (seq INTEGER PRIMARY KEY AUTOINCREMENT, "
            "id TEXT NOT NULL UNIQUE, category TEXT NOT NULL, created_at TEXT NOT NULL, "
            "source TEXT NOT NULL, payload TEXT NOT NULL, refs TEXT NOT NULL)"
        )
        self.ids = []
        for number in range(3):
            identity = f"entry-{number}"
            self.ids.append(identity)
            self.db.execute(
                "INSERT INTO entries(id,category,created_at,source,payload,refs) "
                "VALUES(?,?,?,?,?,?)",
                (
                    identity,
                    "thought",
                    "2026-10-19T00:00:00+00:00",
                    "unit",
                    # Fictional evidence spelling the fixture extraction below
                    # (MEM-002: extracted text must be supported by its source).
                    json.dumps(
                        {
                            "text": "Fixture bedtime 23:00; a fixture observation may recur. "
                            + "x" * 600
                        }
                    ),
                    "[]",
                ),
            )
        self.db.commit()
        self.db.close()
        self.profile = FakeProfile()
        self.hypotheses = FakeHypotheses()
        self.distiller = MemoryDistiller(self.root, self.profile, self.hypotheses, max_entries=10)
        # One observation per request: each record carries 512 bytes of payload.
        self.limits = mock.patch.object(context_limits, "CHAT_CONTEXT_BYTE_LIMIT", 1800)
        self.limits.start()
        self.addCleanup(self.limits.stop)

    def state(self) -> dict[str, object]:
        path = self.root / "distillation_log.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def test_decorated_replies_succeed_without_repair_calls(self) -> None:
        for decorate in (
            lambda text: "```json\n" + text + "\n```",
            lambda text: "Explanation before.\n" + text + "\nExplanation after.",
            lambda text: "Result: " + text[:-1] + ",} Done.",
        ):
            with self.subTest(decorate=decorate):
                self.distiller.log_path.unlink(missing_ok=True)
                with mock.patch.object(
                    memory_distiller, "distillation_model", return_value=decorate(extraction())
                ) as model:
                    result = self.distiller.distill()
                self.assertEqual(model.call_count, 3)
                self.assertEqual(result.entries_processed, 3)
                self.assertIsNone(result.error)

    def test_persistence_failure_does_not_acknowledge_failed_batch(self) -> None:
        def fail(**fields: object) -> None:
            raise OSError("fixture persistence failure")

        with (
            mock.patch.object(memory_distiller, "distillation_model", return_value=extraction()),
            mock.patch.object(self.profile, "upsert", side_effect=fail),
        ):
            with self.assertRaises(OSError):
                self.distiller.distill()
        self.assertNotIn("last_entry_id", self.state())
        self.assertTrue(self.distiller.get_trigger_check())
        with mock.patch.object(memory_distiller, "distillation_model", return_value=extraction()):
            self.assertEqual(self.distiller.distill().entries_processed, 3)

    def test_real_stores_retry_after_checkpoint_failure_without_duplicate_hypothesis(self) -> None:
        import product_home
        from hypothesis_engine import HypothesisEngine
        from sir_profile import SirProfile

        # Scratch is a test-owned host fixture; leave all other root/path/mode
        # checks intact and never open the operator's product root.
        with mock.patch.object(product_home, "protected_paths", return_value=()):
            profile = SirProfile(self.root)
            hypotheses = HypothesisEngine(self.root)
        distiller = MemoryDistiller(self.root, profile, hypotheses, max_entries=3)
        self.limits.stop()  # Exercise one real cross-store batch, not three fixture-sized requests.
        output = json.loads(extraction())
        output["hypotheses"] = [
            {
                "claim": "A fixture observation may recur",
                "basis": "Fixture evidence only",
                "evidence_ids": [self.ids[0]],
            }
        ]
        with (
            mock.patch.object(
                memory_distiller, "distillation_model", return_value=json.dumps(output)
            ),
            mock.patch.object(distiller, "_checkpoint", side_effect=OSError("checkpoint fixture")),
        ):
            with self.assertRaises(OSError):
                distiller.distill()
        self.assertNotIn("last_entry_id", self.state())
        with mock.patch.object(
            memory_distiller, "distillation_model", return_value=json.dumps(output)
        ):
            resumed = distiller.distill()
        self.assertEqual(resumed.entries_processed, 3)
        with profile.connection() as db:
            fact = db.execute("SELECT source,evidence_ids FROM facts").fetchone()
            self.assertEqual(fact["source"], "inferred")
            self.assertEqual(json.loads(fact["evidence_ids"]), self.ids)
            self.assertEqual(db.execute("SELECT count(*) FROM facts").fetchone()[0], 1)
        with hypotheses.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM hypotheses").fetchone()[0], 1)
        self.assertEqual(self.state()["last_entry_id"], self.ids[-1])

    def test_daemon_worker_records_reason_and_retains_retryable_entries(self) -> None:
        import threading
        from types import SimpleNamespace

        from daemon_wiring import Wiring

        logged: list[tuple[str, dict[str, object]]] = []
        worker = SimpleNamespace(
            memory_distiller=self.distiller,
            _distillation_lock=threading.Lock(),
            _distillation_running=True,
            _distillation_retry_at=0.0,
            log=lambda event, **fields: logged.append((event, fields)),
        )
        with mock.patch.object(
            memory_distiller, "distillation_model", return_value='{"preferences": ['
        ):
            Wiring._run_distillation(worker)
        self.assertFalse(worker._distillation_running)
        self.assertGreater(worker._distillation_retry_at, 0)
        self.assertEqual(logged[0][1]["error"], "ModelOutputError:truncated")
        self.assertEqual(logged[0][1]["entries"], 0)
        self.assertEqual(logged[0][1]["pending"], 3)
        self.assertTrue(self.distiller.get_trigger_check())

    def test_malformed_reply_is_repaired_by_one_bounded_retry(self) -> None:
        prompts: list[str] = []

        def model(root: Path, prompt: str) -> str:
            prompts.append(prompt)
            return '{"preferences": [' if len(prompts) == 1 else extraction()

        with mock.patch.object(memory_distiller, "distillation_model", model):
            result = self.distiller.distill()

        self.assertEqual(len(prompts), 4)
        self.assertTrue(prompts[1].endswith(STRICT_JSON_SUFFIX))
        self.assertLessEqual(len(prompts[1].encode("utf-8")), 1800)
        self.assertIsNone(result.error)
        self.assertEqual(result.entries_processed, 3)
        self.assertEqual(result.pending_entries, 0)
        self.assertEqual(result.preferences_written, 3)

    def test_persistent_garbage_stops_the_round_without_losing_entries(self) -> None:
        calls = 0

        def model(root: Path, prompt: str) -> str:
            nonlocal calls
            calls += 1
            return "I cannot comply with JSON today."

        with mock.patch.object(memory_distiller, "distillation_model", model):
            result = self.distiller.distill()

        # Only the first batch is attempted (plus its single repair), not all three.
        self.assertEqual(calls, 2)
        self.assertEqual(result.error, "ModelOutputError:invalid_json")
        self.assertEqual(result.entries_processed, 0)
        self.assertEqual(result.pending_entries, 3)
        self.assertIsNone(result.last_entry_id)
        self.assertEqual(self.profile.facts, [])
        self.assertNotIn("last_entry_id", self.state())
        self.assertEqual(self.state()["pending_entries"], 3)
        self.assertEqual(self.state()["last_error"], result.error)
        self.assertTrue(self.distiller.get_trigger_check())

    def test_truncated_batch_reports_reason_without_advancing_checkpoint(self) -> None:
        with mock.patch.object(
            memory_distiller, "distillation_model", return_value='{"preferences": ['
        ):
            result = self.distiller.distill()
        self.assertEqual(result.error, "ModelOutputError:truncated")
        self.assertEqual(result.entries_processed, 0)
        self.assertEqual(result.pending_entries, 3)
        self.assertNotIn("last_entry_id", self.state())

    def test_cold_start_failure_retries_same_entries_after_new_arrivals_and_restart(self) -> None:
        self.distiller.max_entries = 2
        with mock.patch.object(
            memory_distiller, "distillation_model", return_value='{"preferences": ['
        ):
            failed = self.distiller.distill()
        self.assertEqual(failed.entries_processed, 0)
        self.assertNotIn("last_entry_id", self.state())
        with closing(sqlite3.connect(self.root / "mind.db")) as db:
            db.execute(
                "INSERT INTO entries(id,category,created_at,source,payload,refs) VALUES(?,?,?,?,?,?)",
                ("new-arrival", "thought", "2026-10-19T00:01:00+00:00", "unit", "{}", "[]"),
            )
            db.commit()
        restarted = MemoryDistiller(self.root, self.profile, self.hypotheses, max_entries=2)
        prompts = []

        def model(root: Path, prompt: str) -> str:
            prompts.append(prompt)
            return extraction()

        with mock.patch.object(memory_distiller, "distillation_model", model):
            resumed = restarted.distill()
        observations = [
            row["id"]
            for prompt in prompts
            for row in json.loads(prompt.split("OBSERVATIONS_JSON:\n", 1)[1])
        ]
        self.assertEqual(observations, self.ids[1:])
        self.assertEqual(resumed.entries_processed, 2)
        self.assertEqual(self.state()["last_entry_id"], self.ids[2])

    def test_pending_small_tail_remains_triggerable(self) -> None:
        with mock.patch.object(
            memory_distiller, "distillation_model", side_effect=[extraction(), "{", "{"]
        ):
            self.distiller.distill()
        self.assertTrue(self.distiller.get_trigger_check())
        with mock.patch.object(memory_distiller, "distillation_model", return_value=extraction()):
            self.distiller.distill()
        self.assertFalse(self.distiller.get_trigger_check())

    def test_raw_sensor_events_are_excluded_and_cursor_passes_them(self) -> None:
        with closing(sqlite3.connect(self.root / "mind.db")) as db:
            db.executemany(
                "INSERT INTO entries(id,category,created_at,source,payload,refs) VALUES(?,?,?,?,?,?)",
                [
                    (
                        "sensor-overland",
                        "event",
                        "2026-10-19T00:01:00+00:00",
                        "senses:overland",
                        json.dumps({"text": "raw location"}),
                        "[]",
                    ),
                    (
                        "sensor-health",
                        "event",
                        "2026-10-19T00:02:00+00:00",
                        "senses:health",
                        json.dumps({"text": "raw health"}),
                        "[]",
                    ),
                    (
                        "ordinary-event",
                        "event",
                        "2026-10-19T00:03:00+00:00",
                        "unit",
                        json.dumps({"text": "Fixture bedtime 23:00; ordinary event."}),
                        "[]",
                    ),
                ],
            )
            db.commit()
        prompts: list[str] = []

        def model(root: Path, prompt: str) -> str:
            prompts.append(prompt)
            return extraction()

        with mock.patch.object(memory_distiller, "distillation_model", side_effect=model):
            result = self.distiller.distill()

        observed = [
            item
            for prompt in prompts
            for item in json.loads(prompt.partition("OBSERVATIONS_JSON:\n")[2])
        ]
        self.assertEqual(result.entries_processed, 4)
        self.assertNotIn("sensor-overland", {item["id"] for item in observed})
        self.assertNotIn("sensor-health", {item["id"] for item in observed})
        self.assertEqual(self.state()["last_entry_id"], "ordinary-event")

    def test_only_raw_sensor_events_do_not_trigger_a_model_call(self) -> None:
        root = self.root / "sensors-only"
        root.mkdir()
        with closing(sqlite3.connect(root / "mind.db")) as db:
            db.execute(
                "CREATE TABLE entries (seq INTEGER PRIMARY KEY AUTOINCREMENT, "
                "id TEXT NOT NULL UNIQUE, category TEXT NOT NULL, created_at TEXT NOT NULL, "
                "source TEXT NOT NULL, payload TEXT NOT NULL, refs TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT INTO entries(id,category,created_at,source,payload,refs) VALUES(?,?,?,?,?,?)",
                [
                    ("sensor-overland", "event", "2026-10-19T00:00:00+00:00", "senses:overland", "{}", "[]"),
                    ("sensor-health", "thought", "2026-10-19T00:01:00+00:00", "senses:health", "{}", "[]"),
                ],
            )
            db.commit()
        distiller = MemoryDistiller(root, FakeProfile(), FakeHypotheses(), max_entries=10)

        with mock.patch.object(memory_distiller, "distillation_model") as model:
            result = distiller.distill()

        model.assert_not_called()
        self.assertEqual(result.entries_processed, 0)
        self.assertIsNone(result.error)
        self.assertFalse(distiller.get_trigger_check())

    def test_failed_later_batch_keeps_earlier_progress_and_pending_tail(self) -> None:
        replies = [extraction(), '{"preferences": [', '{"preferences": [']

        def model(root: Path, prompt: str) -> str:
            return replies.pop(0)

        with mock.patch.object(memory_distiller, "distillation_model", model):
            result = self.distiller.distill()

        state = self.state()
        self.assertEqual(result.error, "ModelOutputError:truncated")
        self.assertEqual(result.entries_processed, 1)
        self.assertEqual(result.pending_entries, 2)
        self.assertEqual(len(self.profile.facts), 1)
        self.assertEqual(state["last_entry_id"], self.ids[0])
        self.assertEqual(state["entries_processed"], 1)
        self.assertEqual(state["preferences_written"], 1)

        # The next round resumes at entry-1 and does not replay entry-0.
        with mock.patch.object(
            memory_distiller, "distillation_model", lambda root, prompt: extraction()
        ):
            resumed = self.distiller.distill()

        self.assertIsNone(resumed.error)
        self.assertEqual(resumed.entries_processed, 2)
        self.assertEqual(resumed.pending_entries, 0)
        self.assertEqual(len(self.profile.facts), 3)
        self.assertEqual(self.state()["last_entry_id"], self.ids[2])

    def test_provider_failure_propagates_and_keeps_finished_batches(self) -> None:
        calls = 0

        def model(root: Path, prompt: str) -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                return extraction()
            raise RuntimeError("DistillationModelUnavailable")

        with mock.patch.object(memory_distiller, "distillation_model", model):
            with self.assertRaises(RuntimeError):
                self.distiller.distill()

        self.assertEqual(self.state()["last_entry_id"], self.ids[0])
        self.assertEqual(len(self.profile.facts), 1)

    def test_unknown_evidence_id_triggers_repair_not_a_crash(self) -> None:
        replies = [extraction(refs=["not-an-entry"])]

        def model(root: Path, prompt: str) -> str:
            return replies.pop(0) if replies else extraction()

        with mock.patch.object(memory_distiller, "distillation_model", model):
            result = self.distiller.distill()

        self.assertIsNone(result.error)
        self.assertEqual(result.entries_processed, 3)
        self.assertEqual(self.profile.facts[0]["evidence_ids"], [self.ids[0]])




class SupportGuardTests(unittest.TestCase):
    """MEM-002 (independent-review batch K follow-up): extracted text must be
    spelled from its cited evidence (fictional data); hard rules are
    unconditional, the two soft lexical-overlap signals are OR-tolerant."""

    def verdict(self, claim: str, evidence: str, **kwargs: object) -> dict[str, object]:
        return assess_support(claim, [evidence], **kwargs)

    def test_faithful_extractions_pass(self) -> None:
        evidence = "我每天早上喜欢喝黑咖啡，不加糖"
        for claim in ("喜欢喝黑咖啡", "Sir 早上喝黑咖啡", "早上喝黑咖啡，不加糖", "Sir 习惯早上喝黑咖啡"):
            with self.subTest(claim=claim):
                self.assertEqual(self.verdict(claim, evidence)["reasons"], [])
        self.assertTrue(self.verdict("bedtime 23:00", "Fixture bedtime 23:00")["supported"])
        # The 4 independent-review examples that a stricter first cut rejected.
        for claim, evidence in (
            ("早上喝咖啡", "早上来杯咖啡吧"),
            ("开会时别打扰", "开会的时候别打扰我"),
            ("Sir 通常11点睡觉", "我一般十一点就睡了"),  # Chinese-numeral normalization
            ("Sir 不喜欢被打扰", "开会的时候别打扰我"),  # not a polarity flip
        ):
            with self.subTest(claim=claim):
                self.assertTrue(self.verdict(claim, evidence)["supported"])

    def test_fabricated_preference_is_rejected(self) -> None:
        verdict = self.verdict("Sir 喜欢喝黑咖啡", "今天下午去公园散步了")
        self.assertFalse(verdict["supported"])
        self.assertIn("unsupported_cjk_char", verdict["reasons"])
        self.assertIn("low_bigram_support", verdict["reasons"])
        # A short addition that still keeps most bigrams intact is accepted
        # (OR-tolerant soft rule: this is the designed trade-off); an addition
        # severe enough to break bigram overlap too is still rejected.
        swapped = self.verdict("喜欢喝威士忌", "我喜欢喝黑咖啡")
        self.assertIn("unsupported_cjk_char", swapped["reasons"])
        self.assertIn("low_bigram_support", swapped["reasons"])

    def test_new_numbers_terms_and_flipped_polarity_are_hard_rejections(self) -> None:
        self.assertEqual(self.verdict("23:00 睡觉", "我十一点睡觉")["reasons"], ["unsupported_number"])
        self.assertEqual(
            self.verdict("在 Contoso 加班", "我在公司加班")["reasons"], ["unsupported_term"]
        )
        self.assertIn("polarity_mismatch", self.verdict("喜欢咖啡", "我不喜欢咖啡")["reasons"])
        self.assertTrue(self.verdict("不喜欢咖啡", "我不喜欢咖啡")["supported"])
        # A guard that cannot judge must not approve (nanoMuse #270).
        self.assertEqual(self.verdict("Sir 喜欢", "我喜欢")["reasons"], ["no_judgeable_content"])
        # Hard rules apply unconditionally, including to hypotheses.
        for claim, evidence in (
            ("23:00 睡觉", "我十一点睡觉"),
            ("在 Contoso 加班", "我在公司加班"),
            ("喜欢咖啡", "我不喜欢咖啡"),
        ):
            with self.subTest(claim=claim):
                self.assertFalse(self.verdict(claim, evidence, hard_only=True)["supported"])

    def test_hypotheses_skip_the_soft_pair(self) -> None:
        # A hypothesis is expected to use words the observation did not; the
        # soft new-char/bigram pair is skipped for it ("hypotheses 只套硬规则").
        claim, evidence = "Sir 或许钟爱晨间阅读", "我早上喜欢看书"
        self.assertFalse(self.verdict(claim, evidence, hard_only=False)["supported"])
        self.assertTrue(self.verdict(claim, evidence, hard_only=True)["supported"])

    def test_paraphrase_boundary(self) -> None:
        # Accepted: swapping only a framing/modality word keeps every fact word.
        self.assertTrue(self.verdict("Sir 喜欢喝咖啡", "我爱喝咖啡")["supported"])
        # Also accepted: the OR-tolerant soft pair forgives a single new
        # character (偏) when the bigram overlap otherwise stays reasonable --
        # the documented trade-off versus the pre-review all-AND guard.
        self.assertTrue(self.verdict("偏爱咖啡", "我爱喝咖啡")["supported"])
        # Rejected: every character exists, but recombined into a new phrase
        # with no shared bigram at all.
        recombined = self.verdict("热黑咖啡", "黑色的猫，白色的茶杯")
        self.assertEqual(recombined["reasons"], ["unsupported_cjk_char", "low_bigram_support"])
        self.assertEqual(recombined["bigram_ratio"], 0.0)
        # At the new default threshold (0.5) a 0.5 ratio alone already passes
        # (ratio < min_ratio is strict); min_ratio is still tunable, shown here
        # against a claim whose new-char count already exceeds its floor (so
        # the OR-tolerant rule's outcome actually turns on the ratio).
        boundary = self.verdict("黑咖啡", "黑色的猫，白色的咖啡杯")
        self.assertEqual(boundary["bigram_ratio"], 0.5)
        self.assertTrue(boundary["supported"])
        self.assertFalse(
            self.verdict("热黑咖啡加糖", "黑色的猫，白色的咖啡杯", min_ratio=0.5)["supported"]
        )
        self.assertTrue(
            self.verdict("热黑咖啡加糖", "黑色的猫，白色的咖啡杯", min_ratio=0.2)["supported"]
        )

    def test_evidence_uses_payload_values_not_keys(self) -> None:
        text = evidence_text({"sense_event": {"payload": {"text": "散步", "steps": 4200}}})
        self.assertIn("散步", text)
        self.assertIn("4200", text)
        self.assertNotIn("sense_event", text)


class SupportGuardDistillTests(unittest.TestCase):
    setUp = MemoryDistillerTests.setUp
    state = MemoryDistillerTests.state

    def reply(self) -> str:
        return json.dumps(
            {
                "preferences": [
                    {"key": "bedtime", "value": "23:00", "evidence_ids": []},
                    {"key": "drink", "value": "Sir 喜欢喝黑咖啡", "evidence_ids": []},
                ],
                "hypotheses": [
                    {"claim": "Sir 每周去健身房三次", "basis": "fixture", "evidence_ids": []}
                ],
                "patterns": [],
            },
            ensure_ascii=False,
        )

    def test_enforce_mode_drops_unsupported_items_with_machine_readable_log(self) -> None:
        with (
            mock.patch.dict(os.environ, {"JARVIS_DISTILL_GUARD_MODE": "enforce"}),
            mock.patch.object(memory_distiller, "distillation_model", return_value=self.reply()),
        ):
            result = self.distiller.distill()
        self.assertIsNone(result.error)
        self.assertEqual(result.entries_processed, 3)
        # "23:00" and the hypothesis (no hard-rule violation) are kept each of
        # the 3 batches; only the unrelated "喜欢喝黑咖啡" preference is dropped.
        self.assertEqual(result.preferences_written, 3)
        self.assertEqual(result.hypotheses_proposed, 3)
        self.assertEqual(result.items_rejected, 3)
        self.assertEqual(result.items_would_reject, 0)
        self.assertEqual({fact["value"] for fact in self.profile.facts}, {"23:00"})
        state = self.state()
        self.assertEqual(state["guard_mode"], "enforce")
        self.assertEqual(state["items_rejected"], 3)
        rejected = state["rejected_items"]
        assert isinstance(rejected, list)
        self.assertEqual({r["kind"] for r in rejected}, {"preferences"})
        self.assertTrue(all(r["reasons"] and r["evidence_ids"] for r in rejected))
        log = (self.root / "distillation_log.json").read_text(encoding="utf-8")
        self.assertNotIn("黑咖啡", log)

    def test_shadow_mode_is_the_default_and_never_drops(self) -> None:
        with mock.patch.object(memory_distiller, "distillation_model", return_value=self.reply()):
            result = self.distiller.distill()  # no JARVIS_DISTILL_GUARD_MODE set
        self.assertIsNone(result.error)
        self.assertEqual(result.items_rejected, 0)
        self.assertEqual(result.items_would_reject, 3)
        # Nothing is dropped in shadow mode: all 3 batches' preferences persist.
        self.assertEqual({fact["value"] for fact in self.profile.facts}, {"23:00", "Sir 喜欢喝黑咖啡"})
        state = self.state()
        self.assertEqual(state["guard_mode"], "shadow")
        self.assertEqual(state["items_would_reject"], 3)
        would_reject = state["would_reject_items"]
        assert isinstance(would_reject, list)
        self.assertTrue(all(r["would_reject"] and r["reasons"] for r in would_reject))
        log = (self.root / "distillation_log.json").read_text(encoding="utf-8")
        self.assertNotIn("黑咖啡", log)  # diagnostics never carry the raw text

    def test_off_mode_skips_the_check_entirely(self) -> None:
        with (
            mock.patch.dict(os.environ, {"JARVIS_DISTILL_GUARD_MODE": "off"}),
            mock.patch.object(memory_distiller, "distillation_model", return_value=self.reply()),
        ):
            result = self.distiller.distill()
        self.assertEqual(result.items_rejected, 0)
        self.assertEqual(result.items_would_reject, 0)
        self.assertEqual({fact["value"] for fact in self.profile.facts}, {"23:00", "Sir 喜欢喝黑咖啡"})


DIALOGUE_CONFIG = {
    "model": "deepseek-flash",
    "provider": "custom",
    "base_url": "https://api.deepseek.com",
    "api_mode": "chat_completions",
    "context_length": 131072,
    "reasoning_effort": None,
}
# The data root's product config still names a retired backup line: the shape of
# the production incident (distillation asked for deepseek-flash, the data-root
# product config served deepseek-v4.1-flash, so resolve_route refused).
STALE_CONFIG = {
    **DIALOGUE_CONFIG,
    "model": "deepseek-v4.1-flash",
    "base_url": "https://77api.example.com/v1",
}


def stale_snapshot() -> SimpleNamespace:
    return SimpleNamespace(values=dict(STALE_CONFIG))


class DistillationRouteTests(unittest.TestCase):
    """Distillation follows the dialogue lane; the product config is only a fallback."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="distill-route-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.root.chmod(0o700)
        self.route: memory_distiller.ModelRoute = cast(
            memory_distiller.ModelRoute,
            memory_distiller.dialogue_route(
                DIALOGUE_CONFIG, key_file=Path("/tmp/dialogue-key-fixture")
            ),
        )

    def test_stale_product_config_rejects_the_distill_model_without_a_route(self) -> None:
        # Baseline of the outage: no explicit route + mismatched product config.
        with (
            mock.patch.object(memory_distiller, "_product_model_id", return_value="deepseek-flash"),
            mock.patch("product_config.read_config", return_value=stale_snapshot()),
        ):
            with self.assertRaisesRegex(RuntimeError, "no configured product route") as raised:
                memory_distiller._model_worker(self.root, "prompt")
        self.assertIn("DistillationModelUnavailable", str(raised.exception))
        self.assertIn("ValueError", str(raised.exception))

    def test_dialogue_route_resolves_even_when_the_product_config_disagrees(self) -> None:
        calls: list[tuple[str, dict[str, object], str]] = []

        def fake_execute(text: str, config: dict[str, object], key_path: str, root: Path) -> str:
            calls.append((text, dict(config), key_path))
            return "distilled"

        with (
            mock.patch("product_config.read_config", return_value=stale_snapshot()),
            mock.patch("task_scheduler.execute_task", side_effect=fake_execute),
        ):
            output = memory_distiller._model_worker(self.root, "prompt", self.route)

        self.assertEqual(output, "distilled")
        self.assertEqual(len(calls), 1)
        _, config, key_path = calls[0]
        self.assertEqual(config["model"], "deepseek-flash")
        self.assertEqual(config["base_url"], "https://api.deepseek.com")
        self.assertEqual(key_path, "/tmp/dialogue-key-fixture")

    def test_fallback_uses_the_product_config_model_not_a_hardcoded_id(self) -> None:
        from model_registry import ModelRegistry

        ModelRegistry(self.root).upsert(
            "deepseek-v4.1-flash",
            provider="custom",
            name="deepseek-v4.1-flash",
            task_types=["fast"],
            key_path="/tmp/product-key-fixture",
            has_key=1,
        )
        seen: list[str] = []

        def fake_execute(text: str, config: dict[str, object], key_path: str, root: Path) -> str:
            seen.append(str(config["model"]))
            return "ok"

        with (
            mock.patch("product_config.read_config", return_value=stale_snapshot()),
            mock.patch("task_scheduler.execute_task", side_effect=fake_execute),
        ):
            self.assertEqual(memory_distiller._model_worker(self.root, "prompt"), "ok")
        self.assertEqual(seen, ["deepseek-v4.1-flash"])

    def test_unavailable_everywhere_reports_a_sanitized_reason(self) -> None:
        def unreadable(*args: object, **kwargs: object) -> object:
            raise ValueError("product config unreadable /etc/jarvis/config.json")

        with mock.patch("product_config.read_config", side_effect=unreadable):
            with self.assertRaises(RuntimeError) as raised:
                memory_distiller._model_worker(self.root, "prompt")
        message = str(raised.exception)
        self.assertIn("DistillationModelUnavailable", message)
        self.assertIn("ValueError", message)
        self.assertIn("product config unreadable", message)
        self.assertNotIn("/etc/jarvis", message)  # no absolute paths in diagnostics

    def test_distiller_forwards_its_route_to_the_model_call(self) -> None:
        distiller = MemoryDistiller(
            self.root, FakeProfile(), FakeHypotheses(), model_route=self.route
        )
        seen: list[object] = []

        def fake_model(root: Path, prompt: str, *, route: object = None) -> str:
            seen.append(route)
            return extraction()

        with mock.patch.object(memory_distiller, "distillation_model", side_effect=fake_model):
            self.assertEqual(distiller._call_model("prompt"), extraction())
        self.assertEqual(seen, [self.route])

        legacy = MemoryDistiller(self.root, FakeProfile(), FakeHypotheses())
        with mock.patch.object(
            memory_distiller, "distillation_model", return_value="plain"
        ) as plain:
            self.assertEqual(legacy._call_model("prompt"), "plain")
        plain.assert_called_once_with(self.root, "prompt")

    def test_child_reads_the_route_from_its_environment(self) -> None:
        seen: list[object] = []

        def fake_worker(root: Path, prompt: str, route: object = None) -> str:
            seen.append(route)
            return "text"

        with (
            mock.patch.object(memory_distiller, "_model_worker", side_effect=fake_worker),
            mock.patch.dict(
                os.environ, {memory_distiller.ROUTE_ENV: json.dumps(self.route.payload())}
            ),
        ):
            self.assertEqual(memory_distiller._worker_main(self.root, "prompt"), 0)
        self.assertEqual(seen[0], self.route)

    def test_route_travels_in_the_child_environment_not_in_argv(self) -> None:
        completed = SimpleNamespace(returncode=0, stdout="text", stderr="")
        with mock.patch.object(memory_distiller.subprocess, "run", return_value=completed) as run:
            self.assertEqual(
                memory_distiller.distillation_model(self.root, "prompt", route=self.route), "text"
            )
        command = run.call_args.args[0]
        env = run.call_args.kwargs["env"]
        self.assertNotIn("/tmp/dialogue-key-fixture", " ".join(command))
        self.assertNotIn("api.deepseek.com", " ".join(command))
        self.assertEqual(
            memory_distiller.ModelRoute.from_payload(json.loads(env[memory_distiller.ROUTE_ENV])),
            self.route,
        )
        self.assertEqual(run.call_args.kwargs["input"], "prompt")

    def test_failed_child_keeps_only_the_prefixed_sanitized_reason(self) -> None:
        completed = SimpleNamespace(
            returncode=1,
            stdout="",
            stderr=(
                "Traceback (most recent call last):\n"
                "  File \"/opt/jarvis/private.py\", line 1, in <module>\n"
                "distill-error: RuntimeError: DistillationModelUnavailable: ValueError: no route\n"
                "provider body with private context"
            ),
        )
        with mock.patch.object(memory_distiller.subprocess, "run", return_value=completed):
            with self.assertRaises(RuntimeError) as raised:
                memory_distiller.distillation_model(self.root, "prompt", route=self.route)
        message = str(raised.exception)
        self.assertIn("no route", message)
        self.assertNotIn("private context", message)
        self.assertNotIn("Traceback", message)

    def test_dialogue_route_requires_a_key_file_and_valid_product_config(self) -> None:
        self.assertIsNone(memory_distiller.dialogue_route(DIALOGUE_CONFIG, key_file=None))
        broken = {**DIALOGUE_CONFIG, "base_url": "http://api.deepseek.com"}
        self.assertIsNone(
            memory_distiller.dialogue_route(broken, key_file=Path("/tmp/dialogue-key-fixture"))
        )
        self.assertIsNone(
            memory_distiller.dialogue_route({"model": "x"}, key_file=Path("/tmp/key"))
        )

    def test_daemon_prefers_the_dialogue_key_file_over_the_daemon_key(self) -> None:
        import daemon_wiring

        daemon_key = Path("/tmp/daemon-key-fixture")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JARVIS_DIALOGUE_KEY_FILE", None)
            route = daemon_wiring.dialogue_distill_route(DIALOGUE_CONFIG, key_file=daemon_key)
            assert route is not None
            self.assertEqual(route.key_path, str(daemon_key))

            os.environ["JARVIS_DIALOGUE_KEY_FILE"] = "/tmp/dialogue-key-fixture"
            route = daemon_wiring.dialogue_distill_route(DIALOGUE_CONFIG, key_file=daemon_key)
            assert route is not None
            self.assertEqual(route.key_path, "/tmp/dialogue-key-fixture")

            os.environ.pop("JARVIS_DIALOGUE_KEY_FILE", None)
        self.assertIsNone(daemon_wiring.dialogue_distill_route(DIALOGUE_CONFIG, key_file=None))

    def test_daemon_error_event_carries_the_reason(self) -> None:
        import threading

        import daemon_wiring

        class BrokenDistiller:
            def distill(self) -> None:
                raise RuntimeError(
                    "DistillationModelUnavailable: ValueError: "
                    "Selected model has no configured product route"
                )

        logged: list[tuple[str, dict[str, object]]] = []
        worker = SimpleNamespace(
            memory_distiller=BrokenDistiller(),
            _distillation_lock=threading.Lock(),
            _distillation_running=True,
            _distillation_retry_at=0.0,
            _distillation_failures=0,
            # No data root on this fake: the failure alert must stay a no-op.
            root=None,
            log=lambda event, **fields: logged.append((event, fields)),
        )
        daemon_wiring.Wiring._run_distillation(worker)
        self.assertEqual(logged[0][0], "memory_distillation_error")
        fields = logged[0][1]
        self.assertEqual(fields["error_type"], "RuntimeError")
        self.assertEqual(fields["consecutive_failures"], 1)
        self.assertIn("no configured product route", str(fields["error"]))
        self.assertIn("ValueError", str(fields["error"]))


class DistillationBackoffTests(unittest.TestCase):
    """A wedged model root must not retry every five minutes forever.

    2026-11-13→11-22: every attempt was refused by an unresolved attempt
    placeholder, and the only trace was one daemon.log line per 300s.
    """

    def test_backoff_doubles_and_caps(self) -> None:
        import daemon_wiring

        self.assertEqual(daemon_wiring._distillation_retry_delay(0), 300.0)
        self.assertEqual(daemon_wiring._distillation_retry_delay(1), 300.0)
        self.assertEqual(daemon_wiring._distillation_retry_delay(2), 600.0)
        self.assertEqual(daemon_wiring._distillation_retry_delay(3), 1200.0)
        self.assertEqual(
            daemon_wiring._distillation_retry_delay(99), daemon_wiring.DISTILL_RETRY_MAX_SECONDS
        )

    def test_third_consecutive_failure_alerts_and_success_resets(self) -> None:
        import threading

        import daemon_wiring

        class Broken:
            def distill(self) -> None:
                raise RuntimeError("DistillationModelUnavailable: root has 1 unknown attempt")

        class Working:
            def distill(self) -> object:
                return SimpleNamespace(
                    preferences_written=0,
                    hypotheses_proposed=0,
                    entries_processed=0,
                    pending_entries=1,
                    skipped_entries=0,
                    error=None,
                )

        folder = tempfile.TemporaryDirectory(prefix="distill-alert-")
        self.addCleanup(folder.cleanup)
        worker = SimpleNamespace(
            memory_distiller=Broken(),
            _distillation_lock=threading.Lock(),
            _distillation_running=True,
            _distillation_retry_at=0.0,
            _distillation_failures=0,
            _distill_cap=600,
            root=Path(folder.name),
            log=lambda event, **fields: None,
        )
        worker._alert_distillation_failure = lambda reason: (
            daemon_wiring.Wiring._alert_distillation_failure(worker, reason)
        )
        ledger = Path(folder.name) / "system-alerts.jsonl"
        daemon_wiring.Wiring._run_distillation(worker)
        daemon_wiring.Wiring._run_distillation(worker)
        self.assertFalse(ledger.exists(), "one or two failures must stay out of Sir's alert console")
        daemon_wiring.Wiring._run_distillation(worker)
        self.assertEqual(worker._distillation_failures, 3)
        self.assertTrue(ledger.is_file(), "the third consecutive failure must be visible")
        rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "memory_distiller")
        self.assertIn("连续失败 3 次", rows[0]["message"])

        worker.memory_distiller = Working()
        daemon_wiring.Wiring._run_distillation(worker)
        self.assertEqual(worker._distillation_failures, 0)


class DistillationThroughputTests(unittest.TestCase):
    """把 1.16 万条积压追平的三处改动（2026-11-22）。"""

    def _worker(self, distiller, *, failures=0, fallback=None):
        import threading as _threading

        import daemon_wiring

        worker = SimpleNamespace(
            memory_distiller=distiller,
            _distillation_lock=_threading.Lock(),
            _distillation_running=True,
            _distillation_retry_at=0.0,
            _distillation_failures=failures,
            _distill_fallback_route=fallback,
            root=None,
            log=lambda event, **fields: None,
        )
        worker._alert_distillation_failure = lambda reason: None
        worker._retry_distillation_with = (
            lambda route: daemon_wiring.Wiring._retry_distillation_with(worker, route)
        )
        return worker

    def test_max_entries_is_configurable_and_clamped(self) -> None:
        import daemon_wiring

        self.assertEqual(daemon_wiring.distill_max_entries({}), 200)
        self.assertEqual(
            daemon_wiring.distill_max_entries({"JARVIS_DISTILL_MAX_ENTRIES": "400"}), 400
        )
        self.assertEqual(
            daemon_wiring.distill_max_entries({"JARVIS_DISTILL_MAX_ENTRIES": "99999"}),
            daemon_wiring.MAX_DISTILL_MAX_ENTRIES,
        )
        self.assertEqual(daemon_wiring.distill_max_entries({"JARVIS_DISTILL_MAX_ENTRIES": "0"}), 1)
        self.assertEqual(
            daemon_wiring.distill_max_entries({"JARVIS_DISTILL_MAX_ENTRIES": "abc"}),
            daemon_wiring.DEFAULT_DISTILL_MAX_ENTRIES,
        )

    def test_fallback_route_comes_from_the_config_file(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch

        import daemon_wiring
        import product_config as pc

        route = {
            "model": "deepseek-flash",
            "provider": "custom",
            "base_url": "https://api.deepseek.com",
            "api_mode": "chat_completions",
            "context_length": 65536,
            "reasoning_effort": "low",
        }
        snapshot = SimpleNamespace(
            fallbacks=(
                SimpleNamespace(values=route, key_file="/etc/jarvis/deepseek-official.key"),
                SimpleNamespace(
                    values={**route, "api_mode": "anthropic_messages"},
                    key_file="/etc/jarvis/x.key",
                ),
            )
        )
        with patch.object(pc, "read_config", return_value=snapshot):
            fallback = daemon_wiring.fallback_distill_route("/etc/jarvis/config.json")
        self.assertIsNotNone(fallback, "配置里有 chat_completions 备用线路就该拿到")
        self.assertEqual(fallback.model_id, "deepseek-flash")
        self.assertEqual(fallback.key_path, "/etc/jarvis/deepseek-official.key")
        self.assertIsNone(daemon_wiring.fallback_distill_route(None))

    def test_fallback_route_skips_when_config_is_unreadable(self) -> None:
        from unittest.mock import patch

        import daemon_wiring
        import product_config as pc

        with patch.object(pc, "read_config", side_effect=OSError("gone")):
            self.assertIsNone(daemon_wiring.fallback_distill_route("/etc/jarvis/config.json"))

    def test_backlog_schedules_a_catchup_round(self) -> None:
        import time as _time

        import daemon_wiring

        class Backlogged:
            model_route = "primary"

            def distill(self):
                return SimpleNamespace(
                    preferences_written=0,
                    hypotheses_proposed=0,
                    entries_processed=200,
                    pending_entries=500,
                    skipped_entries=0,
                    error=None,
                )

        worker = self._worker(Backlogged())
        before = _time.monotonic()
        daemon_wiring.Wiring._run_distillation(worker)
        self.assertLessEqual(
            worker._distillation_retry_at, before + daemon_wiring.DISTILL_CATCHUP_RETRY_SECONDS + 1
        )
        self.assertEqual(worker._distillation_failures, 0)

    def test_degraded_generation_retries_on_the_fallback_route(self) -> None:
        import daemon_wiring

        class Degrading:
            def __init__(self) -> None:
                self.model_route = "primary"
                self.calls = 0

            def distill(self):
                self.calls += 1
                if self.model_route == "primary":
                    raise RuntimeError(
                        "DistillationModelUnavailable: 任务执行失败：模型生成已降级，任务未完成"
                    )
                return SimpleNamespace(
                    preferences_written=1,
                    hypotheses_proposed=0,
                    entries_processed=200,
                    pending_entries=0,
                    skipped_entries=0,
                    error=None,
                )

        distiller = Degrading()
        worker = self._worker(distiller, fallback="fallback-route")
        daemon_wiring.Wiring._run_distillation(worker)
        self.assertEqual(distiller.calls, 2, "主线路降级后应当换备用线路再来一轮")
        self.assertEqual(worker._distillation_failures, 0, "备用线路成功就不算失败")
        self.assertEqual(distiller.model_route, "fallback-route")

    def test_non_degraded_failure_does_not_switch_route(self) -> None:
        import daemon_wiring

        class Broken:
            def __init__(self) -> None:
                self.model_route = "primary"
                self.calls = 0

            def distill(self):
                self.calls += 1
                raise RuntimeError("DistillationModelUnavailable: 数据根有 1 个结果未知的调用")

        distiller = Broken()
        worker = self._worker(distiller, fallback="fallback-route")
        daemon_wiring.Wiring._run_distillation(worker)
        self.assertEqual(distiller.calls, 1, "不是降级就不该换线路重试")
        self.assertEqual(worker._distillation_failures, 1)


class DistillationSkipWindowTests(unittest.TestCase):
    """A catch-up round can leave an operator-excluded stretch unprocessed."""

    WINDOW = "2026-10-28T11:00:00+08:00/2026-10-28T13:30:00+08:00"

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="distill-skip-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.root.chmod(0o700)
        self.ids = ["entry-before", "entry-in-1", "entry-in-2", "entry-after"]
        stamps = [
            "2026-10-28T10:00:00+08:00",
            "2026-10-28T11:30:00+08:00",
            "2026-10-28T12:45:00+08:00",
            "2026-10-28T14:00:00+08:00",
        ]
        db = sqlite3.connect(self.root / "mind.db")
        db.execute(
            "CREATE TABLE entries (seq INTEGER PRIMARY KEY AUTOINCREMENT, "
            "id TEXT NOT NULL UNIQUE, category TEXT NOT NULL, created_at TEXT NOT NULL, "
            "source TEXT NOT NULL, payload TEXT NOT NULL, refs TEXT NOT NULL)"
        )
        for identity, stamp in zip(self.ids, stamps, strict=True):
            db.execute(
                "INSERT INTO entries(id,category,created_at,source,payload,refs) "
                "VALUES(?,?,?,?,?,?)",
                (
                    identity,
                    "thought",
                    stamp,
                    "unit",
                    json.dumps({"text": "Fixture observation " + "x" * 300}),
                    "[]",
                ),
            )
        db.commit()
        db.close()
        # Cursor just before the excluded window, as a catch-up would leave it.
        (self.root / "distillation_log.json").write_text(
            json.dumps({"last_entry_id": self.ids[0], "pending_entries": 0}), encoding="utf-8"
        )
        self.distiller = MemoryDistiller(
            self.root, FakeProfile(), FakeHypotheses(), max_entries=10
        )

    def state(self) -> dict[str, object]:
        return json.loads((self.root / "distillation_log.json").read_text(encoding="utf-8"))

    def test_excluded_window_is_skipped_without_a_model_call(self) -> None:
        with (
            mock.patch.dict(os.environ, {memory_distiller.SKIP_WINDOWS_ENV: self.WINDOW}),
            mock.patch.object(
                memory_distiller, "distillation_model", return_value=extraction()
            ) as model,
        ):
            result = self.distiller.distill()
        self.assertEqual(model.call_count, 1)  # only the post-window observation
        self.assertEqual(result.entries_processed, 1)
        self.assertEqual(result.skipped_entries, 2)
        self.assertEqual(self.state()["last_entry_id"], self.ids[3])

    def test_without_the_switch_every_observation_is_distilled(self) -> None:
        with mock.patch.object(
            memory_distiller, "distillation_model", return_value=extraction()
        ) as model:
            result = self.distiller.distill()
        self.assertEqual(model.call_count, 1)
        self.assertEqual(result.entries_processed, 3)
        self.assertEqual(self.state()["last_entry_id"], self.ids[3])

    def test_skip_window_text_must_be_aware_ordered_and_complete(self) -> None:
        for raw in (
            "2026-10-28T11:00:00",
            "2026-10-28T11:00:00/2026-10-28T13:30:00",
            "2026-10-28T13:30:00+08:00/2026-10-28T11:00:00+08:00",
            "not-a-time/2026-10-28T13:30:00+08:00",
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    memory_distiller._parse_skip_windows(raw)
        self.assertEqual(
            len(
                memory_distiller._parse_skip_windows(
                    "2026-10-28T11:00:00+08:00/2026-10-28T13:30:00+08:00,"
                    "2026-10-29T09:00:00+08:00/2026-10-29T10:00:00+08:00"
                )
            ),
            2,
        )


if __name__ == "__main__":
    unittest.main()

