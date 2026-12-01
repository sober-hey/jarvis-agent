"""静态 import 闭包：检查新模块能否从生产入口走到（A-R2 §5 验收项）。

只做 AST 静态分析：不 import 任何产品模块，不启动服务，不读数据根。
入口固定为五个进程入口模块；沿 `import X` / `from X import ...` / 函数内延迟 import
一路展开，看目标模块是否在闭包内。
"""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path

ENTRIES = ("jarvis_daemon", "web_server", "mail_bridge", "chat_entry", "supervisor")

TARGETS = (
    "knowledge_base",
    "conflict_check",
    "blackboard",
    "priority",
    "retry_policy",
    "item_ledger",
    "reminder_engine",
    "stall_detector",
    "autonomy_loop",
    "requirement_check",
    "confirm_policy",
    "decision_inbox",
    "acceptance_ledger",
    "file_lease",
    "agent_quota",
    "session_lifecycle",
    "memory_index",
)


def _module_files(root: Path) -> dict[str, Path]:
    """模块名 -> 源文件。packaging/ 与 src/ 两个搜索根（同名时 packaging 优先）。"""
    found: dict[str, Path] = {}
    for base in (root / "src", root / "packaging"):
        for path in base.rglob("*.py"):
            found[path.stem] = path
    return found


def _imports_of(path: Path) -> set[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".")[-1])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                names.add(node.module.split(".")[-1])
            for alias in node.names:
                names.add(alias.name.split(".")[-1])
    return names


def closure(root: Path, entries: tuple[str, ...] = ENTRIES) -> dict[str, list[str]]:
    """Return {module: [import chain from an entry]} for every reachable module."""
    files = _module_files(root)
    seen: dict[str, list[str]] = {}
    queue: list[tuple[str, list[str]]] = [(entry, [entry]) for entry in entries if entry in files]
    for entry, chain in queue:
        seen.setdefault(entry, chain)
    index = 0
    while index < len(queue):
        name, chain = queue[index]
        index += 1
        path = files.get(name)
        if path is None:
            continue
        for dep in _imports_of(path):
            if dep in files and dep not in seen:
                seen[dep] = chain + [dep]
                queue.append((dep, chain + [dep]))
    return seen


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--targets", nargs="*", default=list(TARGETS))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    reached = closure(args.root)
    report = {
        name: {"reachable": name in reached, "chain": reached.get(name, [])}
        for name in args.targets
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    missing = []
    for name, item in report.items():
        if item["reachable"]:
            print(f"REACHABLE   {name}  via {' -> '.join(item['chain'])}")
        else:
            missing.append(name)
            print(f"UNREACHABLE {name}")
    print(
        f"\n可达 {len(report) - len(missing)} / {len(report)}；不可达：{', '.join(missing) or '无'}"
    )
    return 0 if not missing else 1


if __name__ == "__main__":
    raise SystemExit(main())
