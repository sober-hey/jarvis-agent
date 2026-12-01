"""`src/jarvis/` 边界守卫：活接缝之外一律不许 import，草案必须自带状态标记。

定位写在 ``docs/contracts/SRC_JARVIS_PLACEMENT.md``；本文件把那篇文档变成会失败的测试。

为什么需要：``src/jarvis/`` 里同时住着「真实产品路径用到的接缝」和「早期 K0/K1 的冻结草案」。
草案里最危险的是 ``approval.py``（自述 *Records are advisory, NOT execution grants*）——
它有 18KB 实现，被谁顺手 import 一下就会把「草案记录」当成「执行授权」。所以边界必须是
**可执行**的，不能只写在文档里。

三条断言：
1. ``packaging/``（非测试）对 ``jarvis.*`` 的 import 必须全部落在活接缝白名单内；
2. 白名单之外的 ``src/jarvis`` 顶层模块，docstring 开头必须有状态标记（DRAFT/NOT_APPROVED/…）；
3. 白名单里的模块必须真的存在（防止白名单腐化成历史遗留）。
"""

from __future__ import annotations

import ast
from pathlib import Path

PACKAGING = Path(__file__).resolve().parent
PROJECT = PACKAGING.parent
SRC_JARVIS = PROJECT / "src" / "jarvis"

#: 允许被产品路径 import 的接缝（改这里 = 一次显式决定，必须同时更新定位文档）。
LIVE_SEAMS = (
    "jarvis.k0",                  # K0 任务运行时（contract/errors/journal/live/runner/self_dispatch）
    "jarvis.mode",                # 运行模式
    "jarvis.k1_approval_outbox",  # 邮件批复的持久化与接线
    "jarvis.k1_self_review",      # 自审规则分级 + 独立模型复核
)

#: 草案模块 docstring 里必须出现的状态标记之一。
DRAFT_MARKERS = ("DRAFT", "NOT_APPROVED", "NOT_FROZEN", "runtime_enabled=False", "未接线", "保留，未接线")


def _is_live_seam(module: str) -> bool:
    return any(module == seam or module.startswith(seam + ".") for seam in LIVE_SEAMS)


def _jarvis_imports(path: Path) -> set[str]:
    """静态抓一个文件里对 ``jarvis.*`` 的 import（不执行任何代码）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] == "jarvis":
            found.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "jarvis":
                    found.add(alias.name)
    return found


def test_packaging_imports_only_live_seams():
    violations: dict[str, list[str]] = {}
    for path in sorted(PACKAGING.glob("*.py")):
        if path.name.startswith("test_"):
            continue
        for module in _jarvis_imports(path):
            if not _is_live_seam(module):
                violations.setdefault(module, []).append(path.name)
    assert not violations, f"产品代码 import 了非活接缝的 jarvis 模块: {violations}"


def test_every_live_seam_exists():
    missing = [seam for seam in LIVE_SEAMS if not _module_exists(seam)]
    assert not missing, f"白名单里的接缝在 src/ 里不存在（白名单腐化）: {missing}"


def _module_exists(module: str) -> bool:
    parts = module.split(".")[1:]  # 去掉 "jarvis"
    target = SRC_JARVIS.joinpath(*parts)
    return target.with_suffix(".py").exists() or (target / "__init__.py").exists()


def _live_top_level() -> set[str]:
    """白名单对应的 ``src/jarvis`` 顶层模块名。"""
    return {seam.split(".")[1] for seam in LIVE_SEAMS}


def test_unlisted_modules_declare_draft_status():
    """白名单之外的顶层模块必须自报「我是草案」，否则守卫失败。"""
    live = _live_top_level()
    missing: list[str] = []
    for path in sorted(SRC_JARVIS.glob("*.py")):
        if path.stem in live or path.name == "__init__.py":
            continue
        head = path.read_text(encoding="utf-8")[:1200]
        if not any(marker in head for marker in DRAFT_MARKERS):
            missing.append(path.name)
    assert not missing, f"这些草案模块没有状态标记（无法判断能不能用）: {missing}"


def test_placement_doc_lists_same_seams():
    """定位文档里的活接缝表必须与代码里的白名单同源，避免文档漂移。"""
    doc = (PROJECT / "docs" / "contracts" / "SRC_JARVIS_PLACEMENT.md").read_text(encoding="utf-8")
    for seam in LIVE_SEAMS:
        assert seam in doc, f"定位文档没有列出活接缝 {seam}"
