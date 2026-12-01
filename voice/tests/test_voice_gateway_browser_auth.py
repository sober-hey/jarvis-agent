"""Browser half of the gateway handshake: Origin + query token, nothing wider."""

from __future__ import annotations

import asyncio
import unittest

import voice_gateway


class _Headers:
    def __init__(self, values):
        self._values = dict(values)

    def get_all(self, name):
        value = self._values.get(name)
        return [] if value is None else [value]

    def get(self, name, default=None):
        return self._values.get(name, default)


class _Request:
    def __init__(self, path="/", **headers):
        self.path = path
        self.headers = _Headers(headers)


class _Connection:
    def __init__(self):
        self.rejected = False

    def respond(self, status, text):
        self.rejected = True
        self.status = status

        class _Response:  # 真的握手失败响应还带一个 WWW-Authenticate 头
            headers: dict = {}

        return _Response()


def _gateway(token="s3cret"):
    gw = object.__new__(voice_gateway.VoiceGateway)
    gw.token = token
    gw.device_store = None
    return gw


def _auth(gateway, request):
    connection = _Connection()
    result = asyncio.run(gateway.authenticate(connection, request))
    return result, connection


class BrowserQueryTokenTests(unittest.TestCase):
    def test_allowed_origin_with_the_right_query_token_is_admitted(self) -> None:
        result, connection = _auth(
            _gateway(),
            _Request(path="/?token=s3cret", Origin="http://127.0.0.1:8767"),
        )
        self.assertIsNone(result)
        self.assertFalse(connection.rejected)

    def test_wrong_query_token_is_rejected(self) -> None:
        result, connection = _auth(
            _gateway(),
            _Request(path="/?token=nope", Origin="http://127.0.0.1:8767"),
        )
        self.assertIsNotNone(result)
        self.assertTrue(connection.rejected)

    def test_foreign_origin_cannot_use_the_query_token(self) -> None:
        """任意网页不能借用户浏览器连本机网关。"""
        result, connection = _auth(
            _gateway(),
            _Request(path="/?token=s3cret", Origin="https://evil.example"),
        )
        self.assertIsNotNone(result)
        self.assertTrue(connection.rejected)

    def test_query_token_without_origin_is_rejected(self) -> None:
        result, connection = _auth(_gateway(), _Request(path="/?token=s3cret"))
        self.assertIsNotNone(result)
        self.assertTrue(connection.rejected)

    def test_header_path_still_works_for_native_clients(self) -> None:
        result, connection = _auth(_gateway(), _Request(Authorization="Bearer s3cret"))
        self.assertIsNone(result)
        self.assertFalse(connection.rejected)

    def test_duplicate_query_tokens_are_rejected(self) -> None:
        result, connection = _auth(
            _gateway(),
            _Request(path="/?token=s3cret&token=s3cret", Origin="http://127.0.0.1:8767"),
        )
        self.assertIsNotNone(result)
        self.assertTrue(connection.rejected)

    def test_origin_allowlist_can_be_extended_by_env(self) -> None:
        origins = voice_gateway.browser_origins(
            {voice_gateway.BROWSER_ORIGINS_ENV: "http://127.0.0.1:9000/"}
        )
        self.assertEqual(origins, ("http://127.0.0.1:9000",))


if __name__ == "__main__":
    unittest.main()
