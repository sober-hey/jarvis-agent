#!/usr/bin/env python3
"""Overland / Health-Auto-Export receiver.

- POST /api      ← Overland GeoJSON batches  → /Volumes/扩展硬盘/hermes/tracks/<date>.jsonl
- POST /health   ← Health Auto Export JSON    → /Volumes/扩展硬盘/hermes/health/raw/<date>/<ts>.json
- GET  /healthz  ← liveness probe

公网或局域网暴露时走 /<令牌>/api 或 X-Hermes-Token 头；默认只监听回环。

Run:  python3 track_receiver.py   (TRACK_HOST=127.0.0.1, TRACK_PORT=8776)
"""

import gzip
import ipaddress
import json
import math
import os
import re
import secrets

# With JARVIS_BASE set, no receiver default escapes the product directory.
import sys as _site_sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

_site_repo = next(
    p for p in Path(__file__).resolve().parents if (p / "packaging/site_paths.py").is_file()
)
_site_sys.path.insert(0, str(_site_repo / "packaging"))
from site_paths import site_path  # noqa: E402

_local = bool(os.environ.get("JARVIS_BASE"))
SENSES_ROOT = os.environ.get(
    "SENSES_ROOT", site_path("/var/lib/jarvis/senses") if _local else "/Volumes/扩展硬盘/hermes"
)
SENSES_LOG_DIR = Path(
    os.environ.get(
        "SENSES_LOG_DIR",
        str(Path(os.environ["JARVIS_BASE"]) / "logs")
        if _local
        else str(Path(os.environ.get("HERMES_HOME", "/Volumes/扩展硬盘/hermes/.hermes")) / "logs"),
    )
)
TRACKS = f"{SENSES_ROOT}/tracks"
HEALTH = f"{SENSES_ROOT}/health"
LOG = str(SENSES_LOG_DIR / "track_receiver.log")
PORT = int(os.environ.get("TRACK_PORT", "8776"))
TRACK_HOST_DEFAULT = "127.0.0.1"
TRACK_HOST = os.environ.get("TRACK_HOST", TRACK_HOST_DEFAULT).strip() or TRACK_HOST_DEFAULT
TOKEN_FILE = Path(
    os.environ.get(
        "SENSES_TOKEN_FILE",
        site_path("/etc/jarvis/receiver_token.env")
        if _local
        else "/Volumes/扩展硬盘/hermes/.hermes/tools/receiver_token.env",
    )
)
HEALTH_ALT_KEYS = (
    "stateOfMind",
    "workouts",
    "activitySummaries",
    "ecg",
    "audiogram",
    "heartRateNotifications",
    "bloodPressure",
    "temperature",
    "symptoms",
    "cycleTracking",
    "sleepAnalysis",
)

BADBODY_LOG = SENSES_LOG_DIR / "receiver_badbody.log"
REJECTED_LOG = SENSES_LOG_DIR / "receiver_rejected.log"
BADBODY_LOCK = threading.Lock()
BADBODY_SUCCESS_COUNT = 0


def _log_rejected(handler, raw, field):
    try:
        record = {
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
            "path": handler.path,
            "src": handler._source_info()[0],
            "field": field,
            "body_head": raw[:200].decode("utf-8", errors="replace"),
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"
        REJECTED_LOG.parent.mkdir(parents=True, exist_ok=True)
        with BADBODY_LOCK:
            if (
                REJECTED_LOG.exists()
                and REJECTED_LOG.stat().st_size + len(line.encode("utf-8")) > 1024 * 1024
            ):
                os.replace(REJECTED_LOG, str(REJECTED_LOG) + ".1")
            with REJECTED_LOG.open("a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def _shape_error(data, path):
    if path.startswith("/api"):
        if not isinstance(data, dict):
            return "body"
        locs = data.get("locations")
        if not isinstance(locs, list):
            return "locations"
        for i, point in enumerate(locs):
            if not isinstance(point, dict):
                return f"locations[{i}]"
            geometry = point.get("geometry")
            coords = geometry.get("coordinates") if isinstance(geometry, dict) else None
            if (
                not isinstance(coords, list)
                or len(coords) < 2
                or any(
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                    for value in coords[:2]
                )
            ):
                return f"locations[{i}].geometry.coordinates"
            properties = point.get("properties")
            timestamp = properties.get("timestamp") if isinstance(properties, dict) else None
            if not isinstance(timestamp, str):
                return f"locations[{i}].properties.timestamp"
    elif path.startswith("/health"):
        if not isinstance(data, dict):
            return "body"
        payload = data.get("data")
        if not isinstance(payload, dict):
            return "data"
        # 2026-10-22：HAE 会单独导出「心理状态」等数据类型，这类批次没有 metrics 字段。
        # 旧逻辑一刀切要求 data.metrics 是数组 → 整批 400 丢弃（receiver_rejected.log 有 5 条实证）。
        # 现在：metrics 是数组就过；否则 data 里带任一已知健康数据类型也过（原样落盘，入库按 metrics 取）。
        if not isinstance(payload.get("metrics"), list) and not any(
            k in payload for k in HEALTH_ALT_KEYS
        ):
            return "data.metrics"
    return None


def _log_body_evidence(handler, raw, ok, error=None):
    """Diagnostic only: never change request parsing or response behavior."""
    global BADBODY_SUCCESS_COUNT
    try:
        with BADBODY_LOCK:
            if ok:
                BADBODY_SUCCESS_COUNT += 1
                if BADBODY_SUCCESS_COUNT % 20:
                    return
            record = {
                "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                "ok": ok,
                "path": handler.path,
                "src": handler._source_info()[0],
                "content_type": handler.headers.get("Content-Type"),
                "content_encoding": handler.headers.get("Content-Encoding"),
                "content_length": handler.headers.get("Content-Length"),
                "transfer_encoding": handler.headers.get("Transfer-Encoding"),
                "body_len": len(raw),
            }
            if not ok:
                decoded_head = None
                gzip_decodable = False
                try:
                    decoded = gzip.decompress(raw)
                    gzip_decodable = True
                    decoded_head = decoded.decode("utf-8", errors="replace")[:200]
                except Exception:
                    pass
                record.update(
                    {
                        "body_head_hex": raw[:64].hex(),
                        "is_gzip_magic": raw.startswith(b"\x1f\x8b"),
                        "gzip_decodable": gzip_decodable,
                        "gzip_decoded_head": decoded_head,
                        "json_error": str(error),
                    }
                )
            line = json.dumps(record, ensure_ascii=False) + "\n"
            BADBODY_LOG.parent.mkdir(parents=True, exist_ok=True)
            if (
                BADBODY_LOG.exists()
                and BADBODY_LOG.stat().st_size + len(line.encode("utf-8")) > 1024 * 1024
            ):
                os.replace(BADBODY_LOG, str(BADBODY_LOG) + ".1")
            with BADBODY_LOG.open("a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def _load_token():
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("RECEIVER_TOKEN=" + secrets.token_urlsafe(32) + "\n")
    if (TOKEN_FILE.stat().st_mode & 0o777) != 0o600:  # 只读挂载（ProtectSystem）下已是 600 就不再改
        os.chmod(TOKEN_FILE, 0o600)
    content = TOKEN_FILE.read_text(encoding="utf-8").strip()
    key, sep, token = content.partition("=")
    if (
        key != "RECEIVER_TOKEN"
        or not sep
        or not token
        or any(
            c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
            for c in token
        )
    ):
        raise RuntimeError("Invalid receiver token file")
    return token


RECEIVER_TOKEN = _load_token()


class Handler(BaseHTTPRequestHandler):
    server_version = "hermes-track/1.0"

    @staticmethod
    def _parse_ip(value):
        value = value.strip()
        if value.startswith('"') and value.endswith('"'):
            value = re.sub(r"\\(.)", r"\1", value[1:-1])
        if not value or "%" in value:
            return None
        if value.startswith("["):
            match = re.fullmatch(r"\[([^]]+)\](?::[0-9]+)?", value)
            if not match:
                return None
            value = match.group(1)
        elif value.count(":") == 1:
            host, port = value.rsplit(":", 1)
            if port.isdigit():
                value = host
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            return None

    def _source_info(self):
        # Funnel connects over loopback; inspect forwarding headers before peer IP.
        headers = getattr(self, "headers", {})
        for name in ("X-Forwarded-For", "X-Real-IP"):
            value = headers.get(name, "")
            if name == "X-Forwarded-For":
                value = value.split(",", 1)[0]
            parsed = self._parse_ip(value)
            if parsed:
                return parsed, name
            if headers.get(name) is not None:
                return self.client_address[0], name
        # Quoted RFC 7239 IPv6 nodes may include brackets and a port.
        forwarded = headers.get("Forwarded", "")
        for match in re.finditer(
            r'(?:^|[;,])\s*for\s*=\s*("(?:\\.|[^"\\])*"|[^;,\s]+)', forwarded, re.IGNORECASE
        ):
            parsed = self._parse_ip(match.group(1))
            if parsed:
                return parsed, "Forwarded"
        if forwarded:
            return self.client_address[0], "Forwarded"
        return self.client_address[0], "client_address"

    def _authorize(self):
        parts = self.path.split("/", 2)
        path_token = parts[1] if len(parts) == 3 else ""
        path_ok = secrets.compare_digest(path_token.encode(), RECEIVER_TOKEN.encode())
        header_ok = secrets.compare_digest(
            self.headers.get("X-Hermes-Token", "").encode(), RECEIVER_TOKEN.encode()
        )
        if path_ok:
            self.path = "/" + parts[2]
            # Keep the existing request-log format without persisting the secret.
            self.requestline = f"{self.command} {self.path} {self.request_version}"
        if path_ok or header_ok:
            return True
        source, via = self._source_info()
        # 公网 /healthz 免令牌（2026-10-16 修）：旧条件要求 via == "client_address"，
        # 但经 Tailscale Funnel 进来的请求一律带 X-Forwarded-For，via 恒为
        # "X-Forwarded-For"，于是公网健康检查永远 401。只回 ok+ts，不读不写数据。
        if self.command == "GET" and urlsplit(self.path).path == "/healthz":
            return True
        self._send({"ok": False}, 401)
        return False

    def _send(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._authorize():
            return
        if self.path.startswith("/healthz"):
            self._send({"ok": True, "ts": datetime.now().isoformat(timespec="seconds")})
        else:
            self._send({"ok": False, "hint": "POST /api or /health"}, 404)

    def do_POST(self):
        if not self._authorize():
            return
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)
        try:
            data = json.loads(raw)
        except Exception as e:  # noqa: BLE001
            _log_body_evidence(self, raw, False, e)
            self._send({"ok": False, "err": "bad json"}, 400)
            return
        if self.path.startswith("/api") or self.path.startswith("/health"):
            field = _shape_error(data, self.path)
            if field is not None:
                _log_rejected(self, raw, field)
                self._send({"ok": False, "err": "shape rejected"}, 400)
                return
        try:
            if self.path.startswith("/v2/track"):
                self._on_track_v2(data)
            elif self.path.startswith("/api"):
                self._on_overland(data)
            elif self.path.startswith("/health"):
                self._on_health(data)
            else:
                self._send({"ok": False, "err": "unknown path"}, 404)
                return
        except Exception as e:  # noqa: BLE001
            self._send({"ok": False, "err": f"{type(e).__name__}: {e}"}, 500)
            return
        _log_body_evidence(self, raw, True)

    # ------------------------------------------------------------------ 轨迹 v2
    # 2026-11-23 起不用 Overland 协议：这是 JARVIS 自己的协议，规矩写死在
    # docs/contracts/client-comm/TRACK_PROTOCOL.md，客户端照抄即可。
    # 收 {"schema":1,"device":"iphone","points":[{"t","lat","lon","acc","speed","motion"}]}
    TRACK_MAX_POINTS = 500
    TRACK_MAX_ACC = 200.0  # 米；粗过这个点直接不要（室内 wifi 定位那种）
    TRACK_STATE = os.path.join(TRACKS, ".state.json")
    MOTIONS = {"still", "walking", "running", "cycling", "driving", "unknown"}

    def _track_state(self):
        try:
            with open(self.TRACK_STATE, encoding="utf-8") as f:
                obj = json.load(f)
            return obj if isinstance(obj, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _save_track_state(self, state):
        try:
            os.makedirs(TRACKS, exist_ok=True)
            tmp = self.TRACK_STATE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False)
            os.replace(tmp, self.TRACK_STATE)
        except OSError:
            pass

    def _track_error(self, message):
        # 报错也用白话，客户端能直接把这句话显示给人看
        self._send({"ok": False, "error": message}, 400)

    def _on_track_v2(self, data):
        if not isinstance(data, dict):
            return self._track_error(
                "发过来的不是一个对象，应该是一个 JSON 对象（含 schema/device/points）"
            )
        extra = set(data) - {"schema", "device", "points", "sent_at"}
        if extra:
            return self._track_error(
                "不认识的字段：{}。请按协议只发 schema/device/points/sent_at".format(
                    "、".join(sorted(extra))
                )
            )
        if data.get("schema") != 1:
            return self._track_error(
                "schema 必须是数字 1（现在是 {!r}）".format(data.get("schema"))
            )
        device = data.get("device")
        if not isinstance(device, str) or not 1 <= len(device) <= 64:
            return self._track_error("device 必须是 1-64 个字符的设备名，比如 iphone-sober")
        points = data.get("points")
        if not isinstance(points, list) or not points:
            return self._track_error("points 必须是非空数组")
        if len(points) > self.TRACK_MAX_POINTS:
            return self._track_error(
                f"一次最多 {self.TRACK_MAX_POINTS} 个点，这次给了 {len(points)} 个，请分批"
            )

        state = self._track_state()
        last_seen_ts = float(state.get(device) or 0)
        kept, too_coarse, duplicate, bad = [], 0, 0, None
        for index, raw in enumerate(points):
            if not isinstance(raw, dict):
                bad = f"第 {index + 1} 个点不是对象"
                break
            unknown = set(raw) - {"t", "lat", "lon", "acc", "speed", "motion"}
            if unknown:
                bad = f"第 {index + 1} 个点里有不认识的字段：{'、'.join(sorted(unknown))}"
                break
            lat, lon = raw.get("lat"), raw.get("lon")
            if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
                bad = f"第 {index + 1} 个点缺 lat/lon 或不是数字"
                break
            if not -90 <= lat <= 90 or not -180 <= lon <= 180:
                bad = f"第 {index + 1} 个点经纬度超出范围（lat -90~90，lon -180~180）"
                break
            stamp = raw.get("t")
            try:
                when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            except Exception:  # noqa: BLE001
                bad = f"第 {index + 1} 个点的 t 不是 ISO 时间，比如 2026-11-23T21:30:00+08:00"
                break
            epoch = when.timestamp()
            if epoch <= last_seen_ts:
                duplicate += 1  # 已经收过的点，重发不重复记
                continue
            acc = raw.get("acc")
            if acc is not None:
                if not isinstance(acc, (int, float)) or acc < 0:
                    bad = f"第 {index + 1} 个点的 acc 必须是 >=0 的数字（米）"
                    break
                if acc > self.TRACK_MAX_ACC:
                    too_coarse += 1  # 太粗的点不要，别污染里程
                    continue
            motion = raw.get("motion")
            if motion is not None and motion not in self.MOTIONS:
                bad = f"第 {index + 1} 个点的 motion 只能是：{'、'.join(sorted(self.MOTIONS))}"
                break
            kept.append(
                {
                    "t": when.astimezone().isoformat(timespec="seconds"),
                    "epoch": epoch,
                    "lat": float(lat),
                    "lon": float(lon),
                    "acc": float(acc) if acc is not None else None,
                    "speed": raw.get("speed"),
                    "motion": motion,
                }
            )
        if bad:
            return self._track_error(bad + "（这一批整批退回，一个点都没存）")

        now = datetime.now()
        day = now.strftime("%Y-%m-%d")
        os.makedirs(TRACKS, exist_ok=True)
        if kept:
            batch = {
                "recv": now.isoformat(timespec="seconds"),
                "device": device,
                "schema": 1,
                "n": len(kept),
                "points": kept,
            }
            with open(os.path.join(TRACKS, day + ".jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps(batch, ensure_ascii=False) + "\n")
            last_seen_ts = max(p["epoch"] for p in kept)
            # 按天清理：只留 400 天，别让盘被轨迹撑满
            cutoff = now.timestamp() - 400 * 86400
            for name in os.listdir(TRACKS):
                if not name.endswith(".jsonl"):
                    continue
                try:
                    file_day = datetime.strptime(name[:10], "%Y-%m-%d")
                except ValueError:
                    continue
                if file_day.timestamp() < cutoff:
                    try:
                        os.unlink(os.path.join(TRACKS, name))
                    except OSError:
                        pass
        state[device] = last_seen_ts
        self._save_track_state(state)
        if kept:
            with open(os.path.join(TRACKS, "last_seen.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {"ts": now.isoformat(timespec="seconds"), "n": len(kept), "device": device}, f
                )
        self._send(
            {
                "ok": True,
                "stored": len(kept),
                "duplicate": duplicate,
                "too_coarse": too_coarse,
                "day": day,
            }
        )

    def _on_overland(self, data):
        locs = data.get("locations") or []
        now = datetime.now()
        day = now.strftime("%Y-%m-%d")
        os.makedirs(TRACKS, exist_ok=True)
        batch = {
            "recv": now.isoformat(timespec="seconds"),
            "device": data.get("device_id"),
            "n": len(locs),
            "locations": locs,
        }
        batch["src"] = data["src"] if "src" in data else self._source_info()[0]
        with open(f"{TRACKS}/{day}.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(batch, ensure_ascii=False) + "\n")
        with open(f"{TRACKS}/last_seen.json", "w", encoding="utf-8") as f:
            json.dump({"ts": now.isoformat(timespec="seconds"), "n": len(locs)}, f)
        # Overland 只认 {"result":"ok"} 这一种确认；其他格式它会报
        # “Server did not acknowledge the data was received” 并反复重发。
        self._send({"result": "ok", "ok": True, "stored": len(locs)})

    def _on_health(self, data):
        now = datetime.now()
        day = now.strftime("%Y-%m-%d")
        d = f"{HEALTH}/raw/{day}"
        os.makedirs(d, exist_ok=True)
        fn = f"{d}/{now.strftime('%H%M%S')}-{os.getpid()}.json"
        with open(fn, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        with open(f"{HEALTH}/last_seen.json", "w", encoding="utf-8") as f:
            json.dump({"ts": now.isoformat(timespec="seconds")}, f)
        self._send({"ok": True, "file": fn})

    def log_message(self, fmt, *args):  # every request → log file (helps debugging)
        try:
            src, via = self._source_info()
            message = (fmt % args).replace(RECEIVER_TOKEN, "[redacted]")
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(
                    f"{datetime.now().isoformat(timespec='seconds')} "
                    f"{self.address_string()} {message} src={src} src_via={via}\n"
                )
        except OSError:
            pass


def self_evaluate():
    """Static receiver contract; never opens a listener or reads the token."""
    return {
        "module": "track_receiver",
        "listener": f"{TRACK_HOST}:{PORT}",
        "authentication": "receiver token in path or X-Hermes-Token; /healthz is liveness-only",
        "reads_from": ("SENSES_ROOT", "SENSES_TOKEN_FILE"),
        "runtime_verified": False,
        "known_limitations": (
            "Default listener is loopback; LAN/Tailscale requires explicit TRACK_HOST.",
            "TLS termination and reverse-proxy reachability require deployment verification.",
        ),
    }


def main():
    host = TRACK_HOST
    srv = ThreadingHTTPServer((host, PORT), Handler)
    print(f"track_receiver listening on {host}:{PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
