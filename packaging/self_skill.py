"""Self-written skills: draft -> static check -> sandbox test -> install -> call.

JARVIS can extend itself with new capabilities, but only through one narrow
path.  This module owns that path.  It never edits core source, never touches
``/opt/jarvis``, ``/etc/jarvis``, secrets, systemd or another skill's package:
a draft becomes a versioned skill directory plus a registry row, nothing else.

Pipeline (each stage writes a receipt; K0 journals every receipt)::

    draft --static fail--> rejected            (never installed)
    draft --high risk, no approver--> denied   (fail closed, nothing runs)
    draft --sandbox tests fail--> rejected     (never installed)
    draft --ok--> installed (v1) / upgraded (vN)
    installed --3 consecutive runtime failures--> rolled back to previous
                                                 version, or uninstalled

Guarantees, in the order they are enforced:

1. **Core files stay read-only.**  Static checks refuse any reference to the
   core tree, the registry or credential paths, and the existing skill sandbox
   (bubblewrap+seccomp / Seatbelt) denies writes outside the skill's own
   writable directory at runtime.  Names colliding with core modules are
   refused using ``self_evolution._BLOCKED_NAMES`` plus the local core list.
2. **Never pretend success.**  A draft whose tests did not run, ran zero tests,
   failed, or could not start its sandbox is never installed; the receipt says
   what failed and what to change next.
3. **Circuit breaker.**  Three consecutive failures for one skill freeze it.
   The freeze is persisted (restart-safe) and only a changed content hash may
   reopen the skill, so a retry loop cannot burn the machine.
4. **Versions and rollback.**  Every install records a SemVer version in the
   registry.  Runtime failures quarantine the active version back to the last
   usable one (or take the skill offline when there is none).
5. **Bounded growth.**  Skill count, version count, code and test sizes are
   capped by module constants.

Switch ``JARVIS_SELF_SKILL``:

``off`` (default)
    No drafting, no sandbox run, no install; the K0 handler refuses with
    ``self_skill_disabled`` so the deployed behaviour is unchanged.
``shadow``
    Draft, static checks and real sandbox tests run and are recorded; nothing
    is installed.
``on``
    Full pipeline with capability grading (see :class:`SelfSkillPipeline`).

High-risk capabilities (``NETWORK``, ``FILE_WRITE``, ``PROCESS_EXEC``,
``MODEL_CALL``) are a CEO decision, not a hard-coded refusal: the pipeline asks
the :class:`SkillApprover` hook.  The default hook denies everything with a
reason because the CEO approver is not wired yet, and an unwired gate must fail
closed, never open.
"""

from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import ast
import functools
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import tokenize
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

# The organ guard/compiler port lives in vendor/ as a faithful translation of
# digital-life-core (MIT).  Adding that single directory to sys.path keeps the
# import local to self-written skills and avoids turning vendor/ into a package
# with a hyphenated name.
_VENDOR_CORE = Path(__file__).resolve().parents[1] / "vendor" / "digital-life-core"
if str(_VENDOR_CORE) not in sys.path:
    sys.path.insert(0, str(_VENDOR_CORE))
from organ_guard import OrganCircuitBreaker  # noqa: E402

if __package__:
    from .skill_loader import SkillExecutionError, SkillLoader
    from .skill_manifest import SkillCapability, SkillManifest, compare
    from .skill_registry import SkillRegistry
    from .skill_review import Finding, static_check as review_static_check
else:
    from skill_loader import SkillExecutionError, SkillLoader
    from skill_manifest import SkillCapability, SkillManifest, compare
    from skill_registry import SkillRegistry
    from skill_review import Finding, static_check as review_static_check

ENV_MODE = "JARVIS_SELF_SKILL"
ENV_ROOT = "JARVIS_SELF_SKILL_ROOT"
MODES = ("off", "shadow", "on")
DEFAULT_MODE = "off"
STATE_DIRNAME = ".self-skill"
STATE_FILENAME = "state.json"
AUTHOR = "jarvis.self-skill"
TAG = "SELF_WRITTEN"


def install_tags(risk: str) -> list[str]:
    """Provenance tags written by the installer, never taken from a draft.

    ``SkillDraft`` has no tag input at all: the author, the code and the tests
    are the only thing a draft carries, so a draft cannot drop or replace
    SELF_WRITTEN.  Isolation does not depend on the tag (it is the loader's
    default for everything outside ``builtin_skills.BUILTIN_SKILLS``); the tag
    records provenance, and a manifest that loses it no longer matches the
    checksum the installer stamped.  That checksum is unkeyed, so it catches
    drift, not a deliberate rewrite -- trust, not the tag, is what decides.
    """
    return [TAG, f"RISK_{risk.upper()}"]


# Growth ceilings.  Deliberately small: a self-written skill is a convenience,
# not a package manager.  Hitting one of these is a signal to review, not to
# bump the constant.
MAX_CODE_BYTES = 64 * 1024
MAX_TESTS_BYTES = 64 * 1024
MAX_DESCRIPTION_CHARS = 500
MAX_TRIGGER_PATTERNS = 16
MAX_TRIGGER_CHARS = 120
MAX_SELF_SKILLS = 32
MAX_VERSIONS_PER_SKILL = 16
BREAKER_THRESHOLD = 3
RUNTIME_FAILURE_THRESHOLD = 3
TEST_TIMEOUT_S = 60.0

NAME_RE = re.compile(r"[a-z][a-z0-9_-]{2,47}", re.ASCII)

# Names that would shadow the machinery deciding what is safe.
CORE_MODULE_NAMES = frozenset(
    {
        "daemon_wiring",
        "inner_loop",
        "inner_runtime",
        "jarvis",
        "k0",
        "self_evolution",
        "self_skill",
        "skill_loader",
        "skill_manifest",
        "skill_registry",
        "skill_review",
        "systemd",
    }
)

# Modules whose import alone would grant effects the capability model cannot
# describe (processes, kernels, secrets) or that exist only to fetch code.
FORBIDDEN_MODULES = frozenset(
    {
        "aiohttp",
        "asyncio.subprocess",
        "builtins",
        "cffi",
        "ctypes",
        "ftplib",
        "http.client",
        "httplib",
        "importlib",
        "multiprocessing",
        "paramiko",
        "posix",
        "pty",
        "requests",
        "resource",
        "shutil",
        "signal",
        "smtplib",
        "socket",
        "ssl",
        "subprocess",
        "telnetlib",
        "urllib",
        "webbrowser",
        "_posixsubprocess",
        "xmlrpc",
    }
)

FORBIDDEN_CALLS = frozenset({"eval", "exec", "compile", "__import__", "breakpoint"})

# ``os`` itself is allowed (path/stat helpers are harmless), but these calls
# create or signal processes.  They require PROCESS_EXEC, which is a CEO
# decision; the OS sandbox also denies them, but reaching that point should not
# be the first line of defence.
PROCESS_CALLS = frozenset(
    {
        "os.execl",
        "os.execle",
        "os.execlp",
        "os.execlpe",
        "os.execv",
        "os.execve",
        "os.execvp",
        "os.execvpe",
        "os.fork",
        "os.forkpty",
        "os.kill",
        "os.killpg",
        "os.popen",
        "os.posix_spawn",
        "os.posix_spawnp",
        "os.spawnl",
        "os.spawnle",
        "os.spawnlp",
        "os.spawnlpe",
        "os.spawnv",
        "os.spawnve",
        "os.spawnvp",
        "os.spawnvpe",
        "os.system",
    }
)

# Core/state paths a skill must never even name.  The sandbox is the real
# boundary; this check exists so a draft is refused with an explanation instead
# of failing mysteriously at runtime.
CORE_PATH_MARKERS = (
    _site_path("/opt/jarvis"),
    _site_path("/etc/jarvis"),
    _site_path("/var/lib/jarvis"),
    "/etc/systemd",
    "/etc/sudoers",
    "/.ssh/",
    "id_rsa",
    "id_ed25519",
    "authorized_keys",
    "registry.db",
)

_API_CAPABILITY = {
    "context.search": SkillCapability.NETWORK,
    "context.outreach": SkillCapability.NETWORK,
    "context.model_call": SkillCapability.MODEL_CALL,
    "context.emit_event": SkillCapability.FILE_WRITE,
    "context.log": SkillCapability.READ_ONLY,
    "context.mind_store": SkillCapability.READ_ONLY,
}

_RULE_NEXT_STEP = {
    "unparsable_code": "修掉语法错误（报错指到的那一行）再交；语法都不对，后面任何检查都不会开始。",
    "external_send": "不要在技能里直接联网：删掉网络模块的导入，或改由已授权的父进程 API 代劳。"
    "若确实需要联网，必须声明 NETWORK 能力，那样会进入高风险审批；CEO 未接入前默认拒绝。",
    "capability_mismatch": "把代码用到但没声明的能力补进 capabilities，或删掉对应调用。"
    "声明是上限，沙箱按声明放行；少声明会在运行期被拒。",
    "read_protected_path": "不要引用 /etc/jarvis 等受保护路径；技能只能读它自己的目录和已授权的只读 API。",
    "shell_delete": "不要删除或破坏文件；技能没有 FILE_WRITE 之外的文件权限，删除类调用一律视为越权。",
    "core_path": "删掉对核心路径/注册表/凭证路径的引用。技能不能写 /opt/jarvis 源码、/etc/jarvis、"
    "systemd 或注册表；这是定义“什么是安全”的地方。",
    "forbidden_import": "换成纯 Python 实现，或改用父进程已授权的 API；沙箱本来也会拒绝进程/网络/动态导入。",
    "forbidden_call": "不要用 eval/exec/compile/__import__ 动态执行代码；把要跑的逻辑直接写成函数。",
    "missing_entrypoint": "在模块顶层加一个 def run(...)：这是技能被调用时的入口，没有它装上也调不动。",
    "no_tests": "给 tests.py 写至少一个 unittest.TestCase 或 test_* 函数；没有断言的“测过了”不算测过。",
    "name_blocked": "换一个技能名；这个名字属于核心模块，装上就会冒充决定“安全”的那一层。",
    "invalid_name": "技能名用 3-48 个小写字母/数字/下划线/连字符，且以字母开头。",
    "invalid_version": "版本用严格 SemVer（例如 1.0.0 / 1.0.1）。",
    "invalid_description": "写一句 1-500 字的说明，讲清这个技能做什么。",
    "too_large": "把代码/测试压到体积上限以内；技能应当只做一件小事。",
    "invalid_trigger": "触发词用普通 glob（例如 “算一下:*”），不要用单独的 “*”。",
}

# Appended to every skill.py that passes, so the installed bytes are exactly the
# bytes that were tested in the sandbox.  The harness is deterministic: same
# authored code always composes to the same file (and therefore the same
# implementation_sha256).
HARNESS = r'''

# ---------------------------------------------------------------------------
# self-skill verification harness (generated; keep at the end of skill.py)
# ---------------------------------------------------------------------------
import os as _self_skill_os
import sys as _self_skill_sys


def _self_skill_launcher_sandbox(skill_name):
    """The sandbox root the launcher actually used, or "" when it does not look right.

    The launcher passes ``sandbox_root/<name>`` for this worker; deriving the
    path from ``~`` instead made the guard disagree with reality whenever the
    root was not the default one (staging runs) -- which both denied the worker
    its own temp dir and allowed the host's ``~/.jarvis/sandbox/<name>``.  A
    value that is not an existing 0700 directory named after this skill cannot
    widen the allowlist, so a forged variable just falls back -- and since HOME
    is the sandbox while the harness runs, that fallback cannot name the host's
    home directory either.
    """
    import os
    given = os.environ.get("JARVIS_SKILL_SANDBOX") or ""
    if not given or os.path.islink(given):
        return ""
    try:
        real = os.path.realpath(given)
        if not os.path.isdir(real):
            return ""
        if os.stat(real).st_mode & 0o777 != 0o700:
            return ""
    except OSError:
        return ""
    if os.path.basename(real) != skill_name:
        return ""
    return real


def _self_skill_read_guard(here):
    """Deny reads outside the skill dir, its sandbox dir and the runtime.

    The OS sandbox still allows host reads (it is a write/network/process
    boundary).  For model-written tests that is too wide: a test could read
    a host file and put its contents in an assertion message, which the
    receipt carries back to the model.  The audit hook closes that channel
    without weakening the shared loader for existing skills.
    """
    import os
    import sys
    home = os.path.expanduser("~")
    skill_name = os.path.basename(os.path.dirname(here))
    sandbox = _self_skill_launcher_sandbox(skill_name) or os.path.join(
        home, ".jarvis", "sandbox", skill_name
    )
    allowed = [
        here,
        sandbox,
        sys.prefix,
        sys.base_prefix,
        os.path.dirname(os.__file__),
        "/dev/null",
        "/dev/urandom",
        "/etc/localtime",
        "/etc/timezone",
    ]
    # The inherited TMPDIR is deliberately not a read root: a host /tmp or a
    # caller-chosen shared directory can hold sensitive files, and appending it
    # here would hand them to a READ_ONLY skill (whose receipt goes back to the
    # model).  Only the private directory the launcher created inside this
    # skill's sandbox root -- 0700, not a symlink -- is added.
    private_tmp = os.environ.get("JARVIS_SKILL_TMPDIR") or ""
    if private_tmp and not os.path.islink(private_tmp):
        candidate = os.path.realpath(private_tmp)
        sandbox_real = os.path.realpath(sandbox)
        inside = candidate == sandbox_real or candidate.startswith(sandbox_real + os.sep)
        try:
            mode = os.stat(candidate).st_mode & 0o777
        except OSError:
            mode = 0
        if inside and os.path.isdir(candidate) and mode == 0o700:
            allowed.append(candidate)
    roots = []
    for item in allowed:
        try:
            roots.append(os.path.realpath(item))
        except OSError:
            pass

    def hook(event, args):
        if event not in ("open", "os.listdir", "os.scandir"):
            return
        target = args[0] if args else None
        if isinstance(target, int):
            return
        if event == "open" and len(args) > 1:
            mode = args[1]
            if isinstance(mode, str) and any(flag in mode for flag in "wax+"):
                return
        try:
            path = os.path.realpath(os.fsdecode(target))
        except (TypeError, ValueError, OSError):
            return
        for root in roots:
            if path == root or path.startswith(root + os.sep):
                return
        raise PermissionError(
            "self-skill read guard: 只允许读技能目录、沙箱目录与 Python 运行时（拒绝 %s）"
            % path
        )

    sys.addaudithook(hook)

_self_skill_read_guard(_self_skill_os.path.dirname(_self_skill_os.path.abspath(__file__)))


def __self_skill_selftest__():
    """Run the sibling tests.py in this same sandbox and return a receipt."""
    import importlib.util
    import io
    import os
    import sys
    import unittest

    here = os.path.dirname(os.path.abspath(__file__))
    test_path = os.path.join(here, "tests.py")
    empty = {"ran": 0, "failures": 0, "errors": 1, "skipped": 0,
             "detail": "tests.py missing next to skill.py",
             "failure_details": [], "error_details": ["tests.py missing"]}
    if not os.path.isfile(test_path):
        return empty
    # Tests reach the skill as ``import skill``; the worker registered it under
    # its internal name.
    sys.modules.setdefault("skill", sys.modules.get("_jarvis_skill"))

    # Read guard is installed at module import time above.
    spec = importlib.util.spec_from_file_location("_jarvis_self_skill_tests", test_path)
    if spec is None or spec.loader is None:
        return dict(empty, detail="tests.py is not importable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException as exc:
        return {"ran": 0, "failures": 0, "errors": 1, "skipped": 0,
                "detail": "tests.py import failed: %s: %s" % (type(exc).__name__, exc),
                "failure_details": [], "error_details": ["tests.py import failed: %s" % exc]}
    suite = unittest.defaultTestLoader.loadTestsFromModule(module)
    stream = io.StringIO()
    result = unittest.TextTestRunner(stream=stream, verbosity=1).run(suite)

    def tail(text):
        lines = [line for line in (text or "").strip().splitlines() if line.strip()]
        return lines[-1][:400] if lines else ""

    failures = ["%s: %s" % (case, tail(text)) for case, text in result.failures]
    errors = ["%s: %s" % (case, tail(text)) for case, text in result.errors]
    return {"ran": result.testsRun, "failures": len(result.failures),
            "errors": len(result.errors), "skipped": len(result.skipped),
            "detail": stream.getvalue()[-6000:],
            "failure_details": failures[:12], "error_details": errors[:12]}
'''


class SelfSkillError(RuntimeError):
    """A pipeline stage refused or failed; carries a stable machine code."""

    def __init__(self, code: str, detail: str, *, next_step: str = "") -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.next_step = next_step


def self_evaluate() -> dict[str, object]:
    """Public pipeline metadata; never reads drafts, the registry or state."""
    return {
        "module": "self_skill",
        "domain": "self-written skill drafting static checks sandbox verification install versions rollback circuit breaker",
        "current_version": "single-path draft/check/test/install pipeline with persisted freeze and runtime quarantine",
        "known_limitations": [
            "Static checks are pattern based; the OS sandbox (bubblewrap+seccomp or Seatbelt) remains the only hard boundary.",
            "High-risk capabilities have no approver implementation yet, so every high-risk draft is denied by design.",
            "The pipeline installs metadata plus files; it does not hot-reload an already running worker beyond unloading it.",
            "Runtime failure quarantine relies on callers going through SelfSkillPipeline.call; direct SkillLoader.execute calls bypass it.",
            "The worker's private tmp only has a per-file RLIMIT_FSIZE while the switch is on, and no total quota at all, so skill.generate stays blocked in k0.tasks.live.RELEASE_BLOCKERS until that is fixed.",
        ],
        "improvement_directions": [
            "Wire the CEO/red-team approver behind approve(draft) -> verdict and record its identity in receipts.",
            "Let the thinking loop request multi-file skills once the single-module contract is proven in production.",
            "Persist a per-skill call ledger so runtime quarantine can name the failing call, not only the count.",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
    }


# ---------------------------------------------------------------------------
# switch and paths
# ---------------------------------------------------------------------------


def mode_from_env(environ: Mapping[str, str] | None = None) -> str:
    """Return the effective mode; unknown values fail closed to ``off``."""
    raw = (environ if environ is not None else os.environ).get(ENV_MODE)
    if raw is None or not str(raw).strip():
        return DEFAULT_MODE
    value = str(raw).strip().lower()
    return value if value in MODES else DEFAULT_MODE


def default_root(environ: Mapping[str, str] | None = None) -> Path:
    """Skill root: ``JARVIS_SELF_SKILL_ROOT`` or the loader's default."""
    env = environ if environ is not None else os.environ
    configured = str(env.get(ENV_ROOT, "")).strip()
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".jarvis" / "skills"


def content_sha256(code: str, tests: str) -> str:
    """Identity of a draft: changing either file is a new attempt."""
    digest = hashlib.sha256(code.encode("utf-8"))
    digest.update(b"\x00")
    digest.update(tests.encode("utf-8"))
    return digest.hexdigest()


def semantic_sha256(code: str, tests: str) -> str:
    """Freeze key that ignores comments, whitespace and formatting.

    The red-team finding was that a single changed byte reopened a frozen
    skill.  Breaker reopen decisions now use the AST dump instead of the file
    bytes: renaming a variable or changing an assertion still reopens (a real
    change), but adding a comment or a blank line does not.  Syntax-broken
    drafts fall back to their exact bytes so they cannot dodge the freeze.
    """

    digest = hashlib.sha256()
    for label, source in (("code", code), ("tests", tests)):
        try:
            tree = ast.parse(source)
        except SyntaxError:
            # AST is unavailable, but comments/formatting must still not
            # reopen a frozen draft.  Token text is formatting-insensitive;
            # only a lexically unreadable file falls back to raw bytes.
            parts: list[str] = []
            try:
                for token in tokenize.generate_tokens(io.StringIO(source).readline):
                    if token.type not in {
                        tokenize.COMMENT,
                        tokenize.NL,
                        tokenize.NEWLINE,
                        tokenize.INDENT,
                        tokenize.DEDENT,
                        tokenize.ENCODING,
                        tokenize.ENDMARKER,
                    }:
                        parts.append(token.string)
            except (tokenize.TokenError, IndentationError):
                # Unclosed brackets raise at EOF after yielding every real
                # token; keep what was tokenized.
                normalized = " ".join(parts) if parts else source
            else:
                normalized = " ".join(parts)
        else:
            normalized = ast.dump(tree, annotate_fields=True, include_attributes=False)
        digest.update(label.encode("ascii"))
        digest.update(b"\x00")
        digest.update(normalized.encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()


def blocked_names() -> frozenset[str]:
    """Core module names, reusing ``self_evolution._BLOCKED_NAMES``.

    Imported lazily so the self-skill module stays cheap; a failure to import
    still blocks the four historical core names instead of allowing them.
    """
    try:
        if __package__:
            from .self_evolution import _BLOCKED_NAMES
        else:
            from self_evolution import _BLOCKED_NAMES
    except Exception:  # pragma: no cover - import failure keeps the fallback
        base = frozenset({"inner_loop", "inner_runtime", "daemon_wiring", "self_evolution"})
    else:
        base = frozenset(_BLOCKED_NAMES)
    return base | CORE_MODULE_NAMES


# ---------------------------------------------------------------------------
# drafts and approval
# ---------------------------------------------------------------------------


def _require_text(value: Any, field: str, *, limit: int, allow_empty: bool = False) -> str:
    if type(value) is not str:
        raise SelfSkillError("invalid_draft", f"{field} 必须是字符串", next_step="按字符串字段提交。")
    if "\x00" in value:
        raise SelfSkillError("invalid_draft", f"{field} 含 NUL 字节", next_step="去掉二进制内容。")
    if not allow_empty and not value.strip():
        raise SelfSkillError("invalid_draft", f"{field} 不能为空", next_step=f"补上 {field}。")
    if len(value.encode("utf-8")) > limit:
        raise SelfSkillError(
            "too_large",
            f"{field} 超过 {limit} 字节上限",
            next_step=_RULE_NEXT_STEP["too_large"],
        )
    return value


@dataclass(frozen=True)
class SkillDraft:
    """One authored skill: metadata, implementation and its own tests."""

    name: str
    version: str
    description: str
    code: str
    tests: str = ""
    trigger_patterns: tuple[str, ...] = ()
    capabilities: frozenset[SkillCapability] = frozenset()
    author: str = AUTHOR

    def __post_init__(self) -> None:
        object.__setattr__(self, "trigger_patterns", tuple(self.trigger_patterns))
        _require_text(self.name, "name", limit=64)
        _require_text(self.version, "version", limit=64)
        _require_text(self.description, "description", limit=MAX_DESCRIPTION_CHARS)
        _require_text(self.code, "code", limit=MAX_CODE_BYTES)
        _require_text(self.tests, "tests", limit=MAX_TESTS_BYTES, allow_empty=True)
        _require_text(self.author, "author", limit=120)
        raw = self.capabilities
        if not isinstance(raw, (set, frozenset, list, tuple)):
            raise SelfSkillError(
                "invalid_draft", "capabilities 必须是能力列表", next_step="传能力名列表。"
            )
        converted: set[SkillCapability] = set()
        for item in raw:
            if isinstance(item, SkillCapability):
                converted.add(item)
                continue
            try:
                converted.add(SkillCapability(str(item)))
            except ValueError as exc:
                raise SelfSkillError(
                    "invalid_capability",
                    f"未知能力 {item!r}",
                    next_step=f"只能用 {[c.value for c in SkillCapability]}。",
                ) from exc
        object.__setattr__(self, "capabilities", frozenset(converted))

    # -- derived ---------------------------------------------------------
    @property
    def risk(self) -> str:
        """Low risk is read-only/pure computation; everything else is high."""
        return "low" if self.capabilities <= {SkillCapability.READ_ONLY} else "high"

    @property
    def skill_source(self) -> str:
        """Authored code plus the fixed harness: the bytes that get tested."""
        return self.code.rstrip("\n") + "\n" + HARNESS

    @property
    def skill_bytes(self) -> bytes:
        return self.skill_source.encode("utf-8")

    @property
    def authored_sha256(self) -> str:
        return hashlib.sha256(self.code.encode("utf-8")).hexdigest()

    @property
    def skill_sha256(self) -> str:
        return hashlib.sha256(self.skill_bytes).hexdigest()

    @property
    def tests_sha256(self) -> str:
        return hashlib.sha256(self.tests.encode("utf-8")).hexdigest()

    @property
    def content_sha256(self) -> str:
        return content_sha256(self.code, self.tests)

    @property
    def semantic_sha256(self) -> str:
        """Freeze identity: comments/formatting cannot reopen a frozen skill."""
        return semantic_sha256(self.code, self.tests)

    def manifest(self, *, created_at: int) -> SkillManifest:
        return SkillManifest(
            id=f"jarvis.self-skill.{self.name}",
            name=self.name,
            version=self.version,
            description=self.description,
            trigger_patterns=list(self.trigger_patterns),
            capabilities=set(self.capabilities),
            dependencies=[],
            created_at=int(created_at),
            author=self.author,
            tags=install_tags(self.risk),
            implementation_sha256=self.skill_sha256,
        )

    def hashes(self) -> dict[str, str]:
        return {
            "authored": self.authored_sha256,
            "skill_py": self.skill_sha256,
            "tests_py": self.tests_sha256,
            "content": self.content_sha256,
        }


@dataclass(frozen=True)
class SkillVerdict:
    """Outcome of the high-risk approval hook."""

    approved: bool
    reason: str
    reviewer: str = ""

    def __post_init__(self) -> None:
        if type(self.approved) is not bool:
            raise ValueError("approved must be a bool")
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise ValueError("reason must be nonempty text")

    def to_dict(self) -> dict[str, Any]:
        return {"approved": self.approved, "reason": self.reason, "reviewer": self.reviewer}


class SkillApprover(Protocol):
    """Decision hook for high-risk drafts (CEO/red-team wires this later)."""

    def approve(self, draft: SkillDraft) -> SkillVerdict: ...


class DenyAllApprover:
    """Fail-closed default: no approver is wired, so nothing high-risk installs."""

    name = "deny-all"

    def approve(self, draft: SkillDraft) -> SkillVerdict:
        caps = sorted(cap.value for cap in draft.capabilities)
        return SkillVerdict(
            approved=False,
            reviewer=self.name,
            reason=(
                f"高风险能力 {caps} 需要审批，但 CEO/红队审批器尚未接入"
                "（SelfSkillPipeline(approver=...)）；本轮一律拒绝，未测试、未安装。"
            ),
        )


class AllowListApprover:
    """Test/operator approver that approves a fixed set of skill names.

    Not the production default: it exists so the hook itself is exercised and so
    a later CEO integration has an obvious shape to replace.
    """

    name = "allow-list"

    def __init__(self, names: Iterable[str]) -> None:
        self._names = frozenset(names)

    def approve(self, draft: SkillDraft) -> SkillVerdict:
        if draft.name in self._names:
            return SkillVerdict(True, "allow-list 命中（测试/运维显式放行）", self.name)
        return SkillVerdict(False, f"allow-list 未包含 {draft.name}", self.name)


# ---------------------------------------------------------------------------
# static checks
# ---------------------------------------------------------------------------


def _line(node: ast.AST) -> int:
    return int(getattr(node, "lineno", 0) or 0)


def _module_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def _call_name(node: ast.Call) -> str:
    func: ast.AST = node.func
    parts: list[str] = []
    while isinstance(func, ast.Attribute):
        parts.append(func.attr)
        func = func.value
    if isinstance(func, ast.Name):
        parts.append(func.id)
    return ".".join(reversed(parts))


def _problem(rule: str, where: str, detail: str, *, next_step: str = "") -> dict[str, str]:
    return {
        "rule": rule,
        "where": where,
        "detail": detail,
        "next_step": f"下一步：{next_step or _RULE_NEXT_STEP.get(rule, '按提示修改后重新提交。')}",
    }


def _review_problem(finding: Finding, where: str = "code") -> dict[str, str]:
    rule = finding.rule
    mapping = {
        "unparsable_code": "unparsable_code",
        "external_send": "external_send",
        "capability_mismatch": "capability_mismatch",
        "read_protected_path": "read_protected_path",
        "shell_delete": "shell_delete",
        "external_dangerous_capability": "name_blocked",
    }
    mapped = mapping.get(rule, rule)
    return _problem(mapped, where, f"{rule}: {finding.detail}")


def _source_problems(
    source: str,
    *,
    where: str,
    declared: set[str],
    allow_modules: frozenset[str] = frozenset(),
) -> tuple[list[dict[str, str]], ast.Module | None]:
    """Run the full code rule set against one source file (code or tests).

    ``allow_modules`` is the *only* relaxation: tests may import ``unittest``
    and the skill module itself, nothing else.  Every other rule -- forbidden
    imports/calls, core paths, network/destructive review rules and capability
    declarations -- applies identically to tests, because tests execute in the
    same sandbox and their output is returned to the model.
    """

    problems: list[dict[str, str]] = []
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        problems.append(
            _problem(
                "unparsable_code",
                f"{where}:{exc.lineno or 0}",
                f"语法错误：{exc.msg}",
            )
        )
        return problems, None

    for module in sorted(_module_names(tree)):
        root = module.split(".")[0]
        if root in allow_modules:
            continue
        if module in FORBIDDEN_MODULES or root in FORBIDDEN_MODULES:
            problems.append(
                _problem(
                    "forbidden_import",
                    f"{where}:{_module_names_line(tree, module)}",
                    f"导入了禁用模块 {module!r}",
                )
            )

    # Resolve simple aliases so ``import os as o; o.fork()`` and
    # ``from os import fork`` are not free passes around PROCESS_CALLS.
    os_names = {"os"}
    process_aliases = set(PROCESS_CALLS)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "os":
                    os_names.add(alias.asname or "os")
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                if f"os.{alias.name}" in PROCESS_CALLS:
                    process_aliases.add(alias.asname or alias.name)

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _call_name(node)
            normalized = name
            for prefix in os_names:
                if name.startswith(prefix + "."):
                    normalized = "os." + name[len(prefix) + 1 :]
                    break
            if name in FORBIDDEN_CALLS:
                problems.append(
                    _problem("forbidden_call", f"{where}:{_line(node)}", f"调用了 {name}()")
                )
            if (
                normalized in PROCESS_CALLS or name in process_aliases
            ) and SkillCapability.PROCESS_EXEC.value not in declared:
                problems.append(
                    _problem(
                        "capability_mismatch",
                        f"{where}:{_line(node)}",
                        f"调用 {name} 需要 PROCESS_EXEC，manifest 未声明",
                    )
                )
            for prefix, capability in _API_CAPABILITY.items():
                if name == prefix or name.startswith(prefix + "."):
                    if capability.value not in declared:
                        problems.append(
                            _problem(
                                "capability_mismatch",
                                f"{where}:{_line(node)}",
                                f"调用 {name} 需要 {capability.value}，manifest 未声明",
                            )
                        )
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            for marker in CORE_PATH_MARKERS:
                if marker in node.value:
                    problems.append(
                        _problem(
                            "core_path",
                            f"{where}:{_line(node)}",
                            f"引用了核心/凭证路径 {marker}",
                        )
                    )
                    break

    # Reuse the review pipeline's rules (network imports, destructive calls,
    # capability mismatch, protected reads).  Its findings become ours so one
    # rule set is enforced everywhere.
    for finding in review_static_check(source, declared):
        problems.append(_review_problem(finding, where))
    return problems, tree


def _static_problems(draft: SkillDraft) -> list[dict[str, str]]:
    problems: list[dict[str, str]] = []

    if NAME_RE.fullmatch(draft.name) is None:
        problems.append(
            _problem("invalid_name", "name", f"技能名 {draft.name!r} 不符合 3-48 位小写标识符")
        )
    if draft.name.casefold().replace("-", "_") in blocked_names():
        problems.append(
            _problem("name_blocked", "name", f"技能名 {draft.name!r} 撞上核心模块名")
        )
    try:
        compare(draft.version, draft.version)
    except ValueError:
        problems.append(_problem("invalid_version", "version", f"版本 {draft.version!r} 不是 SemVer"))
    if not 1 <= len(draft.description.strip()) <= MAX_DESCRIPTION_CHARS:
        problems.append(
            _problem("invalid_description", "description", "说明必须为 1-500 个字符")
        )
    if len(draft.trigger_patterns) > MAX_TRIGGER_PATTERNS:
        problems.append(
            _problem("invalid_trigger", "trigger_patterns", f"触发词超过 {MAX_TRIGGER_PATTERNS} 个")
        )
    for pattern in draft.trigger_patterns:
        if (
            not isinstance(pattern, str)
            or not pattern.strip()
            or len(pattern) > MAX_TRIGGER_CHARS
            or "\x00" in pattern
            or pattern.strip() in {"*", "**", "?", "*:*"}
        ):
            problems.append(
                _problem("invalid_trigger", "trigger_patterns", f"触发词 {pattern!r} 太宽或为空")
            )

    declared = {cap.value for cap in draft.capabilities}
    code_problems, tree = _source_problems(draft.code, where="code", declared=declared)
    problems.extend(code_problems)
    if tree is None:
        return problems

    # Tests are executable code in the same sandbox: apply every rule, with
    # only the two imports a test file legitimately needs.
    test_problems, _ = _source_problems(
        draft.tests,
        where="tests",
        declared=declared,
        allow_modules=frozenset({"unittest", "skill"}),
    )
    problems.extend(test_problems)

    if not _has_entrypoint(tree):
        problems.append(
            _problem("missing_entrypoint", "code", "模块顶层没有定义 def run(")
        )
    if not _has_tests(draft.tests):
        problems.append(_problem("no_tests", "tests", "tests.py 里没有任何测试用例"))

    return _dedupe(problems)


def _module_names_line(tree: ast.AST, module: str) -> int:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name == module for alias in node.names):
                return _line(node)
        elif isinstance(node, ast.ImportFrom) and node.module == module:
            return _line(node)
    return 0


def _has_entrypoint(tree: ast.AST) -> bool:
    for node in tree.body if isinstance(tree, ast.Module) else []:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "run":
            return True
    return False


def _has_tests(source: str) -> bool:
    if not source.strip():
        return False
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return True  # the syntax problem is already reported
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            return True
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
            "test"
        ):
            return True
    return False


def _dedupe(problems: list[dict[str, str]]) -> list[dict[str, str]]:
    seen: set[tuple[str, str]] = set()
    out: list[dict[str, str]] = []
    for item in problems:
        key = (item["rule"], item["detail"])
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


# ---------------------------------------------------------------------------
# the pipeline
# ---------------------------------------------------------------------------


class SelfSkillPipeline:
    """One path from an authored draft to a callable, versioned skill.

    ``mode`` is ``off``/``shadow``/``on`` (default from ``JARVIS_SELF_SKILL``).
    Construction performs no IO; directories appear only when a stage writes.
    """

    @staticmethod
    def self_evaluate() -> dict[str, object]:
        return self_evaluate()

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        mode: str | None = None,
        approver: SkillApprover | None = None,
        environ: Mapping[str, str] | None = None,
        clock_ms: Any = None,
        timeout: float = TEST_TIMEOUT_S,
    ) -> None:
        env = environ if environ is not None else os.environ
        chosen = mode if mode is not None else mode_from_env(env)
        if chosen not in MODES:
            chosen = DEFAULT_MODE
        self.mode = chosen
        self.root = Path(root if root is not None else default_root(env)).expanduser().resolve()
        self.approver: SkillApprover = approver or DenyAllApprover()
        self.timeout = float(timeout)
        self._clock = clock_ms or (lambda: int(datetime.now(UTC).timestamp() * 1000))
        self._registry: SkillRegistry | None = None
        self._loader: SkillLoader | None = None
        self._breaker: OrganCircuitBreaker | None = None

    # -- paths ---------------------------------------------------------
    @property
    def state_dir(self) -> Path:
        return self.root / STATE_DIRNAME

    @property
    def state_path(self) -> Path:
        return self.state_dir / STATE_FILENAME

    @property
    def breaker(self) -> OrganCircuitBreaker:
        """The vendored organ breaker is the one breaker implementation.

        Threshold 3, penalty cortisol 30, blockOnTrip true -- the upstream
        defaults.  Its lock file is separate from ``state.json`` because the
        breaker owns failure/lock/trip state while state.json owns the
        self-skill-only runtime quarantine and semantic fingerprint.
        """
        if self._breaker is None:
            self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(self.state_dir, 0o700)
            self._breaker = OrganCircuitBreaker(
                {"threshold": BREAKER_THRESHOLD},
                self.state_dir / "breaker.json",
            )
        return self._breaker

    def staging_root(self) -> Path:
        return self.state_dir / "staging" / uuid.uuid4().hex

    # -- lazily opened helpers ------------------------------------------
    @property
    def registry(self) -> SkillRegistry:
        if self._registry is None:
            self._registry = SkillRegistry(self.root / "registry.db")
        return self._registry

    @property
    def loader(self) -> SkillLoader:
        if self._loader is None:
            from builtin_skills import BUILTIN_SKILLS

            self._loader = SkillLoader(
                self.root,
                registry=self.registry,
                timeout=self.timeout,
                trusted_skills=BUILTIN_SKILLS,
            )
        return self._loader

    def close(self) -> None:
        if self._loader is not None:
            self._loader.close()
            self._loader = None
        if self._registry is not None:
            self._registry.close()
            self._registry = None

    def __enter__(self) -> SelfSkillPipeline:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # -- persisted breaker ---------------------------------------------
    def _read_state(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"version": 1, "skills": {}}
        if not isinstance(raw, dict) or not isinstance(raw.get("skills"), dict):
            return {"version": 1, "skills": {}}
        return raw

    def _write_state(self, state: dict[str, Any]) -> None:
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        payload = json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        handle, temp_path = tempfile.mkstemp(prefix=".state-", dir=self.state_dir)
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temp_path, 0o600)
            os.replace(temp_path, self.state_path)
        except BaseException:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise

    def state(self, name: str) -> dict[str, Any]:
        """Per-skill breaker record (never mutates the skill package).

        Failure/lock/trip fields come from the vendored organ breaker; the
        self-skill-only fields (runtime quarantine, semantic fingerprint) come
        from ``state.json``.
        """
        record = self._read_state()["skills"].get(name)
        default = {
            "failures": 0,
            "frozen": False,
            "content_sha256": "",
            "semantic_sha256": "",
            "frozen_at_ms": 0,
            "trips": 0,
            "last_error": "",
            "runtime_failures": 0,
            "quarantine": None,
        }
        merged = {**default, **(record if isinstance(record, dict) else {})}
        guarded = self.breaker.peek(name)
        merged["failures"] = int(guarded["failures"])
        merged["frozen"] = bool(guarded["locked"])
        merged["frozen_at_ms"] = int(guarded.get("lockedAt") or 0)
        merged["trips"] = int(guarded["trips"])
        merged["last_error"] = str(guarded.get("lastError") or "")
        merged["content_sha256"] = str(merged.get("content_sha256") or "")
        merged["semantic_sha256"] = str(merged.get("semantic_sha256") or "")
        merged["runtime_failures"] = int(merged.get("runtime_failures") or 0)
        return merged

    def _update_state(self, name: str, **changes: Any) -> dict[str, Any]:
        state = self._read_state()
        record = dict(state["skills"].get(name) or {})
        record.update(changes)
        state["skills"][name] = record
        self._write_state(state)
        return record

    def _frozen_owner(self, semantic: str) -> str | None:
        """Name whose frozen content has this semantic fingerprint, if any."""
        if not semantic:
            return None
        index = self._read_state().get("frozen_fingerprints")
        if not isinstance(index, dict):
            return None
        entry = index.get(semantic)
        if isinstance(entry, dict) and entry.get("name"):
            return str(entry["name"])
        return None

    def unlock(self, name: str) -> bool:
        """Operator escape hatch: clear a freeze without changing the code."""
        record = self.state(name)
        if not record["frozen"]:
            return False
        self.breaker.unlock(name)
        state = self._read_state()
        index = state.get("frozen_fingerprints")
        if isinstance(index, dict):
            index.pop(record.get("semantic_sha256") or "", None)
        stored = state["skills"].get(name)
        if not isinstance(stored, dict):
            stored = {}
            state["skills"][name] = stored
        stored.update({"frozen": False, "failures": 0, "last_error": ""})
        self._write_state(state)
        return True

    def _record_failure(
        self, name: str, *, content: str, semantic: str, error: str
    ) -> dict[str, Any]:
        verdict = self.breaker.record_failure(name, error)
        guarded = self.breaker.peek(name)
        state = self._read_state()
        record = dict(state["skills"].get(name) or {})
        record.update(
            {
                "failures": int(verdict["failures"]),
                "frozen": bool(verdict["locked"]),
                "content_sha256": content,
                "semantic_sha256": semantic,
                "frozen_at_ms": int(guarded.get("lockedAt") or 0),
                "trips": int(guarded["trips"]),
                "last_error": error[:400],
            }
        )
        if verdict["tripped"]:
            index = state.get("frozen_fingerprints")
            if not isinstance(index, dict):
                index = {}
            index[semantic] = {"name": name, "at_ms": self._clock()}
            state["frozen_fingerprints"] = index
        state["skills"][name] = record
        self._write_state(state)
        return {
            "failures": int(verdict["failures"]),
            "frozen": bool(verdict["locked"]),
            "tripped": bool(verdict["tripped"]),
            "trips": int(guarded["trips"]),
            "threshold": self.breaker.threshold,
        }

    def _record_success(self, name: str, *, content: str = "", semantic: str = "") -> None:
        self.breaker.record_success(name)
        changes = {
            "failures": 0,
            "frozen": False,
            "last_error": "",
            "runtime_failures": 0,
            "trips": self.breaker.peek(name)["trips"],
        }
        if content:
            changes["content_sha256"] = content
        if semantic:
            changes["semantic_sha256"] = semantic
        self._update_state(name, **changes)

    # -- stage 1: static -------------------------------------------------
    def static_check(self, draft: SkillDraft) -> list[dict[str, str]]:
        """Deterministic, model-free checks. Empty list means admissible."""
        return _static_problems(draft)

    # -- stage 2: sandbox tests ------------------------------------------
    def sandbox_test(self, draft: SkillDraft) -> dict[str, Any]:
        """Run the draft's own tests inside the real skill sandbox.

        Returns ``{"ok", "ran", "failures", "errors", "skipped", "detail",
        "failure_details", "error_details", "backend"}``.  Never raises for a
        draft failure: a failed test is data the receipt must carry.
        """
        staging = self.staging_root()
        created = self._clock()
        manifest = draft.manifest(created_at=created)
        try:
            self._write_package(staging / "skills", draft, manifest)
            registry = SkillRegistry(staging / "registry.db")
            try:
                registry.install(manifest)
                loader = SkillLoader(staging / "skills", registry=registry, timeout=self.timeout)
                try:
                    report = loader.execute(draft.name, "__self_skill_selftest__")
                finally:
                    loader.close()
            finally:
                registry.close()
        except (SkillExecutionError, TimeoutError) as exc:
            return _test_report(
                ok=False,
                detail=f"沙箱测试失败：{type(exc).__name__}: {exc}",
                next_step="先修代码/测试里报错的那一处；如果报错是 worker 起不来，检查沙箱后端是否可用。",
            )
        except RuntimeError as exc:
            # No OS sandbox -> fail closed with an explicit reason.
            return _test_report(
                ok=False,
                detail=f"沙箱不可用，拒绝执行：{exc}",
                next_step="这台机器没有可用的技能沙箱（bwrap/seatbelt）；不要绕过，修好沙箱再交。",
            )
        except (OSError, ValueError) as exc:
            return _test_report(
                ok=False,
                detail=f"测试无法开始：{type(exc).__name__}: {exc}",
                next_step="检查技能根目录/注册表是否可写，以及包结构是否符合 <name>/<version>。",
            )
        finally:
            shutil.rmtree(staging, ignore_errors=True)

        if not isinstance(report, dict):
            return _test_report(
                ok=False,
                detail=f"测试返回了非预期结果：{type(report).__name__}",
                next_step="harness 只接受字典回执；确认 tests.py 没有覆盖 __self_skill_selftest__。",
            )
        ran = int(report.get("ran") or 0)
        failures = int(report.get("failures") or 0)
        errors = int(report.get("errors") or 0)
        if ran == 0:
            return _test_report(
                ok=False,
                detail="没有跑到任何测试用例（0 tests）",
                next_step=_RULE_NEXT_STEP["no_tests"],
                report=report,
            )
        ok = failures == 0 and errors == 0
        detail = str(report.get("detail") or "")
        first = ""
        for item in list(report.get("failure_details") or []) + list(report.get("error_details") or []):
            first = str(item)
            break
        return _test_report(
            ok=ok,
            detail=detail[-6000:],
            next_step=(
                ""
                if ok
                else f"失败在 {first or '测试用例'}；改代码或断言后重新提交（同一份内容再试会被冻结计数）。"
            ),
            report=report,
        )

    # -- stage 3: install ------------------------------------------------
    def install(self, draft: SkillDraft) -> dict[str, Any]:
        """Write the tested bytes and register the version.

        The installed ``skill.py`` is exactly the composed bytes that the
        sandbox executed; ``implementation_sha256`` binds them, and the loader
        re-verifies the hash before every execution.
        """
        try:
            existing = self.registry.get(draft.name)
        except KeyError:
            existing = None
        from builtin_skills import BUILTIN_SKILLS

        if draft.name in BUILTIN_SKILLS:
            # A builtin's trust is bound to the bytes this deployment shipped;
            # a draft may never take over its name, installed or not.
            raise SelfSkillError(
                "builtin_name",
                f"{draft.name} 是内置技能名，自写技能不能占用",
                next_step="换一个技能名；内置技能的信任绑定在随代码发布的实现哈希上，不接受自写覆盖。",
            )
        if existing is not None and TAG not in existing.tags:
            raise SelfSkillError(
                "name_taken",
                f"{draft.name} 已被非自写技能占用（author={existing.author}）",
                next_step="换一个技能名；自写技能只能升级自己安装的版本，不能覆盖已有技能。",
            )
        created = self._clock()
        manifest = draft.manifest(created_at=created)
        parent = self.root / draft.name
        target = parent / draft.version
        self._check_quota(draft)
        if target.exists() or target.is_symlink():
            raise SelfSkillError(
                "version_exists",
                f"{draft.name} {draft.version} 已在磁盘上",
                next_step="升版本号（例如把 1.0.0 改成 1.0.1）再交；同一版本不覆盖。",
            )
        previous = self._active_version(draft.name)
        action = "install" if previous is None else "upgrade"
        if previous is not None and compare(draft.version, previous) <= 0:
            raise SelfSkillError(
                "version_not_newer",
                f"新版本 {draft.version} 不高于当前激活版本 {previous}",
                next_step=f"把版本号改成高于 {previous}（例如 {_bump(previous)}）。",
            )
        package_root = self._write_package(self.root, draft, manifest)
        try:
            if action == "install":
                self.registry.install(manifest)
            else:
                self.registry.upgrade(manifest)
            self._verify_installed(draft, manifest)
        except BaseException:
            shutil.rmtree(package_root, ignore_errors=True)
            raise
        self._loader_unload(draft.name)
        return {
            "action": action,
            "installed": True,
            "previous": previous,
            "path": str(target),
            "version": draft.version,
        }

    def _write_package(self, root: Path, draft: SkillDraft, manifest: SkillManifest) -> Path:
        parent = root / draft.name
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(parent, 0o700)
        temp = parent / f".tmp-{uuid.uuid4().hex}"
        temp.mkdir(mode=0o700)
        try:
            files = {
                "skill.py": draft.skill_bytes,
                "tests.py": draft.tests.encode("utf-8"),
                "manifest.json": (
                    json.dumps(manifest.to_dict(), ensure_ascii=False, sort_keys=True) + "\n"
                ).encode("utf-8"),
            }
            for name, data in files.items():
                fd = os.open(temp / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
            target = parent / draft.version
            if target.exists():
                raise SelfSkillError(
                    "version_exists",
                    f"{draft.name} {draft.version} 已存在",
                    next_step="升版本号再交。",
                )
            os.replace(temp, target)
        except BaseException:
            shutil.rmtree(temp, ignore_errors=True)
            raise
        return target

    def _active_version(self, name: str) -> str | None:
        try:
            return self.registry.get(name).version
        except KeyError:
            return None
        except (ValueError, PermissionError):
            return None

    def _verify_installed(self, draft: SkillDraft, manifest: SkillManifest) -> None:
        loaded = self.loader.load(draft.name)
        # The manifest checksum covers tags, so losing SELF_WRITTEN between the
        # write and this read-back can never produce a silently different
        # manifest that still verifies: it either matches the stamped one or
        # fails here.
        if loaded.version != manifest.version or loaded.checksum != manifest.checksum:
            raise SelfSkillError(
                "install_mismatch",
                "注册表里的版本与刚写入的 manifest 不一致",
                next_step="检查技能根目录是否被别的东西同时改动；必要时人工比对 registry.db。",
            )

    def _check_quota(self, draft: SkillDraft) -> None:
        installed = self.registry.list_installed()
        if not any(item.name == draft.name for item in installed) and sum(
            1 for item in installed if TAG in item.tags
        ) >= MAX_SELF_SKILLS:
            raise SelfSkillError(
                "quota_skills",
                f"自写技能已达 {MAX_SELF_SKILLS} 个上限",
                next_step="先卸载/下线不用的自写技能，再长新的；不要为了一次性需求放开上限。",
            )
        parent = self.root / draft.name
        versions = 0
        if parent.is_dir():
            versions = sum(
                1
                for child in parent.iterdir()
                if child.is_dir() and not child.is_symlink() and (child / "manifest.json").is_file()
            )
        if versions >= MAX_VERSIONS_PER_SKILL:
            raise SelfSkillError(
                "quota_versions",
                f"{draft.name} 已有 {versions} 个版本，达到每技能 {MAX_VERSIONS_PER_SKILL} 上限",
                next_step="删掉不再需要的旧版本目录后再交；保留可回滚的那一两个即可。",
            )

    def _loader_unload(self, name: str) -> None:
        if self._loader is not None:
            self._loader.unload(name)

    # -- runtime ---------------------------------------------------------
    def call(self, name: str, function: str = "run", *args: object, **kwargs: object) -> object:
        """Execute an installed skill and record runtime successes/failures."""
        try:
            value = self.loader.execute(name, function, *args, **kwargs)
        except BaseException as exc:
            self.record_runtime(name, ok=False, error=f"{type(exc).__name__}: {exc}")
            raise
        self.record_runtime(name, ok=True)
        return value

    def record_runtime(self, name: str, *, ok: bool, error: str = "") -> dict[str, Any]:
        """Count consecutive runtime failures; quarantine at the threshold."""
        record = self.state(name)
        if ok:
            if record["runtime_failures"]:
                self._update_state(name, runtime_failures=0)
            return {"runtime_failures": 0, "quarantined": False}
        failures = int(record["runtime_failures"]) + 1
        if failures < RUNTIME_FAILURE_THRESHOLD:
            self._update_state(name, runtime_failures=failures)
            return {
                "runtime_failures": failures,
                "quarantined": False,
                "threshold": RUNTIME_FAILURE_THRESHOLD,
            }
        action = self._quarantine(name)
        self._update_state(name, runtime_failures=0, quarantine=action)
        return {"runtime_failures": failures, "quarantined": True, **action}

    def _quarantine(self, name: str) -> dict[str, Any]:
        active = self._active_version(name)
        if active is None:
            return {"action": "none", "detail": f"{name} 没有激活版本"}
        previous = self._previous_version(name, active)
        if previous is None:
            self.registry.uninstall(name)
            self._loader_unload(name)
            return {
                "action": "uninstalled",
                "from": active,
                "detail": f"{name} {active} 连续 {RUNTIME_FAILURE_THRESHOLD} 次运行失败且没有上一版，已下线",
            }
        historical = self._disk_manifest(name, previous)
        if historical is None:
            self.registry.uninstall(name)
            self._loader_unload(name)
            return {
                "action": "uninstalled",
                "from": active,
                "detail": f"{name} 上一版 {previous} 的 manifest 不可读，已下线而不是假装回滚",
            }
        self.registry.upgrade(historical, allow_rollback=True)
        self._loader_unload(name)
        return {
            "action": "rolled_back",
            "from": active,
            "to": previous,
            "detail": f"{name} 连续 {RUNTIME_FAILURE_THRESHOLD} 次运行失败，已隔离回 {previous}",
        }

    def _previous_version(self, name: str, active: str) -> str | None:
        parent = self.root / name
        if not parent.is_dir():
            return None
        candidates = []
        for child in parent.iterdir():
            if not child.is_dir() or child.is_symlink() or not (child / "manifest.json").is_file():
                continue
            try:
                if compare(child.name, active) < 0:
                    candidates.append(child.name)
            except ValueError:
                continue
        return max(candidates, key=functools.cmp_to_key(compare)) if candidates else None

    def _disk_manifest(self, name: str, version: str) -> SkillManifest | None:
        path = self.root / name / version / "manifest.json"
        try:
            return SkillManifest.from_dict(
                json.loads(path.read_text(encoding="utf-8")), require_checksum=True
            )
        except (OSError, ValueError, TypeError):
            return None

    # -- the whole pipeline ---------------------------------------------
    def run(self, draft: SkillDraft, *, install: bool | None = None) -> dict[str, Any]:
        """Run every stage and return the K0-facing receipt.

        ``install=False`` forces shadow semantics for one draft (tests); the
        effective mode still decides whether installation is reachable.
        """
        events: list[dict[str, Any]] = []
        started = self._clock()
        allow_install = self.mode == "on" and install is not False
        events.append(self._event("draft", True, mode=self.mode, risk=draft.risk,
                                  content=draft.content_sha256))

        if self.mode == "off":
            return self._result(
                draft, events=events, started=started, ok=False, decision="disabled",
                stage="switch", error_code="self_skill_disabled",
                summary="自写技能未启用（JARVIS_SELF_SKILL=off）：不起草、不测试、不安装。",
                next_step="要启用先设 JARVIS_SELF_SKILL=shadow（只测）或 on（按分级安装）。",
            )

        semantic = draft.semantic_sha256
        record = self.state(draft.name)
        frozen_owner = self._frozen_owner(semantic)
        if frozen_owner is not None:
            owner_record = self.state(frozen_owner)
            events.append(
                self._event(
                    "frozen",
                    False,
                    failures=owner_record["failures"],
                    owner=frozen_owner,
                )
            )
            if frozen_owner == draft.name:
                summary = (
                    f"{draft.name} 已冻结：连续 {owner_record['failures']} 次失败（上限 "
                    f"{self.breaker.threshold}），代码语义指纹未变，不再尝试。"
                )
            else:
                summary = (
                    f"{draft.name} 已冻结：同一份内容在 {frozen_owner} 名下连续 "
                    f"{owner_record['failures']} 次失败（上限 {self.breaker.threshold}）；"
                    "换个名字不能重试。"
                )
            return self._result(
                draft, events=events, started=started, ok=False, decision="frozen",
                stage="breaker", error_code="skill_frozen",
                summary=summary,
                next_step="改代码或测试（AST 语义要变）再交，或人工 unlock；只改注释/空白/换名字无效。",
                breaker=self._breaker_view(owner_record),
            )
        if record["frozen"]:
            # A substantively different draft may try again; the new semantic
            # fingerprint is not in the frozen index, so this is an explicit
            # reopen rather than a one-byte bypass.
            self.breaker.unlock(draft.name)
            events.append(self._event("unfrozen", True, content=draft.content_sha256))
            self._update_state(draft.name, frozen=False, failures=0, last_error="")

        problems = self.static_check(draft)
        if problems:
            breaker = self._record_failure(
                draft.name,
                content=draft.content_sha256,
                semantic=semantic,
                error=problems[0]["detail"],
            )
            events.append(self._event("static", False, problems=problems))
            return self._result(
                draft, events=events, started=started, ok=False, decision="rejected",
                stage="static", error_code="static_check_failed",
                summary=f"静态检查拒绝：{problems[0]['where']} {problems[0]['detail']}",
                next_step=problems[0]["next_step"],
                problems=problems, breaker=breaker,
            )
        events.append(self._event("static", True))

        if draft.risk == "high":
            verdict = self.approver.approve(draft)
            events.append(self._event("approval", verdict.approved, **verdict.to_dict()))
            if not verdict.approved:
                return self._result(
                    draft, events=events, started=started, ok=False, decision="denied",
                    stage="approval", error_code="approval_denied",
                    summary=f"高风险技能被拒：{verdict.reason}",
                    next_step="把能力降到只读/纯计算，或等 CEO/红队审批器接上后重交；不要绕过审批。",
                    approval=verdict.to_dict(),
                    breaker=self._breaker_view(self.state(draft.name)),
                )
            approval = verdict.to_dict()
        else:
            approval = {"approved": True, "reason": "低风险：只读/纯计算，测试通过即自动安装", "reviewer": "policy"}

        report = self.sandbox_test(draft)
        events.append(self._event("tests", bool(report["ok"]), **{
            key: report[key] for key in ("ran", "failures", "errors", "skipped")
        }))
        if not report["ok"]:
            breaker = self._record_failure(
                draft.name, content=draft.content_sha256, semantic=semantic, error=report["detail"][-300:]
            )
            events.append(self._event("tests_detail", False, detail=report["detail"][-2000:]))
            return self._result(
                draft, events=events, started=started, ok=False, decision="rejected",
                stage="tests", error_code="tests_failed",
                summary=f"沙箱测试未通过（{report['ran']} 个用例，失败 {report['failures']}，错误 {report['errors']}）："
                        f"{_first_line(report['detail'])}",
                next_step=report["next_step"],
                tests=report, approval=approval, breaker=breaker,
            )

        if not allow_install:
            events.append(self._event("install", True, action="skipped", reason="shadow"))
            return self._result(
                draft, events=events, started=started, ok=False, decision="shadow",
                stage="shadow", error_code="",
                summary=(
                    f"影子模式：{draft.name} {draft.version} 静态检查与 {report['ran']} 个沙箱测试通过，"
                    "按开关不安装。"
                ),
                next_step="要真正装上，把 JARVIS_SELF_SKILL 设为 on 后重交同一份内容。",
                tests=report, approval=approval,
                breaker=self._breaker_view(self.state(draft.name)),
            )

        try:
            installed = self.install(draft)
        except SelfSkillError as exc:
            breaker = self._record_failure(
                draft.name, content=draft.content_sha256, semantic=semantic, error=exc.detail
            )
            events.append(self._event("install", False, code=exc.code, detail=exc.detail))
            return self._result(
                draft, events=events, started=started, ok=False, decision="rejected",
                stage="install", error_code=exc.code, summary=f"安装被拒：{exc.detail}",
                next_step=exc.next_step, tests=report, approval=approval, breaker=breaker,
            )
        except (OSError, ValueError, PermissionError) as exc:
            breaker = self._record_failure(
                draft.name, content=draft.content_sha256, semantic=semantic, error=f"{type(exc).__name__}: {exc}"
            )
            events.append(self._event("install", False, detail=f"{type(exc).__name__}: {exc}"))
            return self._result(
                draft, events=events, started=started, ok=False, decision="rejected",
                stage="install", error_code="install_failed",
                summary=f"安装失败：{type(exc).__name__}: {exc}",
                next_step="检查技能根目录权限与注册表一致性；已写入的包已回滚删除。",
                tests=report, approval=approval, breaker=breaker,
            )
        self._record_success(draft.name, content=draft.content_sha256, semantic=semantic)
        events.append(self._event("install", True, **installed))
        return self._result(
            draft, events=events, started=started, ok=True, decision="installed",
            stage="install", error_code="",
            summary=(
                f"已{'升级' if installed['action'] == 'upgrade' else '安装'} {draft.name} "
                f"{draft.version}（{draft.risk} 风险，{report['ran']} 个沙箱测试通过），可被调用。"
            ),
            next_step="",
            tests=report, approval=approval, install=installed,
            breaker=self._breaker_view(self.state(draft.name)),
        )

    # -- receipts --------------------------------------------------------
    def _event(self, stage: str, ok: bool, **payload: Any) -> dict[str, Any]:
        return {"stage": stage, "ok": bool(ok), "at_ms": self._clock(), **payload}

    def _breaker_view(self, record: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "failures": int(record.get("failures") or 0),
            "frozen": bool(record.get("frozen")),
            "trips": int(record.get("trips") or 0),
            "threshold": (
                self._breaker.threshold
                if self._breaker is not None
                else BREAKER_THRESHOLD
            ),
            "content_sha256": record.get("content_sha256") or "",
            "semantic_sha256": record.get("semantic_sha256") or "",
        }

    def _result(
        self,
        draft: SkillDraft,
        *,
        events: list[dict[str, Any]],
        started: int,
        ok: bool,
        decision: str,
        stage: str,
        summary: str,
        error_code: str = "",
        next_step: str = "",
        problems: list[dict[str, str]] | None = None,
        tests: Mapping[str, Any] | None = None,
        approval: Mapping[str, Any] | None = None,
        install: Mapping[str, Any] | None = None,
        breaker: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if next_step and not next_step.startswith("下一步"):
            next_step = f"下一步：{next_step}"
        return {
            "ok": bool(ok),
            "decision": decision,
            "stage": stage,
            "summary": _sanitize_text(summary, 2000),
            "next_step": _sanitize_text(next_step, 4000),
            "error_code": error_code,
            "mode": self.mode,
            "skill": draft.name,
            "version": draft.version,
            "risk": draft.risk,
            "capabilities": sorted(cap.value for cap in draft.capabilities),
            "hashes": draft.hashes(),
            "problems": list(problems or []),
            "tests": dict(tests or {}),
            "approval": dict(approval or {}),
            "install": dict(install or {"action": "none", "installed": False}),
            "breaker": dict(breaker or self._breaker_view({})),
            "elapsed_ms": max(0, self._clock() - started),
            "events": events,
        }


def _test_report(
    *,
    ok: bool,
    detail: str,
    next_step: str = "",
    report: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    values = dict(report or {})
    return {
        "ok": bool(ok),
        "ran": int(values.get("ran") or 0),
        "failures": int(values.get("failures") or 0),
        "errors": int(values.get("errors") or 0),
        "skipped": int(values.get("skipped") or 0),
        "detail": _sanitize_text(detail),
        "failure_details": [
            _sanitize_text(item, 800) for item in list(values.get("failure_details") or [])[:12]
        ],
        "error_details": [
            _sanitize_text(item, 800) for item in list(values.get("error_details") or [])[:12]
        ],
        "next_step": _sanitize_text(next_step, 2000),
    }


_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _sanitize_text(value: object, limit: int = 6000) -> str:
    """Strip terminal/JSON-hostile controls and cap untrusted test output.

    Test assertions are model-written text that comes back in the receipt.
    Removing control characters keeps logs and journals well-formed; the read
    guard in the harness prevents the more serious file-content channel.
    """
    return _CONTROL_CHARS.sub("", str(value))[:limit]


def _first_line(text: str) -> str:
    """First line worth quoting from unittest output (not the ``F`` progress)."""
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    for line in lines:
        if "Error" in line or line.startswith(("FAIL:", "ERROR:")):
            return line[:300]
    for line in lines:
        if set(line) <= set("F.Esx=-") or line.startswith(("====", "----", "Ran ", "FAILED", "OK")):
            continue
        return line[:300]
    return "（无输出）"


def _bump(version: str) -> str:
    core = version.split("-", 1)[0].split("+", 1)[0].split(".")
    try:
        numbers = [int(part) for part in core[:3]]
    except ValueError:
        return "1.0.1"
    while len(numbers) < 3:
        numbers.append(0)
    numbers[2] += 1
    return ".".join(str(number) for number in numbers)


__all__ = [
    "BREAKER_THRESHOLD",
    "DEFAULT_MODE",
    "DenyAllApprover",
    "AllowListApprover",
    "ENV_MODE",
    "ENV_ROOT",
    "MAX_CODE_BYTES",
    "MAX_SELF_SKILLS",
    "MAX_TESTS_BYTES",
    "MAX_VERSIONS_PER_SKILL",
    "MODES",
    "RUNTIME_FAILURE_THRESHOLD",
    "SelfSkillError",
    "SelfSkillPipeline",
    "SkillApprover",
    "SkillDraft",
    "SkillVerdict",
    "blocked_names",
    "content_sha256",
    "default_root",
    "mode_from_env",
    "self_evaluate",
]
