"""仓库根的 pytest 闸门：**宿主 pytest 不收集 ``vendor/``**。

``vendor/`` 里是搬入的上游代码（见 ``vendor/README.md``），只许在
``upstream_watch.run_vendor_tests()`` 的沙箱拷贝里跑。宿主 pytest 一旦收集或 import 它，
就等于在宿主执行搬入代码，所以这里直接不收集——用两条独立的钩子：

* ``collect_ignore``：连 ``vendor/`` 目录都不进去；
* ``pytest_ignore_collect``：兜住 ``pytest vendor/tests/test_x.py`` 这种点名收集。

沙箱副本里 ``vendor/.jarvis-vendor-sandbox`` 由入口现写，闸门判定为「在沙箱里」，
这时**不**忽略，搬入代码的测试才能在沙箱里正常收集。

判断逻辑与 ``vendor/_guard.py`` 是同一份：这里按文件路径加载它（不 ``import vendor``，
那条路本身会被守卫拦下）。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
VENDOR_DIR = ROOT / "vendor"


def _vendor_guard() -> Any | None:
    guard = VENDOR_DIR / "_guard.py"
    if not guard.is_file():
        return None
    spec = importlib.util.spec_from_file_location("_jarvis_vendor_root_guard", guard)
    if spec is None or spec.loader is None:  # pragma: no cover - 只有文件被删时才发生
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _host_must_ignore_vendor() -> bool:
    """宿主上为 True（要忽略 vendor/）；沙箱拷贝里为 False（允许收集）。"""
    guard = _vendor_guard()
    if guard is None:
        # 守卫文件不见了本身就是异常状态：宁可忽略，也不要在宿主上跑搬入代码。
        return VENDOR_DIR.is_dir()
    return bool(guard.sandbox_problem(VENDOR_DIR / "__init__.py"))


_HOST_IGNORES_VENDOR = _host_must_ignore_vendor()

collect_ignore = ["vendor"] if _HOST_IGNORES_VENDOR else []


def pytest_ignore_collect(collection_path: Path, config: Any) -> bool | None:
    """点名收集 ``vendor/...`` 时同样不收集（沙箱里放行）。"""

    if not _HOST_IGNORES_VENDOR:
        return None
    try:
        Path(collection_path).resolve().relative_to(VENDOR_DIR)
    except ValueError:
        return None
    return True


# --------------------------------------------------------------------------- #
# D6：顶层模块 ``jarvis`` 有两个同名实现——``src/jarvis/``（内核包）与
# ``packaging/jarvis.py``（产品 CLI）。PYTHONPATH 顺序决定解析到哪一个，而顺序错
# **不会报错**：只会让约 20 个 CLI 用例静默 AttributeError（"产品图标/launcher
# 有个属性不存在"这种，根因却指向导入错模块）。这里按本次收集的目标显式断言。
_SUITE_EXPECTATION = {
    "tests": ROOT / "src" / "jarvis" / "__init__.py",
    "packaging": ROOT / "packaging" / "jarvis.py",
}


def _expected_jarvis_for(targets: list[str]) -> Path | None:
    """只认**仓库顶层**的 tests/ 与 packaging/ 目录。

    早先写成「路径里含 /tests/ 就算 tests 套件」，结果 voice/tests/… 也被判成 tests 套件，
    于是用 voice 该有的顺序跑反而被闸门拦下（假阳性）。顶层目录才是那两个同名 jarvis
    真正分家的地方。
    """
    for suite, expected in _SUITE_EXPECTATION.items():
        for target in targets:
            normalised = target.replace("\\", "/").lstrip("./")
            if normalised == suite or normalised.startswith(suite + "/"):
                return expected if expected.exists() else None
    return None


def pytest_configure(config: Any) -> None:
    """顺序错就红：断言 ``import jarvis`` 解析到本套件该用的那个实现。"""
    targets = [str(arg) for arg in (config.invocation_params.args or [])]
    expected = _expected_jarvis_for(targets)
    if expected is None:
        return
    # 用 find_spec 而不是 import：真的 import 会把解析结果缓存进 sys.modules，
    # 于是随后需要「另一个 jarvis」（内核包 src/jarvis）的用例会拿到缓存里的模块对象，
    # 报 "'jarvis' is not a package"。find_spec 只解析、不执行、不缓存。
    try:
        spec = importlib.util.find_spec("jarvis")
    except (ImportError, ValueError):  # pragma: no cover - 缺模块由用例自己报
        return
    origin = getattr(spec, "origin", None) if spec is not None else None
    if not origin:
        return
    resolved = Path(origin).resolve()
    if resolved != expected.resolve():
        import pytest  # noqa: PLC0415

        raise pytest.UsageError(
            "PYTHONPATH 顺序错了：`import jarvis` 解析到 "
            f"{resolved}，但本套件需要 {expected}。"
            "请用 run_gates.command（tests 用 src:packaging:.，packaging 用 packaging:src:.）；"
            "顺序错不会报错，只会让约 20 个 CLI 用例静默 AttributeError。"
        )
