#!/usr/bin/env python3
"""契约加固测试：共享缓存 / 错误降级映射 / bus_id 脱敏 / PKCS7 严格校验。

RED 纪律：
  * 只引用未修复模块中已存在的符号（bus_snapshot / to_snapshot /
    decrypt_result / _http_get / _Cache / CACHE / UpstreamError /
    fetch_line_detail 属性替换），不允许靠新增符号的导入错误冒充复现。
  * 不打真实上游：HTTP 映射用例走 127.0.0.1 本地回环服务；
    快照用例整体替换 fetch_line_detail，绝不触发 _load_secrets。
  * 不读真实密钥：解密用例使用与旧测试相同的测试密钥常量。
"""

from __future__ import annotations

import base64
import json
import shutil
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import chelaile_bus as bus

AES_KEY = b"422556651C7F7B2B5C266EED06068230"   # 测试密钥，同旧测试文件，非生产密钥
PLATE = "甘E12345"
QUERY = {"line_id": ["938178295337"], "line_no": ["r09579"],
         "line_name": ["1"], "direction": ["0"]}

RAW_SAMPLE = {
    "line": {"lineId": "938178295337", "name": "1", "lineNo": "r09579",
             "direction": 0},
    "stations": [],
    "buses": [{"busId": PLATE, "licence": PLATE, "order": 1,
               "lat": 34.5, "lng": 105.7, "timeStr": "x", "syncTime": 1}],
    "targetOrder": -1,
    "seconds": 30,
}


def pad7(raw: bytes) -> bytes:
    n = 16 - len(raw) % 16
    return raw + bytes([n]) * n


def encrypt_block(plain: bytes) -> str:
    assert len(plain) % 16 == 0
    encryptor = Cipher(algorithms.AES(AES_KEY), modes.ECB()).encryptor()
    return base64.b64encode(encryptor.update(plain) + encryptor.finalize()).decode()


# ---------------------------------------------------------------- bus_id 脱敏

class OpaqueBusIdTests(unittest.TestCase):
    def _sample(self, bus_id=PLATE):
        return {
            "line": {"name": "1"},
            "stations": [],
            "buses": [{"busId": bus_id, "licence": PLATE, "order": 1,
                       "lat": 34.5, "lng": 105.7, "timeStr": "x"}],
        }

    def test_bus_id_is_opaque_hex_and_plate_never_leaves(self):
        out = bus.to_snapshot(self._sample())
        bus_id = out["buses"][0]["bus_id"]
        # 上游 busId 实测是完整车牌，绝不能原样出站
        self.assertNotEqual(bus_id, PLATE)
        self.assertRegex(bus_id, r"^[0-9a-f]{16}$")
        # 完整车牌不得出现在响应任何位置
        self.assertNotIn(PLATE, json.dumps(out, ensure_ascii=False))
        # licence 继续掩码
        self.assertEqual(out["buses"][0]["licence"], "甘E1****")

    def test_bus_id_is_stable_and_unique_per_bus(self):
        first_a = bus.to_snapshot(self._sample("甘E12345"))
        second_a = bus.to_snapshot(self._sample("甘E12345"))
        other = bus.to_snapshot(self._sample("甘E12346"))
        id_a = first_a["buses"][0]["bus_id"]
        self.assertEqual(id_a, second_a["buses"][0]["bus_id"])   # 同输入同输出
        self.assertNotEqual(id_a, other["buses"][0]["bus_id"])   # 每辆唯一


# ---------------------------------------------------------------- 快照缓存契约

class SnapshotCase(unittest.TestCase):
    """公共脚手架：清缓存、替换 fetch_line_detail 并计数、测试后还原。"""

    def setUp(self):
        bus.CACHE.clear()
        self._calls = 0
        self._count_lock = threading.Lock()
        self._impl = None
        real = bus.fetch_line_detail

        def dispatch(**kw):
            with self._count_lock:
                self._calls += 1
            return self._impl(**kw)

        bus.fetch_line_detail = dispatch
        self.addCleanup(setattr, bus, "fetch_line_detail", real)
        self.addCleanup(bus.CACHE.clear)

    def _ok_impl(self, delay: float = 0.0):
        def impl(**kw):
            if delay:
                time.sleep(delay)
            return json.loads(json.dumps(RAW_SAMPLE))   # 每次调用都是新对象
        return impl


class CacheContractTests(SnapshotCase):
    def test_cache_hit_keeps_original_fetched_at(self):
        self._impl = self._ok_impl()
        out1 = bus.bus_snapshot(dict(QUERY))
        time.sleep(1.2)          # 跨过秒级时间戳，杜绝"恰好同秒"假命中
        out2 = bus.bus_snapshot(dict(QUERY))
        self.assertEqual(self._calls, 1)
        self.assertEqual(out2["fetched_at"], out1["fetched_at"])
        self.assertEqual(out2, out1)

    def test_cache_key_covers_line_name_and_source(self):
        self._impl = self._ok_impl()
        q1 = dict(QUERY, line_name=["1"])
        q2 = dict(QUERY, line_name=["2"])
        bus.bus_snapshot(q1)
        bus.bus_snapshot(q2)
        self.assertEqual(self._calls, 2)   # line_name 影响上游签名，必须各打各的
        bus.CACHE.clear()
        bus.bus_snapshot(dict(QUERY), source="srcA")
        bus.bus_snapshot(dict(QUERY), source="srcB")
        self.assertEqual(self._calls, 4)   # source 同理

    def test_cache_key_resists_string_concat_collision(self):
        self._impl = self._ok_impl()
        qa = dict(QUERY, station_name=["a|b"], next_station_name=["c"])
        qb = dict(QUERY, station_name=["a"], next_station_name=["b|c"])
        bus.bus_snapshot(qa)
        bus.bus_snapshot(qb)
        # 旧 key 是 "|" 拼接：两组参数拼出同一字符串，必须仍然各打各的
        self.assertEqual(self._calls, 2)

    def test_cache_hit_returns_deep_copy(self):
        self._impl = self._ok_impl()
        out1 = bus.bus_snapshot(dict(QUERY))
        out1["line"]["name"] = "HACKED"
        out1["buses"].append({"bus_id": "HACKED"})
        out1["stations"].append({"order": 999})
        out2 = bus.bus_snapshot(dict(QUERY))
        self.assertEqual(out2["line"]["name"], "1")
        self.assertEqual(len(out2["buses"]), 1)
        self.assertEqual(out2["stations"], [])
        self.assertEqual(self._calls, 1)

    def test_singleflight_fetches_once_under_concurrency(self):
        self._impl = self._ok_impl(delay=0.4)
        results: list = []
        errors: list = []

        def worker():
            try:
                results.append(bus.bus_snapshot(dict(QUERY)))
            except Exception as exc:   # pragma: no cover - 记录后统一断言
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertEqual(self._calls, 1)          # 同 key 并发只打一次上游
        self.assertEqual(len(results), 6)
        self.assertTrue(all(r == results[0] for r in results))

    def test_singleflight_error_wakes_waiters_and_is_not_cached(self):
        def boom(**kw):
            time.sleep(0.3)
            raise bus.UpstreamError(504, "upstream_timeout")

        self._impl = boom
        caught: list = []

        def worker():
            try:
                bus.bus_snapshot(dict(QUERY))
            except bus.UpstreamError as exc:
                caught.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(len(caught), 6)         # 等待者必须被唤醒并拿到异常
        self.assertEqual(self._calls, 1)          # 失败也只打一次
        # 失败不得缓存：换成成功实现后必须真的重新请求
        self._impl = self._ok_impl()
        out = bus.bus_snapshot(dict(QUERY))
        self.assertTrue(out["buses"])
        self.assertEqual(self._calls, 2)

    def test_failed_fetch_is_retryable(self):
        def boom(**kw):
            raise bus.UpstreamError(504, "upstream_timeout")

        self._impl = boom
        with self.assertRaises(bus.UpstreamError):
            bus.bus_snapshot(dict(QUERY))
        self._impl = self._ok_impl()
        out = bus.bus_snapshot(dict(QUERY))
        self.assertEqual(self._calls, 2)
        self.assertTrue(out["real_data"])


class CacheBoundTests(SnapshotCase):
    def test_cache_is_bounded(self):
        bus.CACHE.clear()
        for i in range(300):
            bus.CACHE.put(f"k{i:03d}", i)
        self.assertIsNone(bus.CACHE.get("k000"))   # 最老条目必须被驱逐
        self.assertIsNone(bus.CACHE.get("k043"))
        self.assertEqual(bus.CACHE.get("k299"), 299)

    def test_expired_entry_is_deleted(self):
        cache = bus._Cache(ttl=-1.0)
        cache.put("k", "v")
        self.assertIsNone(cache.get("k"))
        self.assertEqual(len(cache._items), 0)     # 过期即删，不留在内存里


# ---------------------------------------------------------------- 错误降级映射

class _BadRequestHandler(BaseHTTPRequestHandler):
    def do_GET(self):   # noqa: N802 - http.server 约定
        self.send_response(400)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


class _SlowHandler(BaseHTTPRequestHandler):
    def do_GET(self):   # noqa: N802
        try:
            time.sleep(1.5)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")
        except Exception:
            pass    # 客户端超时断开后写失败是预期

    def log_message(self, *args):
        pass


class UpstreamErrorMappingTests(unittest.TestCase):
    def _start(self, handler) -> str:
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def test_upstream_http_error_is_502_protocol(self):
        base = self._start(_BadRequestHandler)
        with self.assertRaises(bus.UpstreamError) as caught:
            bus._http_get(base + "/secret/path?token=xyz", "https://referer/")
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(caught.exception.code, "upstream_protocol")

    def test_upstream_errors_never_leak_url_or_query(self):
        base = self._start(_BadRequestHandler)
        url = base + "/secret/path?token=xyz&sign=abc"
        with self.assertRaises(bus.UpstreamError) as caught:
            bus._http_get(url, "https://referer/")
        blob = repr(caught.exception) + str(caught.exception.args)
        self.assertNotIn("127.0.0.1", blob)
        self.assertNotIn("secret", blob)
        self.assertNotIn("token", blob)

    def test_real_timeout_is_504_and_hides_url(self):
        base = self._start(_SlowHandler)
        url = base + "/slow?token=xyz"
        with self.assertRaises(bus.UpstreamError) as caught:
            bus._http_get(url, "https://referer/", timeout=0.5)
        self.assertEqual(caught.exception.status, 504)
        self.assertEqual(caught.exception.code, "upstream_timeout")
        blob = repr(caught.exception) + str(caught.exception.args)
        self.assertNotIn("127.0.0.1", blob)
        self.assertNotIn("token", blob)

    def test_connection_refused_is_504(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        with self.assertRaises(bus.UpstreamError) as caught:
            bus._http_get(f"http://127.0.0.1:{port}/x", "https://referer/",
                          timeout=2.0)
        self.assertEqual(caught.exception.status, 504)
        self.assertEqual(caught.exception.code, "upstream_timeout")


# ---------------------------------------------------------------- PKCS7 严格校验

class DecryptStrictTests(unittest.TestCase):
    def _decrypt_must_502(self, plain: bytes):
        with self.assertRaises(bus.UpstreamError) as caught:
            bus.decrypt_result(encrypt_block(plain), AES_KEY)
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(caught.exception.code, "upstream_protocol")

    def test_partial_padding_bytes_rejected(self):
        # 尾字节 \x02 但末 2 字节不全同：非法填充。旧实现切 2 字节后恰好
        # 剩下合法 JSON + 尾随空白，会把坏数据当成功——必须改为 502。
        plain = b'{"a":1}' + b' ' * 23 + b'\x01\x02'
        self._decrypt_must_502(plain)

    def test_padding_over_block_size_rejected(self):
        # 尾字节 0x11 = 17 > 16：非法填充。旧实现照切 17 字节后剩下合法
        # JSON + 空白，同样把坏数据当成功——必须改为 502。
        plain = b'{"a":1}' + b' ' * 40 + b'\x11'
        self._decrypt_must_502(plain)

    def test_zero_padding_rejected(self):
        # 尾字节 0x00 不在 1..16 内：非法填充 → 502
        plain = b'{"a":1}' + b'\x00' * 9
        self._decrypt_must_502(plain)

    def test_non_dict_json_shape_rejected(self):
        # 解出来是 list/str 而不是 dict：协议形状错误 → 502
        self._decrypt_must_502(pad7(b'[1,2,3]'))
        self._decrypt_must_502(pad7(b'"text"'))


# ------------------------------------------------ R2 check-then-lock 竞态回归

class SingleflightRaceTests(unittest.TestCase):
    """主脑验收 R2：get_or_load 首次 miss 与建航班之间的竞态。

    确定性编排（Event 锚点，不靠 sleep 猜调度）：线程 A 首次 get miss 后
    被挡在 flights_lock 之前；线程 B 作为 leader 完整完成 load + put +
    摘除航班；此后才放 A 进锁。旧版 A 在锁里看不到航班，再当一次
    leader 二次请求（loader 2 次 → RED）；新版锁内二次 get 命中缓存
    （loader 1 次 → GREEN）。
    """

    def test_late_first_miss_rechecks_cache_before_new_flight(self):
        cache = bus._Cache(ttl=10.0)
        loader_calls: list = []
        loader_lock = threading.Lock()

        def loader():
            with loader_lock:
                loader_calls.append(threading.get_ident())
            return {"v": "upstream-data"}

        real_get = cache.get                 # bound method，patch 前先取
        who = threading.local()
        a_missed = threading.Event()          # 锚点1：A 已完成首次 get 且 miss
        let_a_in = threading.Event()          # 锚点2：B 完整走完后放 A 进锁

        def gated_get(key):
            result = real_get(key)
            if getattr(who, "name", None) == "A" and result is None \
                    and not a_missed.is_set():
                a_missed.set()
                let_a_in.wait()               # A 停在"miss 之后、flights_lock 之前"
            return result

        cache.get = gated_get                 # get_or_load 内部 self.get 全走这里
        self.addCleanup(cache.__dict__.pop, "get", None)

        results: dict = {}

        def a_main():
            who.name = "A"
            results["a"] = cache.get_or_load("k", loader)

        def b_main():
            who.name = "B"
            results["b"] = cache.get_or_load("k", loader)

        a_thread = threading.Thread(target=a_main)
        b_thread = threading.Thread(target=b_main)
        a_thread.start()
        self.assertTrue(a_missed.wait(timeout=10))  # A 已 miss 并停住（确定性）
        b_thread.start()
        b_thread.join(timeout=10)                    # B 完成：load+put+摘 flight
        self.assertFalse(b_thread.is_alive())
        let_a_in.set()                               # 现在才让 A 进 flights_lock
        a_thread.join(timeout=10)
        self.assertFalse(a_thread.is_alive())
        self.assertEqual(len(loader_calls), 1)   # A 不得二次请求（旧版此处为 2）
        self.assertEqual(results["a"], {"v": "upstream-data"})
        self.assertEqual(results["b"], {"v": "upstream-data"})
        self.assertIsNot(results["a"], results["b"])


# ------------------------------------------------ R2 put 拷贝/驱逐契约

class CachePutContractTests(unittest.TestCase):
    def test_put_deep_copies_value_into_store(self):
        cache = bus._Cache()
        value = {"line": {"name": "1"}, "buses": [{"bus_id": "x"}]}
        cache.put("k", value)
        value["line"]["name"] = "HACKED"      # 调用者 put 后继续持有并修改
        value["buses"].append({"bus_id": "HACKED"})
        self.assertEqual(cache.get("k")["line"]["name"], "1")
        self.assertEqual(len(cache.get("k")["buses"]), 1)

    def test_put_updating_existing_key_never_evicts_others(self):
        cache = bus._Cache(maxsize=3)
        cache.put("a", 1)
        cache.put("b", 2)
        cache.put("c", 3)
        cache.put("c", 33)   # 更新已存在 key，不该把最老的 a 挤出去
        self.assertEqual(cache.get("a"), 1)
        self.assertEqual(cache.get("b"), 2)
        self.assertEqual(cache.get("c"), 33)

    def test_put_new_key_beyond_capacity_still_evicts_oldest(self):
        # 守卫：有界语义不得被上一条修复破坏
        cache = bus._Cache(maxsize=3)
        for i in range(5):
            cache.put(f"k{i}", i)
        self.assertIsNone(cache.get("k0"))
        self.assertIsNone(cache.get("k1"))
        self.assertEqual(cache.get("k4"), 4)


# ------------------------------------------------ R2 config 缓存按 source

class BusConfigCacheTests(unittest.TestCase):
    """config 缓存 key 必须按 source 区分，取数必须走 singleflight。"""

    def setUp(self):
        bus.CACHE.clear()
        self.addCleanup(bus.CACHE.clear)
        real = bus.fetch_page_config
        self._calls = 0
        self._calls_lock = threading.Lock()

        def counted(source=bus.DEFAULT_SOURCE):
            with self._calls_lock:
                self._calls += 1
            return {"city_id": "366", "city_name": "天水", "refresh_ms": 3000}

        bus.fetch_page_config = counted
        self.addCleanup(setattr, bus, "fetch_page_config", real)

    def _root(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        return root

    def test_config_cache_key_includes_source(self):
        root = self._root()
        bus.bus_config(root, source="srcA")
        bus.bus_config(root, source="srcA")    # 同 source 命中缓存
        self.assertEqual(self._calls, 1)
        bus.bus_config(root, source="srcB")    # 不同 source 不得串味共享
        self.assertEqual(self._calls, 2)
        out = bus.bus_config(root, source="srcA")   # 仍命中 srcA 的缓存
        self.assertEqual(out["refresh_ms"], 10000)  # 小刷新值被 clamp 回 10s

    def test_config_singleflight_concurrent_same_source(self):
        root = self._root()
        # 确定性 gate：6 线程都在首次 get miss 之后同时放行，谁也别想
        # 提前完成 put 让别人假命中 —— 旧版 6 次全打上游，新版只 1 次。
        real_get = bus.CACHE.get
        seen = threading.local()
        missed = threading.Barrier(6)

        def gated_get(key):
            result = real_get(key)
            if result is None and not getattr(seen, "once", False):
                seen.once = True
                missed.wait(timeout=10)
            return result

        bus.CACHE.get = gated_get
        self.addCleanup(bus.CACHE.__dict__.pop, "get", None)

        results: list = []
        errors: list = []

        def worker():
            try:
                results.append(bus.bus_config(root, source="srcA"))
            except Exception as exc:           # pragma: no cover - 记录后统一断言
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertEqual(self._calls, 1)       # 同 source 并发只打一次上游
        self.assertEqual(len(results), 6)
        self.assertTrue(all(r["refresh_ms"] == 10000 for r in results))


# ------------------------------------------------ R2 decrypt 底层异常折叠

class DecryptLayerErrorTests(unittest.TestCase):
    def test_cipher_layer_failure_is_502_and_hides_cause(self):
        # Cipher 构造/update/finalize 抛任何底层异常都必须折叠成
        # 502 upstream_protocol，且不把原始异常文本透给调用方。
        original = bus.Cipher
        leak = "AES backend exploded: key=SECRET"

        def bomb(*args, **kwargs):
            raise ValueError(leak)

        bus.Cipher = bomb
        self.addCleanup(setattr, bus, "Cipher", original)
        with self.assertRaises(bus.UpstreamError) as caught:
            bus.decrypt_result(encrypt_block(pad7(b'{"a":1}')), AES_KEY)
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(caught.exception.code, "upstream_protocol")
        blob = repr(caught.exception) + str(caught.exception.args)
        self.assertNotIn("SECRET", blob)
        self.assertNotIn("backend", blob)

    def test_missing_cipher_library_is_503_not_502(self):
        # 守卫：依赖缺失是配置问题，bus_not_configured 503 前置保留
        original = bus.Cipher
        bus.Cipher = None
        self.addCleanup(setattr, bus, "Cipher", original)
        with self.assertRaises(bus.UpstreamError) as caught:
            bus.decrypt_result(encrypt_block(pad7(b'{"a":1}')), AES_KEY)
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(caught.exception.code, "bus_not_configured")


if __name__ == "__main__":
    unittest.main()
