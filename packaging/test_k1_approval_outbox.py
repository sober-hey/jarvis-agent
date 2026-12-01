"""K1 关口测试（r4：JARVIS 自审）。

两类用例分开写清楚：

* ``SelfReview*``：**r4 产品路径**——规则分级 + 独立模型复核。复核走本机假 HTTP
  服务（``http.server``），不打真实网络、不读 /etc/jarvis。
* ``Legacy*``：**历史能力**——邮件批复状态机。r4 起产品路径不再发审批邮件，
  这些用例直接调 ``gate.escalate_to_email(...)`` 验证保留代码仍然正确
  （含 r3 的“引用原文不能把判定方向带歪”）。

全部用例走真 sqlite + 真落盘，不 mock 数据库。
"""

from __future__ import annotations

import base64
import json
import os
import pytest
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# packaging/jarvis.py（产品 CLI）会遮蔽 src 里的 jarvis 包，源码树必须排最前。
SRC = str(Path(__file__).resolve().parent.parent / "src")
if sys.path[:1] != [SRC]:
    sys.path.insert(0, SRC)
    sys.modules.pop("jarvis", None)

from jarvis import k1_self_review  # noqa: E402 - 先改 sys.path，见上
import sys as _sys
import pathlib as _pathlib
_src = str(_pathlib.Path(__file__).resolve().parents[1] / "src")
while _src in _sys.path:
    _sys.path.remove(_src)
_sys.path.insert(0, _src)
_j = _sys.modules.get("jarvis")
if _j is not None and not hasattr(_j, "__path__"):
    del _sys.modules["jarvis"]

from jarvis.k0.tasks import TaskRejected, TaskRunner  # noqa: E402 - 先改 sys.path，见上
from jarvis.k1_approval_outbox import (  # noqa: E402 - 先改 sys.path，见上
    DECISION_APPROVE,
    STATUS_APPROVED,
    STATUS_PENDING,
    ApprovalStore,
    approval_body,
    assess,
    gate_from_env,
    inbound_decision,
    k1_mode,
    reconcile_outbox,
)
from model_registry import ModelRegistry  # noqa: E402 - 临时模型登记表


@pytest.fixture(autouse=True)
def _isolated_vendor_manifest(monkeypatch):
    monkeypatch.setattr(k1_self_review, "MODEL_VENDORS_PATH", Path(__file__).resolve().parents[1] / "deploy" / "model_vendors.json")
    monkeypatch.setattr(k1_self_review, "MODEL_VENDORS_TRUST_ROOT", Path(__file__).resolve().parents[1])
    monkeypatch.setattr(k1_self_review, "MODEL_VENDORS_OWNER_UID", os.getuid())


HIGH_RISK_TASK = ("system.maintain", {"command": "restart-unit", "unit": "nginx"})
AUTO_WRITE_TASK = ("workspace.write", {"path": "notes/a.txt", "content": "x"})


def high_payload(job_id: str) -> dict:
    kind, params = HIGH_RISK_TASK
    return {"job_id": job_id, "kind": kind, "params": dict(params)}


def auto_payload(job_id: str) -> dict:
    kind, params = AUTO_WRITE_TASK
    return {"job_id": job_id, "kind": kind, "params": dict(params)}


# ---------------------------------------------------------------------------
# 假复核服务（本机回环，不联外网）
# ---------------------------------------------------------------------------


class FakeReviewServer:
    """最小 OpenAI 兼容 /chat/completions 假服务。

    ``replies`` 是逐次回包脚本；每个元素描述一次调用：
    ``{"status": 200, "content": '{"decision": "approve", "reason": "ok"}'}``
    或 ``{"status": 500}``。请求数、请求体（含 model 名）全部记录，供断言。
    """

    def __init__(self, replies: list[dict] | None = None, *, delay: float = 0.0) -> None:
        self.replies = list(replies or [])
        self.delay = delay
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args) -> None:  # 静默
                return

            def do_POST(self) -> None:  # noqa: N802 - http.server 约定
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    parsed = {"_raw": raw}
                outer.requests.append(
                    {
                        "path": self.path,
                        "auth": self.headers.get("Authorization", ""),
                        "body": parsed,
                    }
                )
                if outer.delay:
                    time.sleep(outer.delay)
                script = outer.replies[len(outer.requests) - 1] if len(outer.replies) >= len(outer.requests) else {"status": 200}
                status = int(script.get("status", 200))
                if status >= 400:
                    self._send(status, b'{"error":"boom"}')
                    return
                content = script.get(
                    "content", '{"decision": "approve", "reason": "假复核：低风险可执行"}'
                )
                payload = {
                    "id": "chatcmpl-fake",
                    "object": "chat.completion",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
                }
                self._send(200, json.dumps(payload).encode("utf-8"))

            def _send(self, status: int, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except BrokenPipeError:  # 客户端超时先断开
                    pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1"

    def __enter__(self) -> FakeReviewServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def models(self) -> list[str]:
        return [str((item.get("body") or {}).get("model")) for item in self.requests]


def _token_from_outbox(data_root: Path) -> str:
    files = sorted((data_root / "outbox").glob("*.eml"))
    assert files, "outbox 里没有审批邮件"
    raw = files[-1].read_text(encoding="utf-8", errors="replace")
    body = raw.split("\n\n", 1)[-1]
    text = base64.b64decode(body).decode("utf-8")
    match = re.search(r"token[:：]\s*([A-Za-z0-9_\-]{8,})", text)
    assert match, text
    return match.group(1)


def _eml_text(path: Path) -> str:
    raw = path.read_text(encoding="utf-8", errors="replace")
    head, _, body = raw.partition("\n\n")
    del head
    return base64.b64decode(body).decode("utf-8")


def _gate(tmp: str, **extra: str):
    """测试闸门使用临时登记表和临时密钥；假 HTTP URL 仅用于 FakeReviewServer。"""
    root = Path(tmp)
    key_path = root / "review-test.key"
    key_path.write_text(extra.get("JARVIS_K1_REVIEW_API_KEY", "fixture-review-key"), encoding="utf-8")
    key_path.chmod(0o600)
    registry = ModelRegistry(root)
    for index, model_id in enumerate(("qwen3.8-max", "deepseek-v4-pro", "gpt-thinking-fixture")):
        registry.upsert(
            model_id, provider="test", name=model_id, task_types=["review"],
            quality_score=0.9 - index * 0.1, has_key=1, key_path=str(key_path),
        )
    env = {
        "JARVIS_K1_MODE": "on", "JARVIS_DATA_ROOT": tmp,
        "JARVIS_THINKING_MODEL": "gpt-thinking-fixture", **extra,
    }
    env.setdefault("JARVIS_K1_REVIEW_MODELS", "qwen3.8-max,deepseek-v4-pro")
    # Tests may route to an in-process HTTP server; never read a host credential.
    from unittest.mock import patch
    import model_roster

    with patch.object(
        k1_self_review, "MODEL_VENDORS_TRUST_ROOT", Path(__file__).resolve().parents[1]
    ), patch.object(
        k1_self_review, "MODEL_VENDORS_OWNER_UID", os.getuid()
    ), patch.object(
        model_roster, "read_key_file",
        side_effect=lambda path, _url: Path(path).read_text(encoding="utf-8"),
    ), patch.object(
        model_roster, "model_route",
        side_effect=lambda _root, model_id: ({
            "base_url": extra["JARVIS_K1_REVIEW_BASE_URL"],
            "model": model_id,
            "api_mode": "chat_completions",
        } if extra.get("JARVIS_K1_REVIEW_BASE_URL") else None),
    ):
        gate = gate_from_env(env)
    assert gate is not None
    return env, gate


def _email_gate(tmp: str, **extra: str):
    """历史邮件通道闸门：需要 sir_address 才能发审批邮件。"""
    return _gate(tmp, JARVIS_SIR_EMAIL="sir@example.com", **extra)


def _jobs_in_journal(tmp: str) -> int:
    db = next((Path(tmp) / "k0" / "journal").glob("*.sqlite3"))
    with sqlite3.connect(db) as conn:
        return conn.execute("SELECT COUNT(*) FROM k0_jobs").fetchone()[0]


class FakeReviewTiersTest(unittest.TestCase):
    """三档判定：auto / self_review / deny（产品路径）。"""

    def test_auto_tier_executes_without_calling_reviewer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer(
            [{"content": '{"decision": "reject", "reason": "不该被调用"}'}]
        ) as server:
            _env, gate = _gate(tmp, JARVIS_K1_REVIEW_BASE_URL=server.base_url)
            runner = TaskRunner(Path(tmp) / "k0", approval_gate=gate, budget_guard=gate.budget)
            view = runner.submit(auto_payload("k0t-auto-1"))
            self.assertEqual(view["state"], "PENDING")
            self.assertEqual(view["job_id"], "k0t-auto-1")
            self.assertEqual(server.requests, [], "auto 档不许调模型")
            rows = gate.store.self_reviews()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["tier"], "auto")
            self.assertEqual(rows[0]["decision"], "execute")
            self.assertFalse(rows[0]["irreversible"])

    def test_auto_tier_whitelisted_maintenance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _env, gate = _gate(tmp)
            dec = gate.consider(
                task_kind="system.maintain",
                params={"command": "disk-report"},
                network=False,
                payload={"job_id": "k0t-auto-2"},
                actor="t",
            )
            self.assertIsNone(dec, "白名单体检类维护是 auto，应放行")
            row = gate.store.self_reviews(job_id="k0t-auto-2")[0]
            self.assertEqual(row["tier"], "auto")
            self.assertEqual(row["rule"], "whitelisted_maintenance")

    def test_self_review_approve_executes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer() as server:
            _env, gate = _gate(tmp, JARVIS_K1_REVIEW_BASE_URL=server.base_url)
            runner = TaskRunner(Path(tmp) / "k0", approval_gate=gate, budget_guard=gate.budget)
            view = runner.submit(high_payload("k0t-sr-ok-1"))
            self.assertEqual(view["state"], "PENDING")
            self.assertEqual(server.models(), ["qwen3.8-max"])
            row = gate.store.self_reviews(job_id="k0t-sr-ok-1")[0]
            self.assertEqual(row["tier"], "self_review")
            self.assertEqual(row["review_decision"], "approve")
            self.assertEqual(row["decision"], "execute")
            # 不可撤回动作：执行前先落 planned
            self.assertTrue(row["irreversible"])
            self.assertEqual(row["outcome"], "planned")

    def test_self_review_reject_does_not_execute(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer(
            [{"content": '{"decision": "reject", "reason": "重启 nginx 会打断线上请求"}'}]
        ) as server:
            _env, gate = _gate(tmp, JARVIS_K1_REVIEW_BASE_URL=server.base_url)
            runner = TaskRunner(Path(tmp) / "k0", approval_gate=gate, budget_guard=gate.budget)
            view = runner.submit(high_payload("k0t-sr-rej-1"))
            self.assertEqual(view["state"], "self_review_rejected")
            self.assertTrue(view["blocked"])
            self.assertIsNone(view["job_id"])
            self.assertEqual(_jobs_in_journal(tmp), 0, "拒绝的动作不能进执行队列")
            row = gate.store.self_reviews(job_id="k0t-sr-rej-1")[0]
            self.assertEqual(row["review_decision"], "reject")
            self.assertEqual(row["decision"], "block")

    def test_self_review_explicit_defer_does_not_execute(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer(
            [{"content": '{"decision": "defer", "reason": "最近同类任务连续失败，先别动"}'}]
        ) as server:
            _env, gate = _gate(tmp, JARVIS_K1_REVIEW_BASE_URL=server.base_url)
            runner = TaskRunner(Path(tmp) / "k0", approval_gate=gate, budget_guard=gate.budget)
            view = runner.submit(high_payload("k0t-sr-def-1"))
            self.assertEqual(view["state"], "deferred")
            self.assertEqual(_jobs_in_journal(tmp), 0)

    def test_deny_tier_never_calls_reviewer(self) -> None:
        """规则 deny：restart-unit 不在白名单。复核即使会 approve 也不许调用。"""
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer(
            [{"content": '{"decision": "approve", "reason": "复核说可以"}'}]
        ) as server:
            _env, gate = _gate(
                tmp,
                JARVIS_K1_REVIEW_BASE_URL=server.base_url,
                JARVIS_K1_RESTART_UNITS="jarvis-daemon",
            )
            runner = TaskRunner(Path(tmp) / "k0", approval_gate=gate, budget_guard=gate.budget)
            view = runner.submit(high_payload("k0t-deny-1"))
            self.assertEqual(view["state"], "denied")
            self.assertEqual(view["tier"], "deny")
            self.assertEqual(server.requests, [], "规则 say no 时不许问模型（规则优先）")
            self.assertEqual(_jobs_in_journal(tmp), 0)
            row = gate.store.self_reviews(job_id="k0t-deny-1")[0]
            self.assertEqual(row["rule"], "restart_unit_not_whitelisted")
            self.assertIsNone(row["review_decision"])

    def test_deny_tier_write_system_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer() as server:
            _env, gate = _gate(tmp, JARVIS_K1_REVIEW_BASE_URL=server.base_url)
            dec = gate.consider(
                task_kind="workspace.write",
                params={"path": "/etc/passwd", "content": "x"},
                network=False,
                payload={"job_id": "k0t-deny-2"},
                actor="t",
            )
            self.assertIsNotNone(dec)
            assert dec is not None
            self.assertEqual(dec.state, "denied")
            self.assertEqual(dec.tier, "deny")
            self.assertEqual(server.requests, [], "规则说写系统目录直接拒，不问模型")

    def test_unknown_maintain_command_denied(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _env, gate = _gate(tmp)
            dec = gate.consider(
                task_kind="system.maintain",
                params={"command": "rm-rf-everything"},
                network=False,
                payload={"job_id": "k0t-deny-3"},
                actor="t",
            )
            self.assertIsNotNone(dec)
            assert dec is not None
            self.assertEqual(dec.tier, "deny")
            self.assertEqual(dec.rule, "unknown_maintain_command")

    def test_write_outside_root_is_self_review_not_auto(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer(
            [{"content": '{"decision": "defer", "reason": "外部路径先不动"}'}]
        ) as server:
            _env, gate = _gate(tmp, JARVIS_K1_REVIEW_BASE_URL=server.base_url)
            dec = gate.consider(
                task_kind="workspace.write",
                params={"path": "/srv/x/a.txt", "content": "x"},
                network=False,
                payload={"job_id": "k0t-out-1"},
                actor="t",
            )
            self.assertIsNotNone(dec)
            assert dec is not None
            self.assertEqual(dec.state, "deferred")
            self.assertEqual(len(server.requests), 1)
            row = gate.store.self_reviews(job_id="k0t-out-1")[0]
            self.assertEqual(row["tier"], "self_review")
            self.assertEqual(row["rule"], "write_outside_authorized_root")


class FailClosedReviewTest(unittest.TestCase):
    """复核超时 / 非法 JSON / 调用异常 → 一律 defer，绝不当作 approve。"""

    def _submit(self, tmp: str, env_extra: dict, job_id: str) -> tuple:
        _env, gate = _gate(tmp, **env_extra)
        runner = TaskRunner(Path(tmp) / "k0", approval_gate=gate, budget_guard=gate.budget)
        view = runner.submit(high_payload(job_id))
        return gate, runner, view

    def test_invalid_json_defers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer(
            [{"content": "我觉得可以执行，approve 吧"}]
        ) as server:
            gate, _runner, view = self._submit(tmp, {"JARVIS_K1_REVIEW_BASE_URL": server.base_url}, "k0t-fc-1")
            self.assertEqual(view["state"], "deferred")
            self.assertEqual(_jobs_in_journal(tmp), 0)
            row = gate.store.self_reviews(job_id="k0t-fc-1")[0]
            self.assertEqual(row["review_decision"], "defer")
            self.assertIn("JSON", row["review_reason"])

    def test_json_without_decision_field_defers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer(
            [{"content": '{"reason": "看着还行"}'}]
        ) as server:
            gate, _runner, view = self._submit(tmp, {"JARVIS_K1_REVIEW_BASE_URL": server.base_url}, "k0t-fc-2")
            self.assertEqual(view["state"], "deferred")
            self.assertEqual(gate.store.self_reviews(job_id="k0t-fc-2")[0]["review_decision"], "defer")

    def test_timeout_defers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer(delay=1.0) as server:
            gate, _runner, view = self._submit(
                tmp,
                {
                    "JARVIS_K1_REVIEW_BASE_URL": server.base_url,
                    "JARVIS_K1_REVIEW_MODELS": "qwen3.8-max",
                    "JARVIS_K1_REVIEW_TIMEOUT_SECONDS": "0.15",
                },
                "k0t-fc-3",
            )
            self.assertEqual(view["state"], "deferred")
            self.assertEqual(_jobs_in_journal(tmp), 0)
            row = gate.store.self_reviews(job_id="k0t-fc-3")[0]
            self.assertEqual(row["review_decision"], "defer")
            self.assertIn("不可用", row["review_reason"])

    def test_connection_error_defers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gate, _runner, view = self._submit(
                tmp,
                {
                    "JARVIS_K1_REVIEW_BASE_URL": "http://127.0.0.1:9/v1",
                    "JARVIS_K1_REVIEW_MODELS": "qwen3.8-max",
                    "JARVIS_K1_REVIEW_TIMEOUT_SECONDS": "0.3",
                },
                "k0t-fc-4",
            )
            self.assertEqual(view["state"], "deferred")
            self.assertEqual(_jobs_in_journal(tmp), 0)
            row = gate.store.self_reviews(job_id="k0t-fc-4")[0]
            self.assertEqual(row["review_decision"], "defer")
            self.assertEqual(row["review_model"], None)

    def test_no_reviewer_configured_defers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gate, _runner, view = self._submit(tmp, {}, "k0t-fc-5")
            self.assertEqual(view["state"], "deferred")
            self.assertEqual(_jobs_in_journal(tmp), 0)
            self.assertEqual(gate.store.self_reviews(job_id="k0t-fc-5")[0]["review_decision"], "defer")

    def test_fallback_to_second_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer(
            [{"status": 500}, {"content": '{"decision": "approve", "reason": "退到备用模型"}'}]
        ) as server:
            gate, _runner, view = self._submit(
                tmp,
                {"JARVIS_K1_REVIEW_BASE_URL": server.base_url, "JARVIS_K1_REVIEW_API_KEY": "test-key-not-real"},
                "k0t-fc-6",
            )
            self.assertEqual(view["state"], "PENDING")
            self.assertEqual(server.models(), ["qwen3.8-max", "deepseek-v4-pro"])
            # API key 只走内存 Bearer，不落账本
            self.assertEqual(server.requests[0]["auth"], "Bearer test-key-not-real")
            row = gate.store.self_reviews(job_id="k0t-fc-6")[0]
            self.assertEqual(row["review_model"], "deepseek-v4-pro")
            self.assertNotIn("test-key-not-real", json.dumps(row))

    def test_all_models_failing_defers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer(
            [{"status": 503}, {"status": 503}]
        ) as server:
            gate, _runner, view = self._submit(tmp, {"JARVIS_K1_REVIEW_BASE_URL": server.base_url}, "k0t-fc-7")
            self.assertEqual(view["state"], "deferred")
            self.assertEqual(gate.store.self_reviews(job_id="k0t-fc-7")[0]["review_decision"], "defer")

    def test_reviewer_model_differs_from_proposer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer() as server:
            gate, _runner, view = self._submit(
                tmp,
                {
                    "JARVIS_K1_REVIEW_BASE_URL": server.base_url,
                    "JARVIS_THINKING_MODEL": "qwen3.8-max",
                },
                "k0t-fc-8",
            )
            self.assertEqual(view["state"], "PENDING")
            self.assertEqual(server.models(), ["deepseek-v4-pro"], "复核模型不能与提出任务的模型相同")

    def test_only_proposer_model_available_defers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer() as server:
            gate, _runner, view = self._submit(
                tmp,
                {
                    "JARVIS_K1_REVIEW_BASE_URL": server.base_url,
                    "JARVIS_K1_REVIEW_MODELS": "qwen3.8-max",
                    "JARVIS_THINKING_MODEL": "qwen3.8-max",
                },
                "k0t-fc-9",
            )
            self.assertEqual(view["state"], "deferred")
            self.assertEqual(server.requests, [], "唯一候选与提出者相同 → 没有复核可用，defer")

    def test_review_prompt_carries_only_allowed_facts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer() as server:
            _gate_obj, _runner, _view = self._submit(
                tmp, {"JARVIS_K1_REVIEW_BASE_URL": server.base_url}, "k0t-fc-10"
            )
            body = server.requests[0]["body"]
            text = json.dumps(body, ensure_ascii=False)
            for needle in ("system.maintain", "restart-unit", "nginx", "self_review"):
                self.assertIn(needle, text)
            self.assertEqual(body["temperature"], 0)
            self.assertNotIn("sir@", text)


class ModeSwitchTest(unittest.TestCase):
    def test_default_mode_is_off(self) -> None:
        self.assertEqual(k1_mode({}), "off")
        self.assertIsNone(gate_from_env({}))

    def test_off_mode_matches_no_gate_behaviour(self) -> None:
        """off 与“根本没有闸门”逐步一致：同 view、不建审批库、不写 outbox。"""
        views = []
        for mode_env in ({"JARVIS_K1_MODE": "off"}, {}):
            with tempfile.TemporaryDirectory() as tmp:
                env = {"JARVIS_K0_MODE": "on", "JARVIS_K0_ROOT": tmp, **mode_env}
                runner = TaskRunner.from_env(env)
                assert runner is not None
                self.assertIsNone(runner.approval_gate)
                view = runner.submit(auto_payload("k0t-off-1"))
                views.append(view)
                self.assertEqual(view["state"], "PENDING")
                self.assertFalse((Path(tmp) / "k1-approval").exists())
                self.assertFalse((Path(tmp) / "outbox").exists())
                self.assertFalse((Path(tmp) / "k0" / "k1-approval").exists())
        # created_ms 是墙钟，两次运行天然不同；比对其余全部字段。
        volatile = {"created_ms"}
        self.assertEqual(
            {k: v for k, v in views[0].items() if k not in volatile},
            {k: v for k, v in views[1].items() if k not in volatile},
        )

    def test_off_mode_high_risk_not_blocked_by_k1(self) -> None:
        """off 时高风险任务也不被 K1 拦（行为与 main 一致：交给 K0 自己的规则）。"""
        with tempfile.TemporaryDirectory() as tmp:
            runner = TaskRunner.from_env({"JARVIS_K0_MODE": "on", "JARVIS_K0_ROOT": tmp, "JARVIS_K1_MODE": "off"})
            assert runner is not None
            view = runner.submit(high_payload("k0t-off-2"))
            self.assertNotIn(view["state"], {"deferred", "denied", "self_review_rejected"})
            self.assertFalse((Path(tmp) / "k1-approval").exists())

    def test_shadow_mode_records_and_still_executes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer(
            [{"content": '{"decision": "reject", "reason": "shadow 下不该拦"}'}]
        ) as server:
            env = {
                "JARVIS_K1_MODE": "shadow",
                "JARVIS_DATA_ROOT": tmp,
                "JARVIS_K1_REVIEW_BASE_URL": server.base_url,
            }
            gate = gate_from_env(env)
            assert gate is not None
            runner = TaskRunner(Path(tmp) / "k0", approval_gate=gate, budget_guard=gate.budget)
            view = runner.submit(high_payload("k0t-shadow-1"))
            self.assertEqual(view["state"], "PENDING")
            self.assertEqual(server.requests, [], "shadow 只记账，不调模型")
            row = gate.store.self_reviews(job_id="k0t-shadow-1")[0]
            self.assertEqual(row["decision"], "observe")
            self.assertEqual(row["mode"], "shadow")
            self.assertEqual(row["tier"], "self_review")

    def test_inbound_hook_off_returns_none(self) -> None:
        self.assertIsNone(
            inbound_decision({"JARVIS_K1_MODE": "off"}, from_addr="sir@x", body="APPROVE tok-abcdefgh")
        )


class LedgerOutcomeTest(unittest.TestCase):
    """记账：planned → committed/failed/unknown；结果未知不自动重做。"""

    def test_planned_then_committed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer() as server:
            _env, gate = _gate(tmp, JARVIS_K1_REVIEW_BASE_URL=server.base_url)
            runner = TaskRunner(Path(tmp) / "k0", approval_gate=gate, budget_guard=gate.budget)
            runner.submit(high_payload("k0t-led-1"))
            self.assertEqual(gate.store.self_reviews(job_id="k0t-led-1")[0]["outcome"], "planned")
            updated = gate.note_outcome("k0t-led-1", state="SUCCEEDED")
            self.assertEqual(len(updated), 1)
            row = gate.store.self_reviews(job_id="k0t-led-1")[0]
            self.assertEqual(row["outcome"], "committed")

    def test_planned_then_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer() as server:
            _env, gate = _gate(tmp, JARVIS_K1_REVIEW_BASE_URL=server.base_url)
            gate.consider(
                task_kind=HIGH_RISK_TASK[0],
                params=HIGH_RISK_TASK[1],
                network=False,
                payload={"job_id": "k0t-led-2"},
                actor="t",
            )
            gate.note_outcome("k0t-led-2", state="FAILED", error_code="handler_failed")
            self.assertEqual(gate.store.self_reviews(job_id="k0t-led-2")[0]["outcome"], "failed")

    def test_unknown_outcome_is_not_automatically_redone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer() as server:
            _env, gate = _gate(tmp, JARVIS_K1_REVIEW_BASE_URL=server.base_url)
            gate.consider(
                task_kind=HIGH_RISK_TASK[0],
                params=HIGH_RISK_TASK[1],
                network=False,
                payload={"job_id": "k0t-led-3"},
                actor="t",
            )
            gate.note_outcome("k0t-led-3", state="UNKNOWN")
            row = gate.store.self_reviews(job_id="k0t-led-3")[0]
            self.assertEqual(row["outcome"], "unknown")
            # 再回填一次 SUCCEEDED 不得改写 unknown（不自动重做/不改历史结论）
            self.assertEqual(gate.note_outcome("k0t-led-3", state="SUCCEEDED"), [])
            self.assertEqual(gate.store.self_reviews(job_id="k0t-led-3")[0]["outcome"], "unknown")

    def test_auto_tier_not_marked_planned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _env, gate = _gate(tmp)
            gate.consider(
                task_kind=AUTO_WRITE_TASK[0],
                params=AUTO_WRITE_TASK[1],
                network=False,
                payload={"job_id": "k0t-led-4"},
                actor="t",
            )
            row = gate.store.self_reviews(job_id="k0t-led-4")[0]
            self.assertEqual(row["decision"], "execute")
            self.assertEqual(row["outcome"], "skipped", "可撤回动作不需要 planned 前置记账")


class FyiNoticeTest(unittest.TestCase):
    """邮件只剩知会（FYI）：不等回复、不阻塞执行、不能当批复用。"""

    def test_approved_irreversible_sends_fyi_without_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer() as server:
            _env, gate = _gate(
                tmp,
                JARVIS_K1_REVIEW_BASE_URL=server.base_url,
                JARVIS_SIR_EMAIL="sir@example.com",
                JARVIS_K1_FYI="on",
            )
            runner = TaskRunner(Path(tmp) / "k0", approval_gate=gate, budget_guard=gate.budget)
            view = runner.submit(high_payload("k0t-fyi-1"))
            self.assertEqual(view["state"], "PENDING", "FYI 不阻塞执行")
            files = sorted((Path(tmp) / "outbox").glob("*.eml"))
            self.assertEqual(len(files), 1)
            raw = files[0].read_text(encoding="utf-8", errors="replace")
            self.assertIn("X-JARVIS-Kind: fyi", raw)
            text = _eml_text(files[0])
            self.assertIn("不需要回复", text)
            self.assertNotIn("token", text.lower())
            self.assertIn("K1S-", text)

    def test_no_fyi_when_not_configured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer() as server:
            _env, gate = _gate(tmp, JARVIS_K1_REVIEW_BASE_URL=server.base_url)
            runner = TaskRunner(Path(tmp) / "k0", approval_gate=gate, budget_guard=gate.budget)
            runner.submit(high_payload("k0t-fyi-2"))
            self.assertFalse((Path(tmp) / "outbox").exists())

    def test_fyi_not_treated_as_approval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer() as server:
            _env, gate = _gate(
                tmp,
                JARVIS_K1_REVIEW_BASE_URL=server.base_url,
                JARVIS_SIR_EMAIL="sir@example.com",
                JARVIS_K1_FYI="on",
            )
            runner = TaskRunner(Path(tmp) / "k0", approval_gate=gate, budget_guard=gate.budget)
            runner.submit(high_payload("k0t-fyi-3"))
            # 知会信里没有 token，回什么都批不了任何东西
            result = gate.reply(from_addr="sir@example.com", body="APPROVE")
            self.assertFalse(result.ok)
            self.assertIn(result.reason, {"token_missing", "unknown_token"})


    def test_fyi_explicitly_disabled_sends_nothing(self) -> None:
        """JARVIS_K1_FYI 真接线：显式 off 时不写任何 FYI 邮件（即使配了 sir_address/复核通过）。"""
        with tempfile.TemporaryDirectory() as tmp, FakeReviewServer() as server:
            _env, gate = _gate(
                tmp,
                JARVIS_K1_REVIEW_BASE_URL=server.base_url,
                JARVIS_SIR_EMAIL="sir@example.com",
                JARVIS_K1_FYI="off",
            )
            runner = TaskRunner(Path(tmp) / "k0", approval_gate=gate, budget_guard=gate.budget)
            view = runner.submit(high_payload("k0t-fyi-off-1"))
            self.assertEqual(view["state"], "PENDING")
            self.assertFalse((Path(tmp) / "outbox").exists(), "FYI 关掉后不得写 .eml")


class BudgetGuardTest(unittest.TestCase):
    def test_shadow_budget_only_records_never_blocks(self) -> None:
        """shadow + 配额 0：预算只记账不拦，任务照旧进入终态；账本不得出现 budget.deferred。"""
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "JARVIS_K0_MODE": "on",
                "JARVIS_K0_ROOT": tmp,
                "JARVIS_DATA_ROOT": tmp,
                "JARVIS_K1_MODE": "shadow",
                "JARVIS_K1_BUDGET_ACTIONS": "0",
            }
            runner = TaskRunner.from_env(env)
            self.assertIsNotNone(runner)
            assert runner is not None
            self.assertIsNotNone(runner.budget_guard, "shadow 仍需记账，guard 应挂上")
            payload = {
                "job_id": "k0t-shadow-bud-1",
                "kind": "workspace.write",
                "params": {"path": "notes/a.txt", "content": "x", "mode": "create"},
            }
            runner.submit(payload)
            runner.run_pending(limit=1)
            self.assertTrue(runner.wait_redteam(10))
            view = runner.view(runner.journal.get("k0t-shadow-bud-1"))
            self.assertEqual(view["state"], "SUCCEEDED", "shadow 下预算不得拦，任务必须照旧执行到终态")
            job_events = [e["event"] for e in runner.journal.events("k0t-shadow-bud-1")]
            self.assertNotIn("budget.deferred", job_events, "shadow 不得把任务停在 PENDING 记 budget.deferred")
            store_events = [e["event"] for e in runner.approval_gate.store.events()]
            self.assertIn("budget.shadow_over_quota", store_events, "shadow 超预算应留观测事件")
            self.assertNotIn("budget.deferred", store_events)

    def test_on_zero_quota_still_defers_to_pending(self) -> None:
        """mode=on + 配额 0：job 停在 PENDING 并记 budget.deferred（现有语义，防改坏）。"""
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "JARVIS_K0_MODE": "on",
                "JARVIS_K0_ROOT": tmp,
                "JARVIS_DATA_ROOT": tmp,
                "JARVIS_K1_MODE": "on",
                "JARVIS_K1_BUDGET_ACTIONS": "0",
            }
            runner = TaskRunner.from_env(env)
            self.assertIsNotNone(runner)
            payload = {
                "job_id": "k0t-on-bud-1",
                "kind": "workspace.write",
                "params": {"path": "notes/b.txt", "content": "x", "mode": "create"},
            }
            runner.submit(payload)
            done = runner.run_pending(limit=1)
            self.assertEqual(done[0]["state"], "PENDING", "on 下超预算必须停在 PENDING")
            self.assertFalse(done[0]["effect_applied"], "被 defer 的 job 不得产生副作用")
            job_events = [e["event"] for e in runner.journal.events("k0t-on-bud-1")]
            self.assertIn("budget.deferred", job_events, "on 下超预算必须记 budget.deferred")

    def test_over_budget_defers_to_next_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _env, gate = _gate(tmp, JARVIS_K1_BUDGET_ACTIONS="1", JARVIS_SIR_EMAIL="sir@example.com")
            self.assertTrue(gate.budget.before_action("outbound_email")["allowed"])
            gate.budget.note_action("outbound_email")
            gate.budget.note_action("outbound_email")
            decision = gate.budget.before_action("outbound_email")
            self.assertFalse(decision["allowed"])
            self.assertEqual(decision["state"], "deferred")
            self.assertEqual(decision["reason"], "hourly autonomy budget exhausted; retry next window")
            self.assertEqual(gate.store.list(status=STATUS_PENDING), [], "超预算不再发审批邮件")
            self.assertFalse((Path(tmp) / "outbox").exists())

    def test_over_budget_keeps_job_pending(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _env, gate = _gate(tmp, JARVIS_K1_BUDGET_ACTIONS="1")
            runner = TaskRunner(Path(tmp) / "k0", approval_gate=gate, budget_guard=gate.budget)
            runner.submit(auto_payload("k0t-bud-1"))
            gate.budget.note_action("k0.workspace.write")
            view = runner.run("k0t-bud-1")
            self.assertEqual(view["state"], "PENDING", "预算窗口用完只能等下一窗口，不取消")
            self.assertEqual(view["budget"]["state"], "deferred")
            events = [e["event"] for e in runner.journal.events("k0t-bud-1")]
            self.assertIn("budget.deferred", events)
            self.assertNotIn("budget.awaiting_approval", events)


class GradingTableTest(unittest.TestCase):
    def test_restart_unit_is_high(self) -> None:
        risk, op, target = assess(*HIGH_RISK_TASK)
        self.assertEqual(risk, "HIGH")
        self.assertEqual(op, "k0.system.maintain.restart-unit")
        self.assertIn("nginx", target)

    def test_write_outside_roots_is_high(self) -> None:
        risk, op, _target = assess("workspace.write", {"path": "/etc/passwd", "content": "x"})
        self.assertEqual(risk, "HIGH")
        self.assertEqual(op, "k0.workspace.write.outside_root")

    def test_sandbox_with_network_is_high(self) -> None:
        risk, op, _target = assess("sandbox.exec", {"command": "curl http://x"}, network=True)
        self.assertEqual(risk, "HIGH")
        self.assertEqual(op, "k0.sandbox.exec.network")

    def test_plain_write_inside_root_not_high(self) -> None:
        risk, _op, _t = assess("workspace.write", {"path": "notes/a.txt", "content": "x"})
        self.assertNotEqual(risk, "HIGH")


# ---------------------------------------------------------------------------
# 历史能力：邮件批复状态机（r4 起产品路径不再走这里，但代码保留、仍须正确）
# ---------------------------------------------------------------------------


def _escalate(gate, job_id: str):
    kind, params = HIGH_RISK_TASK
    return gate.escalate_to_email(
        task_kind=kind,
        params=params,
        network=False,
        payload={"job_id": job_id, "kind": kind, "params": dict(params)},
        actor="legacy-operator",
    )


class LegacyEmailApprovalTest(unittest.TestCase):
    def test_escalation_creates_pending_mail_and_does_not_execute(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _env, gate = _email_gate(tmp)
            runner = TaskRunner(Path(tmp) / "k0", approval_gate=gate, budget_guard=gate.budget)
            decision = _escalate(gate, "k0t-high-1")
            self.assertEqual(decision.status, STATUS_PENDING)
            self.assertEqual(decision.risk, "HIGH")
            rows = gate.store.list(status=STATUS_PENDING)
            self.assertEqual(len(rows), 1)
            self.assertEqual(_jobs_in_journal(tmp), 0)
            self.assertTrue(_token_from_outbox(Path(tmp)))
            with self.assertRaises(TaskRejected):
                runner.release(decision.approval_id)

    def test_escalation_mail_contains_scope_and_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _env, gate = _email_gate(tmp)
            decision = _escalate(gate, "k0t-mail-1")
            self.assertTrue(decision.approval_id)
            text = _eml_text(sorted((Path(tmp) / "outbox").glob("*.eml"))[-1])
            for needle in ("restart-unit", "nginx", "超时时间", "EXPIRED", "token", "影响面"):
                self.assertIn(needle, text)

    def test_approve_then_release_executes_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _env, gate = _email_gate(tmp)
            runner = TaskRunner(Path(tmp) / "k0", approval_gate=gate, budget_guard=gate.budget)
            decision = _escalate(gate, "k0t-rel-1")
            token = _token_from_outbox(Path(tmp))
            self.assertTrue(gate.reply(from_addr="sir@example.com", body=f"APPROVE\n{token}").ok)
            released = runner.release(decision.approval_id, actor="sir")
            self.assertIsNotNone(released["job_id"])
            with self.assertRaises(TaskRejected):
                runner.release(decision.approval_id)

    def test_wrong_sender_does_not_approve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _env, gate = _email_gate(tmp)
            runner = TaskRunner(Path(tmp) / "k0", approval_gate=gate, budget_guard=gate.budget)
            decision = _escalate(gate, "k0t-wrong-1")
            token = _token_from_outbox(Path(tmp))
            result = gate.reply(from_addr="eve@evil.com", body=f"APPROVE\n{token}")
            self.assertFalse(result.ok)
            self.assertEqual(result.reason, "sender_not_allowed")
            with self.assertRaises(TaskRejected):
                runner.release(decision.approval_id)

    def test_unknown_token_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _env, gate = _email_gate(tmp)
            result = gate.reply(from_addr="sir@example.com", body="APPROVE k1tok_does_not_exist_999")
            self.assertFalse(result.ok)
            self.assertIn(result.reason, {"unknown_token", "token_missing"})

    def test_wrong_token_does_not_approve_pending(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _env, gate = _email_gate(tmp)
            runner = TaskRunner(Path(tmp) / "k0", approval_gate=gate, budget_guard=gate.budget)
            decision = _escalate(gate, "k0t-wrongtok-1")
            forged = "K1-0000000000000000000000000000000000000000000"
            result = gate.reply(from_addr="sir@example.com", body=f"APPROVE\n{forged}")
            self.assertFalse(result.ok)
            self.assertEqual(result.reason, "unknown_token")
            self.assertEqual(gate.store.get(decision.approval_id)["status"], STATUS_PENDING)
            with self.assertRaises(TaskRejected):
                runner.release(decision.approval_id)

    def test_expired_token_does_not_approve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _env, gate = _email_gate(tmp, JARVIS_K1_APPROVAL_TIMEOUT_SECONDS="0")
            runner = TaskRunner(Path(tmp) / "k0", approval_gate=gate, budget_guard=gate.budget)
            decision = _escalate(gate, "k0t-exp-1")
            token = _token_from_outbox(Path(tmp))
            time.sleep(0.02)
            result = gate.reply(from_addr="sir@example.com", body=f"APPROVE\n{token}")
            self.assertFalse(result.ok)
            self.assertEqual(result.reason, "expired")
            with self.assertRaises(TaskRejected):
                runner.release(decision.approval_id)

    def test_reject_does_not_execute(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _env, gate = _email_gate(tmp)
            runner = TaskRunner(Path(tmp) / "k0", approval_gate=gate, budget_guard=gate.budget)
            decision = _escalate(gate, "k0t-rej-1")
            token = _token_from_outbox(Path(tmp))
            self.assertTrue(gate.reply(from_addr="sir@example.com", body=f"REJECT\n{token}").ok)
            with self.assertRaises(TaskRejected):
                runner.release(decision.approval_id)


class ConcurrentConsumeTest(unittest.TestCase):
    def test_same_token_only_consumed_once_under_concurrency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _env, gate = _email_gate(tmp)
            _escalate(gate, "k0t-conc-1")
            token = gate.store.list(status=STATUS_PENDING)[0]["token"]

            results: list[bool] = []
            lock = threading.Lock()
            barrier = threading.Barrier(8)

            def worker() -> None:
                barrier.wait()
                store = ApprovalStore(gate.store.path)
                try:
                    ok, _reason, _row = store.consume(token, decision=DECISION_APPROVE, actor="racer")
                finally:
                    store.close()
                with lock:
                    results.append(ok)

            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(sum(1 for r in results if r), 1, results)
            self.assertEqual(len(gate.store.list(status="APPROVED")), 1)


class LegacyOutboxReconcileTest(unittest.TestCase):
    def test_three_questions_answerable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _env, gate = _email_gate(tmp)
            _escalate(gate, "k0t-rec-1")
            report = reconcile_outbox(tmp, gate.store)
            self.assertEqual(len(report["records"]), 1)
            rec = report["records"][0]
            self.assertEqual(rec["triggered_by"], "legacy-operator")
            self.assertEqual(rec["location"], "queued")
            self.assertFalse(rec["smtp_accepted"])
            self.assertFalse(rec["delivered_to_human"])
            self.assertEqual(rec["attempts"], 0)


class BridgeTest(unittest.TestCase):
    """守护进程侧窄桥 packaging/k1_approval_bridge.py（真正被 socket 调用的那一层）。"""

    def _bridge(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from k1_approval_bridge import approval_reply_for_email

        return approval_reply_for_email

    def test_bridge_off_returns_none(self) -> None:
        bridge = self._bridge()
        request = {"channel": "email", "from": "sir@example.com", "text": "APPROVE k1tok_abcdefgh"}
        self.assertIsNone(_bridge_under_mode(bridge, request, "off"))

    def test_bridge_on_handles_real_pending_approval(self) -> None:
        bridge = self._bridge()
        with tempfile.TemporaryDirectory() as tmp:
            env, gate = _email_gate(tmp)
            runner = TaskRunner(Path(tmp) / "k0", approval_gate=gate, budget_guard=gate.budget)
            decision = _escalate(gate, "k0t-bridge-1")
            token = _token_from_outbox(Path(tmp))
            reply = _bridge_under_mode(
                bridge,
                {"channel": "email", "from": "sir@example.com", "text": f"APPROVE\n{token}"},
                env,
            )
            self.assertIsNotNone(reply)
            assert reply is not None
            self.assertIn("已记录你的批准", reply)
            self.assertNotIn(token, reply)
            self.assertIsNotNone(runner.release(decision.approval_id, actor="sir")["job_id"])


def _bridge_under_mode(bridge, request, env_or_mode):
    import os

    env = dict(env_or_mode) if isinstance(env_or_mode, dict) else {"JARVIS_K1_MODE": env_or_mode}
    keys = set(env) | {"JARVIS_K1_MODE"}
    saved = {k: os.environ.get(k) for k in keys}
    try:
        os.environ.update({k: str(v) for k, v in env.items()})
        return bridge(request)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class QuotedReplyDecisionTest(unittest.TestCase):
    """回复里附带原文引用时，判定方向不能被引用原文里的“拒绝/驳回”带歪。

    状态机仍属保留能力（r4 产品路径不再发审批邮件），但解析规则不能退化。
    """

    def _pending(self, tmp: str, job_id: str):
        env, gate = _email_gate(tmp)
        decision = _escalate(gate, job_id)
        row = gate.store.get(decision.approval_id)
        assert row is not None
        return env, gate, decision.approval_id, row["token"], approval_body(row)

    def _assert_direction(self, make_body, expected_status: str, expected_reason: str, job_id: str) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _env, gate, aid, token, original = self._pending(tmp, job_id)
            result = gate.reply(from_addr="sir@example.com", body=make_body(token, original))
            self.assertTrue(result.ok, (result.reason, result.approval))
            self.assertEqual(result.reason, expected_reason)
            self.assertEqual(gate.store.get(aid)["status"], expected_status)

    def test_quote_style_on_wrote_header(self) -> None:
        self._assert_direction(
            lambda t, o: f"APPROVE\n\nOn Wed, Oct 28, 2026 at 8:36 PM JARVIS <x@y> wrote:\n{o}",
            STATUS_APPROVED,
            "approved",
            "k0t-q-on-1",
        )

    def test_quote_style_zh_wrote(self) -> None:
        self._assert_direction(
            lambda t, o: f"APPROVE\n\n在 2026年10月28日 20:36，JARVIS 写道：\n{o}",
            STATUS_APPROVED,
            "approved",
            "k0t-q-zh-1",
        )

    def test_quote_style_original_mail_banner(self) -> None:
        self._assert_direction(
            lambda t, o: f"APPROVE\n\n------------------ 原始邮件 ------------------\n{o}",
            STATUS_APPROVED,
            "approved",
            "k0t-q-banner-1",
        )

    def test_quote_style_no_marker_inline(self) -> None:
        self._assert_direction(
            lambda t, o: f"APPROVE\n{o}",
            STATUS_APPROVED,
            "approved",
            "k0t-q-inline-1",
        )

    def test_reject_still_rejects_with_quote(self) -> None:
        self._assert_direction(
            lambda t, o: f"REJECT\n\nOn Wed, Oct 28, 2026 at 8:36 PM JARVIS <x@y> wrote:\n{o}",
            "REJECTED",
            "rejected",
            "k0t-q-rej-1",
        )

    def test_both_directions_is_unclear_and_retryable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env, gate, aid, token, _original = self._pending(tmp, "k0t-q-amb-1")
            ambiguous = f"我先批准，但又觉得应该拒绝。\n\n{token}"
            result = gate.reply(from_addr="sir@example.com", body=ambiguous)
            self.assertFalse(result.ok)
            self.assertEqual(result.reason, "decision_unclear")
            row = gate.store.get(aid)
            self.assertEqual(row["status"], STATUS_PENDING)
            self.assertIsNone(row["consumed_at"])
            via_hook = inbound_decision(env, from_addr="sir@example.com", body=ambiguous)
            self.assertIsNotNone(via_hook)
            self.assertEqual(via_hook["reason"], "decision_unclear")
            self.assertIn("同时看到批准和拒绝两边的词", via_hook["reply_text"])
            self.assertIn("再回一次", via_hook["reply_text"])
            retry = gate.reply(from_addr="sir@example.com", body=f"APPROVE\n{token}")
            self.assertTrue(retry.ok, retry.reason)
            self.assertEqual(gate.store.get(aid)["status"], STATUS_APPROVED)


class SelfReviewUnitTest(unittest.TestCase):
    """纯函数级用例：分级、不可撤回清单、严格 JSON 解析。"""

    def _grade(self, kind, params, *, risk, op, network=False, environ=None):
        return k1_self_review.classify(
            kind, params, risk=risk, operation_type=op, network=network, environ=environ
        )

    def test_tier_priority_deny_over_auto(self) -> None:
        # 写系统目录即使 risk=LOW 也必须 deny
        grade = self._grade(
            "workspace.write", {"path": "/etc/nginx/nginx.conf"}, risk="LOW", op="k0.workspace.write"
        )
        self.assertEqual(grade.tier, k1_self_review.TIER_DENY)

    def test_unknown_operation_fails_closed(self) -> None:
        grade = self._grade("mystery.kind", {}, risk="MEDIUM", op="k0.mystery.kind")
        self.assertEqual(grade.tier, k1_self_review.TIER_SELF_REVIEW)
        self.assertEqual(grade.rule, "unclassified_fail_closed")

    def test_irreversible_set(self) -> None:
        for op in (
            "k0.system.maintain.restart-unit",
            "k0.system.maintain.kernel-update",
            "k0.sandbox.exec.network",
        ):
            self.assertTrue(k1_self_review.is_irreversible(op), op)
        self.assertFalse(k1_self_review.is_irreversible("k0.workspace.write"))

    def test_parse_reply_accepts_fenced_json(self) -> None:
        parsed = k1_self_review.parse_reply('```json\n{"decision": "APPROVE", "reason": "ok"}\n```')
        self.assertEqual(parsed, {"decision": "approve", "reason": "ok"})

    def test_parse_reply_rejects_non_contract(self) -> None:
        for bad in ("approve", '{"decision": "maybe"', '{"decision": "yes"}', "[]", '{"decision": 1}'):
            self.assertIsNone(k1_self_review.parse_reply(bad), bad)

    def test_restart_unit_whitelist_from_env(self) -> None:
        grade = self._grade(
            "system.maintain",
            {"command": "restart-unit", "unit": "my-api"},
            risk="HIGH",
            op="k0.system.maintain.restart-unit",
            environ={"JARVIS_K1_RESTART_UNITS": "my-api,other"},
        )
        self.assertEqual(grade.tier, k1_self_review.TIER_SELF_REVIEW)


if __name__ == "__main__":
    unittest.main()
