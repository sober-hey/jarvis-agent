#!/usr/bin/env python3
"""realtime_bus_v1 接入层的单测：签名向量、AES 往返、契约映射、降级。

签名向量来自抓包实测（手册 §5.3/附录 A），不是推测：
  E01 一组业务参数 → 5fcedffbd895d49fb1f3030f708178f1
  E02 {cityState:"2"} → 1afce70334f2a474c998cd35dc8b97b3
"""

from __future__ import annotations

import base64
import json
import os
import tempfile
import unittest
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import chelaile_bus as bus

SIGN_SALT = "qwihrnbtmj"
AES_KEY = b"422556651C7F7B2B5C266EED06068230"


def encrypt_like_upstream(payload: dict) -> str:
    """按上游的方式加密（AES-256-ECB/PKCS7 → base64），用于往返测试。"""
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    pad = 16 - len(raw) % 16
    raw += bytes([pad]) * pad
    encryptor = Cipher(algorithms.AES(AES_KEY), modes.ECB()).encryptor()
    return base64.b64encode(encryptor.update(raw) + encryptor.finalize()).decode()


class SignVectors(unittest.TestCase):
    def test_e01_signature_matches_the_captured_traffic(self):
        biz = {
            "lineId": "938178295337", "lineName": "1", "direction": "0",
            "stationName": "百货大楼", "nextStationName": "迎宾馆",
            "lineNo": "r09579", "targetOrder": "3", "vc": 1000000, "hpGnv": "1",
        }
        self.assertEqual(bus.make_sign(biz, SIGN_SALT),
                         "5fcedffbd895d49fb1f3030f708178f1")

    def test_e02_signature_matches_the_captured_traffic(self):
        self.assertEqual(bus.make_sign({"cityState": "2"}, SIGN_SALT),
                         "1afce70334f2a474c998cd35dc8b97b3")

    def test_string_vs_number_type_changes_the_signature(self):
        as_strings = {"lineName": "1", "direction": "0", "targetOrder": "3"}
        as_numbers = {"lineName": 1, "direction": 0, "targetOrder": 3}
        self.assertNotEqual(bus.make_sign(as_strings, SIGN_SALT),
                            bus.make_sign(as_numbers, SIGN_SALT))


class AesRoundTrip(unittest.TestCase):
    def test_decrypt_undoes_what_the_upstream_does(self):
        payload = {"line": {"name": "1"}, "bus": [{"lat": 34.5, "lng": 105.7}]}
        self.assertEqual(bus.decrypt_result(encrypt_like_upstream(payload), AES_KEY),
                         payload)

    def test_garbage_payload_is_upstream_protocol_not_a_crash(self):
        with self.assertRaises(bus.UpstreamError) as caught:
            bus.decrypt_result("not-base64!!", AES_KEY)
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(caught.exception.code, "upstream_protocol")


class SnapshotMapping(unittest.TestCase):
    SAMPLE = {
        "line": {"lineId": "938178295337", "name": "1", "lineNo": "r09579",
                 "direction": 0, "startSn": "火车站", "endSn": "麦积山",
                 "firstTime": "06:00", "lastTime": "23:00", "price": "3元",
                 "stationsNum": 42, "desc": "本线路末班时间已过"},
        "stations": [
            {"order": 3, "sn": "百货大楼", "sId": "0938-3",
             "lat": 34.583459, "lng": 105.727711,          # BD-09
             "wgsLat": 34.578466, "wgsLng": 105.717376},   # WGS-84
        ],
        "buses": [
            {"busId": "b1", "licence": "甘E12345", "order": 19,
             "lat": 34.568805, "lng": 105.803805,
             "timeStr": "2026-11-15 08:00:00", "syncTime": 8},
        ],
        "targetOrder": 3, "realData": True, "seconds": 125,
        "preArrivalTime": "20:45",
    }

    def test_wgs_only_ever_carries_wgs84(self):
        out = bus.to_snapshot(self.SAMPLE)
        station = out["stations"][0]
        self.assertAlmostEqual(station["wgs"]["lat"], 34.578466, places=6)
        self.assertAlmostEqual(station["wgs"]["lng"], 105.717376, places=6)
        # BD-09 只能出现在 bd09 里，混进 wgs 会让客户端整体偏移约 1 公里
        self.assertAlmostEqual(station["bd09"]["lat"], 34.583459, places=6)

    def test_licence_is_masked_before_it_leaves(self):
        out = bus.to_snapshot(self.SAMPLE)
        self.assertEqual(out["buses"][0]["licence"], "甘E1****")
        self.assertNotIn("甘E12345", json.dumps(out, ensure_ascii=False))

    def test_line_and_direction_are_strings_for_the_client(self):
        out = bus.to_snapshot(self.SAMPLE)
        self.assertIsInstance(out["line"]["direction"], str)
        self.assertEqual(out["line"]["direction"], "0")
        self.assertEqual(out["target_order"], 3)

    def test_buses_present_means_real_data_true_even_without_prediction(self):
        # 上游预测不可用时会 realData=false + seconds=0，但车是真的在跑
        sample = dict(self.SAMPLE, realData=False, seconds=0)
        out = bus.to_snapshot(sample)
        self.assertTrue(out["real_data"])
        self.assertEqual(len(out["buses"]), 1)
        self.assertNotIn("seconds", out)

    def test_no_buses_means_real_data_false_not_an_error(self):
        sample = dict(self.SAMPLE, buses=[], realData=False)
        out = bus.to_snapshot(sample)
        self.assertFalse(out["real_data"])
        self.assertEqual(out["buses"], [])
        self.assertIn("line", out)   # 线路和站点仍要给，客户端要画站序

    def test_arrival_prediction_is_omitted_when_the_upstream_has_none(self):
        sample = dict(self.SAMPLE, seconds=0, preArrivalTime="")
        out = bus.to_snapshot(sample)
        self.assertNotIn("seconds", out)
        self.assertNotIn("pre_arrival_time", out)


class ConfigAndLines(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "bus").mkdir()
        (self.tmp / "bus" / "lines.json").write_text(json.dumps({
            "lines": [
                {"city_id": "366", "line_id": "938178295337", "line_name": 1,
                 "line_no": "r09579", "direction": 0,
                 "start_station": "火车站", "end_station": "麦积山"},
                {"city_id": "366", "line_id": "938178295336", "line_name": "1",
                 "line_no": "r09579", "direction": "1",
                 "start_station": "麦积山", "end_station": "火车站"},
                {"city_id": "999", "line_id": "x", "line_name": "9",
                 "line_no": "r0", "direction": "0",
                 "start_station": "A", "end_station": "B"},
            ]
        }, ensure_ascii=False), encoding="utf-8")

    def test_both_directions_of_a_line_are_published_as_strings(self):
        out = bus.bus_lines(self.tmp, "366")
        self.assertEqual(len(out["lines"]), 2)
        self.assertEqual({row["direction"] for row in out["lines"]}, {"0", "1"})
        for row in out["lines"]:
            self.assertIsInstance(row["line_name"], str)
            self.assertIsInstance(row["direction"], str)

    def test_other_cities_are_filtered_out(self):
        out = bus.bus_lines(self.tmp, "366")
        self.assertNotIn("999", {row["line_id"] for row in out["lines"]})

    def test_missing_file_is_an_empty_list_not_a_500(self):
        empty = Path(tempfile.mkdtemp())
        self.assertEqual(bus.bus_lines(empty, "366"), {"lines": []})

    def test_config_never_goes_below_ten_seconds(self):
        # R2：config 缓存 key 已按 source 区分，"config" 字面量注入不再可达
        # （也不为它特设生产后门）。改为 patch fetch_page_config 返回小刷新
        # 值再核 clamp；三条断言与旧版原样一致，未松。
        bus.CACHE.clear()
        real = bus.fetch_page_config
        bus.fetch_page_config = (
            lambda source=bus.DEFAULT_SOURCE:
            {"city_id": "366", "city_name": "天水", "refresh_ms": 3000})
        try:
            out = bus.bus_config(self.tmp)
        finally:
            bus.fetch_page_config = real
            bus.CACHE.clear()
        self.assertEqual(out["refresh_ms"], 10000)
        self.assertEqual(out["stale_after_sec"], 60)
        self.assertEqual(out["city_id"], "366")


class SnapshotValidation(unittest.TestCase):
    def test_bad_line_id_is_400_before_any_upstream_call(self):
        with self.assertRaises(bus.UpstreamError) as caught:
            bus.bus_snapshot({"line_id": ["../../etc/passwd"],
                              "line_no": ["r09579"]})
        self.assertEqual(caught.exception.status, 400)

    def test_bad_direction_is_400(self):
        with self.assertRaises(bus.UpstreamError) as caught:
            bus.bus_snapshot({"line_id": ["938178295337"], "line_no": ["r09579"],
                              "direction": ["7"]})
        self.assertEqual(caught.exception.status, 400)

    def test_missing_secrets_stop_before_touching_the_network(self):
        env_backup = {k: os.environ.get(k) for k in
                      ("CHELAILE_SIGN_SALT", "CHELAILE_AES_KEY", "CHELAILE_ENV_FILE")}
        try:
            for name in env_backup:
                os.environ.pop(name, None)
            os.environ["CHELAILE_ENV_FILE"] = "/nonexistent/.env"
            bus.CACHE.clear()
            with self.assertRaises(bus.UpstreamError) as caught:
                bus.bus_snapshot({"line_id": ["938178295337"],
                                  "line_no": ["r09579"]})
            self.assertEqual(caught.exception.code, "bus_not_configured")
        finally:
            for name, value in env_backup.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value


if __name__ == "__main__":
    unittest.main()
