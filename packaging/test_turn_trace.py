"""turn_trace: recording, redaction, truncation/rotation and off-mode (F5)."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

ENTRY = Path(__file__).with_name("turn_trace.py")
_spec = importlib.util.spec_from_file_location("turn_trace_under_test", ENTRY)
if _spec is None or _spec.loader is None:
    raise RuntimeError("turn_trace module missing")
turn_trace = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(turn_trace)


def sample(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "attempt_id": "attempt-" + overrides.pop("suffix", "1"),
        "route_id": "primary",
        "phase": "chat",
        "source_channel": "web",
        "messages": [
            {"role": "system", "content": "你是 JARVIS。"},
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "你好，Sir。"},
        ],
        "response_text": "你好，Sir。",
        "reasoning_text": None,
        "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16},
        "model": "fake-model",
        "requested_model": "fake-model",
        "provider": "custom",
        "api_mode": "chat_completions",
        "reasoning_effort": "high",
        "generation_degraded": False,
        "session_id": "jarvis-timeline-abc",
        "model_request_state": "response_received",
        "timings_ms": {"total": 820},
        "l0": None,
    }
    base.update(overrides)
    return base


class TurnTraceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(dir=Path.home(), prefix=".jarvis-turn-trace-test-")
        self.root = Path(self.temp.name)
        self.root.chmod(0o700)
        self._env_patch = patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        os.environ.pop(turn_trace.ENV_MODE, None)
        os.environ.pop(turn_trace.ENV_RETENTION_DAYS, None)
        # Default to "on" mode for tests that need full content recording
        os.environ[turn_trace.ENV_MODE] = "on"

    def tearDown(self) -> None:
        self._env_patch.stop()
        self.temp.cleanup()

    # -- recording end to end -------------------------------------------------

    def test_record_then_list_and_detail_round_trip(self) -> None:
        self.assertTrue(turn_trace.record(self.root, sample()))
        summaries = turn_trace.list_summaries(self.root)
        self.assertEqual(len(summaries), 1)
        summary = summaries[0]
        self.assertEqual(summary["attempt_id"], "attempt-1")
        self.assertEqual(summary["phase"], "chat")
        self.assertEqual(summary["message_count"], 3)
        self.assertEqual(summary["elapsed_ms"], 820)
        self.assertEqual(summary["usage"]["total_tokens"], 16)
        self.assertIn("你好，Sir。", summary["preview"])

        detail = turn_trace.get_detail(self.root, "attempt-1")
        self.assertEqual(len(detail), 1)
        self.assertEqual(detail[0]["messages"][1]["content"], "你好")
        self.assertEqual(detail[0]["messages"][2]["role"], "assistant")

    def test_multiple_phases_share_one_attempt_id(self) -> None:
        turn_trace.record(self.root, sample(suffix="2", phase="chat"))
        turn_trace.record(self.root, sample(suffix="2", phase="extraction", messages=[]))
        detail = turn_trace.get_detail(self.root, "attempt-2")
        self.assertEqual({item["phase"] for item in detail}, {"chat", "extraction"})

    def test_list_filters_by_phase_and_since(self) -> None:
        turn_trace.record(
            self.root, sample(suffix="a", phase="chat", ts="2026-01-01T00:00:00+00:00")
        )
        turn_trace.record(
            self.root, sample(suffix="b", phase="extraction", ts="2026-01-02T00:00:00+00:00")
        )
        chat_only = turn_trace.list_summaries(self.root, phase="chat")
        self.assertEqual([s["attempt_id"] for s in chat_only], ["attempt-a"])
        recent = turn_trace.list_summaries(self.root, since="2026-01-02T00:00:00+00:00")
        self.assertEqual([s["attempt_id"] for s in recent], ["attempt-b"])

    def test_unknown_attempt_id_returns_empty(self) -> None:
        turn_trace.record(self.root, sample())
        self.assertEqual(turn_trace.get_detail(self.root, "does-not-exist"), [])

    # -- privacy: credential guard and redaction -----------------------------

    def test_record_containing_the_live_secret_is_dropped_whole(self) -> None:
        secret = "FAKE-FULL-SECRET-VALUE-0123456789"
        entry = sample(response_text=f"the key is {secret} right there")
        written = turn_trace.record(self.root, entry, secret=secret)
        self.assertFalse(written)
        self.assertEqual(turn_trace.list_summaries(self.root), [])
        self.assertEqual(turn_trace.get_detail(self.root, entry["attempt_id"]), [])

    def test_record_without_the_secret_present_is_kept(self) -> None:
        secret = "FAKE-FULL-SECRET-VALUE-0123456789"
        entry = sample(response_text="ordinary reply with no credential")
        self.assertTrue(turn_trace.record(self.root, entry, secret=secret))
        self.assertEqual(len(turn_trace.list_summaries(self.root)), 1)

    def test_other_ambient_credential_values_are_redacted_not_dropped(self) -> None:
        with patch.dict(os.environ, {"AMAP_API_KEY": "ambient-secret-value-should-not-leak"}):
            entry = sample(
                response_text="see ambient-secret-value-should-not-leak in the output"
            )
            self.assertTrue(turn_trace.record(self.root, entry, secret="FAKE-DIFFERENT-KEY"))
        detail = turn_trace.get_detail(self.root, entry["attempt_id"])
        self.assertEqual(len(detail), 1)
        self.assertNotIn("ambient-secret-value-should-not-leak", detail[0]["response_text"])
        self.assertIn("[REDACTED]", detail[0]["response_text"])

    # -- truncation and size caps ---------------------------------------------

    def test_oversize_field_is_truncated_with_marker(self) -> None:
        entry = sample(response_text="x" * (turn_trace.MAX_FIELD_BYTES + 5000))
        self.assertTrue(turn_trace.record(self.root, entry))
        detail = turn_trace.get_detail(self.root, entry["attempt_id"])
        self.assertEqual(len(detail), 1)
        stored = detail[0]["response_text"]
        self.assertLessEqual(len(stored.encode("utf-8")), turn_trace.MAX_FIELD_BYTES + 64)
        self.assertIn("turn_trace_truncated", stored)

    def test_record_too_large_overall_becomes_a_stub_not_a_corrupt_line(self) -> None:
        huge_messages = [
            {"role": "user", "content": "y" * turn_trace.MAX_FIELD_BYTES} for _ in range(6)
        ]
        entry = sample(messages=huge_messages, response_text="z" * turn_trace.MAX_FIELD_BYTES)
        self.assertTrue(turn_trace.record(self.root, entry))
        detail = turn_trace.get_detail(self.root, entry["attempt_id"])
        self.assertEqual(len(detail), 1)
        self.assertTrue(detail[0].get("oversize_dropped"))
        current = self.root / turn_trace.DIR_NAME / turn_trace.CURRENT_NAME
        for line in current.read_text("utf-8").splitlines():
            json.loads(line)  # every stored line must remain valid JSON

    # -- rotation and total-size budget --------------------------------------

    def test_file_rotates_once_past_the_per_file_cap(self) -> None:
        directory = self.root / turn_trace.DIR_NAME
        directory.mkdir(mode=0o700)
        current = directory / turn_trace.CURRENT_NAME
        current.write_bytes(b"x" * (turn_trace.MAX_FILE_BYTES + 1))
        os.chmod(current, 0o600)
        turn_trace.record(self.root, sample(suffix="rotate"))
        rotated = list(directory.glob("trace-*.jsonl"))
        self.assertEqual(len(rotated), 1)
        # The oversize file was rotated away; the next write recreates a
        # fresh, small current file rather than reusing the rotated one.
        turn_trace.record(self.root, sample(suffix="rotate-2"))
        self.assertLess(current.stat().st_size, turn_trace.MAX_FILE_BYTES)

    def test_total_budget_evicts_oldest_rotated_file(self) -> None:
        directory = self.root / turn_trace.DIR_NAME
        directory.mkdir(mode=0o700)
        chunk = turn_trace.MAX_TOTAL_BYTES // 3 + 1024
        old_path = directory / "trace-1000000000-aaaaaaaa.jsonl"
        old_path.write_bytes(b"a" * chunk)
        os.chmod(old_path, 0o600)
        os.utime(old_path, (1_000_000_000, 1_000_000_000))
        new_path = directory / "trace-2000000000-bbbbbbbb.jsonl"
        new_path.write_bytes(b"b" * chunk)
        os.chmod(new_path, 0o600)
        os.utime(new_path, (2_000_000_000, 2_000_000_000))
        current = directory / turn_trace.CURRENT_NAME
        current.write_bytes(b"c" * (turn_trace.MAX_FILE_BYTES + chunk))
        os.chmod(current, 0o600)
        turn_trace.record(self.root, sample(suffix="budget"))
        self.assertFalse(old_path.exists())
        self.assertTrue(new_path.exists())

    def test_retention_days_purges_old_rotated_files(self) -> None:
        os.environ[turn_trace.ENV_RETENTION_DAYS] = "1"
        directory = self.root / turn_trace.DIR_NAME
        directory.mkdir(mode=0o700)
        stale = directory / "trace-111-stale.jsonl"
        stale.write_text('{"attempt_id":"old"}\n')
        os.chmod(stale, 0o600)
        old_time = __import__("time").time() - 10 * 86400
        os.utime(stale, (old_time, old_time))
        turn_trace.record(self.root, sample(suffix="fresh"))
        self.assertFalse(stale.exists())

    # -- directory/file permissions ------------------------------------------

    def test_store_directory_and_file_are_private(self) -> None:
        turn_trace.record(self.root, sample())
        directory = self.root / turn_trace.DIR_NAME
        info = directory.stat()
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o700)
        current = directory / turn_trace.CURRENT_NAME
        self.assertEqual(stat.S_IMODE(current.stat().st_mode), 0o600)

    # -- off mode: zero writes -------------------------------------------------

    def test_off_mode_never_writes_or_lists_anything(self) -> None:
        os.environ[turn_trace.ENV_MODE] = "off"
        written = turn_trace.record(self.root, sample())
        self.assertFalse(written)
        self.assertFalse((self.root / turn_trace.DIR_NAME).exists())
        self.assertEqual(turn_trace.list_summaries(self.root), [])

    def test_mode_defaults_to_shadow_without_the_env_var(self) -> None:
        # This test explicitly checks the default when no env var is set
        os.environ.pop(turn_trace.ENV_MODE, None)
        self.assertEqual(turn_trace.mode(), "shadow")

    def test_unknown_mode_value_falls_back_to_shadow(self) -> None:
        os.environ[turn_trace.ENV_MODE] = "maybe"
        self.assertEqual(turn_trace.mode(), "shadow")

    def test_shadow_mode_records_only_metrics_no_content(self) -> None:
        os.environ[turn_trace.ENV_MODE] = "shadow"
        entry = sample(response_text="this should not appear", reasoning_text="neither should this")
        written = turn_trace.record(self.root, entry)
        self.assertTrue(written)
        detail = turn_trace.get_detail(self.root, entry["attempt_id"])
        self.assertEqual(len(detail), 1)
        # In shadow mode, content fields should not be present
        self.assertNotIn("response_text", detail[0])
        self.assertNotIn("reasoning_text", detail[0])
        self.assertNotIn("messages", detail[0])
        # But metrics should be
        self.assertIn("attempt_id", detail[0])
        self.assertIn("phase", detail[0])
        self.assertIn("message_count", detail[0])
        self.assertIn("messages_bytes", detail[0])
        # elapsed_ms is derived from timings_ms in shadow mode
        self.assertIn("elapsed_ms", detail[0])
        # no_capture is only present in failed traces (_record_failed_trace), not regular records
        # This is expected behavior - don't assert on it here

    def test_shadow_mode_keeps_l0_lookup_record(self) -> None:
        """The l0 hit record must survive the shadow whitelist (dlg-l0)."""
        os.environ[turn_trace.ENV_MODE] = "shadow"
        record = {
            "mode": "shadow",
            "hits": [{"intent": "address", "text": "运转台：https://ops.example/"}],
        }
        entry = sample(l0=record)
        self.assertTrue(turn_trace.record(self.root, entry))
        detail = turn_trace.get_detail(self.root, entry["attempt_id"])
        self.assertEqual(detail[0]["l0"], record)
        summaries = turn_trace.list_summaries(self.root)
        self.assertEqual(summaries[0]["l0"], record)

    def test_shadow_mode_failed_trace_includes_elapsed_ms_and_no_capture(self) -> None:
        """Test that _record_failed_trace entries in shadow mode contain elapsed_ms and no_capture."""
        os.environ[turn_trace.ENV_MODE] = "shadow"
        entry = {
            "attempt_id": "failed-attempt",
            "route_id": "primary",
            "phase": "pre_dispatch",
            "source_channel": "web",
            "result_state": "validation_failed",
            "elapsed_ms": 123,
            "no_capture": True,
        }
        written = turn_trace.record(self.root, entry)
        self.assertTrue(written)
        detail = turn_trace.get_detail(self.root, entry["attempt_id"])
        self.assertEqual(len(detail), 1)
        self.assertEqual(detail[0]["elapsed_ms"], 123)
        self.assertEqual(detail[0]["no_capture"], True)
        # Content fields should not be present
        self.assertNotIn("response_text", detail[0])
        self.assertNotIn("reasoning_text", detail[0])
        self.assertNotIn("messages", detail[0])

    # -- Mutation tests: these should FAIL if the corresponding guard is removed --

    def test_shadow_mode_whitelist_includes_elapsed_ms_and_no_capture(self) -> None:
        """Mutation test: if elapsed_ms/no_capture are removed from whitelist, this fails.

        The shadow mode whitelist in _record_shadow must include elapsed_ms and no_capture
        so that failed traces (pre-dispatch refusals, child failures) are recorded properly.
        """
        os.environ[turn_trace.ENV_MODE] = "shadow"
        entry = {
            "attempt_id": "whitelist-test",
            "route_id": "primary",
            "phase": "pre_dispatch",
            "source_channel": "web",
            "result_state": "validation_failed",
            "elapsed_ms": 456,
            "no_capture": True,
            # These should NOT appear in shadow mode
            "response_text": "should be dropped",
            "reasoning_text": "should be dropped",
            "messages": [{"role": "user", "content": "should be dropped"}],
        }
        written = turn_trace.record(self.root, entry)
        self.assertTrue(written)
        detail = turn_trace.get_detail(self.root, entry["attempt_id"])
        self.assertEqual(len(detail), 1)
        # These fields MUST be present (whitelist includes them)
        self.assertIn("elapsed_ms", detail[0])
        self.assertIn("no_capture", detail[0])
        self.assertEqual(detail[0]["elapsed_ms"], 456)
        self.assertEqual(detail[0]["no_capture"], True)
        # These MUST NOT be present (not in whitelist)
        self.assertNotIn("response_text", detail[0])
        self.assertNotIn("reasoning_text", detail[0])
        self.assertNotIn("messages", detail[0])

    def test_shadow_mode_drops_content_fields(self) -> None:
        """Mutation test: if shadow mode stops dropping content, this fails.

        In shadow mode, response_text, reasoning_text, and messages should
        never be written to the durable store.
        """
        os.environ[turn_trace.ENV_MODE] = "shadow"
        entry = sample(
            response_text="this must not appear in shadow mode",
            reasoning_text="neither must this",
            messages=[{"role": "user", "content": "nor this"}]
        )
        written = turn_trace.record(self.root, entry)
        self.assertTrue(written)
        detail = turn_trace.get_detail(self.root, entry["attempt_id"])
        self.assertEqual(len(detail), 1)
        self.assertNotIn("response_text", detail[0])
        self.assertNotIn("reasoning_text", detail[0])
        self.assertNotIn("messages", detail[0])

    # -- recording never raises, even when the filesystem misbehaves --------

    def test_record_failure_is_swallowed_and_never_raises(self) -> None:
        # A file where the directory should be makes mkdir/stat fail inside
        # _record; record() must still return False, not propagate.
        blocker = self.root / turn_trace.DIR_NAME
        blocker.write_text("not a directory")
        try:
            written = turn_trace.record(self.root, sample())
            self.assertFalse(written)
        finally:
            blocker.unlink()

    def test_list_and_detail_never_raise_on_corrupt_store(self) -> None:
        directory = self.root / turn_trace.DIR_NAME
        directory.mkdir(mode=0o700)
        (directory / turn_trace.CURRENT_NAME).write_text("not json at all\n{broken")
        self.assertEqual(turn_trace.list_summaries(self.root), [])
        self.assertEqual(turn_trace.get_detail(self.root, "anything"), [])

    # -- purge / CLI -----------------------------------------------------------

    def test_purge_removes_store_and_raw_capture_files(self) -> None:
        turn_trace.record(self.root, sample())
        raw_dir = self.root / turn_trace.RAW_CAPTURE_DIR_NAME
        raw_dir.mkdir(mode=0o700, exist_ok=True)
        (raw_dir / "leftover.json").write_text("{}")
        removed = turn_trace.purge(self.root)
        self.assertGreaterEqual(removed, 2)
        self.assertEqual(turn_trace.list_summaries(self.root), [])
        self.assertFalse(any(raw_dir.iterdir())) if raw_dir.exists() else None

    def test_cli_tail_show_and_purge(self) -> None:
        turn_trace.record(self.root, sample(suffix="cli"))
        out = []
        with patch("builtins.print", side_effect=lambda *a, **k: out.append(" ".join(map(str, a)))):
            code = turn_trace.main(["--data-dir", str(self.root), "tail", "5"])
        self.assertEqual(code, 0)
        self.assertTrue(out)
        parsed = json.loads(out[0])
        self.assertEqual(parsed["attempt_id"], "attempt-cli")

        out.clear()
        with patch("builtins.print", side_effect=lambda *a, **k: out.append(" ".join(map(str, a)))):
            code = turn_trace.main(["--data-dir", str(self.root), "show", "attempt-cli"])
        self.assertEqual(code, 0)
        detail = json.loads(out[0])
        self.assertEqual(detail[0]["attempt_id"], "attempt-cli")

        out.clear()
        with patch("builtins.print", side_effect=lambda *a, **k: out.append(" ".join(map(str, a)))):
            code = turn_trace.main(["--data-dir", str(self.root), "show", "no-such-attempt"])
        self.assertEqual(code, 1)

        with patch("builtins.print"):
            code = turn_trace.main(["--data-dir", str(self.root), "purge"])
        self.assertEqual(code, 0)
        self.assertEqual(turn_trace.list_summaries(self.root), [])

    def test_self_evaluate_reports_closed_checks(self) -> None:
        report = turn_trace.self_evaluate()
        self.assertTrue(report["ok"])
        self.assertIn("mode", report)
        self.assertIn("retention_days", report)

    # -- late judge backfill (judge off the critical path) --------------------

    def _current_lines(self) -> list[str]:
        current = self.root / turn_trace.DIR_NAME / turn_trace.CURRENT_NAME
        return [line for line in current.read_text("utf-8").splitlines() if line.strip()]

    def test_judge_backfill_appends_one_line_and_leaves_the_call_row_alone(self) -> None:
        self.assertTrue(turn_trace.record(self.root, sample(suffix="jb")))
        original = self._current_lines()
        self.assertEqual(len(original), 1)

        judge = {"kind": "new_task", "confidence": 0.8, "source": "model"}
        self.assertTrue(
            turn_trace.record_judge_backfill(
                self.root,
                attempt_id="attempt-jb",
                judge=judge,
                secret="FAKE-ONLY-NONSECRET-TEST-KEY",
                elapsed_ms=1004.5,
                source_channel="web",
            )
        )
        lines = self._current_lines()
        self.assertEqual(len(lines), 2)
        # Append-only: the earlier line is byte-for-byte unchanged, in place.
        self.assertEqual(lines[0], original[0])

        call_row = json.loads(lines[0])
        self.assertNotIn("judge", call_row)
        self.assertNotIn("record_kind", call_row)

        backfill = json.loads(lines[1])
        self.assertEqual(backfill["attempt_id"], "attempt-jb")
        self.assertEqual(backfill["record_kind"], turn_trace.RECORD_KIND_JUDGE_BACKFILL)
        self.assertEqual(backfill["phase"], turn_trace.JUDGE_PHASE)
        self.assertEqual(backfill["judge"], judge)
        self.assertEqual(backfill["elapsed_ms"], 1004.5)
        self.assertNotIn("messages", backfill)

        detail = turn_trace.get_detail(self.root, "attempt-jb")
        self.assertEqual([item.get("record_kind") for item in detail], [None, "judge_backfill"])
        self.assertEqual(
            [item.get("phase") for item in detail], ["chat", turn_trace.JUDGE_PHASE]
        )

    def test_judge_backfill_is_not_a_second_model_call_in_the_list(self) -> None:
        turn_trace.record(self.root, sample(suffix="two"))
        turn_trace.record_judge_backfill(
            self.root, attempt_id="attempt-two", judge={"kind": "chat", "source": "model"}
        )
        summaries = turn_trace.list_summaries(self.root)
        self.assertEqual([item["attempt_id"] for item in summaries], ["attempt-two"])
        self.assertEqual(summaries[0]["phase"], "chat")
        # Backfill rows are annotations, not calls: never listed, not even when
        # phase="judge" is asked for directly (get_detail still shows them).
        self.assertEqual(turn_trace.list_summaries(self.root, phase=turn_trace.JUDGE_PHASE), [])

    def test_judge_backfill_in_shadow_mode_keeps_the_marker_and_the_verdict(self) -> None:
        os.environ[turn_trace.ENV_MODE] = "shadow"
        turn_trace.record(self.root, sample(suffix="sh"))
        self.assertTrue(
            turn_trace.record_judge_backfill(
                self.root,
                attempt_id="attempt-sh",
                judge={"kind": "amend", "confidence": 0.4, "source": "model"},
            )
        )
        backfill = json.loads(self._current_lines()[-1])
        self.assertEqual(backfill["record_kind"], turn_trace.RECORD_KIND_JUDGE_BACKFILL)
        self.assertEqual(backfill["phase"], turn_trace.JUDGE_PHASE)
        self.assertEqual(backfill["judge"]["kind"], "amend")

    def test_judge_backfill_rejects_bad_input_and_off_mode(self) -> None:
        turn_trace.record(self.root, sample(suffix="bad"))
        before = self._current_lines()
        self.assertFalse(
            turn_trace.record_judge_backfill(self.root, attempt_id="", judge={"kind": "chat"})
        )
        self.assertFalse(
            turn_trace.record_judge_backfill(
                self.root, attempt_id="attempt-bad", judge={}
            )
        )
        self.assertEqual(self._current_lines(), before)

        os.environ[turn_trace.ENV_MODE] = "off"
        self.assertFalse(
            turn_trace.record_judge_backfill(
                self.root, attempt_id="attempt-bad", judge={"kind": "chat", "source": "model"}
            )
        )
        self.assertEqual(self._current_lines(), before)


if __name__ == "__main__":
    unittest.main()
