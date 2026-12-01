"""A-R3-§4-3 第二步：补 dependencies 边（只改 deps，元素跨界时整元重写）。

为什么单独一支脚本：有些声明的 dependencies 元组与 id/kind 写在同一行、并跨多行，
按「行」替换会把 id/kind 一起吃掉（第一版就踩了这个坑）。规则：
- deps 元组从元素自己的行开始（`deps.lineno == element.lineno`）→ 只替换那几行；
- 否则（元素跨行）→ 用解析出来的 10 个字段重写整个元素，只把 deps 换掉。
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "packaging"
REGISTRY = PACKAGING / "integration_registry.py"


def _issues() -> dict[str, list[str]]:
    sys.path.insert(0, str(PACKAGING))
    import test_integration_contract as contract

    missing: dict[str, list[str]] = {}
    for identity, items in contract.REGISTRY.validate_all().items():
        for item in items:
            prefix = "reads_from: undeclared import of "
            if item.startswith(prefix):
                missing.setdefault(identity, []).append(item[len(prefix) :].split(" ")[0])
    return missing


def _render(names: tuple[str, ...]) -> str:
    inner = ", ".join(f'"{name}"' for name in names)
    if len(names) == 1:
        inner += ","
    return f"({inner})"


def _element_text(values: list) -> str:
    identity, kind, deps, evaluate, capability, cats, kg, ui, tests, note = values
    cats_src = _render(tuple(cats))
    kg_src = _render(tuple(kg))
    tests_src = _render(tuple(tests))
    capability_src = "None" if capability is None else repr(capability)
    ui_src = "None" if ui is None else repr(ui)
    return (
        "    (\n"
        f'        "{identity}",\n'
        f'        "{kind}",\n'
        f"        {_render(tuple(deps))},\n"
        f"        {bool(evaluate)},\n"
        f"        {capability_src},\n"
        f"        {cats_src},\n"
        f"        {kg_src},\n"
        f"        {ui_src},\n"
        f"        {tests_src},\n"
        f"        {note!r},\n"
        "    ),"
    )


def main() -> int:
    missing = _issues()
    if not missing:
        print("no missing edges")
        return 0
    text = REGISTRY.read_text(encoding="utf-8")
    tree = ast.parse(text)
    lines = text.split("\n")
    edits: list[tuple[int, int, str, tuple[str, str]]] = []
    for node in tree.body:
        if not (
            isinstance(node, ast.Assign)
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "_DECLARATIONS"
        ):
            continue
        for element in node.value.elts:
            values = [ast.literal_eval(item) for item in element.elts]
            identity = values[0]
            wanted = [dep for dep in missing.get(identity, []) if dep not in values[2]]
            if not wanted:
                continue
            values[2] = tuple(sorted(set(values[2]) | set(wanted)))
            deps_node = element.elts[2]
            if deps_node.lineno == element.lineno and deps_node.end_lineno == element.end_lineno:
                # 元素本身就在一行内：整体重写这一行（保留其余字段文本）
                start, end = element.lineno - 1, element.end_lineno - 1
                rendered = _element_text(values)
            elif deps_node.lineno != element.lineno:
                # id/kind 与 deps 同行（跨行元组）：整元重写，注释会随之外移
                start, end = element.lineno - 1, element.end_lineno - 1
                rendered = _element_text(values)
            else:
                start, end = deps_node.lineno - 1, deps_node.end_lineno - 1
                indent = " " * deps_node.col_offset
                rendered = indent + _render(values[2]) + ","
            edits.append((start, end, rendered, (identity, wanted[0])))
    touched = []
    for start, end, rendered, tag in sorted(edits, reverse=True):
        lines[start : end + 1] = rendered.split("\n")
        touched.append(tag)
    REGISTRY.write_text("\n".join(lines), encoding="utf-8")
    ast.parse(REGISTRY.read_text(encoding="utf-8"))
    print(f"rewrote {len(touched)} declarations; syntax OK")
    print(touched[:10])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
