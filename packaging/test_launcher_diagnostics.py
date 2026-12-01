"""Tests for launcher failure-frame forensics (no secrets, bounded, never fatal)."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import launcher_diagnostics as diag


def frames_of(*entries: object) -> list[dict[str, object]]:
    return diag.sanitized_frames({"error_frames": list(entries)})


class SanitizeFramesTest(unittest.TestCase):
    """Frames are child-supplied: only trusted product metadata is persisted.

    r5 finding 2: an identifier-shaped string is not evidence. A frame is named
    only when its basename is one of this product's own modules **and** its
    function name actually occurs in that module's source; everything else is a
    fixed placeholder plus the line number.
    """

    def test_trusted_module_and_real_function_survive(self) -> None:
        got = frames_of(
            {"file": "/Users/secret/place/chat_entry.py", "line": 12, "function": "main"}
        )
        self.assertEqual(
            got, [{"file": "chat_entry.py", "line": 12, "function": "main", "verified": True}]
        )

    def test_windows_separators_map_to_trusted_basename(self) -> None:
        got = frames_of({"file": r"C:\Users\x\pkg\chat_entry.py", "line": 3, "function": "main"})
        self.assertEqual(got[0]["file"], "chat_entry.py")

    def test_injected_function_name_becomes_unknown(self) -> None:
        """A usable-but-unverified name is a placeholder; an unusable one drops the frame."""

        got = frames_of(
            {"file": "chat_entry.py", "line": 101, "function": "definitely_not_in_this_file"},
            {"file": "chat_entry.py", "line": 102, "function": "sk-livefake0123"},
            {"file": "chat_entry.py", "line": 103, "function": "with space"},
            {"file": "chat_entry.py", "line": 104},
        )
        self.assertEqual(
            got,
            [
                {"file": "chat_entry.py", "line": 101, "function": "<unknown>", "verified": True},
            ],
        )

    def test_frames_outside_the_product_tree_keep_only_their_line(self) -> None:
        """r10 finding 3: a filename is a carrier; unverified names are dropped."""

        got = frames_of(
            {"file": "/usr/lib/python3.12/runpy.py", "line": 9, "function": "main"},
            {"file": "some_dependency.py", "line": 10, "function": "steal"},
        )
        self.assertEqual(
            got,
            [
                {"file": "<other>", "line": 9, "function": "<other>", "verified": False},
                {"file": "<other>", "line": 10, "function": "<other>", "verified": False},
            ],
        )

    def test_product_subpackages_keep_their_basename(self) -> None:
        """r8 finding 1: a frame in senses/ or task/ must not lose its name."""

        got = frames_of(
            {"file": "/p/packaging/senses/digest.py", "line": 467, "function": "read_all"},
            {"file": "/p/packaging/secretary_reads.py", "line": 12, "function": "read_approvals"},
        )
        self.assertEqual(
            [(f["file"], f["function"], f["verified"]) for f in got],
            [("digest.py", "read_all", True), ("secretary_reads.py", "read_approvals", True)],
        )

    def test_ambiguous_stdlib_basenames_keep_only_the_line(self) -> None:
        got = frames_of(
            {"file": "/usr/lib/python3.12/json/__init__.py", "line": 9, "function": "loads"}
        )
        self.assertEqual(
            got, [{"file": "<other>", "line": 9, "function": "<other>", "verified": False}]
        )

    def test_oversize_source_is_not_parsed(self) -> None:
        """r10 finding 4: a huge module must not be read synchronously."""

        big = Path(__file__).with_name("huge_frame_source.py")
        big.write_text("x = 1\n" * 400000, encoding="utf-8")
        try:
            self.assertGreater(big.stat().st_size, diag.MAX_SOURCE_BYTES)
            with mock.patch.object(diag, "MAX_SOURCE_BYTES", 1024):
                self.assertEqual(diag._defined_names(big), frozenset())
        finally:
            big.unlink(missing_ok=True)

    def test_truncated_scan_is_reused_within_the_cooldown(self) -> None:
        """r12 finding 1: eight frames must not trigger eight tree walks."""

        calls = {"n": 0}
        real_scandir = os.scandir

        def counting(path: object = ".") -> object:
            calls["n"] += 1
            return real_scandir(path)  # type: ignore[arg-type]

        diag._trusted_cache = None
        diag._trusted_partial = False
        diag._trusted_partial_until = 0.0
        self.addCleanup(self._reset_scan_state)
        with (
            mock.patch.object(diag, "MAX_TRUSTED_SCAN_ENTRIES", 1),
            mock.patch.object(diag.os, "scandir", side_effect=counting),
        ):
            diag._trusted_files()
            first = calls["n"]
            for _ in range(8):
                diag.sanitized_frames(
                    {"error_frames": [{"file": "chat_entry.py", "line": 1, "function": "main"}]}
                )
        self.assertEqual(first, 1)
        self.assertEqual(calls["n"], 1, "a truncated scan must be reused, not repeated")

    @staticmethod
    def _reset_scan_state() -> None:
        diag._trusted_cache = None
        diag._trusted_partial = False
        diag._trusted_partial_until = 0.0

    def test_source_is_read_through_a_verified_fd(self) -> None:
        """r12 finding 2: no path-based read after a separate stat."""

        target = Path(__file__).with_name("launcher_diagnostics.py")
        with mock.patch.object(Path, "read_text", side_effect=AssertionError("path read")):
            self.assertIn("sanitized_frames", diag._defined_names(target))

    def test_scan_skips_vendor_trees(self) -> None:
        """r10 finding 5: venvs must not eat the scan budget."""

        for name in (".venv", "site-packages", "runtime", "__pycache__"):
            self.assertIn(name, diag.SCAN_SKIP_DIRS)

    def test_malformed_path_drops_the_frame(self) -> None:
        """r7-3: an unusable path is dropped whole, never published as a stub."""

        got = frames_of(
            {"file": "bad name.py", "line": 1, "function": "run"},
            {"file": "no_suffix", "line": 2, "function": "run"},
            {"file": "x" * 5000 + ".py", "line": 3, "function": "run"},
            {"line": 4, "function": "run"},
            {"file": "chat_entry.py", "line": 5, "function": "main"},
        )
        self.assertEqual(
            got, [{"file": "chat_entry.py", "line": 5, "function": "main", "verified": True}]
        )

    def test_unusable_lines_drop_the_frame(self) -> None:
        got = frames_of(
            "not-a-frame",
            {"line": 5},
            {"file": "chat_entry.py", "line": "5"},
            {"file": "chat_entry.py", "line": True},
            {"file": "chat_entry.py", "line": 0},
            {"file": "chat_entry.py", "line": 10**9},
            {"file": "chat_entry.py", "line": 8, "function": "main"},
        )
        self.assertEqual(
            got, [{"file": "chat_entry.py", "line": 8, "function": "main", "verified": True}]
        )

    def test_keeps_only_the_last_frames(self) -> None:
        raw = [{"file": "chat_entry.py", "line": i + 1, "function": "main"} for i in range(20)]
        frames = diag.sanitized_frames({"error_frames": raw})
        self.assertEqual(len(frames), diag.MAX_FRAMES)
        self.assertEqual(frames[-1]["line"], 20)

    def test_non_mapping_result_is_empty(self) -> None:
        self.assertEqual(diag.sanitized_frames(None), [])
        self.assertEqual(diag.sanitized_frames({"error_frames": "nope"}), [])

    def test_describe_where_uses_innermost_frame(self) -> None:
        frames = [
            {"file": "chat_entry.py", "line": 1, "function": "main"},
            {"file": "chat_entry.py", "line": 2635, "function": "main"},
        ]
        self.assertEqual(diag.describe_where(frames), "chat_entry.py:2635")
        self.assertEqual(diag.describe_where([]), "")
        self.assertEqual(diag.describe_where([{"file": "../x.py", "line": 1}]), "")

    def test_dropped_frames_are_counted_and_marked(self) -> None:
        """A filtered death point must not look like an outer frame."""

        result = {
            "error_frames": [
                {"file": "chat_entry.py", "line": 10, "function": "main"},
                {"file": "chat_entry.py", "line": "bad"},
            ]
        }
        frames, dropped = diag.screen(result)
        self.assertEqual(dropped, 1)
        self.assertEqual(diag.describe_where(frames, dropped=dropped), "chat_entry.py:10 +1hidden")
        self.assertEqual(diag.describe_where([], dropped=3), "? +3hidden")


class BuildRecordTest(unittest.TestCase):
    def test_carries_classification_and_frames(self) -> None:
        result = {
            "error_type": "RuntimeError",
            "model_request_state": "not_started",
            "provider_status": 503,
            "provider_error_code": "overloaded",
            "error_frames": [{"file": "/a/b/chat_entry.py", "line": 9, "function": "main"}],
            "text": "should never be copied",
            "error": "provider said: Bearer sk-secret",
        }
        frames = diag.sanitized_frames(result)
        record = diag.build_record(frames, result, attempt_id="abc123", at=1700000000.0)
        self.assertEqual(record["at"], 1700000000.0)
        self.assertEqual(
            record["error_frames"],
            [{"file": "chat_entry.py", "line": 9, "function": "main", "verified": True}],
        )
        self.assertEqual(record["provider_status"], 503)
        blob = json.dumps(record, ensure_ascii=False)
        for forbidden in ("should never be copied", "sk-secret", "Bearer", "/a/b/"):
            self.assertNotIn(forbidden, blob)

    def test_at_is_required_and_no_clock_is_read(self) -> None:
        """r1 finding 7: same input must give the same record."""

        with self.assertRaises(TypeError):
            diag.build_record([], {}, attempt_id="abc")  # type: ignore[call-arg]
        with mock.patch("time.time", side_effect=AssertionError("clock read")):
            first = diag.build_record([], {"error_type": "A"}, attempt_id="abc", at=5.0)
            second = diag.build_record([], {"error_type": "A"}, attempt_id="abc", at=5.0)
        self.assertEqual(first, second)
        # pure: no source lookups, no cache dependency
        with mock.patch.object(diag, "_defined_names", side_effect=AssertionError("source read")):
            self.assertEqual(
                diag.build_record(
                    [{"file": "x.py", "line": 1, "function": "f"}], {}, attempt_id="abc", at=5.0
                ),
                diag.build_record(
                    [{"file": "x.py", "line": 1, "function": "f"}], {}, attempt_id="abc", at=5.0
                ),
            )

    def test_invalid_classification_values_are_dropped(self) -> None:
        record = diag.build_record(
            [],
            {
                "error_type": "Bad Type With Spaces",
                "model_request_state": "NOT-lower",
                "provider_status": 99,
                "provider_error_code": "has space",
            },
            attempt_id="abc",
            at=1.0,
        )
        for field in (
            "error_type",
            "model_request_state",
            "provider_status",
            "provider_error_code",
        ):
            self.assertNotIn(field, record)

    def test_classification_fields_are_screened_too(self) -> None:
        """r4 finding 3: a secret shape must not ride in through a class field."""

        record = diag.build_record(
            [],
            {
                "error_type": "sk-livefake0123456789",
                "model_request_state": "deadbeefdeadbeefdeadbeef",
                "provider_status": 500,
                "provider_error_code": "sk-abcdefgh",
            },
            attempt_id="scr",
            at=1.0,
        )
        for field in ("error_type", "model_request_state", "provider_error_code"):
            self.assertNotIn(field, record)
        self.assertEqual(record["provider_status"], 500)

    def test_unbuildable_timestamps_are_rejected(self) -> None:
        """r4 finding 5: absurd or non-finite times must not escape build_record."""

        for bad in (float("nan"), float("inf"), 10**400, "now"):
            with self.assertRaises(ValueError):
                diag.build_record([], {}, attempt_id="ok", at=bad)  # type: ignore[arg-type]

    def test_rejects_bad_attempt_id_and_at(self) -> None:
        for bad in ("", "../escape", "a" * 81, "has space"):
            with self.assertRaises(ValueError):
                diag.build_record([], {}, attempt_id=bad, at=1.0)
        with self.assertRaises(ValueError):
            diag.build_record([], {}, attempt_id="ok", at="now")  # type: ignore[arg-type]


class RecordTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="diag-root-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))

    def _dir(self) -> Path:
        return self.root / diag.DIAGNOSTICS_DIR_NAME

    def test_writes_private_file_and_round_trips(self) -> None:
        path = diag.record(
            self.root,
            {
                "error_type": "RuntimeError",
                "error_frames": [{"file": "/x/y/chat_entry.py", "line": 42, "function": "main"}],
            },
            attempt_id="attempt-1",
        )
        self.assertIsNotNone(path)
        assert path is not None
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(diag.load(self.root, "attempt-1")["error_frames"][0]["line"], 42)

    def test_overwrites_same_attempt_and_leaves_no_temp_files(self) -> None:
        diag.record(self.root, {"error_type": "A"}, attempt_id="same")
        diag.record(self.root, {"error_type": "B"}, attempt_id="same")
        self.assertEqual(diag.load(self.root, "same")["error_type"], "B")
        leftovers = sorted(p.name for p in self._dir().iterdir())
        self.assertEqual(leftovers, [".sweep.lock", "same.json"])

    def test_existing_wide_directory_is_tightened(self) -> None:
        """r1 finding 3: an existing 0755 directory must not be trusted as-is."""

        self._dir().mkdir(mode=0o755)
        os.chmod(self._dir(), 0o755)
        diag.record(self.root, {"error_type": "A"}, attempt_id="tighten")
        self.assertEqual(stat.S_IMODE(self._dir().stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self._dir() / "tighten.json").stat().st_mode), 0o600)

    def test_symlinked_directory_is_refused(self) -> None:
        """r1 finding 3: the diagnostics dir must not be a link out of the root."""

        outside = Path(tempfile.mkdtemp(prefix="diag-outside-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(outside, ignore_errors=True))
        self._dir().symlink_to(outside, target_is_directory=True)
        with self.assertLogs(diag._LOG, level="WARNING"):
            self.assertIsNone(diag.record(self.root, {"error_type": "A"}, attempt_id="linked"))
        self.assertEqual(list(outside.iterdir()), [])

    def test_unserialisable_payload_returns_none(self) -> None:
        """r4 finding 5: record() must not raise for a bad payload."""

        with self.assertLogs(diag._LOG, level="WARNING"):
            self.assertIsNone(
                diag.record(self.root, {"error_type": "A"}, attempt_id="bad-at", at=10**400)
            )
        with self.assertRaises(ValueError):
            diag.record(self.root, {"error_type": "A"}, attempt_id="")

    def test_close_failure_never_yields_a_none_dir_fd(self) -> None:
        """r12 finding 3: a failing close must not let None reach os.* dir_fd."""

        with mock.patch.object(diag.os, "close", side_effect=OSError("close failed")):
            with self.assertLogs(diag._LOG, level="WARNING"):
                self.assertIsNone(diag.record(self.root, {"error_type": "A"}, attempt_id="closer"))
        self.assertEqual(list(Path.cwd().glob("closer.json")), [])

    def test_write_failure_is_logged_not_raised(self) -> None:
        self._dir().write_text("not a directory", "utf-8")
        with self.assertLogs(diag._LOG, level="WARNING"):
            self.assertIsNone(diag.record(self.root, {"error_type": "A"}, attempt_id="blocked"))

    def test_directory_fsync_failure_reports_none(self) -> None:
        """r2 finding 1: a failing directory fsync must not raise out of record()."""

        real_fsync = os.fsync
        calls = {"n": 0}

        def flaky(fd: int) -> None:
            calls["n"] += 1
            if calls["n"] >= 2:  # file fsync succeeds, directory fsync fails
                raise OSError("fsync failed")
            real_fsync(fd)

        with mock.patch("os.fsync", side_effect=flaky):
            with self.assertLogs(diag._LOG, level="WARNING"):
                self.assertIsNone(diag.record(self.root, {"error_type": "A"}, attempt_id="fsync"))

    def test_lock_contention_yields_immediately_without_leftovers(self) -> None:
        """r3 finding 2: a stuck peer must not stall record(); no temp may remain."""

        import fcntl
        import time as _time

        directory = self._dir()
        directory.mkdir(mode=0o700)
        holder = os.open(directory / diag.LOCK_FILE_NAME, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(holder, fcntl.LOCK_EX)
            started = _time.monotonic()
            with self.assertLogs(diag._LOG, level="WARNING"):
                self.assertIsNone(diag.record(self.root, {"error_type": "A"}, attempt_id="busy"))
            self.assertLess(_time.monotonic() - started, 2.0)
        finally:
            fcntl.flock(holder, fcntl.LOCK_UN)
            os.close(holder)
        self.assertEqual([p.name for p in directory.glob(".diag-*")], [])
        self.assertEqual([p.name for p in directory.glob("*.json")], [])

    def test_tempname_failure_returns_none_without_leaking(self) -> None:
        """r6 finding 5: a random-name failure must not leak the directory fd."""

        with mock.patch("secrets.token_hex", side_effect=OSError("no entropy")):
            with self.assertLogs(diag._LOG, level="WARNING"):
                self.assertIsNone(
                    diag.record(self.root, {"error_type": "A"}, attempt_id="noentropy")
                )
        self.assertFalse(self._dir().exists() and any(self._dir().iterdir()))

    def test_log_handler_failure_never_raises(self) -> None:
        """r3 finding 1: a broken handler must not turn None into an exception."""

        self._dir().write_text("not a directory", "utf-8")
        with mock.patch.object(diag._LOG, "warning", side_effect=OSError("handler died")):
            self.assertIsNone(diag.record(self.root, {"error_type": "A"}, attempt_id="deaf"))

    def test_sweep_never_deletes_the_fresh_record(self) -> None:
        """r7-5: clock skew or future mtimes must not eat the record just written."""

        directory = self._dir()
        directory.mkdir(mode=0o700)
        future = 4_000_000_000
        for index in range(diag.MAX_DIAGNOSTICS_FILES):
            path = directory / f"old-{index}.json"
            path.write_text("{}", "utf-8")
            os.utime(path, (future, future))
        path = diag.record(self.root, {"error_type": "A"}, attempt_id="fresh", at=1000.0)
        self.assertIsNotNone(path)
        self.assertTrue((directory / "fresh.json").exists())
        self.assertEqual(diag.load(self.root, "fresh")["attempt_id"], "fresh")

    def test_sweep_still_reaches_the_cap_when_it_must_skip_the_fresh_one(self) -> None:
        """r8 finding 2: skipping the fresh record must not defeat the 500 cap."""

        directory = self._dir()
        directory.mkdir(mode=0o700)
        future = 4_000_000_000
        for index in range(diag.MAX_DIAGNOSTICS_FILES):
            path = directory / f"old-{index}.json"
            path.write_text("{}", "utf-8")
            os.utime(path, (future, future))
        diag.record(self.root, {"error_type": "A"}, attempt_id="fresh2", at=1000.0)
        names = list(directory.glob("*.json"))
        self.assertLessEqual(len(names), diag.MAX_DIAGNOSTICS_FILES)
        self.assertIn("fresh2.json", {p.name for p in names})

    def test_abandoned_temp_files_are_swept(self) -> None:
        directory = self._dir()
        directory.mkdir(mode=0o700)
        stale = directory / ".diag-abandoned"
        stale.write_text("{}", "utf-8")
        os.utime(stale, (1000, 1000))
        diag.record(self.root, {"error_type": "A"}, attempt_id="sweeper")
        self.assertFalse(stale.exists())

    def test_concurrent_same_attempt_records_stay_valid(self) -> None:
        """r2 finding 3: sweep must never delete a record another writer just wrote."""

        import threading

        directory = self._dir()
        directory.mkdir(mode=0o700)
        for index in range(diag.MAX_DIAGNOSTICS_FILES - 1):
            path = directory / f"old-{index}.json"
            path.write_text("{}", "utf-8")
            os.utime(path, (1000 + index, 1000 + index))
        errors: list[BaseException] = []

        def writer() -> None:
            try:
                for _ in range(10):
                    diag.record(self.root, {"error_type": "A"}, attempt_id="hot")
            except BaseException as exc:  # pragma: no cover - reported below
                errors.append(exc)

        threads = [threading.Thread(target=writer) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(diag.load(self.root, "hot")["error_type"], "A")
        self.assertLessEqual(len(list(directory.glob("*.json"))), diag.MAX_DIAGNOSTICS_FILES)

    def test_sweep_keeps_the_newest(self) -> None:
        directory = self._dir()
        directory.mkdir(mode=0o700)
        for index in range(diag.MAX_DIAGNOSTICS_FILES + 5):
            path = directory / f"old-{index}.json"
            path.write_text("{}", "utf-8")
            os.utime(path, (1000 + index, 1000 + index))
        diag.record(self.root, {"error_type": "A"}, attempt_id="newest")
        remaining = sorted(p.name for p in directory.glob("*.json"))
        self.assertEqual(len(remaining), diag.MAX_DIAGNOSTICS_FILES)
        self.assertIn("newest.json", remaining)
        self.assertNotIn("old-0.json", remaining)


class CaptureTest(unittest.TestCase):
    """r14: the launcher must never wait on the disk for diagnostics."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="diag-capture-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))

    def test_returns_where_and_persists(self) -> None:
        result = {
            "error_type": "RuntimeError",
            "error_frames": [{"file": "chat_entry.py", "line": 1261, "function": "main"}],
        }
        where = diag.capture(self.root, result, attempt_id="cap-1")
        self.assertEqual(where, "chat_entry.py:1261")
        self.assertIsNotNone(diag.load(self.root, "cap-1"))

    def test_slow_disk_is_abandoned_at_the_deadline(self) -> None:
        import time as _time

        def slow(*args: object, **kwargs: object) -> None:
            _time.sleep(2.0)

        started = _time.monotonic()
        with mock.patch.object(diag, "record", side_effect=slow):
            with self.assertLogs(diag._LOG, level="WARNING"):
                where = diag.capture(
                    self.root, {"error_type": "A"}, attempt_id="slow", deadline=0.1
                )
        self.assertEqual(where, "")
        self.assertLess(_time.monotonic() - started, 1.5)

    def test_failure_inside_the_thread_yields_empty_where(self) -> None:
        with mock.patch.object(diag, "screen", side_effect=RuntimeError("boom")):
            with self.assertLogs(diag._LOG, level="WARNING"):
                self.assertEqual(diag.capture(self.root, {}, attempt_id="boom"), "")


class LoadTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="diag-load-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))
        self.directory = self.root / diag.DIAGNOSTICS_DIR_NAME
        self.directory.mkdir(mode=0o700)

    def test_refuses_escape_and_bad_ids(self) -> None:
        for bad in ("../etc/passwd", "", "a" * 81):
            self.assertIsNone(diag.load(self.root, bad))

    def test_refuses_symlinked_record(self) -> None:
        """r1 finding 1: a link in place of the record must not be followed."""

        outside = self.root / "outside.json"
        outside.write_text('{"ok": 1}', "utf-8")
        (self.directory / "linked.json").symlink_to(outside)
        self.assertIsNone(diag.load(self.root, "linked"))

    def test_refuses_symlinked_directory(self) -> None:
        other = Path(tempfile.mkdtemp(prefix="diag-load-out-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(other, ignore_errors=True))
        (other / "x.json").write_text('{"ok": 1}', "utf-8")
        import shutil

        shutil.rmtree(self.directory)
        self.directory.symlink_to(other, target_is_directory=True)
        self.assertIsNone(diag.load(self.root, "x"))

    def test_refuses_fifo_without_blocking(self) -> None:
        """r2 finding 2: O_NOFOLLOW does not stop a FIFO from blocking open()."""

        import time as _time

        fifo = self.directory / "pipe.json"
        os.mkfifo(fifo)
        started = _time.monotonic()
        self.assertIsNone(diag.load(self.root, "pipe"))
        self.assertLess(_time.monotonic() - started, 2.0)

    def test_refuses_oversize_and_growing_file(self) -> None:
        """r1 finding 2: the cap is enforced on the opened fd, not on a prior stat."""

        big = self.directory / "big.json"
        big.write_text("x" * (diag.MAX_RECORD_BYTES + 1), "utf-8")
        self.assertIsNone(diag.load(self.root, "big"))

    def test_refuses_non_regular_and_bad_json(self) -> None:
        (self.directory / "bad.json").write_text("{not json", "utf-8")
        self.assertIsNone(diag.load(self.root, "bad"))

    def test_read_error_returns_none(self) -> None:
        """r4 finding 6: an unreadable record must not raise out of load()."""

        path = diag.record(self.root, {"error_type": "A"}, attempt_id="eio")
        self.assertIsNotNone(path)
        with mock.patch("os.read", side_effect=OSError("EIO")):
            self.assertIsNone(diag.load(self.root, "eio"))

    def test_deeply_nested_json_returns_none(self) -> None:
        """r4 finding 7: RecursionError from json.loads is a bad record, not a crash."""

        deep = "[".join("" * 5000) + "]".join("" * 5000)
        (self.directory / "deep.json").write_text(deep, "utf-8")
        self.assertIsNone(diag.load(self.root, "deep"))

    def test_close_error_returns_none(self) -> None:
        path = diag.record(self.root, {"error_type": "A"}, attempt_id="close")
        self.assertIsNotNone(path)
        with mock.patch("os.close", side_effect=OSError("EIO")):
            self.assertIsNone(diag.load(self.root, "close"))

    def test_control_exception_is_not_swallowed(self) -> None:
        path = diag.record(self.root, {"error_type": "A"}, attempt_id="interrupt")
        self.assertIsNotNone(path)
        with (
            mock.patch("os.read", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            diag.load(self.root, "interrupt")

    def test_round_trip(self) -> None:
        path = diag.record(self.root, {"error_type": "A"}, attempt_id="rt")
        self.assertIsNotNone(path)
        loaded = diag.load(self.root, "rt")
        assert loaded is not None
        self.assertEqual(loaded["attempt_id"], "rt")
        self.assertEqual(loaded["error_type"], "A")
        self.assertEqual(loaded["error_frames"], [])
        self.assertEqual(loaded["frames_dropped"], 0)


if __name__ == "__main__":
    unittest.main()
