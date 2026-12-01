"""Archive-before-delete: the phone may only drop its copy once audio is safe.

Sir's rule (2026-11-13): 上传到飞书妙记后自动归档本机录音(百度网盘),然后通知客户端
可以删除已上传的录音. The dangerous half is the last one - telling a phone to delete
a recording that exists nowhere else.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import recording_upload as ru


class _MinutesBackend:
    def upload_audio(self, path, title, *, fd=None):
        return "ftok-1"

    def create_minutes(self, file_token):
        return "mtok-1"

    def fetch_minutes(self, minute_token):
        return {"ready": True, "url": "https://x.feishu.cn/minutes/1",
                "summary": "ok", "key_points": []}


class _Archive:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[str] = []

    def archive(self, local, *, name, remote_dir):
        import archive_baidu
        self.calls.append(f"{remote_dir}/{name}")
        if self.fail:
            raise archive_baidu.ArchiveError("boom")
        return archive_baidu.ArchiveResult(
            path=f"{remote_dir}/{name}", size=local.stat().st_size, rapid=False)


class ArchiveCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.store = ru.RecordingUpload(self.root, backend=_MinutesBackend(),
                                        ffmpeg="/usr/bin/false")
        self.store._connect()

    def seed(self, recording_id: str, *, archive_state=None, archived_at=None,
             archive_path=None, external_state="confirmed",
             memory_state="written") -> None:
        conn = sqlite3.connect(self.store.db_path)
        try:
            conn.execute(
                "INSERT INTO recordings (device, recording_id, created_at,"
                " total_bytes, total_sha256, duration_seconds, media_layout,"
                " title, manifest_json, request_digest, upload_session_id,"
                " state, stage, expires_at, chunk_count, updated_at,"
                " external_state, archive_state, archive_path, archived_at,"
                " memory_state, minutes_url)"
                " VALUES ('watch-1', ?, '2026-11-13T10:00:00Z', 2048, ?, 60.0,"
                " 'single', 't', '[]', 'd', 's', 'completed', NULL, 9999999999,"
                " 1, ?, ?, ?, ?, ?, ?, 'https://x.feishu.cn/minutes/1')",
                (recording_id, "0" * 64, ru._utc_s(), external_state,
                 archive_state, archive_path, archived_at, memory_state))
            conn.commit()
        finally:
            conn.close()


class ArchiveStep(ArchiveCase):
    def test_a_successful_archive_reports_its_path(self):
        media = self.store._media_path("watch-1", "aaaaaaaa-1111-4111-8111-111111111111")
        media.parent.mkdir(parents=True, exist_ok=True)
        media.write_bytes(b"\x00" * 1024)
        fake = _Archive()
        self.store._archive_cache = (fake, "/apps/jarvis-recordings")
        state, path, stamp = self.store._archive_media(
            "watch-1", "aaaaaaaa-1111-4111-8111-111111111111")
        self.assertEqual(state, "archived")
        self.assertTrue(path.endswith(".m4a"))
        self.assertIsNotNone(stamp)
        self.assertEqual(len(fake.calls), 1)

    def test_a_failed_archive_is_not_a_job_failure_but_keeps_the_file(self):
        media = self.store._media_path("watch-1", "bbbbbbbb-2222-4222-8222-222222222222")
        media.parent.mkdir(parents=True, exist_ok=True)
        media.write_bytes(b"\x00" * 1024)
        self.store._archive_cache = (_Archive(fail=True), "/apps/jarvis-recordings")
        state, path, stamp = self.store._archive_media(
            "watch-1", "bbbbbbbb-2222-4222-8222-222222222222")
        self.assertEqual(state, "failed")
        self.assertIsNone(path)
        self.assertIsNone(stamp)

    def test_no_configured_archive_says_unavailable(self):
        media = self.store._media_path("watch-1", "cccccccc-3333-4333-8333-333333333333")
        media.parent.mkdir(parents=True, exist_ok=True)
        media.write_bytes(b"\x00" * 512)
        self.store._archive_cache = (None, "")
        self.assertEqual(
            self.store._archive_media("watch-1", "cccccccc-3333-4333-8333-333333333333")[0],
            "unavailable")


class DeleteSignal(ArchiveCase):
    def test_only_confirmed_and_remembered_are_offered_for_deletion(self):
        self.seed("11111111-1111-4111-8111-111111111111")
        self.seed("22222222-2222-4222-8222-222222222222", memory_state="failed")
        self.seed("33333333-3333-4333-8333-333333333333", external_state="not_started")
        payload = self.store.archived_since("watch-1", None, 100, None)
        ids = [item["recording_id"] for item in payload["recordings"]]
        self.assertEqual(ids, ["11111111-1111-4111-8111-111111111111"])
        self.assertIsNone(payload["next_cursor"])

    def test_the_list_pages_and_honours_since(self):
        for index in range(3):
            self.seed("44444444-4444-4444-8444-%012d" % index)
        first = self.store.archived_since("watch-1", None, 2, None)
        self.assertEqual(len(first["recordings"]), 2)
        self.assertIsNotNone(first["next_cursor"])
        second = self.store.archived_since("watch-1", None, 2, first["next_cursor"])
        self.assertEqual(len(second["recordings"]), 1)
        # `since` now filters on when the row last moved (i.e. became deletable).
        only_late = self.store.archived_since("watch-1", "2099-01-01T00:00:00Z", 10, None)
        self.assertEqual(len(only_late["recordings"]), 0)

    def test_another_device_sees_nothing(self):
        self.seed("55555555-5555-4555-8555-555555555555")
        payload = self.store.archived_since("phone-9", None, 100, None)
        self.assertEqual(payload["recordings"], [])


if __name__ == "__main__":
    unittest.main()


class ArchiveRetry(ArchiveCase):
    """A failed archive gets a second chance, and only a real success unlocks."""

    class Works:
        """One retry run = one attempt per row, so this one simply succeeds."""

        def archive(self, local, *, name, remote_dir):
            import archive_baidu
            return archive_baidu.ArchiveResult(path=f"{remote_dir}/{name}",
                                               size=local.stat().st_size, rapid=False)

    def seed_failed(self, recording_id: str) -> None:
        conn = sqlite3.connect(self.store.db_path)
        try:
            conn.execute(
                "INSERT INTO recordings (device, recording_id, created_at,"
                " total_bytes, total_sha256, duration_seconds, media_layout,"
                " title, manifest_json, request_digest, upload_session_id,"
                " state, stage, expires_at, chunk_count, updated_at,"
                " external_state, archive_state) VALUES ('watch-1', ?,"
                " '2026-11-13T10:00:00Z', 2048, ?, 60.0, 'single', 't', '[]',"
                " 'd', 's', 'completed', NULL, 9999999999, 1, ?, 'confirmed',"
                " 'failed')",
                (recording_id, "0" * 64, ru._utc_s()))
            conn.commit()
        finally:
            conn.close()

    def media_for(self, recording_id: str) -> Path:
        media = self.store._media_path("watch-1", recording_id)
        media.parent.mkdir(parents=True, exist_ok=True)
        media.write_bytes(b"\x00" * 4096)
        return media

    def archive_state_of(self, recording_id: str) -> str | None:
        conn = sqlite3.connect(self.store.db_path)
        try:
            return conn.execute(
                "SELECT archive_state FROM recordings WHERE recording_id=?",
                (recording_id,)).fetchone()[0]
        finally:
            conn.close()

    def test_a_retry_that_works_marks_it_archived(self):
        rid = "66666666-6666-4666-8666-666666666666"
        self.seed_failed(rid)
        self.media_for(rid)
        result = self.store.retry_failed_archives(archive=self.Works())
        self.assertEqual(result["retried"], 1)
        self.assertEqual(result["archived"], 1)
        self.assertEqual(self.archive_state_of(rid), "archived")

    def test_a_retry_that_fails_again_stays_failed(self):
        rid = "77777777-7777-4777-8777-777777777777"
        self.seed_failed(rid)
        self.media_for(rid)

        class Always:
            def archive(self, local, *, name, remote_dir):
                import archive_baidu
                raise archive_baidu.ArchiveError("still no")
        result = self.store.retry_failed_archives(archive=Always())
        self.assertEqual(result["still_failed"], 1)
        self.assertEqual(self.archive_state_of(rid), "failed")

    def test_an_archived_row_is_never_retried(self):
        self.seed("88888888-8888-4888-8888-888888888888", archive_state="archived",
                  archived_at="2026-11-13T11:00:00Z", archive_path="/apps/x/a.m4a")
        self.assertEqual(self.store.retry_failed_archives()["retried"], 0)


class MemoryIngestion(ArchiveCase):
    """Sir's chain: 转写 -> 要点 -> 并入记忆 -> 归档 -> 才允许删。"""

    class FakeMemory:
        def __init__(self, explode: bool = False) -> None:
            self.facts: list[tuple[str, str]] = []
            self.explode = explode

        def add(self, content, source_session, source_message):
            if self.explode:
                raise RuntimeError("memory locked")
            self.facts.append((content, source_session))
            return type("Fact", (), {"id": "f%d" % len(self.facts)})()

    def test_summary_and_points_become_facts(self):
        memory = self.FakeMemory()
        self.store._memory_cache = memory
        state, refs = self.store._ingest_memory(
            "watch-1", "99999999-9999-4999-8999-999999999999",
            "今天谈了三件事", ["预算定在三万", "下周三复看"])
        self.assertEqual(state, "written")
        self.assertEqual(len(refs), 3)
        self.assertEqual(len(memory.facts), 3)
        self.assertTrue(all(session.startswith("recording:")
                            for _content, session in memory.facts))

    def test_nothing_to_remember_is_skipped_not_failed(self):
        self.store._memory_cache = self.FakeMemory()
        state, refs = self.store._ingest_memory(
            "watch-1", "99999999-9999-4999-8999-999999999998", None, [])
        self.assertEqual(state, "skipped")
        self.assertEqual(refs, [])

    def test_a_broken_memory_store_is_reported_not_fatal(self):
        self.store._memory_cache = self.FakeMemory(explode=True)
        state, refs = self.store._ingest_memory(
            "watch-1", "99999999-9999-4999-8999-999999999997", "有内容", [])
        self.assertEqual(state, "failed")
        self.assertEqual(refs, [])


class DeleteRequiresBoth(ArchiveCase):
    """Sir 2026-11-13: 不存网盘了,所以"可删"= 妙记已确认 + 要点已进记忆。"""

    def set_row(self, recording_id: str, *, archive_state, memory_state,
                external_state="confirmed"):
        conn = sqlite3.connect(self.store.db_path)
        try:
            conn.execute(
                "INSERT INTO recordings (device, recording_id, created_at,"
                " total_bytes, total_sha256, duration_seconds, media_layout,"
                " title, manifest_json, request_digest, upload_session_id,"
                " state, stage, expires_at, chunk_count, updated_at,"
                " external_state, archive_state, memory_state)"
                " VALUES ('watch-1', ?, '2026-11-13T10:00:00Z', 2048, ?, 60.0,"
                " 'single', 't', '[]', 'd', 's', 'completed', NULL, 9999999999,"
                " 1, ?, ?, ?, ?)",
                (recording_id, "0" * 64, ru._utc_s(), external_state,
                 archive_state, memory_state))
            conn.commit()
        finally:
            conn.close()

    def view(self, recording_id: str):
        conn = self.store._connect()
        row = self.store._row(conn, "watch-1", recording_id)
        return self.store._status_view(row, "watch-1") if hasattr(self.store, "_status_view") else None

    def test_confirmed_but_not_remembered_blocks_deletion(self):
        rid = "aaaa1111-1111-4111-8111-111111111111"
        self.set_row(rid, archive_state=None, memory_state="failed")
        payload = self.store.status("watch-1", rid)[1]
        self.assertFalse(payload["local_copy_may_be_deleted"])

    def test_confirmed_and_remembered_allows_deletion(self):
        rid = "bbbb2222-2222-4222-8222-222222222222"
        self.set_row(rid, archive_state=None, memory_state="written")
        payload = self.store.status("watch-1", rid)[1]
        self.assertTrue(payload["local_copy_may_be_deleted"])


class ArchiveGivesUpGracefully(ArchiveCase):
    def seed_failing(self, recording_id: str) -> Path:
        conn = sqlite3.connect(self.store.db_path)
        try:
            conn.execute(
                "INSERT INTO recordings (device, recording_id, created_at,"
                " total_bytes, total_sha256, duration_seconds, media_layout,"
                " title, manifest_json, request_digest, upload_session_id,"
                " state, stage, expires_at, chunk_count, updated_at,"
                " external_state, archive_state, archive_attempts)"
                " VALUES ('watch-1', ?, '2026-11-13T10:00:00Z', 2048, ?, 60.0,"
                " 'single', 't', '[]', 'd', 's', 'completed', NULL, 9999999999,"
                " 1, ?, 'confirmed', 'failed', ?)",
                (recording_id, "0" * 64, ru._utc_s(), ru.ARCHIVE_MAX_ATTEMPTS - 1))
            conn.commit()
        finally:
            conn.close()
        media = self.store._media_path("watch-1", recording_id)
        media.parent.mkdir(parents=True, exist_ok=True)
        media.write_bytes(b"\x00" * 4096)
        return media

    def test_after_the_last_attempt_the_media_moves_aside_and_stays(self):
        rid = "cccc3333-3333-4333-8333-333333333333"
        media = self.seed_failing(rid)

        class Always:
            def archive(self, local, *, name, remote_dir):
                import archive_baidu
                raise archive_baidu.ArchiveError("still no")
        self.store._archive_cache = (Always(), "/apps/jarvis-recordings")
        state, _path, _stamp = self.store._archive_media("watch-1", rid)
        self.assertEqual(state, "failed_permanent")
        kept = self.store.root / "kept" / "watch-1" / ("%s.m4a" % rid)
        self.assertTrue(kept.is_file(), "the only copy must still exist")
        self.assertFalse(media.exists())

    def test_a_quarantined_recording_is_not_retried_forever(self):
        rid = "dddd4444-4444-4444-8444-444444444444"
        self.seed_failing(rid)

        class Always:
            def archive(self, local, *, name, remote_dir):
                import archive_baidu
                raise archive_baidu.ArchiveError("still no")
        self.store._archive_cache = (Always(), "/apps/jarvis-recordings")
        self.store._archive_media("watch-1", rid)      # hits the cap
        result = self.store.retry_failed_archives(archive=Always())
        self.assertEqual(result["retried"], 0, "failed_permanent must drop out of the queue")



class DeleteGateWithoutArchive(ArchiveCase):
    """不存网盘之后,"可删"完全由妙记确认 + 记忆写入决定。"""

    def set_row(self, recording_id: str, *, memory_state, external_state="confirmed"):
        conn = sqlite3.connect(self.store.db_path)
        try:
            conn.execute(
                "INSERT INTO recordings (device, recording_id, created_at,"
                " total_bytes, total_sha256, duration_seconds, media_layout,"
                " title, manifest_json, request_digest, upload_session_id,"
                " state, stage, expires_at, chunk_count, updated_at,"
                " external_state, memory_state)"
                " VALUES ('watch-1', ?, '2026-11-13T10:00:00Z', 2048, ?, 60.0,"
                " 'single', 't', '[]', 'd', 's', 'completed', NULL, 9999999999,"
                " 1, ?, ?, ?)",
                (recording_id, "0" * 64, ru._utc_s(), external_state,
                 memory_state))
            conn.commit()
        finally:
            conn.close()

    def test_nothing_is_deletable_before_feishu_confirms(self):
        rid = "cccc3333-3333-4333-8333-333333333333"
        self.set_row(rid, memory_state="written", external_state="not_started")
        payload = self.store.status("watch-1", rid)[1]
        self.assertFalse(payload["local_copy_may_be_deleted"])

    def test_the_delete_list_follows_the_same_rule(self):
        good = "dddd4444-4444-4444-8444-444444444444"
        premature = "eeee5555-5555-4555-8555-555555555555"
        self.set_row(good, memory_state="written")
        self.set_row(premature, memory_state="written",
                     external_state="not_started")
        payload = self.store.archived_since("watch-1", None, 100, None)
        self.assertEqual([item["recording_id"] for item in payload["recordings"]],
                         [good])


class RealMemoryStoreIntegration(ArchiveCase):
    """The fake above proves the flow; this proves the real store accepts it.

    `_ingest_memory` called `product_memory.MemoryStore.add(...)` and nothing
    tested that the signature/behaviour actually match - a fake can agree with a
    wrong assumption. This one writes to a real (temporary) database.
    """

    def setUp(self):
        super().setUp()
        import tempfile
        from pathlib import Path as _Path
        self.memory_dir = _Path(tempfile.mkdtemp()) / "loop-data"
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        import product_memory
        self.real = product_memory.MemoryStore(self.memory_dir / "memory.db")

    def test_points_land_in_a_real_memory_database(self):
        self.store._memory_cache = self.real
        state, refs = self.store._ingest_memory(
            "watch-1", "abcdabcd-1111-4111-8111-111111111111",
            "今天谈了三件事", ["预算定在三万", "下周三复看"])
        self.assertEqual(state, "written")
        facts = self.real.list()
        contents = [fact["content"] for fact in facts]
        self.assertIn("今天谈了三件事", contents)
        self.assertIn("预算定在三万", contents)
        self.assertEqual(len(refs), 3)

    def test_content_the_user_deleted_is_not_re_added(self):
        # `add()` answers {} for tombstoned content; counting that as "written"
        # would both lie to the phone and undo the user's deletion.
        import product_memory
        key = product_memory.normalized("用户删掉的那句话")
        with self.real.connection() as db:
            db.execute("INSERT INTO tombstones VALUES (?)", (key,))
        self.store._memory_cache = self.real
        state, refs = self.store._ingest_memory(
            "watch-1", "abcdabcd-3333-4333-8333-333333333333",
            None, ["用户删掉的那句话"])
        self.assertEqual(state, "skipped")
        self.assertEqual(refs, [])
        self.assertEqual([f for f in self.real.list()
                          if f["content"] == "用户删掉的那句话"], [])

    def test_the_same_point_twice_does_not_duplicate(self):
        self.store._memory_cache = self.real
        for _ in range(2):
            self.store._ingest_memory(
                "watch-1", "abcdabcd-2222-4222-8222-222222222222",
                None, ["同一句话"])
        matches = [f for f in self.real.list() if f["content"] == "同一句话"]
        self.assertEqual(len(matches), 1, "记忆库应保持同一内容只有一条活条目")


class MemoryRetry(ArchiveCase):
    """A failed memory write is retried from the stored summary, not from Lark."""

    def seed_failed(self, recording_id: str, summary: str, points: list[str]):
        conn = sqlite3.connect(self.store.db_path)
        try:
            conn.execute(
                "INSERT INTO recordings (device, recording_id, created_at,"
                " total_bytes, total_sha256, duration_seconds, media_layout,"
                " title, manifest_json, request_digest, upload_session_id,"
                " state, stage, expires_at, chunk_count, updated_at,"
                " external_state, memory_state, summary, key_points_json)"
                " VALUES ('watch-1', ?, '2026-11-13T10:00:00Z', 2048, ?, 60.0,"
                " 'single', 't', '[]', 'd', 's', 'completed', NULL, 9999999999,"
                " 1, ?, 'confirmed', 'failed', ?, ?)",
                (recording_id, "0" * 64, ru._utc_s(), summary,
                 json.dumps(points, ensure_ascii=False)))
            conn.commit()
        finally:
            conn.close()

    def test_it_rewrites_the_points_from_the_row(self):
        rid = "ffff1111-1111-4111-8111-111111111111"
        self.seed_failed(rid, "复盘会", ["预算三万", "下周三复看"])

        class Works:
            def __init__(self):
                self.facts = []

            def add(self, content, source_session, source_message):
                self.facts.append(content)
                return {"id": "f%d" % len(self.facts)}
        memory = Works()
        self.store._memory_cache = memory
        result = self.store.retry_failed_memory()
        self.assertEqual(result, {"retried": 1, "written": 1, "still_failed": 0})
        self.assertEqual(len(memory.facts), 3)
        row = sqlite3.connect(self.store.db_path).execute(
            "SELECT memory_state FROM recordings WHERE recording_id=?",
            (rid,)).fetchone()
        self.assertEqual(row[0], "written")

    def test_a_legacy_row_without_memory_state_is_picked_up(self):
        # Completed before the memory step existed: summary is on the row, the
        # phone was never told it may delete. Backfill it instead of stranding it.
        rid = "16161616-1616-4616-8616-161616161616"
        conn = sqlite3.connect(self.store.db_path)
        try:
            conn.execute(
                "INSERT INTO recordings (device, recording_id, created_at,"
                " total_bytes, total_sha256, duration_seconds, media_layout,"
                " title, manifest_json, request_digest, upload_session_id,"
                " state, stage, expires_at, chunk_count, updated_at,"
                " external_state, summary, key_points_json)"
                " VALUES ('watch-1', ?, '2026-11-13T10:00:00Z', 2048, ?, 60.0,"
                " 'single', 't', '[]', 'd', 's', 'completed', NULL, 9999999999,"
                " 1, ?, 'confirmed', '老录音的摘要', '[]')",
                (rid, "0" * 64, ru._utc_s()))
            conn.commit()
        finally:
            conn.close()

        class Works:
            def add(self, content, source_session, source_message):
                return {"id": "legacy-1"}
        self.store._memory_cache = Works()
        result = self.store.retry_failed_memory()
        self.assertEqual(result["written"], 1)
        state = sqlite3.connect(self.store.db_path).execute(
            "SELECT memory_state FROM recordings WHERE recording_id=?",
            (rid,)).fetchone()[0]
        self.assertEqual(state, "written")
        self.assertTrue(self.store.status("watch-1", rid)[1]["local_copy_may_be_deleted"])

    def test_a_row_that_is_not_failed_is_left_alone(self):
        self.seed("12121212-1212-4212-8212-121212121212", memory_state="written")
        self.assertEqual(self.store.retry_failed_memory()["retried"], 0)


class DeleteGateHonoursTheArchiveSwitch(ArchiveCase):
    """With archiving ON the gate must also demand an archived copy."""

    def set_row(self, recording_id, archive_state):
        conn = sqlite3.connect(self.store.db_path)
        try:
            conn.execute(
                "INSERT INTO recordings (device, recording_id, created_at,"
                " total_bytes, total_sha256, duration_seconds, media_layout,"
                " title, manifest_json, request_digest, upload_session_id,"
                " state, stage, expires_at, chunk_count, updated_at,"
                " external_state, memory_state, archive_state)"
                " VALUES ('watch-1', ?, '2026-11-13T10:00:00Z', 2048, ?, 60.0,"
                " 'single', 't', '[]', 'd', 's', 'completed', NULL, 9999999999,"
                " 1, ?, 'confirmed', 'written', ?)",
                (recording_id, "0" * 64, ru._utc_s(), archive_state))
            conn.commit()
        finally:
            conn.close()

    def test_archive_off_ignores_the_archive_state(self):
        rid = "13131313-1313-4313-8313-131313131313"
        self.set_row(rid, "disabled")
        self.assertTrue(self.store.status("watch-1", rid)[1]["local_copy_may_be_deleted"])

    def test_archive_on_requires_a_real_archive(self):
        rid = "14141414-1414-4414-8414-141414141414"
        self.set_row(rid, "failed")
        original = ru.ARCHIVE_ENABLED
        ru.ARCHIVE_ENABLED = True
        try:
            self.assertFalse(self.store.status("watch-1", rid)[1]["local_copy_may_be_deleted"])
            self.set_row("15151515-1515-4515-8515-151515151515", "archived")
            self.assertTrue(self.store.status(
                "watch-1", "15151515-1515-4515-8515-151515151515")[1]["local_copy_may_be_deleted"])
        finally:
            ru.ARCHIVE_ENABLED = original
