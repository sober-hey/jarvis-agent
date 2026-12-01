r"""脱敏的单一来源（金字塔分层 dedup #12：能归 Hermes 的规则归 Hermes，JARVIS 只留“哪些值算秘密”）。

:func:`scrub` 的顺序**固定**，不可换（每一步都有红队实证）。实际执行顺序就是下面这个顺序：

1. **第一阶段：本模块形态表**——URL userinfo、Cookie/Set-Cookie/X-Api-Key 头、秘密键按行扫描
   （块标量正文、普通多行标量续行、键下嵌套映射、注释不终止字段）、引号跨行与反斜杠续行、
   `\uXXXX` 转义的秘密键名、未加引号的 flow 键、行内 `key=value`、
   **结构化容器值（`{...}` / `[...]`，按括号栈整块打掉）**、以及 PEM/AKIA/各厂商前缀/Bearer/Basic/
   Digest/JWT/已打码残留。必须先于引擎：引擎对长令牌只保留首尾几位（``AKIAAB...MNOP``）。
2. **引擎** ``agent/redact.py`` 的 ``redact_sensitive_text(force=True)``：导入失败→退回本模块最小表；
   **装上了但运行抛错→整段 fail closed**（返回 ``[REDACTION UNAVAILABLE]``）。
3. **结构化字段的字符串/标量值**（双引号、单引号、数字/布尔/null）：引擎只留首尾几位，
   交付物必须整体打掉。
4. **ENV / YAML 赋值整行盖** ``[REDACTED]``（CRLF 保留原行尾；单引号按 shell 字面语义、Python repr 支持 \\' 转义）。
5. **引擎自己的遮盖记号归一**：``Authorization: *** ***``、``://***@`` 一律改成 ``[REDACTED]``。
6. **值层最后**（``subprocess_env.known_credential_values()`` + 调用方 ``extra_values``，长值先替、
   默认短于 8 字符跳过，调用方可用 ``min_value_len`` 放宽）。放最后的原因：值可能只是更长令牌的
   中间片段，先替会把令牌截断，形态正则随后匹配不到整块。

任何一步抛错都不原样返回：``scrub`` 兜底成 ``[REDACTION UNAVAILABLE]``；值层拿不到时抛
``RedactionUnavailable`` 由 ``scrub`` 转成同一记号（fail closed）。

用法：
    from redact_util import scrub, scrub_value
    log_line = scrub(text)
    payload = scrub_value({"k": text}, extra_values=[secret])
"""

from __future__ import annotations

import functools
import json
import os
import re
import sys
from collections.abc import Iterable, Mapping
from typing import Any

REDACTED = "[REDACTED]"
#: 引擎脱敏器都拿不到时的最后一道：宁可把整段换成它，也不漏原文。
REDACTION_UNAVAILABLE = "[REDACTION UNAVAILABLE]"

#: 最小规则表（与 redteam_gate.SECRET_PATTERNS 同口径；引擎可用时根本不会用到）。
FALLBACK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----'),
    re.compile(r'\bAKIA[0-9A-Z]{16}\b'),
    # 各厂商前缀形态：令牌字符集含连字符，尾部一律用负向断言，避免“以连字符结尾时回退留尾段”
    re.compile(r'\bsk-[A-Za-z0-9_\-]{20,}(?![A-Za-z0-9_\-])'),
    re.compile(r'\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})(?![A-Za-z0-9_])'),
    re.compile(r'\bxox[baprs]-[A-Za-z0-9\-]{10,}(?![A-Za-z0-9\-])'),
    re.compile(r'\b(?:AIza[0-9A-Za-z_\-]{30,}|ya29\.[0-9A-Za-z_\-]{20,})(?![A-Za-z0-9_\-])'),
    # Authorization 的 Digest 参数串：整行值打掉（Digest 不是 base64）
    re.compile(r'(?i)\b((?:proxy-)?authorization\s*:\s*digest)\s+[^\r\n]+'),
    # Digest 参数单独兜底（引号内的反斜杠转义也要能吃下）
    re.compile(r'(?i)\b(response|nonce|cnonce|opaque|username|realm|password)\s*=\s*"((?:[^"\\]|\\.)*)"'),
    # Basic 认证头：合法凭据可以很短，门槛取 8
    re.compile(r'(?i)\bbasic\s+[A-Za-z0-9+/=]{4,}'),
    # Bearer 令牌是 base64 家族（+/=~ 合法）
    re.compile(r'(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]{4,}'),
    # JWT：三段 base64url；尾部同样负向断言
    re.compile(r'\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+(?![A-Za-z0-9_\-])'),
    # 长的十六进制串（无厂商前缀的裸 key 常见形态；审计 b1 finding 6）
    re.compile(r"\b[0-9a-fA-F]{32,}\b"),
    # 已被人手打过码的残留（sk-pro...2345 / ghp_AB...6789）
    re.compile(r'(?i)\b(?:sk|gh[pousr]|github_pat|xox[baprs])[a-z0-9_\-]*\.{3}[a-z0-9]{2,}\b'),
)

#: URL userinfo（``scheme://user:pass@host``）：只替 userinfo，保留 scheme 与 host。
URL_USERINFO_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)([^/\s@]+)@")

#: 引擎在 URL userinfo 处写下的遮盖记号 ``://***@``
URL_MASK_RESIDUE_RE = re.compile(r"://\*{3,}@")

#: YAML 里秘密键的三种合法写法（普通键、序列项 "- key:"、带引号键 "key":）共用的片段
_SECRET_KEY_WORD = (r"(?:api[ _\-]?key|token|secret|password|passwd|credential)")
KEY = (r"[ \t]*(?:-[ \t]+)?(?:\"|')?(?:[A-Za-z0-9_.\-]*[._\-])?" + _SECRET_KEY_WORD +
       r"[A-Za-z0-9_.\-]*(?:\"|')?[ \t]*:")

#: 秘密键的行首（值是什么都行：普通标量、多行续行、块标量、嵌套映射都由按行扫描接管）
SEED_KEY_RE = re.compile(r"(?im)^(" + KEY + r")")

#: YAML/配置风格的未加引号赋值：``password: hunter2``（整行值打掉）
YAML_ASSIGN_RE = re.compile(
    r"(?im)^(" + KEY + r"[ \t]*)"
    r"(\"(?:[^\"\\]|\\.)*\"|'[^']*'|[^#\r\n]+?)[ \t\r]*(?:#.*)?$")

#: 结构化（JSON/ENV 风格）里的秘密字段：引擎那层只保留首尾几位便于排障，但 JARVIS 的
#: 任务结果/账本/回执是**对外交付物**，必须整体打掉（这是保留在本模块的唯一一条自有规则）。
#: 秘密键名：显式常见名 + “片段前缀 + 秘密词”（db_password / client_secret / aws_access_token 等）
_SECRET_KEY_WORDS = r"(?:api[ _\-]?key|apikey|token|secret|password|passwd|credential)s?"
_STORED_KEY_FRAG = r"(?:[A-Za-z0-9_.\-]*[._\-])?" + _SECRET_KEY_WORDS
_SECRET_JSON_KEYS = (r"(?:[A-Za-z0-9_.\-]*[._\-])?"
                     r"(?:api[ _\-]?key|apikey|token|secret|password|passwd|credential)s?")
#: 双引号值：允许 \" 转义，不能按“不含引号”截断（否则 alpha\"beta 之类只遮一半）
STRUCTURED_KEY_DQ_RE = re.compile(
    r'(?i)("(?:' + _SECRET_JSON_KEYS + r')"\s*:\s*")((?:[^"\\]|\\.)*)(")')
#: 单引号值（Python repr / 非严格 JSON）：值里可以合法出现双引号
STRUCTURED_KEY_SQ_RE = re.compile(
    r"(?i)('(?:" + _SECRET_JSON_KEYS + r")'\s*:\s*')((?:[^'\\]|\\.)*)(')")
#: 结构化字段的非字符串标量值（数字/布尔/null）：带引号的规则匹配不到，单独兜一层
STRUCTURED_KEY_SCALAR_RE = re.compile(
    r"(?i)([\"'](?:" + _SECRET_JSON_KEYS + r")[\"']\s*:\s*)"
    r"(-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?|true|false|null|~|[^\s\"'\[{,}][^,}\]\r\n]*?)(?=[,}\]\r\n]|$)")
#: 文本里结构化字段的值是对象/数组时用“括号配对扫描”整块打掉（支持任意层嵌套、字符串里的括号）
STRUCTURED_KEY_HEAD_RE = re.compile(
    r"(?i)(?:[\"'](?:" + _SECRET_JSON_KEYS + r")[\"']"       # 带引号键
    r"|(?:[A-Za-z0-9_.\-]*[._\-])?(?:api[ _\-]?key|apikey|token|secret|password|passwd|credential)s?"
    r"(?=[ \t]*:[ \t]*[\[{]))\s*:\s*")                     # 未加引号的 flow 键


#: JSON 键里可能用 \uXXXX 转义写秘密键名（"pass\u0077ord" 解码就是 password）
_ESCAPED_KEY_RE = re.compile(r'"((?:[^"\\]|\\.)+)"(?=\s*:)')


def _normalize_escaped_secret_keys(text: str) -> str:
    """把用 \\uXXXX/\\\\ 转义写的**秘密键名**规整成解码后的写法，后续结构化规则即可照常接管。

    只改“解码后确实是秘密键”的那些键，非秘密键一律原样保留。
    """
    if "\\u" not in text and "\\\\" not in text:
        return text
    out = []
    pos = 0
    for m in _ESCAPED_KEY_RE.finditer(text):
        raw = m.group(1)
        if "\\u" not in raw and "\\\\" not in raw:
            continue
        try:
            decoded = json.loads('"' + raw + '"')
        except Exception:  # noqa: BLE001 - 不是合法 JSON 字符串就跳过
            continue
        if not _is_secret_key(decoded):
            continue
        out.append(text[pos:m.start()])
        out.append(json.dumps(decoded, ensure_ascii=False))
        pos = m.end()
    if not out:
        return text
    out.append(text[pos:])
    return "".join(out)


def _mask_structured_containers(text: str) -> str:
    """秘密键的值是 ``{...}`` / ``[...]`` 时，按**括号栈**配对（跳过字符串内括号）整块换成 [REDACTED]。

    只记最外层括号类型是不够的：``{"password":[{"x":1],"tail":"..."}`` 这种混合类型、内层未闭合的畸形输入
    会让扫描提前收尾并留下尾段（红队 redact r21 high）。这里用栈逐层核对类型，一旦不配对/不闭合就整段打掉。
    """
    out = []
    pos = 0
    while True:
        m = STRUCTURED_KEY_HEAD_RE.search(text, pos)
        if not m:
            out.append(text[pos:])
            return "".join(out)
        start = m.end()
        stack = []
        i = start
        quote = ""
        escaped = False
        end = -1
        pairs = {"}": "{", "]": "["}
        while i < len(text):
            ch = text[i]
            if quote:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == quote:
                    quote = ""
            elif ch in "\"'":
                quote = ch
            elif ch in "{[":
                stack.append(ch)
            elif ch in "}]":
                if not stack or stack[-1] != pairs[ch]:
                    # 类型不匹配：保守起见当作“不配对”，后面整段打掉
                    stack = []
                    end = -1
                    break
                stack.pop()
                if not stack:
                    end = i + 1
                    break
            i += 1
        out.append(text[pos:start])
        if end > 0:
            out.append(REDACTED)
            pos = end
        else:
            out.append(REDACTED)
            return "".join(out)


#: 引擎自己的遮盖记号（``Authorization: ***``、``Bearer ***``）在交付物里同样算“半打码”证据，
#: 统一归一成 ``[REDACTED]``（skill: credential-redaction-pipeline 明确禁止出现 ``Bearer ***``）。
ENGINE_MASK_RESIDUE_RE = re.compile(
    r"(?i)(\b(?:bearer|authorization|proxy\-authorization|api_key|api\-key|apikey|access_token|refresh_token|id_token|token|client_secret|secret|password|passwd)\b\s*[:=]?\s*)\*{3,}")
ENV_ASSIGN_RE = re.compile(
    r"(?im)^([ \t]*(?:export[ \t]+)?[A-Za-z0-9_.\-]*(?:api[ _\-]?key|apikey|token|secret|password|passwd|"
    r"credential)[A-Za-z0-9_.\-]*[ \t]*=[ \t]*)"
    r"(\"(?:[^\"\\]|\\.)*\"|'[^']*'|[^\s#]+)[ \t\r]*(?:#.*)?$")

#: 行内赋值（不一定在行首，例如 path 里带 "password=..."）：key=value / key: value 一律遮值
#: 行内赋值（不一定在行首，例如 path 里带 password=...）：key=value / key: value 一律遮值。
#: 值按“引号片段 / 裸片段（含反斜杠转义空格）任意拼接”整体吞掉（红队 r28–r30 high）。
_DQ, _SQ = '"', "'"
#: 行内赋值（不一定在行首，例如 path 里带 password=...）：key=value / key: value 一律遮值。
#: 值 = 引号片段 / 反斜杠转义 / 裸片段 的任意拼接（shell 会把它们粘成一个值，红队 r28–r30 high）。
_DQ, _SQ = '"', "'"
_INLINE_ASSIGN_RE = re.compile(
    r'(?i)((?:[A-Za-z0-9_.\-]*[._\-])?(?:api[ _\-]?key|apikey|token|secret|password|passwd|credential)s?'
    r'[ \t]*[=:][ \t]*)'
    r'((?:' + _DQ + r'(?:[^' + _DQ + r'\\]|\\.)*' + _DQ +
    r'|' + _SQ + r'(?:[^' + _SQ + r'\\]|\\.)*' + _SQ +
    r'|\\.|[^\s,;&)\]}])+)')

#: YAML flow mapping 的未加引号秘密键（`{password: violet meadow}`）：键前面是 `{` 或 `,`
FLOW_KEY_RE = re.compile(
    r"(?i)([{\[,]\s*(?:[A-Za-z0-9_.\-]*[._\-])?"
    r"(?:api[ _\-]?key|apikey|token|secret|password|passwd|credential)s?[ \t]*:[ \t]*)"
    r"([^,{}\[\]}\r\n]+?)(?=[,{}\[\]}\r\n]|$)")

#: 常见“整行值即秘密”的头：Cookie / Set-Cookie / X-Api-Key 等
HEADER_SECRET_RE = re.compile(
    r"(?im)^([ \t]*(?:set-)?cookie[ \t]*:|[ \t]*x-(?:api|auth|access)[-\w]*[ \t]*:)[ \t]*.+$")

#: 秘密键名判定（结构化对象里按“键名”整段遮盖值，值本身不需要长得像令牌）
#: 只认“整键就是秘密名”（可带前缀/后缀片段，如 client_secret、db_password、refresh_token），
#: 不能因为键里**恰好含** secret 字样就把整条数据当秘密（例如 anotherSecretValue98765 这种键名）
_SECRET_KEY_NAME_RE = re.compile(
    r"(?i)(?:^|[_.\-])(?:api[ _\-]?key|apikey|token|secret|password|passwd|credential)s?"
    r"(?:[_.\-]|$)")
#: 驼峰写法（``accessToken`` / ``clientSecret`` / ``apiKeyV2``）：拆词后再判断，
#: 否则只有“以秘密词结尾”的名字才被识别（审计 b1 finding 5）。
_CAMEL_WORD_RE = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")
_SECRET_WORDS = frozenset(
    {"apikey", "token", "secret", "password", "passwd", "credential", "credentials"}
)


def _is_secret_key(name: object) -> bool:
    if not isinstance(name, str) or not name:
        return False
    # 名字里带长数字串的，更像是"把凭据当成键"而不是字段名（``anotherSecretValue98765``）：
    # 这类仍走原来的"按键文本脱敏"，不整段替换，避免改坏结构化值。
    # 必须先判，否则分隔符规则会先 return True 把它吞掉（红队 r1 high）。
    if re.search(r"\d{4,}", name):
        return False
    if _SECRET_KEY_NAME_RE.search(name):
        return True
    # clientSecret2 / token2：末尾 1~3 位序号先剥掉再拆词，否则 Secret2 不在词表里（复审 finding 4）
    words = [word.lower() for word in _CAMEL_WORD_RE.findall(re.sub(r"\d{1,3}$", "", name))]
    return any(word in _SECRET_WORDS for word in words) or any(
        "apikey" == "".join(words[index:index + 2]) for index in range(len(words) - 1)
    )


#: 值层最短长度：太短的值整段替换会在普通正文里误伤（例如把“key”这个词全替掉）。
MIN_VALUE_LEN = 8
#: 已登记凭据的最小替换长度：比 MIN_VALUE_LEN 低得多——它们是**明确知道**的秘密，
#: 短口令漏出去同样是事故；3 只是防单/双字符把正文打烂。
REGISTERED_MIN_LEN = 3

#: YAML 块标量键行：``password: |`` / ``token: >-``（正文在后续缩进行里，单行正则够不到）
YAML_BLOCK_KEY_RE = re.compile(
    r"(?im)^(" + KEY + r")[ \t]*[|>][-+0-9]*[ \t\r]*(?:#.*)?$")


def _keep_cr(value: str):
    """替换 helper：整行类规则的匹配会把行尾 ``\r`` 一起吃掉，替换时补回去（CRLF 文本不被改写）。"""
    def _sub(m: re.Match[str]) -> str:
        return m.group(1) + value + ("\r" if m.group(0).endswith("\r") else "")
    return _sub


#: 续行检测的宽松行首：只要这一行是“秘密名 + =/: ”，值怎么坏都算（引号未闭合、值里有空格都不影响）
_CONT_HEAD_RE = re.compile(
    r"(?im)^[ \t]*(?:export[ \t]+)?[\"']?[A-Za-z0-9_.\-]*"
    r"(?:api[ _\-]?key|apikey|token|secret|password|passwd|credential)"
    r"[A-Za-z0-9_.\-]*[\"']?[ \t]*[=:]")


def _quote_open(line: str) -> bool:
    """这一行结束时是否还有未闭合的引号（单/双都算，忽略 \\" 转义）。

    shell 里 `API_KEY='head` ↵ `tail'` 与双引号版本一样合法，所以两种引号都要判（红队 r35 high）。
    """
    return _open_quote_char(line) != ""


def _open_quote_char(line: str) -> str:
    """这一行结束时仍未闭合的引号字符（单/双）；都没开返回空串。

    必须按状态机跟踪：先打开的引号才作数，值内部出现的另一种引号是普通字符（红队 r37 high）。
    """
    state = ""
    escaped = False
    for ch in line:
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if state:
            if ch == state:
                state = ""
        elif ch in ("'", '"'):
            state = ch
    return state


def _strip_yaml_comment(line: str) -> str:
    """去掉行尾 YAML 注释（引号里的 # 不算注释），用于括号配对。"""
    quote = ""
    escaped = False
    for idx, ch in enumerate(line):
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
            continue
        if ch in "\"'":
            quote = ch
        elif ch == "#":
            return line[:idx]
    return line


def _unclosed_depth(line: str) -> int:
    """这一行结束时还有几层 ``{``/``[`` 没闭合（忽略引号里的括号）。"""
    depth = 0
    quote = ""
    escaped = False
    for ch in line:
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
            continue
        if ch in "\"'":
            quote = ch
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
    return depth


def _mask_flow_multiline(text: str) -> str:
    """flow mapping 里跨行的普通标量（``{password: violet`` ↵ ``  meadow}``）后续行也属该值。

    FLOW_KEY_RE 是单行正则，值在换行处就结束；后面那几行不再带秘密键，其它规则认不出来，
    所以这里补一趟按行扫描：键所在行没有闭合 ``}`` 时，把后续行遮到出现 ``}`` 为止。
    """
    if "{" not in text or FLOW_KEY_RE.search(text) is None:
        return text
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        code_only = _strip_yaml_comment(line)
        if FLOW_KEY_RE.search(code_only) and _unclosed_depth(code_only) > 0:
            depth = _unclosed_depth(code_only)
            j = i + 1
            while j < len(lines):
                cur = lines[j]
                cr = "\r" if cur.endswith("\r") else ""
                # 累计深度：注释行里的括号不算结构（YAML 注释不参与配对，红队 r34 high）
                depth += _unclosed_depth(_strip_yaml_comment(cur))
                lines[j] = REDACTED + cr
                if depth <= 0:
                    break
                j += 1
            i = j
        i += 1
    return "\n".join(lines)


def _mask_backslash_continuations(text: str) -> str:
    """shell/YAML 的 ``\\`` 续行：秘密键或赋值行以反斜杠结尾时，后续行仍是同一个值，必须一起打掉。

    单行规则只盖到换行处，``API_KEY=alpha\\`` 换行后的 ``secret_tail`` 会漏（红队 redact r21 high）。
    """
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.rstrip("\r")
        head_matched = bool(_CONT_HEAD_RE.match(line))
        # 两种合法续行：①以反斜杠结尾；②双引号未闭合（shell 允许引号内直接换行，红队 r25 high）
        open_quote = _open_quote_char(stripped) if head_matched else ""
        unterminated_quote = bool(open_quote)
        if head_matched and (stripped.endswith("\\") or unterminated_quote):
            # 首行本身的“值”也要遮：引号未闭合、值含空格时 ENV_ASSIGN_RE 匹配不上（红队 r23 high）
            head = stripped
            cut = head.find("=")
            if cut < 0:
                cut = head.find(":")
            if cut >= 0:
                cr_head = "\r" if line.endswith("\r") else ""
                lines[i] = head[: cut + 1] + " " + REDACTED + cr_head
            j = i + 1
            while j < len(lines):
                cur = lines[j]
                cr = "\r" if cur.endswith("\r") else ""
                lines[j] = REDACTED + cr
                body_cur = cur.rstrip("\r")
                if unterminated_quote:
                    # 只在“同一种引号”闭合时才停；值内部出现另一种引号不算结束（红队 r36 high）
                    if _open_quote_char(body_cur) == open_quote:
                        if body_cur.rstrip().endswith("\\"):
                            j += 1
                            continue
                        break
                    j += 1
                    continue
                if body_cur.rstrip().endswith("\\"):
                    j += 1
                    continue
                break
            i = j
            continue
        i += 1
    return "\n".join(lines)


def _mask_yaml_secret_blocks(text: str) -> str:
    """把秘密键的值整段打掉，含多行写法。

    覆盖三种合法 YAML：
    * 块标量 ``password: |`` / ``token: >-``（正文在后续缩进行）；
    * 普通多行标量 ``password: first`` + 缩进的续行 ``  second``；
    * 键下面直接是嵌套映射/序列（``password:\n  nested: 1``）。
    做法：按行扫，命中秘密键后把键行值换成 ``[REDACTED]``，并把**缩进比键行更深**的后续行整段替掉，
    缩进回到键行或更浅即视为该键结束。单行正则原理上覆盖不到这些正文，所以这里必须按行扫。
    """
    lines = text.split("\n")
    cr = "\r"  # CRLF 文本：保留原行尾，别把整段换行风格改掉
    i = 0
    while i < len(lines):
        m = SEED_KEY_RE.match(lines[i]) or YAML_BLOCK_KEY_RE.match(lines[i])
        if not m:
            i += 1
            continue
        key_indent = len(lines[i]) - len(lines[i].lstrip(" \t"))
        lines[i] = m.group(1) + " " + REDACTED + (cr if lines[i].endswith(cr) else "")
        j = i + 1
        while j < len(lines):
            line = lines[j]
            if not line.strip() or line.lstrip().startswith("#"):
                # 空行/注释行不终止字段（YAML 注释不是结构），照遮
                lines[j] = REDACTED + (cr if line.endswith(cr) else "")
                j += 1
                continue
            indent = len(line) - len(line.lstrip(" \t"))
            # 同缩进但以 "- " 开头的序列项仍是该键的值（YAML 允许序列与 key 同缩进，红队 r17 high）
            if indent <= key_indent and not (indent == key_indent and line.lstrip().startswith("- ")):
                break
            lines[j] = REDACTED + (cr if line.endswith(cr) else "")
            j += 1
        i = j
    return "\n".join(lines)


@functools.lru_cache(maxsize=1)
def _engine_redactor():
    """引擎 ``agent.redact.redact_sensitive_text``（force=True 的那一层）。拿不到就 None。"""
    here = os.path.dirname(os.path.abspath(__file__))
    roots = [os.environ.get("JARVIS_ENGINE_ROOT", ""),
             os.path.join(os.path.dirname(here), "components", "agent_engine", "upstream")]
    for root in roots:
        if not root or not os.path.isdir(os.path.join(root, "agent")):
            continue
        if root not in sys.path:
            sys.path.insert(0, root)
        try:
            from agent.redact import redact_sensitive_text  # noqa: PLC0415
        except (ImportError, ModuleNotFoundError):
            continue  # 真的没装：退回本模块最小表
        except Exception as exc:  # noqa: BLE001 - 装上但加载出错：未知状态，fail closed
            raise RedactionUnavailable(f"engine load failed: {type(exc).__name__}") from exc
        return redact_sensitive_text
    return None


def _match_engine_path(text: str) -> str:
    """形态层：本模块规则表 + 引擎规则表，顺序固定（见模块文档）。"""
    out = text
    # URL userinfo 单独处理：保留 scheme 与 @host，只把用户名/口令整段打掉
    out = URL_USERINFO_RE.sub(lambda m: m.group(1) + REDACTED + "@", out)
    # 秘密键（含多行/块标量）必须在引擎之前按行扫：引擎会把键行改写成 ``password: ***``，
    # 键行的 ``|`` 与续行结构就没了，之后再扫会漏正文（红队 r11/r15 实证）。

    # 续行必须先判：秘密键扫描会把首行整体换成 [REDACTED]，行尾反斜杠随之消失，
    # 之后再也认不出“下一行属于这个值”（红队 redact r22 high）。
    out = _mask_backslash_continuations(out)
    # 头字段（Cookie / Set-Cookie / X-Api-Key）整行打掉：必须在**续行识别之后**，否则首行末尾的反斜杠
    # 会被提前抹掉、续行判据丢失（红队 r34 high）；仍在第一阶段、引擎之前，保障“先整体遮盖”。
    out = HEADER_SECRET_RE.sub(_keep_cr(" " + REDACTED), out)
    out = _normalize_escaped_secret_keys(out)
    # 容器值（`{password: [...]}` / `{"token": {...}}`）先交给括号栈扫描，任意层嵌套整块打掉
    out = _mask_structured_containers(out)
    # flow mapping 未加引号键的**标量**值（值可含空格，行内规则会在空格处切断）
    # 多行扫描要在单行替换之前（替换后值变成 [REDACTED]，单行正则的防重遮断言就把它挡住了）
    out = _mask_flow_multiline(out)
    out = FLOW_KEY_RE.sub(_keep_cr(REDACTED), out)
    # 行内赋值必须在形态表之前：否则 Digest 参数规则会把 `PASSWORD="a""b"` 只吃掉第一段（红队 r28 high）
    out = _INLINE_ASSIGN_RE.sub(_keep_cr(REDACTED), out)
    out = _mask_yaml_secret_blocks(out)
    for pattern in FALLBACK_PATTERNS:
        out = pattern.sub(REDACTED, out)
    redactor = _engine_redactor()
    if redactor is not None:
        try:
            out = redactor(out, force=True)
        except Exception as exc:  # noqa: BLE001
            # 引擎“装上了却跑错”属未知状态：宁可整段不出，也不能假设本模块表已覆盖（红队 redact r9 high）
            raise RedactionUnavailable(f"engine redactor failed: {type(exc).__name__}") from exc
    # 引擎对结构化字段用 ``***``、对其它长值用首尾保留；JARVIS 的交付物整体打掉。
    out = STRUCTURED_KEY_DQ_RE.sub(r"\1" + REDACTED + r"\3", out)
    out = STRUCTURED_KEY_SQ_RE.sub(r"\1" + REDACTED + r"\3", out)
    out = STRUCTURED_KEY_SCALAR_RE.sub(r"\1" + REDACTED, out)
    out = _mask_structured_containers(out)
    out = ENV_ASSIGN_RE.sub(_keep_cr(REDACTED), out)
    out = YAML_ASSIGN_RE.sub(_keep_cr(REDACTED), out)
    out = ENGINE_MASK_RESIDUE_RE.sub(r"\1" + REDACTED, out)
    out = URL_MASK_RESIDUE_RE.sub(r"://" + REDACTED + "@", out)
    return out


class RedactionUnavailable(RuntimeError):
    """值层（已知凭据值）拿不到：调用方必须按 fail closed 处理，不能当作“没有秘密”。"""


def mask_payee_name(name: str) -> str:
    """收款方名称的**显示形态**（脱敏单一来源）。

    规则与花钱账本对外展示的既有约定逐字一致，**星号个数等于被隐藏的字符个数**：

    * 0-1 个字 → ``*``；
    * 2-3 个字 → 保留首字，其余每个字符各一个 ``*``（``王`` → ``*``；``小王`` → ``小*``；``王小明`` → ``王**``）；
    * 4 个字及以上 → 保留前两个字与末字，中间每个字符各一个 ``*``（``小王便利店`` → ``小王**店``）。

    金额、账号提示等其余字段一律不在这里处理。

    为什么放在这里：审批视图、花钱账本的事件明细、指令文本都要「只显示脱敏名」，
    三处各写一份迟早会出现一处漏改（漏改那处就把全名露出去）。
    """

    text = name if isinstance(name, str) else str(name or "")
    if len(text) <= 1:
        return "*"
    if len(text) <= 3:
        return text[0] + "*" * (len(text) - 1)
    return text[:2] + "*" * (len(text) - 3) + text[-1]


def known_values(source: Mapping[str, str] | None = None) -> list[str]:
    """值层用的秘密值清单。

    拿不到就**抛 RedactionUnavailable**（红队 redact r2/r31：静默返回空表、或把 TypeError 当签名不兼容
    去“重试”，都会让“不符合形态规则的已登记秘密”原样漏出；TypeError 也可能是读凭据时内部抛的）。
    """
    try:
        from subprocess_env import known_credential_values  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001
        raise RedactionUnavailable(f"subprocess_env unavailable: {type(exc).__name__}") from None
    try:
        return list(known_credential_values() if source is None else known_credential_values(source))
    except Exception as exc:  # noqa: BLE001 - 任何异常都视为“值层不可用”
        raise RedactionUnavailable(f"known_credential_values failed: {type(exc).__name__}") from None


def _value_pass(text: str, extra: Iterable[str], min_len: int = MIN_VALUE_LEN) -> str:
    """值层：已登记凭据值 + 调用方 extra_values，长值先替。

    ``min_len`` 允许调用方放宽（例如 relay 的 secret 可能只有 6 个字符），但**这一步永远在最后**：
    在进 scrub 之前自己先做文本替换会把 ``password``/``Bearer`` 这类词打掉，后续形态规则认不出键名和
    认证前缀，反而制造漏脱敏路径（红队 redact r20 high）。
    """
    # 短值不做字面替换：3~7 个字符的已登记值在正文里出现得太随机，替换会把正常输出打烂
    # （既有测试 test_value_layer_skips_short_values 钉住这条）。审计 b1 finding 23 因此
    # 记为**接受的风险**：短口令靠形态规则与"键名=秘密"整段打掉兜底，而不是字面替换。
    registered = [s for s in known_values() if isinstance(s, str) and len(s) >= min_len]
    supplied = [s for s in extra if isinstance(s, str) and len(s) >= min_len]
    secrets = set(registered) | set(supplied)
    for secret in sorted(secrets, key=len, reverse=True):
        if secret in text:
            text = text.replace(secret, REDACTED)
    return text


def _fragment_pass(text: str, extra: Iterable[str], min_len: int = MIN_VALUE_LEN) -> str:
    """已登记凭据的“碎片”也要清掉。

    形态规则可能先把凭据里的一部分（例如其中的 Bearer 令牌）打掉，导致整值在中间结果里不再存在，
    末尾的值层就命中不了、前后片段留了下来。这里按 8 字符窗口再扫一遍（红队 r36 high）。
    """
    try:
        secrets = {s for s in list(known_values()) + list(extra) if isinstance(s, str) and len(s) >= min_len}
    except RedactionUnavailable:
        raise
    for secret in sorted(secrets, key=len, reverse=True):
        step = 8
        for start in range(0, max(1, len(secret) - step + 1)):
            frag = secret[start:start + step]
            if len(frag) >= step and frag in text:
                text = text.replace(frag, REDACTED)
    return text


_ESCAPE_RUN_RE = re.compile(r"(?:\\u[0-9a-fA-F]{4}){4,}")


def _escaped_secret_present(text: str) -> bool:
    """解码成串 ``\\uXXXX`` 后是否出现秘密形态（审计 b1 finding 13 的 fail-closed 兜底）。

    JSON/unicode 转义过的凭据在原文里没有连续的可识别形态，正则是扫不到的；
    这里宁可整段打掉，也不假设"形态表已覆盖"。
    """

    if "\\u" not in text:
        return False
    for match in _ESCAPE_RUN_RE.finditer(text):
        try:
            decoded = match.group(0).encode("ascii").decode("unicode_escape")
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(decoded, str) or not decoded:
            continue
        if any(pattern.search(decoded) for pattern in FALLBACK_PATTERNS):
            return True
        if _is_secret_key(decoded):
            return True
    return False


def scrub(text: Any, *, extra_values: Iterable[str] = (), min_value_len: int = MIN_VALUE_LEN) -> str:
    """日志/回执/工具输出一律走这里。

    顺序：本模块形态表整体打掉 → 引擎规则表 → 结构化/ENV/YAML 整体盖 → 引擎记号归一 → **最后**做值层。
    任何异常都不原样返回（兜底 ``[REDACTION UNAVAILABLE]``）。
    """
    try:
        if text is None:
            return ""
        if isinstance(text, str) and _escaped_secret_present(text):
            return REDACTED
        # str() 本身也可能抛（恶意/异常的 __str__），必须在保护块里
        raw = text if isinstance(text, str) else str(text)
        if not raw:
            return ""
        # 生成器只吐一次：入口就物化，后面值层和碎片层都要用（红队 r37 high）
        if type(extra_values) not in (list, tuple, set, frozenset):
            extra_values = tuple(extra_values)
        # 顺序固定：形态整体打掉 → 引擎 → 结构化字段 → *** 归一 → **最后**才做值层。
        # 值层必须最后：若某个已登记值只是更长令牌的中间子串，先替它会把令牌截断，
        # 形态正则随后就匹配不到整块，前缀尾部会残留（红队 redact r3 high 实证）。
        scrubbed = _match_engine_path(raw)
        scrubbed = _value_pass(scrubbed, extra_values, min_value_len)
        return _fragment_pass(scrubbed, extra_values, min_value_len)
    except Exception:  # noqa: BLE001 - 任何异常都不许把原文放出去
        return REDACTION_UNAVAILABLE


def scrub_value(value: Any, *, extra_values: Iterable[str] = (), depth: int = 0) -> Any:
    """递归脱敏 dict/list/str（键也打码：秘密可能落在键里）。其它类型原样返回。

    ``extra_values`` 在入口处**物化一次**：传生成器时递归里反复 list() 会把迭代器耗尽。
    整个函数体在异常保护内：物化时迭代器抛错也按 fail closed 返回 ``[REDACTION UNAVAILABLE]``。
    """
    try:
        if type(extra_values) not in (list, tuple, set, frozenset):
            # list/tuple 子类的 __iter__ 可能返回同一个一次性迭代器：不能只信 isinstance（红队 r35 high）
            extra_values = tuple(extra_values)
        return _scrub_value(value, extra_values=extra_values, depth=depth)
    except Exception:  # noqa: BLE001 - 任何异常都不许把原文放出去
        return REDACTION_UNAVAILABLE


def _scrub_value(value: Any, *, extra_values: Iterable[str], depth: int) -> Any:
    if depth > 20:
        return REDACTED
    if isinstance(value, (bytes, bytearray)):
        # bytes 不脱敏就等于把原文带走（repr/str 序列化即可见），按文本脱敏后再编码回去
        cleaned = scrub(bytes(value).decode("utf-8", "replace"), extra_values=extra_values)
        return bytes(cleaned.encode("utf-8"))  # 用基类重建：子类的 __init__/__str__ 可能把秘密塞回来
    if isinstance(value, str):
        return scrub(value, extra_values=extra_values)
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if isinstance(k, str):
                safe_key = scrub(k, extra_values=extra_values)
            elif isinstance(k, (bytes, bytearray)):
                cleaned_key = scrub(bytes(k).decode("utf-8", "replace"), extra_values=extra_values)
                safe_key = bytes(cleaned_key.encode("utf-8"))  # 基类重建：子类可能在 __new__ 塞回秘密
            elif isinstance(k, (tuple, frozenset)):
                # 元组/冻结集合也是合法字典键，键里同样可能藏着口令赋值或 Bearer（红队 r23 high）
                safe_key = _scrub_value(k, extra_values=extra_values, depth=depth + 1)
            elif type(k) in (int, float):
                # 数字键也可能是已登记秘密（PIN 等）：过值层，命中就换掉（红队 r29 high）
                as_text = str(k)
                safe_key = REDACTED if _value_pass(as_text, extra_values) != as_text else k
            elif type(k) is bool or k is None:
                safe_key = k
            else:
                # pathlib.Path / 自定义可哈希对象：repr 里可能带秘密，按文本脱敏后换成字符串键（r27 high）
                safe_key = scrub(str(k), extra_values=extra_values)
            # 脱敏后不同键可能都变成 [REDACTED]：加序号避免静默覆盖（审计完整性，红队 r26 high）
            base_key = safe_key
            bump = 1
            while safe_key in out:
                bump += 1
                safe_key = f"{base_key}#{bump}"
            # 键名下就是秘密：整段打掉，不问值长什么样（数字/布尔/嵌套对象一律不给）
            out[safe_key] = REDACTED if _is_secret_key(k) else _scrub_value(
                v, extra_values=extra_values, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        items = [_scrub_value(v, extra_values=extra_values, depth=depth + 1) for v in value]
        # 用基类重建（list/tuple 子类的构造器或 __repr__ 可能重新塞入秘密，红队 r32 high）
        return items if isinstance(value, list) else tuple(items)
    if isinstance(value, (set, frozenset)):
        items = [_scrub_value(v, extra_values=extra_values, depth=depth + 1) for v in value]
        return set(items) if isinstance(value, set) else frozenset(items)
    if type(value) in (int, float, bool):
        # 数字也可能是已登记的秘密（PIN/口令）：先过值层，命中就整段打掉（红队 r28 high）
        if isinstance(value, bool):
            return value
        as_text = str(value)
        if _value_pass(as_text, extra_values) != as_text:
            return REDACTED
        return value
    if value is None:
        return value
    # 其它对象（pathlib.Path / 自定义类等）一律按文本脱敏：日志/JSON default=str 会序列化成字符串，
    # 原样返回等于把里面的秘密带出去（红队 redact r26 high）。
    return scrub(str(value), extra_values=extra_values)

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "redact_util",
        "domain": "tool_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
