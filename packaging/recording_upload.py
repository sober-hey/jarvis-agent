"""recording_upload_v1: chunked long-recording upload and minutes handoff.

Contract sources, in precedence order:
  1. docs/contracts/CLIENT_REPLY_20261111.md §3 - the field shapes the client
     already decodes; where the older draft disagrees, it wins.
  2. docs/contracts/RECORDING_UPLOAD_CONTRACT.md §2-§8 - protocol, lifecycle,
     privacy, deletion, error codes.

Protocol shape (why the semantics look like S3 multipart, not tus): the
contract §1 comparison adopted the create -> numbered parts -> complete
semantics with per-part and whole-object SHA-256 (Amazon S3 multipart,
https://docs.aws.amazon.com/AmazonS3/latest/userguide/mpuoverview.html)
because the gateway's route allow-list and the client's fixed-index chunk
interface map naturally onto numbered parts. The per-chunk rule that a
checksum mismatch must discard the chunk without advancing progress follows
the tus checksum extension (https://tus.io/protocols/resumable-upload):
"a failed chunk MUST be discarded and the offset MUST NOT be updated".

Media assembly for media_layout="segments" uses the ffmpeg concat demuxer
with stream copy (https://ffmpeg.org/ffmpeg-formats.html#concat): the watch's
5-minute m4a segments share sample rate and channels, so -c copy is both
lossless and fast.

Privacy - the hard rule of this module: the transcript full text is never
fetched and never written anywhere on this machine, including logs and the
SQLite database. The production Lark backend NEVER passes --transcript or
--output-dir to lark-cli (watch_minutes.py's legacy flags are exactly what
this module must not use). Only minutes_url, summary and key_points are
stored, and only after the minutes backend returns them; summary_state says
whether they exist. The guard is a FIELD whitelist, not a whole-answer
discard: a parsed key that IS a transcript field (exact key match, escaped
keys included - they only read as "transcript" after json.loads) is dropped
and recorded on `transcript_dropped`, while the rest of the answer, summary
and key points included, still completes the job. A summary that merely
MENTIONS the word survives intact (Sir 2026-11-23: a whole-answer discard
threw the summary away together with the transcript).

Worker model: one background thread per store drives
queued -> running(stage) -> completed / failed / unknown, matching the
contract's single persistent submission worker. GET never triggers work
(or any expiry sweep - it is strictly read-only and only answers the
current view); "unknown" (external outcome not confirmable) never
auto-resubmits.

What this first phase deliberately does NOT do: silence trimming (time_map is
always null), speaker attribution, speaking-style learning, memory writes,
real-Lark verification, full worker crash recovery (an upload that was
started but never confirmed lands in unknown and is never resubmitted; see
the persisted upload intent + idempotency key in the worker), the 24h
failure-media sweep and the 30-day deletion-receipt expiry. See REPORT.md.
"""
from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import queue
import re
import shutil
import sqlite3
import stat
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SCHEMA_VERSION = 1
CONTRACT = "recording-upload/1"

CHUNK_SIZE = 1_048_576                 # 1 MiB, fixed (contract §2)
MAX_TOTAL_BYTES = 1_073_741_824        # 1 GiB
MAX_CHUNKS = 1024
MAX_DURATION_SECONDS = 21_600          # 6 hours
MAX_CREATE_BODY_BYTES = 16_384
MAX_CONTROL_BODY_BYTES = 4_096         # DELETE body bound (contract §7)
MAX_SEGMENTS = 72
EXPIRY_SECONDS = 72 * 3600             # fixed at creation, never extended
MAX_INFLIGHT_PUTS = 2                  # concurrent chunk PUTs per recording
MAX_UNFINISHED_PER_DEVICE = 2
MAX_PENDING_JOBS_PER_DEVICE = 2
QUEUE_LIMIT = 8
SUMMARY_MAX_CHARS = 8000
KEY_POINTS_MAX_ITEMS = 30
KEY_POINT_MAX_CHARS = 500
#: 记忆补写最多试这么多次；到顶置 skipped（手机可删）并记 memory_dead（B8/O33）。
MEMORY_MAX_ATTEMPTS = 6
POLL_DEADLINE_SECONDS = 6 * 3600       # feishu transcription may take hours
FFMPEG_TIMEOUT_SECONDS = 1800          # async media processing bound (30 min)
RETRY_AFTER_SECONDS = 30
# Another device of the same owner counts as "still writing" for this
# long. Beyond it, its row for the same recording id is an orphan of a
# previous install, not a live session, and must not block a new one.
ORPHAN_LIVE_SECONDS = 600
#: After this many failed archive attempts the recording is moved out of the
#: staging area into `<root>/kept/` and flagged for a human. It is NEVER deleted
#: unarchived - but it also does not get to squat on the staging disk forever.
ARCHIVE_MAX_ATTEMPTS = 5
#: Sir 2026-11-13: 不再另存百度网盘 —— 妙记本身就是云端那份。归档代码保留但
#: 默认关闭;要重新开启只需 JARVIS_ARCHIVE_ENABLED=1,删除门槛不受它影响。
ARCHIVE_ENABLED = os.environ.get("JARVIS_ARCHIVE_ENABLED") == "1"
# -- S2 / 2026-11-25: 录音跨设备号接管 ---------------------------------------
# 手机一天换三次设备号（登录会吊销旧设备），换号后旧行成了孤儿：新设备号再传
# 同一个 recording_id 会被当成"同 id 不同 manifest"回 409，客户端只能把 47 片
# 里的那几片从头再传一遍（生产上有一场 15.6 分钟的录音就卡在这儿）。
# 开关打开时，**同一 owner** 名下、`recording_id`/`total_sha256`/字节数/分片数/
# 分段清单全都一样的那条旧行，可以被新设备号接管：音频一个字节都不搬，只把分片
# 所有权与续传状态迁过来，旧行标 superseded_by 并置 expired。
# 关掉它（JARVIS_RECORDING_ADOPTION=0）就完全回到 2026-11-25 之前的行为：老客户
# 端拿到的每个字段、每个状态码都和以前一样（多出来的只有两个只读字段）。
RECORDING_ADOPTION_ENABLED = os.environ.get("JARVIS_RECORDING_ADOPTION", "1") == "1"
# -- P0-2: the numbers the client was told to wait for -----------------------
# Nightly quotas exist so a stuck loop cannot fill the disk overnight. The
# window is "night", keyed at 18:00 local: everything submitted from 18:00 to
# 05:59 counts against the same night, which is exactly how the phone batches.
# Overridable from the environment so an operator can tune a busy night without
# shipping code - the published numbers in /v1/recordings/limits always report
# whatever is actually in force.
# Sir 2026-11-14: 一天常不止 3 场,夜里不再限 3 场;磁盘水位照旧兜底。
NIGHTLY_MAX_SESSIONS = int(os.environ.get("JARVIS_WATCH_NIGHTLY_SESSIONS", "10"))
# Sir 2026-11-14: 2 GiB → 8 GiB(一场录音大约几十到几百 MB)
NIGHTLY_MAX_BYTES = int(os.environ.get("JARVIS_WATCH_NIGHTLY_BYTES",
                                       str(8 * 1024 * 1024 * 1024)))
NIGHT_KEY_HOUR = 18
# Below this much free space the store refuses new sessions instead of half
# writing them: a recording that cannot be assembled is worse than an honest
# "come back later".
MIN_FREE_BYTES = int(os.environ.get("JARVIS_WATCH_MIN_FREE_BYTES",
                                    str(5 * 1024 * 1024 * 1024)))
# Only exact Lark/Feishu HTTPS hosts are ever returned as minutes_url
# (contract §5); anything else from the backend is dropped to null.
MINUTES_HOST_SUFFIXES = ("feishu.cn", "larksuite.com")
FFMPEG_DEFAULT = "/Users/sober/.hermes/tools/ffmpeg-9.0.1-darwin-arm64/ffmpeg"
# Bound on any single lark-cli JSON answer (contract §5 privacy rule): a
# response larger than this is discarded before it is ever decoded or
# parsed, so a detail answer that grew a transcript can never be pulled
# into memory as structured data.
_MINUTE_URL_DIR = "minute_urls"
MINUTE_URL_KEEP = 256


def _minute_url_path(root: Path, minute_token: str) -> Path | None:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", minute_token or ""):
        return None
    return Path(root) / _MINUTE_URL_DIR / minute_token


def _store_minute_url(root: Path, minute_token: str, url: str) -> None:
    """Persist one token -> url pair as its own 0600 file (atomic replace)."""
    path = _minute_url_path(root, minute_token)
    if path is None:
        return
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, url.encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return
    # bound the directory: oldest (by mtime) out first
    try:
        files = sorted(path.parent.iterdir(), key=lambda item: item.stat().st_mtime)
        for stale in files[:-MINUTE_URL_KEEP]:
            stale.unlink(missing_ok=True)
    except OSError:
        pass


def _load_minute_url(root: Path, minute_token: str) -> str | None:
    path = _minute_url_path(root, minute_token)
    if path is None:
        return None
    try:
        url = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return url if url.startswith("https://") and len(url) <= 512 else None


def _memory_bus_accepts_recording() -> bool:
    """Whether the memory library knows scope=domain:recording / source=recording.

    Used to tell "the library is not installed" (unavailable, nothing to retry)
    from "this particular write lost the busy-timeout race" (failed, retry).
    """
    try:
        import memory_bus
    except Exception:  # noqa: BLE001
        return False
    try:
        if "recording" not in getattr(memory_bus, "SOURCES", ()):
            return False
        domains = getattr(memory_bus, "DOMAINS", ("recording",))
        if "recording" not in domains:
            return False
        return memory_bus.resolve_scope("domain:recording") is not None
    except Exception:  # noqa: BLE001
        return False


_MINUTE_URL_KEYS = ("minute_url", "url", "link", "share_url")


def _minute_url_from(obj: object) -> str | None:
    """The minutes link out of an upload/detail answer, only if it is https."""
    if not isinstance(obj, dict):
        return None
    for key in _MINUTE_URL_KEYS:
        value = obj.get(key)
        if isinstance(value, str) and value.startswith("https://") and len(value) <= 512:
            return value
    artifacts = obj.get("artifacts")
    if isinstance(artifacts, dict):
        return _minute_url_from(artifacts)
    return None


def _points_from_artifacts(artifacts: object) -> list[str] | None:
    """Key points from `+detail` artifacts: todos first, then chapter titles.

    lark-cli 1.0.99 has no `key_points` field; the AI products are
    artifacts.summary / todos / chapters / keywords (verified with
    `lark-cli skills read lark-meeting/references/lark-minutes-detail.md`).
    """
    if not isinstance(artifacts, dict):
        return None
    points: list[str] = []

    def add(value: object) -> None:
        if isinstance(value, str):
            text = value.strip()
        elif isinstance(value, dict):
            text = ""
            for key in ("content", "text", "title", "name"):
                candidate = value.get(key)
                if isinstance(candidate, str) and candidate.strip():
                    text = candidate.strip()
                    break
        else:
            return
        if text and len(points) < KEY_POINTS_MAX_ITEMS:
            points.append(text[:KEY_POINT_MAX_CHARS])

    for key in ("todos", "chapters"):
        items = artifacts.get(key)
        for item in items if isinstance(items, list) else []:
            add(item)
    return points or None


LARK_CLI_MAX_OUTPUT_BYTES = 262_144        # 256 KiB
# Field whitelist (Sir 2026-11-23): only these DECODED key names are a
# transcript field; matching is exact and key-only. json.loads turns an
# escaped key ("transcr\u0069pt") into a plain "transcript" before this
# runs, so the escaped form is caught here (r2). A summary that merely
# mentions the word is prose, not a transcript field, and is kept.
_TRANSCRIPT_FIELDS = frozenset({
    "transcript", "transcription", "transcripts",
    "transcript_file", "transcript_text", "subtitles",
})
# 3800 字上限（life-memory-r1 §7.2 B3）：一条录音进 domain:recording 的记忆正文。
RECORDING_MEMORY_MAX_CHARS = 3800
# 摘要压缩的每日调用上限（life-memory-r1 §7.2 B1，传给 light_judge）。
SUMMARY_COMPRESS_DAILY_CAP = 50
_SUMMARY_COMPRESS_PROMPT = (
    "把这段会议/录音摘要压缩到 1500 字以内，保留人名、数字、结论和待办，"
    "并给出不超过 10 条要点。只输出 JSON："
    '{"summary": 压缩后的摘要, "key_points": [要点1, 要点2]}。不要编造没提过的内容。'
)
# lark-cli answers are streamed in blocks of this size; the cumulative
# read is checked against LARK_CLI_MAX_OUTPUT_BYTES after every block.
_LARK_READ_BLOCK = 65_536

UUID4_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
HEX64_RE = re.compile(r"[0-9a-f]{64}")
SEGMENT_ID_RE = re.compile(r"[!-~]{1,64}")  # printable ASCII, no spaces
CONTENT_RANGE_RE = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$")

CREATE_FIELDS = frozenset({
    "schema_version", "recording_id", "created_at", "total_bytes",
    "total_sha256", "duration_seconds", "media_type", "media_layout",
    "title", "learn_speaking_style", "segments",
})
COMPLETE_FIELDS = frozenset({"schema_version", "upload_session_id",
                             "completion_id", "total_sha256"})
DELETE_FIELDS = frozenset({"schema_version", "deletion_id"})
SEGMENT_FIELDS = frozenset({"segment_id", "ordinal", "offset", "length",
                            "sha256", "duration_seconds"})

# External state machine (contract §3.3). uploading -> queued -> running ->
# completed/failed/unknown, plus deleting/deleted/expired off to the side.
TERMINAL_STATES = frozenset({"completed", "failed", "unknown"})


class RecordingError(Exception):
    """A refusal that maps to a documented status/code pair."""

    def __init__(self, status: int, code: str, retry_after: int | None = None,
                 headers: dict[str, str] | None = None) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.retry_after = retry_after
        self.headers = headers


def _unavailable() -> RecordingError:
    return RecordingError(503, "recording_unavailable",
                          retry_after=RETRY_AFTER_SECONDS)


LIMIT_HEADERS_RECORDING = {"X-Max-Recording-Bytes": str(MAX_TOTAL_BYTES)}
LIMIT_HEADERS_DURATION = {"X-Max-Duration-Seconds": str(MAX_DURATION_SECONDS)}


# ---------------------------------------------------------------- helpers

_RFC3339_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[Tt](\d{2}):(\d{2}):(\d{2})(\.\d+)?"
    r"(?:([Zz])|([+-]\d{2}):(\d{2}))$"
)


def parse_rfc3339(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    m = _RFC3339_RE.fullmatch(value)
    if m is None:
        return None
    if m.group(9) is not None:
        # RFC3339 time-numoffset: hours 00-23, minutes 00-59. Python's
        # fromisoformat NORMALIZES out-of-range minutes (+01:60 silently
        # becomes +02:00), so the range is enforced here, before the
        # parse ever runs (r3).
        if abs(int(m.group(9))) > 23 or int(m.group(10)) > 59:
            return None
    frac = (m.group(7) or "")[:7]
    offset = "+00:00" if m.group(8) else "%s:%s" % (m.group(9), m.group(10))
    iso = "%s-%s-%sT%s:%s:%s%s%s" % (m.group(1), m.group(2), m.group(3),
                                     m.group(4), m.group(5), m.group(6),
                                     frac, offset)
    try:
        moment = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    try:
        # The UTC conversion itself can overflow (year 1 with a positive
        # offset, year 9999 with a negative one): that is invalid input,
        # not an unhandled exception.
        return moment.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _utc_s(moment: datetime | None = None) -> str:
    return (moment or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rfc3339_from_epoch(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical(obj: object) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def _is_number(value: object) -> bool:
    # Python ints are arbitrary precision: never route one through
    # math.isfinite (which converts to float and raises OverflowError on
    # a legal huge JSON integer). Only floats need the finiteness check.
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, float) and math.isfinite(value)


def _owner_key(owner: object) -> str:
    """令牌主体的规范化写法（S2 / 2026-11-25）。

    接管只发生在**同一 owner** 名下的两条行之间。网关没传 owner 时（老客户端、
    单机单 owner 的既有部署）这里给出空串，两条匿名行算同一主体；只要有一边带了
    明确主体，两边就必须一字不差 —— "不知道是谁" 永远不等于 "是同一个人"。
    """
    return owner.strip() if isinstance(owner, str) else ""


def _ranges(have: set[int], count: int) -> tuple[list[list[int]], list[list[int]]]:
    def compress(seq: list[int]) -> list[list[int]]:
        out: list[list[int]] = []
        for i in seq:
            if out and i == out[-1][1] + 1:
                out[-1][1] = i
            else:
                out.append([i, i])
        return out

    received = compress(sorted(have))
    missing = compress(sorted(set(range(count)) - have))
    return received, missing


def _max_contiguous(have: set[int]) -> int:
    index = -1
    while (index + 1) in have:
        index += 1
    return index


# ---------------------------------------------------------------- minutes backend

class MinutesBackendError(Exception):
    """Backend failure; `uncertain` marks an unknown external outcome."""

    def __init__(self, code: str, uncertain: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.uncertain = uncertain


class MinutesBackend:
    """Replaceable minutes-submission interface (P1 production: lark-cli).

    upload_audio -> file_token; create_minutes -> minute_token;
    fetch_minutes -> {"ready": bool, "url": str|None, "summary": str|None,
    "key_points": list[str]|None}. Errors raise MinutesBackendError; an
    uncertain=True error means the external side effect may or may not have
    happened (the job must go to `unknown`, never auto-resubmit).
    """

    def upload_audio(self, path: Path, title: str) -> str:
        raise NotImplementedError

    def create_minutes(self, file_token: str) -> str:
        raise NotImplementedError

    def _remember_minute_url(self, minute_token: str, data: dict[str, Any]) -> None:
        """Keep the +upload answer's minute_url so +detail can return it later."""
        url = _minute_url_from(data)
        if url is None:
            return
        with self._minute_url_lock:
            self._minute_urls[minute_token] = url
            if len(self._minute_urls) > 256:  # bound: oldest out first
                for key in list(self._minute_urls)[:64]:
                    self._minute_urls.pop(key, None)
            # 进程内 dict 撑不过一次重启，而 +detail 不回链接：按 token 一文件落盘，
            # 让"create 之后进程重启"不丢链接。一 token 一文件（不用单个大 JSON）
            # 是为了不在多进程并发时整份重写、丢掉别人的条目。
            _store_minute_url(self.root, minute_token, url)

    def fetch_minutes(self, minute_token: str) -> dict[str, Any]:
        raise NotImplementedError


def minutes_url_allowed(url: object) -> bool:
    """Contract §5: only an exact https URL on a configured Lark/Feishu
    host may ever reach the client. Parsed with the standard urlsplit (a
    hand-rolled split can be talked into a different host by a backslash
    or userinfo), rejecting backslashes, control characters, userinfo and
    malformed/out-of-range ports before the host comparison. A port is
    only ever allowed when it is the HTTPS default 443 (written or not):
    a trusted host on any other port is not a trusted jump target."""
    if not isinstance(url, str) or not url.startswith("https://"):
        return False
    if "\\" in url or "\x7f" in url:
        return False
    if any(ord(character) < 0x20 for character in url):
        return False
    try:
        parts = urlsplit(url)
        if parts.username is not None or parts.password is not None:
            return False
        port = parts.port  # ValueError on a malformed port
        if port is not None and port != 443:
            # Only the HTTPS default port is acceptable: an explicit
            # non-443 port is a refusal even on an allowed host.
            return False
        host = parts.hostname
    except ValueError:
        return False
    if not isinstance(host, str):
        return False
    host = host.lower()
    return any(host == suffix or host.endswith("." + suffix)
               for suffix in MINUTES_HOST_SUFFIXES)


def _strip_transcript_fields(obj: object) -> tuple[object, bool]:
    """Remove transcript FIELDS from a PARSED JSON answer (field whitelist).

    Only a key that exactly names a transcript field is dropped: no string
    value is ever scanned, so a summary that says "the transcript covered…"
    or quotes Sir's words survives untouched (Sir 2026-11-23: the old
    substring scan threw the summary away with the transcript). A dropped
    key is recorded, never the content. Returns (sanitized object, whether
    anything was dropped).
    """
    if isinstance(obj, dict):
        clean: dict[Any, Any] = {}
        dropped = False
        for key, value in obj.items():
            if key in _TRANSCRIPT_FIELDS:
                dropped = True
                continue
            inner, inner_dropped = _strip_transcript_fields(value)
            clean[key] = inner
            dropped = dropped or inner_dropped
        return clean, dropped
    if isinstance(obj, list):
        items: list[Any] = []
        dropped = False
        for item in obj:
            inner, inner_dropped = _strip_transcript_fields(item)
            items.append(inner)
            dropped = dropped or inner_dropped
        return items, dropped
    return obj, False


def _summary_text(value: object) -> str | None:
    """The summary may arrive as a string or as an object holding content/text."""
    if isinstance(value, str):
        return value or None
    if isinstance(value, dict):
        for key in ("content", "text"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate
    return None


_BULLET_RE = re.compile(r"^\s*(?:[-•·*]|\d+[.)、])\s*")


def _points_from_summary(summary: str) -> list[str]:
    """Bullet lines of a summary, used when the answer has no key_points field."""
    points: list[str] = []
    for line in summary.splitlines():
        match = _BULLET_RE.match(line)
        if match is None:
            continue
        text = line[match.end():].strip()
        if text:
            points.append(text)
    return points


def _kill_process_group(process: Any) -> None:
    """Kill the child and everything it started.

    The backend spawns every command in its own session, so the group kill
    reaches grandchildren that inherited the stdout pipe - the reason a plain
    ``process.kill()`` could leave ``_read_capped_output`` blocked forever.
    """
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (OSError, AttributeError):
        try:
            process.kill()
        except OSError:
            pass


def _read_capped_output(stream: Any, cap: int) -> tuple[bytes, bool, int]:
    """Stream a CLI answer in bounded blocks.

    The cumulative size is checked after EVERY block: the moment it passes
    `cap` the read stops and (b"", True, total) is returned so the caller
    kills the child - at most `cap` plus one block is ever held in memory,
    never the whole answer. The oversize bytes are discarded, not decoded.
    Returns (data, exceeded, total_read)."""
    blocks: list[bytes] = []
    total = 0
    while True:
        block = stream.read(_LARK_READ_BLOCK)
        if not block:
            return b"".join(blocks), False, total
        total += len(block)
        if total > cap:
            return b"", True, total
        blocks.append(block)


#: Lark error subtypes we can act on: they mean "the request was refused", so a
#: retry is pointless and the job is definitely failed rather than unconfirmed.
_DEFINITE_LARK_ERRORS = frozenset({
    "quota_exceeded", "missing_scopes", "need_user_authorization",
    "field validation failed", "invalid_param", "permission_denied",
    "not_found", "invalid_file_token",
})


def _nested_lark_error(data: dict[str, Any]) -> str | None:
    """Find a failure the CLI buried inside `data`, if any.

    Shapes seen in the wild: `data.minutes[] = {"error": {...}}` and
    `data.minutes[] = {"error": "field validation failed"}`.
    """
    minutes = data.get("minutes")
    for item in minutes if isinstance(minutes, list) else []:
        if not isinstance(item, dict):
            continue
        issue = item.get("error")
        if issue is None:
            continue
        if isinstance(issue, str) and issue.strip():
            return issue.strip()
        if isinstance(issue, dict):
            for key in ("subtype", "code", "message", "msg"):
                value = issue.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    direct = data.get("error")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    if isinstance(direct, dict):
        for key in ("subtype", "code", "message", "msg"):
            value = direct.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


class LarkCliBackend(MinutesBackend):
    """Production backend: the same lark-cli drive/minutes calls watch_minutes
    uses, minus every flag that would write a transcript to disk. The CLI
    binary, the `enabled` marker and the config dir follow the existing
    JARVIS_WATCH_MINUTES_DIR layout, so both entry points share one Lark
    login. Real-CLI behaviour is unverified in this phase (REPORT.md).

    Every JSON answer is bounded (LARK_CLI_MAX_OUTPUT_BYTES) and transcript
    FIELDS are dropped from the parsed object (see _call): the verbatim text
    never reaches the store, while the summary that came with it still does."""

    def __init__(self, root: Path) -> None:
        self.root = root
        # True when the last _call dropped a decoded transcript field
        # (r2): the drop is recorded without ever keeping the content.
        self.transcript_dropped = False
        # minute_token -> minute_url, from +upload (see _remember_minute_url).
        self._minute_urls: dict[str, str] = {}
        self._minute_url_lock = threading.Lock()

    def _configured(self) -> bool:
        return (self.root / "enabled").is_file() and (self.root / "lark-cli").is_file()

    def _call(self, cwd: Path, *arguments: str, timeout: int,
              pass_fds: tuple[int, ...] = ()) -> dict[str, Any]:
        if not self._configured():
            # A definite refusal: nothing was sent to Lark.
            raise MinutesBackendError("lark_not_configured")
        environment = {key: os.environ[key] for key in
                       ("HOME", "USER", "PATH", "LANG", "TMPDIR") if key in os.environ}
        environment["LARKSUITE_CLI_CONFIG_DIR"] = str(self.root / "config-lark")
        try:
            process = subprocess.Popen(
                [str(self.root / "lark-cli"), *arguments, "--as", "user",
                 "--format", "json"],
                cwd=str(cwd), env=environment, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                # Own session: killing the group takes any grandchild that
                # inherited the pipe with it, so the read cannot stay blocked
                # once the direct child is gone.
                start_new_session=True, pass_fds=pass_fds)
        except OSError:
            raise MinutesBackendError("lark_unconfirmed", uncertain=True) from None
        timed_out = False
        # One monotonic deadline for the child's COMPLETE lifecycle (r3):
        # it bounds the read, the reap, and the watchdog timer alike.
        deadline = time.monotonic() + timeout

        def _deadline() -> None:
            # Kill at the deadline: a blocked read on the pipe then
            # unblocks, and the half-finished answer is never trusted.
            nonlocal timed_out
            timed_out = True
            _kill_process_group(process)

        watchdog = threading.Timer(timeout, _deadline)
        watchdog.daemon = True
        watchdog.start()
        try:
            try:
                # Response bound (privacy hard rule), as a STREAMING read
                # limit: the answer is read in blocks and the cumulative
                # size is checked after every one - a child that spews past
                # the cap is killed AT the cap, never buffered whole into
                # memory first (r2).
                output_bytes, exceeded, _total = _read_capped_output(
                    process.stdout, LARK_CLI_MAX_OUTPUT_BYTES)
            except OSError:
                output_bytes, exceeded = b"", True
            if timed_out:
                # Killed at the deadline: reap (SIGKILL makes this prompt)
                # and classify - the work may or may not have landed
                # externally, so unknown, never a resubmit.
                process.wait()
                raise MinutesBackendError("lark_unconfirmed", uncertain=True)
            if exceeded:
                # The answer crossed the read cap mid-stream: kill the
                # child and discard the bytes. The command already ran,
                # so the outcome is unknown - never a resubmit.
                try:
                    process.kill()
                except OSError:
                    pass
            # r3: the reap is bounded by the SAME deadline. A child that
            # closed stdout but keeps running used to park process.wait()
            # forever (the watchdog was already cancelled when the read
            # ended); now the remaining budget applies, the child is
            # killed and reaped, and the outcome is classified unknown.
            remaining = deadline - time.monotonic()
            try:
                returncode = process.wait(timeout=max(remaining, 0.0))
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    process.kill()
                except OSError:
                    pass
                process.wait()
                raise MinutesBackendError("lark_unconfirmed",
                                          uncertain=True) from None
            if exceeded:
                raise MinutesBackendError("lark_unconfirmed", uncertain=True)
        finally:
            # Only now, with the process confirmed reaped, does the
            # watchdog stand down: it covers the child's complete
            # lifecycle (r3), not just the read.
            watchdog.cancel()
        # Field whitelist, decoded path: escaped key names only become
        # "transcript" AFTER parsing, so the parsed object is checked
        # recursively and any transcript FIELD is dropped before it can be
        # kept or stored, recorded on `transcript_dropped` (never the
        # content). Prose is not touched (Sir 2026-11-23): the old
        # raw-byte "drop the whole answer" path is gone, so a summary that
        # arrives next to a transcript field still completes the job.
        try:
            output = json.loads(output_bytes)
        except ValueError:
            # Exit status unknown meaning: treat as unconfirmed, not failed.
            raise MinutesBackendError("lark_unconfirmed", uncertain=True) from None
        if not isinstance(output, dict):
            raise MinutesBackendError("lark_unconfirmed", uncertain=True)
        output, dropped = _strip_transcript_fields(output)
        if dropped:
            self.transcript_dropped = True
        if not isinstance(output, dict):
            # Unreachable (a sanitized dict stays a dict); keeps the
            # narrowing honest.
            raise MinutesBackendError("lark_unconfirmed", uncertain=True)
        if returncode != 0 or output.get("ok") is False:
            issue = output.get("error")
            subtype = issue.get("subtype") if isinstance(issue, dict) else None
            if subtype in {"quota_exceeded", "missing_scopes",
                           "need_user_authorization"}:
                raise MinutesBackendError(subtype)
            # The command already ran; a generic non-zero exit or error
            # answer cannot prove the request never reached Lark (the
            # external side effect may have happened): unknown, never a
            # definite failure, never an auto-resubmit.
            raise MinutesBackendError("lark_unconfirmed", uncertain=True)
        data = output.get("data")
        if not isinstance(data, dict):
            # An unusable answer after the command ran: unknown.
            raise MinutesBackendError("lark_unconfirmed", uncertain=True)
        # CLIENT P1-1 ②: lark-cli reports per-item failures INSIDE data -
        # `data.minutes[].error` - while the envelope still says ok:true. Reading
        # only the top-level `error` turned a hard validation failure into
        # "unknown", which parks the job until someone looks at it. Any nested
        # error we recognise is raised as itself; anything else stays unknown,
        # because the command already ran and may have landed.
        nested = _nested_lark_error(data)
        if nested is not None:
            if nested in _DEFINITE_LARK_ERRORS:
                raise MinutesBackendError(nested)
            raise MinutesBackendError("lark_unconfirmed", uncertain=True)
        return data

    def upload_audio(self, path: Path, title: str, *,
                     fd: int | None = None) -> str:
        if fd is not None:
            # The caller holds a verified descriptor: hand the child that exact
            # inode instead of a path it would have to resolve again.
            data = self._call(path.parent, "drive", "+upload", "--file",
                              "/dev/fd/%d" % fd, "--name", title,
                              timeout=120, pass_fds=(fd,))
        else:
            data = self._call(path.parent, "drive", "+upload", "--file",
                              str(path), "--name", title, timeout=120)
        token = data.get("file_token")
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", token):
            # The upload already went out; a missing/invalid token only
            # means we cannot prove or reuse the result: unknown.
            raise MinutesBackendError("lark_unconfirmed", uncertain=True)
        return token

    def create_minutes(self, file_token: str) -> str:
        data = self._call(Path(tempfile.gettempdir()), "minutes", "+upload",
                          "--file-token", file_token, timeout=60)
        # CLIENT P1-1 ①: the answer carries BOTH ids, and they are not
        # interchangeable - feeding the upload's file_token back as a
        # --minute-tokens value made every later +detail call fail with
        # "field validation failed". Take the minute token from wherever the
        # CLI put it, and refuse anything that is just the file token again.
        candidates: list[Any] = [data.get("minute_token")]
        minutes = data.get("minutes")
        for item in minutes if isinstance(minutes, list) else []:
            if isinstance(item, dict):
                candidates.append(item.get("minute_token"))
        for candidate in candidates:
            if not isinstance(candidate, str):
                continue
            token = candidate.strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", token):
                continue
            if token == file_token:
                # Not a minute at all: the upload token came back under a
                # minute-ish key. Never store it.
                continue
            # +upload 同时回 minute_url（CLI 文档「输出结果示例」），而 +detail
            # 不回链接。链接是 Sir 要进记忆的三样之一，所以在这里记下按 token 取。
            self._remember_minute_url(token, data)
            return token
        # A minute may already exist externally without a usable token:
        # unknown, so no resubmit can create a second one.
        raise MinutesBackendError("lark_unconfirmed", uncertain=True)

    def fetch_minutes(self, minute_token: str) -> dict[str, Any]:
        # `--summary` is REQUIRED for the CLI to return summary/key_points at
        # all (lark-cli 1.0.99: they are opt-in flags); still never
        # --transcript / --output-dir - the verbatim text must not be fetched.
        # 2026-11-24 真机核对（`lark-cli minutes +detail --help`，1.0.99）：
        # 产物 flag 是 --summary / --todo / --chapter / --keyword / --transcript，
        # 输出在 data.minutes[].artifacts.{summary,todos,chapters,keywords}。
        # 只要摘要+要点所需的三个；--transcript / --output-dir 永远不传。
        data = self._call(Path(tempfile.gettempdir()), "minutes", "+detail",
                          "--minute-tokens", minute_token, "--summary", "--todo",
                          "--chapter", timeout=30)
        minutes = data.get("minutes")
        entry = next((item for item in (minutes if isinstance(minutes, list) else [])
                      if isinstance(item, dict)
                      and item.get("minute_token") == minute_token), None)
        if entry is None:
            # The call succeeded but no detail row for this minute yet.
            return {"ready": False, "url": None, "summary": None, "key_points": None}
        url = _minute_url_from(entry)
        if url is None:
            url = _minute_url_from(data)
        if url is None:
            with self._minute_url_lock:
                url = self._minute_urls.get(minute_token)
            if url is None:
                url = _load_minute_url(self.root, minute_token)
        summary = _summary_text(entry.get("summary"))
        if summary is None:
            artifacts = entry.get("artifacts")
            if isinstance(artifacts, dict):
                summary = _summary_text(artifacts.get("summary"))
        key_points = entry.get("key_points")
        if not (isinstance(key_points, list)
                and all(isinstance(item, str) for item in key_points)):
            key_points = None
        if key_points is None:
            # 真机形状：要点在 artifacts.todos / artifacts.chapters（章节标题）。
            key_points = _points_from_artifacts(entry.get("artifacts"))
        if key_points is None and summary:
            # Points are not always a separate field: take the bullet lines
            # of the summary rather than reporting none.
            key_points = _points_from_summary(summary)[:KEY_POINTS_MAX_ITEMS] or None
        # Field whitelist: only these four keys ever leave this method, so
        # nothing else in the answer (transcript fields included) can be
        # carried further than here.
        return {"ready": True, "url": url, "summary": summary,
                "key_points": key_points}


# ---------------------------------------------------------------- schema

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS recordings (
        device TEXT NOT NULL,
        recording_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        total_bytes INTEGER NOT NULL,
        total_sha256 TEXT NOT NULL,
        duration_seconds REAL NOT NULL,
        media_layout TEXT NOT NULL,
        title TEXT,
        manifest_json TEXT NOT NULL,
        request_digest TEXT NOT NULL,
        upload_session_id TEXT NOT NULL,
        state TEXT NOT NULL,
        stage TEXT,
        expires_at REAL NOT NULL,
        chunk_count INTEGER NOT NULL,
        job_id TEXT,
        completion_id TEXT,
        completion_digest TEXT,
        error_code TEXT,
        updated_at TEXT NOT NULL,
        file_token TEXT,
        upload_key TEXT,
        minute_token TEXT,
        minutes_url TEXT,
        summary TEXT,
        key_points_json TEXT,
        summary_state TEXT,
        summary_truncated INTEGER NOT NULL DEFAULT 0,
        cleanup_pending INTEGER NOT NULL DEFAULT 0,
        external_state TEXT NOT NULL DEFAULT 'not_started',
        learn_speaking_style INTEGER NOT NULL DEFAULT 0,
        deletion_id TEXT,
        deletion_digest TEXT,
        deletion_receipt_json TEXT,
        owner TEXT,
        chunk_dir_device TEXT,
        superseded_by TEXT,
        adopted_at TEXT,
        PRIMARY KEY (device, recording_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS chunks (
        device TEXT NOT NULL,
        recording_id TEXT NOT NULL,
        idx INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        length INTEGER NOT NULL,
        committed_at TEXT NOT NULL,
        PRIMARY KEY (device, recording_id, idx)
    )
    """,
)

_RECORDING_COLUMNS = (
    "device, recording_id, created_at, total_bytes, total_sha256,"
    " duration_seconds, media_layout, title, manifest_json, request_digest,"
    " upload_session_id, state, stage, expires_at, chunk_count, job_id,"
    " completion_id, completion_digest, error_code, updated_at, file_token,"
    " upload_key, minute_token, minutes_url, summary, key_points_json,"
    " summary_state, summary_truncated, cleanup_pending, external_state,"
    " learn_speaking_style, deletion_id, deletion_digest, deletion_receipt_json,"
    " archive_state, archive_path, archived_at, archive_attempts,"
    " memory_state, memory_refs,"
    # S2 / 2026-11-25：跨设备号接管（owner=令牌主体，chunk_dir_device=音频所在
    # 目录的归属设备号，superseded_by=被谁接管，adopted_at=接管时刻）。
    " owner, chunk_dir_device, superseded_by, adopted_at"
)


class _JobAborted(Exception):
    """The recording was deleted (or expired) mid-job; stop all side effects."""


class _FFmpegError(Exception):
    """Assembly produced no decodable m4a."""


class _AssemblyConflict(Exception):
    """An assembly output name already exists (a pre-planted file, a
    leftover, or a symlink): it is NEVER truncated or followed - the job
    refuses instead (r3, product-7)."""


# ---------------------------------------------------------------- store

def _opt(row: Any, column: str) -> Any:
    """Read a column that a just-migrated database may not have yet."""
    try:
        return row[column]
    except (IndexError, KeyError):
        return None


def _deletable(row: Any) -> bool:
    """May the phone delete its own copy of this recording?

    Two things must be true, and a third only when archiving is switched on:

    * 妙记 confirmed - the audio exists in Feishu, i.e. in the cloud;
    * 要点 written (or nothing to remember) - otherwise what was said is lost;
    * 归档 archived - only if netdisk archiving is enabled, because then the
      promise is "a copy lives on the netdisk too".
    """
    if _opt(row, "external_state") != "confirmed":
        return False
    if (_opt(row, "memory_state") or "not_requested") not in ("written", "skipped"):
        return False
    if ARCHIVE_ENABLED:
        return _opt(row, "archive_state") in ("archived", "skipped")
    return True


def night_key(moment: datetime | None = None) -> str:
    """The night a submission belongs to (18:00 -> 05:59 is one night)."""
    moment = moment or datetime.now()
    shifted = moment + timedelta(hours=24 - NIGHT_KEY_HOUR)
    return shifted.date().isoformat()


def night_reset_at(moment: datetime | None = None) -> str:
    """When tonight's counters start again (next 18:00 local), ISO 8601."""
    moment = moment or datetime.now()
    today = moment.replace(hour=NIGHT_KEY_HOUR, minute=0, second=0, microsecond=0)
    reset = today if today > moment else today + timedelta(days=1)
    return reset.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def night_window_start_utc(moment: datetime | None = None) -> str:
    """Start of the current night in UTC, in the module's own timestamp format.

    Quotas must count by a clock the client cannot set, so the comparison uses
    the server-written `updated_at`, anchored at the night boundary.
    """
    moment = (moment or datetime.now()).astimezone()
    boundary = moment.replace(hour=NIGHT_KEY_HOUR, minute=0, second=0,
                              microsecond=0)
    if moment < boundary:
        boundary -= timedelta(days=1)
    return boundary.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def disk_free_bytes(path: str | Path) -> int:
    try:
        return int(shutil.disk_usage(str(path)).free)
    except OSError:
        # Unknown free space must not be treated as plenty.
        return 0


class RecordingUpload:
    """SQLite-backed store + worker for the recording_upload_v1 routes.

    Like HealthUpload, the database is created lazily: a gateway with the
    capability switched off never touches the filesystem.
    """

    def __init__(self, root: Path, *, backend: MinutesBackend,
                 ffmpeg: str = FFMPEG_DEFAULT) -> None:
        self.root = Path(root)
        self.backend = backend
        self.ffmpeg = ffmpeg
        self._lock = threading.Lock()          # DB connection + file ops
        self._conn: sqlite3.Connection | None = None
        self._lease_lock = threading.Lock()
        self._leases: dict[tuple[str, str], int] = {}
        self._rlock_lock = threading.Lock()
        self._rlocks: dict[tuple[str, str], threading.Lock] = {}
        self._queue: queue.Queue = queue.Queue()
        self._worker: threading.Thread | None = None
        self._external_stage = False
        # Recovery runs once per process, on the first request that could
        # create work - not at import, so a capability that is switched off
        # never touches the disk.
        self._recovery_done = False

    def ensure_recovered(self) -> dict[str, int]:
        """Run the interrupted-job sweep once; cheap no-op afterwards."""
        if self._recovery_done:
            return {"resumed": 0, "unknown": 0}
        self._recovery_done = True
        return self.recover_pending()

    # -- connection ------------------------------------------------------

    # Everything SQLite could ever create next to the database, and the
    # subset this store pre-creates itself (r2: pre-created 0600 through a
    # held directory descriptor, so no store file is ever created under
    # the process umask - os.umask() is deliberately NOT used, it is
    # process-global state and unsafe to flip from request threads).
    _SIDECAR_SUFFIXES = ("", "-wal", "-shm", "-journal")
    _CREATED_SUFFIXES = ("", "-wal", "-shm")

    @property
    def db_path(self) -> Path:
        return self.root / "recordings.sqlite3"

    def _open_store_dir(self) -> int:
        """Open the recordings root as a held directory descriptor.

        O_NOFOLLOW|O_DIRECTORY refuses a symlinked or non-directory root
        before anything in it is touched; the descriptor is what every
        later file operation is anchored to (r2).
        """
        for _attempt in range(3):
            try:
                fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY
                             | os.O_NOFOLLOW | os.O_CLOEXEC)
            except FileNotFoundError:
                try:
                    self.root.mkdir(parents=True, mode=0o700)
                except FileExistsError:
                    continue        # raced: reopen (links stay refused)
                except OSError:
                    raise _unavailable() from None
                try:
                    # mkdir's mode is masked by the process umask; chmod
                    # closes that gap. A 0700 directory cannot be loosened
                    # by any umask.
                    os.chmod(self.root, 0o700)
                except OSError:
                    raise _unavailable() from None
                continue
            except OSError:
                raise _unavailable() from None
            info = os.fstat(fd)
            if not stat.S_ISDIR(info.st_mode) \
                    or info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                os.close(fd)
                raise _unavailable()
            return fd
        raise _unavailable()

    def _check_file(self, dir_fd: int, name: str) -> None:
        # Refuse, BEFORE the database is ever opened, not just the main
        # database but every SQLite sidecar (-wal/-shm/-journal) that is a
        # symlink or an abnormal file type - checked through the held
        # directory descriptor, never by a swappable path.
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                         | os.O_CLOEXEC, dir_fd=dir_fd)
        except FileNotFoundError:
            return
        except OSError:
            raise _unavailable() from None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise _unavailable()
            if name == self.db_path.name \
                    and info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                raise _unavailable()
        finally:
            os.close(fd)

    def _prepare_files(self, dir_fd: int) -> None:
        """Pre-create the db, -wal and -shm as 0600 regular files through
        the held directory descriptor (O_RDWR|O_CREAT|O_EXCL|O_NOFOLLOW,
        dir_fd=...) BEFORE SQLite ever opens anything, so no file of this
        store is ever created under the process umask (SQLite would apply
        its own default permissions). The -journal name is checked but
        never pre-created; in WAL mode nothing rolls back through it.
        """
        name = self.db_path.name
        for suffix in self._SIDECAR_SUFFIXES:
            self._check_file(dir_fd, name + suffix)
        for suffix in self._CREATED_SUFFIXES:
            try:
                fd = os.open(name + suffix,
                             os.O_RDWR | os.O_CREAT | os.O_EXCL
                             | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                             dir_fd=dir_fd)
            except FileExistsError:
                # Appeared since the check: O_NOFOLLOW already refused a
                # symlink with ELOOP above, so this re-check only has to
                # confirm it is a plain regular file.
                self._check_file(dir_fd, name + suffix)
            except OSError:
                raise _unavailable() from None
            else:
                os.close(fd)

    def _secure_files(self) -> None:
        # fd-based chmod: O_NOFOLLOW (plus O_NONBLOCK so a swapped FIFO
        # cannot hang the open) means a swapped symlink is skipped, never
        # followed out of the recordings directory.
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                fd = os.open(str(self.db_path) + suffix,
                             os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except OSError:
                continue
            try:
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)

    @staticmethod
    def _discard(conn: sqlite3.Connection | None) -> None:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        conn: sqlite3.Connection | None = None
        dir_fd: int | None = None
        db_fd: int | None = None
        try:
            dir_fd = self._open_store_dir()
            self._prepare_files(dir_fd)
            # sqlite3.connect cannot take a file descriptor, so the
            # database file is pre-created/opened through an O_NOFOLLOW
            # fd first: that fd is the reference object for everything
            # sqlite3 is about to open by path (O_NONBLOCK so a raced
            # FIFO cannot hang the open either). Whatever happens to the
            # pathname during sqlite3.connect, this descriptor stays
            # bound to the file the prepare step verified.
            db_fd = os.open(self.db_path.name,
                            os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
                            | os.O_CLOEXEC, dir_fd=dir_fd)
            if not stat.S_ISREG(os.fstat(db_fd).st_mode):
                raise _unavailable()
            conn = sqlite3.connect(str(self.db_path), timeout=15.0,
                                   check_same_thread=False,
                                   isolation_level=None)
            # The path SQLite just resolved must still be the exact
            # object the held fd verified (same dev/inode). A file or
            # symlink swapped between the fd open and the connect is
            # a 503 refusal; _conn stays empty so the next request
            # retries from scratch.
            self._require_same_object(db_fd, str(self.db_path))
            # Every sidecar gets the same check BEFORE the WAL pragma
            # can make SQLite open one through a swapped path.
            for suffix in ("-wal", "-shm", "-journal"):
                self._verify_sidecar(str(self.db_path) + suffix)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=15000")
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for statement in _SCHEMA:
                        conn.execute(statement)
                    # r2: cleanup_pending is new; databases written by
                    # older builds are migrated in place (additive).
                    columns = {row[1] for row in
                               conn.execute("PRAGMA table_info(recordings)")}
                    if "cleanup_pending" not in columns:
                        conn.execute(
                            "ALTER TABLE recordings ADD COLUMN"
                            " cleanup_pending INTEGER NOT NULL DEFAULT 0")
                    # 2026-11-13: the audio is archived to 百度网盘 before the
                    # local copy is allowed to disappear, so the archive's own
                    # state has to be durable.
                    for column, ddl in (
                        ("archive_state", "TEXT"),
                        ("archive_path", "TEXT"),
                        ("archived_at", "TEXT"),
                        ("archive_attempts", "INTEGER NOT NULL DEFAULT 0"),
                        ("memory_state", "TEXT"),
                        ("memory_refs", "TEXT"),
                        # B8/O33：补写次数上限，到顶置 skipped 并记 memory_dead。
                        ("memory_attempts", "INTEGER NOT NULL DEFAULT 0"),
                        # S2 / 2026-11-25：跨设备号接管的四列（全部可空，老库
                        # 原地加列，老数据 owner=NULL 视作本机默认主体）。
                        ("owner", "TEXT"),
                        ("chunk_dir_device", "TEXT"),
                        ("superseded_by", "TEXT"),
                        ("adopted_at", "TEXT"),
                    ):
                        if column not in columns:
                            conn.execute(
                                "ALTER TABLE recordings ADD COLUMN %s %s" % (column, ddl))
                    conn.execute("COMMIT")
                except BaseException:
                    self._rollback(conn)
                    raise
            except BaseException:
                # Schema init failed: roll back, close, keep the cache
                # empty so the NEXT request re-initializes instead of
                # reusing a connection whose schema never committed.
                self._discard(conn)
                conn = None
                raise
            # And again after the schema transaction: the sidecars
            # SQLite itself just created must still be the real
            # files, not something swapped in under the names.
            for suffix in ("-wal", "-shm", "-journal"):
                self._verify_sidecar(str(self.db_path) + suffix)
            # Tighten anything an older deployment may have left loose.
            # ONLY after this succeeds is the connection published: a
            # failure closes it and leaves the cache empty, so the next
            # request rebuilds from scratch instead of reusing an
            # already-closed connection (r2).
            self._secure_files()
            self._conn = conn
            return conn
        except RecordingError:
            self._discard(conn)
            raise
        except (sqlite3.Error, OSError):
            self._discard(conn)
            raise _unavailable() from None
        finally:
            if db_fd is not None:
                os.close(db_fd)
            if dir_fd is not None:
                os.close(dir_fd)

    @staticmethod
    def _require_same_object(fd: int, path: str) -> None:
        """The named path must still resolve to the exact object the held
        descriptor verified (same dev/inode, lstat so a symlink shows up
        as itself). Any mismatch is a refusal, never a silent use of the
        swapped object."""
        try:
            held = os.fstat(fd)
            current = os.lstat(path)
        except OSError:
            raise _unavailable() from None
        if (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino):
            raise _unavailable()

    @staticmethod
    def _verify_sidecar(path: str) -> None:
        """Open one SQLite sidecar with O_NOFOLLOW (no O_CREAT: a missing
        sidecar simply does not exist yet) and hold it as the reference
        object; the path must still name that exact object. Refuses a
        symlinked or otherwise abnormal sidecar before SQLite can follow
        it out of the recordings directory."""
        try:
            fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
                         | os.O_CLOEXEC)
        except FileNotFoundError:
            return
        except OSError:
            raise _unavailable() from None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise _unavailable()
            RecordingUpload._require_same_object(fd, path)
        finally:
            os.close(fd)

    def _rollback(self, conn: sqlite3.Connection) -> None:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    def _row(self, conn: sqlite3.Connection, device: str,
             recording_id: str) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT %s FROM recordings WHERE device=? AND recording_id=?"
            % _RECORDING_COLUMNS, (device, recording_id)).fetchone()
        if row is None:
            return None
        names = [c.strip() for c in _RECORDING_COLUMNS.split(",")]
        return dict(zip(names, row))

    def _locked_txn(self, action):
        """Run `action(conn)` inside the store lock + BEGIN IMMEDIATE."""
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                result = action(conn)
                conn.execute("COMMIT")
                return result
            except BaseException:
                self._rollback(conn)
                raise

    # -- locks & leases --------------------------------------------------

    def _rec_lock(self, key: tuple[str, str]) -> threading.Lock:
        with self._rlock_lock:
            lock = self._rlocks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._rlocks[key] = lock
            return lock

    def _acquire_lease(self, key: tuple[str, str]) -> None:
        with self._lease_lock:
            count = self._leases.get(key, 0)
            if count >= MAX_INFLIGHT_PUTS:
                raise RecordingError(429, "rate_limited", retry_after=1)
            self._leases[key] = count + 1

    def _release_lease(self, key: tuple[str, str]) -> None:
        with self._lease_lock:
            count = self._leases.get(key, 1) - 1
            if count <= 0:
                self._leases.pop(key, None)
            else:
                self._leases[key] = count

    # -- paths -----------------------------------------------------------

    @staticmethod
    def _storage_of(row: dict[str, Any], device: str) -> str | None:
        """这一行的分片目录属于哪个设备号（S2 / 2026-11-25）。

        `chunk_dir_device` 是接管时留下的指针：被接管的新行指向**旧设备号的
        那个目录**，音频一个字节都不搬。反过来，被接管的旧行（superseded_by
        非空）已经不拥有任何本地音频，返回 None —— 它既不许再写分片，也不许
        拿自己的设备号去清那份现在属于别人的目录。
        """
        if row.get("superseded_by"):
            return None
        return row.get("chunk_dir_device") or device

    def _storage_device(self, device: str, recording_id: str) -> str:
        """读行拿目录归属；读不到（或没有行）就按老语义用本设备号。

        只给**没有持锁**的调用方用（归档、隔离、清理这些后台动作）；已经拿着
        store 锁的路径请直接用 `_storage_of(row, device)`，否则会自锁。
        """
        try:
            with self._lock:
                row = self._row(self._connect(), device, recording_id)
        except RecordingError:
            raise
        except Exception:  # noqa: BLE001 - 归属读不到不影响按老路径处理
            return device
        if row is None:
            return device
        return self._storage_of(row, device) or device

    def _chunk_dir(self, device: str, recording_id: str) -> Path:
        digest = hashlib.sha256(device.encode("utf-8")).hexdigest()[:16]
        return self.root / "chunks" / digest / recording_id

    def _chunk_path(self, device: str, recording_id: str, index: int) -> Path:
        return self._chunk_dir(device, recording_id) / ("%06d" % index)

    def _media_path(self, device: str, recording_id: str) -> Path:
        return self._chunk_dir(device, recording_id) / "media.m4a"

    def _open_chunk_dir(self, device: str, recording_id: str,
                        create: bool) -> tuple[Path, int]:
        """Open the recording's chunk directory by hopping root -> chunks
        -> <device digest> -> <recording_id> through O_NOFOLLOW,
        dir_fd-relative opens: a symlinked or non-directory level is
        refused, and no level can be swapped in between the check and the
        use. Returns (path, directory fd); the caller owns the fd."""
        digest = hashlib.sha256(device.encode("utf-8")).hexdigest()[:16]
        directory = self._chunk_dir(device, recording_id)
        try:
            fd = os.open(self.root, os.O_RDONLY | os.O_NOFOLLOW
                        | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError:
            raise _unavailable() from None
        try:
            for name in ("chunks", digest, recording_id):
                child = self._open_child_dir(fd, name, create=create)
                os.close(fd)
                fd = child
            return directory, fd
        except BaseException:
            os.close(fd)
            raise

    @staticmethod
    def _open_child_dir(parent_fd: int, name: str, *, create: bool) -> int:
        """Open one directory level below parent_fd. FileNotFoundError
        creates the level (mkdir, then reopen - a raced symlink still gets
        refused by the reopen); every other OSError (ENOTDIR/ELOOP: a
        symlink or non-directory in the chain) is a refusal."""
        while True:
            try:
                child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW
                                | os.O_DIRECTORY | os.O_CLOEXEC,
                                dir_fd=parent_fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(name, 0o700, dir_fd=parent_fd)
                except FileExistsError:
                    continue  # raced: reopen (and re-refuse links)
                except OSError:
                    raise _unavailable() from None
                continue
            except OSError:
                # Symlink or non-directory at this level: refuse.
                raise _unavailable() from None
            try:
                os.fchmod(child, 0o700)
            except OSError:
                os.close(child)
                raise _unavailable() from None
            return child

    @staticmethod
    def _count_entries(path: Path | None) -> int:
        """目录里还有几个条目；None = 这一行没有自己的本地目录（S2 接管后
        的旧行，音频归新行所有）。缺失的目录按 0 计，和既有 delete 的判定一致。"""
        if path is None:
            return 0
        try:
            return sum(1 for _ in path.iterdir())
        except FileNotFoundError:
            return 0

    def _purge_dir(self, device: str, recording_id: str) -> bool:
        """Delete a recording's chunk directory and VERIFY it is gone.

        The chain root -> chunks -> <device digest> -> <recording_id> is
        opened with O_NOFOLLOW|O_DIRECTORY at every level, so an ancestor
        or top-level symlink (or any non-directory) is refused outright -
        never traversed. Enumeration, unlink, rmdir and the final
        re-verification all run relative to the held directory fds, so a
        directory swapped after the check cannot redirect the deletion
        outside the store. Only a verified-empty result is True."""
        digest = hashlib.sha256(device.encode("utf-8")).hexdigest()[:16]
        try:
            root_fd = os.open(self.root, os.O_RDONLY | os.O_NOFOLLOW
                              | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError:
            return False
        held: list[int] = [root_fd]
        parent_fd: int | None = None
        try:
            fd = root_fd
            for name in ("chunks", digest, recording_id):
                try:
                    child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW
                                    | os.O_DIRECTORY | os.O_CLOEXEC,
                                    dir_fd=fd)
                except FileNotFoundError:
                    # A missing level: the recording directory verifiably
                    # does not exist, nothing to clean.
                    return True
                except OSError:
                    # Symlink or non-directory at this level (an ancestor
                    # or the top level itself): refuse, never purge.
                    return False
                held.append(child)
                if parent_fd is not None:
                    held.remove(parent_fd)
                    os.close(parent_fd)
                parent_fd, fd = fd, child
            if not self._purge_entries(fd):
                return False
            try:
                os.rmdir(recording_id, dir_fd=parent_fd)
            except OSError:
                return False
            # Verify through the still-open parent fd: the name is gone.
            try:
                os.stat(recording_id, dir_fd=parent_fd,
                        follow_symlinks=False)
            except FileNotFoundError:
                return True
            except OSError:
                return False
            return False  # still there: not verified
        finally:
            for open_fd in held:
                try:
                    os.close(open_fd)
                except OSError:
                    pass

    @staticmethod
    def _purge_entries(dir_fd: int) -> bool:
        """Remove every entry below dir_fd, fd-relative and recursive:
        os.scandir(fd) + entry.stat(follow_symlinks=False) so a symlink is
        unlinked (never followed), sub-directories descended into through
        O_NOFOLLOW dir-fd opens, os.unlink/os.rmdir with dir_fd=. Any
        entry that cannot be removed makes the cleanup unverified."""
        try:
            with os.scandir(dir_fd) as scan:
                entries = list(scan)
        except OSError:
            return False
        clean = True
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                clean = False
                continue
            try:
                if stat.S_ISDIR(info.st_mode):
                    child = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW
                                    | os.O_DIRECTORY | os.O_CLOEXEC,
                                    dir_fd=dir_fd)
                    try:
                        if not RecordingUpload._purge_entries(child):
                            clean = False
                        os.rmdir(entry.name, dir_fd=dir_fd)
                    finally:
                        os.close(child)
                else:
                    os.unlink(entry.name, dir_fd=dir_fd)
            except OSError:
                clean = False
        return clean

    # -- expiry ----------------------------------------------------------

    @staticmethod
    def _dir_belongs_to_another_row(conn: sqlite3.Connection, device: str,
                                    recording_id: str, storage: str) -> bool:
        """这份分片目录是不是已经被**另一条活着的行**接管走了（S2 兜底）。

        接管之后音频仍在 old 设备号的目录里，但所有权已归新行：这条录音只要还有
        一条没被 superseded 的接管行指着 `storage`，旧行这一侧就一个文件都不许删。
        """
        found = conn.execute(
            "SELECT 1 FROM recordings WHERE recording_id=? AND"
            " superseded_by IS NULL AND chunk_dir_device=? AND"
            " NOT (device=? AND recording_id=?)",
            (recording_id, storage, device, recording_id)).fetchone()
        return found is not None

    def _expire_if_due(self, conn: sqlite3.Connection, device: str,
                       recording_id: str, row: dict[str, Any] | None) -> None:
        """Transition an overdue uploading recording to `expired`, but ONLY
        once its chunk files are verifiably gone: an unverifiable cleanup
        keeps `uploading` so the overdue sweep retries on every later
        request, never claiming `expired` with files still on disk.
        Called with the store lock held."""
        if row is None or row["state"] != "uploading":
            return
        if time.time() < row["expires_at"]:
            return
        # S2: 接管来的行，音频在旧设备号的目录里；被接管的旧行不拥有任何目录，
        # 这里绝不能拿它自己的设备号去清那份现在属于新行的音频。
        storage = self._storage_of(row, device)
        if storage is not None:
            if self._dir_belongs_to_another_row(conn, device, recording_id,
                                               storage):
                # 兜底：这份目录已经被一条还活着的接管行指向了。无论 caller
                # 递下来的行长什么样，都不许清 —— 宁可留着，也不删别人的音频。
                return
            if not self._purge_dir(storage, recording_id):
                # Cleanup unverified: retryable, state untouched.
                return
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE recordings SET state='expired', stage=NULL,"
                " updated_at=? WHERE device=? AND recording_id=?"
                " AND state='uploading'",
                (_utc_s(), device, recording_id))
            conn.execute("DELETE FROM chunks WHERE device=? AND recording_id=?",
                         (device, recording_id))
            conn.execute("COMMIT")
        except BaseException:
            self._rollback(conn)
            raise

    def _expire_due_for_device(self, conn: sqlite3.Connection, device: str) -> None:
        rows = conn.execute(
            "SELECT recording_id FROM recordings WHERE device=? AND"
            " state='uploading' AND expires_at < ?", (device, time.time())
        ).fetchall()
        for (recording_id,) in rows:
            # S2: 这里必须把**整行**传下去。以前传的是个只有 state/expires_at 的
            # 合成字典，接管之后那会让"被接管的旧行"看起来仍拥有自己的目录，
            # 于是过期扫描会把新设备号正在用的音频删掉。
            row = self._row(conn, device, recording_id)
            if row is None:
                continue
            self._expire_if_due(conn, device, recording_id, row)

    # -- small helpers ---------------------------------------------------

    def exists(self, device: str, recording_id: str) -> bool:
        """Strictly read-only existence check (SELECT only).

        The gateway routes the new chain through this on every GET, so it
        must never run the expiry sweep (no delete, no state write, r2):
        expiry only ever runs on the write paths (create/PUT/complete)
        and the explicit delete route."""
        try:
            with self._lock:
                conn = self._connect()
                return self._row(conn, device, recording_id) is not None
        except RecordingError:
            raise
        except Exception:  # noqa: BLE001 - never leak internals
            raise _unavailable() from None

    def _progress(self, conn: sqlite3.Connection, device: str,
                  recording_id: str) -> tuple[int, set[int]]:
        rows = conn.execute(
            "SELECT idx, length FROM chunks WHERE device=? AND recording_id=?"
            " ORDER BY idx", (device, recording_id)).fetchall()
        return sum(int(length) for _, length in rows), {int(idx) for idx, _ in rows}

    def _create_summary(self, row: dict[str, Any], received_bytes: int,
                        have: set[int], *, adopted: bool = False) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "recording_id": row["recording_id"],
            "upload_session_id": row["upload_session_id"],
            "state": row["state"],
            "stage": row["stage"],
            "expires_at": _rfc3339_from_epoch(row["expires_at"]),
            "chunk_size": CHUNK_SIZE,
            "chunk_count": row["chunk_count"],
            "max_bytes": MAX_TOTAL_BYTES,
            "max_duration_seconds": MAX_DURATION_SECONDS,
            "received_bytes": received_bytes,
            "max_contiguous_index": _max_contiguous(have),
            "job_id": row["job_id"],
            "upload_path": "v1/recordings/%s" % row["recording_id"],
            # S2 / 2026-11-25：接管留痕（新增字段，老客户端忽略即可）。
            #   adopted=true            这条是换设备号后接管来的，不是新开一单；
            #   resumed_from_index=N    前 N 片服务器已经有了，从第 N 片开始传。
            "adopted": bool(adopted),
            "resumed_from_index": _max_contiguous(have) + 1,
        }

    @staticmethod
    def _chunk_payload(recording_id: str, session_id: str, index: int,
                       chunk_sha: str, state: str, received: int,
                       have: set[int]) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "recording_id": recording_id,
            "upload_session_id": session_id,
            "index": index,
            "chunk_sha256": chunk_sha,
            "received_bytes": received,
            "max_contiguous_index": _max_contiguous(have),
            "state": state,
        }

    # -- create ----------------------------------------------------------

    def _validate_segments(self, segments: object, total_bytes: int,
                           duration_seconds: float) -> str | None:
        if not isinstance(segments, list) or not 1 <= len(segments) <= MAX_SEGMENTS:
            return "invalid_manifest"
        offset = 0
        total_duration = 0.0
        for ordinal, segment in enumerate(segments):
            if not isinstance(segment, dict) or set(segment) != SEGMENT_FIELDS:
                return "invalid_manifest"
            ordinal_value = segment.get("ordinal")
            # bool is a subclass of int and True == 1, so an explicit type
            # check keeps JSON true out of a strictly-integer ordinal.
            if type(ordinal_value) is not int or ordinal_value != ordinal:
                return "invalid_manifest"
            sid = segment.get("segment_id")
            if not isinstance(sid, str) or SEGMENT_ID_RE.fullmatch(sid) is None:
                return "invalid_manifest"
            seg_offset = segment.get("offset")
            seg_length = segment.get("length")
            if isinstance(seg_offset, bool) or not isinstance(seg_offset, int):
                return "invalid_manifest"
            if isinstance(seg_length, bool) or not isinstance(seg_length, int):
                return "invalid_manifest"
            if seg_offset != offset or seg_length < 1:
                return "invalid_manifest"
            if not isinstance(segment.get("sha256"), str) \
                    or HEX64_RE.fullmatch(segment["sha256"]) is None:
                return "invalid_manifest"
            seg_duration = segment.get("duration_seconds")
            # Bounded BEFORE it is ever added to a float total: a huge
            # legal JSON integer must be rejected, not OverflowError'd.
            if not _is_number(seg_duration) \
                    or not 0 < seg_duration <= MAX_DURATION_SECONDS:
                return "invalid_manifest"
            offset += seg_length
            total_duration += seg_duration
        if offset != total_bytes:
            return "invalid_manifest"
        if abs(total_duration - duration_seconds) > 1.0:
            return "invalid_manifest"
        return None


    # ------------------------------------------------------------ P0-2

    def _night_usage(self, conn: sqlite3.Connection, device: str) -> tuple[int, int]:
        """Rows and bytes this device already put in TONIGHT's window.

        Counted on the server-written `updated_at`, never on the client's
        `created_at`: a phone with a wrong clock must not be able to reset its
        own quota by claiming an old timestamp.
        """
        rows = conn.execute(
            "SELECT total_bytes FROM recordings WHERE device=? AND"
            " updated_at >= ? AND state NOT IN ('deleted','expired')",
            (device, night_window_start_utc())).fetchall()
        return len(rows), sum(int(r[0]) for r in rows)

    def _guard_new_session(self, conn: sqlite3.Connection, device: str,
                           total_bytes: int) -> None:
        """Refuse BEFORE any row or byte is written: disk, then tonight's quota.

        Both refusals are definite (nothing was created), so the client may come
        back later with the same recording id - unlike an ambiguous upload.
        """
        free = disk_free_bytes(self.root)
        if free < MIN_FREE_BYTES:
            raise RecordingError(503, "disk_low",
                                 retry_after=RETRY_AFTER_SECONDS)
        sessions, used = self._night_usage(conn, device)
        if sessions >= NIGHTLY_MAX_SESSIONS or used + total_bytes > NIGHTLY_MAX_BYTES:
            raise RecordingError(429, "nightly_quota_exceeded",
                                 retry_after=RETRY_AFTER_SECONDS)

    def limits(self) -> dict[str, Any]:
        """The numbers the client asked to be TOLD instead of guessing."""
        info: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "contract": CONTRACT,
            "nightly": {
                "max_sessions_per_device": NIGHTLY_MAX_SESSIONS,
                "max_bytes_per_device": NIGHTLY_MAX_BYTES,
                "window_starts_at_hour": NIGHT_KEY_HOUR,
                "resets_at": night_reset_at(),
            },
            "disk": {
                "free_bytes": disk_free_bytes(self.root),
                "min_free_bytes": MIN_FREE_BYTES,
            },
            "concurrency": {
                "max_inflight_puts": MAX_INFLIGHT_PUTS,
                "max_unfinished_per_device": MAX_UNFINISHED_PER_DEVICE,
                "max_pending_jobs_per_device": MAX_PENDING_JOBS_PER_DEVICE,
                "queue_limit": QUEUE_LIMIT,
            },
            "size_limits": {
                "chunk_size": CHUNK_SIZE,
                "max_total_bytes": MAX_TOTAL_BYTES,
                "max_duration_seconds": MAX_DURATION_SECONDS,
            },
        }
        return info

    def recover_pending(self) -> dict[str, int]:
        """Deal with rows orphaned by the previous process's death.

        Two outcomes only, and the rule is the same one the worker already lives
        by: **resume only what provably never left the machine**.

        * `state='queued'` and nothing external started (no upload intent, no
          minute, external_state='not_started') -> safe to enqueue again; the
          client can keep uploading chunks meanwhile.
        * anything that had begun an external call (upload_key set, or
          external_state='attempting') -> UNKNOWN. The file or the minute may
          already exist at Lark, and a retry would create a second one. The row
          keeps its state, gets error_code='interrupted_external', and is never
          re-enqueued automatically.
        """
        resumed = 0
        unknown = 0
        try:
            conn = self._connect()
            with self._lock:
                rows = conn.execute(
                    "SELECT device, recording_id, external_state, upload_key,"
                    " minute_token FROM recordings WHERE state='queued'"
                ).fetchall()
                for device_name, rid, external, upload_key, minute_token in rows:
                    touched_external = (
                        external == "attempting"
                        or upload_key is not None
                        or minute_token is not None
                    )
                    if touched_external:
                        conn.execute(
                            "UPDATE recordings SET external_state='unknown',"
                            " error_code='interrupted_external', updated_at=?"
                            " WHERE device=? AND recording_id=? AND state='queued'",
                            (_utc_s(), device_name, rid))
                        unknown += 1
                    else:
                        resumed += 1
                conn.commit()
                self._secure_files()
        except Exception as exc:  # noqa: BLE001 - recovery never blocks the boot
            sys.stderr.write("%s recovery-failed (%s)\n" % (
                time.strftime("%Y-%m-%dT%H:%M:%S"), type(exc).__name__))
            return {"resumed": 0, "unknown": 0}
        for device_name, rid in conn.execute(
                "SELECT device, recording_id FROM recordings WHERE state='queued'"
                " AND external_state='not_started' AND upload_key IS NULL"
                " AND minute_token IS NULL").fetchall():
            self._enqueue(device_name, rid)
        if resumed or unknown:
            sys.stderr.write("%s recovery resumed=%d unknown=%d\n" % (
                time.strftime("%Y-%m-%dT%H:%M:%S"), resumed, unknown))
        return {"resumed": resumed, "unknown": unknown}

    def create(self, device: str, body: bytes, *,
               owner: str | None = None) -> tuple[int, dict[str, Any]]:
        """Open (or resume / take over) one recording upload session.

        `owner` (S2 / 2026-11-25) is the token subject this device belongs to
        (an account, or one phone's changing device-ids). It is optional so
        every existing caller keeps working: with no owner the caller is the
        gateway's single default principal, which is exactly who it was before.
        Only two rows with the SAME owner key may take each other over.
        """
        # P0-2: whatever the previous process left mid-flight is dealt with
        # before this request adds anything new to the queue.
        self.ensure_recovered()
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise RecordingError(400, "invalid_request") from None
        if not isinstance(payload, dict) or set(payload) - CREATE_FIELDS:
            raise RecordingError(400, "invalid_request")
        for field in ("schema_version", "recording_id", "created_at",
                      "total_bytes", "total_sha256", "duration_seconds",
                      "media_type", "media_layout"):
            if field not in payload:
                raise RecordingError(400, "invalid_request")
        version = payload["schema_version"]
        if isinstance(version, bool) or not isinstance(version, int) \
                or version != SCHEMA_VERSION:
            raise RecordingError(409, "schema_version_unsupported")
        recording_id = payload["recording_id"]
        if not isinstance(recording_id, str) or UUID4_RE.fullmatch(recording_id) is None:
            raise RecordingError(400, "invalid_request")
        if parse_rfc3339(payload["created_at"]) is None:
            raise RecordingError(400, "invalid_request")
        total_bytes = payload["total_bytes"]
        if isinstance(total_bytes, bool) or not isinstance(total_bytes, int) \
                or total_bytes < 1:
            raise RecordingError(400, "invalid_request")
        if total_bytes > MAX_TOTAL_BYTES or \
                -(-total_bytes // CHUNK_SIZE) > MAX_CHUNKS:
            raise RecordingError(413, "recording_too_large",
                                 headers=dict(LIMIT_HEADERS_RECORDING))
        total_sha256 = payload["total_sha256"]
        if not isinstance(total_sha256, str) or HEX64_RE.fullmatch(total_sha256) is None:
            raise RecordingError(400, "invalid_request")
        duration = payload["duration_seconds"]
        if not _is_number(duration) or duration <= 0:
            raise RecordingError(400, "invalid_request")
        if duration > MAX_DURATION_SECONDS:
            raise RecordingError(413, "recording_too_long",
                                 headers=dict(LIMIT_HEADERS_DURATION))
        if payload["media_type"] != "audio/mp4":
            raise RecordingError(415, "unsupported_media")
        layout = payload["media_layout"]
        if layout not in ("single", "segments"):
            raise RecordingError(400, "invalid_request")
        title = payload.get("title")
        if title is not None and (not isinstance(title, str) or len(title) > 120):
            raise RecordingError(400, "invalid_request")
        learn = payload.get("learn_speaking_style", False)
        if not isinstance(learn, bool):
            raise RecordingError(400, "invalid_request")
        segments = payload.get("segments")
        if layout == "single":
            if segments is not None:
                raise RecordingError(400, "invalid_request")
            manifest: list[dict[str, Any]] = []
        else:
            problem = self._validate_segments(segments, total_bytes, duration)
            if problem is not None:
                raise RecordingError(400, problem)
            manifest = segments  # type: ignore[assignment]
        digest = hashlib.sha256(_canonical(payload)).hexdigest()
        chunk_count = -(-total_bytes // CHUNK_SIZE)
        session_id = str(uuid.uuid4())
        now = time.time()
        principal = _owner_key(owner)

        try:
            with self._lock:
                conn = self._connect()
                self._expire_due_for_device(conn, device)
                row = self._row(conn, device, recording_id)
                if row is not None:
                    if row["request_digest"] != digest:
                        raise RecordingError(409, "recording_conflict")
                    if row["state"] == "expired":
                        raise RecordingError(409, "upload_expired")
                    if row["state"] in ("deleting", "deleted"):
                        raise RecordingError(409, "recording_closed")
                    received, have = self._progress(conn, device, recording_id)
                    return 200, self._create_summary(row, received, have)
                unfinished = conn.execute(
                    "SELECT COUNT(*) FROM recordings WHERE device=? AND"
                    " state='uploading'", (device,)).fetchone()[0]
                if int(unfinished) >= MAX_UNFINISHED_PER_DEVICE:
                    raise RecordingError(429, "rate_limited",
                                         retry_after=RETRY_AFTER_SECONDS)
                # S2: 换设备号接管。老设备号的旧行还在（手机换了设备号，旧行成了
                # 孤儿），同一条录音换个设备号重来一次时，先看能不能直接接手，
                # 而不是让客户端把已经传上去的分片再传一遍。
                takeover = None
                if RECORDING_ADOPTION_ENABLED:
                    takeover = self._adoption_candidate(
                        conn, device, recording_id, principal, total_sha256,
                        total_bytes, chunk_count, layout, manifest)
                if takeover is not None:
                    # 接管不写任何新字节，所以磁盘水位与夜间配额都不再算一遍
                    # （这条录音的字节早已记在旧设备号名下）。
                    return 200, self._adopt(
                        conn, device, recording_id, payload, manifest, digest,
                        session_id, now, principal, layout, total_bytes,
                        chunk_count, takeover)
                # P0-2: disk watermark + tonight's quota, checked BEFORE the row
                # is written, so a refusal leaves nothing half-created.
                self._guard_new_session(conn, device, total_bytes)
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        "INSERT INTO recordings (device, recording_id,"
                        " created_at, total_bytes, total_sha256,"
                        " duration_seconds, media_layout, title,"
                        " manifest_json, request_digest, upload_session_id,"
                        " state, stage, expires_at, chunk_count, job_id,"
                        " completion_id, completion_digest, error_code,"
                        " updated_at, external_state, learn_speaking_style,"
                        " owner)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,'uploading',NULL,?"
                        ",?,NULL,NULL,NULL,NULL,?,'not_started',?,?)",
                        (device, recording_id, payload["created_at"],
                         total_bytes, total_sha256, duration, layout, title,
                         json.dumps(manifest, separators=(",", ":")),
                         digest, session_id, now + EXPIRY_SECONDS,
                         chunk_count, _utc_s(), 1 if learn else 0, principal))
                    conn.execute("COMMIT")
                except BaseException:
                    self._rollback(conn)
                    raise
                self._secure_files()
                row = self._row(conn, device, recording_id)
                assert row is not None
                return 201, self._create_summary(row, 0, set())
        except RecordingError:
            raise
        except Exception:  # noqa: BLE001 - never leak internals
            raise _unavailable() from None

    # -- S2: 跨设备号接管 --------------------------------------------------

    @staticmethod
    def _same_manifest(row: dict[str, Any], total_sha256: str,
                       total_bytes: int, chunk_count: int, layout: str,
                       manifest: list[dict[str, Any]]) -> bool:
        """旧的这一行和这次请求是不是**同一份录音**。

        整份摘要是主判据（两边都必须有）；字节数/分片数/布局/分段清单一起对上
        才算同一份 —— 只要有一项对不上就不是同一条录音，409 语义不变。
        分段清单按规范 JSON 比较（`_canonical` 排序键），客户端换个键序重发
        同一份清单不会被误判成另一条录音。
        """
        if row["total_sha256"] != total_sha256:
            return False
        if int(row["total_bytes"]) != int(total_bytes):
            return False
        if int(row["chunk_count"]) != int(chunk_count):
            return False
        if row["media_layout"] != layout:
            return False
        try:
            stored = json.loads(row["manifest_json"] or "[]")
        except ValueError:
            return False
        return _canonical(stored) == _canonical(manifest)

    def _adoption_candidate(
            self, conn: sqlite3.Connection, device: str, recording_id: str,
            principal: str, total_sha256: str, total_bytes: int,
            chunk_count: int, layout: str, manifest: list[dict[str, Any]]
    ) -> tuple[dict[str, Any], set[int]] | None:
        """同一个 recording_id 在**别的设备号**名下的那几行里，找能接管的。

        返回 (旧行, 已有分片下标集合)；没有可接管的旧行返回 None。
        规矩：
          * 只有还活着、还没被接管过的 `uploading` 旧行才是候选；
          * 同 id 同 manifest 且 owner 相符（空 owner = S2 之前的老行）→ 可接管；
          * 不能接管的旧行**不再**把调用方挡死：主键是 (device, recording_id)，
            分片目录按设备隔离，两个设备号同 id 各写一行互不覆盖。手机重装后
            重建过清单就是这种情况，继续 409 只会让那场录音永远传不上去；
          * 唯一保留的 409：同一个 owner 的另一台设备几分钟内还在写
            （ORPHAN_LIVE_SECONDS），那才是真的并发冲突；
          * 多个候选里挑残片最多的那个（并列取最近更新的一行）。
        """
        names = [name.strip() for name in _RECORDING_COLUMNS.split(",")]
        rows = [dict(zip(names, values)) for values in conn.execute(
            "SELECT %s FROM recordings WHERE recording_id=? AND device<>?"
            % _RECORDING_COLUMNS, (recording_id, device)).fetchall()]
        now = time.time()
        adoptable: list[tuple[dict[str, Any], set[int]]] = []
        live_conflict = False
        for old_row in rows:
            if old_row.get("superseded_by"):
                continue                      # 已经被别的设备号接走了
            if old_row["state"] != "uploading":
                continue                      # 已封存/已过期：没有可续的残片
            if float(old_row["expires_at"]) <= now:
                continue                      # 到期残件归过期扫描，不接管
            old_owner = _owner_key(old_row.get("owner"))
            same = self._same_manifest(old_row, total_sha256, total_bytes,
                                       chunk_count, layout, manifest)
            if same and (not old_owner or old_owner == principal):
                # 同一份音频（整份 SHA-256 相等），或者老行来自还没记账的
                # S2 之前 —— 两种都能接手，一个字节都不用重传。
                _received, have = self._progress(conn, old_row["device"],
                                                recording_id)
                adoptable.append((old_row, have))
                continue
            if old_owner and old_owner == principal:
                touched = parse_rfc3339(old_row.get("updated_at"))
                if touched is not None and \
                        (now - touched.timestamp()) < ORPHAN_LIVE_SECONDS:
                    live_conflict = True      # 同 owner 的另一台正在写
            # 其余情况（内容不同 / 另一个 owner / 太久没动）是孤儿行：新设备号
            # 可以自己开一行，老行原封不动，过期后由清理程序回收。
        if adoptable:
            adoptable.sort(
                key=lambda item: (len(item[1]), str(item[0]["updated_at"])),
                reverse=True)
            return adoptable[0]
        if live_conflict:
            raise RecordingError(409, "recording_conflict")
        return None

    def _adopt(self, conn: sqlite3.Connection, device: str,
               recording_id: str, payload: dict[str, Any],
               manifest: list[dict[str, Any]], digest: str, session_id: str,
               now: float, principal: str, layout: str, total_bytes: int,
               chunk_count: int,
               takeover: tuple[dict[str, Any], set[int]]
    ) -> dict[str, Any]:
        """把旧行的分片所有权与续传状态接到新设备号这一行上（不复制音频）。

        顺序照任务书：① 先写新行、`chunk_dir_device` **指向同一存储目录**（音频
        一个字节都不搬）；② 把分片清单（只有元数据）挪到新键下；③ 最后才把旧行
        标 `superseded_by` 并置 `expired`。三步同在一个 `BEGIN IMMEDIATE` 里：
        任何一步失败整体回滚，旧行原封不动、仍能继续上传 —— 绝不会出现"目录被
        新行占着、旧行还以为自己有数据"的中间态。

        旧行置 `expired` 是必须的：它若留在 `uploading`，72 小时后过期扫描会拿
        旧设备号的路径去清目录，而那正是新行现在用的那份音频。
        """
        old_row, have = takeover
        old_device = old_row["device"]
        storage = self._storage_of(old_row, old_device) or old_device
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO recordings (device, recording_id, created_at,"
                " total_bytes, total_sha256, duration_seconds, media_layout,"
                " title, manifest_json, request_digest, upload_session_id,"
                " state, stage, expires_at, chunk_count, job_id,"
                " completion_id, completion_digest, error_code, updated_at,"
                " external_state, learn_speaking_style, owner,"
                " chunk_dir_device, adopted_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,'uploading',NULL,?,?,NULL,"
                "NULL,NULL,NULL,?,'not_started',?,?,?,?)",
                (device, recording_id, payload["created_at"], total_bytes,
                 payload["total_sha256"], payload["duration_seconds"], layout,
                 payload.get("title"),
                 json.dumps(manifest, separators=(",", ":")), digest,
                 session_id, now + EXPIRY_SECONDS, chunk_count, _utc_s(),
                 1 if payload.get("learn_speaking_style") else 0, principal,
                 storage, _utc_s()))
            # 分片清单换键：只搬元数据行，磁盘上的分片原地不动。
            conn.execute(
                "INSERT INTO chunks (device, recording_id, idx, sha256,"
                " length, committed_at) SELECT ?, recording_id, idx, sha256,"
                " length, committed_at FROM chunks WHERE device=?"
                " AND recording_id=?",
                (device, old_device, recording_id))
            conn.execute("DELETE FROM chunks WHERE device=? AND recording_id=?",
                         (old_device, recording_id))
            cursor = conn.execute(
                "UPDATE recordings SET superseded_by=?, state='expired',"
                " stage=NULL, updated_at=? WHERE device=? AND"
                " recording_id=? AND superseded_by IS NULL"
                " AND state='uploading'",
                (device, _utc_s(), old_device, recording_id))
            if cursor.rowcount != 1:
                # 另一台设备号（或另一个进程）先一步接走了：整体回滚。
                # 客户端重发一次 create 就能接到赢家那一行上。
                raise RecordingError(409, "recording_conflict")
            conn.execute("COMMIT")
        except BaseException:
            self._rollback(conn)
            raise
        self._secure_files()
        row = self._row(conn, device, recording_id)
        assert row is not None
        received, have = self._progress(conn, device, recording_id)
        return self._create_summary(row, received, have, adopted=True)

    # -- chunk PUT -------------------------------------------------------

    def put_chunk(self, device: str, recording_id: str, index: int,
                  body: bytes, session_id: str | None,
                  content_range: str | None,
                  chunk_sha: str | None,
                  content_type: str | None) -> tuple[int, dict[str, Any]]:
        if not session_id:
            raise RecordingError(400, "invalid_request")
        base_type = (content_type or "").split(";", 1)[0].strip().lower()
        if base_type not in ("application/octet-stream", "audio/mp4"):
            raise RecordingError(415, "unsupported_media")
        if not isinstance(chunk_sha, str) or HEX64_RE.fullmatch(chunk_sha) is None:
            raise RecordingError(400, "invalid_request")
        try:
            with self._lock:
                conn = self._connect()
                row = self._row(conn, device, recording_id)
                if row is None:
                    raise RecordingError(404, "not_found")
                self._expire_if_due(conn, device, recording_id, row)
                row = self._row(conn, device, recording_id)
                if row is None:
                    raise RecordingError(404, "not_found")
                state = row["state"]
                # Closed/expired states answer before session or range
                # validation so a deleted recording never leaks session
                # details (contract §7: everything downstream is closed).
                if state in ("deleting", "deleted"):
                    raise RecordingError(409, "recording_closed")
                if state == "expired":
                    raise RecordingError(409, "upload_expired")
                if session_id != row["upload_session_id"]:
                    raise RecordingError(409, "session_mismatch")
                if index >= row["chunk_count"]:
                    raise RecordingError(400, "invalid_request")
                expected_start = index * CHUNK_SIZE
                expected_length = min(CHUNK_SIZE,
                                      row["total_bytes"] - expected_start)
                expected_end = expected_start + expected_length - 1
                match = CONTENT_RANGE_RE.fullmatch(content_range or "")
                if match is None:
                    raise RecordingError(400, "invalid_request")
                start, end, total = (int(g) for g in match.groups())
                if (start, end, total) != (expected_start, expected_end,
                                           row["total_bytes"]):
                    raise RecordingError(400, "invalid_request")
                if len(body) != expected_length:
                    raise RecordingError(400, "invalid_request")
                if hashlib.sha256(body).hexdigest() != chunk_sha:
                    # tus checksum rule: discard, do not advance progress.
                    raise RecordingError(400, "checksum_mismatch")
                state = row["state"]
                existing = conn.execute(
                    "SELECT sha256, length FROM chunks WHERE device=? AND"
                    " recording_id=? AND idx=?",
                    (device, recording_id, index)).fetchone()
                if state != "uploading":
                    if state == "expired":
                        raise RecordingError(409, "upload_expired")
                    if state in ("deleting", "deleted"):
                        raise RecordingError(409, "recording_closed")
                    # Sealed job: read-only idempotent replay only. A
                    # same-index chunk with DIFFERENT content is 409
                    # chunk_conflict (it does not match the sealed
                    # digest); recording_closed is reserved for a NEW
                    # write action - an index nothing was ever committed
                    # to - against the sealed recording (r2).
                    if existing is not None and existing[0] == chunk_sha:
                        received, have = self._progress(conn, device,
                                                        recording_id)
                        return 200, self._chunk_payload(
                            recording_id, session_id, index, chunk_sha,
                            state, received, have)
                    if existing is not None:
                        raise RecordingError(409, "chunk_conflict")
                    raise RecordingError(409, "recording_closed")
                if existing is not None:
                    if existing[0] == chunk_sha and int(existing[1]) == len(body):
                        received, have = self._progress(conn, device,
                                                        recording_id)
                        return 200, self._chunk_payload(
                            recording_id, session_id, index, chunk_sha,
                            state, received, have)
                    raise RecordingError(409, "chunk_conflict")
                self._check_disk_space(len(body))
        except RecordingError:
            raise
        except Exception:  # noqa: BLE001
            raise _unavailable() from None

        # Persist: lease (in-flight <= 2), then the per-recording lock so one
        # writer at a time reaches the temp-write -> rename -> DB sequence.
        key = (device, recording_id)
        self._acquire_lease(key)
        try:
            with self._rec_lock(key):
                try:
                    with self._lock:
                        conn = self._connect()
                        row = self._row(conn, device, recording_id)
                        if row is None:
                            raise RecordingError(404, "not_found")
                        state = row["state"]
                        existing = conn.execute(
                            "SELECT sha256, length FROM chunks WHERE device=?"
                            " AND recording_id=? AND idx=?",
                            (device, recording_id, index)).fetchone()
                        if state == "expired":
                            raise RecordingError(409, "upload_expired")
                        if state in ("deleting", "deleted"):
                            raise RecordingError(409, "recording_closed")
                        if state != "uploading":
                            # Sealed: read-only idempotent replay only; the
                            # same-index/different-content rule as above
                            # (r2): chunk_conflict for a digest mismatch,
                            # recording_closed for a brand-new write.
                            if existing is not None and existing[0] == chunk_sha:
                                received, have = self._progress(
                                    conn, device, recording_id)
                                return 200, self._chunk_payload(
                                    recording_id, session_id, index, chunk_sha,
                                    state, received, have)
                            if existing is not None:
                                raise RecordingError(409, "chunk_conflict")
                            raise RecordingError(409, "recording_closed")
                        if existing is not None:
                            if existing[0] == chunk_sha:
                                received, have = self._progress(
                                    conn, device, recording_id)
                                return 200, self._chunk_payload(
                                    recording_id, session_id, index, chunk_sha,
                                    state, received, have)
                            raise RecordingError(409, "chunk_conflict")
                        # S2: 分片写进**这一行指向的那个目录**（接管来的行指向
                        # 旧设备号的目录，音频不搬家）。不拥有目录的行（已被接
                        # 管的旧行）不许再写。
                        storage = self._storage_of(row, device)
                        if storage is None:
                            raise RecordingError(409, "recording_closed")
                        directory, dir_fd = self._open_chunk_dir(
                            storage, recording_id, create=True)
                        temp_name = ".chunk-%s" % uuid.uuid4().hex
                        published = False
                        try:
                            # Inside the SAME try/finally that owns dir_fd:
                            # a disk-space refusal here must close the
                            # descriptor, not leak it on every retry.
                            self._check_disk_space(len(body))
                            # Written relative to the verified directory fd:
                            # the temp-write -> rename sequence cannot be
                            # redirected through a swapped path. The temp
                            # file itself is created exclusively with
                            # O_NOFOLLOW (r3): a symlink or leftover at
                            # the unique name is refused, never written
                            # through.
                            fd = os.open(
                                temp_name, os.O_WRONLY | os.O_CREAT
                                | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                0o600, dir_fd=dir_fd)
                            with os.fdopen(fd, "wb") as handle:
                                handle.write(body)
                                handle.flush()
                                os.fsync(handle.fileno())
                            # r3: the same-index check, the file publish
                            # and the digest insert are ONE BEGIN
                            # IMMEDIATE transaction. The writer lock is
                            # cross-process, so a second store instance
                            # racing this index either sees the committed
                            # row (idempotent replay / chunk_conflict) or
                            # runs strictly after the COMMIT. The old
                            # replace-BEFORE-the-transaction could
                            # overwrite a file another instance had
                            # already committed, leaving the digest row
                            # and the actual file at odds.
                            conn.execute("BEGIN IMMEDIATE")
                            try:
                                current = conn.execute(
                                    "SELECT state FROM recordings WHERE"
                                    " device=? AND recording_id=?",
                                    (device, recording_id)).fetchone()
                                txn_existing = conn.execute(
                                    "SELECT sha256 FROM chunks WHERE"
                                    " device=? AND recording_id=? AND idx=?",
                                    (device, recording_id, index)).fetchone()
                                if txn_existing is not None:
                                    if txn_existing[0] == chunk_sha:
                                        # Idempotent replay of the
                                        # committed chunk: nothing to
                                        # publish, the read-only outcome
                                        # rolls the (empty) write
                                        # transaction back.
                                        conn.execute("ROLLBACK")
                                        received, have = self._progress(
                                            conn, device, recording_id)
                                        return 200, self._chunk_payload(
                                            recording_id, session_id, index,
                                            chunk_sha, "uploading", received,
                                            have)
                                    # Different content at the same
                                    # index: the temp file is discarded
                                    # below; the committed file and its
                                    # digest stay exactly as they are.
                                    raise RecordingError(409,
                                                         "chunk_conflict")
                                # Only a fresh chunk needs the recording to
                                # still be accepting uploads; a replay or a
                                # conflict above is answered either way.
                                if current is None \
                                        or current[0] != "uploading":
                                    raise RecordingError(409,
                                                         "recording_closed")
                                dest_name = "%06d" % index
                                os.replace(temp_name, dest_name,
                                           src_dir_fd=dir_fd,
                                           dst_dir_fd=dir_fd)
                                published = True
                                conn.execute(
                                    "INSERT INTO chunks (device,"
                                    " recording_id, idx, sha256, length,"
                                    " committed_at) VALUES (?,?,?,?,?,?)",
                                    (device, recording_id, index, chunk_sha,
                                     len(body), _utc_s()))
                                conn.execute("COMMIT")
                            except BaseException:
                                self._rollback(conn)
                                if published:
                                    # The rename landed but the row did not:
                                    # remove the now-unreferenced chunk so the
                                    # store cannot grow orphans, and let the
                                    # temp cleanup below stay a no-op.
                                    try:
                                        os.unlink(dest_name, dir_fd=dir_fd)
                                    except OSError:
                                        pass
                                    published = False
                                raise
                        finally:
                            if not published:
                                try:
                                    os.unlink(temp_name, dir_fd=dir_fd)
                                except OSError:
                                    pass
                            os.close(dir_fd)
                        received, have = self._progress(conn, device,
                                                        recording_id)
                        return 200, self._chunk_payload(
                            recording_id, session_id, index, chunk_sha,
                            "uploading", received, have)
                except RecordingError:
                    raise
                except Exception:  # noqa: BLE001
                    raise _unavailable() from None
        finally:
            self._release_lease(key)

    def _check_disk_space(self, needed: int) -> None:
        try:
            info = os.statvfs(self.root)
            free = info.f_bavail * info.f_frsize
        except OSError:
            return
        if free < needed + 64 * 1024 * 1024:
            raise RecordingError(503, "insufficient_storage",
                                 retry_after=RETRY_AFTER_SECONDS)

    # -- status ----------------------------------------------------------

    def status(self, device: str, recording_id: str) -> tuple[int, dict[str, Any]]:
        try:
            with self._lock:
                conn = self._connect()
                row = self._row(conn, device, recording_id)
                if row is None:
                    raise RecordingError(404, "not_found")
                # Read-only (r2): GET never runs the expiry sweep - no
                # delete, no state write. An overdue upload answers the
                # expired VIEW; the sweep itself only runs on write paths.
                state = row["state"]
                if state == "uploading" and time.time() >= row["expires_at"]:
                    state = "expired"
                received, have = self._progress(conn, device, recording_id)
                if state in ("completed", "deleted", "expired"):
                    received_ranges: list[list[int]] = []
                    missing_ranges: list[list[int]] = []
                else:
                    received_ranges, missing_ranges = _ranges(
                        have, row["chunk_count"])
                payload = {
                    "schema_version": SCHEMA_VERSION,
                    "recording_id": recording_id,
                    "upload_session_id": row["upload_session_id"],
                    "state": state,
                    "stage": row["stage"]
                             or ("uploading" if state == "uploading" else None),
                    "received_bytes": received,
                    "max_contiguous_index": _max_contiguous(have),
                    "received_ranges": received_ranges,
                    "missing_ranges": missing_ranges,
                    "chunk_count": row["chunk_count"],
                    "chunk_size": CHUNK_SIZE,
                    "expires_at": _rfc3339_from_epoch(row["expires_at"]),
                    "job_id": row["job_id"],
                    "updated_at": row["updated_at"],
                    "error_code": row["error_code"],
                    "cleanup_pending": bool(row["cleanup_pending"]),
                    # 归档与记忆:客户端只看 local_copy_may_be_deleted 决定删不删。
                    "archive_state": _opt(row, "archive_state"),
                    "archive_path": _opt(row, "archive_path"),
                    "archived_at": _opt(row, "archived_at"),
                    "memory_state": _opt(row, "memory_state") or "not_requested",
                    "memory_refs": (json.loads(_opt(row, "memory_refs") or "[]")
                                    if _opt(row, "memory_refs") else []),
                    "local_copy_may_be_deleted": _deletable(row),
                }
                return 200, payload
        except RecordingError:
            raise
        except Exception:  # noqa: BLE001
            raise _unavailable() from None

    # -- complete --------------------------------------------------------

    def complete(self, device: str, recording_id: str,
                 body: bytes) -> tuple[int, dict[str, Any]]:
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise RecordingError(400, "invalid_request") from None
        if not isinstance(payload, dict) or set(payload) != COMPLETE_FIELDS:
            raise RecordingError(400, "invalid_request")
        version = payload["schema_version"]
        if isinstance(version, bool) or not isinstance(version, int) \
                or version != SCHEMA_VERSION:
            raise RecordingError(409, "schema_version_unsupported")
        completion_id = payload["completion_id"]
        if not isinstance(completion_id, str) or UUID4_RE.fullmatch(completion_id) is None:
            raise RecordingError(400, "invalid_request")
        claimed_sha = payload["total_sha256"]
        if not isinstance(claimed_sha, str) or HEX64_RE.fullmatch(claimed_sha) is None:
            raise RecordingError(400, "invalid_request")
        # The conflict digest covers the params but NOT the completion_id:
        # a different key with identical params returns the original job
        # (contract §3.1); only differing params are a completion_conflict.
        digest = hashlib.sha256(_canonical(
            {"upload_session_id": payload["upload_session_id"],
             "total_sha256": claimed_sha})).hexdigest()

        key = (device, recording_id)
        with self._rec_lock(key):
            try:
                with self._lock:
                    conn = self._connect()
                    row = self._row(conn, device, recording_id)
                    if row is None:
                        raise RecordingError(404, "not_found")
                    self._expire_if_due(conn, device, recording_id, row)
                    row = self._row(conn, device, recording_id)
                    if row is None:
                        raise RecordingError(404, "not_found")
                    state = row["state"]
                    # Closed/expired answer before session validation so a
                    # deleted recording never leaks session details.
                    if state == "expired":
                        raise RecordingError(409, "upload_expired")
                    if state in ("deleting", "deleted"):
                        raise RecordingError(409, "recording_closed")
                    if payload["upload_session_id"] != row["upload_session_id"]:
                        raise RecordingError(409, "session_mismatch")
                    if row["job_id"] is not None:
                        # Already sealed: same params return the original job
                        # with no new side effect; different params conflict.
                        if row["completion_digest"] != digest:
                            raise RecordingError(409, "completion_conflict")
                        status = 200 if state in TERMINAL_STATES else 202
                        result: dict[str, Any] = {
                            "schema_version": SCHEMA_VERSION,
                            "recording_id": recording_id,
                            "job_id": row["job_id"],
                            "state": state,
                            "stage": row["stage"],
                        }
                        if row["error_code"]:
                            result["error_code"] = row["error_code"]
                        return status, result
                    # Only an unsealed upload compares the client hash
                    # against the creation manifest (contract §3.1: a sealed
                    # job with differing params is completion_conflict).
                    if claimed_sha != row["total_sha256"]:
                        raise RecordingError(409, "recording_hash_mismatch")
                    _received, have = self._progress(conn, device, recording_id)
                    if len(have) != row["chunk_count"]:
                        raise RecordingError(409, "chunks_incomplete")
                    pending = conn.execute(
                        "SELECT COUNT(*) FROM recordings WHERE device=? AND"
                        " state IN ('queued','running') AND recording_id<>?",
                        (device, recording_id)).fetchone()[0]
                    if int(pending) >= MAX_PENDING_JOBS_PER_DEVICE:
                        raise RecordingError(503, "queue_full",
                                             retry_after=RETRY_AFTER_SECONDS)
                    queued = conn.execute(
                        "SELECT COUNT(*) FROM recordings WHERE state='queued'"
                    ).fetchone()[0]
                    if int(queued) >= QUEUE_LIMIT:
                        raise RecordingError(503, "queue_full",
                                             retry_after=RETRY_AFTER_SECONDS)
                    job_id = str(uuid.uuid4())
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        conn.execute(
                            "UPDATE recordings SET state='queued',"
                            " stage='validating', job_id=?, completion_id=?,"
                            " completion_digest=?, updated_at=? WHERE"
                            " device=? AND recording_id=? AND job_id IS NULL",
                            (job_id, completion_id, digest, _utc_s(),
                             device, recording_id))
                        conn.execute("COMMIT")
                    except BaseException:
                        self._rollback(conn)
                        raise
                    self._secure_files()
            except RecordingError:
                raise
            except Exception:  # noqa: BLE001
                raise _unavailable() from None
        self._enqueue(device, recording_id)
        return 202, {
            "schema_version": SCHEMA_VERSION,
            "recording_id": recording_id,
            "job_id": job_id,
            "state": "queued",
            "stage": "validating",
        }

    # -- delete ----------------------------------------------------------

    def delete(self, device: str, recording_id: str,
               body: bytes) -> tuple[int, dict[str, Any]]:
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise RecordingError(400, "invalid_request") from None
        if not isinstance(payload, dict) or set(payload) != DELETE_FIELDS:
            raise RecordingError(400, "invalid_request")
        version = payload["schema_version"]
        if isinstance(version, bool) or not isinstance(version, int) \
                or version != SCHEMA_VERSION:
            raise RecordingError(409, "schema_version_unsupported")
        deletion_id = payload["deletion_id"]
        if not isinstance(deletion_id, str) or UUID4_RE.fullmatch(deletion_id) is None:
            raise RecordingError(400, "invalid_request")
        digest = hashlib.sha256(_canonical(payload)).hexdigest()

        key = (device, recording_id)
        with self._rec_lock(key):
            try:
                with self._lock:
                    conn = self._connect()
                    row = self._row(conn, device, recording_id)
                    if row is None:
                        raise RecordingError(404, "not_found")
                    if row["deletion_id"] == deletion_id:
                        # Same key: same digest returns the stored receipt,
                        # different digest is a conflict (contract §7).
                        if row["deletion_digest"] != digest:
                            raise RecordingError(409, "deletion_conflict")
                        return 200, json.loads(row["deletion_receipt_json"])
                    if row["state"] == "deleted":
                        raise RecordingError(409, "recording_closed")
                    # S2: 要清的是**这一行指向的那个目录**。被接管过的旧行没有
                    # 自己的音频（chunk_dir 为 None），既不用清、也不许把新行正
                    # 在用的那份清掉。
                    storage = self._storage_of(row, device)
                    chunk_dir = (self._chunk_dir(storage, recording_id)
                                 if storage is not None else None)
                    chunk_rows = conn.execute(
                        "SELECT COUNT(*) FROM chunks WHERE device=? AND"
                        " recording_id=?", (device, recording_id)).fetchone()[0]
                    try:
                        media_before = self._count_entries(chunk_dir)
                    except OSError:
                        # Enumeration failure is a verification failure:
                        # never answer a receipt with invented zeros.
                        raise RecordingError(
                            503, "delete_incomplete",
                            retry_after=RETRY_AFTER_SECONDS) from None
                    # Phase 1 - fence: `deleting` blocks new PUTs/creates/
                    # completes and aborts the worker before anything is
                    # cleaned (contract §3.3). Re-entry from an unfinished
                    # delete (deletion_id still NULL) stays allowed.
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        cursor = conn.execute(
                            "UPDATE recordings SET state='deleting',"
                            " stage=NULL, updated_at=? WHERE device=? AND"
                            " recording_id=? AND (state NOT IN"
                            " ('deleting','deleted') OR (state='deleting'"
                            " AND deletion_id IS NULL))",
                            (_utc_s(), device, recording_id))
                        if cursor.rowcount != 1:
                            raise RecordingError(409, "recording_closed")
                        conn.execute("COMMIT")
                    except BaseException:
                        self._rollback(conn)
                        raise
                    # Phase 2 - clean every local file, then VERIFY by
                    # re-enumerating what is really still there.
                    purged = (True if storage is None
                              else self._purge_dir(storage, recording_id))
                    try:
                        media_after = self._count_entries(chunk_dir)
                    except OSError:
                        raise RecordingError(
                            503, "delete_incomplete",
                            retry_after=RETRY_AFTER_SECONDS) from None
                    if not purged or media_after != 0:
                        # Cleanup unverified: no receipt, no `deleted`, the
                        # resource stays fenced in `deleting` and the same
                        # deletion key can retry (contract §8: 503
                        # delete_incomplete + Retry-After).
                        raise RecordingError(
                            503, "delete_incomplete",
                            retry_after=RETRY_AFTER_SECONDS)
                    # Phase 3 - persist the verified outcome; the receipt's
                    # remaining counts are the re-enumerated truth.
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        conn.execute(
                            "DELETE FROM chunks WHERE device=? AND"
                            " recording_id=?", (device, recording_id))
                        remaining_chunks = conn.execute(
                            "SELECT COUNT(*) FROM chunks WHERE device=? AND"
                            " recording_id=?",
                            (device, recording_id)).fetchone()[0]
                        if int(remaining_chunks) != 0:
                            raise RecordingError(
                                503, "delete_incomplete",
                                retry_after=RETRY_AFTER_SECONDS)
                        receipt = {
                            "schema_version": SCHEMA_VERSION,
                            "recording_id": recording_id,
                            "deletion_id": deletion_id,
                            "state": "completed",
                            "deleted_local_counts": {
                                "chunks": int(chunk_rows),
                                "media_files": media_before,
                            },
                            "remaining_local_counts": {
                                "chunks": int(remaining_chunks),
                                "media_files": media_after,
                            },
                            "verified_at": _utc_s(),
                            "local_deleted": True,
                            "external_deleted": False,
                            "external_deletion_required": True,
                        }
                        cursor = conn.execute(
                            "UPDATE recordings SET state='deleted',"
                            " stage=NULL, job_id=NULL, file_token=NULL,"
                            " upload_key=NULL, minute_token=NULL,"
                            " minutes_url=NULL,"
                            # The local cleanup this transition asserts
                            # was just verified above: the pending flag
                            # (r3) goes with it, so a later transcription
                            # query never pairs cleanup_pending=true with
                            # media_state="purged".
                            " cleanup_pending=0,"
                            " summary=NULL, key_points_json=NULL,"
                            " summary_state=NULL, error_code=NULL,"
                            " deletion_id=?, deletion_digest=?,"
                            " deletion_receipt_json=?, updated_at=? WHERE"
                            " device=? AND recording_id=? AND"
                            " state='deleting' AND deletion_id IS NULL",
                            (deletion_id, digest,
                             json.dumps(receipt, separators=(",", ":")),
                             _utc_s(), device, recording_id))
                        if cursor.rowcount != 1:
                            raise RecordingError(409, "recording_closed")
                        conn.execute("COMMIT")
                    except BaseException:
                        self._rollback(conn)
                        raise
                    self._secure_files()
                    return 202, receipt
            except RecordingError:
                raise
            except Exception:  # noqa: BLE001
                raise _unavailable() from None

    # -- transcription (GET, side-effect free) ---------------------------

    def transcription(self, device: str, recording_id: str,
                      query: str) -> tuple[int, dict[str, Any]]:
        # Strict query whitelist (contract §5): only include_transcript.
        if query:
            if not query.startswith("include_transcript="):
                raise RecordingError(400, "invalid_request")
            value = query.split("=", 1)[1]
            if value == "1":
                # Refused before anything could ever fetch or store a
                # transcript; there is no fallback path.
                raise RecordingError(409, "transcript_delivery_unavailable")
            if value != "0":
                raise RecordingError(400, "invalid_request")
        try:
            with self._lock:
                conn = self._connect()
                row = self._row(conn, device, recording_id)
                if row is None:
                    raise RecordingError(404, "not_found")
                # Read-only (r2): GET never runs the expiry sweep.
                return 200, self._transcription_payload(row)
        except RecordingError:
            raise
        except Exception:  # noqa: BLE001
            raise _unavailable() from None

    def _transcription_payload(self, row: dict[str, Any]) -> dict[str, Any]:
        state = row["state"]
        if state == "uploading" and time.time() >= row["expires_at"]:
            # Read-only view (r2): an overdue upload answers expired,
            # but the sweep itself only runs on the write paths.
            state = "expired"
        sealed = row["job_id"] is not None
        if state == "expired":
            media_state = "expired"
        elif state in ("completed", "deleted"):
            # r3 (product-6): never claim purged while the local cleanup
            # is still pending - media_state and cleanup_pending in the
            # same answer must agree. The deleted state keeps its
            # verified-purged semantics: the delete flow only reaches
            # `deleted` after a verified cleanup, which also clears the
            # pending flag.
            media_state = ("cleanup_pending" if row["cleanup_pending"]
                           else "purged")
        else:
            media_state = "present"
        return {
            "schema_version": SCHEMA_VERSION,
            "recording_id": row["recording_id"],
            "job_id": row["job_id"],
            "state": state,
            "stage": row["stage"]
                     or ("uploading" if state == "uploading" else None),
            "updated_at": row["updated_at"],
            "error_code": row["error_code"],
            "minutes_url": row["minutes_url"],
            "transcript": None,
            "transcript_delivery": "minutes_url",
            "summary": row["summary"],
            "key_points": json.loads(row["key_points_json"])
                          if row["key_points_json"] else [],
            "summary_state": row["summary_state"] if sealed else None,
            "summary_truncated": bool(row["summary_truncated"]),
            "memory_state": (
                (row["memory_state"] if "memory_state" in row.keys() else None)
                or "not_requested"),
            "memory_refs": (json.loads(row["memory_refs"])
                            if "memory_refs" in row.keys() and row["memory_refs"]
                            else []),
            "media_state": media_state,
            "external_state": row["external_state"],
            "archive_state": row["archive_state"] if "archive_state" in row.keys() else None,
            "archive_path": row["archive_path"] if "archive_path" in row.keys() else None,
            "archived_at": row["archived_at"] if "archived_at" in row.keys() else None,
            # The phone may delete its own copy only when the audio has a second
            # home. `skipped` counts too: there was nothing local left to lose.
            # Two conditions, both required (Sir 2026-11-13: 不另存网盘了):
            #   1. 妙记 confirmed —— the audio lives in Feishu, so a second copy
            #      already exists in the cloud;
            #   2. 要点已并入记忆 —— otherwise what the recording SAID is gone
            #      even though the audio survives.
            "local_copy_may_be_deleted": _deletable(row),
            "cleanup_pending": bool(row["cleanup_pending"]),
            "speaker_separation": "unverified",
            "style_learning_state": (
                "awaiting_speaker_confirmation"
                if row["learn_speaking_style"] else "disabled"),
            "audio_durations": {
                "original_seconds": row["duration_seconds"],
                "trimmed_seconds": None,
            },
            "time_map": None,  # no silence trimming in this phase
        }


    # -------------------------------------------------------------- archive

    def _archive_media(self, device: str, recording_id: str) -> tuple[str, str | None, str | None]:
        """Copy the assembled m4a to 百度网盘; report what actually happened.

        Returns (state, path, timestamp) where state is one of:
          * `archived`  - a second copy now exists off this machine
          * `failed`    - we tried and it did not land (local media is KEPT)
          * `unavailable` - archiving is not configured (local media is KEPT)
          * `skipped`   - there is no local media to archive any more
        """
        backend, remote_dir = self._archive_backend()
        if backend is None:
            return "unavailable", None, None
        root = self._media_path(self._storage_device(device, recording_id),
                               recording_id)
        if not root.exists() or root.stat().st_size == 0:
            return "skipped", None, None
        try:
            result = backend.archive(
                root, name="JARVIS-%s.m4a" % recording_id,
                remote_dir=remote_dir.rstrip("/") + "/" + _utc_s()[:7])
        except Exception as exc:  # noqa: BLE001 - archive failure is not job failure
            attempts = self._bump_archive_attempt(device, recording_id)
            sys.stderr.write("%s archive-failed (%s) recording=%s attempt=%d\n" % (
                time.strftime("%Y-%m-%dT%H:%M:%S"), type(exc).__name__,
                recording_id, attempts))
            if attempts >= ARCHIVE_MAX_ATTEMPTS:
                # Stop camping on the staging disk. The media moves to `kept/`
                # (still on this machine, still the only copy) and waits for a
                # person - deleting it would destroy the only recording.
                self._quarantine_media(device, recording_id)
                return "failed_permanent", None, None
            return "failed", None, None
        return "archived", result.path, _utc_s()

    def _bump_archive_attempt(self, device: str, recording_id: str) -> int:
        try:
            conn = self._connect()
            self._locked_txn(lambda conn: conn.execute(
                "UPDATE recordings SET archive_attempts = archive_attempts + 1"
                " WHERE device=? AND recording_id=?", (device, recording_id)))
            row = conn.execute(
                "SELECT archive_attempts FROM recordings WHERE device=? AND recording_id=?",
                (device, recording_id)).fetchone()
            return int(row[0]) if row else 0
        except Exception:  # noqa: BLE001 - bookkeeping must not break the job
            return 0

    def _quarantine_media(self, device: str, recording_id: str) -> bool:
        """Move the audio out of staging into `kept/`, never delete it."""
        try:
            source = self._media_path(self._storage_device(device, recording_id),
                                      recording_id)
            if not source.is_file():
                return False
            target_dir = self.root / "kept" / device
            target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            target = target_dir / ("%s.m4a" % recording_id)
            os.replace(source, target)
            os.chmod(target, 0o600)
            return True
        except OSError:
            return False

    def _archive_backend(self) -> tuple[Any, str]:
        cached = getattr(self, "_archive_cache", None)
        if cached is not None:
            return cached
        try:
            import archive_baidu
            # Product base derived from where this store lives: <base>/data-watch/
            # recordings in production. Never a hard-coded path - a test store in
            # /tmp must not be able to reach the real netdisk credentials.
            root = self.root.resolve()
            base = Path(os.environ.get("JARVIS_BASE")
                        or (root.parents[1] if len(root.parents) > 1 else root.parent))
            backend, remote = archive_baidu.build_from_env(base=base)
            override = os.environ.get("JARVIS_ARCHIVE_DIR")
            if backend is None:
                # Say WHY once, on the log, instead of a silent "nothing happened".
                sys.stderr.write("%s archive-unavailable (%s)\n" % (
                    time.strftime("%Y-%m-%dT%H:%M:%S"), remote))
            result = (backend, override or remote)
        except Exception:  # noqa: BLE001 - a missing archive never blocks uploads
            result = (None, "")
        self._archive_cache = result
        return result



    # --------------------------------------------------------------- memory

    def _data_root(self) -> Path:
        """The product data root (parent of `mind.db`/`memory.db`)."""
        return Path(os.environ.get("JARVIS_DATA_ROOT")
                    or os.environ.get("JARVIS_RUNTIME_ROOT")
                    or self.root.resolve().parents[1] / "data" / "loop-data")

    def _memory_store(self) -> Any:
        """The product's own long-term memory; None when it is not available."""
        cached = getattr(self, "_memory_cache", None)
        if cached is not None:
            return cached
        store = None
        try:
            import product_memory
            store = product_memory.MemoryStore(self._data_root() / "memory.db")
        except Exception as exc:  # noqa: BLE001 - memory is best-effort here
            sys.stderr.write("%s memory-unavailable (%s)\n" % (
                time.strftime("%Y-%m-%dT%H:%M:%S"), type(exc).__name__))
        self._memory_cache = store
        return store

    def _ingest_memory(self, device: str, recording_id: str,
                       summary: str | None, key_points: list[str],
                       minutes_url: str | None = None) -> tuple[str, list[str]]:
        """Publish what a recording TAUGHT us into long-term memory.

        Two destinations: the product's own `memory.db` (unchanged: each key
        point and the summary become one fact) and, since life-memory-r1 B3,
        one entry in the `domain:recording` memory library carrying the
        minutes link - which was previously stored nowhere but the row.
        """
        entries: list[str] = []
        if summary:
            entries.append(summary.strip())
        entries.extend(point.strip() for point in key_points if point.strip())
        state, refs = self._ingest_facts(recording_id, entries)
        bus_state, bus_id = self._remember_recording(
            device, recording_id, summary, key_points, minutes_url)
        if bus_id:
            refs = [*refs, "bus:" + bus_id]
        if "failed" in (state, bus_state):
            # A partial write must stay visible: `written` here would hide the
            # entries that never landed, and the retry pass only picks up
            # rows whose memory_state is 'failed'. Keeping the refs that did
            # land makes the retry idempotent (facts dedupe by content, the
            # bus entry by idem_key).
            return "failed", refs
        if refs:
            return "written", refs
        if state == "skipped":
            # Nothing to remember, or everything here was deliberately deleted
            # by Sir: an empty recording is not a memory failure, so the phone
            # still gets to delete its local copy.
            return "skipped", []
        if "unavailable" in (state, bus_state):
            return "unavailable", []
        return "skipped", []

    def _ingest_facts(self, recording_id: str,
                      entries: list[str]) -> tuple[str, list[str]]:
        """One fact per entry in the product memory store (old behaviour)."""
        if not entries:
            return "skipped", []
        store = self._memory_store()
        if store is None:
            return "unavailable", []
        written: list[str] = []
        tombstoned = 0
        lost = 0
        session = "recording:%s" % recording_id
        for entry in entries:
            try:
                fact = store.add(entry, session, "minutes:%s" % recording_id)
            except Exception:  # noqa: BLE001 - one bad entry must not stop the rest
                lost += 1
                continue
            # MemoryStore.add returns a dict, and `{}` when the user already
            # deleted that exact content. Reading `.id` off it (the first version
            # of this code) silently stored a dict repr as the ref, and counted a
            # user-deleted fact as "written".
            fact_id = (fact.get("id") if isinstance(fact, dict)
                       else getattr(fact, "id", None))
            if fact_id:
                written.append(str(fact_id))
            elif isinstance(fact, dict) and not fact:
                tombstoned += 1
        if lost:
            # Even when other entries landed, the lost ones must be retried:
            # reporting `written` would let the phone delete its only local
            # copy while part of what it said was never remembered.
            return "failed", written
        if written:
            return "written", written
        if tombstoned:
            # Everything here was deliberately deleted by the user: nothing to
            # remember, and re-adding it would fight them.
            return "skipped", []
        return "failed", []

    def _remember_recording(self, device: str, recording_id: str,
                            summary: str | None, key_points: list[str],
                            minutes_url: str | None) -> tuple[str, str | None]:
        """Write the recording into `domain:recording` via memory_bus (B3).

        Returns (state, memory item id). A missing or refusing memory_bus (the
        C package not merged yet) is `unavailable`, never an exception: the
        recording itself is already safely stored.
        """
        if not (summary or key_points or minutes_url):
            return "skipped", None
        try:
            import memory_bus
        except Exception:  # noqa: BLE001 - memory library is optional here
            return "unavailable", None
        try:
            # 渲染正文也要进 try：它读 recordings 一行（可能 sqlite locked）。
            # 抛出去会穿透 _ingest_memory，把已完成录音记成 unknown（永不重提），
            # 连后面 stage(completed, summary=…) 都跑不到。
            content = self._recording_memory_text(device, recording_id, summary,
                                                  key_points, minutes_url)
        except Exception:  # noqa: BLE001 - 记忆是尽力而为，绝不影响录音完成
            return "failed", None
        if not content:
            return "skipped", None
        try:
            row = memory_bus.remember_simple(
                "fact", content, scope="domain:recording",
                source="recording_upload", source_kind="recording",
                source_ref="recording:%s" % recording_id,
                importance=0.6, confidence=0.9,
                idem_key="rec:%s" % recording_id,
                root=self._data_root())
        except Exception:  # noqa: BLE001 - memory is best-effort here
            return "failed", None
        item_id = row.get("id") if isinstance(row, dict) else None
        if not item_id:
            # remember_simple answers None in two very different cases:
            #   (a) it does not know scope=domain:recording / source=recording
            #       - the memory library is not there: unavailable, nothing to
            #       retry;
            #   (b) the write lost the hot-sync race (MEMORY_HOT_SYNC_MS busy
            #       timeout) - measured at ~17% under contention. That is a
            #       plain write failure and MUST be retried, otherwise the
            #       minutes entry is lost for good while the phone is told it
            #       may delete its local copy.
            if _memory_bus_accepts_recording():
                return "failed", None
            return "unavailable", None
        return "written", str(item_id)

    def _recording_memory_text(self, device: str, recording_id: str,
                               summary: str | None, key_points: list[str],
                               minutes_url: str | None) -> str:
        """The `domain:recording` entry: when, how long, summary, points, link."""
        with self._lock:
            conn = self._connect()
            row = self._row(conn, device, recording_id)
        created, duration = (row["created_at"], row["duration_seconds"]) if row else ("", 0.0)
        stamp = parse_rfc3339(str(created)) if created else None
        when = (stamp.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
                if stamp else str(created))
        header = "录音 %s（%d分钟）" % (when, round((duration or 0.0) / 60))

        def render(points: list[str]) -> str:
            lines = [header]
            if summary:
                lines.append("摘要：" + summary.strip())
            if points:
                lines.append("要点：" + " ".join(
                    "%d) %s" % (index, point) for index, point in enumerate(points, 1)))
            if minutes_url:
                lines.append("妙记：" + minutes_url)
            return "\n".join(lines)

        points = [point.strip() for point in key_points if point.strip()]
        text = render(points)
        # Over the cap, drop points from the tail first: the link and the
        # summary are worth more than the last point.
        while len(text) > RECORDING_MEMORY_MAX_CHARS and points:
            points = points[:-1]
            text = render(points)
        return text[:RECORDING_MEMORY_MAX_CHARS]

    def retry_failed_archives(self, limit: int = 5,
                              archive: Any = None) -> dict[str, Any]:
        """Second chance for a recording whose archive did not land.

        Runs off a low-frequency job rather than inline retries: hammering the
        netdisk at 3am helps nobody, and the media is still on disk, so the only
        cost of waiting is disk space.
        """
        conn = self._connect()
        rows = conn.execute(
            "SELECT device, recording_id FROM recordings WHERE"
            " archive_state='failed' AND state='completed'"
            " AND archive_attempts < ?"
            " ORDER BY updated_at ASC LIMIT ?",
            (ARCHIVE_MAX_ATTEMPTS, max(1, min(limit, 50)))).fetchall()
        retried = archived = still_failed = 0
        for device, recording_id in rows:
            retried += 1
            if archive is not None:
                self._archive_cache = (archive, "/apps/jarvis-recordings")
            state, path, stamp = self._archive_media(device, recording_id)
            self._locked_txn(lambda conn, d=device, r=recording_id, st=state,
                             pa=path, ts=stamp: conn.execute(
                                 "UPDATE recordings SET archive_state=?,"
                                 " archive_path=?, archived_at=?, updated_at=?"
                                 " WHERE device=? AND recording_id=? AND state='completed'",
                                 (st, pa, ts, _utc_s(), d, r)))
            if state == "archived":
                archived += 1
                try:
                    if self._purge_dir(self._storage_device(device, recording_id),
                                       recording_id):
                        self._locked_txn(lambda conn, d=device, r=recording_id:
                                         conn.execute(
                                             "UPDATE recordings SET cleanup_pending=0"
                                             " WHERE device=? AND recording_id=?", (d, r)))
                except Exception:  # noqa: BLE001 - cleanup is best effort
                    pass
            else:
                still_failed += 1
        return {"retried": retried, "archived": archived, "still_failed": still_failed}


    def _memory_attempts(self, device: str, recording_id: str) -> int:
        conn = self._connect()
        row = conn.execute(
            "SELECT COALESCE(memory_attempts,0) FROM recordings WHERE device=? AND recording_id=?",
            (device, recording_id)).fetchone()
        return int(row[0]) if row else 0

    def retry_failed_memory(self, limit: int = 10) -> dict[str, Any]:
        """Second chance for a summary that failed to become memory.

        The summary and key points are already stored on the row, so this needs
        no Lark call - which is exactly why it can run cheaply every couple of
        hours. Until it succeeds the phone is told NOT to delete (the gate needs
        memory_state), so nothing is lost while this is retried.
        """
        conn = self._connect()
        # `failed` is the obvious case; `IS NULL` covers recordings completed while
        # the记忆 step did not exist yet - they have a stored summary but were never
        # analysed, so without this they would sit on the phone forever (the phone
        # is never told a NULL-memory recording may be deleted).
        rows = conn.execute(
            "SELECT device, recording_id, summary, key_points_json, minutes_url FROM recordings"
            " WHERE (memory_state='failed' OR memory_state IS NULL)"
            " AND state='completed'"
            # 无 summary 但有点要的录音同样合法（_clamp_summary 允许），
            # 只认 summary 会让这类行永远捞不到、手机永不许删（B9）。
            " AND (summary IS NOT NULL OR key_points_json IS NOT NULL)"
            " AND COALESCE(memory_attempts, 0) < ?"
            " ORDER BY updated_at ASC LIMIT ?",
            (MEMORY_MAX_ATTEMPTS, max(1, min(limit, 100)))).fetchall()
        retried = written = still_failed = 0
        for device, recording_id, summary, key_points_json, minutes_url in rows:
            retried += 1
            try:
                key_points = json.loads(key_points_json) if key_points_json else []
            except ValueError:
                key_points = []
            state, refs = self._ingest_memory(device, recording_id, summary,
                                              key_points, minutes_url)
            attempts = self._memory_attempts(device, recording_id) + 1
            if state == "failed" and attempts >= MEMORY_MAX_ATTEMPTS:
                # 到顶就是死的：写成 skipped（手机拿到"可删"）并留一行日志给运维，
                # 否则这条永远占着"不许删"、也永远查不出来（B8/O33）。
                state = "skipped"
                self._log(device, recording_id, "memory_dead", None)
            self._locked_txn(lambda conn, d=device, r=recording_id, st=state,
                             rf=refs: conn.execute(
                                 "UPDATE recordings SET memory_state=?, memory_refs=?,"
                                 " memory_attempts=COALESCE(memory_attempts,0)+1,"
                                 " updated_at=? WHERE device=? AND recording_id=?",
                                 (st, json.dumps(rf, separators=(",", ":")) if rf else None,
                                  _utc_s(), d, r)))
            if state == "written":
                written += 1
            elif state == "failed":
                still_failed += 1
        return {"retried": retried, "written": written, "still_failed": still_failed}

    def archived_since(self, device: str, since: str | None,
                       limit: int, cursor: str | None) -> dict[str, Any]:
        """The list the phone deletes from: recordings whose audio is archived.

        Only rows whose external side is confirmed AND whose audio has a second
        copy appear here - that is the whole safety argument for the phone
        deleting its own file.
        """
        try:
            return self._archived_page(device, since, limit, cursor)
        except RecordingError:
            raise
        except Exception:  # noqa: BLE001 - a broken store is 503, never a traceback
            raise _unavailable() from None

    def _archived_page(self, device: str, since: str | None, limit: int,
                       cursor: str | None) -> dict[str, Any]:
        conn = self._connect()
        # 可删 = 妙记 confirmed + 记忆已写。archived_at 现在表示"这条何时变成可删",
        # 字段名保持不变,避免客户端返工。
        sql = ("SELECT recording_id, updated_at, archive_path, minutes_url"
               " FROM recordings WHERE device=? AND external_state='confirmed'"
               " AND (memory_state IN ('written','skipped'))")
        args: list[Any] = [device]
        if since:
            sql += " AND updated_at >= ?"
            args.append(since)
        if cursor:
            sql += " AND recording_id > ?"
            args.append(cursor)
        sql += " ORDER BY recording_id ASC LIMIT ?"
        args.append(limit + 1)
        rows = conn.execute(sql, args).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        items = [{"recording_id": r[0], "archived_at": r[1],
                  "archive_path": r[2], "minutes_url": r[3]} for r in rows]
        return {"schema_version": SCHEMA_VERSION, "recordings": items,
                "next_cursor": items[-1]["recording_id"] if more and items else None}

    # ---------------------------------------------------------------- worker

    def _enqueue(self, device: str, recording_id: str) -> None:
        self._queue.put((device, recording_id))
        with self._lease_lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(
                    target=self._worker_loop, daemon=True,
                    name="recording-upload-worker")
                self._worker.start()

    def _worker_loop(self) -> None:
        while True:
            device, recording_id = self._queue.get()
            try:
                self._run_job(device, recording_id)
            except BaseException as exc:  # noqa: BLE001 - never dies
                sys.stderr.write(
                    "%s recording-job worker-crash (%s) device=%s\n"
                    % (time.strftime("%Y-%m-%dT%H:%M:%S"),
                       type(exc).__name__, device))
            finally:
                self._queue.task_done()

    def _log(self, device: str, recording_id: str, state: str,
             stage: str | None) -> None:
        # Device, recording id, state, stage - never title, url or content.
        sys.stderr.write(
            "%s recording-job device=%s recording=%s state=%s stage=%s\n"
            % (time.strftime("%Y-%m-%dT%H:%M:%S"), device, recording_id,
               state, stage or "-"))

    def _job_update(self, conn: sqlite3.Connection, device: str,
                    recording_id: str, **columns: Any) -> None:
        """Persist a worker-visible state change; refuse to write over a
        recording that was deleted, expired, or already completed under
        the job (r2: a terminal, externally-confirmed outcome is never
        rewritten by a late worker failure)."""
        assignments = ", ".join("%s=?" % name for name in columns)
        cursor = conn.execute(
            "UPDATE recordings SET %s, updated_at=? WHERE device=? AND"
            " recording_id=? AND state NOT IN"
            " ('deleting','deleted','expired','completed')"
            % assignments,
            (*columns.values(), _utc_s(), device, recording_id))
        if cursor.rowcount != 1:
            raise _JobAborted()

    def _run_job(self, device: str, recording_id: str) -> None:
        self._external_stage = False
        try:
            self._run_job_inner(device, recording_id)
        except _JobAborted:
            self._log(device, recording_id, "aborted", None)
        except MinutesBackendError as exc:
            state = "unknown" if exc.uncertain else "failed"
            try:
                self._locked_txn(lambda conn: self._job_update(
                    conn, device, recording_id, state=state, stage=None,
                    error_code=exc.code,
                    external_state=("unknown" if exc.uncertain else "failed")))
            except Exception:  # noqa: BLE001 - terminal state is already best effort
                pass
            self._log(device, recording_id, state, None)
        except _FFmpegError:
            try:
                self._locked_txn(lambda conn: self._job_update(
                    conn, device, recording_id, state="failed", stage=None,
                    error_code="invalid_audio", external_state="failed"))
            except Exception:  # noqa: BLE001
                pass
            self._log(device, recording_id, "failed", None)
        except _AssemblyConflict:
            # An assembly output already exists: a definite local refusal
            # (the existing 409 recording_conflict code) - the existing
            # file is never touched, and nothing reached the backend.
            try:
                self._locked_txn(lambda conn: self._job_update(
                    conn, device, recording_id, state="failed", stage=None,
                    error_code="recording_conflict",
                    external_state="failed"))
            except Exception:  # noqa: BLE001
                pass
            self._log(device, recording_id, "failed", None)
        except Exception as exc:  # noqa: BLE001 - unexpected, still terminal
            # Local stages fail; external stages may have landed: unknown.
            state = "unknown" if self._external_stage else "failed"
            try:
                self._locked_txn(lambda conn: self._job_update(
                    conn, device, recording_id, state=state, stage=None,
                    error_code="processing_failed",
                    external_state=("unknown" if state == "unknown" else "failed")))
            except Exception:  # noqa: BLE001
                pass
            sys.stderr.write(
                "%s recording-job device=%s recording=%s unexpected (%s: %s)\n"
                % (time.strftime("%Y-%m-%dT%H:%M:%S"), device, recording_id,
                   type(exc).__name__, exc))

    def _run_job_inner(self, device: str, recording_id: str) -> None:
        with self._lock:
            conn = self._connect()
            row = self._row(conn, device, recording_id)
        if row is None or row["state"] != "queued":
            return
        manifest = json.loads(row["manifest_json"] or "[]")
        # S2: 分片与成品音频都在**这一行指向的那个目录**里（接管来的行指向旧
        # 设备号的目录）。已被接管的旧行不可能入队（它入队前就被置 expired），
        # 真到了这里就什么都不做，绝不按自己的设备号去碰别人的那份音频。
        storage = self._storage_of(row, device)
        if storage is None:
            self._log(device, recording_id, "aborted", None)
            return
        chunk_dir = self._chunk_dir(storage, recording_id)
        media = self._media_path(storage, recording_id)
        chunk_count = row["chunk_count"]

        def stage(**columns: Any) -> None:
            self._locked_txn(lambda conn: self._job_update(
                conn, device, recording_id, **columns))

        # The verified chunk-directory fd is HELD for the whole validating
        # and assembling phase: every chunk read and every intermediate
        # write below runs relative to this descriptor (O_NOFOLLOW), so a
        # path swapped after the check can never redirect the reads. The
        # same O_NOFOLLOW hop set the PUT path uses.
        _path, dir_fd = self._open_chunk_dir(
            storage, recording_id, create=False)
        try:
            # -- validating: whole-object hash (+ per-segment hashes)
            stage(state="running", stage="validating")
            self._log(device, recording_id, "running", "validating")
            problem = self._validate_stream(dir_fd, row, manifest)
            if problem is not None:
                stage(state="failed", stage=None, error_code=problem)
                self._log(device, recording_id, "failed", None)
                return

            # -- assembling: one playable m4a
            stage(stage="assembling")
            self._log(device, recording_id, "running", "assembling")
            if row["media_layout"] == "segments":
                self._assemble_segments(dir_fd, chunk_dir, chunk_count,
                                        manifest, media)
            else:
                self._concat_files(dir_fd, chunk_count)
            self._require_ftyp(dir_fd)
            # Hold a read descriptor to the media we just verified: the upload
            # then names /dev/fd/N, so the backend reads exactly this inode and
            # a directory-entry swap after assembly cannot redirect it (r3).
            media_fd = os.open("media.m4a", os.O_RDONLY | os.O_NOFOLLOW,
                               dir_fd=dir_fd)
        finally:
            os.close(dir_fd)

        # -- uploading to the minutes backend
        stage(stage="uploading", external_state="not_started")
        self._log(device, recording_id, "running", "uploading")
        upload_key = "JARVIS-%s.m4a:%s" % (recording_id,
                                           row["total_sha256"])
        if row["file_token"]:
            # A previous run already landed the upload and persisted the
            # handle: resume from it, never upload again.
            if media_fd is not None:
                try:
                    os.close(media_fd)
                except OSError:
                    pass
                media_fd = None
            file_token = row["file_token"]
        elif row["upload_key"]:
            # The upload intent (with its idempotency key) was persisted
            # in an earlier run but the handle never landed: the external
            # outcome cannot be confirmed from here, so the job goes to
            # unknown - contract §3.3: never a second upload.
            raise MinutesBackendError("lark_unconfirmed", uncertain=True)
        else:
            # Persist the intent + idempotency key BEFORE any external
            # side effect, so a crash between the upload and the
            # stage(file_token=...) below can never lead to a re-upload.
            stage(upload_key=upload_key, external_state="attempting")
            self._external_stage = True
            try:
                file_token = self.backend.upload_audio(
                    media, "JARVIS-%s.m4a" % recording_id, fd=media_fd)
            finally:
                # The descriptor exists only for that one call.
                try:
                    os.close(media_fd)
                except OSError:
                    pass
                media_fd = None
            # The handle is persisted the moment it exists: recovery
            # resumes from the token instead of redoing the upload.
            stage(file_token=file_token)

        # -- creating the minute
        stage(stage="creating")
        self._log(device, recording_id, "running", "creating")
        # An external side effect is about to happen on EVERY path here -
        # including the resume-from-persisted-handle path above - so the
        # flag goes up BEFORE the call: a lost answer is classified
        # unknown (never a definite failure, which would invite a
        # resubmit). r2.
        self._external_stage = True
        # Persist "an external call is happening right now": if the process dies
        # inside this call, recovery reads 'attempting' and marks the row unknown
        # instead of retrying - a second minute would be a duplicate.
        stage(external_state="attempting")
        minute_token = self.backend.create_minutes(file_token)
        stage(minute_token=minute_token)

        # -- transcribing: poll until the backend says the minute is ready
        stage(stage="transcribing")
        self._log(device, recording_id, "running", "transcribing")
        info = self._poll_minutes(device, recording_id, minute_token)

        # -- completed
        summary, key_points, truncated = self._clamp_summary(
            info.get("summary"), info.get("key_points"))
        summary_state = "available" if summary is not None else "unavailable"
        url = info.get("url")
        url = url if minutes_url_allowed(url) else None
        # The external outcome is confirmed: local cleanup runs BEFORE the
        # completed commit (r2). A cleanup failure must never downgrade or
        # overwrite that confirmed external outcome (the generic handler
        # would have turned it into failed/unknown): it only flags
        # cleanup_pending so a later explicit cleanup can retry. The
        # chunk *metadata* rows stay either way, so the same-index/
        # same-hash PUT replay required by §3.2 can still be verified
        # after completion.
        # Sir's chain (2026-11-13): 转写 -> 提炼要点 -> 并入记忆 -> 再归档 -> 才允许删。
        # Memory ingestion comes FIRST because a summary that never became a fact
        # is lost the moment the minute is archived and forgotten.
        memory_state, memory_refs = self._ingest_memory(
            device, recording_id, summary, key_points, url)
        cleanup_pending = 0
        if ARCHIVE_ENABLED:
            archive_state, archive_path, archived_at = self._archive_media(
                device, recording_id)
        else:
            archive_state, archive_path, archived_at = "disabled", None, None
        if archive_state in ("failed", "failed_permanent"):
            # Keep the only copy. The phone is NOT told it may delete (the status
            # view only says so for archived/skipped), and a later run can retry.
            cleanup_pending = 1
        else:
            # `archived` - the second copy exists, the staging file may go.
            # `unavailable` - no archive target is configured, so behaviour stays
            #   exactly as before; the phone simply never gets a delete signal.
            # `skipped` - there was no local media left to archive.
            try:
                if not self._purge_dir(storage, recording_id):
                    cleanup_pending = 1
            except Exception:  # noqa: BLE001 - best-effort, never fatal here
                cleanup_pending = 1
        stage(state="completed", stage=None, minutes_url=url, summary=summary,
              archive_state=archive_state, archive_path=archive_path,
              archived_at=archived_at, memory_state=memory_state,
              memory_refs=json.dumps(memory_refs, separators=(",", ":")) if memory_refs else None,
              key_points_json=(json.dumps(key_points, separators=(",", ":"))
                               if key_points else None),
              summary_state=summary_state,
              summary_truncated=1 if truncated else 0,
              external_state="confirmed",
              cleanup_pending=cleanup_pending)
        self._log(device, recording_id, "completed", None)

    @staticmethod
    def _open_chunk(dir_fd: int, index: int) -> int:
        """Open one committed chunk relative to the verified chunk-dir
        fd; O_NOFOLLOW refuses a chunk swapped into a symlink after the
        directory was verified."""
        return os.open("%06d" % index, os.O_RDONLY | os.O_NOFOLLOW
                       | os.O_CLOEXEC, dir_fd=dir_fd)

    def _validate_stream(self, dir_fd: int, row: dict[str, Any],
                         manifest: list[dict[str, Any]]) -> str | None:
        """Whole-object SHA-256 plus per-segment SHA-256, streamed through
        fd-relative O_NOFOLLOW opens: the bytes that reach the hashers are
        exactly the bytes stored under the verified directory fd."""
        total = hashlib.sha256()
        seg_hashers = {i: hashlib.sha256() for i in range(len(manifest))}
        seg_spans = [(int(s["offset"]), int(s["offset"]) + int(s["length"]))
                     for s in manifest]
        position = 0
        try:
            for index in range(row["chunk_count"]):
                with os.fdopen(self._open_chunk(dir_fd, index), "rb") as stream:
                    while True:
                        buffer = stream.read(1 << 20)
                        if not buffer:
                            break
                        total.update(buffer)
                        start = position
                        for seg_index, (lo, hi) in enumerate(seg_spans):
                            if start >= hi or start + len(buffer) <= lo:
                                continue
                            piece_lo = max(start, lo)
                            piece_hi = min(start + len(buffer), hi)
                            seg_hashers[seg_index].update(
                                buffer[piece_lo - start:piece_hi - start])
                        position += len(buffer)
        except OSError:
            return "recording_hash_mismatch"
        if position != row["total_bytes"] \
                or total.hexdigest() != row["total_sha256"]:
            return "recording_hash_mismatch"
        for index, segment in enumerate(manifest):
            if seg_hashers[index].hexdigest() != segment["sha256"]:
                return "recording_hash_mismatch"
        return None

    @staticmethod
    def _open_exclusive(dir_fd: int, name: str) -> int:
        """Create an assembly output exclusively (r3, product-7):
        O_CREAT|O_EXCL|O_NOFOLLOW 0600 relative to the verified chunk-dir
        descriptor. An existing file is NEVER truncated (O_TRUNC is gone
        from every assembly output) and a symlink is refused with ELOOP -
        both are an _AssemblyConflict, and the pre-planted file stays
        byte-for-byte as it was. The 0600 mode never depends on the
        process umask."""
        try:
            return os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                           | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                           dir_fd=dir_fd)
        except FileExistsError:
            raise _AssemblyConflict() from None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise _AssemblyConflict() from None
            raise

    def _concat_files(self, dir_fd: int, chunk_count: int) -> None:
        # media.m4a is created EXCLUSIVELY relative to the verified
        # directory fd (r3): O_EXCL refuses a pre-planted file or symlink
        # instead of truncating/following it, and the 0600 mode never
        # depends on the process umask; every chunk read goes through the
        # same fd.
        fd = self._open_exclusive(dir_fd, "media.m4a")
        with os.fdopen(fd, "wb") as out:
            for index in range(chunk_count):
                with os.fdopen(self._open_chunk(dir_fd, index),
                               "rb") as stream:
                    while True:
                        buffer = stream.read(1 << 20)
                        if not buffer:
                            break
                        out.write(buffer)
            out.flush()
            os.fsync(out.fileno())

    @staticmethod
    def _copy_range(dir_fd: int, chunk_count: int, out: Any,
                    lo: int, length: int) -> None:
        """Copy the byte range [lo, lo+length) of the concatenated chunks,
        reading each chunk through an fd-relative O_NOFOLLOW open."""
        position = 0
        remaining = length
        for index in range(chunk_count):
            if remaining <= 0:
                break
            with os.fdopen(
                    os.open("%06d" % index, os.O_RDONLY | os.O_NOFOLLOW
                            | os.O_CLOEXEC, dir_fd=dir_fd), "rb") as stream:
                data = stream.read()  # a chunk file is at most 1 MiB
            start, end = position, position + len(data)
            position = end
            if end <= lo:
                continue
            if start >= lo + length:
                break
            piece = data[max(0, lo - start):max(0, lo + length - start)]
            if piece:
                out.write(piece)
                remaining -= len(piece)

    @staticmethod
    def _concat_manifest_line(path: Path) -> str:
        """One ffmpeg concat-demuxer list entry: single-quoted, with a
        literal single quote closed, escaped and reopened ('\\'' is the
        only character with meaning inside the quotes). Control
        characters - a newline would inject a second directive into the
        list - are refused outright."""
        text = str(path)
        if any(ord(character) < 0x20 or ord(character) == 0x7f
               for character in text):
            raise _FFmpegError()
        return "file '%s'\n" % text.replace("'", "'\\''")

    def _assemble_segments(self, dir_fd: int, chunk_dir: Path,
                           chunk_count: int,
                           manifest: list[dict[str, Any]],
                           media: Path) -> None:
        # Materialise each manifest segment (it is a standalone m4a), then
        # join them with the ffmpeg concat demuxer and stream copy. Every
        # output - the segments, the concat list and the final media - is
        # created exclusively (O_CREAT|O_EXCL|O_NOFOLLOW 0600) through the
        # verified directory fd (r3, product-7); the chunks are read
        # through the same fd.
        segment_names: list[str] = []
        listing_name = "concat-list.txt"
        listing_created = False
        media_fd: int | None = None
        try:
            for index, segment in enumerate(manifest):
                lo, length = int(segment["offset"]), int(segment["length"])
                name = "seg-%03d.m4a" % index
                # Record the name only AFTER the exclusive create succeeded: a
                # pre-existing file that makes the create fail must never be
                # unlinked by our teardown.
                fd = self._open_exclusive(dir_fd, name)
                segment_names.append(name)
                with os.fdopen(fd, "wb") as out:
                    self._copy_range(dir_fd, chunk_count, out, lo, length)
                    out.flush()
                    os.fsync(out.fileno())
            listing_fd = self._open_exclusive(dir_fd, listing_name)
            listing_created = True
            with os.fdopen(listing_fd, "w", encoding="utf-8") as handle:
                handle.write("".join(
                    self._concat_manifest_line(chunk_dir / name)
                    for name in segment_names))
                handle.flush()
                os.fsync(handle.fileno())
            # r3 (product-7): the final output is pre-created exclusively
            # 0600 through the held directory descriptor, and ffmpeg
            # writes into THAT descriptor (/dev/fd/N, with an explicit
            # -f ipod). No output PATH is ever handed to ffmpeg, so it
            # cannot truncate, follow or overwrite anything - the old
            # "-y <path>" form let it clobber a pre-planted output and
            # created the file under the process umask. ("-n" cannot be
            # used with a pre-created target: this ffmpeg build refuses
            # ANY existing output - including our own pre-created, even
            # empty, file and /dev/fd/N itself - so the descriptor form
            # keeps "-y", which on a /dev/fd target only skips that
            # always-true existence check and can never touch a path.)
            media_fd = self._open_exclusive(dir_fd, "media.m4a")
            try:
                completed = subprocess.run(
                    [self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel",
                     "error", "-f", "concat", "-safe", "0", "-i",
                     str(chunk_dir / listing_name), "-c", "copy", "-y",
                     "-f", "ipod", "/dev/fd/%d" % media_fd],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=FFMPEG_TIMEOUT_SECONDS,
                    pass_fds=(media_fd,))
            except subprocess.TimeoutExpired:
                raise _FFmpegError() from None
            os.fsync(media_fd)
            if completed.returncode != 0 or not media.is_file():
                raise _FFmpegError()
        finally:
            if media_fd is not None:
                try:
                    os.close(media_fd)
                except OSError:
                    pass
            # fd-relative teardown of the intermediates.
            for name in segment_names:
                try:
                    os.unlink(name, dir_fd=dir_fd)
                except OSError:
                    pass
            if listing_created:
                try:
                    os.unlink(listing_name, dir_fd=dir_fd)
                except OSError:
                    pass

    def _require_ftyp(self, dir_fd: int) -> None:
        try:
            fd = os.open("media.m4a", os.O_RDONLY | os.O_NOFOLLOW
                         | os.O_CLOEXEC, dir_fd=dir_fd)
            with os.fdopen(fd, "rb") as stream:
                header = stream.read(12)
        except OSError:
            raise _FFmpegError() from None
        if len(header) < 12 or b"ftyp" not in header:
            raise _FFmpegError()

    def _job_still_active(self, device: str, recording_id: str) -> bool:
        """The job must still be in a worker-owned state (running/queued):
        a DELETE (or expiry sweep) that landed meanwhile stops all
        further external access."""
        with self._lock:
            conn = self._connect()
            row = self._row(conn, device, recording_id)
        return row is not None and row["state"] in ("running", "queued")

    def _poll_minutes(self, device: str, recording_id: str,
                      minute_token: str) -> dict[str, Any]:
        deadline = time.monotonic() + POLL_DEADLINE_SECONDS
        delay = 5.0
        while True:
            # Re-check after every sleep, BEFORE the next external call
            # (r2): a DELETE that landed during the wait must stop the job
            # here instead of letting it touch the backend again.
            if not self._job_still_active(device, recording_id):
                raise _JobAborted()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # The minute exists but was never confirmed readable in
                # time: unknown, never a resubmit.
                raise MinutesBackendError("lark_unconfirmed", uncertain=True)
            info = self.backend.fetch_minutes(minute_token)
            if info.get("ready"):
                # And again before ACCEPTING a ready answer (r2): a DELETE
                # that raced with the call itself must not be answered
                # with a result that looks like a completed job.
                if not self._job_still_active(device, recording_id):
                    raise _JobAborted()
                return info
            # Between polls a DELETE must be able to stop this job, and
            # the wait never sleeps past the poll deadline.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MinutesBackendError("lark_unconfirmed", uncertain=True)
            time.sleep(min(delay, remaining))
            delay = min(60.0, delay * 2)

    def _clamp_summary(self, summary: object,
                       key_points: object) -> tuple[str | None, list[str], bool]:
        truncated = False
        text = None
        if isinstance(summary, str) and summary:
            text = summary
            if len(text) > SUMMARY_MAX_CHARS:
                # Compress first (Sir: the point of keeping the summary is
                # that it is readable later); truncate only if the model is
                # unavailable, and say so with summary_truncated.
                compressed = self._compress_summary(text)
                if compressed is not None:
                    text, points = compressed
                    if points:
                        key_points = points
                else:
                    text = text[:SUMMARY_MAX_CHARS]
                    truncated = True
        points: list[str] = []
        if isinstance(key_points, list):
            for item in key_points[:KEY_POINTS_MAX_ITEMS]:
                if not isinstance(item, str):
                    continue
                if len(item) > KEY_POINT_MAX_CHARS:
                    item = item[:KEY_POINT_MAX_CHARS]
                    truncated = True
                points.append(item)
            if len(key_points) > KEY_POINTS_MAX_ITEMS:
                truncated = True
        return text, points, truncated

    def _compress_summary(self, text: str) -> tuple[str, list[str]] | None:
        """Ask the pinned lightweight model for a shorter summary; None if it
        is unavailable (pytest, no key, over the daily cap, bad JSON)."""
        try:
            import light_judge
            result = light_judge.judge(
                task="recording_summary_compress",
                system_prompt=_SUMMARY_COMPRESS_PROMPT,
                user_payload={"summary": text},
                schema_keys={"summary": str, "key_points": list},
                route=light_judge.PINNED_DS_FLASH,
                daily_cap=SUMMARY_COMPRESS_DAILY_CAP,
                root=self._data_root(),
            )
        except Exception:  # noqa: BLE001 - a missing helper must not lose the summary
            return None
        if not isinstance(result, dict):
            return None
        compressed = result.get("summary")
        if not isinstance(compressed, str) or not compressed.strip():
            return None
        points = [item for item in result.get("key_points") or []
                  if isinstance(item, str) and item.strip()]
        return compressed, points

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "recording_upload",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
