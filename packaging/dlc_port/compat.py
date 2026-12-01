"""JS 语义垫片：让 python 对译与上游 TypeScript 在同一批输入上得到同一个字符串/数字。

上游是 JS，它的字符串与数字有几条 python 默认行为对不上的语义，对译时若直接
用 ``len()`` / ``str.strip()`` / ``round()``，会在含 emoji 或 .5 边界上悄悄分叉，
而对拍正是要抓这种分叉。因此这里把差异集中成一层，并在每个函数上写明上游对应物。

逐条理由（都被上游源码实际用到）：

* ``String.prototype.length`` / ``slice`` 数的是 **UTF-16 code unit**，不是 code point。
  上游 ``truncateSafe`` 的整段逻辑都在"别劈开代理对"，用 python 的 code point
  长度去算会让 emoji 的截断位置整体前移一格。
* ``Math.round`` 是"半值朝 +∞"，python ``round`` 是银行家舍入（半值取偶）。
  上游 ``Math.round(dopamine)`` 在 x.5 上必须与 JS 一致。
* ``\b`` 在 JS 里**只认 ASCII 词字符**。上游自指名启用 ``\b gap\b`` 这类边界，
  若用 python 默认的 Unicode ``\b``，中文紧邻的 ``gap`` 会因为中文是词字符而不再命中，
  自指闸门会静默失效。所以凡是上游带 ``\b`` 的正则都用 ``js_re`` 编译（re.ASCII）。
"""

from __future__ import annotations

import math
import re
from typing import Any

__all__ = [
    "clamp_value",
    "js_len",
    "js_slice",
    "js_char_code",
    "js_round",
    "js_number",
    "js_to_fixed",
    "js_number_to_string",
    "js_re",
    "js_string_sort_key",
    "js_truthy",
]


def clamp_value(value: float, minimum: float = 0, maximum: float = 100) -> float:
    """夹区间；非有限数（NaN/Infinity）一律夹到**下界**。

    这条规则来自上游 ``chemistry-core.ts`` 的 ``clamp``：NaN 流到 UI 就回不来了。
    实现放在 compat 而不是 chemistry，是因为 ``gap.normalizeGap`` 也要用它——
    而 JARVIS 的运行路径**不许 import 化学模块**（Sir 定 JARVIS 是管家），
    缺口模块依赖化学模块会让那条封存线名存实亡。
    """
    if isinstance(value, float) and not math.isfinite(value):
        return minimum
    return min(maximum, max(minimum, value))


def js_len(text: str) -> int:
    """``text.length``：UTF-16 code unit 计数。"""
    total = 0
    for char in text:
        total += 2 if ord(char) > 0xFFFF else 1
    return total


def _utf16_units(text: str) -> list[int]:
    units: list[int] = []
    for char in text:
        code = ord(char)
        if code > 0xFFFF:
            code -= 0x10000
            units.append(0xD800 + (code >> 10))
            units.append(0xDC00 + (code & 0x3FF))
        else:
            units.append(code)
    return units


def js_slice(text: str, start: int, end: int | None = None) -> str:
    """``text.slice(start, end)``：按 UTF-16 code unit 切片，可能切出半个代理对（上游行为）。"""
    units = _utf16_units(text)
    stop = len(units) if end is None else end
    piece = units[start:stop]
    out: list[str] = []
    index = 0
    while index < len(piece):
        unit = piece[index]
        if 0xD800 <= unit <= 0xDBFF and index + 1 < len(piece) and 0xDC00 <= piece[index + 1] <= 0xDFFF:
            out.append(chr(0x10000 + ((unit - 0xD800) << 10) + (piece[index + 1] - 0xDC00)))
            index += 2
            continue
        out.append(chr(unit))
        index += 1
    return "".join(out)


def js_char_code(text: str, index: int) -> int | None:
    """``text.charCodeAt(index)``；越界给 None（JS 给 NaN，上游只用它做区间判断）。"""
    units = _utf16_units(text)
    if index < 0 or index >= len(units):
        return None
    return units[index]


def js_round(value: float) -> int:
    """``Math.round``：半值朝 +∞（``Math.round(-0.5) === -0``，这里给 0）。"""
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    return int(math.floor(value + 0.5))


def js_number(value: Any) -> float:
    """``Number(value)``：``''`` 是 0，``None`` 是 0，非数字字符串是 NaN。"""
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0.0
        try:
            return float(text)
        except ValueError:
            return math.nan
    return math.nan


def js_to_fixed(value: float, digits: int) -> str:
    """``Number.prototype.toFixed``。只用于日志文案，取 python 的定点格式化。"""
    if not math.isfinite(value):
        return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
    return f"{value:.{digits}f}"


def js_number_to_string(value: float) -> str:
    """``String(number)``：整数不带小数点，其余给最短往返表示。"""
    if not math.isfinite(value):
        return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
    if value == int(value) and abs(value) < 1e21:
        return str(int(value))
    return repr(float(value))


def js_re(pattern: str, flags: int = 0) -> re.Pattern[str]:
    """编译上游正则：``\\b`` 按 ASCII 词边界算，与 JS 一致。"""
    return re.compile(pattern, flags | re.ASCII)


def js_string_sort_key(text: str) -> tuple[int, ...]:
    """JS ``Array.prototype.sort()`` 的默认字符串序：按 UTF-16 code unit 逐位比。

    python 的 ``sorted()`` 按 code point 比，遇到 emoji 与落单代理对混排会得到另一种顺序
    （U+1F600 > U+DExx），而 JS 里 😀 的首个单元是 0xD83D，排在前面。
    """
    return tuple(_utf16_units(text))


def js_truthy(value: Any) -> bool:
    """``if (value)`` 的真值判定：空串/0/NaN/None/空容器为假。"""
    if value is None or value is False:
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0 and not (isinstance(value, float) and math.isnan(value))
    if isinstance(value, str):
        return value != ""
    if isinstance(value, (list, tuple, dict, set)):
        return len(value) > 0
    return True
