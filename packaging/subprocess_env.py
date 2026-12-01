"""Credential-safe subprocess environments and tool-output redaction.

Tool subprocesses (shell, MCP servers, git) must not inherit the daemon's
``os.environ`` wholesale: a model-issued command could otherwise read
``AMAP_API_KEY`` or any other credential straight out of the environment and
return it in its own output. ``scrubbed_env`` builds a small allowlisted base
environment instead of filtering a deny-list over the full environment, so an
unrecognized future credential name is dropped by default rather than passed
through. ``redact_text``/``redact_value`` then strip any currently-set
credential-looking value (plus anything explicitly registered with
``register_secret``) out of tool output before it is returned to a caller or
persisted.

Design adapted from nanoMuse's ``nanomuse/tools/shell.py`` ``scrubbed_env``
and ``nanomuse/vault/vault.py`` ``CredentialVault.redact`` (GPL-3.0; this
project is GPL-3.0-or-later), changed from a deny-list-over-full-environment
to an allowlisted base plus explicit, individually-scrubbed extras.
"""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path
import re
import threading
from collections.abc import Iterable, Mapping


_logger = logging.getLogger(__name__)


def self_evaluate() -> dict[str, object]:
    """Describe scrubbing/redaction boundaries without reading the real environment."""
    from datetime import UTC, datetime

    return {
        "module": "subprocess_env",
        "domain": "credential-safe subprocess environment construction and tool-output redaction",
        "current_version": "allowlisted base environment with name-pattern credential scrubbing, "
        "an explicit secret registry for file-loaded credentials, an operator-only env "
        "passthrough opt-in, and longest-match-first value redaction",
        "known_limitations": [
            "Credential detection is name-pattern based; a secret stored under an unrecognized "
            "variable name is not scrubbed from the base environment unless something has called "
            "register_secret with its value.",
            "register_secret only covers call sites that were updated to use it (currently "
            "amap.py's key-file reader); other modules that read ~/.jarvis/*.key-style files "
            "directly are not yet wired in -- see improvement_directions.",
            "Value redaction only removes exact substring matches of currently-set credential "
            "values (plus their whitespace-stripped form and any user:pass@ URL password "
            "component), not other derived encodings (base64, URL-percent-escaping) of them.",
            "Extras passed with trust_extra=True (an MCP server's own declared env) are not "
            "re-validated against the credential pattern; the caller vouches for them. "
            "mcp_add_server is itself a model-callable tool, so that declared env is not "
            "necessarily human/operator-authored -- callers using trust_extra=True are expected "
            "to also call register_secret for any credential-looking entries (mcp_bridge does).",
            "Removing HTTP(S)_PROXY/NO_PROXY/SSL_CERT_FILE/REQUESTS_CA_BUNDLE/SSH_AUTH_SOCK/PWD "
            "from the base allowlist is a functional regression for subprocesses that need a "
            "corporate proxy, a custom CA bundle, or an SSH agent to reach the network; "
            "JARVIS_TOOL_ENV_PASSTHROUGH lets an operator explicitly opt specific names back in, "
            "but nothing is passed through by default.",
            "This module only prevents an unintended credential leak through scrubbed_env/"
            "redact_value; it is not a sandbox and cannot stop a malicious or prompt-injected "
            "command. A same-user child process can still read the daemon's *actual* full "
            "environment directly (e.g. `ps eww -p $PPID` or `/proc/$PPID/environ` on Linux), "
            "and its own HOME is still the real user's home directory, so it can read "
            "~/.jarvis/*.key files on disk regardless of what scrubbed_env withheld. Closing "
            "that gap needs OS-level process isolation (containers/sandboxing), not this module "
            "-- tracked as audit finding E1.",
        ],
        "improvement_directions": [
            "Add a content-based secret scanner as defense in depth beyond name-pattern matching.",
            "Track derived encodings of known credential values for redaction.",
            "Call register_secret from every other ~/.jarvis/*.key-style file reader, not just "
            "amap.py's (grep for '.key' read sites across the codebase outside this change's "
            "allowed-file scope).",
            "Provide OS-level process isolation for tool subprocesses so ambient-environment and "
            "HOME-based credential exposure (see known_limitations) is actually closed, not just "
            "reduced.",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
    }


# Base variables a well-behaved subprocess needs for locale, paths and temp
# files. Nothing here is ever a credential. Any inherited variable not
# listed here is dropped by default; callers add back only what a specific
# subprocess needs via ``extra``, or an operator opts a name back in via
# ``JARVIS_TOOL_ENV_PASSTHROUGH`` (see ``scrubbed_env``).
_BASE_ALLOW: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "LANG",
        "LANGUAGE",
        "LC_ALL",
        "LC_CTYPE",
        "LC_COLLATE",
        "LC_MESSAGES",
        "LC_MONETARY",
        "LC_NUMERIC",
        "LC_TIME",
        "LC_PAPER",
        "LC_NAME",
        "LC_ADDRESS",
        "LC_TELEPHONE",
        "LC_MEASUREMENT",
        "LC_IDENTIFICATION",
        "TMPDIR",
        "TEMP",
        "TMP",
        "TERM",
        "TZ",
        "SHELL",
        "USER",
        "LOGNAME",
    }
)

# Operator-only opt-in: a comma-separated list of extra environment variable
# names (read from the *base*/daemon environment only, never from a caller's
# `extra` dict) that should be passed through verbatim despite not being in
# _BASE_ALLOW -- e.g. JARVIS_TOOL_ENV_PASSTHROUGH=HTTPS_PROXY,NO_PROXY so tool
# subprocesses can reach a corporate proxy again. Unset by default: nothing
# is passed through unless an operator deliberately sets this. A value listed
# here still has any user:pass@ URL password component redacted by
# known_credential_values/redact_value.
_PASSTHROUGH_ENV_VAR = "JARVIS_TOOL_ENV_PASSTHROUGH"

# Name-pattern credential guard, adapted from nanoMuse's tools/shell.py
# scrubbed_env (GPL-3.0; this project is GPL-3.0-or-later).
_CREDENTIAL_PATTERN = re.compile(
    r"(KEY|TOKEN|SECRET|PASSW|PASSPHRASE|CREDENTIAL|_AUTH|AUTH_|COOKIE|SESSION)",
    re.IGNORECASE,
)
# Short abbreviations (AK/SK/DSN/PAT/PROXY) are only credential-shaped when
# they form a whole underscore-delimited segment of the name; a bare
# substring match would also flag ordinary words like "BREAK" or "TASK".
_CREDENTIAL_SEGMENT_PATTERN = re.compile(
    r"(?:^|_)(AK|SK|DSN|PAT|PROXY)(?:_|$)",
    re.IGNORECASE,
)
# A credential carrier even though its name does not say so.
_ALWAYS_DROP: frozenset[str] = frozenset({"SSH_AUTH_SOCK", "GPG_AGENT_INFO"})
# Project-specific names confirmed by grepping every `os.environ` read in
# this repository (packaging/amap.py AMAP_API_KEY; packaging/absorb.py
# JARVIS_KEY_FILE; test fixtures OPENAI_API_KEY, JARVIS_FIXTURE_MODEL_KEY,
# JARVIS_TEST_SECRET standing in for real provider/product credentials).
# All of these already match _CREDENTIAL_PATTERN; kept explicit so a future
# narrowing of the pattern cannot silently stop covering them.
_KNOWN_CREDENTIAL_NAMES: frozenset[str] = frozenset(
    {
        "AMAP_API_KEY",
        "OPENAI_API_KEY",
        "JARVIS_KEY_FILE",
        "JARVIS_FIXTURE_MODEL_KEY",
        "JARVIS_TEST_SECRET",
    }
)

# Shorter than this, a value is not redacted: common short strings would
# otherwise blank unrelated, ordinary tool output (see vault.redact).
_MIN_REDACT_LEN = 8

# Password component of a `scheme://user:pass@host` URL; used to redact an
# embedded credential out of a value whose *name* does not look like a
# credential at all (e.g. a passthrough proxy URL, or a generic *_URL/*_DSN
# style config value).
_URL_PASSWORD_PATTERN = re.compile(r"://[^\s/@]+:([^\s/@]+)@")

# Values explicitly registered via register_secret: loaded from somewhere
# other than os.environ (a key file on disk, a declared MCP server env), so
# known_credential_values cannot find them by scanning the environment.
_registered_secrets: set[str] = set()
_registered_secrets_lock = threading.Lock()


def register_secret(value: str) -> None:
    """Remember a credential value loaded from outside ``os.environ``.

    Call this wherever the project reads a secret from somewhere other than
    an environment variable -- a ``~/.jarvis/*.key`` file, a declared MCP
    server ``env`` entry -- so later ``known_credential_values`` calls (and
    therefore ``redact_value``/``redact_text`` passes over tool output) also
    strip it out, even though it was never set in this process's own
    environment. Registration is process-local, in-memory only, and never
    persisted; values shorter than the redaction minimum are ignored.
    """
    if not isinstance(value, str):
        return
    stripped = value.strip()
    if len(stripped) < _MIN_REDACT_LEN:
        return
    with _registered_secrets_lock:
        _registered_secrets.add(value)
        _registered_secrets.add(stripped)


def looks_like_credential(name: str) -> bool:
    """Whether an environment variable name looks like it carries a secret."""
    return (
        name in _ALWAYS_DROP
        or name in _KNOWN_CREDENTIAL_NAMES
        or bool(_CREDENTIAL_PATTERN.search(name))
        or bool(_CREDENTIAL_SEGMENT_PATTERN.search(name))
    )


def _passthrough_names(base: Mapping[str, str]) -> frozenset[str]:
    raw = base.get(_PASSTHROUGH_ENV_VAR, "")
    return frozenset(name.strip() for name in raw.split(",") if name.strip())


#: Variables that change *what code a child loads*, not just its configuration.
#: They are refused even under ``trust_extra``: a model-supplied MCP ``env`` must
#: not be able to turn into a dynamic-library or module-loading injection (audit
#: b1 finding 20). Names are compared case-insensitively; prefixes cover the
#: family (``LD_*``, ``DYLD_*``, ``PYTHON*``) so new members need no change here.
_DENIED_ENV_PREFIXES = (
    "LD_",
    "DYLD_",
    "PYTHON",
    "PERL5",
    "RUBYOPT",
    "RUBYLIB",
    "NODE_OPTIONS",
    "GCONV_PATH", "PHP_INI_SCAN_DIR", "PHP_INI",
    "BASH_FUNC_",
)
_DENIED_ENV_NAMES = frozenset(
    {
        "BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS", "IFS", "CDPATH", "GLOBIGNORE",
        # 其它运行时的"模块查找 / 加载注入"入口（审计 r3 finding 2）
        "NODE_PATH", "JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS",
        "MAVEN_OPTS", "GRADLE_OPTS", "LUA_PATH", "LUA_CPATH", "PERL5LIB",
        "PHPRC", "R_PROFILE", "R_ENVIRON", "R_PROFILE_USER", "R_ENVIRON_USER",
        "LUA_INIT", "LUA_INIT_5_1", "LUA_INIT_5_2", "LUA_INIT_5_3", "LUA_INIT_5_4",
        "SSLKEYLOGFILE",
    }
)


def is_code_loading_env_name(name: object) -> bool:
    """True when setting ``name`` could make the child load attacker-chosen code."""

    if not isinstance(name, str) or not name:
        return False
    upper = name.upper()
    if upper in _DENIED_ENV_NAMES:
        return True
    return any(upper.startswith(prefix) for prefix in _DENIED_ENV_PREFIXES)


#: 代理类变量：名字命中凭据正则，但值是端点而不是秘密（按名字豁免最精确）。
_PROXY_ENV_NAMES = frozenset(
    {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "FTP_PROXY", "SOCKS_PROXY"}
)


_URL_USERINFO_RE = re.compile(r"(?i)[a-z][a-z0-9+.\-]*://[^/\s:@]+:([^/\s@]+)@")


def _url_password_parts(value: str) -> set[str]:
    """Password components of every ``scheme://user:pass@host`` in a string."""

    return {match.group(1) for match in _URL_USERINFO_RE.finditer(value)}


def _is_plain_url(value: object) -> bool:
    """True for a bare endpoint URL (``http://proxy.local:3128``).

    ``HTTPS_PROXY`` is classified as a credential-ish name, so its value would
    otherwise be treated as a secret and its legitimate passthrough would break.
    A URL carrying userinfo (``user:pass@``) is *not* plain: it stays secret.
    """

    if not isinstance(value, str):
        return False
    if any(marker in value for marker in ("@", "?", "#")):
        return False  # userinfo / query / fragment 都可能带凭据，不豁免
    return bool(re.fullmatch(r"(?i)[a-z][a-z0-9+.\-]*://[A-Za-z0-9._:\-]+(?:/[A-Za-z0-9._~%\-/]*)?", value))


def _value_is_known_secret(value: str, base: Mapping[str, str]) -> bool:
    """True when ``value`` equals an already-known credential (audit b1 finding 21).

    Name-based scrubbing alone lets a caller copy a credential into an allowed
    variable (``LANG``), so the value itself is checked too.
    """

    if not isinstance(value, str) or not value:
        return False
    try:
        known = known_credential_values(base)
    except Exception:  # noqa: BLE001 - a broken source must not become a leak
        return True
    return any(value == candidate for candidate in known if candidate)


def _embeds_known_secret(value: object, secrets: Iterable[str]) -> bool:
    """值里**包含**已知秘密就拒，而不是只判相等。

    复审 finding 26/28：``LANG='prefix'+API_KEY`` 与"代理 URL 里挂着口令"这两种形态，
    整值不等于秘密，但子进程照样能把秘密抠出来。
    """
    if not isinstance(value, str) or not value:
        return False
    for secret in secrets:
        if isinstance(secret, str) and secret and secret in value:
            return True
    return False


def scrubbed_env(
    extra: Mapping[str, str] | None = None,
    *,
    source: Mapping[str, str] | None = None,
    trust_extra: bool = False,
    home: str | os.PathLike[str] | None = None,
) -> dict[str, str]:
    """An allowlisted copy of ``source`` (default ``os.environ``) merged with ``extra``.

    The base environment keeps only names in a small locale/path/temp-dir
    allowlist, with anything matching :func:`looks_like_credential` dropped
    even if it were ever added there, PLUS any name an operator explicitly
    listed in ``source``'s ``JARVIS_TOOL_ENV_PASSTHROUGH`` (comma-separated,
    e.g. ``HTTPS_PROXY,NO_PROXY``) -- that opt-in deliberately overrides the
    credential-name guard too, since it is read only from the daemon's own
    environment, never from ``extra``. ``extra`` lets a caller add names the
    allowlist does not cover (a sandbox's redirected ``HOME``, a declared MCP
    server environment); it is itself credential-scrubbed unless
    ``trust_extra`` is set.

    Only pass ``trust_extra=True`` for an external process's own declared
    startup configuration that it needs in order to function at all -- for
    example an MCP server's ``env`` entry in ``mcp_servers.json``. This is
    NOT a claim that the value is human/operator-authored or safe to leak:
    ``mcp_add_server`` is itself a model-callable tool, so this env may have
    been supplied by the model, the same as the command/args were. Callers
    passing ``trust_extra=True`` should also call :func:`register_secret` for
    any credential-looking entries so they stay redacted out of later tool
    output (``mcp_bridge`` does this). Never pass ``trust_extra=True`` for a
    caller- or model-supplied override on an already-running tool, such as
    the ``execute`` tool's ``env`` argument.
    """
    base = source if source is not None else os.environ
    passthrough = _passthrough_names(base)
    # 只取"凭据名变量里的值"，不用 known_credential_values()：后者还含 URL 里的口令片段，
    # 会把合法的代理 URL（HTTPS_PROXY=http://proxy.local:3128）也一起误杀。
    # 豁免按**变量名**而不是按值的形状：代理类变量天然"名字像凭据、值是 URL"，
    # 按形状豁免的话，一个凭据值恰好是 URL 时也会被排除（审计 r4 finding 1）。
    with _registered_secrets_lock:
        _registered = set(_registered_secrets)
    known_values = set(_registered)
    known_values |= {
        value
        for name, value in base.items()
        if value and looks_like_credential(name) and name.upper() not in _PROXY_ENV_NAMES
    }
    # 代理变量整体豁免，但它 URL 里的口令分量仍然是秘密（审计 r5 finding 1）
    for value in base.values():
        if isinstance(value, str):
            known_values.update(_url_password_parts(value))
    env = {
        name: value
        for name, value in base.items()
        if name in _BASE_ALLOW
        and not looks_like_credential(name)
        # 允许名单里的变量值若等于已知凭据（把 key 复制进 LANG），同样不传（红队 r1 high）
        and not _embeds_known_secret(value, known_values)
    }
    for name in passthrough:
        if name not in base:
            continue
        # The passthrough list is operator-authored, but it must not become a way
        # around the two guards above: a code-loading name or a known credential
        # value is refused here exactly as it is in the extra branch (r2 findings).
        if is_code_loading_env_name(name):
            _logger.warning("subprocess_env_refused_code_loading_passthrough")
            continue
        if _embeds_known_secret(base[name], known_values):
            _logger.warning("subprocess_env_refused_known_secret_passthrough")
            continue
        env[name] = base[name]
    if extra:
        # 先整批登记，再逐个放行：否则 extra 里"LANG 在前、凭据键在后"时，
        # 值比对拿不到尚未登记的那个秘密（审计 r5 finding 2）。
        for name, value in extra.items():
            if isinstance(value, str) and value and looks_like_credential(name):
                register_secret(value)
        for name, value in extra.items():
            if is_code_loading_env_name(name):
                # Refused, not passed through: see _DENIED_ENV_PREFIXES.
                _logger.warning("subprocess_env_refused_code_loading_name")
                continue
            if not trust_extra and looks_like_credential(name):
                continue
            # ``trust_extra`` 是「外部进程自己声明的启动环境」：既然调用方为这些值背书，
            # 就不能因为值恰好等于刚登记进 _registered_secrets 的同类凭据而被当拒收——
            # 否则声明式凭据（如 MCP server 需要的 DECLARED_API_TOKEN）永远递不进去。
            # 登记只用于之后的输出脱敏，不用于反过来拒绝本次 env。仅非 trust_extra
            # （模型/调用方自填的 execute 环境）仍做已知秘密值比对（审计 finding 21/r5）。
            if not trust_extra and _value_is_known_secret(value, base):
                _logger.warning("subprocess_env_refused_known_secret_value")
                continue
            env[name] = value
    if home is not None:
        # 模型驱动的工具子进程不能继承真实家目录（D8/E1, P0）：把 HOME 指到一个
        # 一次性沙箱目录。传 "sandbox" 表示"给我一个新建的临时目录"；
        # 传具体路径则用它（仍会确保 0700 存在）。
        # 注意：mcp_bridge 一直在传 home="sandbox"，但 scrubbed_env 在重构里丢了这个
        # 形参 —— 于是每个 MCP server 都在 Popen 前抛 TypeError，表现为
        # device_unreachable（2026-11-25 实测：'scrubbed_env() got an unexpected
        # keyword argument home'）。这里把契约补回来。
        if str(home) == "sandbox":
            target = Path(tempfile.mkdtemp(prefix="jarvis-tool-home-"))
        else:
            target = Path(home).expanduser()
        target.mkdir(parents=True, exist_ok=True)
        try:
            target.chmod(0o700)
        except OSError:
            pass
        env["HOME"] = str(target)
        env.pop("USERPROFILE", None)
    return env


def known_credential_values(source: Mapping[str, str] | None = None) -> list[str]:
    """Values that look like credentials, for redacting tool output.

    Includes the value of every currently-set environment variable whose
    *name* looks like a credential (plus its whitespace-stripped form), the
    password component of any ``user:pass@`` URL found in *any* environment
    value regardless of its name (so a passthrough proxy URL or a generic
    ``*_URL``/``*_DSN`` style value still has its embedded password
    redacted), and every value registered with :func:`register_secret`
    (plus their own URL password components).

    Proxy-class variables (``HTTP(S)_PROXY``/``NO_PROXY``/…, see
    ``_PROXY_ENV_NAMES``) are exempt from whole-value inclusion: their value
    is an endpoint/list, not a secret. Only the userinfo password inside such
    a URL is still treated as a secret. This mirrors ``scrubbed_env``'s
    ``known_values`` so a benign proxy endpoint is neither redacted out of
    tool output nor refused as a "known secret".
    """
    base = source if source is not None else os.environ
    values: list[str] = []
    for name, value in base.items():
        if not value:
            continue
        # 代理类变量天然「名字像凭据、值是端点」：把整条 ``HTTPS_PROXY=http://proxy.local:3128``
        # 或 ``NO_PROXY=localhost,127.0.0.1`` 当成秘密值，会让工具输出里合法的代理地址被
        # 当凭据抹掉（良性脱敏），并让等值的合法变量在 _value_is_known_secret 里被当拒收。
        # 与 scrubbed_env 的 known_values 口径一致：代理变量整体豁免，只保留它 URL 里
        # userinfo 口令分量（下一行 _URL_PASSWORD_PATTERN），口令仍是秘密。
        if looks_like_credential(name) and name.upper() not in _PROXY_ENV_NAMES:
            values.append(value)
            stripped = value.strip()
            if stripped != value:
                values.append(stripped)
        values.extend(_URL_PASSWORD_PATTERN.findall(value))
    with _registered_secrets_lock:
        registered = set(_registered_secrets)
    for value in registered:
        values.append(value)
        values.extend(_URL_PASSWORD_PATTERN.findall(value))
    return values


def _apply(text: str, ordered: list[str]) -> str:
    for secret in ordered:
        if secret in text:
            text = text.replace(secret, "[REDACTED]")
    return text


def redact_text(text: str, secrets: Iterable[str]) -> str:
    """Replace every occurrence of a known secret value in ``text`` with ``[REDACTED]``.

    Longest values are replaced first so a secret that is a substring of
    another is not left half-redacted. Values shorter than
    ``_MIN_REDACT_LEN`` characters are skipped entirely.
    """
    if not text:
        return text
    ordered = sorted({s for s in secrets if len(s) >= _MIN_REDACT_LEN}, key=len, reverse=True)
    return _apply(text, ordered)


#: 递归脱敏的深度上限与"无法脱敏"占位（复审 finding 30）。
_MAX_VALUE_DEPTH = 64
_UNREDACTABLE = "[REDACTION UNAVAILABLE]"


def redact_value(value: object, secrets: Iterable[str]) -> object:
    """Recursively apply :func:`redact_text` to every string inside ``value``.

    ``value`` may be a plain string or an arbitrarily nested combination of
    dict/list/str; dict *keys* are redacted too (a secret could end up
    embedded in a key, not just a value). Other scalar types (int, float,
    bool, None) pass through unchanged. This walks the live Python structure
    directly rather than a JSON round trip, so it tolerates values that are
    not JSON-serializable.
    """
    ordered = sorted({s for s in secrets if len(s) >= _MIN_REDACT_LEN}, key=len, reverse=True)
    if not ordered:
        return value

    seen: set[int] = set()

    def walk(item: object, depth: int = 0) -> object:
        # 自引用列表会让递归一路撞到 RecursionError（复审 finding 30），
        # 极深的非循环容器同理；两者都按"整段打掉"处理，绝不原样返回。
        if depth > _MAX_VALUE_DEPTH:
            return _UNREDACTABLE
        if isinstance(item, str):
            return _apply(item, ordered)
        if isinstance(item, (bytes, bytearray)):
            try:
                return _apply(bytes(item).decode("utf-8", "surrogateescape"), ordered).encode(
                    "utf-8", "surrogateescape"
                )
            except (UnicodeError, LookupError):
                return _UNREDACTABLE
        if isinstance(item, dict):
            if id(item) in seen:
                return _UNREDACTABLE
            seen.add(id(item))
            try:
                return {
                    (_apply(key, ordered) if isinstance(key, str) else key): walk(val, depth + 1)
                    for key, val in item.items()
                }
            finally:
                seen.discard(id(item))
        if isinstance(item, (list, tuple, set, frozenset)):
            if id(item) in seen:
                return _UNREDACTABLE
            seen.add(id(item))
            try:
                walked = [walk(val, depth + 1) for val in item]
            finally:
                seen.discard(id(item))
            if isinstance(item, tuple):
                return tuple(walked)
            if isinstance(item, (set, frozenset)):
                # set 元素必须可哈希；被替换成字符串后仍可哈希，失败则整段打掉。
                try:
                    return type(item)(walked)
                except TypeError:
                    return _UNREDACTABLE
            return walked
        return item

    return walk(value)


__all__ = [
    "known_credential_values",
    "looks_like_credential",
    "redact_text",
    "redact_value",
    "register_secret",
    "scrubbed_env",
]
