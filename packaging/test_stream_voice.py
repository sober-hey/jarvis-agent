"""边想边说 protocol: entry streams one request; launcher parses fragment lines."""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

import chat_entry
import chat_launcher


class Chunk:
    def __init__(self, value):
        self.value = value

    def model_dump(self):
        return self.value


class FakeStream:
    def __init__(self, chunks, fail_after=None):
        self.chunks = chunks
        self.fail_after = fail_after
        self.closed = False
        self._request_id = "req-1"

    def __iter__(self):
        for index, chunk in enumerate(self.chunks):
            if self.fail_after is not None and index == self.fail_after:
                raise ConnectionError("dropped")
            yield Chunk(chunk)

    def close(self):
        self.closed = True


def delta(text=None, finish=None, tool=False):
    d = {}
    if text is not None:
        d["content"] = text
    if tool:
        d["tool_calls"] = [{"index": 0}]
    return {"id": "c1", "model": "m", "choices": [{"index": 0, "delta": d, "finish_reason": finish}]}


class FakeAPI:
    def __init__(self, stream):
        self.stream = stream
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("stream"):
            return self.stream
        raise AssertionError("non-streaming call must not happen")


class EntryStreamingTests(unittest.TestCase):
    def run_request(self, stream, persona="chat"):
        api = FakeAPI(stream)
        got = []
        state = {}
        result = chat_entry.request_text(
            api, {"model": "m", "messages": []}, persona, "chat_completions", state,
            on_fragment=got.append,
        )
        return api, got, state, result

    def test_one_streamed_request_assembles_text_and_emits_deltas(self):
        stream = FakeStream([delta("你好，"), delta("Sir。"), delta(finish="stop"),
                             {"id": "c1", "choices": [], "usage": {"total_tokens": 7}}])
        api, got, state, (_, actual, text) = self.run_request(stream)
        self.assertEqual(len(api.calls), 1)
        self.assertTrue(api.calls[0]["stream"])
        self.assertEqual(got, ["你好，", "Sir。"])
        self.assertEqual(text, "你好，Sir。")
        self.assertEqual(actual["usage"], {"total_tokens": 7})
        self.assertEqual(state["model_attempts"][0]["outcome"], "body_received")
        self.assertTrue(state["model_attempts"][0]["streamed"])
        self.assertEqual(state["request_id"], "req-1")
        self.assertTrue(stream.closed)

    def test_mid_stream_failure_is_raised_and_never_replayed(self):
        stream = FakeStream([delta("半句"), delta("没了")], fail_after=1)
        api = FakeAPI(stream)
        state = {}
        with self.assertRaises(ConnectionError):
            chat_entry.request_text(api, {"model": "m"}, "chat", "chat_completions", state,
                                    on_fragment=lambda _: None)
        self.assertEqual(len(api.calls), 1, "a dispatched request is never resent")
        self.assertEqual(state["model_request_state"], "dispatched_unknown")
        self.assertTrue(stream.closed)

    def test_tool_call_stream_is_rejected_and_not_spoken(self):
        stream = FakeStream([delta(tool=True), delta("x"), delta(finish="tool_calls")])
        api = FakeAPI(stream)
        got = []
        with self.assertRaisesRegex(RuntimeError, "Tool response rejected"):
            chat_entry.request_text(api, {"model": "m"}, "chat", "chat_completions", {},
                                    on_fragment=got.append)
        self.assertEqual(got, [])

    def test_relay_placeholder_function_call_is_plain_text(self):
        # 77api: final delta carries function_call {"name": "", "arguments": ""}
        # and tool_calls [] on an ordinary answer.
        last = delta(finish="stop")
        last["choices"][0]["delta"].update(
            {"content": "", "function_call": {"name": "", "arguments": ""}, "tool_calls": []}
        )
        stream = FakeStream([delta("你好"), last])
        _, got, _, (_, actual, text) = self.run_request(stream)
        self.assertEqual(text, "你好")
        self.assertEqual(got, ["你好"])
        self.assertNotIn("tool_calls", actual["choices"][0]["message"])

    def test_named_function_call_is_still_rejected(self):
        named = delta()
        named["choices"][0]["delta"]["function_call"] = {"name": "rm", "arguments": ""}
        stream = FakeStream([named, delta(finish="function_call")])
        with self.assertRaisesRegex(RuntimeError, "Tool response rejected"):
            self.run_request(stream)

    def test_oversized_stream_stops_at_limit(self):
        big = "字" * (chat_entry.MAX_RESPONSE_BYTES // 3 + 10)
        stream = FakeStream([delta(big)])
        with self.assertRaisesRegex(ValueError, "128 KiB"):
            self.run_request(stream)

    def test_callback_failure_never_fails_the_turn(self):
        stream = FakeStream([delta("好。"), delta(finish="stop")])
        api = FakeAPI(stream)

        def broken(_):
            raise RuntimeError("consumer gone")

        _, _, text = chat_entry.request_text(api, {"model": "m"}, "chat", "chat_completions", {},
                                             on_fragment=broken)
        self.assertEqual(text, "好。")

    def test_inner_persona_never_streams(self):
        class PlainAPI:
            calls = []

            def create(self, **kwargs):
                self.calls.append(kwargs)

                class R:
                    _request_id = None

                    def model_dump(self):
                        return {"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]}

                return R()

        api = PlainAPI()
        chat_entry.request_text(api, {"model": "m"}, "inner", "chat_completions", {},
                                on_fragment=lambda _: None)
        self.assertNotIn("stream", api.calls[0])


class LauncherFragmentTests(unittest.TestCase):
    def test_cold_path_replays_fragments_and_returns_result_line(self):
        got = []
        out = "\n".join([
            json.dumps({"type": "fragment", "text": "一"}),
            json.dumps({"type": "fragment", "text": "二"}),
            json.dumps({"ok": True, "text": "一二"}),
        ]) + "\n"
        self.assertEqual(json.loads(chat_launcher._split_fragment_lines(out, got.append)),
                         {"ok": True, "text": "一二"})
        self.assertEqual(got, ["一", "二"])

    def test_cold_path_rejects_non_fragment_junk_before_result(self):
        out = '{"type":"fragment","text":"a"}\n{"evil":1}\n{"ok":true}\n'
        with self.assertRaises(chat_launcher.LauncherError):
            chat_launcher._split_fragment_lines(out, None)

    def test_switch_defaults_on_and_off_disables(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JARVIS_STREAM_VOICE", None)
            self.assertTrue(chat_launcher.stream_voice_enabled())
        with patch.dict(os.environ, {"JARVIS_STREAM_VOICE": "OFF"}):
            self.assertFalse(chat_launcher.stream_voice_enabled())

    def test_warm_exchange_drains_fragments_buffered_with_result(self):
        import subprocess
        import sys

        script = (
            "import sys,json\n"
            "sys.stdin.buffer.readline()\n"
            "sys.stdout.write(json.dumps({'type':'fragment','text':'甲'})+'\\n'"
            "+json.dumps({'type':'fragment','text':'乙'})+'\\n'"
            "+json.dumps({'version':1,'id':'x','result':{}})+'\\n')\n"
            "sys.stdout.flush()\n"
        )
        child = chat_launcher._WarmChild.__new__(chat_launcher._WarmChild)
        child.process = subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        child.buffer = bytearray()
        got = []
        try:
            frame = child.exchange(b"go\n", 5, "FAKE-KEY-never-present", on_fragment=got.append)
        finally:
            child.process.kill()
            child.process.wait()
        self.assertEqual(frame["id"], "x")
        self.assertEqual(got, ["甲", "乙"])


if __name__ == "__main__":
    unittest.main()
