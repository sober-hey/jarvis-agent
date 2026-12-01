"""``vendor/`` 自己的 pytest 闸门：宿主上收集它就直接炸。

仓库根的 ``conftest.py`` 会在宿主 pytest 里忽略整个 ``vendor/``，但那条只对「从仓库根收集」生效；
如果有人点名收集 ``vendor/``，pytest 会**先加载**这里的 conftest，根 conftest 的忽略钩子救不了。
所以这里再放一道：按文件路径加载同一份 ``_guard.py``（不 ``import vendor``，那条路会被守卫拦下），
不在沙箱里就在收集阶段抛，直接失败、不静默跳过。

与 ``_guard.py`` 一样必须能被 3.6 的 python 导入：不用 ``from __future__ import annotations``。
"""

import importlib.util
import os

_GUARD_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_guard.py")
_SPEC = importlib.util.spec_from_file_location("_jarvis_vendor_pytest_guard", _GUARD_PATH)
if _SPEC is None or _SPEC.loader is None:  # pragma: no cover - 只有在文件被删掉时才发生
    raise RuntimeError("vendor guard is missing: %s" % _GUARD_PATH)
_GUARD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_GUARD)

_GUARD.assert_sandboxed(_GUARD_PATH)
