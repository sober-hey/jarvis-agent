"""model_intel_sources：离线解析真样本 / 归一化口径 / 抓取安全边界 / 来源互不牵连。

样本来自 2026-10-30 在阿里云服务器上的真实响应，放在 ``testdata/model_intel/``，
``manifest.json`` 记了每个样本的原始地址、原始字节数与 sha256、以及做了哪些裁剪。
测试全程不联网：HTTP 与新闻检索都注入假函数。
"""

from __future__ import annotations

import json
import signal
import socket
import threading
import time
import unittest
import unittest.mock
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Generator

import company_policy
import model_intel_sources as mis

DATA = Path(__file__).parent / "testdata" / "model_intel"
FETCHED_AT = "2026-10-30T04:31:00+00:00"

LIVEBENCH_URL = (
    "https://cdn.jsdelivr.net/gh/LiveBench/livebench.github.io@main/public/table_2026_06_25.csv"
)
JSDELIVR_LISTING = (
    "https://data.jsdelivr.com/v1/packages/gh/LiveBench/livebench.github.io@main?structure=flat"
)

FIXTURES = {
    "https://openrouter.ai/api/v1/models": "openrouter_models.json",
    "https://artificialanalysis.ai/leaderboards/models": "artificialanalysis_leaderboard.html",
    "https://www.swebench.com/": "swebench_leaderboard.html",
    "https://aider.chat/docs/leaderboards/": "aider_polyglot.html",
    JSDELIVR_LISTING: "jsdelivr_livebench_listing.json",
    LIVEBENCH_URL: "livebench_table_2026_06_25.csv",
    "https://api-docs.deepseek.com/zh-cn/quick_start/pricing": "deepseek_pricing.html",
    "https://platform.minimax.cn/docs/pricing/overview": "minimax_pricing.html",
}


def sample(name: str) -> str:
    return (DATA / name).read_text(encoding="utf-8")


def fake_fetch(url: str) -> str:
    if url not in FIXTURES:
        raise AssertionError(f"测试里没有为这个地址准备样本: {url}")
    return sample(FIXTURES[url])


def news_rows() -> list[dict]:
    return json.loads(sample("search_news.json"))


def parse(source: str, body: Any, url: str | None = None):
    entry = next(item for item in mis.SOURCES if item.name == source)
    return entry.parse(body, url=url or entry.url, fetched_at=FETCHED_AT)


class _FakeResponse:
    """最小响应替身：只需要 status/headers/read/上下文管理器。

    ``read(n)`` 必须像真文件对象那样前进游标、末尾返回 ``b""``——否则分块读会永远读不完。
    """

    def __init__(self, body: bytes, content_type: str = "text/html; charset=utf-8", *,
                 status: int = 200, headers: dict[str, str] | None = None) -> None:
        self._body = body
        self._pos = 0
        self.status = status
        self.headers = {"content-type": content_type}
        if headers:
            self.headers.update({key.lower(): value for key, value in headers.items()})

    def read(self, amount: int | None = None) -> bytes:
        if amount is None:
            chunk = self._body[self._pos:]
        else:
            chunk = self._body[self._pos:self._pos + amount]
        self._pos += len(chunk)
        return chunk

    def close(self) -> None:
        self._pos = len(self._body)

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def redirect(url: str, location: str, code: int = 302) -> _FakeResponse:
    """假 3xx：``http_fetch`` 自己看 status/Location，不再依赖 urllib 抛 HTTPError。"""
    return _FakeResponse(b"", status=code, headers={"location": location})


class _ScriptedSocket:
    """按脚本回字节的假 socket：跑**真实**的 ``_SocketResponse`` 解析路径，但不联网。"""

    def __init__(self, payload: bytes, *, chunk: int | None = None) -> None:
        self._payload = payload
        self._pos = 0
        self._chunk = chunk
        self.sent = b""
        self.timeouts: list[float] = []
        self.closed = False

    def settimeout(self, value: float) -> None:
        self.timeouts.append(value)

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def recv(self, amount: int) -> bytes:
        if self._pos >= len(self._payload):
            return b""
        size = amount if self._chunk is None else min(amount, self._chunk)
        piece = self._payload[self._pos:self._pos + size]
        self._pos += len(piece)
        return piece

    def close(self) -> None:
        self.closed = True


class _DripServer:
    """真实的 127.0.0.1 TCP 服务器：秒滴 1 字节，证明期限在**真 socket** 上也是硬的。

    旧实现的坑就在这里：``HTTPResponse.read(65536)`` 为了填满缓冲会反复读，只要对端每次
    在 socket 超时前滴一个字节，这一次 read 就能把总期限拖成任意长。
    """

    def __init__(self, head: bytes, body: bytes = b"", *, delay: float = 1.0,
                 burst: int = 16) -> None:
        self._head = head
        self._body = body
        self._delay = delay
        self._burst = burst
        self._stopped = threading.Event()
        self._listener = socket.socket()
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(1)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    @property
    def port(self) -> int:
        return self._listener.getsockname()[1]

    def _serve(self) -> None:
        try:
            connection, _ = self._listener.accept()
        except OSError:
            return
        with connection:
            try:
                pieces = (self._head, self._body)
                for index, piece in enumerate(pieces):
                    burst = self._burst if index == 0 else 0
                    if burst:
                        connection.sendall(piece[:burst])
                    for offset in range(burst, len(piece)):
                        if self._stopped.is_set():
                            return
                        connection.sendall(piece[offset:offset + 1])
                        time.sleep(self._delay)
            except OSError:
                return

    def close(self) -> None:
        self._stopped.set()
        try:
            self._listener.close()
        except OSError:
            pass


@contextmanager
def _alarm(seconds: float) -> Generator[None, None, None]:
    """给「不可信输入的解析/读取」加一个硬闹钟。

    回归时旧实现不是「慢一点」而是「永远不返回」（平方级扫描 / 缓冲 read 无限等待），
    没有闹钟的话测试会一直挂着、看不出红。超时抛 :class:`TimeoutError` → 用例直接失败。
    """
    def handler(signum: int, frame: Any) -> None:
        raise TimeoutError(f"exceeded {seconds:.1f}s")

    previous = signal.signal(signal.SIGALRM, handler)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@contextmanager
def fake_network(response: Any = None, *, side_effect: Any = None,
                 addresses: tuple[str, ...] = ("93.184.216.34",)) -> Generator[None, None, None]:
    """把 DNS 与出网口都换掉：测试永远不解析真实域名、不连外网。

    ``_open_response`` 收到的是 :class:`mis._Hop`；断言 ``hop.addresses`` 就能证明
    「建连只用了校验过的 IP」，而不是原 hostname。
    """
    with unittest.mock.patch.object(mis, "_host_addresses", return_value=tuple(addresses)):
        if side_effect is not None:
            with unittest.mock.patch.object(mis, "_open_response", side_effect=side_effect):
                yield
        else:
            with unittest.mock.patch.object(mis, "_open_response", return_value=response):
                yield


# ---------------------------------------------------------------------------
# 适配器：真样本离线解析
# ---------------------------------------------------------------------------

class AdapterSampleTests(unittest.TestCase):
    def test_openrouter_prices_context_and_key(self) -> None:
        rows = parse("openrouter_models", sample("openrouter_models.json"))
        self.assertEqual(len(rows), 9)  # 3 个模型 × (输入价/输出价/上下文)
        by_key: dict[str, dict[str, mis.Observation]] = {}
        for row in rows:
            by_key.setdefault(row.model_key, {})[row.metric] = row
        particle = by_key["particle-1"]
        self.assertAlmostEqual(particle["price_in_per_mtok"].value, 0.25)
        self.assertAlmostEqual(particle["price_out_per_mtok"].value, 1.0)
        self.assertEqual(particle["price_in_per_mtok"].unit, "USD/Mtok")
        self.assertEqual(particle["context_tokens"].value, 1048576)
        self.assertEqual(particle["price_in_per_mtok"].published_at, "2026-10-28")
        self.assertIn("vision", particle["context_tokens"].category)
        # model_name 保原文（带 provider 前缀），model_key 去掉前缀
        self.assertTrue(particle["price_in_per_mtok"].model_name.startswith("Particle AI:"))
        self.assertNotIn("/", particle["price_in_per_mtok"].model_key)

    def test_artificial_analysis_index_rank_and_speed(self) -> None:
        rows = parse("artificial_analysis", sample("artificialanalysis_leaderboard.html"))
        indexed = [row for row in rows if row.metric == "intelligence_index"]
        self.assertGreaterEqual(len(indexed), 3)
        self.assertEqual(sorted(row.rank for row in indexed), list(range(1, len(indexed) + 1)))
        # 排序：名次与数值方向一致
        ordered = sorted(indexed, key=lambda row: row.rank)
        self.assertGreaterEqual(ordered[0].value, ordered[-1].value)
        metrics = {row.metric for row in rows}
        self.assertTrue({"price_in_per_mtok", "price_out_per_mtok", "tokens_per_s",
                         "context_tokens"} <= metrics)
        reasoning = [row for row in rows if "reasoning" in row.category]
        self.assertTrue(reasoning, "AA 的 isReasoning 模型应带 reasoning 类别")
        self.assertTrue(all(row.published_at is None for row in rows), "AA 页面不给日期，不猜")

    def test_artificial_analysis_extracts_from_raw_chunks_with_escaped_quotes(self) -> None:
        # 样本是 RSC 分片（内部引号被转义）：解析器必须先还原再扫数组
        body = sample("artificialanalysis_leaderboard.html")
        self.assertIn('self.__next_f.push([1,"', body)
        self.assertEqual(len(parse("artificial_analysis", body)), 16)

    def test_swebench_rows_dates_and_rank(self) -> None:
        rows = parse("swebench", sample("swebench_leaderboard.html"))
        self.assertEqual(len(rows), 3)
        self.assertEqual([row.rank for row in rows], [1, 2, 3])
        self.assertEqual({row.published_at for row in rows}, {"2026-02-13"})
        self.assertTrue(all(row.metric == "swe_bench_pct" for row in rows))
        self.assertEqual(rows[0].value, 72.7)
        self.assertTrue(all("coding" in row.category for row in rows))
        self.assertIn("Multilingual", rows[0].raw_excerpt)

    def test_swebench_missing_script_is_rejected_not_raised_upstream(self) -> None:
        with self.assertRaises(ValueError):
            parse("swebench", "<html><body>no data</body></html>")

    def test_aider_percent_dates_and_command_key(self) -> None:
        rows = parse("aider_polyglot", sample("aider_polyglot.html"))
        # 样本 3 行里 gpt-5 有 high/medium 两档：按分数降序只留最好那条 → 2 条
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].model_name, "gpt-5 (high)")
        self.assertEqual(rows[0].model_key, "gpt-5")  # 取自 --model 参数，去掉档位后缀
        self.assertEqual(rows[0].value, 88.0)
        self.assertEqual([row.rank for row in rows], [1, 2])
        self.assertEqual(rows[0].published_at, "2025-08-23")  # details 行里的 Dirname
        self.assertEqual(rows[1].model_key, "o3-pro")
        self.assertTrue(all(row.category == ("coding",) for row in rows))

    def test_aider_key_hint_takes_only_the_model_token(self) -> None:
        # 命令后面常跟别的参数：以前整段 split 会把 "--edit-format whole" 拼进模型名
        html = (
            '<table><tr id="main-row-0"><td><span>gpt-5</span></td><td><span>88.0</span></td>'
            '<td><code>aider --model openai/gpt-5 --edit-format whole --threads 4</code></td></tr>'
            '<tr id="main-row-1"><td><span>o3-pro</span></td><td><span>70.0</span></td>'
            '<td><code>aider --model="o3-pro"</code></td></tr></table>'
        )
        rows = parse("aider_polyglot", html)
        self.assertEqual([row.model_key for row in rows], ["gpt-5", "o3-pro"])

    def test_livebench_categories_and_run_date(self) -> None:
        rows = parse("livebench", sample("livebench_table_2026_06_25.csv"), url=LIVEBENCH_URL)
        self.assertEqual(len(rows), 16)  # 4 个模型 × (总分 + 3 个类别)
        self.assertEqual({row.published_at for row in rows}, {"2026-06-25"})
        self.assertTrue(all(0.0 <= row.value <= 100.0 for row in rows))
        categories = {row.category for row in rows if row.metric == "livebench_pct"}
        self.assertEqual(categories, {("chat",), ("coding",), ("reasoning",)})
        overall = [row for row in rows if row.metric == "livebench_overall_pct"]
        self.assertEqual(overall[0].rank, 1)
        self.assertGreaterEqual(overall[0].value, overall[-1].value)
        declared = next(item for item in mis.SOURCES if item.name == "livebench").categories
        emitted = {cat for row in rows for cat in row.category}
        self.assertEqual(emitted, set(declared), "来源声明的类别必须正好是它真会产出的类别")

    def test_livebench_resolver_picks_newest_csv(self) -> None:
        url = mis._resolve_livebench(fake_fetch)  # noqa: SLF001 - 解析器内部契约
        self.assertEqual(url, LIVEBENCH_URL)

    def test_deepseek_official_prices_in_cny(self) -> None:
        rows = parse("deepseek_pricing", sample("deepseek_pricing.html"))
        self.assertEqual(len(rows), 4)
        values = {(row.model_key, row.metric): row.value for row in rows}
        self.assertEqual(values[("deepseek-flash", "price_in_per_mtok")], 2.0)
        self.assertEqual(values[("deepseek-flash", "price_out_per_mtok")], 8.0)
        self.assertEqual(values[("deepseek-v4-pro", "price_in_per_mtok")], 9.0)
        self.assertEqual(values[("deepseek-v4-pro", "price_out_per_mtok")], 27.0)
        self.assertTrue(all(row.unit == "CNY/Mtok" for row in rows))

    def test_minimax_official_prices_skip_tier_rows(self) -> None:
        rows = parse("minimax_pricing", sample("minimax_pricing.html"))
        names = {row.model_name for row in rows}
        self.assertEqual(names, {"MiniMax-M3.1-Flash", "MiniMax-M3"})
        self.assertFalse([name for name in names if ">" in name or "≤" in name])
        values = {(row.model_key, row.metric): row.value for row in rows}
        self.assertEqual(len(values), len(rows), "同一模型同一指标只能有一条，避免两条互相打架的价格")
        self.assertEqual(values[("minimax-m3", "price_in_per_mtok")], 4.2)
        self.assertEqual(values[("minimax-m3", "price_out_per_mtok")], 16.8)
        self.assertTrue(all(row.unit == "CNY/Mtok" for row in rows))

    def test_minimax_price_cells_are_whole_number_tokens(self) -> None:
        # 红队 r13：旧正则会把 1e-3 截成 3、把 -4.20 读成 4.20、把 abc12 读成 12。
        self.assertEqual(mis._price_tokens("4.20  2.10"), [4.2, 2.1])  # noqa: SLF001
        self.assertEqual(mis._price_tokens("1e-3"), [0.001])  # noqa: SLF001
        self.assertEqual(mis._price_tokens("-4.20"), [-4.2])  # noqa: SLF001
        self.assertEqual(mis._price_tokens("abc12"), [])  # noqa: SLF001
        self.assertEqual(mis._price_tokens("4.20元/百万 tokens"), [4.2])  # noqa: SLF001
        self.assertEqual(mis._price_tokens("¥5.80"), [5.8])  # noqa: SLF001 — 官网有带币种的单元格

    def test_minimax_negative_price_is_dropped_not_made_positive(self) -> None:
        body = (
            "<table><tr><td>模型</td><td>输入价格 元/百万 tokens</td>"
            "<td>输出价格 元/百万 tokens</td></tr>"
            "<tr><td>MiniMax-M9</td><td>-4.20</td><td>16.80</td></tr></table>"
        )
        rows = parse("minimax_pricing", body)
        metrics = {row.metric: row.value for row in rows if row is not None}
        self.assertNotIn("price_in_per_mtok", metrics, "负价格不能被当成 4.20")
        self.assertEqual(metrics["price_out_per_mtok"], 16.8)

    def test_json_adapter_row_limit_is_reported(self) -> None:
        rows = [
            {"id": f"vendor/model-{index}", "name": f"model-{index}",
             "pricing": {"prompt": "0.001", "completion": "0.002"}}
            for index in range(4)
        ]
        body = json.dumps({"data": rows})
        with unittest.mock.patch.object(mis, "MAX_SOURCE_ROWS", 2):
            result = mis.collect(
                sources=["openrouter_models"], fetch=lambda _url: body, now=FETCHED_AT
            )
        status = result["source_status"]["openrouter_models"]
        self.assertEqual(status["status"], "ok")
        self.assertEqual(status["count"], 4)
        self.assertTrue(any("row limit 2" in item for item in status["dropped_examples"]))

    def test_json_adapter_observation_limit_is_reported(self) -> None:
        rows = [
            {"id": f"vendor/model-{index}", "name": f"model-{index}",
             "pricing": {"prompt": "0.001", "completion": "0.002"}}
            for index in range(4)
        ]
        body = json.dumps({"data": rows})
        with unittest.mock.patch.object(mis, "MAX_SOURCE_OBSERVATIONS", 3):
            result = mis.collect(
                sources=["openrouter_models"], fetch=lambda _url: body, now=FETCHED_AT
            )
        status = result["source_status"]["openrouter_models"]
        self.assertEqual(status["count"], 3)
        self.assertTrue(any("observation limit 3" in item for item in status["dropped_examples"]))

    def test_json_rejects_non_string_object_keys_before_decoding_them(self) -> None:
        original = json.JSONDecoder.raw_decode
        decoded_at: list[str] = []

        def guarded(decoder: Any, source: str, index: int = 0) -> tuple[Any, int]:
            decoded_at.append(source[index])
            return original(decoder, source, index)

        with unittest.mock.patch.object(json.JSONDecoder, "raw_decode", guarded):
            with self.assertRaises(ValueError):
                mis._bounded_json_value('{[["x"]]:0}', 0, [0])  # noqa: SLF001
        self.assertEqual(decoded_at, [], "non-string key was decoded before rejection")

    def test_json_key_scan_respects_array_end_limit(self) -> None:
        text = '{"key":0}'
        with self.assertRaises(ValueError):
            mis._bounded_json_value(text, 0, [0], end_limit=4)  # noqa: SLF001

    def test_json_key_length_is_limited_and_reported(self) -> None:
        notes = mis._ParseNotes()  # noqa: SLF001
        token = mis._PARSE_NOTES.set(notes)  # noqa: SLF001
        try:
            with unittest.mock.patch.object(mis, "MAX_JSON_KEY_LENGTH", 4, create=True):
                with self.assertRaises(ValueError):
                    mis._bounded_json_value('{"abcde":0}', 0, [0])  # noqa: SLF001
        finally:
            mis._PARSE_NOTES.reset(token)  # noqa: SLF001
        self.assertTrue(any("key length limit 4" in item for item in notes.dropped))

    def test_json_limits_stop_before_decoding_tail_values(self) -> None:
        nested = '[{"a":0},9,' + ",".join("1" for _ in range(1000)) + "]"
        scalars = "[9," + ",".join("1" for _ in range(1000)) + "]"
        original = json.JSONDecoder.raw_decode
        for limit_name, sample, expected, tail_index in (
            ("MAX_SOURCE_ROWS", nested, [{"a": 0}], nested.index("9,") + 2),
            ("MAX_JSON_VALUES", scalars, [9], scalars.index("1,")),
        ):
            def guarded(decoder: Any, source: str, index: int = 0) -> tuple[Any, int]:
                if index >= tail_index:
                    raise AssertionError("decoder reached values after the configured limit")
                return original(decoder, source, index)

            with self.subTest(limit=limit_name), \
                    unittest.mock.patch.object(mis, limit_name, 1), \
                    unittest.mock.patch.object(json.JSONDecoder, "raw_decode", guarded):
                value, end = mis._bounded_json_value(  # noqa: SLF001
                    sample, 0, [0], truncated=[False]
                )
                self.assertEqual(value, expected)
                self.assertEqual(end, len(sample))

    def test_json_row_limit_does_not_validate_malformed_tail(self) -> None:
        row = json.dumps({
            "id": "vendor/model-1", "name": "model-1",
            "pricing": {"prompt": "0.001", "completion": "0.002"},
        })
        body = '{"data":[' + row + ',{"id":"broken",},{}]}'
        with unittest.mock.patch.object(mis, "MAX_SOURCE_ROWS", 1):
            result = mis.collect(
                sources=["openrouter_models"], fetch=lambda _url: body, now=FETCHED_AT
            )
        status = result["source_status"]["openrouter_models"]
        self.assertEqual(status["status"], "ok", status)
        self.assertTrue(any("row limit 1" in item for item in status["dropped_examples"]))

    def test_livebench_observation_limit_is_shared_across_repeated_parses(self) -> None:
        body = "model,code_completion\nmodel-a,70\n"

        def fetch(url: str) -> str:
            if url == JSDELIVR_LISTING:
                return json.dumps({"files": [{"name": "/public/table_2026_06_25.csv"}]})
            return body

        with unittest.mock.patch.object(mis, "MAX_SOURCE_OBSERVATIONS", 1):
            result = mis.collect(
                sources=["livebench", "livebench"], fetch=fetch, now=FETCHED_AT
            )
        self.assertEqual(len(result["observations"]), 1)
        self.assertTrue(any(
            "observation limit 1" in item
            for item in result["source_status"]["livebench"].get("dropped_examples", [])
        ))

    def test_scan_array_rejects_decoder_end_past_scanned_boundary(self) -> None:
        text = '"initialModels":[[]]'

        def too_far(
            source: str, index: int, budget: list[int], depth: int = 0,
            truncated: list[bool] | None = None, end_limit: int | None = None,
        ) -> tuple[list[Any], int]:
            return [], source.rfind("]") + 2

        with unittest.mock.patch.object(mis, "_bounded_json_value", too_far):  # noqa: SLF001
            with self.assertRaises(ValueError):
                mis._scan_array(text, '"initialModels":')  # noqa: SLF001

    def test_livebench_csv_unclosed_quote_is_byte_bounded_and_reported(self) -> None:
        notes = mis._ParseNotes()  # noqa: SLF001
        token = mis._PARSE_NOTES.set(notes)  # noqa: SLF001
        try:
            with unittest.mock.patch.object(mis, "MAX_CSV_BODY_BYTES", 32):
                bounded = mis._bounded_csv_body('model,score\n"' + "x" * 1000)  # noqa: SLF001
        finally:
            mis._PARSE_NOTES.reset(token)  # noqa: SLF001
        self.assertLessEqual(len(bounded.encode("utf-8")), 32)
        self.assertTrue(any("body byte limit 32" in item for item in notes.dropped))

    def test_livebench_csv_buffer_stops_at_row_limit(self) -> None:
        body = "model,code_completion\nmodel-a,70\n" + "model-over,60\n" * 20_000
        captured: list[str] = []
        string_io = mis.io.StringIO

        def record_input(value: str | None = None):
            if value is not None:
                captured.append(value)
                return string_io(value)
            return string_io()

        with unittest.mock.patch.object(mis, "MAX_SOURCE_ROWS", 1), \
                unittest.mock.patch.object(mis.io, "StringIO", side_effect=record_input):
            rows = parse("livebench", body, url=LIVEBENCH_URL)
        self.assertEqual({row.model_name for row in rows}, {"model-a"})
        self.assertLess(len(captured[0]), len(body) // 100)

    def test_livebench_csv_row_limit_is_reported(self) -> None:
        body = (
            "model,code_completion\n"
            "model-a,70\nmodel-b,60\nmodel-c,50\n"
        )
        def fetch(url: str) -> str:
            if url == JSDELIVR_LISTING:
                return json.dumps({"files": [{"name": "/public/table_2026_06_25.csv"}]})
            return body

        with unittest.mock.patch.object(mis, "MAX_SOURCE_ROWS", 2):
            result = mis.collect(
                sources=["livebench"], fetch=fetch, now=FETCHED_AT
            )
        status = result["source_status"]["livebench"]
        self.assertEqual(status["status"], "ok", status)
        self.assertEqual(status["count"], 4)
        self.assertTrue(any("row limit 2" in item for item in status["dropped_examples"]))

    def test_livebench_csv_column_limit_is_reported(self) -> None:
        body = "model,code_completion,code_generation\nmodel-a,70,60\n"

        def fetch(url: str) -> str:
            if url == JSDELIVR_LISTING:
                return json.dumps({"files": [{"name": "/public/table_2026_06_25.csv"}]})
            return body

        with unittest.mock.patch.object(mis, "MAX_CSV_COLUMNS", 2):
            result = mis.collect(
                sources=["livebench"], fetch=fetch, now=FETCHED_AT
            )
        status = result["source_status"]["livebench"]
        self.assertEqual(status["count"], 2)
        self.assertTrue(any("column limit 2" in item for item in status["dropped_examples"]))

    def test_livebench_csv_observation_limit_is_reported(self) -> None:
        body = "model,code_completion\nmodel-a,70\n"

        def fetch(url: str) -> str:
            if url == JSDELIVR_LISTING:
                return json.dumps({"files": [{"name": "/public/table_2026_06_25.csv"}]})
            return body

        with unittest.mock.patch.object(mis, "MAX_SOURCE_OBSERVATIONS", 1):
            result = mis.collect(
                sources=["livebench"], fetch=fetch, now=FETCHED_AT
            )
        status = result["source_status"]["livebench"]
        self.assertEqual(status["count"], 1)
        self.assertTrue(any("observation limit 1" in item for item in status["dropped_examples"]))

    def test_livebench_out_of_range_tasks_never_enter_the_average(self) -> None:
        # 红队 r13：200 与 -100 曾在聚合后才被拦，能互相抵消成合法的 50。
        cancelled = parse("livebench", "model,code_completion,code_generation\nevil,200,-100\n",
                          url=LIVEBENCH_URL)
        self.assertEqual(cancelled, [], "全部任务越界时不该产出任何记录")
        partial = parse("livebench", "model,code_completion,code_generation\nevil,50,200\n",
                        url=LIVEBENCH_URL)
        overall = [row for row in partial if row.metric == "livebench_overall_pct"]
        self.assertEqual([row.value for row in overall], [50.0], "越界任务不参与均值")

    def test_livebench_unknown_task_columns_are_ignored(self) -> None:
        rows = parse("livebench", "model,code_completion,brand_new_task\nevil,60,999\n",
                     url=LIVEBENCH_URL)
        overall = [row for row in rows if row.metric == "livebench_overall_pct"]
        self.assertEqual([row.value for row in overall], [60.0])

    def test_news_mentions_carry_date_and_source_link(self) -> None:
        rows = parse("model_news", news_rows())
        self.assertTrue(rows)
        self.assertTrue(all(row.metric == "news_mention" for row in rows))
        self.assertTrue(all(row.category for row in rows))
        self.assertTrue(any(row.published_at for row in rows), "360 搜索结果摘要里带日期")
        self.assertTrue(any("http" in row.raw_excerpt for row in rows), "raw_excerpt 保留来源链接")
        self.assertTrue(all(len(row.raw_excerpt) <= mis.MAX_EXCERPT_CHARS for row in rows))

    def test_news_rejects_non_list(self) -> None:
        with self.assertRaises(ValueError):
            parse("model_news", {"title": "x"})

    def test_news_date_only_from_leading_text(self) -> None:
        rows = [
            {"title": "Qwen 榜单", "snippet": "2026-06-15 - 站点名", "url": "https://example.com/a"},
            {"title": "复盘",
             "snippet": "这篇文章复盘了过去一年里每次调价的时间点，以及与 Qwen、GLM、DeepSeek 各系列的横向对比，其中 2025-12-31 那版最典型",
             "url": "u"},
            # 标题里有日期、摘要没有 → 不再回退拿标题（红队 r13）
            {"title": "Qwen 复盘 2025-12-31 那次发布会", "snippet": "正文没有任何日期前缀", "url": "u"},
            # 摘要以日期开头但没有分隔符（「2026年6月15日 发布了…」是正文，不是发布日期前缀）
            {"title": "Qwen 动态", "snippet": "2026年6月15日 发布了新模型", "url": "u"},
        ]
        parsed = parse("model_news", rows)
        self.assertEqual(len(parsed), 4)
        self.assertEqual(parsed[0].published_at, "2026-06-15")
        self.assertIsNone(parsed[1].published_at, "正文中间的日期不是发布日期，宁可不给")
        self.assertIsNone(parsed[2].published_at, "标题里的日期不是发布日期，不再回退")
        self.assertIsNone(parsed[3].published_at, "没有分隔符的日期前缀不算发布日期")


# ---------------------------------------------------------------------------
# 归一化与记录约束
# ---------------------------------------------------------------------------

class NormalisationTests(unittest.TestCase):
    CASES = (
        "openai/gpt-5.6",
        "Claude Sonnet 5.5",
        "deepseek_v4_flash",
        "jarvis-deepseek/deepseek-chat",
        "Qwen2.5_Max",
        "  GLM-5.3  ",
        "",
    )

    def test_model_key_is_company_policy_key(self) -> None:
        for value in self.CASES:
            with self.subTest(value=value):
                self.assertEqual(mis.model_key(value), company_policy._model_key(value))  # noqa: SLF001

    def test_model_key_examples(self) -> None:
        self.assertEqual(mis.model_key("openai/gpt-5.6"), "gpt-5.6")
        self.assertEqual(mis.model_key("Claude Sonnet 5.5"), "claude-sonnet-5.5")
        self.assertEqual(mis.model_key("deepseek_v4_flash"), "deepseek-v4-flash")
        self.assertEqual(mis.model_key(""), "")

    def test_model_key_keeps_variant_suffix_distinct(self) -> None:
        # “provider:variant” 里的 :batch/:free 是同一模型的变体，不是命名空间前缀：
        # 以前 rpartition(":") 会把 openai/gpt-5:batch 削成 "batch"，把所有变体撞成一个键。
        self.assertEqual(mis.model_key("openai/gpt-5:batch"), "gpt-5-batch")
        self.assertEqual(mis.model_key("openai/gpt-5:free"), "gpt-5-free")
        self.assertNotEqual(mis.model_key("gpt-5:batch"), mis.model_key("gpt-5"))
        self.assertNotEqual(mis.model_key("gpt-5:batch"), "batch")
        # provider 前缀（冒号命名空间）仍然要剥掉
        self.assertEqual(mis.model_key("dashscope:GLM-5.3"), "glm-5.3")
        self.assertEqual(mis.model_key("DashScope:Qwen3_8-Flash"), "qwen3-8-flash")

    def test_source_categories_are_known(self) -> None:
        for source in mis.SOURCES:
            with self.subTest(source=source.name):
                self.assertTrue(source.categories, f"{source.name} 没声明类别")
                self.assertLessEqual(source.categories, mis.CATEGORY_SET,
                                     f"{source.name} 声明了未知类别")

    def test_date_shapes(self) -> None:
        self.assertEqual(mis._date(20251217), "2025-12-17")  # noqa: SLF001
        self.assertEqual(mis._date("2026-02-13"), "2026-02-13")  # noqa: SLF001
        self.assertEqual(mis._date("2026年6月15日 - 太平洋科技"), "2026-06-15")  # noqa: SLF001
        self.assertEqual(mis._date(1793207893), "2026-10-28")  # noqa: SLF001
        self.assertIsNone(mis._date("没有日期"))  # noqa: SLF001
        self.assertIsNone(mis._date(None))  # noqa: SLF001

    def test_excerpt_strips_control_chars_and_truncates(self) -> None:
        text = "a\x00b\x1fc\n\t" + "x" * 500
        cleaned = mis._excerpt(text)  # noqa: SLF001
        self.assertNotIn("\x00", cleaned)
        self.assertNotIn("\x1f", cleaned)
        self.assertNotIn("\n", cleaned)
        self.assertEqual(len(cleaned), mis.MAX_EXCERPT_CHARS)

    def test_excerpt_strips_ansi_escapes(self) -> None:
        self.assertEqual(mis._excerpt("\x1b[31m价格\x1b[0m 4元"), "价格 4元")  # noqa: SLF001

    def test_model_name_and_key_hint_are_sanitised(self) -> None:
        # 来源给的名字会进 model_name/model_key 与下游日志：NUL/ESC 必须洗掉，不能换空格留残渣
        row = mis._obs("s", "https://openrouter.ai/x", FETCHED_AT,  # noqa: SLF001
                       model_name="gpt\x00-5\x1b[31m", key_hint="openai/gpt\x00-5",
                       category=("chat",), metric="context_tokens", value=1024, unit="tokens")
        assert row is not None
        self.assertEqual(row.model_name, "gpt-5")
        self.assertEqual(row.model_key, "gpt-5")
        long_name = mis._obs("s", "https://openrouter.ai/x", FETCHED_AT,  # noqa: SLF001
                             model_name="m" * 900, category=("chat",),
                             metric="context_tokens", value=1, unit="tokens")
        assert long_name is not None
        self.assertEqual(len(long_name.model_name), mis.MAX_MODEL_NAME_CHARS)

    def test_observation_rejects_unknown_metric_and_category(self) -> None:
        kwargs = dict(source="s", url="https://openrouter.ai/x", fetched_at=FETCHED_AT,
                      published_at=None, model_name="m", model_key="m", category=("chat",),
                      metric="price_in_per_mtok", value=1.0, unit="USD/Mtok")
        mis.Observation(**kwargs)  # 正常值不报错
        with self.assertRaises(ValueError):
            mis.Observation(**{**kwargs, "metric": "invented_metric"})
        with self.assertRaises(ValueError):
            mis.Observation(**{**kwargs, "category": ("quantum",)})
        with self.assertRaises(ValueError):
            mis.Observation(**{**kwargs, "model_key": ""})

    def test_as_dict_shape_is_stable(self) -> None:
        row = parse("swebench", sample("swebench_leaderboard.html"))[0]
        payload = row.as_dict()
        self.assertEqual(
            set(payload),
            {"source", "url", "fetched_at", "published_at", "model_name", "model_key",
             "category", "metric", "value", "unit", "rank", "raw_excerpt"},
        )
        self.assertIsInstance(payload["category"], list)
        json.dumps(payload)  # 可 JSON 化


# ---------------------------------------------------------------------------
# 抓取安全边界
# ---------------------------------------------------------------------------

class FetchGuardTests(unittest.TestCase):
    def test_non_https_is_blocked(self) -> None:
        with self.assertRaises(mis.FetchError) as caught:
            mis._check_url("http://openrouter.ai/api/v1/models")  # noqa: SLF001
        self.assertTrue(caught.exception.blocked)
        self.assertIn("only https", caught.exception.reason)

    def test_host_outside_allowlist_is_blocked(self) -> None:
        for url in ("https://evil.example.com/x",
                    "https://openrouter.ai.evil.com/x",
                    "https://lmarena.ai/leaderboard/text",  # 真实存在但未放行
                    "file:///etc/passwd"):
            with self.subTest(url=url), self.assertRaises(mis.FetchError) as caught:
                mis._check_url(url)  # noqa: SLF001
            self.assertTrue(caught.exception.blocked)

    def test_credentials_or_odd_ports_are_blocked(self) -> None:
        for url in ("https://user:pass@openrouter.ai/api/v1/models",
                    "https://openrouter.ai:22/api/v1/models",
                    "https://openrouter.ai:8443/api/v1/models"):
            with self.subTest(url=url), self.assertRaises(mis.FetchError) as caught:
                mis._check_url(url)  # noqa: SLF001
            self.assertTrue(caught.exception.blocked)

    def test_allowlisted_hosts_and_subdomains_pass(self) -> None:
        for url in ("https://openrouter.ai/api/v1/models",
                    "https://www.swebench.com/",
                    "https://cdn.jsdelivr.net/gh/a/b.csv",
                    "https://OPENROUTER.AI/api/v1/models",
                    "https://openrouter.ai:443/api/v1/models"):
            with self.subTest(url=url):
                self.assertEqual(mis._check_url(url), url)  # noqa: SLF001

    def test_body_over_limit_is_rejected(self) -> None:
        oversized = _FakeResponse(b"x" * (mis.MAX_BODY_BYTES + 1))
        with fake_network(oversized):
            with self.assertRaises(mis.FetchError) as caught:
                mis.http_fetch("https://openrouter.ai/api/v1/models")
        self.assertIn("exceeds", caught.exception.reason)
        self.assertFalse(caught.exception.blocked)

    def test_timeout_is_reported_as_blocked(self) -> None:
        with fake_network(side_effect=TimeoutError("timed out")):
            with self.assertRaises(mis.FetchError) as caught:
                mis.http_fetch("https://openrouter.ai/api/v1/models")
        self.assertTrue(caught.exception.blocked)
        self.assertIn("network blocked", caught.exception.reason)

    def test_http_error_is_failed_not_blocked(self) -> None:
        response = _FakeResponse(b"", status=401)
        with fake_network(response):
            with self.assertRaises(mis.FetchError) as caught:
                mis.http_fetch("https://artificialanalysis.ai/api")
        self.assertFalse(caught.exception.blocked)
        self.assertIn("401", caught.exception.reason)

    def test_charset_is_respected(self) -> None:
        body = "价格".encode("gbk")
        response = _FakeResponse(body, "text/html; charset=gbk")
        with fake_network(response):
            self.assertEqual(mis.http_fetch("https://openrouter.ai/api/v1/models"), "价格")

    def test_unknown_charset_falls_back_to_utf8(self) -> None:
        # 未知编码名以前会让 decode 抛 LookupError；现在按 utf-8 兜住
        body = "价格".encode("utf-8")
        response = _FakeResponse(body, "text/html; charset=x-nonsense-codec")
        with fake_network(response):
            self.assertEqual(mis.http_fetch("https://openrouter.ai/api/v1/models"), "价格")

    def test_utf7_charset_is_ignored(self) -> None:
        # utf-7 能把 '+' 串解成内容；不在白名单里就按 utf-8 原样输出
        response = _FakeResponse(b"+AOkA6Q-", "text/html; charset=utf-7")
        with fake_network(response):
            self.assertEqual(mis.http_fetch("https://openrouter.ai/api/v1/models"), "+AOkA6Q-")


class RedirectGuardTests(unittest.TestCase):
    """每一跳都要重新过白名单 + 目标 IP；跳转不再交给 urllib 自动跟。"""

    def test_redirect_to_host_outside_allowlist_is_blocked(self) -> None:
        sent: list[str] = []

        def opener(hop: Any, *, deadline: float) -> Any:
            sent.append(hop.url)
            return redirect(hop.url, "https://169.254.169.254/latest/meta-data/")

        with fake_network(side_effect=opener):
            with self.assertRaises(mis.FetchError) as caught:
                mis.http_fetch("https://openrouter.ai/api/v1/models")
        self.assertTrue(caught.exception.blocked)
        self.assertIn("not allowlisted", caught.exception.reason)
        self.assertEqual(sent, ["https://openrouter.ai/api/v1/models"], "跳到白名单外时不许再发第二跳")

    def test_redirect_to_protocol_relative_metadata_is_blocked(self) -> None:
        def opener(hop: Any, *, deadline: float) -> Any:
            return redirect(hop.url, "//169.254.169.254/latest/meta-data/")

        with fake_network(side_effect=opener):
            with self.assertRaises(mis.FetchError) as caught:
                mis.http_fetch("https://openrouter.ai/api/v1/models")
        self.assertTrue(caught.exception.blocked)
        self.assertIn("not allowlisted", caught.exception.reason)

    def test_redirect_to_internal_ip_on_allowlisted_host_is_blocked(self) -> None:
        # 首跳公网；跳转目标主机仍白名单，但第二次解析变内网 → 拒（且不再发第二跳）
        answers = iter([("93.184.216.34",), ("100.100.100.200",)])
        sent: list[str] = []

        def opener(hop: Any, *, deadline: float) -> Any:
            sent.append(hop.url)
            return redirect(hop.url, "https://openrouter.ai/internal")

        with unittest.mock.patch.object(mis, "_host_addresses",
                                        side_effect=lambda host, port: next(answers)), \
             unittest.mock.patch.object(mis, "_open_response", side_effect=opener):
            with self.assertRaises(mis.FetchError) as caught:
                mis.http_fetch("https://openrouter.ai/api/v1/models")
        self.assertTrue(caught.exception.blocked)
        self.assertIn("address blocked", caught.exception.reason)
        self.assertEqual(sent, ["https://openrouter.ai/api/v1/models"])

    def test_redirect_within_allowlist_is_followed(self) -> None:
        seen: list[tuple[str, tuple[str, ...]]] = []

        def opener(hop: Any, *, deadline: float) -> Any:
            seen.append((hop.url, hop.addresses))
            if hop.url.endswith("/old"):
                return redirect(hop.url, "https://cdn.jsdelivr.net/new.csv")
            return _FakeResponse("ok".encode())

        with fake_network(side_effect=opener):
            self.assertEqual(mis.http_fetch("https://openrouter.ai/old"), "ok")
        self.assertEqual([url for url, _ in seen],
                         ["https://openrouter.ai/old", "https://cdn.jsdelivr.net/new.csv"])
        # 每一跳都只把已校验 IP 交给连接器
        self.assertEqual({addresses for _, addresses in seen}, {("93.184.216.34",)})

    def test_relative_redirect_stays_on_the_same_host(self) -> None:
        seen: list[str] = []

        def opener(hop: Any, *, deadline: float) -> Any:
            seen.append(hop.url)
            if hop.url.endswith("/old"):
                return redirect(hop.url, "/new")
            return _FakeResponse("ok".encode())

        with fake_network(side_effect=opener):
            self.assertEqual(mis.http_fetch("https://openrouter.ai/old"), "ok")
        self.assertEqual(seen, ["https://openrouter.ai/old", "https://openrouter.ai/new"])

    def test_redirect_chain_is_capped_at_three_hops(self) -> None:
        hops: list[str] = []

        def opener(hop: Any, *, deadline: float) -> Any:
            hops.append(hop.url)
            step = int(hop.url.rsplit("/", 1)[1])
            return redirect(hop.url, f"https://openrouter.ai/{step + 1}")

        with fake_network(side_effect=opener):
            with self.assertRaises(mis.FetchError) as caught:
                mis.http_fetch("https://openrouter.ai/0")
        self.assertTrue(caught.exception.blocked)
        self.assertIn("too many redirects", caught.exception.reason)
        self.assertEqual(len(hops), mis.MAX_REDIRECTS + 1)  # 首跳 + 3 次跟随，第 4 次拒

    def test_redirect_without_location_fails(self) -> None:
        response = _FakeResponse(b"", status=302)
        with fake_network(response):
            with self.assertRaises(mis.FetchError) as caught:
                mis.http_fetch("https://openrouter.ai/x")
        self.assertFalse(caught.exception.blocked)
        self.assertIn("302", caught.exception.reason)


class PinnedConnectionTests(unittest.TestCase):
    """DNS 重绑定：校验用的解析结果必须一路带到 TCP connect，绝不再按域名解析。"""

    def test_connect_uses_validated_ip(self) -> None:
        recorded: list[tuple[str, int]] = []

        def fake_create(address: tuple[str, int], timeout: Any = None,
                        source_address: Any = None) -> Any:
            recorded.append(address)
            raise OSError("stop before TLS")

        with unittest.mock.patch.object(mis.socket, "create_connection", side_effect=fake_create):
            connection = mis._PinnedHTTPSConnection(  # noqa: SLF001
                "openrouter.ai", address="93.184.216.34", timeout=5.0
            )
            with self.assertRaises(OSError):
                connection.connect()
        self.assertEqual(recorded, [("93.184.216.34", 443)], "TCP 必须连 IP，不许连域名")

    def test_tls_sni_and_cert_hostname_use_original_domain(self) -> None:
        seen: list[Any] = []

        class FakeSock:
            def getpeername(self) -> tuple[str, int]:
                return ("93.184.216.34", 443)

            def close(self) -> None:
                return None

        class FakeContext:
            def wrap_socket(self, sock: Any, server_hostname: Any = None) -> Any:
                seen.append(server_hostname)
                raise OSError("handshake skipped")

        with unittest.mock.patch.object(mis, "_TLS_CONTEXT", FakeContext()), \
             unittest.mock.patch.object(mis.socket, "create_connection",
                                        return_value=FakeSock()):
            connection = mis._PinnedHTTPSConnection(  # noqa: SLF001
                "openrouter.ai", address="93.184.216.34", timeout=5.0
            )
            with self.assertRaises(OSError):
                connection.connect()
        self.assertEqual(seen, ["openrouter.ai"])

    def test_connected_peer_must_match_pinned_ip(self) -> None:
        sock = unittest.mock.MagicMock()
        sock.getpeername.return_value = ("10.0.0.7", 443)
        connection = mis._PinnedHTTPSConnection(  # noqa: SLF001
            "openrouter.ai", address="93.184.216.34", timeout=5.0
        )
        with self.assertRaises(mis.FetchError) as caught:
            connection._assert_pinned_peer(sock)  # noqa: SLF001
        self.assertTrue(caught.exception.blocked)

    def test_dns_rebinding_after_validation_cannot_change_connect_target(self) -> None:
        calls: list[tuple[str, int]] = []

        def resolver(host: str, port: int) -> tuple[str, ...]:
            calls.append((host, port))
            # 第一次给公网，之后（如果还有第二次解析）就切内网——旧实现会中招
            return ("93.184.216.34",) if len(calls) == 1 else ("127.0.0.1",)

        hops: list[Any] = []

        def opener(hop: Any, *, deadline: float) -> Any:
            hops.append(hop)
            return _FakeResponse(b"ok")

        with unittest.mock.patch.object(mis, "_host_addresses", side_effect=resolver), \
             unittest.mock.patch.object(mis, "_open_response", side_effect=opener):
            self.assertEqual(mis.http_fetch("https://openrouter.ai/x"), "ok")
        self.assertEqual(len(calls), 1, "只解析一次；建连不再查 DNS")
        self.assertEqual(hops[0].addresses, ("93.184.216.34",))

    def test_mixed_public_and_internal_answers_block_the_whole_host(self) -> None:
        with fake_network(_FakeResponse(b"ok"), addresses=("93.184.216.34", "127.0.0.1")):
            with self.assertRaises(mis.FetchError) as caught:
                mis.http_fetch("https://openrouter.ai/x")
        self.assertTrue(caught.exception.blocked)
        self.assertIn("address blocked", caught.exception.reason)

    def test_connect_failure_falls_back_to_next_validated_address(self) -> None:
        attempts: list[str] = []

        class FakeConnection:
            def __init__(self, host: str, *, address: str, port: int = 443,
                         timeout: float) -> None:
                self.address = address
                self.host = host
                self.sock: Any = None

            def connect(self) -> None:
                attempts.append(self.address)
                if self.address == "93.184.216.34":
                    raise OSError("first address unreachable")
                self.sock = _ScriptedSocket(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
                )

            def close(self) -> None:
                return None

        with unittest.mock.patch.object(mis, "_host_addresses",
                                        return_value=("93.184.216.34", "1.1.1.1")), \
             unittest.mock.patch.object(mis, "_PinnedHTTPSConnection", FakeConnection):
            self.assertEqual(mis.http_fetch("https://openrouter.ai/x"), "ok")
        self.assertEqual(attempts, ["93.184.216.34", "1.1.1.1"])


class InternalAddressTests(unittest.TestCase):
    INTERNAL = (
        "127.0.0.1", "127.1.2.3", "10.1.2.3", "172.16.0.9", "192.168.1.7",
        "169.254.169.254", "100.100.100.200", "100.64.5.5", "0.0.0.0",
        "::1", "fd00::1", "fe80::1", "::ffff:127.0.0.1", "not-an-ip",
    )

    def test_internal_addresses_are_blocked(self) -> None:
        for address in self.INTERNAL:
            with self.subTest(address=address):
                self.assertTrue(mis._address_blocked(address))  # noqa: SLF001

    def test_public_addresses_pass(self) -> None:
        for address in ("8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"):
            with self.subTest(address=address):
                self.assertFalse(mis._address_blocked(address))  # noqa: SLF001

    def test_allowlisted_host_resolving_inside_is_blocked(self) -> None:
        for address in ("127.0.0.1", "169.254.169.254", "100.100.100.200", "10.0.0.5"):
            with self.subTest(address=address):
                with fake_network(_FakeResponse(b"x"), addresses=(address,)):
                    with self.assertRaises(mis.FetchError) as caught:
                        mis.http_fetch("https://openrouter.ai/api/v1/models")
                self.assertTrue(caught.exception.blocked)
                self.assertIn("address blocked", caught.exception.reason)

    def test_public_address_is_fetched(self) -> None:
        with fake_network(_FakeResponse("ok".encode())):
            self.assertEqual(mis.http_fetch("https://openrouter.ai/api/v1/models"), "ok")


class DeadlineTests(unittest.TestCase):
    """20 s 是总墙钟期限，不是「每次 socket read 20 s」——慢速逐字节回传拖不过期限。"""

    def test_slow_drip_body_hits_total_deadline(self) -> None:
        clock = {"now": 1000.0}

        class Drip(_FakeResponse):
            def read(self, amount: int | None = None) -> bytes:
                clock["now"] += 5.0  # 每次只回 1 字节，但时间一直走
                return b"x"

        with fake_network(response=Drip(b"")):
            with unittest.mock.patch.object(mis, "_monotonic", side_effect=lambda: clock["now"]):
                with self.assertRaises(mis.FetchError) as caught:
                    mis.http_fetch("https://openrouter.ai/api/v1/models", timeout=12.0)
        self.assertTrue(caught.exception.blocked)
        self.assertIn("deadline", caught.exception.reason)

    def test_slow_drip_within_budget_succeeds(self) -> None:
        clock = {"now": 1000.0}

        class Slow(_FakeResponse):
            def read(self, amount: int | None = None) -> bytes:
                clock["now"] += 1.0
                return super().read(amount)

        with fake_network(response=Slow(b"abc")):
            with unittest.mock.patch.object(mis, "_monotonic", side_effect=lambda: clock["now"]):
                self.assertEqual(mis.http_fetch("https://openrouter.ai/x", timeout=20.0), "abc")


# ---------------------------------------------------------------------------
# 真 socket 期限：慢速滴字节（响应头阶段 / 正文阶段）都必须按期限返回 blocked
# ---------------------------------------------------------------------------

class SocketDeadlineTests(unittest.TestCase):
    """红队 r13 第 1 条：20 s 必须是真的硬期限，而不是「每次 socket read 20 s」。"""

    def _response(self, server: _DripServer, *, budget: float) -> Any:
        client = socket.create_connection(("127.0.0.1", server.port), timeout=3.0)
        return mis._SocketResponse(  # noqa: SLF001
            "https://example.test/", client, deadline=mis._monotonic() + budget
        )

    def test_slow_header_drip_hits_deadline(self) -> None:
        head = b"HTTP/1.1 200 OK\r\nX-Pad: " + b"a" * 64 + b"\r\n\r\n"
        # 每 0.25 s 滴 1 字节：比单次 socket 超时（= 剩余预算）更密，才分得出
        # 「总期限」和「每次 socket 超时」——旧实现在这里永远读不完。
        server = _DripServer(head, delay=0.25)
        try:
            response = self._response(server, budget=1.0)
            started = mis._monotonic()
            with self.assertRaises(mis.FetchError) as caught:
                with _alarm(4.0):  # 旧实现会一直等下去，闹钟把「挂死」变成「失败」
                    response.read_head()
            elapsed = mis._monotonic() - started
            response.close()
        finally:
            server.close()
        self.assertTrue(caught.exception.blocked)
        self.assertIn("deadline", caught.exception.reason)
        self.assertLessEqual(elapsed, 1.0 + 0.6, f"响应头滴字节拖了 {elapsed:.2f}s")

    def test_slow_body_drip_hits_deadline(self) -> None:
        head = b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\nContent-Type: text/plain\r\n\r\n"
        server = _DripServer(head, b"x" * 100, burst=len(head), delay=0.25)
        try:
            client = socket.create_connection(("127.0.0.1", server.port), timeout=3.0)
            response = mis._SocketResponse(  # noqa: SLF001
                "https://example.test/", client, deadline=mis._monotonic() + 1.0
            )

            def opener(hop: Any, *, deadline: float) -> Any:
                response.read_head()  # 响应头一次到齐，正文才滴字节
                return response

            started = mis._monotonic()
            with fake_network(side_effect=opener):
                with self.assertRaises(mis.FetchError) as caught:
                    with _alarm(4.0):  # 旧缓冲 read 会被每秒 1 字节吊住不返回
                        mis.http_fetch("https://openrouter.ai/x", timeout=1.0)
            elapsed = mis._monotonic() - started
        finally:
            server.close()
        self.assertTrue(caught.exception.blocked)
        self.assertIn("deadline", caught.exception.reason)
        self.assertLessEqual(elapsed, 1.0 + 0.6, f"正文滴字节拖了 {elapsed:.2f}s")

    def test_chunked_body_is_decoded(self) -> None:
        payload = (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                   b"4\r\nabcd\r\n5\r\nefghi\r\n0\r\n\r\n")
        response = mis._SocketResponse(  # noqa: SLF001
            "https://x/", _ScriptedSocket(payload, chunk=5), deadline=mis._monotonic() + 5.0
        )
        response.read_head()
        self.assertEqual(response.read(3), b"abc")
        self.assertEqual(response.read(65536), b"defghi")
        self.assertEqual(response.read(65536), b"")

    def test_content_length_body_stops_at_length(self) -> None:
        payload = b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhelloEXTRA"
        response = mis._SocketResponse(  # noqa: SLF001
            "https://x/", _ScriptedSocket(payload, chunk=6), deadline=mis._monotonic() + 5.0
        )
        response.read_head()
        self.assertEqual(response.read(65536), b"hello")
        self.assertEqual(response.read(65536), b"")

    def test_oversized_response_header_is_rejected(self) -> None:
        payload = (b"HTTP/1.1 200 OK\r\n" + b"X: " + b"a" * (mis.MAX_HEADER_BYTES + 64)
                   + b"\r\n\r\n")
        response = mis._SocketResponse(  # noqa: SLF001
            "https://x/", _ScriptedSocket(payload, chunk=16384), deadline=mis._monotonic() + 5.0
        )
        with self.assertRaises(mis.FetchError) as caught:
            response.read_head()
        self.assertIn("exceeds", caught.exception.reason)

    def test_malformed_status_line_is_blocked(self) -> None:
        payload = b"NOT-HTTP\r\n\r\n"
        response = mis._SocketResponse(  # noqa: SLF001
            "https://x/", _ScriptedSocket(payload), deadline=mis._monotonic() + 5.0
        )
        with self.assertRaises(mis.FetchError) as caught:
            response.read_head()
        self.assertTrue(caught.exception.blocked)


class ParseBudgetTests(unittest.TestCase):
    """红队 r13 第 2 条：缺闭合标签的恶意页不能把解析拖成平方级。"""

    @staticmethod
    def _evil_page() -> str:
        unit = ('<table><tr><td><th><span><code><li><script id="leaderboard-data">'
                'self.__next_f.push([1,"<')
        return unit * ((5 * 1024 * 1024) // len(unit))

    def test_unclosed_tag_payload_parses_within_budget(self) -> None:
        body = self._evil_page()
        self.assertGreater(len(body), 4 * 1024 * 1024)
        for source in mis.SOURCES:
            if source.name == "model_news":
                continue  # 新闻源吃的是结构化检索结果，不是 HTML
            with self.subTest(source=source.name):
                started = time.monotonic()
                try:
                    with _alarm(5.0):  # 旧正则在这里会扫到超时：把「挂死」变成「红」
                        source.parse(body, url=source.url, fetched_at=FETCHED_AT)
                except ValueError:
                    pass  # 解析不出记录是允许的，卡死不允许
                elapsed = time.monotonic() - started
                self.assertLess(elapsed, 1.0, f"{source.name} 解析 {len(body)} 字节用了 {elapsed:.2f}s")

    def test_news_rows_with_huge_fields_stay_bounded(self) -> None:
        rows = [{"title": "Qwen " + "x" * 5_000_000, "snippet": "y" * 5_000_000,
                 "url": "https://example.com/" + "z" * 5_000_000}]
        started = time.monotonic()
        with _alarm(5.0):
            parsed = parse("model_news", rows)
        elapsed = time.monotonic() - started
        self.assertTrue(parsed)
        self.assertLess(elapsed, 1.0)
        self.assertTrue(all(len(row.raw_excerpt) <= mis.MAX_EXCERPT_CHARS for row in parsed))


# ---------------------------------------------------------------------------
# 来源级硬期限：一个来源卡住不能拖住整次 collect()
# ---------------------------------------------------------------------------

class SourceDeadlineTests(unittest.TestCase):
    """红队 r13 第 1/2/3 条：取数+解析共用一个来源级硬期限，超期即弃用。"""

    def test_hung_source_is_abandoned_within_budget(self) -> None:
        def fetch(url: str) -> str:
            time.sleep(5)
            return "<html></html>"

        started = time.monotonic()
        result = mis.collect(sources=["openrouter_models"], fetch=fetch, timeout=0.4)
        elapsed = time.monotonic() - started
        info = result["source_status"]["openrouter_models"]
        self.assertEqual(info["status"], "blocked")
        self.assertIn("deadline", info["reason"])
        self.assertLess(elapsed, 2.0, f"卡住的来源拖了 {elapsed:.2f}s")
        self.assertEqual(result["observations"], [])

    def test_hung_source_does_not_stop_the_rest(self) -> None:
        def fetch(url: str) -> str:
            if url == "https://openrouter.ai/api/v1/models":
                time.sleep(5)
            return fake_fetch(url)

        result = mis.collect(sources=["openrouter_models", "aider_polyglot"],
                             fetch=fetch, timeout=0.4)
        status = result["source_status"]
        self.assertEqual(status["openrouter_models"]["status"], "blocked")
        self.assertEqual(status["aider_polyglot"]["status"], "ok")
        self.assertTrue(result["observations"])

    def test_hung_news_search_is_abandoned(self) -> None:
        def search_fn(query: str, count: int) -> list[dict]:
            time.sleep(5)
            return news_rows()

        started = time.monotonic()
        result = mis.collect(sources=["model_news"], news_search=search_fn, timeout=0.4)
        elapsed = time.monotonic() - started
        info = result["source_status"]["model_news"]
        self.assertEqual(info["status"], "blocked")
        self.assertIn("deadline", info["reason"])
        self.assertLess(elapsed, 2.0, f"卡住的检索拖了 {elapsed:.2f}s")

    def test_collect_deadline_constant_bounds_the_run(self) -> None:
        # 每个来源的预算被总期限收紧：总期限常量必须是有限的、且覆盖全部来源一次。
        self.assertLessEqual(mis.COLLECT_DEADLINE_SECONDS, 8 * mis.TIMEOUT_SECONDS + 60)
        self.assertGreater(mis.COLLECT_DEADLINE_SECONDS, mis.TIMEOUT_SECONDS)




class NewsBoundaryTests(unittest.TestCase):
    """新闻来源只消费检索结果字段；正文与外部 URL 从不进入抓取层。"""

    def test_news_collect_works_with_injected_results_only(self) -> None:
        with unittest.mock.patch.object(mis, "_host_addresses",
                                        side_effect=AssertionError("news 不该解析域名")), \
             unittest.mock.patch.object(mis, "_open_response",
                                        side_effect=AssertionError("news 不该出网")), \
             unittest.mock.patch.object(mis, "default_news_search",
                                        side_effect=AssertionError("不许回落到默认搜索")):
            result = mis.collect(sources=["model_news"], news_search=lambda q, n: news_rows())
        info = result["source_status"]["model_news"]
        self.assertEqual(info["status"], "ok")
        self.assertGreater(len(result["observations"]), 0)
        self.assertTrue(all(row["source"] == "model_news" for row in result["observations"]))

    def test_injected_fetch_never_falls_back_to_default_news_search(self) -> None:
        with unittest.mock.patch.object(mis, "default_news_search",
                                        side_effect=AssertionError("离线注入时不许联网")):
            result = mis.collect(sources=["model_news"], fetch=fake_fetch)
        info = result["source_status"]["model_news"]
        self.assertEqual(info["status"], "blocked")
        self.assertIn("news search not injected", info["reason"])
        self.assertEqual(result["observations"], [])

    def test_news_never_fetches_article_bodies(self) -> None:
        calls: list[tuple[str, int]] = []

        def search_fn(query: str, count: int) -> list[dict]:
            calls.append((query, count))
            return news_rows()

        result = mis.collect(sources=["model_news"], news_search=search_fn)
        self.assertEqual(len(calls), len(mis.NEWS_QUERIES))
        urls = {row["url"] for row in result["observations"]}
        # 观测里的 url 是检索结果页（固定常量），不是文章链接；文章链接只在 raw_excerpt
        self.assertEqual(urls, {mis._news_url(mis.NEWS_QUERIES[0])})  # noqa: SLF001
        for row in result["observations"]:
            self.assertNotIn(row["url"], ["http://", "https://169.254", "http://127."])

    def test_module_has_no_uncontrolled_network_calls(self) -> None:
        source = Path(mis.__file__).read_text(encoding="utf-8")
        self.assertNotIn("urlopen", source, "本模块不允许 urllib 直连，唯一出网口是 pinned 连接器")
        self.assertNotIn("urllib.request", source)
        self.assertNotIn("urllib.error", source)
        self.assertNotIn("requests.", source)
        self.assertEqual(source.count("socket.create_connection"), 1,
                         "只允许 _PinnedHTTPSConnection 这一处建 TCP")
        self.assertEqual(source.count("import search"), 1,
                         "产品搜索链路只允许延迟导入进默认新闻检索")


class NumericParsingTests(unittest.TestCase):
    """不可信来源的数值：整条匹配才算，越界/混杂一律丢弃并记账，绝不删字符硬转。"""

    def test_scientific_notation_survives(self) -> None:
        self.assertAlmostEqual(mis._float("1e-3"), 0.001)  # noqa: SLF001
        self.assertEqual(mis._float("1e6"), 1_000_000.0)  # noqa: SLF001
        self.assertEqual(mis._float("2.5E+3"), 2500.0)  # noqa: SLF001

    def test_mixed_text_is_rejected_not_mangled(self) -> None:
        for raw in ("1.2.3", "12abc", "1,23", "1e", "0x10", "52.4% extra", "1 2", "12,34", "1e6%x"):
            with self.subTest(raw=raw):
                self.assertIsNone(mis._float(raw), raw)  # noqa: SLF001

    def test_percent_and_thousands_are_accepted(self) -> None:
        self.assertEqual(mis._float("86.7%"), 86.7)  # noqa: SLF001
        self.assertEqual(mis._float("1,234.5"), 1234.5)  # noqa: SLF001

    def test_placeholder_text_is_not_counted_as_an_error(self) -> None:
        notes = mis._ParseNotes()  # noqa: SLF001
        token = mis._PARSE_NOTES.set(notes)  # noqa: SLF001
        try:
            for raw in ("", None, "-", "N/A", "—"):
                self.assertIsNone(mis._float(raw))  # noqa: SLF001
        finally:
            mis._PARSE_NOTES.reset(token)  # noqa: SLF001
        self.assertEqual(notes.dropped, [])

    def test_observations_outside_metric_bounds_are_dropped(self) -> None:
        cases = (("swe_bench_pct", 120.0), ("price_in_per_mtok", 1e9),
                 ("context_tokens", 0.0), ("intelligence_index", -5.0))
        for metric, value in cases:
            with self.subTest(metric=metric):
                row = mis._obs(  # noqa: SLF001
                    "swebench", "https://www.swebench.com/", FETCHED_AT,
                    model_name="m", metric=metric, value=value, unit="x",
                )
                self.assertIsNone(row)

    def test_every_metric_has_bounds(self) -> None:
        self.assertEqual(set(mis.METRIC_SET), set(mis._METRIC_BOUNDS))  # noqa: SLF001

    def test_parse_notes_report_dropped_values(self) -> None:
        body = json.dumps({"data": [
            {"id": "acme/bad", "name": "Acme: bad",
             "pricing": {"prompt": "12abc", "completion": "0.000001"},
             "context_length": 1000},
            {"id": "acme/good", "name": "Acme: good",
             "pricing": {"prompt": "0.000001", "completion": "0.000002"},
             "context_length": 2000},
        ]})
        result = mis.collect(sources=["openrouter_models"], fetch=lambda url: body)
        info = result["source_status"]["openrouter_models"]
        self.assertEqual(info["status"], "ok")
        self.assertEqual(info["dropped_values"], 1)
        self.assertIn("prompt", info["dropped_examples"][0])
        self.assertIn("12abc", info["dropped_examples"][0])
        # 旧实现会把 "12abc" 删成 "12" → 12 USD/Mtok；这里既不该出现也不该静默污染
        self.assertNotIn(12_000_000.0, [row["value"] for row in result["observations"]])
        prices = [row["value"] for row in result["observations"]
                  if row["model_name"] == "Acme: good" and row["metric"] == "price_in_per_mtok"]
        self.assertEqual(prices, [1.0])


# ---------------------------------------------------------------------------
# collect：编排、状态、互不牵连
# ---------------------------------------------------------------------------

class CollectTests(unittest.TestCase):
    def test_all_sources_ok_with_fixtures(self) -> None:
        result = mis.collect(fetch=fake_fetch, news_search=lambda q, n: news_rows(), now=datetime(2026, 10, 30, 4, 0, tzinfo=UTC))
        self.assertEqual(result["fetched_at"], "2026-10-30T04:00:00+00:00")
        status = result["source_status"]
        self.assertEqual({info["status"] for info in status.values()}, {"ok"})
        self.assertEqual(len(status), len(mis.SOURCES))
        sources = {row["source"] for row in result["observations"]}
        self.assertEqual(sources, set(mis.SOURCE_NAMES))  # 每个来源都真出了记录
        for row in result["observations"]:
            self.assertIn(row["metric"], mis.METRIC_SET)
            self.assertTrue(set(row["category"]) <= mis.CATEGORY_SET)

    def test_one_source_failure_does_not_stop_the_rest(self) -> None:
        def fetch(url: str) -> str:
            if url == "https://openrouter.ai/api/v1/models":
                raise mis.FetchError("network blocked: SSLError", url=url, blocked=True)
            if url == "https://www.swebench.com/":
                return "<html>改版了，没有 leaderboard-data</html>"
            return fake_fetch(url)

        result = mis.collect(fetch=fetch, news_search=lambda q, n: news_rows())
        status = result["source_status"]
        self.assertEqual(status["openrouter_models"]["status"], "blocked")
        self.assertIn("network blocked", status["openrouter_models"]["reason"])
        self.assertEqual(status["swebench"]["status"], "failed")
        self.assertIn("parse:", status["swebench"]["reason"])
        self.assertEqual(status["aider_polyglot"]["status"], "ok")
        self.assertTrue([row for row in result["observations"] if row["source"] == "aider_polyglot"])

    def test_categories_filter_narrows_records_and_skips_sources(self) -> None:
        result = mis.collect(categories="coding", fetch=fake_fetch,
                             news_search=lambda q, n: news_rows())
        self.assertTrue(result["observations"])
        for row in result["observations"]:
            self.assertIn("coding", row["category"])
        self.assertEqual(result["source_status"]["minimax_pricing"]["status"], "skipped")
        self.assertEqual(result["source_status"]["swebench"]["status"], "ok")

    def test_unknown_inputs_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            mis.collect(categories=["telepathy"], fetch=fake_fetch)
        with self.assertRaises(ValueError):
            mis.collect(sources=["nope"], fetch=fake_fetch)

    def test_news_search_errors_are_isolated_per_query(self) -> None:
        calls: list[str] = []

        def flaky(query: str, count: int) -> list[dict]:
            calls.append(query)
            if len(calls) == 1:
                raise RuntimeError("搜索链路挂了一次")
            return news_rows()

        result = mis.collect(sources=["model_news"], fetch=fake_fetch, news_search=flaky)
        self.assertEqual(result["source_status"]["model_news"]["status"], "ok")
        self.assertTrue(result["observations"])

    def test_empty_parse_is_failed_not_ok(self) -> None:
        result = mis.collect(sources=["aider_polyglot"],
                             fetch=lambda url: "<html><body>空</body></html>")
        self.assertEqual(result["source_status"]["aider_polyglot"]["status"], "failed")
        self.assertEqual(result["observations"], [])

    def test_summarise_mentions_every_source(self) -> None:
        result = mis.collect(fetch=fake_fetch, news_search=lambda q, n: news_rows())
        text = mis.summarise(result)
        for name in mis.SOURCE_NAMES:
            self.assertIn(name, text)
        self.assertIn("observations=", text)


class SampleProvenanceTests(unittest.TestCase):
    def test_every_sample_is_declared_in_manifest(self) -> None:
        manifest = json.loads((DATA / "manifest.json").read_text(encoding="utf-8"))
        declared = {item["file"] for item in manifest["samples"]}
        on_disk = {path.name for path in DATA.iterdir() if path.name != "manifest.json"}
        self.assertEqual(declared, on_disk)
        for item in manifest["samples"]:
            self.assertTrue(item["url"].startswith("https://") or "search.py" in item["url"])
            self.assertRegex(item["original_sha256"], r"^[0-9a-f]{64}$")
            self.assertGreater(item["original_bytes"], 0)

    def test_samples_contain_no_credentials(self) -> None:
        markers = ("cookie", "authorization", "bearer ", "api_key=", "sessionid", "csrf")
        for path in DATA.iterdir():
            if path.name == "manifest.json":
                continue
            text = path.read_text(encoding="utf-8", errors="replace").lower()
            for marker in markers:
                with self.subTest(file=path.name, marker=marker):
                    self.assertNotIn(marker, text)


if __name__ == "__main__":
    unittest.main()
