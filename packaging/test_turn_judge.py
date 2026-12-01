"""turn_judge 的单测：规则每类正/反例、模型失败与非法、开关与假 HTTP。"""

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

import turn_judge as turn_judge


class RulesCancelTest(unittest.TestCase):
    POSITIVES = ["取消", "取消吧。", "先停一下", "算了", "不用了", "停止", "停下来", "别继续了", "打住"]
    NEGATIVES = [
        "帮我取消明天的会议",
        "取消订单要退款吗",
        "别做了这个方案，换一个",
        "继续干",
        "暂停一下这个任务，我先看别的",  # 长句含别的要求，不是纯叫停
    ]

    def test_cancel_positives(self):
        for text in self.POSITIVES:
            with self.subTest(text=text):
                result = turn_judge.rules_classify(text)
                self.assertIsNotNone(result)
                self.assertEqual(result.kind, "cancel")

    def test_cancel_negatives(self):
        for text in self.NEGATIVES:
            with self.subTest(text=text):
                result = turn_judge.rules_classify(text)
                self.assertTrue(result is None or result.kind != "cancel")


class RulesCancelVariantTest(unittest.TestCase):
    """真实语料里带称呼/重复/短宾语的叫停变体；仍须与“派活式取消/停掉”区分。"""

    POSITIVES = [
        "大肥鱼不再进行监控。",
        "取消工作。",
        "我找到工作了，现在讲这个项目停掉。",
        "不用了，不用了，不用了，你退下吧。",
        "呃，不用了，不用了，你下去吧。",
        "我没找你说话，你退下吧。",
    ]
    NEGATIVES = [
        # 长句里带“不再进行监控”，主语/动作仍是“删除+切换”，属于 new_task
        "删除大肥鱼这个中转站，所有用的大肥鱼中转站的模型切换为官方的ds-flash，大肥鱼余额不再进行监控。",
        # 改规则（“任务完成时不再唤醒”）是 amend，不是叫停
        "还有，当任务完成时，不再进行唤醒。",
        # bug 反馈里的“关闭”不是叫停
        "iphone 端我点击圆球说话后，无回应，在圆球闪烁时我再次点击圆球则关闭。",
        "帮我取消明天的会议",
        "把服务停掉然后重启",
    ]

    def test_variant_positives(self):
        for text in self.POSITIVES:
            with self.subTest(text=text):
                result = turn_judge.rules_classify(text)
                self.assertIsNotNone(result)
                self.assertEqual(result.kind, "cancel")

    def test_variant_negatives(self):
        for text in self.NEGATIVES:
            with self.subTest(text=text):
                result = turn_judge.rules_classify(text)
                self.assertTrue(result is None or result.kind != "cancel")


class RulesStatusTest(unittest.TestCase):
    POSITIVES = ["进度怎么样了", "做到哪一步了", "好了吗", "还要多久", "有结果了吗", "什么时候能好"]
    NEGATIVES = ["今天天气怎么样", "这个方案好不好", "帮我看看进度", "搞定了没"]  # 最后一条是正例，见下

    def test_status_positives(self):
        for text in self.POSITIVES + ["搞定了没"]:
            with self.subTest(text=text):
                result = turn_judge.rules_classify(text)
                self.assertIsNotNone(result)
                self.assertEqual(result.kind, "status")

    def test_status_negatives(self):
        for text in ["今天天气怎么样", "这个方案好不好", "晚上吃啥", "你好呀", "随便聊聊"]:
            with self.subTest(text=text):
                result = turn_judge.rules_classify(text)
                self.assertTrue(result is None or result.kind != "status")


class RulesQueryTest(unittest.TestCase):
    POSITIVES = ["现在几点", "什么是向量数据库", "北京在哪", "今天星期几", "Rust 是谁发明的"]
    NEGATIVES = ["帮我查一下明天天气", "给我写个脚本", "把这份文档翻译成英文", "总结一下会议记录", "今晚吃什么"]

    def test_query_positives(self):
        for text in self.POSITIVES:
            with self.subTest(text=text):
                result = turn_judge.rules_classify(text)
                self.assertIsNotNone(result)
                self.assertEqual(result.kind, "query")

    def test_query_negatives(self):
        for text in self.NEGATIVES:
            with self.subTest(text=text):
                result = turn_judge.rules_classify(text)
                self.assertTrue(result is None or result.kind != "query")


class ModelFallbackTest(unittest.TestCase):
    def test_failure_is_chat(self):
        def boom(_messages):
            raise RuntimeError("network down")

        result = turn_judge.classify("我们随便聊聊吧", completer=boom)
        self.assertEqual(result.kind, "chat")
        self.assertEqual(result.source, "fallback")

    def test_illegal_json_is_chat(self):
        result = turn_judge.classify("我们随便聊聊吧", completer=lambda _m: "not json")
        self.assertEqual(result.kind, "chat")

    def test_unknown_kind_is_chat(self):
        reply = json.dumps({"kind": "gossip", "confidence": 0.9})
        result = turn_judge.classify("我们随便聊聊吧", completer=lambda _m: reply)
        self.assertEqual(result.kind, "chat")

    def test_confidence_out_of_range_is_chat(self):
        reply = json.dumps({"kind": "new_task", "confidence": 1.5})
        result = turn_judge.classify("我们随便聊聊吧", completer=lambda _m: reply)
        self.assertEqual(result.kind, "chat")

    def test_valid_reply_used(self):
        reply = json.dumps({"kind": "new_task", "confidence": 0.88})
        result = turn_judge.classify("把周报整理一下", completer=lambda _m: reply)
        self.assertEqual((result.kind, result.source), ("new_task", "model"))
        self.assertAlmostEqual(result.confidence, 0.88)

    def test_no_completer_is_chat(self):
        result = turn_judge.classify("把周报整理一下")
        self.assertEqual(result.kind, "chat")


class ModeAndPromptTest(unittest.TestCase):
    def setUp(self):
        self._orig = os.environ.get(turn_judge.MODE_ENV)

    def tearDown(self):
        if self._orig is None:
            os.environ.pop(turn_judge.MODE_ENV, None)
        else:
            os.environ[turn_judge.MODE_ENV] = self._orig

    def test_default_is_shadow(self):
        os.environ.pop(turn_judge.MODE_ENV, None)
        self.assertEqual(turn_judge.mode(), "shadow")

    def test_illegal_falls_back_to_shadow(self):
        os.environ[turn_judge.MODE_ENV] = "banana"
        self.assertEqual(turn_judge.mode(), "shadow")

    def test_off_returns_none(self):
        os.environ[turn_judge.MODE_ENV] = "off"
        self.assertIsNone(turn_judge.judge_for_trace("取消", {}))

    def test_prompt_identical_across_modes(self):
        """shadow / on / off 下构造出的分类提示词必须逐字节一致。"""
        outputs = []
        for value in ("shadow", "on", "off"):
            os.environ[turn_judge.MODE_ENV] = value
            outputs.append(
                json.dumps(
                    turn_judge.build_messages("把周报整理一下", "上一轮在写周报"),
                    ensure_ascii=False,
                )
            )
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(outputs[0], outputs[2])

    def test_trace_payload_has_no_raw_text(self):
        os.environ[turn_judge.MODE_ENV] = "shadow"
        payload = turn_judge.judge_for_trace("取消", {})
        self.assertEqual(set(payload), {"kind", "confidence", "source"})
        self.assertEqual(payload["kind"], "cancel")


class FakeHTTPHandler(BaseHTTPRequestHandler):
    reply_body = {"kind": "new_task", "confidence": 0.91}
    status = 200

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        FakeHTTPHandler.last_request = json.loads(raw.decode("utf-8"))
        FakeHTTPHandler.last_auth = self.headers.get("Authorization")
        body = json.dumps(
            {"choices": [{"message": {"content": json.dumps(self.reply_body)}}]}
        ).encode("utf-8")
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class FakeHTTPTest(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), FakeHTTPHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = "http://127.0.0.1:%d" % self.server.server_address[1]
        self._orig = os.environ.get(turn_judge.MODE_ENV)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        if self._orig is None:
            os.environ.pop(turn_judge.MODE_ENV, None)
        else:
            os.environ[turn_judge.MODE_ENV] = self._orig

    def test_judge_for_trace_uses_fake_http(self):
        os.environ[turn_judge.MODE_ENV] = "shadow"
        route = {"base_url": self.base_url, "api_key": "test-key-not-real"}
        payload = turn_judge.judge_for_trace("把周报整理一下", route)
        self.assertEqual(payload["kind"], "new_task")
        self.assertEqual(payload["source"], "model")
        self.assertEqual(FakeHTTPHandler.last_request["model"], turn_judge.judge_model())
        self.assertEqual(FakeHTTPHandler.last_auth, "Bearer test-key-not-real")

    def test_http_error_is_chat(self):
        os.environ[turn_judge.MODE_ENV] = "shadow"

        def completer(_messages):
            raise OSError("boom")

        result = turn_judge.classify("把周报整理一下", completer=completer)
        self.assertEqual(result.kind, "chat")


class RulesNonOverreachTest(unittest.TestCase):
    """规则只负责固定句式；chat/new_task/amend 必须交模型，不能被规则抢判。"""

    def test_chat_not_taken_by_rules(self):
        for text in ("今天天气不错", "哈哈哈笑死", "你真有耐心", "我有点累", "晚安"):
            with self.subTest(text=text):
                self.assertIsNone(turn_judge.rules_classify(text))

    def test_new_task_not_taken_by_rules(self):
        for text in (
            "帮我订明天下午三点的会议室",
            "把周报整理成三页发我",
            "查一下上海明天的天气",
            "安装一下这个依赖",
            "给客户写封道歉邮件",
        ):
            with self.subTest(text=text):
                self.assertIsNone(turn_judge.rules_classify(text))

    def test_amend_not_taken_by_rules(self):
        for text in (
            "改成周五之前完成",
            "刚才那个加上预算一栏",
            "不用三页了，两页就行",
            "再补一句风险提示",
            "把语气放软一点",
        ):
            with self.subTest(text=text):
                self.assertIsNone(turn_judge.rules_classify(text))

    def test_status_statement_not_misread_as_question(self):
        for text in ("进度太慢了", "这个进度我很不满意", "进度条卡住了", "进度还行"):
            with self.subTest(text=text):
                self.assertIsNone(turn_judge.rules_classify(text))


class LauncherPromptInvarianceTest(unittest.TestCase):
    """shadow 只加 trace 字段，发给引擎的请求必须与 off 逐字节一致。"""

    def _capture(self, mode_value: str) -> str:
        import test_chat_launcher as tcl

        launcher = tcl.launcher
        captured: list[str] = []

        class FakePopen:
            def __init__(self, *args, **kwargs):
                self.args = args
                self.returncode = 0
                self.pid = 1 << 30

            def communicate(self, input=None, timeout=None):
                captured.append(input)
                return (
                    json.dumps({"ok": True, "text": "ok", "session_id": "s"}),
                    "",
                )

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        original = os.environ.get(turn_judge.MODE_ENV)
        os.environ[turn_judge.MODE_ENV] = mode_value
        try:
            with tempfile.TemporaryDirectory(
                dir=Path.home(), prefix=".jarvis-judge-test-"
            ) as tmp:
                root = launcher.prepare_root(Path(tmp) / "data")
                with (
                    patch.object(launcher.subprocess, "Popen", FakePopen),
                    patch.object(
                        launcher.turn_judge, "http_completer",
                        side_effect=OSError("no network in unit test"),
                    ),
                ):
                    result = launcher._launch_once(
                        tcl.config(8000),
                        "FAKE-ONLY-NONSECRET-TEST-KEY",
                        "普通文本 test",
                        root,
                        None,
                        test_port=8000,
                        attempt_id="judge-invariance",
                    )
                self.assertTrue(result["ok"])
        finally:
            if original is None:
                os.environ.pop(turn_judge.MODE_ENV, None)
            else:
                os.environ[turn_judge.MODE_ENV] = original
        self.assertEqual(len(captured), 1)
        return captured[0]

    def test_shadow_request_byte_identical_to_off(self):
        off = self._capture("off")
        shadow = self._capture("shadow")
        self.assertEqual(off, shadow)


if __name__ == "__main__":
    unittest.main()
