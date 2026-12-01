"""A-R3-§4-3：把 integration_registry 的历史欠账一次补齐（只登记真实 import 边）。

做三件事，全部以源码为准，不虚构边：
1. 未登记模块 → 生成声明（kind 按证据粗分；deps 只取「已登记组件且源码里真有 import」的边）；
2. 缺 ``self_evaluate`` 的非 core 模块 → 追加一个静态实现（不读库、不联网、不读环境）；
3. 已登记组件被 ``_scan_undeclared_imports`` 报出的缺边 → 按源码证据补进 dependencies。

用法：``python scripts/registry_debt_cleanup.py --check`` 只报告；``--apply`` 落盘。
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging"
REGISTRY = PACKAGING / "integration_registry.py"

#: kind 粗分（按模块名前缀/证据；契约只校验枚举合法与真实边，判据写在交接文件里）
EXTERNAL_PREFIXES = (
    "alipay_",
    "android_",
    "app_",
    "coupon_",
    "ride_",
    "watch_",
    "chelaile",
    "order_flow",
    "spend_",
    "recording_upload",
    "health_upload",
    "mobile_approval",
    "hermes_budget",
    "archive_baidu",
    "shortcut_",
    "voice_",
)
TOOL_PREFIXES = (
    "path_guard",
    "redact_util",
    "seatbelt",
    "mac_sandbox",
    "launcher_diagnostics",
    "cron_runner",
    "attempt_reconcile",
    "spine_why",
    "spine_cli",
)
OBSERVABILITY_PREFIXES = (
    "model_recommendations",
    "approval_view",
    "approval_reason",
    "model_alerts",
)


def _kind_for(stem: str) -> str:
    name = stem.lower()
    if name.startswith(OBSERVABILITY_PREFIXES):
        return "OBSERVABILITY"
    if name.startswith(TOOL_PREFIXES):
        return "TOOL"
    if name.startswith(EXTERNAL_PREFIXES):
        return "EXTERNAL"
    return "FEATURE"


def _domain_for(stem: str) -> str:
    return _kind_for(stem).lower() + "_module"


def _imports(path: Path) -> set[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return set()
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name.split(".")[-1])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                found.add(node.module.split(".")[-1])
            for alias in node.names:
                found.add(alias.name)
    return found


def _registered_ids() -> tuple[set[str], dict[str, tuple[str, tuple[str, ...]]]]:
    """解析 _DECLARATIONS，返回 id 集合与 id -> (kind, deps)。"""
    tree = ast.parse(REGISTRY.read_text(encoding="utf-8"))
    out: dict[str, tuple[str, tuple[str, ...]]] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        target = node.targets[0]
        if not (isinstance(target, ast.Name) and target.id == "_DECLARATIONS"):
            continue
        for element in node.value.elts:
            values = element.elts
            identity = ast.literal_eval(values[0])
            kind = ast.literal_eval(values[1])
            deps = tuple(ast.literal_eval(values[2]))
            out[identity] = (kind, deps)
    return set(out), out


def _tests_for(stem: str) -> tuple[str, ...]:
    found: list[str] = []
    if (PACKAGING / f"test_{stem}.py").is_file():
        found.append(f"test_{stem}.py")
    for path in sorted((ROOT / "tests").rglob(f"test_{stem}.py")):
        found.append(str(path.relative_to(ROOT)))
    for path in sorted((ROOT / "voice" / "tests").rglob(f"test_{stem}.py")):
        found.append(str(path.relative_to(ROOT)))
    return tuple(dict.fromkeys(found))


def _unregistered() -> list[Path]:
    sys.path.insert(0, str(PACKAGING))
    import test_integration_contract as contract

    names = contract.unregistered_modules(contract.ROOT, contract.REGISTRY)
    return [contract.ROOT / name for name in names]


def _declaration_block(stem: str, deps: tuple[str, ...], tests: tuple[str, ...]) -> str:
    kind = _kind_for(stem)
    deps_src = "(" + ", ".join(f'"{d}"' for d in deps) + ("," if len(deps) == 1 else "") + ")"
    tests_src = "(" + ", ".join(f'"{t}"' for t in tests) + ("," if len(tests) == 1 else "") + ")"
    note = (
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；"
        "边只登记源码里存在的 import）。"
    )
    return f'''    (
        "{stem}",
        "{kind}",
        {deps_src},
        True,
        None,
        (),
        (),
        None,
        {tests_src},
        "{note}",
    ),
'''


def _insert_declarations(blocks: list[str]) -> None:
    text = REGISTRY.read_text(encoding="utf-8")
    tree = ast.parse(text)
    end_line = None
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "_DECLARATIONS"
        ):
            end_line = node.value.end_lineno
    assert end_line is not None
    lines = text.split("\n")
    # 闭合括号那一行是 `)`；在它之前插入
    insert_at = end_line - 1
    assert lines[insert_at].strip() == ")", lines[insert_at]
    lines[insert_at:insert_at] = ["".join(blocks).rstrip("\n")]
    REGISTRY.write_text("\n".join(lines), encoding="utf-8")


SELF_EVALUATE = '''

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "{module}",
        "domain": "{domain}",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
'''


def _ensure_self_evaluate(paths: list[Path]) -> list[str]:
    added: list[str] = []
    for path in paths:
        text = path.read_text(encoding="utf-8")
        if "def self_evaluate" in text:
            continue
        block = SELF_EVALUATE.replace("{module}", path.stem).replace(
            "{domain}", _domain_for(path.stem)
        )
        path.write_text(text.rstrip("\n") + block, encoding="utf-8")
        added.append(path.stem)
    return added


def _all_component_sources() -> list[Path]:
    """所有已登记非 core 组件的源文件（用于补 self_evaluate）。"""
    sys.path.insert(0, str(PACKAGING))
    import test_integration_contract as contract

    paths: list[Path] = []
    for component in contract.REGISTRY.list():
        if component.core:
            continue
        for source in component.source_paths:
            path = contract.REGISTRY.resolve_source(source)
            if path.is_file() and path.suffix == ".py":
                paths.append(path)
    return sorted(set(paths))


def _add_missing_edges() -> list[tuple[str, str]]:
    """把契约测试报出的 ``reads_from: undeclared import of X`` 逐条补进 dependencies。"""
    sys.path.insert(0, str(PACKAGING))
    import test_integration_contract as contract

    issues = contract.REGISTRY.validate_all()
    missing: dict[str, list[str]] = {}
    for identity, items in issues.items():
        for item in items:
            prefix = "reads_from: undeclared import of "
            if item.startswith(prefix):
                missing.setdefault(identity, []).append(item[len(prefix) :].split(" ")[0])
    return _rewrite_edges(missing)


def _rewrite_edges(missing: dict[str, list[str]]) -> list[tuple[str, str]]:
    text = REGISTRY.read_text(encoding="utf-8")
    tree = ast.parse(text)
    lines = text.split("\n")
    changes: list[tuple[str, str]] = []
    edits: list[tuple[int, int, str]] = []
    for node in tree.body:
        if not (
            isinstance(node, ast.Assign)
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "_DECLARATIONS"
        ):
            continue
        for element in node.value.elts:
            identity = ast.literal_eval(element.elts[0])
            deps_node = element.elts[2]
            current = tuple(ast.literal_eval(deps_node))
            wanted = [dep for dep in missing.get(identity, []) if dep not in current]
            if not wanted:
                continue
            names = sorted(set(current) | set(wanted))
            rendered = (
                "(" + ", ".join(f'"{n}"' for n in names) + ("," if len(names) == 1 else "") + "),"
            )
            indent = " " * deps_node.col_offset
            edits.append((deps_node.lineno - 1, deps_node.end_lineno - 1, indent + rendered))
            changes.extend((identity, dep) for dep in wanted)
    for start, end, rendered in sorted(edits, reverse=True):
        lines[start : end + 1] = [rendered]
    REGISTRY.write_text("\n".join(lines), encoding="utf-8")
    return changes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)

    pending = _unregistered()
    ids, table = _registered_ids()
    report: dict[str, object] = {"unregistered": [p.name for p in pending]}
    if not args.apply:
        for path in pending:
            imports = _imports(path)
            deps = tuple(sorted(d for d in imports if d in ids and d != path.stem))
            report[path.stem] = {
                "kind": _kind_for(path.stem),
                "deps": deps,
                "tests": _tests_for(path.stem),
            }
        print(json.dumps(report, ensure_ascii=False, indent=2)[:6000])
        return 0

    # 1) 声明（deps 用「当前已登记 id」这一步的真实 import；后续轮会补全互相之间的边）
    blocks: list[str] = []
    for path in pending:
        deps = tuple(sorted(d for d in _imports(path) if d in ids and d != path.stem))
        blocks.append(_declaration_block(path.stem, deps, _tests_for(path.stem)))
    if blocks:
        _insert_declarations(blocks)
    print(f"declared {len(blocks)} modules")

    # 2) self_evaluate（新登记的模块；非 core 必须有实现）
    added = _ensure_self_evaluate(_all_component_sources())
    print(f"added self_evaluate to {len(added)} modules")

    # 3) 缺边（含新登记模块之间、以及既有组件的欠账）
    print("dependency edges are handled by scripts/registry_edges_cleanup.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
