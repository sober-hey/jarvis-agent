"""request_text: bounded retry on gateway/rate-limit statuses, nothing else replayed."""

import unittest
from unittest import mock

import chat_entry as chat


class _Status(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__("provider body must not escape")
        self.status_code = status_code


class _Response:
    def __init__(self, text: str) -> None:
        self._data = {
            "id": "r1",
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
            "usage": {},
        }

    def model_dump(self) -> dict:
        return self._data


class _API:
    def __init__(self, outcomes: list) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    def create(self, **_params: object) -> _Response:
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return _Response(outcome)


@mock.patch.object(chat, "_GATEWAY_RETRY_DELAYS", (0.0, 0.0))
class GatewayRetryTests(unittest.TestCase):
    def run_once(self, outcomes: list, persona: str = "inner") -> tuple[_API, dict, object]:
        api, state = _API(outcomes), {}
        try:
            result = chat.request_text(api, {"model": "m"}, persona, "chat_completions", state)
        except Exception as exc:  # noqa: BLE001 - the test inspects what escaped
            result = exc
        return api, state, result

    def test_502_then_503_then_answer(self) -> None:
        api, state, result = self.run_once([_Status(502), _Status(503), "fine"])
        self.assertEqual(result[2], "fine")
        self.assertEqual(api.calls, 3)
        attempts = state["model_attempts"]
        self.assertEqual([a.get("provider_status") for a in attempts], [502, 503, None])
        self.assertEqual([a.get("retry_reason") for a in attempts], [None, "http_502", "http_503"])
        self.assertEqual([a["attempt"] for a in attempts], [1, 2, 3])
        self.assertEqual(state["model_request_state"], "response_received")

    def test_429_is_retried_in_chat_too(self) -> None:
        api, _, result = self.run_once([_Status(429), "ok"], persona="chat")
        self.assertEqual(result[2], "ok")
        self.assertEqual(api.calls, 2)

    def test_retries_are_bounded(self) -> None:
        api, state, result = self.run_once([_Status(502)] * 5)
        self.assertIsInstance(result, _Status)
        self.assertEqual(api.calls, 3)
        self.assertEqual(state["model_attempts"][-1]["model_request_state"], "provider_rejected")

    def test_other_statuses_and_transport_errors_are_never_retried(self) -> None:
        for outcome in (_Status(400), _Status(401), _Status(402), _Status(500), TimeoutError("t")):
            with self.subTest(outcome=outcome):
                api, _, result = self.run_once([outcome, "never"])
                self.assertIs(result, outcome)
                self.assertEqual(api.calls, 1)

    def test_empty_body_replay_still_once_after_a_gateway_retry(self) -> None:
        api, state, result = self.run_once([_Status(502), "", ""])
        self.assertEqual(api.calls, 3)
        self.assertEqual(result[2], "")
        self.assertEqual(state["model_attempts"][-1]["outcome"], "empty_body")

    def test_no_retry_once_a_streamed_fragment_went_out(self) -> None:
        def stream(api, params, on_fragment):
            on_fragment("半句")
            raise _Status(502)

        api, state, sent = _API([]), {}, []
        with mock.patch.object(chat, "_stream_chat_completion", side_effect=stream) as fake:
            with self.assertRaises(_Status):
                chat.request_text(api, {"model": "m"}, "chat", "chat_completions", state, on_fragment=sent.append)
        self.assertEqual(fake.call_count, 1)
        self.assertEqual(sent, ["半句"])

    def test_streamed_502_before_any_fragment_is_retried(self) -> None:
        calls = []

        def stream(api, params, on_fragment):
            calls.append(1)
            if len(calls) == 1:
                raise _Status(502)
            on_fragment("好")
            return _Response("好"), _Response("好").model_dump()

        sent: list = []
        with mock.patch.object(chat, "_stream_chat_completion", side_effect=stream):
            result = chat.request_text(_API([]), {"model": "m"}, "chat", "chat_completions", {}, on_fragment=sent.append)
        self.assertEqual(result[2], "好")
        self.assertEqual(len(calls), 2)
        self.assertEqual(sent, ["好"])


if __name__ == "__main__":
    unittest.main()
