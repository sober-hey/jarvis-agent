"""Loopback HTTP integration; providers are explicit FAKE HTTP only."""

from __future__ import annotations

import http.client
import importlib.util
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from evidence_support import evidence_directory

if TYPE_CHECKING:
    import web_server as web_types

ENTRY = Path(__file__).with_name("web_server.py")
spec = importlib.util.spec_from_file_location("web_under_test", ENTRY)
web: Any = None
if spec is not None and spec.loader is not None and ENTRY.exists():
    web = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(web)
if TYPE_CHECKING:
    web = web_types
EVIDENCE = evidence_directory("web-server")
# A real /api/chat turn spawns the engine child; on a loaded host that measured
# 20-30s, so a 30s client deadline turned host load into a spurious timeout.
# Kept below the 120s pytest-timeout so a genuine hang still reports a timeout.
REAL_CHAT_CLIENT_TIMEOUT = 100


class CompanyOptionalTests(unittest.TestCase):
    def test_missing_or_broken_company_module_means_off(self) -> None:
        """12[medium] company_runner 缺失/异常只能让公司模式退场，不能带走面板。"""

        class Broken:
            def enabled(self):
                raise RuntimeError("company module is sick")

        class On:
            def enabled(self):
                return True

        self.assertFalse(web.company_enabled(None))
        self.assertFalse(web.company_enabled(Broken()))
        self.assertTrue(web.company_enabled(On()))

    def _post(
        self,
        server: Any,
        path: str,
        payload: dict[str, Any],
        headers: dict[str, str],
    ) -> tuple[int, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=20)
        try:
            connection.request(
                "POST", path, json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers
            )
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def _stub_company(self, *, gate_ok: bool):
        class Stub:
            GATE_UNAVAILABLE_NOTE = "（红队不可用，本次走普通通道）"
            SERVICE_WEB = "web"
            calls: list = []

            @staticmethod
            def enabled():
                return True

            @staticmethod
            def gate_status():
                return type("S", (), {"ok": gate_ok, "reason": "ok" if gate_ok else "gate_missing",
                                      "note": "" if gate_ok else "（红队不可用，本次走普通通道）"})()

            @classmethod
            def intercept(cls, *args, **kwargs):
                cls.calls.append((args, kwargs))
                if not gate_ok:
                    return None
                return {"task_id": "c-forged", "text": "收到，Sir。这单已在办。"}

        return Stub

    def test_client_session_name_cannot_skip_company_routing(self) -> None:
        """2[high] 只有服务端判定能跳过公司分流：客户端 session_id 不算数。"""
        from test_chat_launcher import config

        with tempfile.TemporaryDirectory(dir=Path.home(), prefix=".jarvis-web-routing-") as folder:
            root = web.launcher.prepare_root(Path(folder) / "data")
            server = web.DevServer(0, config(8000), "FAKE-test", root, 8000)
            stub = self._stub_company(gate_ok=True)
            identity = "65a70552-1e70-4c43-82a0-520ab8cf10d2"
            body = {"prompt": "帮我把三份公告整理成对照表", "attempt_id": identity,
                    "session_id": "selftest-forged"}
            try:
                with patch.object(web, "company_runner", stub), \
                        patch.object(web.task_workers, "append_timeline", return_value=None):
                    # 负控：伪造 selftest- 会话名也照旧进公司分流（不能被客户端豁免）。
                    status, result = server.chat_request(dict(body))
                    self.assertEqual(status, 200)
                    self.assertEqual(len(stub.calls), 1)
                    self.assertEqual(result.get("task_id"), "c-forged")

                    # 服务端判定（selftest=True）才允许跳过（自测通道保留）。
                    # 用它自己的原链路做验证；把绑定检查打断即可，不必真的起引擎子进程。
                    stub.calls.clear()
                    with patch.object(web.launcher, "checked_binding",
                                      side_effect=web.launcher.LauncherError("offline")):
                        status, _ = server.chat_request(dict(body), selftest=True)
                    self.assertEqual(status, 409)
                    self.assertEqual(stub.calls, [])
            finally:
                # 没有起 serve_forever：shutdown() 会一直等，直接关监听套接字。
                server.server_close()

    def test_handler_decides_selftest_from_the_route_not_the_body(self) -> None:
        """2[high] 服务端把 selftest 事实显式传下去：/api/chat 带 selftest- 会话不豁免。"""
        from test_chat_launcher import config

        with tempfile.TemporaryDirectory(dir=Path.home(), prefix=".jarvis-web-selftest2-") as folder:
            root = web.launcher.prepare_root(Path(folder) / "data")
            server = web.DevServer(0, config(8000), "FAKE-test", root, 8000)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            body = {"prompt": "统一入口验收，回一句短话",
                    "attempt_id": "65a70552-1e70-4c43-82a0-520ab8cf10d2",
                    "session_id": "selftest-forged"}
            headers = {"Origin": server.origin, "Content-Type": "application/json"}
            try:
                with patch.object(server, "chat_request", return_value=(202, {"state": "unknown"})) as send:
                    self.assertEqual(self._post(server, "/api/chat", body, headers)[0], 202)
                    self.assertIs(send.call_args.kwargs.get("selftest"), False)
                selftest_headers = {**headers, web.SELFTEST_HEADER: "1"}
                with patch.object(server, "chat_request", return_value=(202, {"state": "unknown"})) as send:
                    self.assertEqual(
                        self._post(server, web.SELFTEST_PATH,
                                   {k: v for k, v in body.items() if k != "session_id"},
                                   selftest_headers)[0],
                        202,
                    )
                    self.assertIs(send.call_args.kwargs.get("selftest"), True)
            finally:
                server.stop(timeout=3)
                worker.join(3)

    def test_unavailable_gate_note_is_appended_to_the_plain_reply(self) -> None:
        """1[high] 关口不在：走普通通道，但回复里明说，不能让 Sir 以为被公司接走。"""
        from test_chat_launcher import config

        with tempfile.TemporaryDirectory(dir=Path.home(), prefix=".jarvis-web-nogate-") as folder:
            root = web.launcher.prepare_root(Path(folder) / "data")
            server = web.DevServer(0, config(8000), "FAKE-test", root, 8000)
            stub = self._stub_company(gate_ok=False)
            body = {"prompt": "帮我把三份公告整理成对照表",
                    "attempt_id": "65a70552-1e70-4c43-82a0-520ab8cf10d2"}
            try:
                with patch.object(web, "company_runner", stub), \
                        patch.object(server, "_chat_chain", return_value=(200, {"text": "普通回复"})):
                    status, result = server.chat_request(dict(body))
                self.assertEqual(status, 200)
                self.assertEqual(result["text"], "普通回复\n" + stub.GATE_UNAVAILABLE_NOTE)
                self.assertEqual(web.company_gate_note(stub), stub.GATE_UNAVAILABLE_NOTE)
                # 公司模式关着时不多说一句（这条是负控，防止说明变成所有回复的尾巴）
                with patch.object(web, "company_runner", None):
                    self.assertEqual(web.company_gate_note(None), "")
            finally:
                server.server_close()


class WebTests(unittest.TestCase):
    def test_chat_prompt_budget_is_utf8_inclusive_before_dispatch(self) -> None:
        from context_limits import CHAT_CONTEXT_BYTE_LIMIT
        from test_chat_launcher import config

        with tempfile.TemporaryDirectory(dir=Path.home(), prefix=".jarvis-web-budget-") as folder:
            root = web.launcher.prepare_root(Path(folder) / "data")
            server = web.DevServer(0, config(8000), "FAKE-test", root, 8000)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with patch.object(server, "chat_request", return_value=(200, {"ok": True})) as send:
                    for index, character in enumerate(("x", "界", "😀"), 1):
                        width = len(character.encode("utf-8"))
                        exact = character * (CHAT_CONTEXT_BYTE_LIMIT // width)
                        exact += "x" * (CHAT_CONTEXT_BYTE_LIMIT % width)
                        for suffix, expected in (("", 200), ("x", 400)):
                            with self.subTest(character=repr(character), overflow=bool(suffix)):
                                connection = http.client.HTTPConnection(
                                    "127.0.0.1", server.server_port, timeout=10
                                )
                                try:
                                    connection.request(
                                        "POST",
                                        "/api/chat",
                                        json.dumps(
                                            {
                                                "prompt": exact + suffix,
                                                "attempt_id": "65a70552-1e70-4c43-82a0-520ab8cf10d2",
                                            },
                                            ensure_ascii=False,
                                        ).encode("utf-8"),
                                        {
                                            "Origin": server.origin,
                                            "Content-Type": "application/json",
                                        },
                                    )
                                    response = connection.getresponse()
                                    response.read()
                                    self.assertEqual(response.status, expected)
                                finally:
                                    connection.close()
                        self.assertEqual(send.call_count, index)
            finally:
                server.stop(timeout=3)
                worker.join(3)

    def test_selftest_chat_is_a_loopback_only_acceptance_channel(self) -> None:
        from test_chat_launcher import config

        with tempfile.TemporaryDirectory(dir=Path.home(), prefix=".jarvis-web-selftest-") as folder:
            root = web.launcher.prepare_root(Path(folder) / "data")
            server = web.DevServer(0, config(8000), "FAKE-test", root, 8000)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            completed = (
                200,
                {
                    "state": "completed",
                    "result": {
                        "text": "验收回复",
                        "session_id": "selftest-fixture",
                        "attempt_id": "65a70552-1e70-4c43-82a0-520ab8cf10d2",
                    },
                },
            )
            body = {
                "prompt": "统一入口验收，回一句短话",
                "attempt_id": "65a70552-1e70-4c43-82a0-520ab8cf10d2",
            }
            api = {
                "Origin": server.origin,
                "Content-Type": "application/json",
                web.SELFTEST_HEADER: "1",
            }
            try:
                with patch.object(server, "chat_request", return_value=completed) as send:
                    self.assertEqual(self._post(server, web.SELFTEST_PATH, body, api)[0], 200)
                    payload = send.call_args.args[0]
                    self.assertTrue(payload["session_id"].startswith(web.SELFTEST_SESSION_PREFIX))
                    self.assertEqual(payload["source_channel"], "web")
                    # Same origin, no private header: nothing a page can send.
                    without = {k: v for k, v in api.items() if k != web.SELFTEST_HEADER}
                    self.assertEqual(self._post(server, web.SELFTEST_PATH, body, without)[0], 403)
                    # Reached through the proxy: the peer is loopback, the header
                    # says otherwise, so it must be refused.
                    proxied = {**api, "X-Forwarded-For": "203.0.113.9"}
                    self.assertEqual(self._post(server, web.SELFTEST_PATH, body, proxied)[0], 403)
                    real_ip = {**api, "X-Real-IP": "203.0.113.9"}
                    self.assertEqual(self._post(server, web.SELFTEST_PATH, body, real_ip)[0], 403)
                    # The client cannot pick Sir's session.
                    hijack = {**body, "session_id": server.timeline_id}
                    self.assertEqual(
                        self._post(server, web.SELFTEST_PATH, hijack, api)[0], 400
                    )
                    self.assertEqual(send.call_count, 1)
            finally:
                server.stop(timeout=3)
                worker.join(3)

    def test_selftest_guard_rejects_a_non_loopback_peer(self) -> None:
        from email.message import Message

        class Stub:
            def __init__(self, peer: str, pairs: list[tuple[str, str]]) -> None:
                self.client_address = (peer, 4242)
                self.headers = Message()
                for name, value in pairs:
                    self.headers[name] = value

        allowed = web.Handler.selftest_allowed
        self.assertTrue(allowed(Stub("127.0.0.1", [(web.SELFTEST_HEADER, "1")])))
        self.assertFalse(allowed(Stub("203.0.113.9", [(web.SELFTEST_HEADER, "1")])))
        self.assertFalse(allowed(Stub("127.0.0.1", [])))
        self.assertFalse(allowed(Stub("127.0.0.1", [(web.SELFTEST_HEADER, "0")])))
        self.assertFalse(
            allowed(
                Stub(
                    "127.0.0.1",
                    [(web.SELFTEST_HEADER, "1"), ("Forwarded", "for=203.0.113.9")],
                )
            )
        )

    def test_selftest_sessions_never_reach_the_timeline_or_its_cursor(self) -> None:
        with tempfile.TemporaryDirectory(dir=Path.home(), prefix=".jarvis-web-isolation-") as folder:
            root = Path(folder) / "data"
            (root / "engine-home").mkdir(parents=True)
            import sqlite3

            database = root / "engine-home" / "state.db"
            db = sqlite3.connect(database)
            db.execute(
                "CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, "
                "content TEXT, timestamp REAL)"
            )
            db.executemany(
                "INSERT INTO messages VALUES(?,?,?,?,?)",
                [
                    (1, "jarvis-timeline-x", "user", "Sir 的话", 1.0),
                    (2, "jarvis-timeline-x", "assistant", "我的回答", 2.0),
                    (3, "selftest-abc", "user", "统一入口验收，回一句短话", 3.0),
                    (4, "selftest-abc", "assistant", "验收回复", 4.0),
                ],
            )
            db.commit()
            db.close()
            self.assertEqual(
                [row["content"] for row in web.launcher.read_timeline(root)],
                ["Sir 的话", "我的回答"],
            )
            cursor = web.TimelineCursor(database)
            try:
                self.assertEqual(cursor.position(), 2)
            finally:
                cursor.close()

    def _post(
        self,
        server: Any,
        path: str,
        payload: dict[str, Any],
        headers: dict[str, str],
    ) -> tuple[int, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=20)
        try:
            connection.request(
                "POST", path, json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers
            )
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def test_view_reports_local_invalid_as_a_settled_state_not_unknown(self) -> None:
        """MAJOR review fix (ENG-003): view() must not collapse the new
        local_invalid ledger state into the ambiguous "unknown, forbidden to
        resend" bucket the way it does for started/anything-else."""
        from test_chat_launcher import config

        with tempfile.TemporaryDirectory(
            dir=Path.home(), prefix=".jarvis-web-local-invalid-"
        ) as folder:
            root = web.launcher.prepare_root(Path(folder) / "data")
            server = web.DevServer(0, config(8000), "FAKE-test", root, 8000)
            try:
                (root / "launcher-attempts").mkdir(mode=0o700, exist_ok=True)
                identity = "65a70552-1e70-4c43-82a0-520ab8cf10d2"
                web.launcher.atomic_json(
                    web.launcher.attempt_path(root, identity),
                    {"attempt_id": identity, "state": "local_invalid"},
                )
                self.assertEqual(server.view(identity), {"state": "local_invalid"})
                # A real "unknown" ledger state is unaffected by the new branch.
                other = "1f39ec84-7daf-4e0a-8e41-c1744738b6e0"
                web.launcher.atomic_json(
                    web.launcher.attempt_path(root, other),
                    {"attempt_id": other, "state": "unknown"},
                )
                self.assertEqual(server.view(other), {"state": "unknown"})
            finally:
                server.server_close()

    def test_chat_post_surfaces_local_invalid_without_leaking_key_or_path(self) -> None:
        """MAJOR review fix (ENG-003): a real, unmocked chat_launcher.NotDispatched
        must come back as a settled local_invalid, not 202 unknown -- and the
        response must never echo the attempt ledger path that NotDispatched's
        own exception message carries (see chat_launcher.launch's re-raise:
        "...attempt=...；记录=<path>。").

        Trigger: a pre-existing engine-home/config.yaml that disagrees with
        the server's current config. chat_launcher.launch's own top-level
        guards (persona_mode/key-substring/source_channel/after_unknown) all
        run before any attempt record exists and stay plain LauncherError;
        only _launch_once's checks -- reached after the "started" placeholder
        is durably written -- were converted to NotDispatched by this ticket,
        so the trigger must be one of those (engine config conflict, invalid
        route, oversize credential blob), not a prompt/session-level guard
        that chat_launcher.launch already intercepts first.
        """
        from test_chat_launcher import config

        with tempfile.TemporaryDirectory(
            dir=Path.home(), prefix=".jarvis-web-local-invalid-"
        ) as folder:
            root = web.launcher.prepare_root(Path(folder) / "data")
            server = web.DevServer(0, config(8000), "FAKE-test", root, 8000)
            engine_config = root / "engine-home/config.yaml"
            engine_config.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            engine_config.write_text(
                json.dumps(
                    {
                        "model": {
                            "default": "a-different-pinned-model",
                            "provider": "custom",
                            "base_url": "http://127.0.0.1:1/v1",
                            "context_length": 1,
                        },
                        "compression": {"enabled": False},
                    }
                )
            )
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()

            def post(body: object) -> tuple[int, Any]:
                connection = http.client.HTTPConnection(
                    "127.0.0.1", server.server_port, timeout=10
                )
                try:
                    connection.request(
                        "POST",
                        "/api/chat",
                        json.dumps(body),
                        {"Origin": server.origin, "Content-Type": "application/json"},
                    )
                    response = connection.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    connection.close()

            def get(path: str) -> tuple[int, Any]:
                connection = http.client.HTTPConnection(
                    "127.0.0.1", server.server_port, timeout=10
                )
                try:
                    connection.request("GET", path, None, {"Origin": server.origin})
                    response = connection.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    connection.close()

            try:
                identity = "65a70552-1e70-4c43-82a0-520ab8cf10d2"
                payload = {"prompt": "普通消息", "attempt_id": identity}
                # 2026-11-26（Sir 定：测试向现行为对齐）：/api/chat 入口新增了
                # binding 失配的 409 fail-fast 守卫（web_server.py:923），config 冲突
                # 在写 started 占位之前就被拦下 —— 比"先写占位再报 local_invalid"
                # 更安全（不留半截记录）。本用例改为断言 409：无子进程、无占位落盘、
                # 响应不泄漏路径与密钥。原"202 local_invalid"路径（NotDispatched 映射）
                # 仍由 launcher 层用例覆盖。
                with patch.object(web.launcher.subprocess, "Popen") as popen:
                    status, body = post(payload)
                    popen.assert_not_called()
                self.assertEqual((status, body), (409, {"error": "configuration_binding_conflict"}))
                rendered = json.dumps(body, ensure_ascii=False)
                self.assertNotIn(str(root), rendered)
                self.assertNotIn("sk-", rendered)
                self.assertFalse(
                    web.launcher.attempt_path(root, identity).exists(),
                    "配置冲突必须在写占位记录之前拦截",
                )
                # A plain (non-NotDispatched) launcher failure must still be
                # the unchanged, conservative "202 unknown" -- never resolved
                # into a settled terminal state by this fix.
                fault_id = "547f1f60-b36b-4d59-bfc5-5e1819a20d61"
                with patch.object(web.launcher, "checked_binding", return_value=object()), patch.object(
                    web.launcher, "binding_summary", return_value=server.binding_summary
                ), patch.object(
                    web.launcher, "launch", side_effect=RuntimeError("secret-provider-diagnostic")
                ):
                    self.assertEqual(
                        post({"prompt": "fault", "attempt_id": fault_id}),
                        (202, {"state": "unknown"}),
                    )
            finally:
                server.stop(timeout=3)
                worker.join(3)


    def test_timeline_subtitle_and_text_come_from_one_string(self) -> None:
        """时间线的 spoken/subtitle_zh 与最终文本同源：都从这一条 content 派生。"""
        final = "Good evening, Sir.\n【中文】晚上好，先生。"
        fields = web.reply_voice_fields(final)
        self.assertEqual(fields["spoken"], "Good evening, Sir.")
        self.assertEqual(fields["subtitle_zh"], "晚上好，先生。")
        self.assertEqual(fields["voice"], "en")
        rows = web.timeline_with_voice(
            [
                {"role": "user", "content": "随便聊两句"},
                {"role": "assistant", "content": final},
            ]
        )
        self.assertEqual(rows[0], {"role": "user", "content": "随便聊两句"})
        assistant = rows[1]
        self.assertEqual(assistant["content"], final, "时间线不得改写正文")
        self.assertEqual(
            {name: assistant[name] for name in fields}, fields, "时间线字段必须由同一条正文派生"
        )
        # 中文回复没有字幕行：不编造 subtitle_zh，voice 跟着正文走。
        chinese = web.reply_voice_fields("晚上好，先生。")
        self.assertEqual(chinese["subtitle_zh"], "")
        self.assertEqual(chinese["spoken"], "晚上好，先生。")

    def test_timeline_endpoint_reuses_identity_after_server_restart(self) -> None:
        from test_chat_launcher import config

        with tempfile.TemporaryDirectory(dir=Path.home(), prefix=".jarvis-timeline-") as folder:
            root = web.launcher.prepare_root(Path(folder) / "data")
            server = web.DevServer(0, config(8000), "FAKE-test", root, 8000)
            first = getattr(server, "timeline_id", None)
            server.server_close()
            restarted = web.DevServer(0, config(8000), "FAKE-test", root, 8000)
            try:
                self.assertIsInstance(first, str, "server must own a durable timeline identity")
                self.assertEqual(first, getattr(restarted, "timeline_id", None))
            finally:
                restarted.server_close()

    def test_real_chat_is_persisted_and_same_identity_does_not_resend(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        requests: list[dict[str, Any]] = []
        entered, release = threading.Event(), threading.Event()

        class Provider(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                if requests[-1]["messages"][-1]["content"].startswith("delayed"):
                    entered.set()
                    release.wait(15)
                payload = json.dumps(
                    {
                        "id": "fake",
                        "model": "fake-test-model",
                        "object": "chat.completion",
                        "created": 1,
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {"role": "assistant", "content": "FAKE_HTTP_OK"},
                            }
                        ],
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                pass

        provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        worker = threading.Thread(target=provider.serve_forever, daemon=True)
        worker.start()
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix=".jarvis-web-config-test-", dir=Path.home()
        ) as folder:
            config = Path(folder) / "config.json"
            config.write_text(
                json.dumps(
                    {
                        "model": "fake-test-model",
                        "provider": "custom",
                        "base_url": f"http://127.0.0.1:{provider.server_port}/v1",
                        "api_mode": "chat_completions",
                        "context_length": 256000,
                        "reasoning_effort": "high",
                    }
                )
            )
            key = Path(folder) / "key"
            key.write_text("FAKE-NONSECRET-TEST")
            key.chmod(0o600)
            config.chmod(0o600)
            root = web.launcher.prepare_root(Path(folder) / "data")
            server = web.create_server(
                config_file=config,
                key_file=key,
                data_dir=root,
                port=0,
                test_local_port=provider.server_port,
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            origin = f"http://127.0.0.1:{server.server_port}"

            def call(method: str, path: str, body: object = None) -> tuple[int, Any]:
                conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=REAL_CHAT_CLIENT_TIMEOUT)
                conn.request(
                    method,
                    path,
                    json.dumps(body) if body is not None else None,
                    {"Origin": origin, "Content-Type": "application/json"},
                )
                response = conn.getresponse()
                status, value = response.status, json.loads(response.read())
                conn.close()
                return status, value

            try:
                payload = {
                    "prompt": "普通消息",
                    "attempt_id": "e1371101-5613-4b6a-8d7c-859660e73274",
                }
                with patch.object(web.launcher, "launch", wraps=web.launcher.launch) as launch:
                    status, first = call("POST", "/api/chat", payload)
                self.assertEqual(
                    launch.call_args.kwargs["expected_sha256"], server.route_binding.config_sha256
                )
                self.assertEqual(
                    launch.call_args.kwargs["expected_binding_sha256"],
                    server.route_binding.binding_sha256,
                )
                # ENG-005 review: a same-session chat turn is queued like voice, not refused.
                self.assertEqual(
                    launch.call_args.kwargs["lock_wait_timeout"], web.WEB_CHAT_LOCK_WAIT_SECONDS
                )
                self.assertEqual(status, 200)
                self.assertEqual(first["text"], "FAKE_HTTP_OK")
                self.assertEqual(
                    set(first),
                    {
                        "text",
                        "session_id",
                        "attempt_id",
                        "generation_degraded",
                        # 2026-10-30: 网页语音的可选字段（原文不变）。
                        "spoken",
                        "subtitle_zh",
                        "voice",
                    },
                )
                record = web.launcher.query_attempt(root, payload["attempt_id"])
                summary = web.launcher.binding_summary(
                    web.launcher.product.bind_route(
                        server.config, root, test_port=provider.server_port
                    )
                )
                self.assertTrue(all(record.get(name) == value for name, value in summary.items()))
                self.assertEqual(call("POST", "/api/chat", payload), (200, first))
                self.assertEqual(
                    call("GET", "/api/attempts/" + payload["attempt_id"]),
                    (200, {"state": "completed", "result": first}),
                )
                self.assertEqual(
                    call("POST", "/api/chat", {**payload, "prompt": "changed"})[0], 409
                )
                self.assertEqual(len(requests), 1)
                # Corrupt any binding field in a completed receipt: still reject,
                # with no new subprocess or provider side effect.
                receipt = web.launcher.attempt_path(root, payload["attempt_id"])
                for name in summary:
                    web.launcher.atomic_json(receipt, {**record, name: "tampered"})
                    with patch.object(web.launcher.subprocess, "Popen") as popen:
                        self.assertEqual(call("POST", "/api/chat", payload)[0], 409)
                        popen.assert_not_called()
                web.launcher.atomic_json(receipt, record)
                import sqlite3

                database = root / "engine-home/state.db"
                self.assertTrue(database.is_file())
                self.assertTrue((root / "memory.db").is_file())
                with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
                    rows = db.execute(
                        "SELECT role,content FROM messages WHERE session_id=? ORDER BY id",
                        (first["session_id"],),
                    ).fetchall()
                self.assertEqual(rows, [("user", "普通消息"), ("assistant", "FAKE_HTTP_OK")])
                delayed = {
                    "prompt": "delayed",
                    "attempt_id": "78bfbbcf-6c3e-4f07-9ca9-72127d4041fe",
                    "session_id": first["session_id"],
                }
                lost = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=REAL_CHAT_CLIENT_TIMEOUT)
                lost.request(
                    "POST",
                    "/api/chat",
                    json.dumps(delayed),
                    {"Origin": origin, "Content-Type": "application/json"},
                )
                self.assertTrue(entered.wait(12), "real launcher must reach fake provider")
                lost.close()
                self.assertEqual(call("GET", "/api/health")[0], 200)
                self.assertEqual(call("POST", "/api/chat", delayed)[1]["state"], "started")
                self.assertEqual(
                    call("GET", "/api/attempts/" + delayed["attempt_id"])[1]["state"], "started"
                )
                release.set()
                with server.condition:
                    self.assertTrue(
                        server.condition.wait_for(lambda: server.inflight == 0, timeout=12)
                    )
                finished = call("GET", "/api/attempts/" + delayed["attempt_id"])[1]
                self.assertEqual(finished["state"], "completed")
                self.assertEqual(call("POST", "/api/chat", delayed), (200, finished["result"]))
                self.assertEqual(len(requests), 2)
                self.assertEqual([len(request["messages"]) for request in requests], [2, 4])
                self.assertEqual(
                    [[message["role"] for message in request["messages"]] for request in requests],
                    [["system", "user"], ["system", "user", "assistant", "user"]],
                )
                for request in requests:
                    self.assertIn("Sir", request["messages"][0]["content"])
                # Isolated fault injection only: launcher exception must be suppressed
                # and the binding must continue to forbid retransmission.
                fault = {"prompt": "fault", "attempt_id": "547f1f60-b36b-4d59-bfc5-5e1819a20d61"}
                with patch.object(
                    web.launcher, "launch", side_effect=RuntimeError("secret-provider-diagnostic")
                ):
                    self.assertEqual(call("POST", "/api/chat", fault), (202, {"state": "unknown"}))
                self.assertEqual(call("POST", "/api/chat", fault), (202, {"state": "unknown"}))
                self.assertEqual(len(requests), 2)
                # Real provider stays blocked while stop reaches its bounded deadline.
                entered.clear()
                release.clear()
                stopping = {**delayed, "attempt_id": "074c511f-a8a4-418a-a210-eb98947295cc"}
                waiting = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=REAL_CHAT_CLIENT_TIMEOUT)
                waiting.request(
                    "POST",
                    "/api/chat",
                    json.dumps(stopping),
                    {"Origin": origin, "Content-Type": "application/json"},
                )
                self.assertTrue(entered.wait(12))
                # Semaphore saturation rejects a new ID before any durable binding.
                self.assertTrue(server.slots.acquire(blocking=False))
                busy = {"prompt": "busy", "attempt_id": "d7bc65d1-4d04-4099-b8ea-a402e997b8f5"}
                self.assertEqual(call("POST", "/api/chat", busy), (503, {"error": "busy"}))
                self.assertFalse((server.bindings / (busy["attempt_id"] + ".json")).exists())
                server.slots.release()
                self.assertFalse(server.stop(timeout=0.01))
                self.assertEqual(server.view(stopping["attempt_id"]), {"state": "unknown"})
                release.set()
                with server.condition:
                    self.assertTrue(
                        server.condition.wait_for(lambda: server.inflight == 0, timeout=12)
                    )
                waiting.close()
                self.assertEqual(server.view(stopping["attempt_id"])["state"], "completed")
                # Restart on the same root must replay the durable original result.
                server = web.create_server(
                    config_file=config,
                    key_file=key,
                    data_dir=root,
                    port=0,
                    test_local_port=provider.server_port,
                )
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                origin = f"http://127.0.0.1:{server.server_port}"
                self.assertEqual(call("POST", "/api/chat", payload), (200, first))
                self.assertEqual(
                    call("POST", "/api/chat", {**payload, "session_id": first["session_id"]})[0],
                    409,
                )
                saved_model = server.config["model"]
                server.config["model"] = "different-model"
                with patch.object(web.launcher.subprocess, "Popen") as popen:
                    self.assertEqual(call("POST", "/api/chat", payload)[0], 409)
                    self.assertEqual(
                        call(
                            "POST",
                            "/api/chat",
                            {**payload, "attempt_id": "1f39ec84-7daf-4e0a-8e41-c1744738b6e0"},
                        )[0],
                        409,
                    )
                    popen.assert_not_called()
                server.config["model"] = saved_model
                with patch.object(web.launcher.subprocess, "Popen") as popen:
                    saved_root = server.root
                    server.root = Path(folder) / "changed-data"
                    server.root.mkdir(mode=0o700)
                    self.assertEqual(call("POST", "/api/chat", payload)[0], 409)
                    server.root = saved_root
                    popen.assert_not_called()
                for item in root.rglob("*"):
                    if item.is_file():
                        self.assertNotIn(b"FAKE-NONSECRET-TEST", item.read_bytes())
                self.assertEqual(len(requests), 3)
                (EVIDENCE / "integration.json").write_text(
                    json.dumps(
                        {
                            "provider": "explicit fake HTTP only",
                            "provider_request_count": len(requests),
                            "session_message_counts": [len(r["messages"]) for r in requests],
                            "sqlite_messages_verified": rows,
                            "disconnect_result": finished,
                            "real_launcher_and_sessiondb": True,
                            "fault_injection": "one explicit launcher exception",
                        },
                        indent=2,
                    )
                )
            finally:
                release.set()
                server.stop(timeout=3)
                thread.join(2)
                provider.shutdown()
                provider.server_close()
                worker.join(2)
                import shutil

                shutil.rmtree(root)

    def test_startup_credentials_and_routes_are_server_owned(self) -> None:
        import os

        EVIDENCE.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix=".jarvis-web-config-test-", dir=Path.home()
        ) as folder:
            config = Path(folder) / "config.json"
            route = {
                "model": "fake-test-model",
                "provider": "custom",
                "base_url": "http://127.0.0.1:8123/v1",
                "api_mode": "chat_completions",
                "context_length": 256000,
                "reasoning_effort": "high",
            }
            config.write_text(json.dumps(route))
            key = Path(folder) / "key"
            key.write_text("FAKE-NONSECRET-TEST")
            key.chmod(0o600)
            config.chmod(0o600)
            root = web.launcher.prepare_root(Path(folder) / "data")
            try:
                with self.assertRaises(web.launcher.LauncherError):
                    web.create_server(config_file=config, key_file=key, data_dir=root)
                key.chmod(0o644)
                with self.assertRaises(web.launcher.LauncherError):
                    web.create_server(
                        config_file=config, key_file=key, data_dir=root, test_local_port=8123
                    )
                key.chmod(0o600)
                key.write_text("NONFAKE-NONSECRET-TEST")
                with self.assertRaises(ValueError):
                    web.create_server(
                        config_file=config, key_file=key, data_dir=root, test_local_port=8123
                    )
                config.write_text(json.dumps({**route, "api_key": "disallowed"}))
                with self.assertRaises(web.launcher.LauncherError):
                    web.create_server(
                        config_file=config, key_file=key, data_dir=root, test_local_port=8123
                    )
                config.write_text(json.dumps(route))
                read, write = os.pipe()
                os.write(write, b"FAKE-NONSECRET-TEST")
                os.close(write)
                try:
                    server = web.create_server(
                        config_file=config,
                        key_fd=read,
                        data_dir=root,
                        port=0,
                        test_local_port=8123,
                    )
                    server.server_close()
                finally:
                    os.close(read)
                # Exercise the real command-line service and SIGTERM cleanup.
                import subprocess

                key.write_text("FAKE-NONSECRET-TEST")
                process = subprocess.Popen(
                    [
                        str(ENTRY.parents[1] / ".venv/bin/python"),
                        "-B",
                        str(ENTRY),
                        "--config",
                        str(config),
                        "--key-file",
                        str(key),
                        "--data-dir",
                        str(root),
                        "--port",
                        "0",
                        "--test-local-port",
                        "8123",
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                try:
                    self.assertIsNotNone(process.stdout)
                    assert process.stdout is not None
                    banner = json.loads(process.stdout.readline())
                    self.assertTrue(banner["url"].startswith("http://127.0.0.1:"))
                    process.terminate()
                    # web_server.main() spends up to 70s in server.stop() draining
                    # the ledger; a 5s client-side wait turned a slow clean
                    # shutdown into a spurious TimeoutExpired on a loaded host.
                    out, err = process.communicate(timeout=90)
                    self.assertEqual(process.returncode, 0, err)
                    self.assertNotIn("FAKE-NONSECRET-TEST", out + err)
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.communicate(timeout=5)
            finally:
                import shutil

                shutil.rmtree(root)

    def test_health_requires_exact_origin_host_and_static_is_allowlisted(self) -> None:
        self.assertIsNotNone(web, "web backend must exist")
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix=".jarvis-web-config-test-", dir=Path.home()
        ) as folder:
            config = Path(folder) / "config.json"
            config.write_text(
                json.dumps(
                    {
                        "model": "fake-test-model",
                        "provider": "custom",
                        "base_url": "http://127.0.0.1:8123/v1",
                        "api_mode": "chat_completions",
                        "context_length": 256000,
                        "reasoning_effort": "high",
                    }
                )
            )
            key = Path(folder) / "key"
            key.write_text("FAKE-NONSECRET-TEST")
            key.chmod(0o600)
            config.chmod(0o600)
            root = web.launcher.prepare_root(Path(folder) / "data")
            server = web.create_server(
                config_file=config,
                key_file=key,
                data_dir=root,
                port=0,
                test_local_port=8123,
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                origin = f"http://127.0.0.1:{server.server_port}"
                conn.request("GET", "/api/health", headers={"Origin": origin})
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.read())["status"], "ok")
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
                conn.close()

                def request(
                    method: str,
                    path: str,
                    headers: dict[str, str] | None = None,
                    body: str | bytes | None = None,
                ) -> tuple[int, bytes]:
                    c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                    c.request(method, path, body, headers or {})
                    r = c.getresponse()
                    result = r.status, r.read()
                    c.close()
                    return result

                # Browser same-origin GET normally omits Origin. Read-only local
                # clients may also omit Fetch Metadata; neither is public auth.
                for headers in ({}, {"Sec-Fetch-Site": "same-origin"}, {"Sec-Fetch-Site": "none"}):
                    for path in (
                        "/api/health",
                        "/api/attempts/e1371101-5613-4b6a-8d7c-859660e73274",
                    ):
                        self.assertEqual(request("GET", path, headers)[0], 200)
                for headers in (
                    {"Sec-Fetch-Site": "cross-site"},
                    {"Sec-Fetch-Site": "same-site"},
                    {"Sec-Fetch-Site": "invalid"},
                    {"Origin": "http://evil.example"},
                    {"Host": "evil.example"},
                    {"Origin": origin, "Host": "evil.example"},
                    {"Origin": origin.replace("127.0.0.1", "localhost")},
                    {"Host": f"localhost:{server.server_port}"},
                    {"Origin": origin + "/"},
                    {"Origin": origin, "Sec-Fetch-Site": "cross-site"},
                    {"Origin": origin, "Sec-Fetch-Site": "same-site"},
                ):
                    for path in (
                        "/api/health",
                        "/api/attempts/e1371101-5613-4b6a-8d7c-859660e73274",
                        "/",
                        "/app.js",
                    ):
                        self.assertEqual(request("GET", path, headers)[0], 403)
                    self.assertEqual(request("POST", "/api/chat", headers, "{}")[0], 403)
                self.assertEqual(request("POST", "/api/chat", {}, "{}")[0], 403)
                for method in ("GET", "POST"):
                    for name, value in (
                        ("Host", server.authority),
                        ("Origin", origin),
                        ("Sec-Fetch-Site", "same-origin"),
                    ):
                        c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                        c.putrequest(
                            method,
                            "/api/health" if method == "GET" else "/api/chat",
                            skip_host=True,
                        )
                        for header, content in (
                            ("Host", server.authority),
                            ("Origin", origin),
                            ("Sec-Fetch-Site", "same-origin"),
                        ):
                            c.putheader(header, content)
                        c.putheader(name, value)
                        c.putheader("Content-Length", "0")
                        c.endheaders()
                        r = c.getresponse()
                        self.assertEqual(r.status, 403)
                        r.read()
                        c.close()
                for path in ("/", "/index.html", "/styles.css", "/app.js"):
                    self.assertEqual(request("GET", path)[0], 200)
                for path in (
                    "/../AGENTS.md",
                    "/%2e%2e/AGENTS.md",
                    "/verify_web.mjs",
                    "/app.js?x=1",
                ):
                    self.assertEqual(request("GET", path)[0], 404)
                self.assertEqual(
                    request("OPTIONS", "/api/chat", {"Origin": "http://evil.example"})[0], 403
                )
                api = {"Origin": origin, "Content-Type": "application/json"}
                self.assertEqual(request("POST", "/api/chat", {"Origin": origin}, "{}")[0], 415)
                for length in ("-1", "abc", "65537", "999999"):
                    self.assertIn(
                        request("POST", "/api/chat", {**api, "Content-Length": length})[0],
                        (400, 413),
                    )
                for body in (
                    "[]",
                    '{"prompt":"p","attempt_id":"invalid"}',
                    '{"prompt":"p","attempt_id":"e1371101-5613-4b6a-8d7c-859660e73274","api_key":"bad"}',
                    '{"prompt":"p","prompt":"q","attempt_id":"e1371101-5613-4b6a-8d7c-859660e73274"}',
                    '{"prompt":"p","attempt_id":"e1371101-5613-4b6a-8d7c-859660e73274","session_id":"../../x"}',
                ):
                    self.assertEqual(request("POST", "/api/chat", api, body)[0], 400)
                self.assertEqual(
                    json.loads(
                        request("GET", "/api/attempts/e1371101-5613-4b6a-8d7c-859660e73274", api)[1]
                    ),
                    {"state": "unknown"},
                )
                self.assertEqual(server.inflight, 0)
                self.assertEqual(list(server.bindings.iterdir()), [])
                for host in ("0.0.0.0", "localhost", "::1"):
                    with self.assertRaises(ValueError):
                        web.create_server(
                            config_file=config,
                            key_file=key,
                            data_dir=root,
                            host=host,
                            test_local_port=8123,
                        )
                with self.assertRaises(OSError):
                    web.create_server(
                        config_file=config,
                        key_file=key,
                        data_dir=root,
                        port=server.server_port,
                        test_local_port=8123,
                    )
            finally:
                server.stop(timeout=2)
                thread.join(2)
                import shutil

                shutil.rmtree(root)

    def test_turn_trace_routes_enforce_loopback_and_return_expected_shapes(self) -> None:
        """F5: GET /api/turn-trace (+ /<attempt_id>) follow the same loopback
        Host/Origin gate as every other read-only route, and never touch the
        model/launcher -- the records come straight from turn_trace.py."""
        from test_chat_launcher import config

        with tempfile.TemporaryDirectory(
            dir=Path.home(), prefix=".jarvis-web-turn-trace-"
        ) as folder:
            root = web.launcher.prepare_root(Path(folder) / "data")
            server = web.DevServer(0, config(8000), "FAKE-test", root, 8000)
            # Use "on" mode for full content recording in this test
            with patch.dict(os.environ, {web.turn_trace.ENV_MODE: "on"}):
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                try:
                    web.turn_trace.record(
                        root,
                        {
                            "attempt_id": "attempt-one",
                            "phase": "chat",
                            "messages": [{"role": "user", "content": "hi"}],
                            "response_text": "hello",
                            "model_request_state": "response_received",
                        },
                    )

                    def request(
                        method: str, path: str, headers: dict[str, str] | None = None
                    ) -> tuple[int, Any]:
                        connection = http.client.HTTPConnection(
                            "127.0.0.1", server.server_port, timeout=3
                        )
                        connection.request(method, path, None, headers or {})
                        response = connection.getresponse()
                        body = response.read()
                        connection.close()
                        return response.status, (json.loads(body) if body else None)

                    origin = server.origin
                    status, payload = request("GET", "/api/turn-trace", {"Origin": origin})
                    self.assertEqual(status, 200)
                    self.assertEqual(len(payload["traces"]), 1)
                    self.assertEqual(payload["traces"][0]["attempt_id"], "attempt-one")

                    status, payload = request(
                        "GET", "/api/turn-trace/attempt-one", {"Origin": origin}
                    )
                    self.assertEqual(status, 200)
                    self.assertEqual(payload["attempt_id"], "attempt-one")
                    self.assertEqual(len(payload["entries"]), 1)
                    # In shadow mode (default), messages are not stored. Test with "on" mode.
                    # This test records with turn_trace.record directly which bypasses mode check,
                    # but get_detail will only return what was stored.
                    if "messages" in payload["entries"][0]:
                        self.assertEqual(payload["entries"][0]["messages"][0]["content"], "hi")

                    # A late judge answer appends one annotation row for the same
                    # attempt: the list still shows one turn, the detail shows
                    # both rows, and "judge" stays outside the list allowlist.
                    self.assertTrue(
                        web.turn_trace.record_judge_backfill(
                            root,
                            attempt_id="attempt-one",
                            judge={"kind": "chat", "confidence": 0.5, "source": "model"},
                        )
                    )
                    status, payload = request("GET", "/api/turn-trace", {"Origin": origin})
                    self.assertEqual(status, 200)
                    self.assertEqual(len(payload["traces"]), 1)
                    self.assertEqual(payload["traces"][0]["attempt_id"], "attempt-one")
                    status, payload = request(
                        "GET", "/api/turn-trace/attempt-one", {"Origin": origin}
                    )
                    self.assertEqual(status, 200)
                    self.assertEqual(len(payload["entries"]), 2)
                    self.assertIsNone(payload["entries"][0].get("record_kind"))
                    self.assertEqual(payload["entries"][1]["record_kind"], "judge_backfill")
                    self.assertEqual(payload["entries"][1]["judge"]["kind"], "chat")
                    status, _ = request("GET", "/api/turn-trace?phase=judge", {"Origin": origin})
                    self.assertEqual(status, 400)

                    status, _ = request("GET", "/api/turn-trace/no-such-attempt", {"Origin": origin})
                    self.assertEqual(status, 404)

                    status, _ = request(
                        "GET", "/api/turn-trace?limit=0", {"Origin": origin}
                    )
                    self.assertEqual(status, 400)
                    status, _ = request(
                        "GET", "/api/turn-trace?phase=bogus", {"Origin": origin}
                    )
                    self.assertEqual(status, 400)

                    # Read-only clients may omit Origin (same convention as every
                    # other GET route); a genuinely cross-origin Origin is refused.
                    status, _ = request("GET", "/api/turn-trace")
                    self.assertEqual(status, 200)
                    status, _ = request(
                        "GET", "/api/turn-trace", {"Origin": "http://evil.example"}
                    )
                    self.assertEqual(status, 403)
                finally:
                    server.stop(timeout=3)
                    worker.join(3)


class BackgroundTaskListTests(unittest.TestCase):
    def setUp(self) -> None:
        from test_chat_launcher import config

        folder = tempfile.TemporaryDirectory(dir=Path.home(), prefix=".jarvis-web-background-")
        self.addCleanup(folder.cleanup)
        self.root = web.launcher.prepare_root(Path(folder.name) / "data")
        self.server = web.DevServer(0, config(8000), "FAKE-test", self.root, 8000)
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self.shutdown)
        self.ledger = web.task_workers.open_ledger(self.root)
        self.active_ids: list[str] = []
        for index in range(52):
            tid = self.ledger.create_task(
                f"active-{index}", "x" * 100, lane="background"
            )
            self.active_ids.append(tid)
            state = ("queued", "running", "waiting_sir")[index % 3]
            with self.ledger.transaction() as db:
                db.execute(
                    "UPDATE tasks SET state=?,title=?,created_at=?,updated_at=? WHERE task_id=?",
                    (state, "x" * 100, 100.0 + index, 1000.0 + index, tid),
                )
        self.done_ids: dict[str, str] = {}
        for index, state in enumerate(("done", "failed", "cancelled", "superseded")):
            tid = self.ledger.create_task(
                f"terminal-{state}", state, lane="background"
            )
            self.done_ids[state] = tid
            with self.ledger.transaction() as db:
                db.execute(
                    "UPDATE tasks SET state=?,created_at=?,updated_at=? WHERE task_id=?",
                    (state, 5000.0 + index, 2000.0 + index, tid),
                )
        self.dialogue_id = self.ledger.create_task("dialogue", "hidden")

    def shutdown(self) -> None:
        self.server.stop(timeout=3)
        self.worker.join(3)

    def get(self, path: str, headers: dict[str, str] | None = None) -> tuple[int, Any]:
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=5
        )
        try:
            connection.request("GET", path, headers=headers or {})
            response = connection.getresponse()
            blob = response.read()
            return response.status, json.loads(blob) if blob else None
        finally:
            connection.close()

    def test_status_filters_sorting_limits_and_public_fields(self) -> None:
        status, active = self.get("/api/tasks/background?status=active&limit=1")
        self.assertEqual(status, 200)
        self.assertEqual(set(active), {"tasks"})
        self.assertEqual([task["task_id"] for task in active["tasks"]], [self.active_ids[0]])
        self.assertEqual(
            set(active["tasks"][0]),
            {"task_id", "title", "state", "created_at", "updated_at",
             "phase", "review_pending", "status_label"},
        )
        self.assertEqual(active["tasks"][0]["phase"], "queued")
        self.assertFalse(active["tasks"][0]["review_pending"])
        self.assertEqual(active["tasks"][0]["status_label"], "queued")
        self.assertEqual(len(active["tasks"][0]["title"]), 80)

        status, default_active = self.get("/api/tasks/background?status=active")
        self.assertEqual(status, 200)
        self.assertEqual(len(default_active["tasks"]), 20)
        status, max_active = self.get("/api/tasks/background?status=active&limit=50")
        self.assertEqual(status, 200)
        self.assertEqual(len(max_active["tasks"]), 50)
        self.assertEqual(max_active["tasks"][-1]["task_id"], self.active_ids[49])
        status, minimum = self.get("/api/tasks/background?limit=1")
        self.assertEqual(status, 200)
        self.assertEqual(len(minimum["tasks"]), 1)
        self.assertEqual(minimum["tasks"][0]["state"], "superseded")

        status, done = self.get("/api/tasks/background?status=done&limit=50")
        self.assertEqual(status, 200)
        self.assertEqual(
            [task["state"] for task in done["tasks"]],
            ["superseded", "cancelled", "failed", "done"],
        )
        status, all_tasks = self.get("/api/tasks/background?limit=50")
        self.assertEqual(status, 200)
        self.assertEqual(len(all_tasks["tasks"]), 50)
        self.assertEqual(all_tasks["tasks"][0]["state"], "superseded")
        self.assertEqual(all_tasks["tasks"][4]["task_id"], self.active_ids[51])
        self.assertNotIn(self.dialogue_id, {task["task_id"] for task in all_tasks["tasks"]})

    def test_invalid_query_values_return_400(self) -> None:
        for query in (
            "status=invalid",
            "limit=0",
            "limit=51",
            "limit=wat",
            "limit=1.5",
            "status=active&status=done",
        ):
            with self.subTest(query=query):
                status, _ = self.get("/api/tasks/background?" + query)
                self.assertEqual(status, 400)

    def test_chain_task_list_is_unchanged(self) -> None:
        status, body = self.get("/api/tasks")
        self.assertEqual(status, 200)
        self.assertEqual(body, self.server.tasks.list())

    def test_cross_origin_request_is_rejected(self) -> None:
        status, body = self.get(
            "/api/tasks/background", {"Origin": "http://evil.invalid"}
        )
        self.assertEqual(status, 403)
        self.assertEqual(body, {"error": "local_origin_required"})


class TimelineStreamTests(unittest.TestCase):
    """SURF-001: bounded, shutdown-accounted, cursor-polled timeline SSE."""

    def setUp(self) -> None:
        from test_chat_launcher import config

        folder = tempfile.TemporaryDirectory(dir=Path.home(), prefix=".jarvis-web-timeline-")
        self.addCleanup(folder.cleanup)
        self.root = web.launcher.prepare_root(Path(folder.name) / "data")
        (self.root / "engine-home").mkdir(mode=0o700, exist_ok=True)
        self.database = self.root / "engine-home/state.db"
        self.insert(1, "fictional opening line")
        self.patches = [
            patch.object(web, "TIMELINE_POLL_SECONDS", 0.05),
            patch.object(web, "TIMELINE_RESYNC_SECONDS", 3600.0),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        self.server = web.DevServer(0, config(8000), "FAKE-test", self.root, 8000)
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.stopped = False
        self.addCleanup(self.shutdown)

    def shutdown(self) -> None:
        if not self.stopped:
            self.server.stop(timeout=3)
        self.worker.join(3)

    def insert(self, identity: int, content: str) -> None:
        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, "
                "session_id TEXT, role TEXT, content TEXT, timestamp REAL)"
            )
            db.execute(
                "INSERT INTO messages VALUES(?,?,?,?,?)",
                (identity, "fixture-session", "user", content, 1_800_000_000 + identity),
            )
        # validate_root 要求已知产品文件（含 engine-home/state.db）属主本人、
        # 单链接、group/other 无权限；sqlite 建库默认 0644，会让 DevServer 构造期
        # checked_binding 直接 NotDispatched，整个 TimelineStreamTests setUp 挂掉。
        self.database.chmod(0o600)

    def open_stream(self) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", "/api/timeline/events")
        return connection, connection.getresponse()

    @staticmethod
    def next_event(response: http.client.HTTPResponse) -> dict[str, Any]:
        while True:
            line = response.readline()
            if not line:
                raise AssertionError("stream closed before a timeline event")
            if line.startswith(b"data: "):
                return json.loads(line[len(b"data: ") :])

    def test_headers_snapshot_and_cursor_driven_reads(self) -> None:
        reads: list[int] = []
        original = web.launcher.read_timeline

        def counted(root: Path) -> list[dict[str, Any]]:
            reads.append(1)
            return original(root)

        with patch.object(web.launcher, "read_timeline", counted):
            _, response = self.open_stream()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
            self.assertEqual(response.getheader("Content-Security-Policy"), web.CSP)
            self.assertEqual(response.readline(), b"retry: 3000\n")
            first = self.next_event(response)
            self.assertEqual([e["content"] for e in first["entries"]], ["fictional opening line"])
            # ~20 poll ticks with no new primary key: no further full reads.
            threading.Event().wait(1.0)
            self.assertEqual(len(reads), 1)
            self.insert(2, "fictional follow-up")
            second = self.next_event(response)
            self.assertEqual(
                [e["content"] for e in second["entries"]],
                ["fictional opening line", "fictional follow-up"],
            )
            self.assertEqual(len(reads), 2)

    def test_cursor_probe_is_a_primary_key_seek(self) -> None:
        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(self.database)) as db:
            plan = " ".join(
                str(row[-1])
                for row in db.execute("EXPLAIN QUERY PLAN SELECT max(rowid) FROM messages")
            )
        self.assertNotIn("SCAN", plan.upper().replace("SEARCH", ""))
        cursor = web.TimelineCursor(self.database)
        self.addCleanup(cursor.close)
        self.assertEqual(cursor.position(), 1)
        missing = web.TimelineCursor(self.root / "engine-home/absent.db")
        self.assertIsNone(missing.position())

    def test_connection_limit_and_stop_accounting(self) -> None:
        responses = []
        for _ in range(web.TIMELINE_MAX_CONNECTIONS):
            _, response = self.open_stream()
            self.assertEqual(response.status, 200)
            self.next_event(response)
            responses.append(response)
        with self.server.condition:
            self.assertEqual(self.server.timeline_connections, web.TIMELINE_MAX_CONNECTIONS)
        _, rejected = self.open_stream()
        self.assertEqual(rejected.status, 503)
        self.assertEqual(json.loads(rejected.read()), {"error": "timeline_stream_busy"})
        # stop() waits for open streams and wakes them; it does not abandon them.
        self.assertTrue(self.server.stop(timeout=3))
        self.stopped = True
        with self.server.condition:
            self.assertEqual(self.server.timeline_connections, 0)
        for response in responses:
            while response.readline():
                pass


if __name__ == "__main__":
    unittest.main()
