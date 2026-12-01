"""``vendor/digital-life-core/src/json-safe.ts`` 的逐函数对译（无损 JSON 净化层）。

上游动机原样保留：DSH 对工具返回值做 snapshotJsonValue，八类值会被判"有损"，
所以出口必须先洗一遍，且**永不失败**。

差异说明（语言能力差异，不是行为差异）：
* 上游用 ``undefined`` 返回值表示"这个键该消失"；python 用模块哨兵 ``UNDEFINED``。
* 上游用 ``WeakSet`` 判环，python 用 ``id()`` 集合；对象图在单次调用内同步走完，
  不存在中途被回收的可能。
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from typing import Any

from .compat import js_char_code, js_len, js_slice

CIRCULAR = "[循环引用]"

_LONE_HIGH = re.compile("[\ud800-\udbff](?![\udc00-\udfff])")
_LONE_LOW = re.compile("(?<![\ud800-\udbff])[\udc00-\udfff]")
_CONTROL = re.compile("[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]")


class _Undefined:
    """``undefined`` 的替身：只在本模块内流转。"""

    __slots__ = ()

    def __repr__(self) -> str:
        return "UNDEFINED"


UNDEFINED = _Undefined()


def _to_iso(value: datetime) -> str:
    """``Date.prototype.toISOString``：UTC + 毫秒 + Z。"""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    value = value.astimezone(UTC)
    return value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def to_lossless_json(value: Any, seen: set[int] | None = None) -> Any:
    """把任意值深拷贝成无损 JSON（返回 ``UNDEFINED`` 表示这个键该删掉）。"""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return 0 if value == 0 else value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"[二进制 {len(bytes(value))} 字节]"
    if isinstance(value, datetime):
        return _to_iso(value)
    if callable(value) and not isinstance(value, (dict, list, tuple, set, frozenset)):
        return UNDEFINED

    marks = set() if seen is None else seen
    marker = id(value)
    if marker in marks:
        return CIRCULAR
    marks.add(marker)
    try:
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for key, item in value.items():
                child = to_lossless_json(item, marks)
                if child is UNDEFINED:
                    continue
                out[str(key)] = child
            return out
        if isinstance(value, (list, tuple)):
            items: list[Any] = []
            for entry in value:
                child = to_lossless_json(entry, marks)
                items.append(None if child is UNDEFINED else child)
            return items
        if isinstance(value, (set, frozenset)):
            return [to_lossless_json(item, marks) for item in value]
        fields = getattr(value, "__dict__", None)
        if isinstance(fields, dict):
            return to_lossless_json(fields, marks)
        return str(value)
    finally:
        marks.discard(marker)


def sanitize_text(text: Any, max_length: int | None = None) -> str:
    """落单代理对 → U+FFFD，C0 控制字符（保留 \\n\\t\\r）→ 去掉，可选按长度截断。"""
    if not isinstance(text, str):
        return ""
    cleaned = _CONTROL.sub("", _LONE_LOW.sub("\uFFFD", _LONE_HIGH.sub("\uFFFD", text)))
    if isinstance(max_length, (int, float)) and max_length > 0 and js_len(cleaned) > max_length:
        cleaned = truncate_safe(cleaned, int(max_length))
    return cleaned


def truncate_safe(text: str, max_length: int) -> str:
    """按长度截断且不劈开代理对（上游踩过的真实事故：截出半个 emoji）。"""
    if max_length <= 0:
        return ""
    if js_len(text) <= max_length:
        return text
    end = max_length
    code = js_char_code(text, end - 1)
    if code is not None and 0xD800 <= code <= 0xDBFF:
        end -= 1
    return js_slice(text, 0, end)
