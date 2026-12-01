"""HTTP acceptance for `POST /api/memories` (the App's memory must land in facts).

Before S5 the engine had no "create one fact" path at all: a fact could only come
out of conversation extraction, so a memory typed in the App never reached
JARVIS' memory store and was never recalled in a conversation. These tests walk
the real loopback server and then read `memory.db` / `mind.db` back with sqlite,
so "it was written" is proven by rows, not by the reply body.
"""

from __future__ import annotations

import fcntl
import http.client
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

import web_server

# The same fake-route shape test_web_tasks.py uses: a config pointing at a port
# nothing listens on, plus FAKE credentials, so no real model is ever reached.
FAKE_PORT = 57431


class MemoryCreateApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(
            prefix=".jarvis-memory-create-", dir=Path.home())
        folder = Path(self.temp.name)
        config = folder / "config.json"
        config.write_text(
            json.dumps(
                {
                    "model": "fake",
                    "provider": "custom",
                    "base_url": f"http://127.0.0.1:{FAKE_PORT}/v1",
                    "api_mode": "chat_completions",
                    "context_length": 256000,
                    "reasoning_effort": "high",
                }
            )
        )
        config.chmod(0o600)
        key = folder / "key"
        key.write_text("FAKE-memory-create")
        key.chmod(0o600)
        self.server = web_server.create_server(
            config_file=config,
            key_file=key,
            data_dir=folder / "data",
            port=0,
            test_local_port=FAKE_PORT,
        )
        self.root = Path(self.server.root)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.temp.cleanup()

    # -- helpers ---------------------------------------------------------

    def call(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        *,
        content_type: str | None = "application/json",
    ) -> tuple[int, Any]:
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=20)
        headers = {"Origin": self.server.origin}
        if content_type is not None:
            headers["Content-Type"] = content_type
        conn.request(method, path, body, headers)
        response = conn.getresponse()
        raw = response.read()
        ctype = response.getheader("Content-Type", "")
        conn.close()
        return response.status, (json.loads(raw) if "application/json" in ctype else raw)

    def create(self, payload: dict[str, Any]) -> tuple[int, Any]:
        return self.call(
            "POST", "/api/memories", json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def facts(self) -> list[sqlite3.Row]:
        database = self.root / "memory.db"
        self.assertTrue(database.is_file(), "memory.db must exist after a create")
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
            db.row_factory = sqlite3.Row
            return db.execute("SELECT * FROM facts ORDER BY rowid").fetchall()

    # -- the gap itself --------------------------------------------------

    def test_created_memory_lands_in_the_facts_table(self) -> None:
        status, reply = self.create({"content": "Sir 不吃香菜", "source": "watch-app"})
        self.assertEqual(status, 201, reply)
        self.assertTrue(reply["created"])
        memory = reply["memory"]
        self.assertRegex(memory["id"], r"^[0-9a-f]{32}$")
        self.assertEqual(memory["content"], "Sir 不吃香菜")
        self.assertEqual(memory["source_session"], "app-memory")
        self.assertEqual(memory["source_message"], "watch-app")
        self.assertEqual(memory["status"], "active")
        self.assertEqual(memory["version"], 1)

        # 实证：真的落在 facts 表里，不是只回了个 201。
        rows = self.facts()
        self.assertEqual([(r["id"], r["content"]) for r in rows],
                         [(memory["id"], "Sir 不吃香菜")])
        self.assertEqual(rows[0]["source_session"], "app-memory")

        # `GET /api/memories` 立刻能看到（同一个库，同一个 list()）。
        status, listed = self.call("GET", "/api/memories")
        self.assertEqual(status, 200)
        self.assertEqual([row["id"] for row in listed["memories"]], [memory["id"]])

    def test_created_memory_is_projected_into_the_memory_index(self) -> None:
        """索引投影：mind.db 有一条 memory.fact，memory_index.db 有对应条目，能搜到。"""
        status, reply = self.create({"content": "我养了一只叫墨墨的猫"})
        self.assertEqual(status, 201, reply)
        self.assertTrue(reply.get("indexed"), "create must report the projection result")

        mind = self.root / "mind.db"
        self.assertTrue(mind.is_file(), "the memory bus entry must exist")
        with sqlite3.connect(mind.as_uri() + "?mode=ro", uri=True) as db:
            entries = db.execute(
                "SELECT category, payload FROM entries WHERE category='memory.fact'").fetchall()
        self.assertEqual(len(entries), 1)
        self.assertIn("墨墨", json.loads(entries[0][1])["content"])

        index = self.root / "state" / "memory" / "memory_index.db"
        self.assertTrue(index.is_file(), "memory_index.db must be projected")
        with sqlite3.connect(index.as_uri() + "?mode=ro", uri=True) as db:
            items = db.execute(
                "SELECT item_id, content, scope FROM memory_items WHERE content LIKE '%墨墨%'"
            ).fetchall()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0][2], "global")

        # 召回面：MemoryIndex.search 用关键词就能命中这条 App 记忆。
        import memory_index

        hits, diagnostic = memory_index.MemoryIndex(self.root).search(
            "墨墨", session_id=None)
        self.assertEqual(diagnostic["status"], "ok")
        self.assertIn("墨墨", " ".join(hit.content for hit in hits))

    def test_duplicate_content_returns_the_existing_row_and_adds_nothing(self) -> None:
        first_status, first = self.create({"content": "我住在天水"})
        self.assertEqual(first_status, 201)
        second_status, second = self.create({"content": "  我住在天水。 "})
        self.assertEqual(second_status, 200, second)
        self.assertFalse(second["created"])
        self.assertEqual(second["memory"]["id"], first["memory"]["id"])
        self.assertEqual(len(self.facts()), 1)

    def test_deleted_content_comes_back_as_a_tombstone(self) -> None:
        status, created = self.create({"content": "我不喝咖啡"})
        self.assertEqual(status, 201)
        identity = created["memory"]["id"]
        self.assertEqual(
            self.call("POST", f"/api/memories/{identity}/delete",
                      b"{}")[0], 200)

        status, reply = self.create({"content": "我不喝咖啡"})
        self.assertEqual(status, 200, reply)
        self.assertEqual((reply["created"], reply["tombstoned"]), (False, True))
        self.assertNotIn("memory", reply)          # 不伪造一条不存在的行
        self.assertIn("墓碑", reply["detail"])
        self.assertEqual([r["status"] for r in self.facts()], ["deleted"])

    # -- request validation ---------------------------------------------

    def test_body_over_limit_is_413(self) -> None:
        oversized = json.dumps({"content": "字" * 9000}, ensure_ascii=False).encode()
        self.assertGreater(len(oversized), web_server.MEMORY_CREATE_BODY_LIMIT)
        self.assertEqual(self.call("POST", "/api/memories", oversized)[0], 413)
        self.assertEqual(self.facts(), [])

    def test_non_json_content_type_is_415(self) -> None:
        body = json.dumps({"content": "随便"}).encode()
        self.assertEqual(
            self.call("POST", "/api/memories", body, content_type="text/plain")[0], 415)
        self.assertEqual(
            self.call("POST", "/api/memories", body, content_type=None)[0], 415)
        self.assertEqual(self.facts(), [])

    def test_rejected_bodies_are_400_memory_create_rejected(self) -> None:
        for payload in (
            {},                                            # 缺 content
            {"content": ""},                               # 空
            {"content": "   "},                            # 只有空白
            {"content": 42},                               # 类型不对
            {"content": "字" * (web_server.MEMORY_CREATE_MAX_CHARS + 1)},
            {"content": "ok", "extra": 1},                 # 未知字段
            {"content": "ok", "session": "engine-internal"},  # 自造来源
            {"content": "ok", "source": "x" * 201},
        ):
            status, reply = self.create(payload)
            self.assertEqual(status, 400, payload)
            self.assertEqual(reply["error"], "memory_create_rejected", payload)
        self.assertEqual(self.facts(), [])

    def test_content_above_the_fact_bound_is_rejected_not_truncated(self) -> None:
        # 4000 是接口的界，1000 是 product_memory.bounded() 的硬上限：中间这一段
        # 必须如实拒绝（说明要拆几条），绝不先收下再悄悄截断。
        body = {"content": "字" * (web_server.MEMORY_FACT_MAX_CHARS + 1)}
        status, reply = self.create(body)
        self.assertEqual(status, 400, reply)
        self.assertEqual(reply["error"], "memory_create_rejected")
        self.assertIn(str(web_server.MEMORY_FACT_MAX_CHARS), reply["detail"])
        self.assertEqual(self.facts(), [])

    def test_busy_conversation_lock_is_409_and_writes_nothing(self) -> None:
        lock = Path(self.server.root) / "launcher-session.lock"
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            status, reply = self.create({"content": "我周末去爬山"})
            self.assertEqual(status, 409, reply)
            self.assertEqual(reply["error"], "conversation_busy")
            self.assertIn("请等待当前对话完成", reply["detail"])
            self.assertEqual(self.facts(), [])
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        # 锁放掉之后同一份内容可以正常建
        self.assertEqual(self.create({"content": "我周末去爬山"})[0], 201)
        self.assertEqual(len(self.facts()), 1)


if __name__ == "__main__":
    unittest.main()
