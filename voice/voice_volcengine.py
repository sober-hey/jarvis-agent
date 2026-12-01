"""火山 seed-tts-2.0 双向流式 TTS — JARVIS 网关适配层。

协议：v3 二进制帧（4 字节头 + event i32 + session_id 长度前缀 + gzip payload）。
鉴权：X-Api-Key (UUID 格式 API Key)，无需 HMAC 签名。
音色：默认 zh_female_shuangkuaisisi_uranus_bigtts（爽快思思 2.0，seed-tts-2.0 版本）。

延迟实测（2026-10-21）：首包 700-850ms，总耗时 1150-1500ms，音频 ~30KB/句。

贾维斯音色（timbre_fx="jarvis"，默认关闭，手动开启用）：对 `_stream_raw()` 产出的每个
完整分段整段过一次 FFmpeg 金属滤镜链（移植自 GDDXX-Jarvis `src/core/voice/jarvis_tts.py:
44-48`，MIT 许可，详见 docs/research/nanomuse_gddxx_research.md §4.5 与
docs/reports/AUDIT_COWORK_20261023/06_voice.md「贾维斯音色接入方案」），带 +13 dB 响度
补偿，按原采样率/声道/码率重编码、不写 ID3/Xing 头，再按原切块方式 yield。整段缓冲意味着
首包要等整段合成完；timbre_fx="none"（默认）时不缓冲、原样流式转发，即思思的原声。ffmpeg
缺失/超时/失败都退回原始未处理字节，绝不让声音变哑。Sir 的常驻需求是中文用思思原声、英文
用 Piper 贾维斯音色（见 voice/voice_piper.py 的 LanguageRoutedSpeech）；这条金属滤镜链仍
保留代码，供将来想要「中文也套贾维斯滤镜」时手动把 voice_config.json 的 timbre_fx 改回
"jarvis"。

公共接口与 BailianSpeech / DashScopeSpeech 等价：
  synthesize(text) -> AsyncIterator[bytes]  # MP3 分块
  不提供 create_stream()：网关 getattr 拿不到就直接走 MP3 分块路径。
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
import logging
import os
import shutil
import struct
import subprocess
import time
import uuid
import weakref
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

LOG = logging.getLogger(__name__)

_URL = "wss://openspeech.bytedance.com/api/v3/tts/bidirection"
_RESOURCE = "seed-tts-2.0"
DEFAULT_VOICE = "zh_female_shuangkuaisisi_uranus_bigtts"
DEFAULT_KEY_ENV = "VOLCENGINE_API_KEY"
KEY_FILE_NAME = "volcengine.key"
DEFAULT_KEY_PATH = Path.home() / ".jarvis" / KEY_FILE_NAME

# 贾维斯音色：配置文件 voice_config.json 的 timbre_fx 键（"none" / "jarvis"）。
# 默认 "none"（思思原声）；Sir 要的贾维斯音色现在走英文 Piper 后端（voice_piper.py），
# 这条火山金属滤镜链保留作为手动可选项，未知取值按 "none" 处理并记一次 warning。
VOICE_CONFIG_PATH = Path(__file__).resolve().parent / "voice_config.json"
TIMBRE_MODES = ("none", "jarvis")
DEFAULT_TIMBRE_MODE = "none"
# FFmpeg 查找顺序：环境变量 JARVIS_VOICE_FFMPEG（显式指定时只认它）→ PATH（shutil.which）
# → 常见安装位置。生产 launchd 的 PATH 不含 /opt/homebrew/bin，所以必须有固定路径兜底。
# 结果进程内缓存（见 resolve_ffmpeg），不在每段合成时同步查文件系统。
FFMPEG_ENV = "JARVIS_VOICE_FFMPEG"
FFMPEG_FALLBACK_PATHS = (
    str(Path(__file__).resolve().parents[2] / "runtime" / "bin" / "ffmpeg"),
    "/opt/homebrew/bin/ffmpeg",
    "/usr/local/bin/ffmpeg",
    "/usr/bin/ffmpeg",
)
# 金属滤镜链移植自 GDDXX-Jarvis src/core/voice/jarvis_tts.py:44-48（MIT 许可）。
# GDDXX 对 Piper 的原始 float32 PCM 做两步处理：这条 FFmpeg 链，再用 numpy 单独做一次
# 峰值归一（TARGET_PEAK=0.97）。我们的输入输出都是 MP3（经网络管道），没有 numpy/
# soundfile 依赖，于是把增益补偿 + 峰值限制折进同一条 FFmpeg 链，一次子进程调用完成。
#
# 增益补偿：aecho（in 0.8 × out 0.85）和 chorus（in 0.4 × out 0.6）的干声增益相乘约
# 0.16（≈ -16 dB），回声/合唱声部只补回一部分。2026-10-23 沙盒 ffmpeg 4.4.2 实测（ebur128
# 综合响度 LUFS，处理前 → 只有滤镜链 → 加 +13 dB 后）：真人/TTS 语音 5 段
# -15.9→-28.8→-16.0、-19.7→-32.6→-19.6、-20.1→-33.2→-20.1、-19.8→-30.7→-17.7、
# -26.9→-39.7→-26.7；粉噪声 -28.0→-40.7→-27.7。即滤镜链本身降 11–13 LU，+13 dB 后差值
# 在 ±2.1 LU 内。之后 alimiter 只限峰（level=disabled：关掉它的自动电平，不做额外放大/缩小）。
# limit=0.89（-1 dBFS）而不是 GDDXX 的 0.97：限幅器只管滤镜输出的采样峰值，之后 libmp3lame
# 重编码与播放端重采样会让真峰值再上浮。2026-10-23 沙盒实测峰值 -1 dBFS 的扫频输入：0.97 时
# 真峰值 +1.2 dBTP，0.89 时 +0.4 dBTP、解码采样峰值 0.91；语音样本（AM 粉噪声，含峰值
# -0.4 dBFS 的响亮样本）不触发限幅，两种 limit 下响度差都 ≤0.1 LU。
# 想调金属感强度：改 aecho 的回声衰减（0.45|0.32|0.12）或 chorus 的深度；改了滤镜就要重测
# 并同步调 TIMBRE_GAIN_DB（test_jarvis_timbre_keeps_loudness_within_3_db 会把关）。
TIMBRE_GAIN_DB = 13
TIMBRE_FILTER_CHAIN = (
    "aecho=0.8:0.85:20|45|70:0.45|0.32|0.12,"
    "chorus=0.4:0.6:45:0.2:0.18:1.2,"
    "bass=g=4:f=110,treble=g=2.5,highpass=f=90,lowpass=f=8500,"
    f"volume={TIMBRE_GAIN_DB}dB,"
    "alimiter=limit=0.89:level=disabled"
)
TIMBRE_FFMPEG_TIMEOUT = 5.0
# 同时在跑的 ffmpeg 子进程上限（每个事件循环一个信号量，懒创建）。
TIMBRE_MAX_CONCURRENCY = 3
# 无法从输入帧头读出参数时的兜底（与火山请求参数 sample_rate=24000、单声道一致）。
_TIMBRE_DEFAULT_KBPS = 64
# 节流同类失败日志：ffmpeg 持续不可用时不要每句话刷一条 warning。
_TIMBRE_WARNING_INTERVAL = 60.0
_last_timbre_warning_at = 0.0
_ffmpeg_resolved = False
_ffmpeg_path: str | None = None
_timbre_semaphores: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)

# 协议常量
_MT_CLIENT_FULL = 0x01
_MT_SERVER_FULL = 0x09
_MT_SERVER_AUDIO = 0x0B
_MT_SERVER_ERROR = 0x0F
_FL_WITH_EVENT = 0x04
_COMP_NONE = 0x00
_COMP_GZIP = 0x01


# ---------------------------------------------------------------------------
# 帧构建 / 解析
# ---------------------------------------------------------------------------


def _build(msg_type: int, event: int, payload: bytes, session: str | None = None) -> bytes:
    header = bytes([0x11, (msg_type << 4) | _FL_WITH_EVENT, 0x11, 0x00])
    body = struct.pack(">i", event)
    if session:
        s = session.encode()
        body += struct.pack(">I", len(s)) + s
    packed = gzip.compress(payload)
    body += struct.pack(">I", len(packed)) + packed
    return header + body


def _parse(msg: bytes | str) -> tuple[int, int | None, bytes]:
    """返回 (msg_type, event, payload)"""
    if isinstance(msg, str):
        msg = msg.encode()
    if len(msg) < 4:
        return -1, None, b""
    b1 = msg[1]
    mt, fl = b1 >> 4, b1 & 0x0F
    comp = msg[2] & 0x0F
    pos = 4
    ev: int | None = None
    if fl & _FL_WITH_EVENT:
        ev = struct.unpack(">i", msg[pos : pos + 4])[0]
        pos += 4
    # 跳过服务端 session_id（4 字节长度前缀 + 内容，最多 64 字节）
    if mt in (_MT_SERVER_FULL, _MT_SERVER_AUDIO, _MT_SERVER_ERROR) and len(msg) >= pos + 4:
        sid_len = struct.unpack(">I", msg[pos : pos + 4])[0]
        if 0 < sid_len <= 64 and len(msg) >= pos + 4 + sid_len + 4:
            pos += 4 + sid_len
    if len(msg) < pos + 4:
        return mt, ev, b""
    size = struct.unpack(">I", msg[pos : pos + 4])[0]
    data = msg[pos + 4 : pos + 4 + size]
    if comp == _COMP_GZIP and data:
        try:
            data = gzip.decompress(data)
        except Exception:
            pass
    return mt, ev, data


# ---------------------------------------------------------------------------
# 凭据读取
# ---------------------------------------------------------------------------


class VolcengineKeyError(RuntimeError):
    """火山 API Key 不可用；``reason`` 是可安全写进日志的固定代码（不含路径、不含 key）。

    取值与 ``voice_credentials.CredentialFileError.reason`` 一致：``key_missing`` /
    ``key_file_unsafe`` / ``key_file_unreadable``。RuntimeError 子类，兼容原有调用方。
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        self.code = reason
        hint = (
            f"set {DEFAULT_KEY_ENV} or write ~/.jarvis/{KEY_FILE_NAME}"
            if reason == "key_missing"
            else f"run: chmod 600 ~/.jarvis/{KEY_FILE_NAME} (owner-only regular file, no symlink)"
        )
        super().__init__(f"Volcengine API key unavailable ({reason}); {hint}")


def _read_key() -> str:
    """优先从 key 文件读取 API Key（0600/属主/防符号链接），文件不存在时才回退到环境变量。

    VOICE-003：此前优先读取环境变量，且读取 key 文件时完全不做权限/属主/符号链接校验
    （同目录 voice_dashscope/voice_stream_tts/voice_gateway 的密钥读取都有这层校验）。
    现在改为与它们一致：路径上只要有东西（包括悬空符号链接、指向文件的符号链接）就必须通
    过校验才能用，否则抛 ``VolcengineKeyError``（带 reason code）；只有路径上什么都没有
    （或文件为空）才落到环境变量，并记一条不含值的日志，方便事后审计这次用的是哪个来源。
    """
    from voice_credentials import CredentialFileError, read_owner_only_file

    key = ""
    try:
        key = read_owner_only_file(DEFAULT_KEY_PATH, encoding="ascii").strip()
    except CredentialFileError as exc:
        if exc.reason != "key_missing":
            raise VolcengineKeyError(exc.reason) from None
    if key:
        return key
    key = os.environ.get(DEFAULT_KEY_ENV, "").strip()
    if key:
        LOG.info("volcengine_key_source=env")
        return key
    raise VolcengineKeyError("key_missing")


def key_preflight() -> str:
    """启动预检：返回 ``"ok"`` 或 reason code；不返回、不记录 key 本身。阻塞 I/O，放线程里调。"""
    try:
        _read_key()
    except VolcengineKeyError as exc:
        return exc.reason
    return "ok"


def write_key(api_key: str) -> None:
    """将 API Key 写入 key 文件（仅 owner 可读）。"""
    DEFAULT_KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
    DEFAULT_KEY_PATH.write_text(api_key.strip() + "\n", encoding="ascii")
    DEFAULT_KEY_PATH.chmod(0o600)


# ---------------------------------------------------------------------------
# 贾维斯音色（timbre_fx）
# ---------------------------------------------------------------------------


def _read_timbre_mode() -> str:
    """读取 voice_config.json 的 timbre_fx 键；缺文件/缺键默认 "none"。

    与 voice_dashscope._voice_parameters() 同样的宽容解析：文件缺失、JSON 格式错误、
    不是对象，都不应该让一轮合成失败，直接按默认处理。键存在但取值不是 "none"/"jarvis"
    才按 "none" 处理并记一次 warning（例如误填了别的字符串、数字、布尔值）。
    """
    try:
        parsed: Any = json.loads(VOICE_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return DEFAULT_TIMBRE_MODE
    if not isinstance(parsed, dict):
        return DEFAULT_TIMBRE_MODE
    config = cast(dict[str, Any], parsed)
    if "timbre_fx" not in config:
        return DEFAULT_TIMBRE_MODE
    value = config["timbre_fx"]
    if value in TIMBRE_MODES:
        return cast(str, value)
    LOG.warning("voice_timbre_unknown_mode mode_type=%s", type(value).__name__)
    return "none"


def _find_ffmpeg() -> str | None:
    override = os.environ.get(FFMPEG_ENV, "").strip()
    if override:
        # 显式指定就只认它：指错了按缺失处理，不悄悄换成别的 ffmpeg。
        return shutil.which(override)
    found = shutil.which("ffmpeg")
    if found is not None:
        return found
    for candidate in FFMPEG_FALLBACK_PATHS:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def resolve_ffmpeg() -> str | None:
    """返回 ffmpeg 可执行文件路径（缓存）；首次调用会查文件系统，在线程里调用更好。

    缓存在进程生命周期内有效：网关跑起来以后才装 ffmpeg 需要重启网关。
    """
    global _ffmpeg_resolved, _ffmpeg_path
    if not _ffmpeg_resolved:
        _ffmpeg_path = _find_ffmpeg()
        _ffmpeg_resolved = True
    return _ffmpeg_path


def reset_ffmpeg_cache() -> None:
    """测试用：清掉 resolve_ffmpeg() 的缓存。"""
    global _ffmpeg_resolved, _ffmpeg_path
    _ffmpeg_resolved = False
    _ffmpeg_path = None


async def _resolve_ffmpeg_async() -> str | None:
    if _ffmpeg_resolved:
        return _ffmpeg_path
    return await asyncio.to_thread(resolve_ffmpeg)


def timbre_runtime_status() -> tuple[str, bool]:
    """(timbre_fx 模式, ffmpeg 是否找到)；供网关启动日志用，阻塞 I/O，放线程里调。"""
    return _read_timbre_mode(), resolve_ffmpeg() is not None


# MPEG 音频帧头（Layer III）表。版本位：0=MPEG2.5，2=MPEG2，3=MPEG1（1 保留）。
_MP3_SAMPLE_RATES = {
    3: (44100, 48000, 32000),
    2: (22050, 24000, 16000),
    0: (11025, 12000, 8000),
}
_MP3_KBPS_V1 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
_MP3_KBPS_V2 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)


def _id3v2_size(data: bytes) -> int:
    """开头若是 ID3v2 标签，返回标签总长度，否则 0。"""
    if len(data) < 10 or not data.startswith(b"ID3"):
        return 0
    size_bytes = data[6:10]
    if any(b & 0x80 for b in size_bytes):
        return 0
    size = (size_bytes[0] << 21) | (size_bytes[1] << 14) | (size_bytes[2] << 7) | size_bytes[3]
    footer = 10 if data[5] & 0x10 else 0
    return 10 + size + footer


def _mp3_frame_header(data: bytes, offset: int) -> tuple[int, int, int, int] | None:
    """解析 offset 处的 Layer III 帧头：(采样率, 声道数, kbps, 帧长)；不是合法帧头返回 None。"""
    if len(data) < offset + 4:
        return None
    b0, b1, b2, b3 = data[offset : offset + 4]
    # 11 位帧同步 0xFFE
    if b0 != 0xFF or b1 & 0xE0 != 0xE0:
        return None
    version = (b1 >> 3) & 0x03
    layer = (b1 >> 1) & 0x03
    bitrate_index = b2 >> 4
    rate_index = (b2 >> 2) & 0x03
    if version == 1 or layer != 1 or bitrate_index in (0, 15) or rate_index == 3:
        return None
    sample_rate = _MP3_SAMPLE_RATES[version][rate_index]
    kbps = (_MP3_KBPS_V1 if version == 3 else _MP3_KBPS_V2)[bitrate_index]
    padding = (b2 >> 1) & 0x01
    channels = 1 if (b3 >> 6) == 0x03 else 2
    coefficient = 144 if version == 3 else 72
    frame_length = coefficient * kbps * 1000 // sample_rate + padding
    return sample_rate, channels, kbps, frame_length


def _is_vbr_tag_frame(data: bytes, offset: int, frame_length: int) -> bool:
    """offset 处的帧是不是 Xing/Info（LAME）或 VBRI（Fraunhofer）信息帧（不含音频）。

    Xing/Info 标记紧跟在帧头（+2 字节 CRC，若有）与 side info 之后：side info 长度
    MPEG1 单声道 17 / 双声道 32，MPEG2/2.5 单声道 9 / 双声道 17。VBRI 固定在帧头后 32 字节。
    这一帧的码率字段只是编码器随手填的（VBR 时常与实际音频码率差很多），不能当流码率用。
    """
    b1, b3 = data[offset + 1], data[offset + 3]
    mpeg1 = (b1 >> 3) & 0x03 == 3
    mono = (b3 >> 6) == 0x03
    side_info = (17 if mono else 32) if mpeg1 else (9 if mono else 17)
    crc = 0 if b1 & 0x01 else 2
    end = offset + frame_length
    xing = offset + 4 + crc + side_info
    if data[xing : min(xing + 4, end)] in (b"Xing", b"Info"):
        return True
    vbri = offset + 4 + 32
    return data[vbri : min(vbri + 4, end)] == b"VBRI"


def _representative_kbps(rates: list[int], version_table: tuple[int, ...]) -> int:
    """音频帧的代表码率：逐帧平均后取表里最接近的合法码率（并列取高）。

    CBR 时就是那个固定码率；VBR 时保住整段的比特预算——众数往往落在静音/轻声帧的
    低码率上（沙盒 lame -q:a 2 样本：众数 56k，逐帧平均 72k → 取 64k），按众数重编码会
    明显变糊；首帧（Xing 帧）码率则与实际相差可达 1/3。
    """
    if not rates:
        return 0
    mean = sum(rates) / len(rates)
    valid = [rate for rate in version_table if rate]
    return min(valid, key=lambda rate: (abs(rate - mean), -rate))


def _mp3_stream_info(data: bytes) -> tuple[int, int, int] | None:
    """(采样率, 声道数, kbps)：跳过 ID3v2 读第一个帧头；若数据够长还要求下一帧也同步。

    kbps 取自全部音频帧（跳过 Xing/Info/VBRI 信息帧，见 `_representative_kbps`），
    只有信息帧、没有音频帧时为 0（调用方用 `_TIMBRE_DEFAULT_KBPS` 兜底）。
    """
    offset = _id3v2_size(data)
    header = _mp3_frame_header(data, offset)
    if header is None:
        return None
    sample_rate, channels, first_kbps, frame_length = header
    following = offset + frame_length
    if len(data) >= following + 4 and _mp3_frame_header(data, following) is None:
        return None
    version_table = _MP3_KBPS_V1 if sample_rate in _MP3_SAMPLE_RATES[3] else _MP3_KBPS_V2
    rates: list[int] = []
    position = offset
    current: tuple[int, int, int, int] | None = header
    while current is not None and position + current[3] <= len(data):
        if current[:2] != (sample_rate, channels):
            break
        if not _is_vbr_tag_frame(data, position, current[3]):
            rates.append(current[2])
        position += current[3]
        current = _mp3_frame_header(data, position)
    if not rates and not _is_vbr_tag_frame(data, offset, frame_length):
        # 单个不完整的帧（数据被截断）：只能信它自己的帧头。
        rates.append(first_kbps)
    return sample_rate, channels, _representative_kbps(rates, version_table)


def looks_like_mp3(data: bytes) -> bool:
    """是否以 MP3 帧（0xFFE 帧同步，可选前置 ID3v2 标签）开头。只看 "ID3" 三个字节不算数。"""
    return _mp3_stream_info(data) is not None


def _warn_timbre_failed(reason: str) -> None:
    """节流：ffmpeg 持续失败时每 _TIMBRE_WARNING_INTERVAL 秒最多记一条 warning。"""
    global _last_timbre_warning_at
    now = time.monotonic()
    if now - _last_timbre_warning_at < _TIMBRE_WARNING_INTERVAL:
        return
    _last_timbre_warning_at = now
    LOG.warning("tts_timbre_failed reason=%s", reason)


def _timbre_semaphore() -> asyncio.Semaphore:
    """当前事件循环专属的并发上限（懒创建；测试里每个 asyncio.run 都是新循环）。"""
    loop = asyncio.get_running_loop()
    semaphore = _timbre_semaphores.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(TIMBRE_MAX_CONCURRENCY)
        _timbre_semaphores[loop] = semaphore
    return semaphore


def _timbre_argv(ffmpeg: str, sample_rate: int, channels: int, kbps: int) -> list[str]:
    """ffmpeg 参数：保持原采样率/声道/码率，不写 ID3v2、不写 Xing 头（多段可直接拼接）。"""
    return [
        ffmpeg,
        "-nostdin",
        "-hide_banner",
        "-v",
        "error",
        "-f",
        "mp3",
        "-i",
        "pipe:0",
        "-af",
        TIMBRE_FILTER_CHAIN,
        "-map_metadata",
        "-1",
        "-c:a",
        "libmp3lame",
        "-ar",
        str(sample_rate),
        "-ac",
        str(channels),
        "-b:a",
        f"{kbps}k",
        "-id3v2_version",
        "0",
        "-write_xing",
        "0",
        "-f",
        "mp3",
        "pipe:1",
    ]


async def _reap(proc: asyncio.subprocess.Process | None) -> None:
    """子进程还没结束就 kill，并在 shield 下等它退出（被取消也不留孤儿/僵尸）。"""
    if proc is None or proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    await asyncio.shield(proc.wait())


async def _run_timbre(mp3_bytes: bytes, *, timeout: float = TIMBRE_FFMPEG_TIMEOUT) -> bytes | None:
    """对一段完整 MP3 过一次金属滤镜链；成功返回处理后的 MP3，任何失败返回 None。

    不抛普通异常：ffmpeg 不存在、输入不是 MP3、非零退出、输出不是合法 MP3、超时，都返回
    None 并记一条节流后的 warning。asyncio.CancelledError（打断）照常向上传播，但
    finally 里一定先 kill + 等待子进程退出。信号量等待也计入 timeout。
    """
    if not mp3_bytes:
        return None
    ffmpeg_path = await _resolve_ffmpeg_async()
    if ffmpeg_path is None:
        _warn_timbre_failed("ffmpeg_not_found")
        return None
    info = _mp3_stream_info(mp3_bytes)
    if info is None:
        _warn_timbre_failed("input_not_mp3")
        return None
    sample_rate, channels, kbps = info
    argv = _timbre_argv(ffmpeg_path, sample_rate, channels, kbps or _TIMBRE_DEFAULT_KBPS)

    proc: asyncio.subprocess.Process | None = None
    stdout = b""
    returncode: int | None = None
    try:
        async with asyncio.timeout(timeout), _timbre_semaphore():
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
                stdout, _stderr = await proc.communicate(input=mp3_bytes)
                returncode = proc.returncode
            finally:
                await _reap(proc)
    except TimeoutError:
        _warn_timbre_failed("timeout")
        return None
    except (OSError, ValueError) as exc:
        _warn_timbre_failed(type(exc).__name__)
        return None

    if returncode != 0:
        _warn_timbre_failed(f"exit_{returncode}")
        return None
    output_info = _mp3_stream_info(stdout)
    if (
        stdout.startswith(b"ID3")
        or output_info is None
        or output_info[:2] != (sample_rate, channels)
    ):
        _warn_timbre_failed("invalid_output")
        return None
    return stdout


async def apply_jarvis_timbre(mp3_bytes: bytes, *, timeout: float = TIMBRE_FFMPEG_TIMEOUT) -> bytes:
    """`_run_timbre` 的"绝不变哑"包装：失败时原样返回未处理的输入。

    金属滤镜链移植自 GDDXX-Jarvis `src/core/voice/jarvis_tts.py:44-48`（MIT 许可）。
    """
    processed = await _run_timbre(mp3_bytes, timeout=timeout)
    return mp3_bytes if processed is None else processed


# ---------------------------------------------------------------------------
# 核心流式适配器
# ---------------------------------------------------------------------------


class VolcengineTTS:
    """火山 seed-tts-2.0 TTS 适配器，接口与 BailianSpeech 兼容。

    用法：
        tts = VolcengineTTS()
        async for chunk in tts.synthesize("Sir，网关已连接。"):
            # chunk 是 MP3 字节
            ...
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        voice: str = DEFAULT_VOICE,
        resource: str = _RESOURCE,
        sample_rate: int = 24000,
        speech_rate: int = 0,
        audio_format: str = "mp3",
        timbre_mode: str | None = None,
    ) -> None:
        self._api_key = api_key  # None 则运行时读取
        self.voice = voice
        self.resource = resource
        self.sample_rate = sample_rate
        self.speech_rate = speech_rate
        self.audio_format = audio_format
        # 读一次、缓存：配置在网关运行期间改动需要重启才生效，与 voice/voice_config.json
        # 的其它参数（rate/pitch/instruction）目前的加载时机一致。timbre_mode 显式传入
        # 时（主要供测试用）跳过文件读取。
        self.timbre_mode = timbre_mode if timbre_mode is not None else _read_timbre_mode()
        # 最近一个分段是否真的过了贾维斯滤镜（None=还没合成过）；网关状态 timbre_applied。
        self.timbre_applied: bool | None = None

    def _key(self) -> str:
        return self._api_key or _read_key()

    async def _synthesize_segment(self, text: str) -> AsyncIterator[bytes]:
        """跑一次 `_stream_raw()`；timbre_fx=jarvis 且有 ffmpeg 时整段过滤镜再切块 yield。

        jarvis 必须整段缓冲：aecho/chorus 这类带延迟线的效果器需要连续波形，逐个网络传输
        帧独立处理会在分段边界产生咔哒声/相位跳变。切块方式与 BailianSpeech.synthesize
        一致（65536 字节一块）。timbre_fx=none（或找不到 ffmpeg）时不缓冲，收到一块转发
        一块，保持原有的流式首包延迟。
        """
        ffmpeg_path = await _resolve_ffmpeg_async() if self.timbre_mode == "jarvis" else None
        if ffmpeg_path is None:
            if self.timbre_mode == "jarvis":
                _warn_timbre_failed("ffmpeg_not_found")
            self.timbre_applied = False
            async for chunk in self._stream_raw(text):
                yield chunk
            return
        raw = bytearray()
        async for chunk in self._stream_raw(text):
            raw.extend(chunk)
        audio = bytes(raw)
        processed = await _run_timbre(audio)
        self.timbre_applied = processed is not None
        if processed is not None:
            audio = processed
        for offset in range(0, len(audio), 65536):
            yield audio[offset : offset + 65536]

    async def _stream_raw(self, text: str) -> AsyncIterator[bytes]:
        """建连、握手、合成，逐块 yield MP3 音频字节。"""
        import websockets  # lazy import，避免启动时依赖

        key = self._key()
        headers = {
            "X-Api-Key": key,
            "X-Api-Resource-Id": self.resource,
            "X-Api-Connect-Id": str(uuid.uuid4()),
        }

        try:
            # proxy=None: Volcengine is a domestic endpoint; websockets>=15 would
            # otherwise pick up the system SOCKS proxy under launchd and fail
            # with "connecting through a SOCKS proxy requires python-socks".
            async with websockets.connect(
                _URL, additional_headers=headers, max_size=16 * 1024 * 1024, proxy=None
            ) as ws:
                # StartConnection (event=1)
                await ws.send(_build(_MT_CLIENT_FULL, 1, b"{}"))
                mt, ev, _ = _parse(await asyncio.wait_for(ws.recv(), 10))
                if ev != 50:
                    raise RuntimeError(f"StartConnection failed ev={ev}")

                sid = str(uuid.uuid4())
                cfg = {
                    "event": 100,
                    "namespace": "BidirectionalTTS",
                    "req_params": {
                        "speaker": self.voice,
                        "audio_params": {
                            "format": self.audio_format,
                            "sample_rate": self.sample_rate,
                        },
                        "speech_rate": self.speech_rate,
                    },
                }
                await ws.send(_build(_MT_CLIENT_FULL, 100, json.dumps(cfg).encode(), session=sid))
                mt, ev, data = _parse(await asyncio.wait_for(ws.recv(), 10))
                if ev != 150:
                    raise RuntimeError(f"StartSession failed ev={ev} data={data[:200]}")

                task = {
                    "event": 200,
                    "namespace": "BidirectionalTTS",
                    "req_params": {"text": text},
                }
                await ws.send(_build(_MT_CLIENT_FULL, 200, json.dumps(task).encode(), session=sid))
                await ws.send(_build(_MT_CLIENT_FULL, 102, b"{}", session=sid))

                while True:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), 30)
                    except TimeoutError:
                        LOG.warning("volcengine_tts: recv timeout")
                        return
                    mt, ev, data = _parse(raw)
                    if mt == _MT_SERVER_AUDIO and data:
                        yield data
                    elif mt == _MT_SERVER_ERROR:
                        raise RuntimeError(f"Volcengine TTS error: {data[:300]}")
                    elif mt == _MT_SERVER_FULL and ev == 152:  # SessionFinished
                        return

        except Exception as exc:
            LOG.error("volcengine_tts_error type=%s msg=%s", type(exc).__name__, str(exc)[:200])
            raise

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        """分块 yield MP3 字节（与 BailianSpeech.synthesize 接口一致）。

        文本超过 500 字按句切分后串行合成，保证顺序。每个分段各自是一次完整的
        `_stream_raw()` 调用 + 贾维斯音色处理（见 `_synthesize_segment`）。
        """
        MAX = 500
        if len(text) <= MAX:
            async for chunk in self._synthesize_segment(text):
                yield chunk
            return

        # 简单切分：按句号/问号/叹号
        import re

        parts = re.split(r"(?<=[。！？!?.])", text)
        buf = ""
        for part in parts:
            buf += part
            if len(buf) >= MAX:
                async for chunk in self._synthesize_segment(buf):
                    yield chunk
                buf = ""
        if buf:
            async for chunk in self._synthesize_segment(buf):
                yield chunk


# ---------------------------------------------------------------------------
# 自检
# ---------------------------------------------------------------------------


async def _self_test() -> dict[str, Any]:
    text = "Sir，网关连接正常，火山语音已经接通。"
    t0 = time.perf_counter()
    ttfb: float | None = None
    audio = bytearray()
    tts = VolcengineTTS()
    async for chunk in tts.synthesize(text):
        if ttfb is None:
            ttfb = (time.perf_counter() - t0) * 1000
        audio.extend(chunk)
    total = (time.perf_counter() - t0) * 1000
    return {
        "ok": bool(audio),
        "ttfb_ms": round(ttfb or 0),
        "total_ms": round(total),
        "audio_bytes": len(audio),
    }


if __name__ == "__main__":
    import asyncio

    result = asyncio.run(_self_test())
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result["ok"] else 1)


def self_evaluate() -> dict[str, Any]:
    """Offline declaration only; never opens the socket, reads the key or plays audio."""
    return {
        "module": "voice_volcengine",
        "domain": "Volcengine seed-tts-2.0 bidirectional streaming MP3 TTS adapter",
        "current_version": "1.0.0",
        "known_limitations": [
            "Latency figures (first chunk 700-850 ms, total 1150-1500 ms) come from one "
            "session on 2026-10-21, not a sustained measurement. timbre_fx defaults to "
            "'none' (unbuffered streaming, Sissi's untreated voice); when manually set to "
            "'jarvis' each segment is buffered whole before the FFmpeg pass, so the first "
            "chunk only leaves after the whole segment is synthesized (about the total "
            "synthesis time) plus the FFmpeg pass (20-110 ms for 3-8 s of audio in a "
            "2026-10-23 sandbox run, not yet measured on the owner's Mac).",
            "MP3 chunks only; no duplex PCM path, so interruption granularity is the chunk.",
            "The voice id is a fixed enrollment; no per-utterance voice choice or cloning.",
            "The API key comes from the owner-only key file (validated 0600/owner/no-symlink) "
            "or, only when that file is absent, the environment variable; no rotation logic.",
            "timbre_fx=jarvis depends on an ffmpeg binary (JARVIS_VOICE_FFMPEG, PATH, then "
            "/opt/homebrew/bin, /usr/local/bin, /usr/bin; resolved once per process); if it "
            "is missing, times out or fails, synthesis falls back to the untreated voice "
            "(throttled tts_timbre_failed warning) rather than erroring.",
            "No resident caller, mind provenance or KG projection is provided.",
        ],
        "improvement_directions": [
            "Measure latency and error rates across sessions before claiming targets.",
            "Attach synthesis/playback observations to the voice ledger.",
        ],
        "last_evaluated_at": None,
    }
