"""life-memory-r1 · B 包（rec）：转录字段白名单 + 妙记摘要解析 + 录音进 domain:recording。

不联网、不读 key：lark-cli 用临时 shell 脚本假扮（返回真实形状的回包），
轻量模型走 light_judge 的打桩（pytest 进程里钉住线路本来就拒发请求），
memory_bus 走真实实现写临时 data root。

Run from packaging/:
  TMPDIR=… PYTHONPATH=packaging .venv/bin/python3 -m pytest -q packaging/test_recording_whitelist.py
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import recording_upload as ru  # noqa: E402

# 假 m4a：只要头 12 字节里有 ftyp 就能过 _require_ftyp（拼接只复制字节，不解码）。
FAKE_M4A = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 512
DETAIL_ENTRY = {"minute_token": "mtok-456",
                "url": "https://sz.feishu.cn/minutes/omgb123",
                "summary": "真机待验证", "key_points": ["一"]}
DOMAIN_NAMES = ("location", "health", "recording")


def _domain_interface(testcase) -> None:
    """按 §5.2 的签名补齐 C 包的 domain 接口（C 包合并后这里什么也不做）。

    只补接口（`domain:<name>` 认账 + SOURCES 里加 recording），不补任何逻辑：
    本包只负责按签名调用，写库仍走 memory_bus 的真实实现。
    """
    import memory_bus
    if (getattr(memory_bus, "DOMAINS", ()) or "recording" in memory_bus.SOURCES):
        return
    original = memory_bus.resolve_scope

    def resolve_scope(scope, *, root=None):
        if isinstance(scope, str) and scope.startswith("domain:"):
            name = scope[len("domain:"):]
            if name in DOMAIN_NAMES:
                return {"scope": scope, "session_id": "", "scope_downgraded": False}
            return None
        return original(scope, root=root)

    testcase.enterContext(mock.patch.object(memory_bus, "resolve_scope", resolve_scope))
    testcase.enterContext(mock.patch.object(
        memory_bus, "SOURCES", (*memory_bus.SOURCES, "recording")))


class _Case(unittest.TestCase):
    """临时目录 + 假 lark-cli；任何真实数据根都不碰。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="rec-whitelist-"))
        self.minutes_dir = self.tmp / "minutes"
        self.minutes_dir.mkdir()
        self.data_root = self.tmp / "data"
        self.data_root.mkdir()
        self.store_root = self.tmp / "recordings"
        saved = {name: os.environ.get(name) for name in ("JARVIS_DATA_ROOT",)}
        os.environ["JARVIS_DATA_ROOT"] = str(self.data_root)

        def restore() -> None:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

        self.addCleanup(restore)

    # -- 假 lark-cli ---------------------------------------------------------

    def install_cli(self, entry: dict) -> Path:
        """`entry` 是 minutes +detail 回包里的那条 minute 对象（真实形状）。"""
        argv_log = self.minutes_dir / "argv.log"
        payload = self.minutes_dir / "detail.json"
        payload.write_text(json.dumps(
            {"ok": True, "data": {"minutes": [entry]}}, ensure_ascii=False),
            encoding="utf-8")
        script = self.minutes_dir / "lark-cli"
        script.write_text(
            "#!/bin/sh\n"
            "echo \"$@\" >> %s\n"
            "if [ \"$1\" = drive ]; then\n"
            "  echo '{\"ok\":true,\"data\":{\"file_token\":\"ftok-123\"}}'; exit 0; fi\n"
            "if [ \"$1\" = minutes ] && [ \"$2\" = +upload ]; then\n"
            # 真机形状（lark-cli 文档「输出结果示例」）：+upload 同时回 minute_url。
            "  echo '{\"ok\":true,\"data\":{\"minute_token\":\"mtok-456\","
            "\"minute_url\":\"https://sz.feishu.cn/minutes/mtok-456\"}}'; exit 0; fi\n"
            "if [ \"$1\" = minutes ]; then cat %s; exit 0; fi\n"
            "echo '{\"ok\":false,\"error\":{\"type\":\"x\"}}'; exit 1\n"
            % (argv_log, payload))
        os.chmod(script, 0o700)
        (self.minutes_dir / "enabled").write_text("")
        return argv_log

    # -- 一条录音走完整链路（无 HTTP、无 ffmpeg） ----------------------------

    def run_recording(self, entry: dict, *, media: bytes = FAKE_M4A,
                      duration: float = 600.0) -> tuple:
        self.install_cli(entry)
        store = ru.RecordingUpload(self.store_root,
                                   backend=ru.LarkCliBackend(self.minutes_dir))
        recording_id = str(uuid.uuid4())
        total_sha = hashlib.sha256(media).hexdigest()
        status, payload = store.create("phone-1", json.dumps({
            "schema_version": 1, "recording_id": recording_id,
            "created_at": "2026-11-23T08:06:32Z", "total_bytes": len(media),
            "total_sha256": total_sha, "duration_seconds": duration,
            "media_type": "audio/mp4", "media_layout": "single",
            "title": "会议", "learn_speaking_style": False,
        }).encode("utf-8"))
        self.assertEqual(status, 201, payload)
        session = payload["upload_session_id"]
        status, payload = store.put_chunk(
            "phone-1", recording_id, 0, media, session,
            "bytes 0-%d/%d" % (len(media) - 1, len(media)),
            hashlib.sha256(media).hexdigest(), "audio/mp4")
        self.assertEqual(status, 200, payload)
        status, payload = store.complete("phone-1", recording_id, json.dumps({
            "schema_version": 1, "upload_session_id": session,
            "completion_id": str(uuid.uuid4()),
            "total_sha256": total_sha}).encode("utf-8"))
        self.assertEqual(status, 202, payload)
        deadline = time.monotonic() + 60
        snap: dict = {}
        while time.monotonic() < deadline:
            _status, snap = store.transcription("phone-1", recording_id, "")
            if snap["state"] in ("completed", "failed", "unknown"):
                break
            time.sleep(0.1)
        self.assertEqual(snap.get("state"), "completed", snap)
        return store, recording_id, snap

    def dump_recordings_db(self) -> str:
        """全库 dump（所有表、所有列）——用来 grep 逐字稿全文。"""
        db = sqlite3.connect(self.store_root / "recordings.sqlite3")
        try:
            chunks: list[str] = []
            for (table,) in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                for row in db.execute('SELECT * FROM "%s"' % table).fetchall():
                    chunks.append(" ".join(str(value) for value in row))
            return "\n".join(chunks)
        finally:
            db.close()


class TranscriptWhitelistCase(_Case):
    """B2：只有 transcript 字段被丢，摘要和要点留下，全文不落库。"""

    def test_transcript_field_is_dropped_but_summary_and_points_survive(self):
        canary = "TRANSCRIPT-canary-全文逐字稿 这是一整段逐字稿的正文"
        store, _recording_id, snap = self.run_recording({
            "minute_token": "mtok-456",
            "url": "https://sz.feishu.cn/minutes/omgb123",
            "summary": "讨论了 Q4 投放预算",
            "key_points": ["预算 30 万", "下周一复盘"],
            "transcript": canary,
            "transcript_file": "TRANSCRIPT-canary-file.txt",
            "subtitles": [{"text": canary}],
        })
        self.assertTrue(getattr(store.backend, "transcript_dropped", False))
        # 摘要和要点都在。
        self.assertEqual(snap["summary"], "讨论了 Q4 投放预算")
        self.assertEqual(snap["key_points"], ["预算 30 万", "下周一复盘"])
        self.assertEqual(snap["summary_state"], "available")
        # 全库 dump（所有表、所有列）里没有逐字稿全文。
        dump = self.dump_recordings_db()
        self.assertNotIn(canary, dump)
        self.assertNotIn("这是什么", dump)

    def test_summary_quoting_the_word_transcript_is_kept_verbatim(self):
        summary = ("他说「transcript 只是 CLI 的一个参数」，原话是"
                   "“别把逐字稿存到本地，transcription 也一样”。")
        _store, _recording_id, snap = self.run_recording({
            "minute_token": "mtok-456",
            "url": "https://sz.feishu.cn/minutes/omgb123",
            "summary": summary,
            "key_points": ["transcription 这个词出现了两次"],
        })
        self.assertEqual(snap["summary"], summary)
        self.assertEqual(snap["key_points"], ["transcription 这个词出现了两次"])

    def test_detail_call_asks_for_summary_only(self):
        argv_log = self.install_cli(dict(DETAIL_ENTRY))
        backend = ru.LarkCliBackend(self.minutes_dir)
        info = backend.fetch_minutes("mtok-456")
        # 只留白名单里的四个键。
        self.assertEqual(info, {"ready": True,
                                "url": "https://sz.feishu.cn/minutes/omgb123",
                                "summary": "真机待验证", "key_points": ["一"]})
        argv = argv_log.read_text()
        self.assertIn("--summary", argv)
        self.assertNotIn("--transcript", argv)
        self.assertNotIn("--output-dir", argv)

    def test_other_summary_shapes_are_understood(self):
        # summary 是对象（content/text）时取 content/text。
        self.install_cli({"minute_token": "mtok-456",
                          "url": "https://sz.feishu.cn/minutes/omgb123",
                          "summary": {"content": "对象形状的摘要"}})
        info = ru.LarkCliBackend(self.minutes_dir).fetch_minutes("mtok-456")
        self.assertEqual(info["summary"], "对象形状的摘要")
        # 顶层没有 summary 时认 artifacts.summary（字符串或带 text 的对象），
        # 要点缺失就从摘要里按行拆。
        self.install_cli({"minute_token": "mtok-456",
                          "url": "https://sz.feishu.cn/minutes/omgb123",
                          "artifacts": {"summary": {"text": "结论\n- 甲\n- 乙\n普通一行"}}})
        info = ru.LarkCliBackend(self.minutes_dir).fetch_minutes("mtok-456")
        self.assertEqual(info["summary"], "结论\n- 甲\n- 乙\n普通一行")
        self.assertEqual(info["key_points"], ["甲", "乙"])
        self.install_cli({"minute_token": "mtok-456",
                          "artifacts": {"summary": "artifacts 字符串摘要"}})
        info = ru.LarkCliBackend(self.minutes_dir).fetch_minutes("mtok-456")
        self.assertEqual(info["summary"], "artifacts 字符串摘要")

    def test_too_long_summary_is_compressed_then_falls_back_to_truncation(self):
        entry = {"minute_token": "mtok-456",
                 "url": "https://sz.feishu.cn/minutes/omgb123",
                 "summary": "很长的会议记录。" * 2000}   # > SUMMARY_MAX_CHARS
        # 1) 模型可用：压缩后的摘要落库，不算截断。
        with mock.patch("light_judge.judge", return_value={
                "summary": "压缩后的摘要", "key_points": ["要点甲"]}):
            _store, _rid, snap = self.run_recording(dict(entry))
        self.assertEqual(snap["summary"], "压缩后的摘要")
        self.assertEqual(snap["key_points"], ["要点甲"])
        self.assertFalse(snap["summary_truncated"])
        # 2) 模型不可用（pytest 里钉住线路恒 None）：退回截断并置 summary_truncated。
        with mock.patch("light_judge.judge", return_value=None):
            _store, _rid, snap = self.run_recording(dict(entry))
        self.assertEqual(len(snap["summary"]), ru.SUMMARY_MAX_CHARS)
        self.assertTrue(snap["summary_truncated"])


class RecordingMemoryCase(_Case):
    """B3：录完一条，domain:recording 里有一条带妙记链接的 memory.fact。"""

    def test_recording_lands_in_the_recording_domain_with_its_link(self):
        _domain_interface(self)
        _store, recording_id, snap = self.run_recording({
            "minute_token": "mtok-456",
            "url": "https://sz.feishu.cn/minutes/omgb123",
            "summary": "讨论了 Q4 投放预算",
            "key_points": ["预算 30 万", "下周一复盘"],
        })
        self.assertEqual(snap["state"], "completed", snap)
        conn = sqlite3.connect(self.data_root / "mind.db")
        try:
            rows = conn.execute(
                "SELECT payload FROM entries WHERE category='memory.fact'").fetchall()
        finally:
            conn.close()
        entries = [json.loads(payload) for (payload,) in rows]
        ours = [entry for entry in entries
                if entry.get("scope") == "domain:recording"]
        self.assertEqual(len(ours), 1, entries)
        entry = ours[0]
        self.assertEqual(entry["kind"], "fact")
        self.assertEqual(entry["source_kind"], "recording")
        self.assertEqual(entry["source_ref"], "recording:%s" % recording_id)
        self.assertEqual(entry["idem_key"], "rec:%s" % recording_id)
        # 妙记链接、摘要、要点、创建时间（上海）与时长都在正文里。
        self.assertIn("妙记：https://sz.feishu.cn/minutes/omgb123", entry["content"])
        self.assertIn("摘要：讨论了 Q4 投放预算", entry["content"])
        self.assertIn("要点：1) 预算 30 万 2) 下周一复盘", entry["content"])
        self.assertIn("录音 2026-11-23 16:06（10分钟）", entry["content"])
        self.assertLessEqual(len(entry["content"]), ru.RECORDING_MEMORY_MAX_CHARS)
        # memory_refs 里带 bus: 前缀，memory_state 仍是 written（手机可删本地副本）。
        self.assertEqual(snap["memory_state"], "written", snap)
        self.assertTrue(any(ref.startswith("bus:") for ref in snap["memory_refs"]),
                        snap["memory_refs"])

    def test_transient_bus_failure_is_retried_not_masked(self):
        """B7：remember_simple 返回 None 是"写失败"，不是"库不存在"。

        实测（复审 R7）：并发下 17% 的写会因为 MEMORY_HOT_SYNC_MS 的忙超时返回 None。
        旧代码把 None 一律当 unavailable，聚合再因为 facts 写成功而报 written ——
        mind.db 里根本没有这次录音的条目，而手机被告知可以删本地副本、重试也不会再来。
        """
        _domain_interface(self)
        with mock.patch("memory_bus.remember_simple", return_value=None):
            store, _recording_id, snap = self.run_recording({
                "minute_token": "mtok-456",
                "url": "https://sz.feishu.cn/minutes/omgb123",
                "summary": "摘要甲",
                "key_points": ["要点甲"],
            })
        self.assertEqual(snap["state"], "completed", snap)
        self.assertEqual(snap["memory_state"], "failed", snap)   # 可重试
        self.assertFalse(snap["local_copy_may_be_deleted"], snap)
        self.assertFalse(any(ref.startswith("bus:") for ref in snap["memory_refs"]),
                         snap["memory_refs"])
        # 重试一次（这次总线正常）必须真的补写上 domain:recording。
        result = store.retry_failed_memory(limit=5)
        self.assertGreaterEqual(result.get("retried", 0), 1, result)
        conn = sqlite3.connect(self.data_root / "mind.db")
        try:
            rows = conn.execute("SELECT payload FROM entries WHERE category='memory.fact'").fetchall()
        finally:
            conn.close()
        scopes = [json.loads(payload).get("scope") for (payload,) in rows]
        self.assertIn("domain:recording", scopes)

    def test_missing_memory_library_is_unavailable_not_failed(self):
        """库真的不认 domain:recording（C 包未装）时：facts 照旧算 written，不无限重试。"""
        with mock.patch.object(ru, "_memory_bus_accepts_recording", return_value=False), \
                mock.patch("memory_bus.remember_simple", return_value=None):
            _store, _recording_id, snap = self.run_recording(dict(DETAIL_ENTRY))
        self.assertEqual(snap["state"], "completed", snap)
        self.assertEqual(snap["memory_state"], "written", snap)

    def test_real_lark_shape_artifacts_summary(self):
        """按真机文档形状取摘要与要点（复审阻断项 B4）。

        `lark-cli minutes +detail --help`（1.0.99）与
        `lark-cli skills read lark-meeting/references/lark-minutes-detail.md` 确认：
        产物 flag 是 --summary/--todo/--chapter/--keyword/--transcript，输出在
        data.minutes[].artifacts.{summary,todos,chapters}；+detail 不回链接，
        链接来自 +upload 的 minute_url。
        """
        argv_log = self.install_cli({
            "minute_token": "mtok-456",
            "title": "11月23日 讨论",
            "artifacts": {
                "summary": "讨论了 Q4 投放预算，定了下周一复盘。",
                "todos": [{"content": "下周一复盘"}, "补齐 30 万预算明细"],
                "chapters": [{"title": "预算分配"}],
            },
        })
        backend = ru.LarkCliBackend(self.minutes_dir)
        info = backend.fetch_minutes("mtok-456")
        # 先走一遍 +upload，链接从那里来（+detail 不含 url）
        url_info = ru.LarkCliBackend(self.minutes_dir)
        url_info.create_minutes("ftok-123")
        info_with_link = url_info.fetch_minutes("mtok-456")
        self.assertEqual(info["summary"], "讨论了 Q4 投放预算，定了下周一复盘。")
        self.assertEqual(info["key_points"], ["下周一复盘", "补齐 30 万预算明细", "预算分配"])
        self.assertIsNone(info["url"], "回包里没有链接时不要编一个")
        self.assertEqual(info_with_link["url"], "https://sz.feishu.cn/minutes/mtok-456")
        argv = argv_log.read_text()
        for flag in ("--summary", "--todo", "--chapter"):
            self.assertIn(flag, argv)
        for forbidden in ("--transcript", "--output-dir"):
            self.assertNotIn(forbidden, argv)

    def test_render_crash_never_breaks_the_completed_recording(self):
        """复审阻断项 B2：记忆正文渲染抛异常必须被吞掉。

        旧实现把 `_recording_memory_text` 放在 try 之外：它一抛（读库遇到
        sqlite locked 就会），异常穿透 _ingest_memory → 整条录音被记成
        unknown（永不重提），连 stage(completed, summary=…) 都跑不到，摘要和
        妙记链接一起丢。
        """
        _domain_interface(self)
        with mock.patch.object(ru.RecordingUpload, "_recording_memory_text",
                               side_effect=RuntimeError("sqlite locked")):
            _store, _recording_id, snap = self.run_recording({
                "minute_token": "mtok-456",
                "url": "https://sz.feishu.cn/minutes/omgb123",
                "summary": "摘要还在",
                "key_points": ["要点还在"],
            })
        self.assertEqual(snap["state"], "completed", snap)      # 不是 unknown
        self.assertEqual(snap["summary"], "摘要还在")
        self.assertEqual(snap["key_points"], ["要点还在"])
        self.assertEqual(snap["minutes_url"], "https://sz.feishu.cn/minutes/omgb123")

    def test_one_lost_entry_keeps_memory_state_failed(self):
        """复审第 2 轮阻断项 B6：部分条目写失败不能被掩成 written。

        旧聚合逻辑只要有任何一条落地就报 written —— 落地失败的那条永远不会重试
        （重试只捞 memory_state='failed'），而手机那边拿到"已记住"的信号会删掉
        唯一的本地副本。
        """
        _domain_interface(self)

        class HalfStore:
            def add(self, content, session, source_message):
                if "要点乙" in content:
                    raise RuntimeError("disk full")
                return {"id": "fact-" + content[:4]}

        with mock.patch.object(ru.RecordingUpload, "_memory_store",
                               return_value=HalfStore()):
            _store, _recording_id, snap = self.run_recording({
                "minute_token": "mtok-456",
                "url": "https://sz.feishu.cn/minutes/omgb123",
                "summary": "摘要甲",
                "key_points": ["要点甲", "要点乙"],
            })
        self.assertEqual(snap["state"], "completed", snap)
        self.assertEqual(snap["memory_state"], "failed", snap)   # 不是 written
        # 已落地的引用仍然保留，重试是幂等的。
        self.assertTrue(any(ref.startswith("bus:") for ref in snap["memory_refs"]),
                        snap["memory_refs"])
        self.assertFalse(snap["local_copy_may_be_deleted"], snap)

    def test_minute_url_survives_a_process_restart(self):
        """观察项 O19：+detail 不回链接，链接靠 +upload 记；进程重启后仍要拿得到。"""
        self.install_cli({
            "minute_token": "mtok-456",
            "artifacts": {"summary": "重启后的摘要"},
        })
        first = ru.LarkCliBackend(self.minutes_dir)
        first.create_minutes("ftok-123")
        # 新实例 = 模拟进程重启（进程内 dict 已空）
        restarted = ru.LarkCliBackend(self.minutes_dir)
        info = restarted.fetch_minutes("mtok-456")
        self.assertEqual(info["url"], "https://sz.feishu.cn/minutes/mtok-456")
        self.assertEqual(info["summary"], "重启后的摘要")

    def test_minute_url_store_survives_concurrent_writers(self):
        """观察项 O19（复审 R16）：两条链路各写各的 token，不许互相覆盖。"""
        a = ru.LarkCliBackend(self.minutes_dir)
        b = ru.LarkCliBackend(self.minutes_dir)
        a._remember_minute_url("tok-aaa", {"minute_url": "https://sz.feishu.cn/minutes/tok-aaa"})
        b._remember_minute_url("tok-bbb", {"minute_url": "https://sz.feishu.cn/minutes/tok-bbb"})
        self.assertEqual(ru._load_minute_url(self.minutes_dir, "tok-aaa"),
                         "https://sz.feishu.cn/minutes/tok-aaa")
        self.assertEqual(ru._load_minute_url(self.minutes_dir, "tok-bbb"),
                         "https://sz.feishu.cn/minutes/tok-bbb")
        files = sorted(p.name for p in (self.minutes_dir / "minute_urls").iterdir())
        self.assertNotIn("minute_urls.json", files)
        self.assertFalse([name for name in files if name.endswith(".tmp")], files)

    def test_no_summary_but_points_is_still_retried(self):
        """B9：summary 为空但有点要的录音，以前 retry 捞不到（死行、手机永不许删）。"""
        _domain_interface(self)
        with mock.patch("memory_bus.remember_simple", return_value=None):
            store, _rid, snap = self.run_recording({
                "minute_token": "mtok-456",
                "url": "https://sz.feishu.cn/minutes/omgb123",
                "summary": None,
                "key_points": ["只要点，不要摘要"],
            })
        self.assertEqual(snap["memory_state"], "failed", snap)
        result = store.retry_failed_memory(limit=5)
        self.assertGreaterEqual(result.get("retried", 0), 1, result)   # 能被选中
        self.assertGreaterEqual(result.get("written", 0), 1, result)

    def test_memory_attempts_cap_marks_the_row_dead(self):
        """B8：重试要有上限；到顶置 skipped（手机可删）并记 memory_dead，不再无限挑。"""
        _domain_interface(self)
        with mock.patch("memory_bus.remember_simple", return_value=None):
            store, rid, snap = self.run_recording(dict(DETAIL_ENTRY))
            self.assertEqual(snap["memory_state"], "failed", snap)
            for _ in range(ru.MEMORY_MAX_ATTEMPTS):
                store.retry_failed_memory(limit=5)
        conn = store._connect()
        state, attempts = conn.execute(
            "SELECT memory_state, memory_attempts FROM recordings WHERE recording_id=?",
            (rid,)).fetchone()
        self.assertEqual(state, "skipped")
        self.assertGreaterEqual(attempts, ru.MEMORY_MAX_ATTEMPTS)
        self.assertEqual(store.retry_failed_memory(limit=5).get("retried"), 0,
                         "到顶后不该再被挑中")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
