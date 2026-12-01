#!/usr/bin/env python3
"""「车来了」H5 实时公交 · 服务端接入层（realtime_bus_v1）。

客户端只认三条干净接口（`/v1/bus/config`、`/v1/bus/lines`、`/v1/bus/snapshot`），
上游 `web.chelaile.net.cn` 的签名、AES 解密、`Referer`、缓存与降级全部收在这一层。
客户端契约见《客户端_实时公交_服务端接入层契约与配合清单_20261115.md》。

密钥纪律：
  * 签名盐与 AES 密钥只从环境变量或 `etc/jarvis/chelaile/.env`（0600）读，
    绝不写进本文件、绝不进日志、绝不进响应。
  * 上游域名同样不外泄给客户端。

降级纪律：
  * 上游 400 / 缺 encryptResult / 解密失败 → `502 upstream_protocol`
  * 上游超时 → `504 upstream_timeout`
  * 无实时车辆 / 末班后 → 200 + `real_data: false` + 空 buses（不用 4xx 代替）
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

try:  # 生产镜像里已装；缺依赖时明确失败而不是静默降级
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
except ImportError:  # pragma: no cover - 生产必须有
    Cipher = algorithms = modes = None  # type: ignore[assignment]

CONTRACT = "realtime-bus/1"
UPSTREAM_BASE = "https://web.chelaile.net.cn"
PREFIX, SUFFIX = "**YGKJ", "YGKJ##"
DEFAULT_SOURCE = "app_tianshuilongchengyikatongzizhufuwu"
CACHE_TTL_SECONDS = 10.0          # 客户端契约要求"至少 10 秒共享缓存"
CACHE_MAX_ITEMS = 256             # 共享缓存条目上限，超界丢最老
UPSTREAM_TIMEOUT_SECONDS = 8.0
STALE_AFTER_SEC = 60
REFRESH_MS = 10000
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36 "
    "MicroMessenger/7.0.20.1781(0x6700143B) NetType/WIFI "
    "MiniProgramEnv/Mac MacWechat/WMPF MacWechat/3.8.7(0x13080712) "
    "UnifiedPCMacWechat(0xf2641f50) XWEB/25755 miniProgram/wxb377e1bf70211b56"
)

_ID_RE = re.compile(r"[0-9]{1,24}")
_LINE_NO_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")


class UpstreamError(Exception):
    """上游/接入层错误，带客户端可见的错误码。"""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


# ---------------------------------------------------------------- 密钥

def _load_secrets() -> tuple[str, bytes]:
    """签名盐 + AES 密钥。环境变量优先，其次 etc/jarvis/chelaile/.env。"""
    salt = os.environ.get("CHELAILE_SIGN_SALT")
    key = os.environ.get("CHELAILE_AES_KEY")
    if not (salt and key):
        base = Path(os.environ.get("JARVIS_BASE") or "/Volumes/扩展硬盘/软件开发/JARVIS")
        path = Path(os.environ.get("CHELAILE_ENV_FILE")
                    or base / "etc" / "jarvis" / "chelaile" / ".env")
        try:
            for raw in path.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                name, value = line.split("=", 1)
                name, value = name.strip(), value.strip().strip("'\"")
                if name == "CHELAILE_SIGN_SALT" and not salt:
                    salt = value
                elif name == "CHELAILE_AES_KEY" and not key:
                    key = value
        except OSError:
            pass
    if not salt or not key:
        raise UpstreamError(503, "bus_not_configured")
    raw_key = key.encode("utf-8")
    if len(raw_key) != 32:
        raise UpstreamError(503, "bus_not_configured")
    return salt, raw_key


# ---------------------------------------------------------------- 签名与解密

def make_sign(biz: dict[str, Any], salt: str) -> str:
    """cryptoSign = MD5(JSON 去首尾花括号 + 冒号换 = + 逗号换 & + 盐)。

    键顺序与类型必须和前端一致：lineName/direction/targetOrder 是字符串，
    vc 是数字。顺序或类型错了上游直接回 400。
    """
    raw = json.dumps(biz, ensure_ascii=False, separators=(",", ":"))
    inner = raw[1:-1].replace(":", "=").replace(",", "&")
    return hashlib.md5((inner + salt).encode("utf-8")).hexdigest()


def decrypt_result(encrypted: str, key: bytes) -> dict[str, Any]:
    """AES-256-ECB/PKCS7 解密 encryptResult，返回解析后的 JSON（必须 dict）。

    严格 PKCS7 校验：填充长度 N 必须 1..16 且末 N 字节全为 N，
    否则一律 502 upstream_protocol，绝不把坏数据当成功解出。
    """
    if Cipher is None:
        raise UpstreamError(503, "bus_not_configured")
    try:
        cipher_text = base64.b64decode(encrypted, validate=True)
    except Exception:
        raise UpstreamError(502, "upstream_protocol") from None
    if not cipher_text or len(cipher_text) % 16:
        raise UpstreamError(502, "upstream_protocol")
    try:
        decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
        plain = decryptor.update(cipher_text) + decryptor.finalize()
    except Exception:
        # Cipher 构造/update/finalize 的任何底层异常一律折叠成 502；
        # 原始异常文本可能带密钥/后端细节，绝不透给调用方。
        raise UpstreamError(502, "upstream_protocol") from None
    pad = plain[-1]
    if not 1 <= pad <= 16 or plain[-pad:] != bytes([pad]) * pad:
        raise UpstreamError(502, "upstream_protocol")
    try:
        parsed = json.loads(plain[:-pad].decode("utf-8"))
    except Exception:
        raise UpstreamError(502, "upstream_protocol") from None
    if not isinstance(parsed, dict):
        raise UpstreamError(502, "upstream_protocol")
    return parsed


# ---------------------------------------------------------------- 上游请求

def _http_get(url: str, referer: str, timeout: float = UPSTREAM_TIMEOUT_SECONDS) -> str:
    headers = {
        "User-Agent": UA,
        "Accept-Encoding": "identity",   # 让上游回未压缩明文，便于解析
        "Referer": referer,
    }
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(url, headers=headers),
                         timeout=timeout) as reply:
            return reply.read().decode("utf-8", "replace")
    except urllib.error.HTTPError:
        # HTTPError 是 URLError 的子类，必须先捕获：上游 4xx/5xx 是协议层
        # 降级信号（502），不是超时。错误里绝不带上 URL/query。
        raise UpstreamError(502, "upstream_protocol") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        # 真正的超时/网络不可达才是 504。
        raise UpstreamError(504, "upstream_timeout") from None


def _unwrap(text: str) -> dict[str, Any]:
    body = text.strip()
    if body.startswith(PREFIX):
        body = body[len(PREFIX):]
    if body.endswith(SUFFIX):
        body = body[: -len(SUFFIX)]
    try:
        return json.loads(body)
    except ValueError:
        raise UpstreamError(502, "upstream_protocol") from None


def _biz_params(**over: Any) -> dict[str, Any]:
    """E01 业务参数。键顺序照抄前端 JS，None 等于 JS 的 undefined（删除）。"""
    biz: dict[str, Any] = {
        "lineId": over.get("line_id"),
        "lineName": over.get("line_name"),
        "direction": over.get("direction"),
        "stationName": over.get("station_name", ""),
        "nextStationName": over.get("next_station_name", ""),
        "lineNo": over.get("line_no"),
        "targetOrder": over.get("target_order", "-1"),
        "vc": 1000000,
        "hpGnv": "1",
    }
    return {k: v for k, v in biz.items() if v is not None}


def fetch_line_detail(*, line_id: str, line_name: str, direction: str,
                      line_no: str, station_name: str = "",
                      next_station_name: str = "", target_order: str = "-1",
                      city_id: str = "366", source: str = DEFAULT_SOURCE,
                      user_id: str | None = None) -> dict[str, Any]:
    salt, key = _load_secrets()
    biz = _biz_params(line_id=line_id, line_name=line_name, direction=direction,
                      line_no=line_no, station_name=station_name,
                      next_station_name=next_station_name,
                      target_order=target_order)
    biz["cryptoSign"] = make_sign(biz, salt)
    params = dict(biz)
    params.update({
        "s": "h5", "v": "3.3.21", "src": source,
        "userId": user_id or "browser_jarviswatch01",
        "h5Id": user_id or "browser_jarviswatch01",
        "unionId": "", "sign": "1", "cityId": city_id,
    })
    url = UPSTREAM_BASE + "/api/bus/line!encryptedLineDetail.action?" \
        + urllib.parse.urlencode(params)
    envelope = _unwrap(_http_get(url, UPSTREAM_BASE + "/"))
    jsonr = envelope.get("jsonr") or {}
    if str(jsonr.get("status")) != "00":
        raise UpstreamError(502, "upstream_protocol")
    payload = (jsonr.get("data") or {}).get("encryptResult")
    if not payload:
        raise UpstreamError(502, "upstream_protocol")
    return decrypt_result(payload, key)


def fetch_page_config(source: str = DEFAULT_SOURCE) -> dict[str, Any]:
    url = UPSTREAM_BASE + "/wwd/config?" + urllib.parse.urlencode({"src": source})
    envelope = _unwrap(_http_get(url, UPSTREAM_BASE + "/"))
    data = envelope.get("data") or {}
    return {
        "city_id": str(data.get("cityId") or "366"),
        "city_name": str(data.get("cityName") or "天水"),
        "refresh_ms": int(str(data.get("autoRefreshTime") or REFRESH_MS)),
    }


# ---------------------------------------------------------------- 契约映射

def mask_licence(value: str | None) -> str | None:
    """车牌出站前先脱敏：前 3 位 + ****。完整值不进响应也不进日志。"""
    if not value:
        return None
    text = str(value)
    return text[:3] + "****" if len(text) > 3 else "****"


# 上游 busId 实测是完整车牌，绝不能原样出站：域分隔 sha256 截 16 hex 的
# opaque 串，同输入同输出、每辆唯一，响应里不直接透出原车牌。注意这只是
# 出站脱敏而非加密保证（未引入独立密钥，不承诺由摘要反推不出原值）；
# 原 ID 不落任何日志。
_BUS_ID_DOMAIN = "chelaile_bus/v1/bus_id:"


def opaque_bus_id(value: Any) -> str:
    raw = "" if value is None else str(value)
    digest = hashlib.sha256((_BUS_ID_DOMAIN + raw).encode("utf-8")).hexdigest()
    return digest[:16]


def to_snapshot(data: dict[str, Any], *, target_order: int | None = None) -> dict[str, Any]:
    """上游解密结果 → 客户端契约 §2.3 的 JSON。"""
    line = data.get("line") or {}
    stations_raw = data.get("stations") or []
    buses_raw = data.get("buses") or []

    stations: list[dict[str, Any]] = []
    for station in stations_raw:
        wgs = None
        if station.get("wgsLat") is not None and station.get("wgsLng") is not None:
            wgs = {"lat": float(station["wgsLat"]), "lng": float(station["wgsLng"])}
        bd09 = None
        if station.get("lat") is not None and station.get("lng") is not None:
            bd09 = {"lat": float(station["lat"]), "lng": float(station["lng"])}
        item: dict[str, Any] = {
            "order": int(station.get("order") or 0),
            "sn": str(station.get("sn") or ""),
            "s_id": str(station.get("sId") or ""),
        }
        if wgs:
            # 契约要求 wgs 只放 WGS-84；站点 lat/lng 是 BD-09，只能进 bd09。
            item["wgs"] = wgs
        if bd09:
            item["bd09"] = bd09
        stations.append(item)

    buses: list[dict[str, Any]] = []
    for bus in buses_raw:
        entry = {
            "bus_id": opaque_bus_id(bus.get("busId")),
            "licence": mask_licence(bus.get("licence") or bus.get("busId")),
            "order": int(bus.get("order") or 0),
            "lat": float(bus["lat"]) if bus.get("lat") is not None else None,
            "lng": float(bus["lng"]) if bus.get("lng") is not None else None,
            "time_str": str(bus.get("timeStr") or ""),
        }
        if bus.get("syncTime") is not None:
            entry["sync_time"] = int(bus["syncTime"])
        buses.append(entry)

    target = target_order if target_order is not None else data.get("targetOrder")
    seconds = data.get("seconds")
    snapshot: dict[str, Any] = {
        "line": {
            "line_id": str(line.get("lineId") or ""),
            "name": str(line.get("name") or ""),
            "line_no": str(line.get("lineNo") or ""),
            "direction": str(line.get("direction") or "0"),
            "start_sn": str(line.get("startSn") or ""),
            "end_sn": str(line.get("endSn") or ""),
            "first_time": str(line.get("firstTime") or ""),
            "last_time": str(line.get("lastTime") or ""),
            "price": str(line.get("price") or ""),
            "stations_num": int(line.get("stationsNum") or len(stations)),
            "desc": line.get("desc"),
        },
        "stations": stations,
        "buses": buses,
        "target_order": int(target) if target is not None else -1,
        # real_data 的语义是"我们有真实车辆位置"，不是"上游愿意给到站预测"。
        # 上游在预测不可用时会把 realData 置 false、seconds=0，但 buses 仍有车；
        # 那种情况要照样把车画出来，只是不给倒计时（seconds 会被省略）。
        "real_data": bool(buses),
        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "refresh_interval_ms": REFRESH_MS,
    }
    if isinstance(seconds, (int, float)) and seconds:
        snapshot["seconds"] = int(seconds)
    pre = data.get("preArrivalTime")
    if pre:
        snapshot["pre_arrival_time"] = str(pre)
    return snapshot


# ---------------------------------------------------------------- 共享缓存

class _Inflight:
    """同 key 正在进行的取数航班：等待者靠它拿同一结果或同一异常。"""

    __slots__ = ("event", "value", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.value: Any = None
        self.error: BaseException | None = None


class _Cache:
    """10 秒共享缓存：多设备只打一次上游（契约 §4 要求）。

    * get 回深拷贝，调用者改坏回包也污染不了缓存；put 同样在入库前
      深拷贝，调用者 put 之后继续持有/修改原对象也写不坏缓存；
    * 有界（maxsize，超界丢最老）+ 过期即删，纯 threading 实现，不引框架；
      更新已存在的 key 不腾位，不会错杀别的（最老）条目；
    * get_or_load 提供 singleflight：同 key 并发只有一个 leader 真正
      打上游，网络完全在锁外；失败不缓存、唤醒等待者；leader 在
      finally 里先摘航班再 set，迟到调用者开启新一轮，不死锁；
      进锁后先二次 get：迟到者（首次 miss 后别的线程已完成 load 并
      摘除航班）必须直接命中缓存，miss 与建航班在同一临界区内原子，
      堵死 check-then-lock 竞态；
    * get/put/clear 保持旧接口兼容（旧测试与 bus_config 在用）。
    """

    def __init__(self, ttl: float = CACHE_TTL_SECONDS,
                 maxsize: int = CACHE_MAX_ITEMS) -> None:
        self._ttl = ttl
        self._maxsize = max(1, int(maxsize))
        self._lock = threading.Lock()
        self._items: dict[str, tuple[float, Any]] = {}
        self._flights_lock = threading.Lock()
        self._flights: dict[str, _Inflight] = {}

    def get(self, key: str) -> Any | None:
        with self._lock:
            hit = self._items.get(key)
            if hit is None:
                return None
            stamp, value = hit
            if time.monotonic() - stamp > self._ttl:
                del self._items[key]       # 过期即删，不留尸体
                return None
        return copy.deepcopy(value)

    def put(self, key: str, value: Any) -> None:
        now = time.monotonic()
        stored = copy.deepcopy(value)     # 入库前深拷贝，原对象归调用者
        with self._lock:
            for stale in [k for k, (s, _) in self._items.items()
                          if now - s > self._ttl]:
                del self._items[stale]
            if key not in self._items:
                # 只有真正新增 key 才腾位：更新已有 key 不能错杀最老条目
                while len(self._items) >= self._maxsize:
                    self._items.pop(next(iter(self._items)))   # 丢最老
            self._items[key] = (now, stored)

    def get_or_load(self, key: str, loader: Any) -> Any:
        cached = self.get(key)
        if cached is not None:
            return cached
        with self._flights_lock:
            # 锁内二次 get（check-then-lock 竞态修复）：线程 A 首次 miss
            # 后被延迟，B 完成 load、put 并摘除航班；A 迟到进锁时必须
            # 在这里直接吃到 B 写入的缓存，而不是看不到航班再开一轮
            # 请求。miss 与建航班在同一临界区内原子。
            cached = self.get(key)
            if cached is not None:
                return cached
            flight = self._flights.get(key)
            leader = flight is None
            if leader:
                flight = _Inflight()
                self._flights[key] = flight
        if not leader:
            flight.event.wait()             # 等待者不在任何锁内睡眠
            if flight.error is not None:
                raise flight.error
            return copy.deepcopy(flight.value)
        try:
            value = loader()                # 网络/解密全在锁外
            self.put(key, value)            # 只有成功才缓存
            flight.value = value
            return copy.deepcopy(value)
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            with self._flights_lock:
                if self._flights.get(key) is flight:
                    del self._flights[key]  # 先摘航班，再唤醒
            flight.event.set()

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
        with self._flights_lock:
            self._flights.clear()


CACHE = _Cache()


# ---------------------------------------------------------------- 对外三个入口

def _config_cache_key(source: str) -> str:
    # config 缓存 key 必须按 source 区分：不同 source 的上游配置可能不同，
    # 固定 "config" 会让它们串味共享。sha256 规避 source 里的任意字符。
    return "cfg:" + hashlib.sha256(source.encode("utf-8")).hexdigest()


def bus_config(root: Path, *, source: str = DEFAULT_SOURCE) -> dict[str, Any]:
    """GET /v1/bus/config —— 城市与刷新节奏（key 按 source 区分 + singleflight）。"""
    def load() -> dict[str, Any]:
        try:
            return fetch_page_config(source)
        except UpstreamError:
            # 上游挂了也要给出可用配置：线路表在本地，客户端至少能选线路
            return {"city_id": "366", "city_name": "天水", "refresh_ms": REFRESH_MS}

    cached = CACHE.get_or_load(_config_cache_key(source), load)
    return {
        "city_id": str(cached["city_id"]),
        "city_name": str(cached["city_name"]),
        "refresh_ms": max(REFRESH_MS, int(cached.get("refresh_ms") or REFRESH_MS)),
        "stale_after_sec": STALE_AFTER_SEC,
    }


def lines_file(root: Path) -> Path:
    return Path(os.environ.get("JARVIS_BUS_LINES")
                or Path(root) / "bus" / "lines.json")


def bus_lines(root: Path, city_id: str) -> dict[str, Any]:
    """GET /v1/bus/lines —— 静态线路表（同一条线上下行各一条记录）。"""
    path = lines_file(root)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        return {"lines": []}
    except ValueError:
        return {"lines": []}
    rows: list[dict[str, Any]] = []
    for row in payload.get("lines") or []:
        if str(row.get("city_id", city_id)) != str(city_id):
            continue
        rows.append({
            # 契约要求 line_name / direction 是字符串，写数字上游会 400
            "line_id": str(row.get("line_id") or ""),
            "line_name": str(row.get("line_name") or ""),
            "line_no": str(row.get("line_no") or ""),
            "direction": str(row.get("direction") or "0"),
            "start_station": str(row.get("start_station") or ""),
            "end_station": str(row.get("end_station") or ""),
        })
    return {"lines": rows}


def _require_id(name: str, value: str) -> str:
    if not _ID_RE.fullmatch(value or ""):
        raise UpstreamError(400, "invalid_request")
    return value


def bus_snapshot(query: dict[str, list[str]], *, city_id: str = "366",
                 source: str = DEFAULT_SOURCE) -> dict[str, Any]:
    """GET /v1/bus/snapshot —— 线路 + 站点 + 实时车辆。"""
    def one(name: str, default: str = "") -> str:
        values = query.get(name) or []
        return str(values[0]) if values else default

    line_id = _require_id("line_id", one("line_id"))
    line_no = one("line_no")
    if not _LINE_NO_RE.fullmatch(line_no or ""):
        raise UpstreamError(400, "invalid_request")
    line_name = one("line_name")[:32]
    direction = one("direction", "0")
    if direction not in ("0", "1"):
        raise UpstreamError(400, "invalid_request")
    target_order = one("target_order", "-1")[:8]
    if target_order not in ("-1",) and not re.fullmatch(r"[0-9]{1,4}", target_order):
        raise UpstreamError(400, "invalid_request")
    station_name = one("station_name")[:64]
    next_station_name = one("next_station_name")[:64]

    # cache key 覆盖所有影响上游签名与请求的参数（line_name/source/city
    # 一个都不能少），规范 JSON 喂 sha256，杜绝字符串拼接碰撞。
    material = json.dumps({
        "city_id": city_id, "source": source, "line_id": line_id,
        "line_name": line_name, "line_no": line_no, "direction": direction,
        "target_order": target_order, "station_name": station_name,
        "next_station_name": next_station_name,
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    key = hashlib.sha256(material.encode("utf-8")).hexdigest()

    def load() -> dict[str, Any]:
        raw = fetch_line_detail(
            line_id=line_id, line_name=line_name or "1", direction=direction,
            line_no=line_no, station_name=station_name,
            next_station_name=next_station_name, target_order=target_order,
            city_id=city_id, source=source)
        return to_snapshot(raw, target_order=int(target_order)
                           if target_order != "-1" else None)

    # 命中不刷新 fetched_at：回包就是缓存里那份的深拷贝，并发走 singleflight。
    return CACHE.get_or_load(key, load)

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "chelaile_bus",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
