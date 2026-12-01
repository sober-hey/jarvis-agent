"""P0-2 tests: recovery decides by "did it provably never leave the machine".

The rule under test is the whole point of the change: a job may only be re-run
when nothing external could have happened. Everything else is unknown and stays
unknown - a duplicate recording or a duplicate minute is worse than a stuck one.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import recording_upload as ru

FFMPEG = "/usr/bin/false"


def make_body(recording_id: str, total_bytes: int = 2048) -> dict:
    import hashlib
    data = b"\x00" * total_bytes
    return {
        "schema_version": 1,
        "recording_id": recording_id,
        "created_at": "2026-11-13T10:00:00Z",
        "total_bytes": total_bytes,
        "total_sha256": hashlib.sha256(data).hexdigest(),
        "duration_seconds": 60.0,
        "media_type": "audio/mp4",
        "media_layout": "single",
        "title": "测试录音",
    }


class _Backend:
    def upload_audio(self, path, title, *, fd=None):
        return "ftok-1"

    def create_minutes(self, file_token):
        return "mtok-1"

    def fetch_minutes(self, minute_token):
        return {"ready": True, "url": "https://x.feishu.cn/minutes/1",
                "summary": "ok", "key_points": []}


class RecoveryCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.store = ru.RecordingUpload(self.root, backend=_Backend(),
                                        ffmpeg=FFMPEG)
        # Touch the DB so the schema exists, then stop the worker from acting so
        # the test observes the decision, not the aftermath.
        self.store._connect()
        self.store._enqueue = lambda *a, **k: None  # type: ignore[method-assign]

    def add(self, recording_id: str, *, state: str = "queued",
            external_state: str = "not_started", upload_key=None,
            minute_token=None) -> None:
        conn = sqlite3.connect(self.store.db_path)
        try:
            conn.execute(
                "INSERT INTO recordings (device, recording_id, created_at,"
                " total_bytes, total_sha256, duration_seconds, media_layout,"
                " title, manifest_json, request_digest, upload_session_id,"
                " state, stage, expires_at, chunk_count, updated_at,"
                " external_state, upload_key, minute_token)"
                " VALUES ('watch-1',?, '2026-11-13T10:00:00Z', 2048, ?, 60.0,"
                " '{}', 't', '[]', 'digest', 'sess', ?, NULL, 9999999999, 1,"
                " ?, ?, ?, ?)",
                (recording_id, "0" * 64, state, ru._utc_s(), external_state,
                 upload_key, minute_token))
            conn.commit()
        finally:
            conn.close()

    def state_of(self, recording_id: str) -> tuple[str, str | None]:
        conn = sqlite3.connect(self.store.db_path)
        try:
            row = conn.execute(
                "SELECT external_state, error_code FROM recordings"
                " WHERE recording_id=?", (recording_id,)).fetchone()
            return row[0], row[1]
        finally:
            conn.close()


class RecoverDecisions(RecoveryCase):
    def test_a_job_that_never_left_the_machine_is_resumed(self):
        self.add("aaaaaaaa-1111-4111-8111-111111111111")
        out = self.store.recover_pending()
        self.assertEqual(out, {"resumed": 1, "unknown": 0})
        self.assertEqual(self.state_of("aaaaaaaa-1111-4111-8111-111111111111")[0],
                         "not_started")

    def test_an_upload_intent_means_unknown_never_a_retry(self):
        self.add("bbbbbbbb-2222-4222-8222-222222222222", upload_key="JARVIS-x:m")
        out = self.store.recover_pending()
        self.assertEqual(out, {"resumed": 0, "unknown": 1})
        state, code = self.state_of("bbbbbbbb-2222-4222-8222-222222222222")
        self.assertEqual(state, "unknown")
        self.assertEqual(code, "interrupted_external")

    def test_an_attempting_flag_means_unknown(self):
        self.add("cccccccc-3333-4333-8333-333333333333", external_state="attempting")
        self.assertEqual(self.store.recover_pending(), {"resumed": 0, "unknown": 1})

    def test_a_persisted_minute_means_unknown(self):
        self.add("dddddddd-4444-4444-8444-444444444444", minute_token="mtok-9")
        self.assertEqual(self.store.recover_pending()["unknown"], 1)

    def test_it_runs_once_per_process(self):
        self.add("eeeeeeee-5555-4555-8555-555555555555")
        first = self.store.ensure_recovered()
        second = self.store.ensure_recovered()
        self.assertEqual(first["resumed"], 1)
        self.assertEqual(second, {"resumed": 0, "unknown": 0})


class Guards(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.store = ru.RecordingUpload(self.root, backend=_Backend(),
                                        ffmpeg=FFMPEG)
        self.store._enqueue = lambda *a, **k: None  # type: ignore[method-assign]
        self.store._connect()   # schema first, so seeding can insert rows

    def create(self, recording_id: str):
        return self.store.create("watch-1",
                                 json.dumps(make_body(recording_id)).encode())

    def test_limits_are_published(self):
        info = self.store.limits()
        self.assertEqual(info["nightly"]["max_sessions_per_device"],
                         ru.NIGHTLY_MAX_SESSIONS)
        self.assertIn("resets_at", info["nightly"])
        self.assertEqual(info["size_limits"]["chunk_size"], ru.CHUNK_SIZE)
        self.assertIn("free_bytes", info["disk"])

    def test_a_low_disk_refuses_before_creating_anything(self):
        original = ru.disk_free_bytes
        ru.disk_free_bytes = lambda _p: 0
        try:
            with self.assertRaises(ru.RecordingError) as caught:
                self.create("11111111-6666-4666-8666-666666666666")
            self.assertEqual(caught.exception.code, "disk_low")
        finally:
            ru.disk_free_bytes = original
        conn = sqlite3.connect(self.store.db_path)
        try:
            count = conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0, "a refused create must leave no row")

    def seed_night(self, count: int, total_bytes: int = 2048) -> None:
        """Put rows in tonight without going through create's other limits."""
        conn = sqlite3.connect(self.store.db_path)
        try:
            for index in range(count):
                conn.execute(
                    "INSERT INTO recordings (device, recording_id, created_at,"
                    " total_bytes, total_sha256, duration_seconds, media_layout,"
                    " title, manifest_json, request_digest, upload_session_id,"
                    " state, stage, expires_at, chunk_count, updated_at,"
                    " external_state) VALUES ('watch-1', ?, '2026-11-13T10:00:00Z',"
                    " ?, ?, 60.0, 'single', 't', '[]', 'd', 's', 'completed',"
                    " NULL, 9999999999, 1, ?, 'confirmed')",
                    ("44444444-9999-4999-8999-%012d" % index, total_bytes,
                     "0" * 64, ru._utc_s()))
            conn.commit()
        finally:
            conn.close()

    def test_the_nightly_session_cap_refuses_the_fourth(self):
        self.seed_night(ru.NIGHTLY_MAX_SESSIONS)
        with self.assertRaises(ru.RecordingError) as caught:
            self.create("22222222-7777-4777-8777-000000000099")
        self.assertEqual(caught.exception.code, "nightly_quota_exceeded")
        self.assertEqual(caught.exception.status, 429)

    def test_the_nightly_byte_cap_refuses(self):
        original = ru.NIGHTLY_MAX_BYTES
        ru.NIGHTLY_MAX_BYTES = 3000
        try:
            self.seed_night(1, total_bytes=2048)   # 2 KiB already tonight
            with self.assertRaises(ru.RecordingError) as caught:
                self.create("33333333-8888-4888-8888-000000000002")
            self.assertEqual(caught.exception.code, "nightly_quota_exceeded")
        finally:
            ru.NIGHTLY_MAX_BYTES = original

    def test_the_night_window_rolls_at_1800_local(self):
        from datetime import datetime
        morning = datetime(2026, 11, 13, 9, 0)
        evening = datetime(2026, 11, 13, 19, 0)
        # 09:00 belongs to the night that started yesterday 18:00,
        # 19:00 belongs to tonight's.
        self.assertNotEqual(ru.night_window_start_utc(morning),
                            ru.night_window_start_utc(evening))


if __name__ == "__main__":
    unittest.main()
