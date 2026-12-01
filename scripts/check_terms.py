"""Static term check: no fourth meaning of "session" sneaks into new code (ADR-0013).

Scans Python identifiers matching ``*session*`` and reports every one that is not
in ``ALLOWED_SESSION_TOKENS``. Default target: files changed since the P0 baseline
tag; falls back to the whole ``packaging/`` tree when git or the tag is missing.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

BASELINE_TAG = "baseline/timeline-session-p0"

_SESSION_TOKEN = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*[Ss]ession[A-Za-z0-9_]*\b")

#: 允许的标识符：ADR-0013 的三条旧含义改名后的名字 + 新 Session 实体的公开标识符。
ALLOWED_SESSION_TOKENS: frozenset[str] = frozenset(
    {
        # 新 Session 实体（session.db / P1–P4 模块）
        "session",
        "sessions",
        "session_id",
        "session_ids",
        "parent_session_id",
        "session_registry",
        "session_router",
        "session_context",
        "session_lifecycle",
        "session_summary",
        "session_upkeep",
        "session_events",
        "session_links",
        "session_refs",
        "session_search",
        "session_db",
        "session_mode",
        "session_ref",
        "session_refs_by_session",
        "session_events_by_session",
        "session_events_idem",
        "session_state",
        "session_kind",
        "session_title",
        "session_goal",
        "session_key",
        "sessions_by_state",
        "sessions_by_kind",
        # 时间线技术会话（旧含义 1，已改称 timeline 的那部分保留原名不改）
        "timeline_identity",
        "timeline_context",
        "timeline_tail",
        "append_timeline",
        "timeline_msg",
        "timeline_messages",
        # 任务引擎执行会话 / 运行期会话（旧含义 2、3）
        "task_session",
        "task_sessions",
        "run_session",
        "agent_session",
        "socket_session",
        "http_session",
        "requests_session",
        "client_session",
        "ClientSession",
        "Session",
        "SessionFactory",
        "AsyncSession",
        "sessionmaker",
        # 术语检查自身与附录 A 参数名
        "_SESSION_TOKEN",
        "ALLOWED_SESSION_TOKENS",
        "_STRONG_TOKENS",
        "EVAL_SESSION_SIZE",
        # 既有代码里的历史名字（编号 4 含义之前就存在，先收编白名单）
        "SessionDbCopyIncomplete",
        "set_agent_session",
        "SELFTEST_SESSION_PREFIX",
        "session_state_path",
        "session_file",
        "session_dir",
    }
)


#: 带限定词的白名单词：出现在复合标识符的任一段里即视为合规（如
#: ``test_session_id_absent_by_default`` 含 ``session_id``）。裸 ``session`` 不算，
#: 否则 ``timeline_session`` 会被放过。
_STRONG_TOKENS = frozenset(token for token in ALLOWED_SESSION_TOKENS if "_" in token)


def _allowed(token: str, allowed: frozenset[str]) -> bool:
    if token in allowed:
        return True
    strong = frozenset(name for name in allowed if "_" in name)
    return any(name in token for name in strong)


def _tokens(path: Path) -> list[tuple[int, str]]:
    """(line, identifier) pairs for every ``*session*`` identifier in ``path``."""
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    found: list[tuple[int, str]] = []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        for number, line in enumerate(source.splitlines(), start=1):
            for token in _SESSION_TOKEN.findall(line):
                found.append((number, token))
        return found
    for node in ast.walk(tree):
        if isinstance(
            node,
            (
                ast.Name,
                ast.Attribute,
                ast.arg,
                ast.ClassDef,
                ast.FunctionDef,
                ast.AsyncFunctionDef,
                ast.keyword,
            ),
        ):
            name = (
                node.id
                if isinstance(node, ast.Name)
                else (
                    node.attr
                    if isinstance(node, ast.Attribute)
                    else (
                        node.arg
                        if isinstance(node, ast.arg)
                        else (
                            node.name
                            if isinstance(
                                node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
                            )
                            else node.arg
                        )
                    )
                )
            )
            if isinstance(name, str) and "session" in name.lower():
                found.append((getattr(node, "lineno", 0), name))
    return found


def scan(paths: list[Path], *, allowlist: frozenset[str] | None = None) -> list[dict[str, str]]:
    """Return violations as ``[{"file","line","token","hint"}]``; never raises."""
    allowed = ALLOWED_SESSION_TOKENS if allowlist is None else allowlist
    violations: list[dict[str, str]] = []
    for path in paths:
        path = Path(path)
        seen: set[str] = set()
        for line, token in _tokens(path):
            if _allowed(token, allowed) or token in seen:
                continue
            seen.add(token)
            violations.append(
                {
                    "file": str(path),
                    "line": str(line),
                    "token": token,
                    "hint": "第四种 session 含义？见 ADR-0013，补术语表与白名单后再合入",
                }
            )
    return violations


def changed_python_files(root: Path) -> list[Path]:
    """Python files changed since the baseline tag (falls back to ``packaging/``)."""
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "diff", "--name-only", BASELINE_TAG, "--", "*.py"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if out.returncode != 0:
            raise RuntimeError(out.stderr.strip()[:200])
        names = [line.strip() for line in out.stdout.splitlines() if line.strip()]
        if not names:
            return []
        return [root / name for name in names if (root / name).is_file()]
    except Exception:
        return sorted((root / "packaging").glob("*.py"))


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    root = Path(args[0]).resolve() if args else Path(__file__).resolve().parents[1]
    violations = scan(changed_python_files(root))
    for item in violations:
        print(f"{item['file']}:{item['line']}: {item['token']} -- {item['hint']}")
    if violations:
        print(f"{len(violations)} violation(s)")
        return 1
    print("0 violations")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
