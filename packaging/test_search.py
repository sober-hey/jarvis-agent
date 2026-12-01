import importlib.util
import json
import sys
import types
import unittest
from datetime import UTC
from unittest.mock import MagicMock, patch

# ---------------------------------------------------------------------------
# Stub the ddgs module so tests can patch DDGS even when it's not installed.
# ---------------------------------------------------------------------------

def _ensure_ddgs_stub() -> None:
    if "ddgs" not in sys.modules:
        stub = types.ModuleType("ddgs")

        class _DDGS:  # placeholder; replaced by patch in each test
            pass

        stub.DDGS = _DDGS  # type: ignore[attr-defined]
        sys.modules["ddgs"] = stub


_ensure_ddgs_stub()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fake_ds_response(results: list) -> MagicMock:
    """Return a mock urllib response whose .read() yields the JSON body."""
    body = json.dumps(results).encode()
    mock_resp = MagicMock()
    mock_resp.read = MagicMock(return_value=body)
    mock_resp.__enter__ = MagicMock(return_value=mock_resp)
    mock_resp.__exit__ = MagicMock(return_value=False)
    return mock_resp


class DeepSeekSearchTests(unittest.TestCase):
    """Tests that exercise the DeepSeek Search API path."""

    def setUp(self):
        # Only the DeepSeek provider: keyless web providers would hit the network.
        narrowed = patch("search._WEB_ORDER", ())
        narrowed.start()
        self.addCleanup(narrowed.stop)

    def _with_key(self, key: str = "sk-test"):
        """Context that makes _resolve_key() return `key`."""
        return patch("search._resolve_key", return_value=key)

    def test_deepseek_results_are_normalized(self):
        import search

        ds_rows = [
            {"title": "DeepSeek News", "url": "https://ds.example.com", "snippet": "最新消息"},
            {"title": 42, "url": None, "snippet": None},
        ]
        resp = _fake_ds_response(ds_rows)
        with self._with_key(), patch("urllib.request.urlopen", return_value=resp):
            results = search.search("深度学习", 2)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], {"title": "DeepSeek News", "url": "https://ds.example.com", "snippet": "最新消息"})
        self.assertEqual(results[1], {"title": "42", "url": "", "snippet": ""})

    def test_deepseek_results_key_in_dict_wrapper(self):
        """DeepSeek may wrap results in {"results": [...]}."""
        import search

        wrapped = {"results": [{"title": "T", "url": "https://x.com", "snippet": "S"}]}
        resp = _fake_ds_response(wrapped)
        with self._with_key(), patch("urllib.request.urlopen", return_value=resp):
            results = search.search("query", 3)
        self.assertEqual(results[0]["title"], "T")

    def test_deepseek_sends_correct_payload(self):
        import search

        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data)
            captured["auth"] = req.get_header("Authorization")
            return _fake_ds_response([{"title": "R", "url": "https://r.com", "snippet": "S"}])

        with self._with_key("sk-mykey"), patch("urllib.request.urlopen", side_effect=fake_urlopen):
            search.search("北京天气", 7)

        self.assertIn("/v1/tools/search", captured["url"])
        self.assertEqual(captured["body"]["query"], "北京天气")
        self.assertEqual(captured["body"]["count"], 7)
        self.assertEqual(captured["auth"], "Bearer sk-mykey")

    def test_deepseek_failure_retries_and_returns_empty(self):
        import search

        with self._with_key(), patch("urllib.request.urlopen", side_effect=OSError("net")):
            self.assertEqual(search.search("test"), [])

    def test_deepseek_failure_then_success_retries(self):
        import search

        calls = [0]

        def side_effect(req, timeout=None):
            calls[0] += 1
            if calls[0] < 2:
                raise OSError("first fail")
            return _fake_ds_response([{"title": "OK", "url": "https://ok.com", "snippet": "good"}])

        with self._with_key(), patch("urllib.request.urlopen", side_effect=side_effect):
            results = search.search("retry test")
        self.assertEqual(results[0]["title"], "OK")
        self.assertEqual(calls[0], 2)

    def test_fetch_returns_markdown(self):
        import search

        body = {"title": "页面标题", "content": "## 正文内容\n段落。"}
        resp = _fake_ds_response(body)
        with self._with_key(), patch("urllib.request.urlopen", return_value=resp):
            md = search.fetch("https://example.com")
        self.assertIn("页面标题", md)
        self.assertIn("正文内容", md)

    def test_fetch_returns_none_without_key(self):
        import search

        with patch("search._resolve_key", return_value=None):
            self.assertIsNone(search.fetch("https://example.com"))

    def test_fetch_returns_none_on_failure(self):
        import search

        with self._with_key(), patch("urllib.request.urlopen", side_effect=OSError("net")):
            self.assertIsNone(search.fetch("https://example.com"))

    def test_fetch_invalid_input(self):
        import search

        with self._with_key():
            self.assertIsNone(search.fetch(""))
            self.assertIsNone(search.fetch(None))  # type: ignore[arg-type]


class DDGSFallbackTests(unittest.TestCase):
    """Existing tests rewritten to assert DDGS is only used when no key."""

    def setUp(self):
        narrowed = patch("search._WEB_ORDER", ("ddgs",))
        narrowed.start()
        self.addCleanup(narrowed.stop)

    def _no_key(self):
        return patch("search._resolve_key", return_value=None)

    def test_search_normalizes_results(self):
        import search

        self.assertTrue(callable(getattr(search, "search", None)))

        class Provider:
            def text(self, query, **kwargs):
                self.query, self.kwargs = query, kwargs
                return [
                    {"title": "天气", "href": "https://example.org", "body": "晴"},
                    {"title": 123, "href": None, "body": None},
                ]

        provider = Provider()
        with self._no_key(), patch("ddgs.DDGS", return_value=provider) as factory:
            self.assertEqual(
                search.search("天水", 2),
                [
                    {"title": "天气", "url": "https://example.org", "snippet": "晴"},
                    {"title": "123", "url": "", "snippet": ""},
                ],
            )
        factory.assert_called_once_with(timeout=15)
        self.assertEqual(provider.query, "天水")
        self.assertEqual(provider.kwargs, {"max_results": 2})

    def test_search_retries_once_and_swallows_failure(self):
        import search

        class Provider:
            def text(self, query, **kwargs):
                raise RuntimeError("offline")

        with self._no_key(), patch("ddgs.DDGS", return_value=Provider()) as factory:
            self.assertEqual(search.search("天水"), [])
        self.assertEqual(factory.call_count, 2)

    def test_search_timeout_bounds_each_attempt(self):
        import threading
        import time

        import search

        release = threading.Event()

        class Provider:
            def text(self, query, **kwargs):
                release.wait(1)
                return []

        started = time.monotonic()
        try:
            with (
                self._no_key(),
                patch("ddgs.DDGS", return_value=Provider()) as factory,
                patch("search._TIMEOUT", 0.03),
            ):
                self.assertEqual(search.search("天水"), [])
                self.assertEqual(factory.call_count, 2)
            self.assertLess(time.monotonic() - started, 0.25)
        finally:
            release.set()

    def test_transient_failure_then_success(self):
        import search

        class Provider:
            def text(self, query, **kwargs):
                return [{"title": "恢复", "href": "https://example.org", "body": "结果"}]

        with self._no_key(), patch("ddgs.DDGS", side_effect=[TimeoutError("slow"), Provider()]) as factory:
            self.assertEqual(search.search("天水")[0]["title"], "恢复")
        self.assertEqual(factory.call_count, 2)

    def test_invalid_inputs_do_not_touch_provider(self):
        import search

        with self._no_key(), patch("ddgs.DDGS", side_effect=AssertionError("network forbidden")):
            self.assertEqual(search.search(""), [])
            self.assertEqual(search.search("天水", 0), [])
            self.assertEqual(search.search("天水", True), [])

    def test_search_module_exists(self):
        self.assertIsNotNone(importlib.util.find_spec("search"))


class KeyResolutionTests(unittest.TestCase):
    """_resolve_key reads the right source in priority order."""

    def test_env_var_wins(self):
        import search

        with patch.dict("os.environ", {"DEEPSEEK_SEARCH_KEY": "sk-env"}, clear=False):
            self.assertEqual(search._resolve_key(), "sk-env")

    def test_key_file_env_wins_over_default_paths(self):
        import tempfile

        import search

        with tempfile.NamedTemporaryFile(mode="w", suffix=".key", delete=False) as f:
            f.write("sk-filekey\n")
            fname = f.name
        try:
            with (
                patch.dict("os.environ", {"DEEPSEEK_SEARCH_KEY": "", "DEEPSEEK_SEARCH_KEY_FILE": fname}, clear=False),
            ):
                self.assertEqual(search._resolve_key(), "sk-filekey")
        finally:
            import os

            os.unlink(fname)

    def test_no_key_files_returns_none(self):
        import search

        with (
            patch.dict("os.environ", {"DEEPSEEK_SEARCH_KEY": "", "DEEPSEEK_SEARCH_KEY_FILE": ""}, clear=False),
            patch("pathlib.Path.read_text", side_effect=OSError("not found")),
        ):
            self.assertIsNone(search._resolve_key())

    def test_shared_chat_key_is_never_used(self):
        import search

        def fake_read_text(self):
            if "deepseek-search" in str(self):
                raise OSError
            if "api.key" in str(self):
                return "sk-sharedkey"
            raise OSError

        with (
            patch.dict("os.environ", {"DEEPSEEK_SEARCH_KEY": "", "DEEPSEEK_SEARCH_KEY_FILE": ""}, clear=False),
            patch("pathlib.Path.read_text", fake_read_text),
        ):
            # api.key belongs to the model relay; sending it to DeepSeek would leak it.
            self.assertIsNone(search._resolve_key())

    def test_non_sk_shared_key_not_used(self):
        import search

        def fake_read_text(self):
            if "deepseek-search" in str(self):
                raise OSError
            if "api.key" in str(self):
                return "gsk_othervendor"
            raise OSError

        with (
            patch.dict("os.environ", {"DEEPSEEK_SEARCH_KEY": "", "DEEPSEEK_SEARCH_KEY_FILE": ""}, clear=False),
            patch("pathlib.Path.read_text", fake_read_text),
        ):
            self.assertIsNone(search._resolve_key())


_SO360_PAGE = """<ul class="result"><li class="res-list"><div class="g-mohe">AI</div></li>
<li class="res-list" data-result-pos="2"><h3 class="res-title"><a href="https://www.so.com/link?m=abc"
 data-mdurl="https://developer.aliyun.com/article/1" target="_blank"><em>阿里云</em>地域&amp;可用区</a></h3>
<div class="res-comm-con"><span class="res-list-summary" data-result-summary>华南2(<em>河源</em>) 可用区A</span></div></li>
<li class="res-list"><h3 class="res-title"><a href="/link?m=rel">无真实链接</a></h3><p class="res-desc">相对链接</p></li></ul>"""

_SOGOU_PAGE = """<div class="vrwrap" id="sogou_vr_1"><h3 class="vr-title"><a name="dttl" href="/link?url=xyz">
什么是<em>可用区</em> - 阿里云</a></h3><div class="fz-mid" id="cacheresult_summary_1"><em>可用区</em>是物理区域</div>
<div class="r-sech" data-url="https://www.alibabacloud.com/help/zh/doc-detail/40654.htm"></div></div>
<div class="vrwrap middle-better-hintBox"><div class="vrTitle"><span>大家还在搜</span></div></div>"""


def _fake_html_response(page: str) -> MagicMock:
    resp = MagicMock()
    resp.read = MagicMock(return_value=page.encode())
    resp.headers.get_content_charset = MagicMock(return_value="utf-8")
    resp.__enter__ = MagicMock(return_value=resp)
    resp.__exit__ = MagicMock(return_value=False)
    return resp


class WebProviderTests(unittest.TestCase):
    """Keyless 360/Sogou parsing and chain fall-through, all offline."""

    def test_so360_parser_prefers_real_url_and_skips_cards(self):
        import search

        rows = search._parse_so360(_SO360_PAGE, 5)
        self.assertEqual(rows[0], {
            "title": "阿里云地域&可用区",
            "url": "https://developer.aliyun.com/article/1",
            "snippet": "华南2(河源) 可用区A",
        })
        self.assertEqual(rows[1]["url"], "https://www.so.com/link?m=rel")
        self.assertEqual(len(search._parse_so360(_SO360_PAGE, 1)), 1)

    def test_sogou_parser_uses_data_url_and_skips_hint_boxes(self):
        import search

        rows = search._parse_sogou(_SOGOU_PAGE, 5)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["url"], "https://www.alibabacloud.com/help/zh/doc-detail/40654.htm")
        self.assertEqual(rows[0]["title"], "什么是可用区 - 阿里云")
        self.assertEqual(rows[0]["snippet"], "可用区是物理区域")

    def test_exhausted_deepseek_key_falls_through_to_web(self):
        import urllib.error

        import search

        seen = []

        def fake_urlopen(req, timeout=None):
            url = req.full_url
            seen.append(url.split("?")[0])
            if "deepseek.com" in url:
                raise urllib.error.HTTPError(url, 402, "Payment Required", {}, None)
            return _fake_html_response(_SO360_PAGE)

        with (
            patch("search._resolve_key", return_value="sk-dead"),
            patch("search._WEB_ORDER", ("so360",)),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            rows = search.search("阿里云 河源", max_results=1)
        self.assertEqual(rows[0]["url"], "https://developer.aliyun.com/article/1")
        self.assertEqual(seen, [search._DS_SEARCH_URL, search._DS_SEARCH_URL, "https://www.so.com/s"])

    def test_keyless_chain_sends_no_credentials(self):
        import search

        headers = []

        def fake_urlopen(req, timeout=None):
            headers.append(req.get_header("Authorization"))
            raise OSError("offline")

        with (
            patch("search._resolve_key", return_value=None),
            patch("search._WEB_ORDER", ("so360", "sogou")),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            self.assertEqual(search.search("q"), [])
        self.assertEqual(headers, [None, None, None, None])

    def test_short_answer_is_topped_up_from_next_provider_without_duplicates(self):
        import search

        pages = {"https://www.so.com/s": _SO360_PAGE, "https://www.sogou.com/web": _SOGOU_PAGE}

        def fake_urlopen(req, timeout=None):
            return _fake_html_response(pages[req.full_url.split("?")[0]])

        with (
            patch("search._resolve_key", return_value=None),
            patch("search._WEB_ORDER", ("so360", "sogou")),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            rows = search.search("q", max_results=5)
        self.assertEqual(
            [r["url"] for r in rows],
            [
                "https://developer.aliyun.com/article/1",
                "https://www.so.com/link?m=rel",
                "https://www.alibabacloud.com/help/zh/doc-detail/40654.htm",
            ],
        )

    def test_so360_parser_tolerates_extra_whitespace(self):
        import search

        page = _SO360_PAGE.replace('<h3 class="res-title">', '<h3   class="res-title">')
        self.assertEqual(search._parse_so360(page, 5)[0]["url"], "https://developer.aliyun.com/article/1")

    def test_chain_budget_stops_further_providers(self):
        import search

        with (
            patch("search._resolve_key", return_value=None),
            patch("search._TOTAL_BUDGET", 0),
            patch("urllib.request.urlopen", side_effect=AssertionError("network forbidden")),
        ):
            self.assertEqual(search.search("q"), [])


class SelfEvaluationTests(unittest.TestCase):
    def evaluate(self):
        import importlib

        module = importlib.import_module("search")
        self.assertTrue(
            callable(getattr(module, "self_evaluate", None)),
            "component-owned self_evaluate hook is missing",
        )
        return module.self_evaluate()

    def test_metadata_schema_identity_and_utc_timestamp(self):
        from datetime import datetime

        before = datetime.now(UTC)
        report = self.evaluate()
        self.assertEqual(
            set(report),
            {
                "module",
                "domain",
                "current_version",
                "known_limitations",
                "improvement_directions",
                "last_evaluated_at",
            },
        )
        self.assertEqual(report["module"], "search")
        self.assertIn("search", report["domain"].lower())
        for key in ("domain", "current_version"):
            self.assertIsInstance(report[key], str)
            self.assertTrue(report[key].strip())
        for key in ("known_limitations", "improvement_directions"):
            self.assertIsInstance(report[key], list)
            self.assertTrue(report[key])
            self.assertTrue(all(isinstance(x, str) and x.strip() for x in report[key]))
        stamp = datetime.fromisoformat(report["last_evaluated_at"])
        self.assertIsNotNone(stamp.tzinfo)
        self.assertEqual(stamp.utcoffset().total_seconds(), 0)
        self.assertLessEqual(before, stamp)
        self.assertLessEqual(stamp, datetime.now(UTC))

    def test_metadata_never_reads_credentials_database_or_network(self):
        import importlib
        from unittest.mock import patch

        importlib.import_module("search")
        with (
            patch("builtins.open", side_effect=AssertionError("file read forbidden")),
            patch("pathlib.Path.open", side_effect=AssertionError("path read forbidden")),
            patch("sqlite3.connect", side_effect=AssertionError("runtime DB forbidden")),
            patch("socket.socket.connect", side_effect=AssertionError("network forbidden")),
        ):
            report = self.evaluate()
        import json

        self.assertIsInstance(json.dumps(report), str)

    def test_reports_do_not_share_mutable_metadata(self):
        first = self.evaluate()
        expected = self.evaluate()
        first["known_limitations"].clear()
        first["improvement_directions"].append("test-only mutation")
        fresh = self.evaluate()
        self.assertEqual(fresh["known_limitations"], expected["known_limitations"])
        self.assertEqual(fresh["improvement_directions"], expected["improvement_directions"])


if __name__ == "__main__":
    unittest.main(verbosity=2)



class SearchTests(unittest.TestCase):
    def setUp(self):
        # Legacy DDGS-only expectations: no search key, DDGS as the only provider.
        for patcher in (patch("search._resolve_key", return_value=None), patch("search._WEB_ORDER", ("ddgs",))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_search_normalizes_results(self):
        import search

        self.assertTrue(callable(getattr(search, "search", None)))

        class Provider:
            def text(self, query, **kwargs):
                self.query, self.kwargs = query, kwargs
                return [
                    {"title": "天气", "href": "https://example.org", "body": "晴"},
                    {"title": 123, "href": None, "body": None},
                ]

        provider = Provider()
        with patch("ddgs.DDGS", return_value=provider) as factory:
            self.assertEqual(
                search.search("天水", 2),
                [
                    {"title": "天气", "url": "https://example.org", "snippet": "晴"},
                    {"title": "123", "url": "", "snippet": ""},
                ],
            )
        factory.assert_called_once_with(timeout=15)
        self.assertEqual(provider.query, "天水")
        self.assertEqual(provider.kwargs, {"max_results": 2})

    def test_search_retries_once_and_swallows_failure(self):
        import search

        class Provider:
            def text(self, query, **kwargs):
                raise RuntimeError("offline")

        with patch("ddgs.DDGS", return_value=Provider()) as factory:
            self.assertEqual(search.search("天水"), [])
        self.assertEqual(factory.call_count, 2)

    def test_search_timeout_bounds_each_attempt(self):
        import threading
        import time

        import search

        release = threading.Event()

        class Provider:
            def text(self, query, **kwargs):
                release.wait(1)
                return []

        started = time.monotonic()
        try:
            with (
                patch("ddgs.DDGS", return_value=Provider()) as factory,
                patch("search._TIMEOUT", 0.03),
            ):
                self.assertEqual(search.search("天水"), [])
                self.assertEqual(factory.call_count, 2)
            self.assertLess(time.monotonic() - started, 0.25)
        finally:
            release.set()

    def test_transient_failure_then_success(self):
        import search

        class Provider:
            def text(self, query, **kwargs):
                return [{"title": "恢复", "href": "https://example.org", "body": "结果"}]

        with patch("ddgs.DDGS", side_effect=[TimeoutError("slow"), Provider()]) as factory:
            self.assertEqual(search.search("天水")[0]["title"], "恢复")
        self.assertEqual(factory.call_count, 2)

    def test_invalid_inputs_do_not_touch_provider(self):
        import search

        with patch("ddgs.DDGS", side_effect=AssertionError("network forbidden")):
            self.assertEqual(search.search(""), [])
            self.assertEqual(search.search("天水", 0), [])
            self.assertEqual(search.search("天水", True), [])

    def test_search_module_exists(self):
        self.assertIsNotNone(importlib.util.find_spec("search"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
