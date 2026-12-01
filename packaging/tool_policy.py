"""Pre-execution approval gate ("Sentinel") for every tool call, whoever executes it.

Each call is assessed (tool, target, risk, egress, private reads, warnings) and
decided ``allow`` / ``ask`` / ``deny`` in a fixed order:

1. ``deny_tools`` and ``deny_patterns`` (hard deny; no grant or rule overrides)
2. explicit ``rules`` (tool/executor glob + argument globs; first match wins)
3. ``always_allow_tools`` / ``always_ask_tools``
4. risk level x ``mode`` (``ask``: only ``read`` is allowed; ``strict``: all ask;
   ``auto``: all allowed)
5. taint: after private data was read in a conversation, egress to a destination
   outside ``egress_allowlist`` can only escalate to ``ask`` -- and that ask can
   never be satisfied by a standing grant
6. warnings (recursive delete, pipe to shell, payment, deletion ...): an ``allow``
   that did not come from an explicit rule becomes ``ask``, and only ``once``
   approvals are offered for it

An ``ask`` without a covering grant becomes a durable pending approval; nothing
runs until :meth:`ToolPolicy.claim` admits it exactly once. Before admitting,
``claim`` re-evaluates the call against the *current* policy (and its recorded
policy digest), so a policy tightened after the ask invalidates it
(``policy_changed``) instead of running under the old decision. Grants are bound
to ``tool:target`` keys with scopes once / conversation / 24h / always and can be
revoked; a call with no determinable target (``nohup curl ...``) only ever gets
``once``, because a bare ``tool`` key would cover every later call. Conversation
grants also expire after 24h and are dropped by ``end_conversation``. The layer
knows nothing about who executes: ``executor`` is ``local`` or ``device:<name>``
(future MCP-driven device agents) and qualifies grant keys.

Decision order, grant scopes, ``programs_of`` and the dangerous-command patterns
are adapted from nanoMuse ``nanomuse/sentinel/{policy,grants,gate,audit}.py`` and
``nanomuse/tools/shell.py`` (GPL-3.0; this project is GPL-3.0-or-later). The
sealed binding digest, expiry and "pending until confirmed" persistence follow
``src/jarvis/approval.py`` (K1-007 draft), without its MEDIUM auto-proceed.

This is a policy gate, not an OS sandbox: a same-user process can edit the 0600
state files, and command inspection is heuristic (it only feeds warnings/denies).
"""

from __future__ import annotations

import argparse
import copy
import contextvars
import fcntl
import hashlib
import json
import logging
import os
import re
import shlex
import stat
import sys
import threading
import time
import uuid
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Literal, cast

import subprocess_env

Decision = Literal["allow", "ask", "deny"]
SCOPES: tuple[str, ...] = ("once", "conversation", "24h", "always")
MODES: tuple[str, ...] = ("ask", "strict", "auto")
RISKS: tuple[str, ...] = ("read", "write", "exec", "network", "install", "spend")
DAY = 24 * 3600.0
STATES: tuple[str, ...] = ("pending", "executing", "executed", "rejected", "expired")
TERMINAL_RETENTION = 30 * DAY
MAX_RECORDS = 2000
MAX_STATE_FILE = 8 * 1024 * 1024
# A single approval record must stay below MAX_STATE_FILE: an oversized record
# used to make _read_private refuse the whole gate forever. Outcomes are bounded
# like router results before they are stored, and anything that still does not
# fit is degraded to a status-only summary. Arguments (already capped by the
# router at 4 MiB) are never truncated: they are the approval's binding.
MAX_RECORD_BYTES = MAX_STATE_FILE - 256 * 1024
MAX_OUTCOME_STRING = 4096
_APPROVAL_ID = re.compile(r"apr-[0-9a-f]{32}")
_EXECUTOR = re.compile(r"local|device:[A-Za-z0-9_.-]{1,64}")
_PREVIEW = 500


def self_evaluate() -> dict[str, object]:
    """Describe the gate without loading state or touching the filesystem."""
    return {
        "module": "tool_policy",
        "domain": "executor-agnostic pre-execution approval gate for tool calls",
        "current_version": "six-step allow/ask/deny policy, tool:target grants, durable "
        "pending approvals with at-most-once claim, re-evaluation at approval time, "
        "taint escalation (including execute/mcp reads) and rotated JSONL audit",
        "known_limitations": [
            "Command warnings and deny patterns are regex heuristics over argv text, "
            "nested inline scripts and normalised git arguments; they feed the decision "
            "but are not proof that an allowed command is harmless.",
            "Deciding whether an `execute` command reads private data is heuristic "
            "(sensitive paths plus program names); anything unrecognised is treated as "
            "a potential read, which can cause an extra approval prompt after it.",
            "Stored outcomes are bounded (redacted, then truncated per string) so one "
            "runaway result cannot break the gate; the full output is not kept.",
            "State files are 0600 in the private data root; a same-user process can still "
            "edit them, so this is a policy gate, not an OS isolation boundary.",
            "How Sir is notified of a pending approval (outreach, web panel) is not wired "
            "here; this module only produces structured pending-approval records.",
        ],
        "improvement_directions": [
            "Wire pending approvals into outreach intents and a web approval route.",
            "Bind device executors to a verified device registry once MCP device agents land.",
            "Add identity verification for approvals arriving from remote channels.",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
    }


def _cli_decision_allowed() -> bool:
    """复审 b2o-38：CLI 审批只能在**部署期**显式开启。

    原来只看环境变量 ``JARVIS_ALLOW_CLI_DECISION``，而环境变量是**调用方自己设的** ——
    任何执行器/工具都能给 CLI 子进程塞一个 `=1`，等于自己给自己发豁免，"审批只在手机"形同虚设。

    现在要求：环境变量为 ``1`` **且** ``<JARVIS_ETC_DIR>/cli-decision.allowed``
    存在、是普通文件、且不是符号链接。``etc`` 目录归运维所有，模型与执行器写不进去。
    """
    if os.environ.get("JARVIS_ALLOW_CLI_DECISION") != "1":
        return False
    etc = os.environ.get("JARVIS_ETC_DIR")
    if not etc:
        base = os.environ.get("JARVIS_BASE")
        if not base:
            return False
        etc = os.path.join(base, "etc", "jarvis")
    marker = os.path.join(etc, "cli-decision.allowed")
    try:
        st = os.lstat(marker)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    return True


class PolicyError(RuntimeError):
    """The gate cannot decide safely; callers must not execute (fail closed)."""


# ---------------------------------------------------------------- call context

_conversation: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "jarvis_tool_policy_conversation", default=None
)
_executor: contextvars.ContextVar[str] = contextvars.ContextVar(
    "jarvis_tool_policy_executor", default="local"
)


def valid_executor(executor: str) -> str:
    if type(executor) is not str or not _EXECUTOR.fullmatch(executor):
        raise PolicyError("invalid_executor")
    return executor


@contextmanager
def conversation(conversation_id: str | None) -> Generator[None, None, None]:
    """Tool calls inside belong to this conversation (task, chat thread)."""
    token = _conversation.set(conversation_id or None)
    try:
        yield
    finally:
        _conversation.reset(token)


@contextmanager
def executing_as(executor: str) -> Generator[None, None, None]:
    """Tool calls inside are carried out by ``executor`` (``local``/``device:<name>``)."""
    token = _executor.set(valid_executor(executor))
    try:
        yield
    finally:
        _executor.reset(token)


def current_conversation() -> str | None:
    return _conversation.get()


def current_executor() -> str:
    return _executor.get()


# ---------------------------------------------------------------- assessment

# (code, pattern) -- hard deny by default; adapted from nanoMuse tools/shell.py _DANGEROUS.
DEFAULT_DENY_PATTERNS: tuple[tuple[str, str], ...] = (
    ("pipe_to_shell", r"\b(curl|wget|fetch)\b[^|\n]*\|\s*(sudo\s+)?(ba|z|da|k|fi)?sh\b"),
    ("privilege_escalation", r"(^|[\s;&|(`])(sudo|doas)\b"),
    ("disk_operation", r"\bmkfs(\.\w+)?\b|\bdd\s+if=|\bdiskutil\s+(erase|secureerase)"),
    ("world_writable", r"\bchmod\s+(-[a-zA-Z]*R[a-zA-Z]*\s+)0?777\b"),
    ("system_power", r"(^|[\s;&|(`])(shutdown|reboot|halt|poweroff)\b"),
    ("force_push", r"\bgit\s+push\b[^\n]*(--force\b|\s-f\b|--force-with-lease\b)"),
    (
        "delete_home_or_root",
        r"\brm\s+(-\S+\s+)*-[a-zA-Z]*[rR][a-zA-Z]*\s+(\S+\s+)*(/|~|~/|\$HOME|\$HOME/)(\s|$)",
    ),
    ("fork_bomb", r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"),
)

# (code, pattern) -- warnings: never auto-approved, and only ``once`` grants.
_COMMAND_WARNINGS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("recursive_delete", re.compile(r"\brm\s+(-\S+\s+)*-[a-zA-Z]*[rR]|\brm\b[^\n]*--recursive")),
    ("deletes_files", re.compile(r"(^|[\s;&|(`/])(rm|rmdir|unlink|shred|srm|trash)\s")),
    (
        "deletes_files",
        re.compile(r"\bfind\b[^\n]*(-delete\b|-exec\s+rm\b)|\bxargs\s+(-\S+\s+)*rm\b"),
    ),
    ("discards_changes", re.compile(r"\bgit\s+(clean\b|reset\s+--hard\b|checkout\s+--\s)")),
    ("inline_code", re.compile(r"\b(ba|z|da|k)?sh\s+-[a-zA-Z]*c\b|\beval\b")),
    (
        "inline_code",
        re.compile(r"\b(python[0-9.]*|perl|ruby|node|osascript)\s+(-\S+\s+)*-[a-zA-Z]*[ce]\b"),
    ),
    ("command_substitution", re.compile(r"\$\(|`")),
    ("pipe_to_shell", re.compile(r"\|\s*(sudo\s+)?(ba|z|da|k|fi)?sh\b")),
    ("recursive_permissions", re.compile(r"\b(chmod|chown|chgrp)\s+(-\S+\s+)*-[a-zA-Z]*R")),
    ("terminates_processes", re.compile(r"(^|[\s;&|(`/])(kill|pkill|killall)\s")),
    ("system_configuration", re.compile(r"\b(launchctl|crontab|systemctl|defaults\s+write)\b")),
    ("uploads_data", re.compile(r"\bcurl\b[^\n]*\s(-d|--data\S*|-F|--form|-T|--upload-file)\b")),
)
_SPEND = re.compile(
    r"(^|[_.\-/\s])(pay|payment|payments|purchase|buy|order|checkout|transfer|subscribe|"
    r"charge|invoice|tip|donate)([_.\-/\s]|$)|付款|支付|购买|下单|转账|充值|订阅",
    re.IGNORECASE,
)
#: 驼峰命名的花钱动词：``purchaseItem``/``transferFunds``/``createPayment`` 这类
#: 在分隔符规则下没有边界（审计 B2 finding 31）。**区分大小写**——加 IGNORECASE 会让
#: "pay" 命中 "payload"，把正常调用全变成花钱。
_SPEND_CAMEL = re.compile(
    r"(?:[Pp]ay|[Pp]ayment|[Pp]urchase|[Bb]uy|[Oo]rder|[Cc]heckout|[Tt]ransfer|[Ss]ubscribe"
    r"|[Cc]harge|[Ii]nvoice|[Tt]ip|[Dd]onate)(?=[A-Z]|$)"
    # 全大写形态（PURCHASEITEM / TRANSFERFUNDS）：只有紧跟小写字母才算同一个词
    r"|(?:PAY|PAYMENT|PURCHASE|BUY|ORDER|CHECKOUT|TRANSFER|SUBSCRIBE|CHARGE|INVOICE|TIP|DONATE)(?![a-z])"
)

#: 明确的支付类可执行程序：命令工具里出现即升级为花钱（审计 B2 finding 32）。
_PAYMENT_PROGRAMS = frozenset(
    {"alipay", "wechat", "wechatpay", "stripe", "paypal", "adyen", "square", "paddle", "klarna"}
)


#: 天然含有支付关键词字母的无关词：先摘掉再判，否则 payload/border/recorder 会误报。
# 复审 b2l：`reorder`/`disorder` 不能算安全词——`reorder` 就是"再次订购"，属花钱动作。
# 只保留真正与支付无关的词。
_SPEND_SAFE_WORDS = ("payload", "border", "recorder", "orderly")
_SPEND_ANYWHERE = re.compile(
    r"pay|purchase|buy|order|checkout|transfer|subscribe|charge|invoice|donate|tip"
)

#: 参数扫描超预算时塞进命令文本的标记 → 让 _is_spend_text 判成花钱（fail-closed）。
_SPEND_SCAN_OVERFLOW = "payment_scan_overflow"


def _is_spend_text(text: object) -> bool:
    """工具名/命令/参数文本里是否带花钱语义（边界、驼峰、全大写、无分隔符全小写）。"""

    if not isinstance(text, str) or not text:
        return False
    if _SPEND_SCAN_OVERFLOW in text:
        return True
    # 复审 b2g-42：安全词必须**先**摘掉再判驼峰——border/reorder/disorder 末尾的 order
    # 会先命中 _SPEND_CAMEL，根本走不到豁免。
    lowered = text.casefold()
    for word in _SPEND_SAFE_WORDS:
        lowered = re.sub(rf"(?<![a-z]){word}(?![a-z])", " ", lowered)
    if _SPEND.search(lowered) or _SPEND_CAMEL.search(lowered):
        return True
    for word in _SPEND_SAFE_WORDS:
        # 复审 b2e-8：必须按**词边界**摘，否则 preorderitem 里的 reorder 会被削掉，
        # 剩 pitem 就漏判了（预购商品是花钱）。
        lowered = re.sub(rf"(?<![a-z]){word}(?![a-z])", " ", lowered)
    return bool(_SPEND_ANYWHERE.search(lowered))


_NETWORK_PROGRAMS = frozenset(
    {
        "curl",
        "wget",
        "ssh",
        "scp",
        "sftp",
        "rsync",
        "nc",
        "ncat",
        "netcat",
        "telnet",
        "ftp",
        "http",
        "https",
        "aria2c",
        "mail",
        "sendmail",
        "pip",
        "pip3",
        "npm",
        "npx",
        "brew",
        "gh",
    }
)
_CODE_RUNNERS = (
    r"(python|pypy)[0-9.]*|node|nodejs|deno|bun|perl|ruby|php|osascript|java|"
    r"(ba|z|da|k|fi)?sh|tclsh|lua|Rscript|swift|go|cargo|make|uv|uvx|pipx"
)
_KNOWN_PREFIXES = ("git_", "mcp_", "goal_", "session_", "vision_")
_KNOWN_NAMES = frozenset(
    {"search", "find_files", "count", "apply_patch", "check_safety", "pip_install"}
)
_GIT_NETWORK = re.compile(r"\bgit\s+(push|pull|fetch|clone|remote|send-email|ls-remote)\b")
_SKIP_PROGRAMS = frozenset({"cd", "export", "set", "true", "time", "env", "nohup", "exec"})
_HOST = re.compile(r"\b[a-z][a-z0-9+.-]*://(?:[^/\s@'\"]*@)?([A-Za-z0-9.-]+)", re.IGNORECASE)

_FILE_TOOLS = frozenset({"read_file", "write_file", "edit_file", "delete_file", "list_dir"})
_PRIVATE_READERS = frozenset(
    {
        "read_file",
        "search",
        "git_diff",
        "git_log",
        "vision_capture_screen",
        "vision_capture_region",
        "session_resume",
        "mcp_call_tool",
    }
)
_COMMAND_TOOLS = frozenset({"execute", "execute_sandboxed"})

# Private paths whose contents must taint a conversation even when they are
# only touched by a command or an MCP call (the file tools were the only
# readers tracked before). Over-approximating here only causes an extra ask.
_SENSITIVE_PATH = re.compile(
    r"\.ssh(?:/|\b)|id_rsa\b|id_ed25519\b|id_ecdsa\b|\.aws/credentials|\.netrc\b|"
    r"\.docker/config\.json|\.kube/config\b|\.gnupg\b|Library/Keychains|login\.keychain|"
    r"/etc/(?:shadow|gshadow|sudoers)\b|\.jarvis/|(?:^|[/=:'\"\s])api\.key\b|"
    r"\.env(?:\b|/)|credentials\.json|\.p12\b|\.pem\b|\.key\b|"
    r"\.(?:bash|zsh|python|psql|mysql)_history\b",
    re.IGNORECASE,
)
# Programs that cannot expose file contents or run arbitrary code by
# themselves; every other program is treated as a potential private read.
# Network programs are included: a download is not a read of local private data.
_NO_LOCAL_READ_PROGRAMS = frozenset(
    {
        "echo",
        "printf",
        "pwd",
        "date",
        "whoami",
        "uname",
        "hostname",
        "id",
        "mkdir",
        "rmdir",
        "touch",
        "sleep",
        "true",
        "false",
        "test",
        "ls",
    }
) | _NETWORK_PROGRAMS
#: 复审 b2h-30：这些网络程序**能读写本地文件**（curl file://、scp/rsync 上传、ssh -L 读盘），
#: 把整组并进"不读本地数据"的集合等于给污点判定开后门。这里单独列出，用到就强制标"读过私有数据"。
#: "这条命令在碰本地文件"的迹象（复审 b2h-30）。
_LOCAL_FILE_SMELL = re.compile(
    # 复审 b2i-25：常见上传/读本地写法都要覆盖——
    # `-T./report.txt`（无空格）、`--data-binary @f`、`-F f=@f`、`@./f`、scp/rsync、python -c
    r"(?i)\bfile://|--upload-file|--data(?:-binary|-raw|-urlencode)?\s+@"
    r"|(?:^|\s)-(?:T|K|F)(?:\.|\S)|@\.{0,2}/|\bscp\b|\brsync\b|\bpython3?\s+-c"
)

_NETWORK_READS_LOCAL = frozenset(
    {"curl", "wget", "scp", "sftp", "rsync", "ssh", "nc", "socat"}
)

_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
# git options that take a following value and can hide the pushed ref/repo.
_GIT_VALUE_OPTIONS = frozenset(
    {
        "-C",
        "-c",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--exec-path",
        "--config-env",
        "--super-prefix",
    }
)
_GIT_EQUALS_OPTIONS = (
    "--git-dir=",
    "--work-tree=",
    "--namespace=",
    "--exec-path=",
    "--super-prefix=",
)


def _shell_scripts(command: str, _depth: int = 0) -> list[str]:
    """Inline scripts run through ``sh -c "..."`` (and friends), innermost included."""
    inner: list[str] = []
    if _depth >= 4:
        return inner
    try:
        argv = shlex.split(command)
    except ValueError:
        return inner
    for index, arg in enumerate(argv[:-1]):
        shell = Path(argv[index - 1]).name if index else ""
        if shell in _SHELLS and arg.startswith("-") and "c" in arg[1:]:
            script = argv[index + 1]
            for nested in (script, *_shell_scripts(script, _depth + 1)):
                if nested not in inner:
                    inner.append(nested)
    return inner


def _git_segment_variant(segment: str) -> str | None:
    """Rewrite one git segment so location flags and ``+ref`` cannot hide an effect."""
    try:
        argv = shlex.split(segment)
    except ValueError:
        return None
    index = 0
    while index < len(argv) and (
        argv[index] in _SKIP_PROGRAMS or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", argv[index])
    ):
        index += 1
    if index >= len(argv) or Path(argv[index]).name != "git":
        return None
    head, rest = argv[:index], argv[index + 1 :]
    kept: list[str] = []
    skip_until = 0
    for position, token in enumerate(rest):
        if position < skip_until:
            continue
        if token in _GIT_VALUE_OPTIONS and position + 1 < len(rest):
            skip_until = position + 2
            continue
        if token.startswith(_GIT_EQUALS_OPTIONS):
            continue
        kept.append(token)
    if "push" in kept:
        expanded: list[str] = []
        for token in kept:
            if token.startswith("+") and len(token) > 1:
                expanded.extend(["--force", token[1:]])
            else:
                expanded.append(token)
        kept = expanded
    if kept == rest:
        return None
    return shlex.join([*head, "git", *kept])


def deny_texts(command: str) -> list[str]:
    """Every text a hard-deny regex must see: the call, its inline scripts, git rewrites.

    ``rm`` inside ``bash -c`` or a ``git -C``/``+ref`` push otherwise slips past
    the argv-only deny scan.
    """
    texts: list[str] = [command] if command else []
    for script in _shell_scripts(command):
        if script not in texts:
            texts.append(script)
    for text in list(texts):
        # 复审 b2o-29：单个 `&` 也是命令分隔符（`foo & rm -rf /` 原来是**一条**命令，
        # 后半段整体逃过程序授权与外发判定）。用环视排除 `&&`、`2>&1`、`&>file`。
        segments = re.split(r"(\|\||&&|;|\||\n|(?<![>&])&(?![&>]))", text)
        rewritten: list[str] = []
        changed = False
        for segment in segments:
            if not segment.strip():
                continue
            if segment in {"||", "&&", ";", "|", "\n", "&"}:
                rewritten.append(segment.strip())
                continue
            variant = _git_segment_variant(segment)
            if variant is None:
                rewritten.append(segment.strip())
            else:
                rewritten.append(variant)
                changed = True
        if changed:
            candidate = " ".join(rewritten)
            if candidate not in texts:
                texts.append(candidate)
    return texts


def _commands_read_private(command: str) -> bool:
    """Conservative: a command that may print/copy private data counts as a read.

    Only programs that plainly cannot expose file contents are exempt; anything
    unrecognised is a potential read (an extra taint ask is cheap, a silent
    private-data egress is not).
    """
    if _SENSITIVE_PATH.search(command):
        return True
    programs = {name for name in (programs_of(command) or "").split(",") if name}
    if not programs:
        return True
    return any(name not in _NO_LOCAL_READ_PROGRAMS for name in programs)



def programs_of(command: str, _depth: int = 0) -> str | None:
    """Programs a command line runs (``cd web && npm run build`` -> ``npm``).

    Adapted from nanoMuse ``tools/shell.py``: approvals for commands bind to
    program names, so allowing ``git`` does not allow ``curl``. Inline shell
    scripts (``sh -c "..."``) count with the programs they run.
    """
    names: list[str] = []
    flattened = re.sub(r"\$\(|`|<\(|>\(", "\n", command)
    for segment in re.split(r"\|\||&&|;|\||\n|(?<![>&])&(?![&>])", flattened):
        tokens = segment.strip().split()
        while tokens and (
            re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tokens[0]) or tokens[0] in ("env", "time")
        ):
            tokens.pop(0)
        if not tokens:
            continue
        program = tokens[0].rsplit("/", 1)[-1].strip("()'\"")
        if program in _SKIP_PROGRAMS or not re.fullmatch(r"[A-Za-z0-9_.+-]+", program):
            continue
        if program not in names:
            names.append(program)
    if _depth < 4:
        try:
            argv = shlex.split(command)
        except ValueError:
            argv = []
        for index, arg in enumerate(argv[:-1]):
            shell = Path(argv[index - 1]).name if index else ""
            if (
                shell in {"sh", "bash", "zsh", "dash", "ksh"}
                and arg.startswith("-")
                and "c" in arg[1:]
            ):
                for name in (programs_of(argv[index + 1], _depth + 1) or "").split(","):
                    if name and name not in names:
                        names.append(name)
    return ",".join(sorted(names)) if names else None


#: 字符串叶子扫描的节点预算（复审 finding 36/39：无预算递归会 RecursionError / 吃内存）。
_LEAVES_NODE_BUDGET = 20000


def _string_leaves(value: Any) -> list[str]:
    """把参数树摊成字符串列表：**含字典键与非字符串标量**，显式栈 + 节点预算。

    复审 finding 37：`{"purchase": true, "amount": 100}` 的钱花语义在**键名**和数字里，
    以前只收字符串值 → 完全扫不到。
    """

    out: list[str] = []
    stack: list[Any] = [value]
    visited = 0
    while stack:
        current = stack.pop()
        visited += 1
        if visited > _LEAVES_NODE_BUDGET:
            out.append(_SPEND_SCAN_OVERFLOW)  # fail-closed：扫不完就当花钱
            break
        if isinstance(current, str):
            out.append(current)
        elif isinstance(current, dict):
            room = _LEAVES_NODE_BUDGET - visited - len(stack)
            if len(current) * 2 > room:
                out.append(_SPEND_SCAN_OVERFLOW)
                break
            for key, item in cast(dict[Any, Any], current).items():
                if isinstance(key, str):
                    out.append(key)
                stack.append(item)
        elif isinstance(current, (list, tuple, set, frozenset)):
            room = _LEAVES_NODE_BUDGET - visited - len(stack)
            if len(current) > room:
                out.append(_SPEND_SCAN_OVERFLOW)
                break
            stack.extend(current)
        elif isinstance(current, bool):
            out.append("true" if current else "false")
        elif isinstance(current, (int, float)):
            out.append(str(current))
    return out


def _hosts(text: str) -> list[str]:
    return sorted({m.group(1).lower().rstrip(".") for m in _HOST.finditer(text)})


def host_allowed(hosts: str | None, allowlist: Sequence[str]) -> bool:
    """Every host in a comma list is on the allowlist (``example.com`` covers subdomains)."""
    if not hosts:
        return False
    for host in hosts.split(","):
        host = host.lower().rstrip(".")
        ok = False
        for pattern in allowlist:
            pattern = pattern.lower()
            if pattern == "*" or fnmatch(host, pattern):
                ok = True
            elif not pattern.startswith("*") and host.endswith("." + pattern):
                ok = True
            if ok:
                break
        if not ok:
            return False
    return True


@dataclass(frozen=True)
class Assessment:
    """What one call would do; computed from the call alone, never from model claims."""

    tool: str
    risk: str
    target: str | None
    egress: bool
    egress_target: str | None
    egress_configured: bool
    reads_private: bool
    warnings: tuple[str, ...]
    executor: str
    multi_target: bool = False
    command_text: str = field(default="", repr=False, compare=False)

    @property
    def grant_tool(self) -> str:
        if self.executor == "local":
            return self.tool
        return self.tool + "@" + self.executor.replace(":", "/")

    @property
    def grant_key(self) -> str:
        return grant_key(self.grant_tool, self.target)


def grant_key(tool: str, target: str | None) -> str:
    return f"{tool}:{target}" if target else tool


def _is_command_tool(tool: str) -> bool:
    """Command tools (and device-qualified variants) bind to program names."""
    return tool.split("@", 1)[0] in _COMMAND_TOOLS


def assess(
    tool: str,
    args: Mapping[str, Any],
    *,
    risk: str | None,
    executor: str = "local",
    context: Mapping[str, Any] | None = None,
) -> Assessment:
    """Assess one call. ``risk`` is the caller registry's boundary (read/write/exec/network)."""
    if type(tool) is not str or not tool or ":" in tool or "@" in tool:
        raise PolicyError("invalid_tool")
    valid_executor(executor)
    level = risk if risk in RISKS else "exec"
    target: str | None = None
    egress = False
    egress_target: str | None = None
    configured = False
    multi = False
    command = ""
    warnings: list[str] = []
    ctx = context or {}
    known = (
        tool in _FILE_TOOLS
        or tool in _COMMAND_TOOLS
        or tool in _KNOWN_NAMES
        or tool.startswith(_KNOWN_PREFIXES)
    )
    reads_private = tool in _PRIVATE_READERS or not known

    if tool in _FILE_TOOLS:
        target = str(args.get("path") or "") or None
        if tool == "delete_file":
            warnings.append("deletes_file")
    elif tool in {"search", "find_files", "count"}:
        target = str(args.get("path") or ".")
    elif tool.startswith("git_"):
        target = str(ctx.get("repo_root") or "") or None
        if tool == "git_branch" and args.get("delete"):
            warnings.append("deletes_branch")
    elif tool in _COMMAND_TOOLS:
        command = str(args.get("command") or "")
        target = programs_of(command)
        multi = True
        # An arbitrary command can read anything this process can read: it must
        # taint the conversation just like read_file does. When in doubt (an
        # unrecognisable command line), treat it as a potential read.
        reads_private = _commands_read_private(command)
    elif tool == "pip_install":
        # 复审 b2i-27：无条件写 "install" 会把调用方声明的 risk="spend" **降级**，
        # 花钱语义就此消失。只升不降：调用方给的更高等级保留。
        if level not in ("spend", "exec", "network"):
            level = "install"
        package = str(args.get("package") or "")
        target = re.split(r"[\s<>=!~\[;@]", package.strip(), maxsplit=1)[0] or None
        egress, egress_target, configured = True, None, False
    elif tool == "mcp_add_server":
        command = shlex.join([str(args.get("command", "")), *map(str, args.get("args", []))])
        # 复审 b2g-44：这个专用分支在通用 mcp_ 分支之前就 return 了，
        # 参数里的花钱语义从来没被扫过。
        command = "\n".join([command, *_string_leaves(dict(args))])
        target = str(args.get("name") or "") or None
        if _is_spend_text(tool) or _is_spend_text(command):
            level = "spend"
    elif tool == "mcp_call_tool":
        target = f"{args.get('server_name', '')}/{args.get('tool_name', '')}"
        command = "\n".join(_string_leaves(args.get("arguments")))
        egress = True
        reads_private = True
        if _is_spend_text(str(args.get("tool_name", ""))) or _is_spend_text(command):
            level = "spend"
    elif tool.startswith("mcp_"):
        target = str(args.get("name") or "") or None
        # 复审 b2e-10：mcp_ 前缀分支原来只取 name，参数里的花钱语义完全不扫。
        command = "\n".join(_string_leaves(dict(args)))
        if _is_spend_text(tool) or _is_spend_text(command):
            level = "spend"
        if tool == "mcp_remove_server":
            warnings.append("removes_mcp_server")
    elif tool == "vision_describe_image":
        target = str(args.get("image_path") or "") or None
        # the owner-configured vision model, not a model-chosen destination
        egress, configured = True, True
    elif not known:
        # Future device / MCP actions: scan every string argument conservatively.
        command = "\n".join(_string_leaves(dict(args)))
        egress = level in {"exec", "network"}
        if _is_spend_text(tool) or _is_spend_text(command):
            level = "spend"

    if command:
        programs = set((programs_of(command) or "").split(","))
        hosts = _hosts(command)
        if (programs & _NETWORK_READS_LOCAL and _LOCAL_FILE_SMELL.search(command)) \
                or programs & {"scp", "rsync"}:
            # 复审 b2h-30：网络程序**确实**能读本地文件，但不能因此把所有 HTTPS 请求
            # 都判成"读过私有数据"（那会让每次正常抓网页都多问一次）。
            # 判据收紧到"真有本地文件迹象"：file://、上传标志、scp/rsync 本身。
            reads_private = True
        if programs & _NETWORK_PROGRAMS or _GIT_NETWORK.search(command) or hosts:
            egress = True
            egress_target = ",".join(hosts) or None
        if programs & _PAYMENT_PROGRAMS:
            level = "spend"
        elif any(re.fullmatch(_CODE_RUNNERS, name) for name in programs if name):
            # An interpreter can open sockets itself: egress to an unknown destination.
            egress = True
        for code, pattern in _COMMAND_WARNINGS:
            if pattern.search(command) and code not in warnings:
                warnings.append(code)
    if level == "network" and not egress:
        egress = True
    if level == "spend" and "spends_money" not in warnings:
        warnings.append("spends_money")
    return Assessment(
        tool=tool,
        risk=level,
        target=target,
        egress=egress,
        egress_target=egress_target,
        egress_configured=configured,
        reads_private=reads_private,
        warnings=tuple(warnings),
        executor=executor,
        multi_target=multi,
        command_text=command,
    )


# ---------------------------------------------------------------- configuration


@dataclass(frozen=True)
class Rule:
    tool: str
    action: Decision
    match: tuple[tuple[str, str], ...] = ()
    executor: str = "*"
    code: str = ""


@dataclass(frozen=True)
class PolicyConfig:
    mode: str = "ask"
    deny_tools: tuple[str, ...] = ()
    always_allow_tools: tuple[str, ...] = ()
    always_ask_tools: tuple[str, ...] = ()
    rules: tuple[Rule, ...] = ()
    deny_patterns: tuple[tuple[str, str], ...] = DEFAULT_DENY_PATTERNS
    egress_allowlist: tuple[str, ...] = ()
    taint_tracking: bool = True
    approval_ttl_seconds: float = DAY

    @classmethod
    def default(cls) -> PolicyConfig:
        return cls.from_mapping(default_config_mapping())

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> PolicyConfig:
        """Validate a config mapping; missing keys take conservative defaults."""
        if not isinstance(data, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise PolicyError("invalid_policy_config")
        allowed = set(default_config_mapping())
        if set(data) - allowed:
            raise PolicyError("invalid_policy_config")
        merged: dict[str, Any] = {**default_config_mapping(), **dict(data)}

        def strings(key: str) -> tuple[str, ...]:
            value = merged[key]
            if not isinstance(value, list) or not all(
                type(item) is str and item for item in cast(list[Any], value)
            ):
                raise PolicyError("invalid_policy_config")
            return tuple(cast(list[str], value))

        if merged["mode"] not in MODES or type(merged["taint_tracking"]) is not bool:
            raise PolicyError("invalid_policy_config")
        ttl = merged["approval_ttl_seconds"]
        if type(ttl) not in (int, float) or not 60 <= ttl <= 30 * DAY:
            raise PolicyError("invalid_policy_config")
        rules: list[Rule] = []
        raw_rules = merged["rules"]
        if not isinstance(raw_rules, list):
            raise PolicyError("invalid_policy_config")
        for index, raw in enumerate(cast(list[Any], raw_rules)):
            if not isinstance(raw, dict):
                raise PolicyError("invalid_policy_config")
            item = cast(dict[str, Any], raw)
            match = item.get("match", {})
            if (
                set(item) - {"tool", "action", "match", "executor", "code"}
                or type(item.get("tool")) is not str
                or item.get("action") not in ("allow", "ask", "deny")
                or not isinstance(match, dict)
                or not all(
                    type(k) is str and type(v) is str
                    for k, v in cast(dict[Any, Any], match).items()
                )
                or type(item.get("executor", "*")) is not str
                or type(item.get("code", "")) is not str
            ):
                raise PolicyError("invalid_policy_config")
            rules.append(
                Rule(
                    tool=item["tool"],
                    action=item["action"],
                    match=tuple(sorted(cast(dict[str, str], match).items())),
                    executor=item.get("executor", "*"),
                    code=item.get("code") or f"rule_{index}",
                )
            )
        patterns: list[tuple[str, str]] = []
        raw_patterns = merged["deny_patterns"]
        if not isinstance(raw_patterns, list):
            raise PolicyError("invalid_policy_config")
        for raw in cast(list[Any], raw_patterns):
            if not isinstance(raw, dict):
                raise PolicyError("invalid_policy_config")
            entry = cast(dict[str, Any], raw)
            code, pattern = entry.get("code"), entry.get("pattern")
            if (
                set(entry) != {"code", "pattern"}
                or type(code) is not str
                or type(pattern) is not str
            ):
                raise PolicyError("invalid_policy_config")
            try:
                re.compile(pattern)
            except re.error:
                raise PolicyError("invalid_policy_config") from None
            patterns.append((code, pattern))
        return cls(
            mode=merged["mode"],
            deny_tools=strings("deny_tools"),
            always_allow_tools=strings("always_allow_tools"),
            always_ask_tools=strings("always_ask_tools"),
            rules=tuple(rules),
            deny_patterns=tuple(patterns),
            egress_allowlist=strings("egress_allowlist"),
            taint_tracking=merged["taint_tracking"],
            approval_ttl_seconds=float(ttl),
        )


def default_config_mapping() -> dict[str, Any]:
    """Conservative defaults written to ``<data root>/tool_policy.json`` on first use.

    Read-only tools are allowed; writes, commands, egress, installs and spending ask;
    dangerous command patterns are denied. JARVIS's own goal/session bookkeeping is
    L1 (autonomous, revocable) per CAPABILITY_ABSORPTION_PRINCIPLES section 4.
    """
    return {
        "version": 1,
        "mode": "ask",
        "deny_tools": [],
        "always_allow_tools": [
            "check_safety",
            "mcp_list_servers",
            "mcp_list_tools",
            "goal_get_status",
            "goal_list_active_goals",
            "goal_set_goal",
            "goal_update_progress",
            "goal_complete",
            "session_list_sessions",
            "session_save_state",
            "session_auto_save_checkpoint",
            "vision_list_recent_images",
        ],
        "always_ask_tools": [],
        "rules": [],
        "deny_patterns": [{"code": c, "pattern": p} for c, p in DEFAULT_DENY_PATTERNS],
        "egress_allowlist": [],
        "taint_tracking": True,
        "approval_ttl_seconds": DAY,
    }


@dataclass(frozen=True)
class PolicyResult:
    decision: Decision
    reasons: tuple[str, ...]
    tainted_ask: bool = False
    from_rule: bool = False
    #: 花钱下限（step 7）：命中后连 standing grant 都不能放行，只能 Sir 逐次批。
    payment_floor: bool = False
    #: 三类亲批下限（step 8，A-R3-3.3）：命中后判定强制 ask，grant / always_allow / 规则 allow 都不得越过。
    sir_confirm_floor: bool = False


def _rule_matches(rule: Rule, assessment: Assessment, args: Mapping[str, Any]) -> bool:
    if not fnmatch(assessment.tool, rule.tool) or not fnmatch(assessment.executor, rule.executor):
        return False
    for key, pattern in rule.match:
        value: Any = assessment.target if key == "target" else args.get(key, "")
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False, sort_keys=True)
        if not fnmatch("" if value is None else str(value), pattern):
            return False
    return True


def evaluate(
    config: PolicyConfig, assessment: Assessment, args: Mapping[str, Any], *, tainted: bool,
    root: Path | str | None = None,
) -> PolicyResult:
    """The six-step decision; see the module docstring.

    第 8 步（P2 §4.7 三类亲批接线）：当 ``JARVIS_CONFIRM_POLICY_MODE != off`` 时，
    花钱（``confirm_policy.classify`` 命中 ``spend``）与不可逆删除（命中
    ``irreversible_delete``）都会在 session.db 里开一张 decision_inbox 卡。开关为
    ``off``（默认）时，本函数不分类、不开卡、判定结果与副作用逐字不变。``root``
    仅用于定位 session.db；缺省按 ``JARVIS_DATA_ROOT``（或当前目录）解析。
    """
    tool = assessment.tool
    # 1. hard deny
    if any(fnmatch(tool, p) or fnmatch(assessment.grant_tool, p) for p in config.deny_tools):
        return PolicyResult("deny", ("deny_tool",))
    if assessment.command_text:
        for text in deny_texts(assessment.command_text):
            for code, pattern in config.deny_patterns:
                if re.search(pattern, text):
                    return PolicyResult("deny", ("deny_pattern:" + code,))
    decision: Decision | None = None
    reasons: list[str] = []
    from_rule = False
    # 2. explicit rules
    for rule in config.rules:
        if _rule_matches(rule, assessment, args):
            if rule.action == "deny":
                return PolicyResult("deny", ("rule:" + rule.code,))
            decision, from_rule = rule.action, True
            reasons.append("rule:" + rule.code)
            break
    # 3. per-tool overrides
    if decision is None:
        if any(fnmatch(tool, p) for p in config.always_allow_tools):
            decision = "allow"
            reasons.append("always_allow")
        elif any(fnmatch(tool, p) for p in config.always_ask_tools):
            decision = "ask"
            reasons.append("always_ask")
    # 4. risk x mode
    if decision is None:
        if config.mode == "auto":
            decision = "allow"
        elif config.mode == "strict":
            decision = "ask"
        else:
            decision = "allow" if assessment.risk == "read" else "ask"
        reasons.append(f"risk:{assessment.risk}:mode:{config.mode}")
    # 5. taint can only escalate
    tainted_ask = False
    if (
        config.taint_tracking
        and tainted
        and assessment.egress
        and not assessment.egress_configured
        and not host_allowed(assessment.egress_target, config.egress_allowlist)
    ):
        decision, tainted_ask = "ask", True
        reasons.append("tainted_egress")
    # 6. warnings are never waved through except by an explicit rule
    if assessment.warnings:
        if decision == "allow" and not from_rule:
            decision = "ask"
        reasons.extend("warning:" + w for w in assessment.warnings)
    # 7. 花钱下限：钱在任何 mode 下都不许「直接放行」。
    #    这一步**不受 mode 影响、也不受显式规则豁免**（规则可以更严，但不能把花钱变成 allow）：
    #    花钱请求最少是 ask；是否放行只能由 Sir 逐次批复（见 check()：payment_floor 时 grant 不生效）。
    payment_floor = is_payment_call(assessment, args)
    if payment_floor:
        if decision == "allow":
            decision = "ask"
        reasons.append("payment_floor")
    # 8. 三类亲批（P2 §4.7 / A-R3-3.3）：花钱 / 不可逆删除命中即
    #    ①判定强制 ask —— 与 payment_floor 同级的下限，grant、always_allow、规则 allow 都不得越过；
    #    ②在 decision_inbox 开一张等 Sir 亲批的卡。
    #    开关 off（默认）时不分类、不开卡、判定逐字不变；失败绝不影响上面的判定（铁律 7）。
    sir_confirm_floor = False
    if confirm_policy_active():
        if _sir_class_for_tool_call(assessment, args) in ("spend", "irreversible_delete"):
            sir_confirm_floor = True
            if decision == "allow":
                decision = "ask"
            reasons.append("sir_confirm_floor")
    elif _confirm_shadow():
        # 影子期：记录“本会拦截/开卡”，但绝不改变判定、绝不开卡（观察不打扰）。
        try:
            import mode_flags as _mf

            _cls = _sir_class_for_tool_call(assessment, args)
            if _cls in ("spend", "irreversible_delete"):
                _mf.shadow_record(root if root is not None else Path("."), "confirm_policy",
                                  {"tool": assessment.tool, "sir_class": _cls,
                                   "would_decision": "ask" if decision == "allow" else decision})
        except Exception:  # noqa: BLE001
            pass
    _open_sir_confirm_for_tool_call(root, assessment, args)
    return PolicyResult(decision, tuple(reasons), tainted_ask, from_rule, payment_floor,
                        sir_confirm_floor)


def confirm_policy_active() -> bool:
    """三类亲批开关是否真正开启（``JARVIS_CONFIRM_POLICY_MODE == on``）。

    注意：只有 **on** 才真正把判定强制降为 ask 并开卡；**shadow 不得拦截/开卡**
    （灰度观察不能改变对外行为，只能在影子目录留痕），off 完全不动作。
    """
    try:
        import mode_flags

        return mode_flags.mode("JARVIS_CONFIRM_POLICY_MODE") == "on"
    except Exception:  # noqa: BLE001 - 开关读不到按 off（不误拦）
        return False


def _confirm_shadow() -> bool:
    try:
        import mode_flags

        return mode_flags.mode("JARVIS_CONFIRM_POLICY_MODE") == "shadow"
    except Exception:  # noqa: BLE001
        return False


def _sir_class_for_tool_call(assessment: Assessment, args: Mapping[str, Any]) -> str | None:
    """把一次工具调用交给 ``confirm_policy.classify`` 判类（spend / irreversible_delete）。"""
    try:
        import confirm_policy
    except Exception:  # noqa: BLE001 - 分类器缺失按不误拦处理
        return None
    action = {
        "kind": "tool_call",
        "tool": assessment.tool,
        "args": dict(args),
        "risk": assessment.risk,
        # confirm_policy 的删除判据依赖调用方如实给出这几项（缺省按未标 git/未先入回收站处理）；
        # 命令类删除靠 assessment.warnings 里的 deletes_* 信号认（A-R3-3.3）。
        "git_tracked": args.get("git_tracked"),
        "moved_to_trash": args.get("moved_to_trash"),
        "signals": list(assessment.warnings),
    }
    try:
        return confirm_policy.classify(action)
    except Exception:  # noqa: BLE001 - 判定失败按「不误拦」处理
        return None


def _open_sir_confirm_for_tool_call(
    root: Path | str | None, assessment: Assessment, args: Mapping[str, Any]
) -> None:
    """命中 spend / irreversible_delete 时在 session.db 开一张等 Sir 亲批的卡。

    只在 ``JARVIS_CONFIRM_POLICY_MODE == on`` 时开卡；shadow 不开卡、只在影子目录留痕；off 不动作。
    所有异常吞掉，绝不影响判定。
    """
    try:
        import mode_flags

        mode = mode_flags.mode("JARVIS_CONFIRM_POLICY_MODE")
    except Exception:  # noqa: BLE001
        return
    if mode != "on":
        return
    sir_class = _sir_class_for_tool_call(assessment, args)
    if sir_class not in ("spend", "irreversible_delete"):
        return
    try:
        import decision_inbox

        source_ref = _digest({"tool": assessment.tool, "args": dict(args), "class": sir_class})[:32]
        if sir_class == "spend":
            title, question = "花钱调用待亲批", f"工具 {assessment.tool} 命中花钱判据，须你逐次批复后才执行。"
        else:
            title, question = "不可逆删除待亲批", f"工具 {assessment.tool} 命中不可逆删除判据，须你亲批后才执行。"
        decision_inbox.open_item(
            root,
            source_kind=sir_class,
            source_ref=source_ref,
            title=title,
            question=question,
            sir_class=sir_class,
            urgency="high",
            already_gated=True,
        )
    except Exception:  # noqa: BLE001 - 开卡失败不影响主判定
        return



#: 花钱判据用到的键名（刻意宽松：宁可多问一次，也不能让钱悄悄走掉）
_PAYMENT_TOOL_WORDS = ("spend", "pay", "checkout", "transfer", "purchase")
_PAYMENT_AMOUNT_KEYS = frozenset({"amount", "amount_cents", "total", "total_cents", "price", "price_cents"})
_PAYMENT_PAYEE_KEYS = frozenset({"payee", "payee_display", "merchant", "recipient"})


#: 嵌套参数扫描深度上限（审计 B2 finding 34：金额和收款方藏在嵌套对象里）。
#: 参数扫描的**节点预算**（不是深度）：深度上限会让"再深一层就放行"，属失败放行式识别
#: （复审 finding 1）。改为显式栈遍历 + 节点预算，扫不完一律按花钱处理。
_PAYMENT_SCAN_NODES = 5000


def _scan_payment_args(node: object) -> bool:
    """金额与收款方**出现在同一棵树的不同节点**也要认（复审 finding 2）。"""

    amount = payee = False
    stack: list[object] = [node]
    visited = 0
    while stack:
        current = stack.pop()
        visited += 1
        if visited > _PAYMENT_SCAN_NODES:
            return True  # 扫不完 = 不能断言"不花钱" → fail-closed
        if isinstance(current, Mapping):
            keys = {str(key).casefold() for key in current}
            if keys & _PAYMENT_AMOUNT_KEYS:
                amount = True
            if keys & _PAYMENT_PAYEE_KEYS:
                payee = True
            if amount and payee:
                return True
            pending = list(current.values())
            room = _PAYMENT_SCAN_NODES - visited - len(stack)
            if len(pending) > room:
                # 复审 b2e-9/13：一次性把超宽容器全压栈，会在预算生效前先把内存吃掉。
                # 装不下就当"扫不完" → fail-closed（宁可多问一次）。
                return True
            stack.extend(pending)
        elif isinstance(current, (list, tuple, set, frozenset)):
            room = _PAYMENT_SCAN_NODES - visited - len(stack)
            if len(current) > room:
                return True
            stack.extend(current)
    return amount and payee


def is_payment_call(assessment: Assessment, args: Mapping[str, Any]) -> bool:
    """这次调用是不是「花钱」。

    三条任一命中即算（宁可多问一次）：
    1. 调用方显式声明 ``risk="spend"``（RISKS 里就有这一档）；
    2. 工具名带 spend/pay/checkout/transfer/purchase；
    3. 参数里同时有金额类键与收款方类键。
    """
    if assessment.risk == "spend":
        return True
    # 原来用子串匹配：``payload_inspect`` 里的 "pay" 会被误判成花钱，白白多问一次。
    # 改成与工具识别同一套边界+驼峰规则，既不漏 purchaseItem，也不冤 payload。
    if _is_spend_text(assessment.tool):
        return True
    return _scan_payment_args(args)


def grant_options(assessment: Assessment, result: PolicyResult) -> list[str]:
    """Scopes Sir may choose. Warnings and taint: only ``once``.

    A command whose program list could not be determined (``nohup curl ...``,
    ``exec ...``) has no target to bind a standing grant to; such a grant would
    silently cover every later command in the conversation, so it is ``once``.
    """
    if (assessment.warnings or result.tainted_ask or result.payment_floor
            or result.sir_confirm_floor):
        return ["once"]
    if assessment.egress and assessment.egress_target is None:
        return ["once"]
    if assessment.target is None:
        # No target means the grant key degenerates to the bare tool name, which
        # _match treats as "any call of this tool". For a write-risk tool such as
        # apply_patch (whose target is unknown because the patch was not parsed)
        # one "conversation" approval would then silently cover every later patch
        # in the session. Only ``once`` is offered without a target.
        return ["once"]
    return list(SCOPES)


def normalize_scope(scope: str | None) -> str:
    return scope if scope in SCOPES else "once"


# ---------------------------------------------------------------- private files


def _now_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="milliseconds")


def _private_dir(path: Path) -> None:
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    info = os.lstat(path)
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise PolicyError("policy_state_not_private")


_logger = logging.getLogger(__name__)


def _read_private(path: Path) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise PolicyError("policy_state_unreadable") from None
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_size > MAX_STATE_FILE
        ):
            raise PolicyError("policy_state_not_private")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return stream.read(MAX_STATE_FILE + 1)
    finally:
        os.close(fd)


def _write_private(path: Path, value: Any) -> None:
    _write_private_bytes(
        path, json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1).encode()
    )


def _write_private_bytes(path: Path, body: bytes) -> None:
    temporary = path.with_name("." + path.name + "." + uuid.uuid4().hex)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(body)
            stream.flush()
            os.fsync(fd)
        os.replace(temporary, path)
    finally:
        os.close(fd)
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


#: 单条结果里所有字符串合计的字符预算（复审 b2e-15）。
#: 只限单串长度是不够的：一万个短字符串照样能把状态文件撑过 MAX_STATE_FILE，
#: 一旦超了 `_read_private` 就拒读整个门。
MAX_OUTCOME_TOTAL = 32_000
#: 容器元素上限（同上）。
MAX_OUTCOME_ITEMS = 200
_OVERFLOW_MARK = "...[truncated]"


def _bounded_outcome(value: Any, limit: int = MAX_OUTCOME_STRING,
                     _budget: list[int] | None = None) -> Any:
    """Redact-then-truncate every string in a stored outcome (cf. router _bound_result).

    A 9 MB stdout must not be persisted verbatim: one oversized record used to
    push the file past MAX_STATE_FILE and make the whole gate unreadable.

    现在除了单串上限，还有**总量预算**（`MAX_OUTCOME_TOTAL`）与**元素上限**
    （`MAX_OUTCOME_ITEMS`）——只限单串会被"大量短字符串"绕过（复审 b2e-15）。
    """
    if _budget is None:
        _budget = [MAX_OUTCOME_TOTAL]
    if isinstance(value, str):
        if _budget[0] <= 0:
            return _OVERFLOW_MARK
        text = subprocess_env.redact_text(value, subprocess_env.known_credential_values())
        room = min(limit, _budget[0])
        if len(text) <= room:
            _budget[0] -= len(text)
            return text
        _budget[0] -= room
        return text[:room] + f"...[+{len(text) - room}]"
    # 复审 b2e-17：字典**键**同样是字符串，凭据藏在键里也要脱敏限长。
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for index, (key, item) in enumerate(cast(dict[Any, Any], value).items()):
            if index >= MAX_OUTCOME_ITEMS or _budget[0] <= 0:
                out[_OVERFLOW_MARK] = f"+{len(value) - index} more"
                break
            safe_key = key if not isinstance(key, str) else _bounded_outcome(key, limit, _budget)
            out[safe_key] = _bounded_outcome(item, limit, _budget)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        # 复审 b2o-31：tuple/set 也是 JSON 能序列化的容器，原来原样返回 →
        # 里面的凭据字符串绕过脱敏与长度预算。
        seq = list(cast(Any, value))
        kept = [_bounded_outcome(item, limit, _budget)
                for item in seq[:MAX_OUTCOME_ITEMS]]
        if isinstance(value, tuple):
            return tuple(kept)
        if isinstance(value, (set, frozenset)):
            try:
                return type(value)(kept)
            except TypeError:
                return kept
        if isinstance(value, list) and False:
            pass
        if len(seq) > MAX_OUTCOME_ITEMS:
            kept.append(f"{_OVERFLOW_MARK} +{len(seq) - MAX_OUTCOME_ITEMS} more")
        return kept
    return value


def _load_json(path: Path, default: Any) -> Any:
    raw = _read_private(path)
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        # 复审 b2e-16：过深嵌套会抛 RecursionError，只捕 ValueError 会让它越过
        # 约定的 policy_state_corrupt 路径，整条审批门直接炸。
        raise PolicyError("policy_state_corrupt") from None


def _record_fields_usable(record: Mapping[str, Any]) -> bool:
    """审批记录里后续会被直接使用的字段是否可用（复审 b2e-19）。"""

    def _finite(value: object) -> bool:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        return value == value and abs(float(value)) != float("inf")

    for key in ("expires_at", "created_at"):
        if key in record and record[key] is not None:
            try:
                ok = _finite(record[key])
            except (OverflowError, ValueError, TypeError):
                # 复审 b2g-49：JSON 能表示几百位整数，float() 会抛 OverflowError。
                return False
            if not ok:
                return False
    tool = record.get("tool")
    if tool is not None and not isinstance(tool, str):
        return False
    if len(str(record.get("tool") or "")) > 200:
        return False
    return True


def _redacted(value: Any, limit: int = _PREVIEW) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = subprocess_env.redact_text(text, subprocess_env.known_credential_values())
    return text if len(text) <= limit else text[:limit] + f"...[+{len(text) - limit}]"


# The audit trail records *what happened*, never *what was seen*: a read of a
# medical record or a key store must not leave its body in approvals/audit.jsonl.
# Only these metadata fields describe a result, plus -- for a warned command or
# write -- a short preview of the command line / path the call itself named.
_AUDIT_PREVIEW_LIMIT = 120
_AUDIT_PREVIEW_TOOLS = frozenset(
    {"write_file", "edit_file", "delete_file", "apply_patch", "pip_install"}
)


def _result_fingerprint(
    result: Any,
    *,
    truncated: bool = False,
    original_bytes: int | None = None,
) -> dict[str, Any]:
    """Size, shape and digest of an executed result; never a byte of its body.

    ``truncated`` / ``original_bytes`` let the caller report what happened
    *before* the result reached this point (the router bounds every reply), so
    the record does not claim a shortened result was complete.
    """
    empty: dict[str, Any] = {
        "result_sha256": None,
        "result_bytes": 0,
        "result_lines": 0,
        "result_truncated": bool(truncated),
        "result_original_bytes": original_bytes,
    }
    if result is None:
        return empty
    try:
        body = json.dumps(result, ensure_ascii=False, sort_keys=True, default=str).encode()
    except (TypeError, ValueError):
        return {**empty, "result_unserialisable": True}
    if isinstance(result, str):
        leaves = [result]
        lines = len(result.splitlines())
    else:
        leaves = _string_leaves(result)
        # Approximate: how much multi-line text the result carried, without
        # keeping any of it. A structured result's own keys are not text.
        lines = sum(leaf.count("\n") for leaf in leaves)
    return {
        "result_sha256": hashlib.sha256(body).hexdigest(),
        "result_bytes": len(body),
        "result_lines": lines,
        "result_truncated": bool(truncated)
        or any(len(leaf) > MAX_OUTCOME_STRING for leaf in leaves),
        "result_original_bytes": original_bytes if truncated else len(body),
    }


def _audit_preview(assessment: Assessment) -> str | None:
    """A warned command line, or a warned write's target path -- and nothing else.

    Tools that *return* file or system content (read_file, search, git_*,
    mcp_*, ...) never contribute a preview, whatever their warnings: their
    result is exactly what must stay out of the audit trail.
    """
    if not assessment.warnings:
        return None
    if assessment.tool in _COMMAND_TOOLS:
        text = assessment.command_text
    elif assessment.tool in _AUDIT_PREVIEW_TOOLS:
        text = assessment.target or ""
    else:
        return None
    text = subprocess_env.redact_text(
        text.strip(), subprocess_env.known_credential_values()
    )
    if not text:
        return None
    if len(text) <= _AUDIT_PREVIEW_LIMIT:
        return text
    keep = _AUDIT_PREVIEW_LIMIT - len("...")
    return text[:keep] + "..."


def _digest(value: Any) -> str:
    body = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


def policy_digest(config: PolicyConfig) -> str:
    """Digest of everything that decides a call; a change invalidates pending asks."""
    return _digest(
        {
            "mode": config.mode,
            "deny_tools": list(config.deny_tools),
            "always_allow_tools": list(config.always_allow_tools),
            "always_ask_tools": list(config.always_ask_tools),
            "rules": [
                {
                    "tool": rule.tool,
                    "action": rule.action,
                    "match": [list(item) for item in rule.match],
                    "executor": rule.executor,
                    "code": rule.code,
                }
                for rule in config.rules
            ],
            "deny_patterns": [list(item) for item in config.deny_patterns],
            "egress_allowlist": list(config.egress_allowlist),
            "taint_tracking": config.taint_tracking,
        }
    )


class AuditLog:
    """Append-only JSONL with size rotation; 0600; never stores raw args or secrets."""

    def __init__(self, path: Path, *, max_bytes: int = 1_048_576, keep: int = 3) -> None:
        self.path = path
        self.max_bytes = max_bytes
        self.keep = keep
        self._lock = threading.Lock()

    def record(self, event: str, **fields: Any) -> dict[str, Any]:
        entry: dict[str, Any] = {"ts": _now_iso(time.time()), "event": event, **fields}
        line = json.dumps(entry, ensure_ascii=False, sort_keys=True, default=str)
        line = subprocess_env.redact_text(line, subprocess_env.known_credential_values())
        with self._lock:
            lock = os.open(
                self.path.with_name(".audit.lock"),
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                0o600,
            )
            try:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self._rotate()
                fd = os.open(
                    # 复审 b2g-50：O_NOFOLLOW 只挡符号链接，同属主的 FIFO 会在这里
                    # 无限阻塞且已持有审计锁。加 O_NONBLOCK，写不了就是 OSError。
                    self.path,
                    os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                    0o600,
                )
                try:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode):
                        # FIFO/设备文件不是审计日志（复审 b2g-50）
                        raise PolicyError("audit_not_regular_file")
                    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
                        raise PolicyError("audit_not_private")
                    # 复审 B2 finding 37：os.write 一次写不一定写全，且不落盘就返回"审计成功"。
                    # 现在循环写到写完（短写不算成功），并 fsync 到磁盘之后再算记账。
                    payload = (line + "\n").encode("utf-8")
                    written = 0
                    while written < len(payload):
                        chunk = os.write(fd, payload[written:])
                        if chunk <= 0:
                            raise PolicyError("audit_short_write")
                        written += chunk
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                os.close(lock)
        return entry

    def _rotate(self) -> None:
        try:
            size = os.lstat(self.path).st_size
        except FileNotFoundError:
            return
        if size < self.max_bytes:
            return
        for index in range(self.keep - 1, 0, -1):
            older = self.path.with_name(f"{self.path.name}.{index}")
            if older.exists():
                os.replace(older, self.path.with_name(f"{self.path.name}.{index + 1}"))
        os.replace(self.path, self.path.with_name(self.path.name + ".1"))
        dropped = self.path.with_name(f"{self.path.name}.{self.keep + 1}")
        if dropped.exists():
            os.unlink(dropped)

    def tail(self, count: int = 50) -> list[dict[str, Any]]:
        raw = _read_private(self.path)
        if raw is None:
            return []
        out: list[dict[str, Any]] = []
        for line in raw.decode().splitlines()[-count:]:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out


# ---------------------------------------------------------------- the gate


@dataclass(frozen=True)
class Verdict:
    decision: Decision
    reasons: tuple[str, ...]
    assessment: Assessment
    conversation_id: str | None
    grant_key: str
    scope: str | None = None
    approval: dict[str, Any] | None = None


@dataclass(frozen=True)
class Claim:
    """Result of an approval: ``execute`` exactly once, or why not."""

    kind: Literal[
        "execute", "replay", "unknown", "rejected", "expired", "missing", "policy_changed"
    ]
    record: dict[str, Any] | None
    scope: str | None = None


_PUBLIC_FIELDS = (
    "approval_id",
    "state",
    "tool",
    "target",
    "risk",
    "warnings",
    "reasons",
    "grant_key",
    "grant_options",
    "executor",
    "conversation_id",
    "created_at",
    "expires_at",
    "args_sha256",
    "args_preview",
    "egress",
    "egress_target",
    "reads_private",
    "tainted",
)


def public_view(record: Mapping[str, Any]) -> dict[str, Any]:
    """Machine-readable approval summary (no raw args, no human-facing wording)."""
    view = {key: record.get(key) for key in _PUBLIC_FIELDS}
    view["created_at"] = _now_iso(float(record["created_at"]))
    view["expires_at"] = _now_iso(float(record["expires_at"]))
    if record.get("decision"):
        view["decision"] = dict(record["decision"])
    if record.get("outcome") is not None:
        outcome = cast(dict[str, Any], record["outcome"])
        view["outcome_status"] = outcome.get("status")
    return view


class ToolPolicy:
    """Durable gate state: config, grants, taint, pending approvals and audit."""

    def __init__(
        self,
        state_dir: Path,
        *,
        config: PolicyConfig | None = None,
        config_path: Path | None = None,
        clock: Callable[[], float] = time.time,
        audit_max_bytes: int = 1_048_576,
        audit_keep: int = 3,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.config_path = config_path
        self._config = config
        self.clock = clock
        self._audit_max_bytes = audit_max_bytes
        self._audit_keep = audit_keep
        self._audit: AuditLog | None = None
        self._local = threading.local()

    @classmethod
    def for_data_root(cls, data_root: Path, **kwargs: Any) -> ToolPolicy:
        root = Path(data_root)
        return cls(root / "approvals", config_path=root / "tool_policy.json", **kwargs)

    # ------------------------------------------------------------ storage
    def _ready(self) -> None:
        import product_home

        try:
            product_home.safe_absolute(self.state_dir)
        except ValueError:
            raise PolicyError("policy_state_path_invalid") from None
        if not self.state_dir.parent.exists():
            os.makedirs(self.state_dir.parent, mode=0o700, exist_ok=True)
        _private_dir(self.state_dir)
        _private_dir(self.state_dir / "requests")

    @property
    def audit(self) -> AuditLog:
        if self._audit is None:
            self._ready()
            self._audit = AuditLog(
                self.state_dir / "audit.jsonl",
                max_bytes=self._audit_max_bytes,
                keep=self._audit_keep,
            )
        return self._audit

    @contextmanager
    def _locked(self) -> Generator[None, None, None]:
        depth = getattr(self._local, "depth", 0)
        if depth:
            self._local.depth = depth + 1
            try:
                yield
            finally:
                self._local.depth -= 1
            return
        self._ready()
        lock = os.open(self.state_dir / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._local.depth = 1
            try:
                yield
            finally:
                self._local.depth = 0
        finally:
            os.close(lock)

    def config(self) -> PolicyConfig:
        if self._config is not None:
            return self._config
        if self.config_path is None:
            return PolicyConfig.default()
        raw = _read_private(self.config_path)
        if raw is None:
            if not self.config_path.parent.exists():
                os.makedirs(self.config_path.parent, mode=0o700, exist_ok=True)
            try:
                _write_private_exclusive(self.config_path, default_config_mapping())
            except FileExistsError:
                pass
            raw = _read_private(self.config_path)
            if raw is None:
                raise PolicyError("policy_config_unavailable")
        try:
            data = json.loads(raw)
        except ValueError:
            raise PolicyError("invalid_policy_config") from None
        if not isinstance(data, dict):
            raise PolicyError("invalid_policy_config")
        return PolicyConfig.from_mapping(cast(dict[str, Any], data))

    def _grants(self) -> list[dict[str, Any]]:
        value = _load_json(self.state_dir / "grants.json", {"version": 1, "grants": []})
        grants: Any = cast(dict[str, Any], value).get("grants") if isinstance(value, dict) else None
        # 复审 b2g-51/b2h-38：只验外层是列表不够——`grants=[null]` 会在 g.get 处抛
        # AttributeError，`expires_at` 非法也会抛 ValueError，单条坏授权能阻断整个加载。
        cleaned: list[dict[str, Any]] = []
        for entry in grants if isinstance(grants, list) else []:
            if not isinstance(entry, dict):
                continue
            expires = entry.get("expires_at")
            if expires is not None:
                try:
                    number = float(expires)
                except (TypeError, ValueError, OverflowError):
                    continue
                if number != number or abs(number) == float("inf"):
                    continue
            cleaned.append(entry)
        grants = cleaned
        if not isinstance(grants, list):
            raise PolicyError("policy_state_corrupt")
        now = self.clock()
        return [
            g
            for g in cast(list[dict[str, Any]], grants)
            if g.get("expires_at") is None or now < float(g["expires_at"])
        ]

    def _save_grants(self, grants: list[dict[str, Any]]) -> None:
        _write_private(self.state_dir / "grants.json", {"version": 1, "grants": grants})

    def _taint(self) -> dict[str, float]:
        value = _load_json(self.state_dir / "taint.json", {})
        if not isinstance(value, dict):
            raise PolicyError("policy_state_corrupt")
        converted: dict[str, float] = {}
        for key, item in cast(dict[str, Any], value).items():
            try:
                number = float(item)
            except (TypeError, ValueError, OverflowError):
                # 复审 b2i-31：taint.json 里出现 null/字符串/对象不该炸掉整条策略门，
                # 但也**不能当"没污点"**——按最坏情况记成永不过期。
                converted[str(key)] = float("inf")
                continue
            converted[str(key)] = (
                number if number == number and abs(number) != float("inf")
                else float("inf"))
        return converted

    def _record_path(self, approval_id: str) -> Path:
        if type(approval_id) is not str or not _APPROVAL_ID.fullmatch(approval_id):
            raise PolicyError("invalid_approval_id")
        return self.state_dir / "requests" / (approval_id + ".json")

    def _load_record(self, approval_id: str) -> dict[str, Any] | None:
        path = self._record_path(approval_id)  # invalid ids still raise
        try:
            value = _load_json(path, None)
        except PolicyError as exc:
            # One unreadable/oversized record must not disable every later
            # decision: isolate it and keep the gate usable.
            self._quarantine(approval_id, str(exc))
            return None
        if value is None:
            return None
        if not isinstance(value, dict):
            self._quarantine(approval_id, "policy_state_corrupt")
            return None
        record = cast(dict[str, Any], value)
        if record.get("approval_id") != approval_id or record.get("state") not in STATES:
            self._quarantine(approval_id, "policy_state_corrupt")
            return None
        # 复审 b2e-19：只校验 approval_id/state 不够——后续要直接用 expires_at/created_at/tool，
        # 缺字段或不是有限数值会在过期/展示时抛异常，单条坏记录仍能阻断整批处理。
        if not _record_fields_usable(record):
            self._quarantine(approval_id, "policy_state_corrupt")
            return None
        return record

    def _quarantine(self, approval_id: str, reason: str) -> None:
        """Move a damaged record aside and warn; the gate keeps working."""
        if type(approval_id) is not str or not _APPROVAL_ID.fullmatch(approval_id):
            return
        path = self._record_path(approval_id)
        target = path.with_name(".quarantined-" + approval_id + "-" + uuid.uuid4().hex)
        try:
            os.replace(path, target)
        except OSError as exc:  # noqa: BLE001
            # 复审 b2g-52：移动失败就等于坏记录仍留在 requests 里，必须留下痕迹。
            _logger.warning("approval_quarantine_failed approval_id=%s error=%s",
                            approval_id, type(exc).__name__)
            return
        try:
            self.audit.record(
                "approval_quarantined", approval_id=approval_id, reason=reason[:120]
            )
        except Exception as exc:  # noqa: BLE001
            # 复审 b2e-20：记录已被移出 requests，如果连隔离审计都写不进去，
            # 调用方必须知道"这次隔离没有留痕"，不能静默吞掉。
            _logger.warning("approval_quarantine_unaudited reason=%s error=%s",
                            reason[:40], type(exc).__name__)

    def _save_record(self, record: dict[str, Any]) -> None:
        path = self._record_path(record["approval_id"])
        body = json.dumps(record, ensure_ascii=False, sort_keys=True, indent=1).encode()
        if len(body) > MAX_RECORD_BYTES:
            # Never let one record grow the gate's state past its read limit.
            outcome = record.get("outcome")
            record["outcome"] = _compact_outcome(outcome)
            record["outcome_truncated"] = True
            body = json.dumps(record, ensure_ascii=False, sort_keys=True, indent=1).encode()
            if len(body) > MAX_RECORD_BYTES:
                raise PolicyError("policy_record_too_large")
        _write_private_bytes(path, body)

    def _all_records(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        directory = self.state_dir / "requests"
        for name in sorted(os.listdir(directory)):
            if name.endswith(".json") and _APPROVAL_ID.fullmatch(name[:-5]):
                record = self._load_record(name[:-5])
                if record is not None:
                    out.append(record)
        return out

    def _expire(self, record: dict[str, Any], now: float) -> bool:
        if record["state"] == "pending" and now >= float(record["expires_at"]):
            record["state"] = "expired"
            self._save_record(record)
            self.audit.record(
                "approval_expired",
                approval_id=record["approval_id"],
                tool=record["tool"],
                target=record["target"],
                grant_key=record["grant_key"],
                executor=record["executor"],
            )
            return True
        return False

    def _prune(self, records: list[dict[str, Any]], now: float) -> None:
        terminal = [r for r in records if r["state"] in {"executed", "rejected", "expired"}]
        terminal.sort(key=lambda r: float(r["created_at"]))
        excess = max(0, len(records) - MAX_RECORDS)
        for index, record in enumerate(terminal):
            if index < excess or now - float(record["created_at"]) > TERMINAL_RETENTION:
                try:
                    os.unlink(self._record_path(record["approval_id"]))
                except FileNotFoundError:
                    pass

    # ------------------------------------------------------------ grants
    @staticmethod
    def _active(grant: Mapping[str, Any], now: float, conversation_id: str | None) -> bool:
        if grant.get("expires_at") is not None and now >= float(grant["expires_at"]):
            return False
        if grant.get("scope") == "conversation":
            return conversation_id is not None and grant.get("conversation_id") == conversation_id
        return True

    def _match(
        self, assessment: Assessment, conversation_id: str | None, grants: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        now = self.clock()

        def exact(key: str) -> dict[str, Any] | None:
            for grant in grants:
                # A target-less grant on a command tool is a bare ``execute``
                # key covering every later command: never match one.
                if grant.get("target") is None and _is_command_tool(
                    str(grant.get("tool") or "")
                ):
                    continue
                if grant.get("key") == key and self._active(grant, now, conversation_id):
                    return grant
            return None

        found = exact(assessment.grant_key)
        if found is not None or assessment.target is None:
            # No target means no binding: a bare ``tool`` key would cover every
            # later target-less call, so it is never used as a fallback.
            return found
        found = exact(assessment.grant_tool)
        if found is not None:
            return found
        if assessment.multi_target:
            parts = [p for p in assessment.target.split(",") if p]
            if len(parts) > 1:
                covered = [exact(grant_key(assessment.grant_tool, p)) for p in parts]
                if all(covered):
                    return covered[0]
        return None

    def add_grant(
        self,
        tool: str,
        target: str | None,
        scope: str,
        *,
        conversation_id: str | None = None,
        multi_target: bool = False,
    ) -> list[dict[str, Any]]:
        scope = normalize_scope(scope)
        if scope == "once" or (scope == "conversation" and not conversation_id):
            return []
        if target is None:
            # A bare ``tool`` key would match every later target-less call of the
            # tool (see _match), so it can never stand for "this specific action":
            # never persist one, whatever the tool's risk class.
            return []
        now = self.clock()
        targets: list[str | None] = (
            [p for p in target.split(",") if p] if target and multi_target else [target]
        )
        added: list[dict[str, Any]] = []
        with self._locked():
            grants = self._grants()
            for item in targets:
                grant: dict[str, Any] = {
                    "key": grant_key(tool, item),
                    "tool": tool,
                    "target": item,
                    "scope": scope,
                    "granted_at": now,
                    # Conversation grants also carry a hard expiry: the task may
                    # never call end_conversation (crash, abandoned run).
                    "expires_at": (
                        now + DAY if scope in {"24h", "conversation"} else None
                    ),
                    "conversation_id": conversation_id if scope == "conversation" else None,
                }
                grants = [
                    g
                    for g in grants
                    if not (
                        g.get("key") == grant["key"]
                        and g.get("conversation_id") == grant["conversation_id"]
                    )
                ]
                grants.append(grant)
                added.append(grant)
            self._save_grants(grants)
        for grant in added:
            self.audit.record(
                "grant_added",
                grant_key=grant["key"],
                scope=scope,
                conversation_id=grant["conversation_id"],
            )
        return added

    def grants(self) -> list[dict[str, Any]]:
        with self._locked():
            grants = self._grants()
        return [
            {
                **g,
                "granted_at": _now_iso(float(g["granted_at"])),
                "expires_at": _now_iso(float(g["expires_at"])) if g.get("expires_at") else None,
            }
            for g in grants
        ]

    def revoke(self, key: str) -> bool:
        with self._locked():
            grants = self._grants()
            kept = [g for g in grants if g.get("key") != key]
            changed = len(kept) != len(grants)
            if changed:
                self._save_grants(kept)
        self.audit.record("grant_revoked", grant_key=key, revoked=changed)
        return changed

    def end_conversation(self, conversation_id: str) -> None:
        """Drop conversation grants and taint for a finished task (best effort).

        Conversation grants additionally carry a 24h expiry, so a task that
        crashes before this call still cannot leave a standing grant forever.
        """
        with self._locked():
            grants = self._grants()
            self._save_grants(
                [
                    g
                    for g in grants
                    if not (
                        g.get("scope") == "conversation"
                        and g.get("conversation_id") == conversation_id
                    )
                ]
            )
            taint = self._taint()
            taint.pop(conversation_id, None)
            _write_private(self.state_dir / "taint.json", taint)

    # ------------------------------------------------------------ taint
    def tainted(self, conversation_id: str | None) -> bool:
        with self._locked():
            return (conversation_id or "") in self._taint()

    def mark_tainted(self, conversation_id: str | None) -> None:
        with self._locked():
            taint = self._taint()
            now = self.clock()
            taint = {k: v for k, v in taint.items() if now - v < TERMINAL_RETENTION}
            taint[conversation_id or ""] = now
            _write_private(self.state_dir / "taint.json", taint)

    # ------------------------------------------------------------ decide
    def check(
        self,
        tool: str,
        args: Mapping[str, Any],
        *,
        risk: str | None,
        conversation_id: str | None = None,
        executor: str = "local",
        context: Mapping[str, Any] | None = None,
    ) -> Verdict:
        """Decide one call. ``ask`` persists a pending approval; nothing executes here."""
        started = time.monotonic()
        assessment = assess(tool, args, risk=risk, executor=executor, context=context)
        config = self.config()
        args_sha = _digest(dict(args))
        with self._locked():
            tainted = (conversation_id or "") in self._taint()
            result = evaluate(config, assessment, args, tainted=tainted,
                              root=self.state_dir.parent)
            decision: Decision = result.decision
            reasons = list(result.reasons)
            scope: str | None = None
            approval: dict[str, Any] | None = None
            if (decision == "ask" and not assessment.warnings and not result.tainted_ask
                    and not result.payment_floor and not result.sir_confirm_floor):
                grant = self._match(assessment, conversation_id, self._grants())
                if grant is not None:
                    decision, scope = "allow", str(grant["scope"])
                    reasons.append("grant:" + str(grant["key"]))
            if decision == "ask":
                approval = self._pending(
                    assessment, result, args, args_sha, conversation_id, tainted, context
                )
        self.audit.record(
            "decision",
            tool=tool,
            target=assessment.target,
            risk=assessment.risk,
            decision=decision,
            reasons=reasons,
            warnings=list(assessment.warnings),
            grant_key=assessment.grant_key,
            scope=scope,
            executor=executor,
            conversation_id=conversation_id,
            tainted=tainted,
            egress=assessment.egress,
            egress_target=assessment.egress_target,
            args_sha256=args_sha,
            approval_id=approval["approval_id"] if approval else None,
            duration_ms=round((time.monotonic() - started) * 1000, 3),
        )
        return Verdict(
            decision=decision,
            reasons=tuple(reasons),
            assessment=assessment,
            conversation_id=conversation_id,
            grant_key=assessment.grant_key,
            scope=scope,
            approval=approval,
        )

    def _pending(
        self,
        assessment: Assessment,
        result: PolicyResult,
        args: Mapping[str, Any],
        args_sha: str,
        conversation_id: str | None,
        tainted: bool,
        context: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        now = self.clock()
        ctx = dict(context or {})
        call_key = _digest(
            {
                "tool": assessment.tool,
                "args_sha256": args_sha,
                "conversation_id": conversation_id,
                "executor": assessment.executor,
                "context": ctx,
                # 复审 b2h-40：污点状态进 key——会话被标记 tainted 之后，
                # 不能再复用此前"干净"时那条 pending 记录（那等于把污点洗白）。
                # 复审 b2i-33：check() 把真实污点从污点存储读出来交给 _pending，
                # 这里必须用那个入参，不能在 assessment 上猜。
                "tainted": bool(tainted),
            }
        )
        records = self._all_records()
        current = policy_digest(self.config())
        for record in records:
            self._expire(record, now)
            if record["state"] == "pending" and record.get("call_key") == call_key:
                if record.get("policy_sha256") == current:
                    return public_view(record)  # the same call is already waiting
                # The policy moved under this pending ask: never hand Sir a
                # stale approval that claim() would refuse anyway.
                record["state"] = "rejected"
                record["decision"] = {
                    "approved": False,
                    "reason": "policy_changed",
                    "reasons": ["policy_changed"],
                    "decided_at": now,
                    "decided_by": "policy",
                }
                self._save_record(record)
                self.audit.record(
                    "approval_policy_changed",
                    approval_id=record["approval_id"],
                    tool=record["tool"],
                    target=record["target"],
                    grant_key=record["grant_key"],
                    reasons=["policy_changed"],
                    executor=record["executor"],
                )
        self._prune(records, now)
        approval_id = "apr-" + uuid.uuid4().hex
        expires = now + self.config().approval_ttl_seconds
        record: dict[str, Any] = {
            "schema_version": 1,
            "approval_id": approval_id,
            "revision": 1,
            "state": "pending",
            "created_at": now,
            "expires_at": expires,
            "tool": assessment.tool,
            "args": dict(args),
            "args_sha256": args_sha,
            "args_preview": _redacted(dict(args)),
            "target": assessment.target,
            "multi_target": assessment.multi_target,
            "risk": assessment.risk,
            "warnings": list(assessment.warnings),
            "reasons": list(result.reasons),
            "egress": assessment.egress,
            "egress_target": assessment.egress_target,
            "reads_private": assessment.reads_private,
            "tainted": tainted,
            "executor": assessment.executor,
            "grant_tool": assessment.grant_tool,
            "grant_key": assessment.grant_key,
            "grant_options": grant_options(assessment, result),
            "conversation_id": conversation_id,
            "context": ctx,
            "call_key": call_key,
            "policy_sha256": policy_digest(self.config()),
            "decision": None,
            "attempt": None,
            "outcome": None,
        }
        record["binding_sha256"] = _binding(record)
        self._save_record(record)
        self.audit.record(
            "approval_requested",
            approval_id=approval_id,
            tool=assessment.tool,
            target=assessment.target,
            risk=assessment.risk,
            warnings=list(assessment.warnings),
            grant_key=assessment.grant_key,
            grant_options=record["grant_options"],
            executor=assessment.executor,
            conversation_id=conversation_id,
            expires_at=_now_iso(expires),
        )
        return public_view(record)

    # ------------------------------------------------------------ approvals
    def get(self, approval_id: str) -> dict[str, Any] | None:
        """Full record (including args) or ``None``; expiry is applied on read."""
        with self._locked():
            record = self._load_record(approval_id)
            if record is not None:
                self._expire(record, self.clock())
            return record

    def list_pending(self, *, include_full: bool = False) -> list[dict[str, Any]]:
        now = self.clock()
        with self._locked():
            records = self._all_records()
            for record in records:
                self._expire(record, now)
        selected = [r for r in records if r["state"] == "pending"]
        if include_full:
            return sorted((copy.deepcopy(r) for r in selected), key=lambda r: r["created_at"])
        pending = [public_view(r) for r in selected]
        return sorted(pending, key=lambda r: r["created_at"])

    def claim(
        self, approval_id: str, scope: str = "once", *, decided_by: str = "operator", expected_binding_sha256: str | None = None
    ) -> Claim:
        """Approve and admit the bound call for execution at most once.

        Before admitting, the call is re-evaluated against the *current*
        policy: a tightening (new ``deny_tools``/``deny_patterns``, a new deny
        rule, a stricter mode) makes the pending approval fail closed instead
        of running under the decision that was made earlier. A pending approval
        whose recorded policy digest no longer matches is also invalidated.

        The ``executing`` state (with its attempt) is durable BEFORE the caller runs
        the effect; a record left ``executing`` without an outcome is unknown and is
        never executed again.
        """
        now = self.clock()
        config = self.config()
        invalidated: dict[str, Any] | None = None
        with self._locked():
            record = self._load_record(approval_id)
            if record is None:
                return Claim("missing", None)
            self._expire(record, now)
            if expected_binding_sha256 is not None and record.get("binding_sha256") != expected_binding_sha256:
                return Claim("policy_changed", record)
            state = record["state"]
            if state == "executed":
                return Claim("replay", record)
            if state == "executing":
                return Claim("unknown", record)
            if state in {"rejected", "expired"}:
                return Claim(cast(Literal["rejected", "expired"], state), record)
            if _digest(record["args"]) != record["args_sha256"]:
                raise PolicyError("approval_binding_mismatch")
            if record.get("binding_sha256") != _binding(record):
                if record.get("policy_sha256") is None:
                    # A record written before approvals recorded a policy
                    # digest: its seal cannot be recomputed, so fail closed
                    # with a normal invalidation instead of raising.
                    reasons = ["policy_changed"]
                else:
                    raise PolicyError("approval_binding_mismatch")
            else:
                reasons = self._policy_tightened(record, config)
            if reasons:
                record["state"] = "rejected"
                record["decision"] = {
                    "approved": False,
                    "reason": "policy_changed",
                    "reasons": reasons,
                    "decided_at": now,
                    "decided_by": str(decided_by)[:64],
                }
                self._save_record(record)
                invalidated = {"reasons": reasons}
            else:
                chosen = normalize_scope(scope)
                applied = chosen if chosen in record["grant_options"] else "once"
                record["decision"] = {
                    "approved": True,
                    "scope_requested": chosen,
                    "scope": applied,
                    "decided_at": now,
                    "decided_by": str(decided_by)[:64],
                }
                record["attempt"] = {"attempt_id": approval_id + ":1", "started_at": now}
                record["state"] = "executing"
                self._save_record(record)
        if invalidated is not None:
            self.audit.record(
                "approval_policy_changed",
                approval_id=approval_id,
                tool=record["tool"],
                target=record["target"],
                grant_key=record["grant_key"],
                reasons=invalidated["reasons"],
                executor=record["executor"],
            )
            return Claim("policy_changed", record)
        self.audit.record(
            "approval_granted",
            approval_id=approval_id,
            tool=record["tool"],
            target=record["target"],
            grant_key=record["grant_key"],
            scope=applied,
            executor=record["executor"],
            decided_by=record["decision"]["decided_by"],
        )
        if applied != "once":
            self.add_grant(
                record["grant_tool"],
                record["target"],
                applied,
                conversation_id=record["conversation_id"],
                multi_target=bool(record.get("multi_target")),
            )
        return Claim("execute", record, applied)

    def _policy_tightened(
        self, record: Mapping[str, Any], config: PolicyConfig
    ) -> list[str]:
        """Reasons the recorded ask no longer holds under ``config`` (empty = still valid).

        Both checks are applied: a digest change (any policy edit) and a full
        re-evaluation (deny always blocks, warnings/risk are recomputed).
        """
        args = cast(Mapping[str, Any], record.get("args") or {})
        try:
            assessment = assess(
                str(record["tool"]),
                args,
                risk=record.get("risk") if isinstance(record.get("risk"), str) else None,
                executor=str(record.get("executor") or "local"),
                context=cast(Mapping[str, Any], record.get("context") or {}),
            )
        except (PolicyError, KeyError, TypeError, ValueError):
            return ["policy_unassessable"]
        result = evaluate(config, assessment, args, tainted=bool(record.get("tainted")))
        if result.decision == "deny":
            return list(result.reasons) or ["deny"]
        if record.get("policy_sha256") != policy_digest(config):
            return ["policy_changed"]
        return []

    def finish(self, approval_id: str, outcome: Mapping[str, Any]) -> bool:
        """Store the executed call's (already redacted) outcome exactly once.

        Returns True when the stored outcome had to be bounded/compacted. The
        outcome is bounded like a router result before it is persisted: a
        runaway stdout must not make the record unreadable (which used to fail
        every later decision with ``policy_state_not_private``).
        """
        truncated = False
        with self._locked():
            record = self._load_record(approval_id)
            if record is None or record["state"] != "executing" or record.get("outcome"):
                raise PolicyError("approval_not_executing")
            bounded = _bounded_outcome(dict(outcome))
            truncated = bounded != dict(outcome)
            record["outcome"] = cast(dict[str, Any], bounded)
            record["state"] = "executed"
            if truncated:
                record["outcome_truncated"] = True
            try:
                self._save_record(record)
            except PolicyError:
                # Even the compact summary did not fit: keep the terminal state
                # and the status so the call still reads as done, not unknown.
                record["outcome"] = _compact_outcome(dict(outcome))
                record["outcome_truncated"] = True
                truncated = True
                self._save_record(record)
        return truncated

    def reject(self, approval_id: str, *, decided_by: str = "operator", expected_binding_sha256: str | None = None, expected_state: str | None = None) -> dict[str, Any] | None:
        now = self.clock()
        with self._locked():
            record = self._load_record(approval_id)
            if record is None:
                return None
            self._expire(record, now)
            if expected_state is not None and record["state"] != expected_state:
                raise PolicyError("approval_state_changed")
            if expected_binding_sha256 is not None and record.get("binding_sha256") != expected_binding_sha256:
                raise PolicyError("approval_binding_changed")
            if record["state"] == "pending":
                record["state"] = "rejected"
                record["decision"] = {
                    "approved": False,
                    "decided_at": now,
                    "decided_by": str(decided_by)[:64],
                }
                self._save_record(record)
                changed = True
            else:
                changed = False
        if changed:
            self.audit.record(
                "approval_rejected",
                approval_id=approval_id,
                tool=record["tool"],
                target=record["target"],
                grant_key=record["grant_key"],
                executor=record["executor"],
            )
        return public_view(record)

    def record_outcome(
        self,
        assessment: Assessment,
        *,
        status: str,
        result: Any,
        duration_ms: float,
        conversation_id: str | None,
        approval_id: str | None = None,
        scope: str | None = None,
        result_truncated: bool = False,
        result_original_bytes: int | None = None,
    ) -> None:
        """Audit an executed call and taint the conversation after a private read.

        The audit trail is metadata only: a fingerprint of the result (digest,
        bytes, lines, whether it was bounded) plus a short preview of the
        *request* when the call carried a warning and is a command or a write.
        Nothing a tool returned is ever written here, so reading a medical
        record or a key store cannot leave its body in ``approvals/audit.jsonl``.

        ``result_truncated`` / ``result_original_bytes`` come from the caller
        that already bounded the reply (see ``tool_router._bound_reply``), so a
        shortened result is never recorded as if it were complete.
        """
        if (
            status == "completed"
            and assessment.reads_private
            and self.config().taint_tracking
        ):
            self.mark_tainted(conversation_id)
        self.audit.record(
            "executed",
            tool=assessment.tool,
            target=assessment.target,
            grant_key=assessment.grant_key,
            executor=assessment.executor,
            conversation_id=conversation_id,
            approval_id=approval_id,
            scope=scope,
            status=status,
            duration_ms=round(duration_ms, 3),
            warnings=list(assessment.warnings),
            request_preview=_audit_preview(assessment),
            **_result_fingerprint(
                result, truncated=result_truncated, original_bytes=result_original_bytes
            ),
        )


def _compact_outcome(value: Any) -> dict[str, Any]:
    """Last-resort summary of an outcome that still does not fit the record cap."""
    if not isinstance(value, dict):
        return {"status": "unknown", "error": "outcome_omitted"}
    outcome = cast(dict[str, Any], value)
    compact: dict[str, Any] = {
        "ok": bool(outcome.get("ok")),
        "status": str(outcome.get("status") or "unknown")[:32],
        "result": None,
        "outcome_omitted": True,
    }
    if outcome.get("error"):
        compact["error"] = str(outcome["error"])[:120]
    return compact


def _write_private_exclusive(path: Path, value: Any) -> None:
    body = json.dumps(value, ensure_ascii=False, indent=1).encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        # 复审 b2e-23：一次 os.write 不看返回值 = 短写也当成功，留下半截 JSON。
        written = 0
        while written < len(body):
            chunk = os.write(fd, body[written:])
            if chunk <= 0:
                raise PolicyError("state_short_write")
            written += chunk
        os.fsync(fd)
    except BaseException:
        # 写失败不留残缺文件，否则后续 O_EXCL 重试会因"文件已存在"永远失败。
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        raise
    finally:
        os.close(fd)


def binding_digest(record: Mapping[str, Any]) -> str:
    """Public adapter for callers that must validate the stored policy seal."""
    return _binding(record)


def _binding(record: Mapping[str, Any]) -> str:
    """Seal what was asked (cf. src/jarvis/approval.py binding_digest)."""
    return _digest(
        {
            key: record.get(key)
            for key in (
                "approval_id",
                "tool",
                "args_sha256",
                "target",
                "risk",
                "warnings",
                "executor",
                "grant_key",
                "grant_options",
                "conversation_id",
                "context",
                "policy_sha256",
                "created_at",
                "expires_at",
            )
        }
    )


# ---------------------------------------------------------------- operator CLI


def approve_pending(
    data_dir: Path, approval_id: str, scope: str = "once", *, decided_by: str = "operator", expected_binding_sha256: str | None = None
) -> dict[str, Any]:
    """Approve one pending call and execute it exactly once via a rebuilt router.

    Shared by the operator CLI and the Sir-confirmation mail ingress so both
    execute identically; ``decided_by`` is the only difference between them.
    """
    if scope not in SCOPES:
        raise ValueError("invalid scope")
    root = Path(data_dir).expanduser()
    policy = ToolPolicy.for_data_root(root)
    record = policy.get(approval_id)
    if record is None:
        raise KeyError("approval_missing")
    from tool_router import ToolRouter

    context = cast(dict[str, Any], record.get("context") or {})
    roots = [Path(p) for p in cast(list[str], context.get("allowed_roots") or [])]
    repo = context.get("repo_root")
    router = ToolRouter(
        allowed_roots=roots,
        data_root=root,
        repo_root=Path(repo) if isinstance(repo, str) else None,
        policy=policy,
    )
    with executing_as(str(record.get("executor") or "local")):
        return router.approve(approval_id, scope, decided_by=decided_by, expected_binding_sha256=expected_binding_sha256)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:
        raise ValueError("invalid arguments")


def main(argv: Sequence[str] | None = None) -> int:
    """``list-pending`` / ``approve ID [--scope]`` / ``reject ID`` / ``revoke KEY`` / ``grants``.

    Output is JSON for machines; approving executes the bound call through a
    ToolRouter rebuilt from the recorded allowed roots, exactly once.
    """
    parser = _Parser(prog="tool_policy", allow_abbrev=False)
    parser.add_argument("--data-dir", type=Path, default=Path.home() / ".jarvis")
    sub = parser.add_subparsers(dest="action", required=True, parser_class=_Parser)
    sub.add_parser("list-pending", allow_abbrev=False)
    sub.add_parser("grants", allow_abbrev=False)
    approve = sub.add_parser("approve", allow_abbrev=False)
    approve.add_argument("approval_id")
    approve.add_argument("--scope", choices=SCOPES, default="once")
    reject = sub.add_parser("reject", allow_abbrev=False)
    reject.add_argument("approval_id")
    revoke = sub.add_parser("revoke", allow_abbrev=False)
    revoke.add_argument("grant_key")
    try:
        args = parser.parse_args(argv)
        data_dir = Path(args.data_dir).expanduser()
        policy = ToolPolicy.for_data_root(data_dir)
        output: Any
        if args.action == "list-pending":
            output = {"pending": policy.list_pending()}
        elif args.action == "grants":
            output = {"grants": policy.grants()}
        elif args.action == "revoke":
            output = {"grant_key": args.grant_key, "revoked": policy.revoke(args.grant_key)}
        elif args.action == "reject":
            # Sir 2026-11-15：审批只做在手机上——CLI 不能再拒绝（默认拒，fail-closed）。
            if not _cli_decision_allowed():
                raise PolicyError("approval_phone_only")
            view = policy.reject(args.approval_id, decided_by="cli")
            if view is None:
                raise KeyError("approval_missing")
            output = view
        else:
            if not _cli_decision_allowed():
                raise PolicyError("approval_phone_only")
            output = approve_pending(data_dir, args.approval_id, args.scope, decided_by="cli")
        print(json.dumps(output, ensure_ascii=False, sort_keys=True))
        if args.action == "approve":
            return 0 if output.get("status") == "completed" else 1
        return 0
    except (OSError, ValueError, TypeError, KeyError, PolicyError) as exc:
        print(json.dumps({"ok": False, "error": type(exc).__name__}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
