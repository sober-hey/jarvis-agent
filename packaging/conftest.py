"""pytest 引导：让 packaging/ 的测试能找到隔离出去的语音子系统。

语音模块已从 packaging/ 迁到仓库根 voice/（见 voice/README.md）。
这里把 voice/ 追加到 sys.path，保持既有 `import voice`、`from voice_x import ...`
写法不变；追加而不是前插，避免 voice/ 下的同名文件盖住 packaging/ 的模块。

`private_scratch_base()` 在 evidence_support 里实现：测试夹具需要的
“属当前用户、0700、非共享父目录”私有根目录。产品守卫
（product_home.validate_root）只要求最近已存在的父目录 user-owned 且无
group/other 写位，`mkdtemp` 创建的目录天然满足，因此夹具不再需要硬编码
macOS 路径（/private/tmp、/Users/sober/...）或依赖真实 `~/.jarvis` 的权限。
放在 evidence_support 而不是只放 conftest，是因为 `from conftest import ...`
在 sys.path 含 packaging/soak 时会解析到 packaging/soak/conftest.py。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

VOICE_DIR = Path(__file__).resolve().parent.parent / "voice"
if VOICE_DIR.is_dir() and str(VOICE_DIR) not in sys.path:
    sys.path.append(str(VOICE_DIR))

PACKAGING_DIR = Path(__file__).resolve().parent
if str(PACKAGING_DIR) not in sys.path:
    # pytest imports this conftest as packaging.conftest, which leaves the
    # package directory off sys.path; fixtures import sibling modules by name.
    sys.path.insert(0, str(PACKAGING_DIR))

from evidence_support import private_scratch_base  # noqa: E402,F401  (re-exported for fixtures)

# --------------------------------------------------------------------------- #
# 红队回执密钥隔离
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="session")
def redteam_receipt_key(tmp_path_factory):
    """整包共用的假回执密钥路径（不存在时由被测代码生成 0600 文件）。

    普通评审回执现在也签 HMAC；如果不隔离，测试进程会去默认的
    ``/etc/jarvis`` 建密钥（拿到权限就是污染真密钥目录，拿不到就是「密钥缺失」）。
    """

    return str(tmp_path_factory.mktemp("redteam-receipts") / "receipt.key")


@pytest.fixture(autouse=True)
def _isolated_redteam_receipt_key(redteam_receipt_key, monkeypatch):
    """所有 packaging 测试默认用临时密钥目录；需要缺失密钥的测试自己覆盖此变量。"""

    monkeypatch.setenv("JARVIS_REDTEAM_RECEIPT_KEY", redteam_receipt_key)


# --------------------------------------------------------------------------- #
# 不往 vendor 源码树里写字节码（事故 2026-11-14）
# --------------------------------------------------------------------------- #
# 有测试把 components/agent_engine/upstream 插进 sys.path 并 import 其中的模块，
# 于是 .pyc 被写回 vendor 树，VENDOR_MANIFEST 的整树指纹失配，整晚对话不可用。
# 守卫要求：缓存目录必须是**当前用户私有的 0700 目录**（不能用 /tmp 下可预测的共享路径，
# 否则别的本地用户可以预先占位并投毒 —— r1 finding 1），且绝不能落在 vendor 树内
# （继承来的 PYTHONPYCACHEPREFIX 若指向树内必须改掉 —— r1 finding 2）。
import os as _os  # noqa: E402
import stat as _stat  # noqa: E402
import tempfile as _tempfile  # noqa: E402

sys.dont_write_bytecode = True

_VENDOR_TREE = Path(__file__).resolve().parent.parent / "components/agent_engine/upstream"


def _private_pycache_prefix() -> str:
    root = Path(_tempfile.mkdtemp(prefix="jarvis-pycache-"))
    _os.chmod(root, 0o700)
    info = _os.stat(root)
    if not _stat.S_ISDIR(info.st_mode) or info.st_uid != _os.geteuid() or info.st_mode & 0o077:
        raise RuntimeError("pycache prefix must be a private 0700 directory")
    return str(root)


def _prefix_is_unsafe(value: str) -> bool:
    """Reject a cache prefix that is in the tree, not ours, or group/other writable.

    An inherited ``PYTHONPYCACHEPREFIX`` pointing at a shared writable directory
    lets another local user plant bytecode the interpreter would happily use
    (r2 finding 1), which is exactly the trust problem this guard exists for.
    """

    try:
        candidate = Path(value)
        resolved = candidate.resolve()
        info = resolved.stat()
    except (OSError, ValueError):
        return True
    vendor = _VENDOR_TREE.resolve()
    if resolved == vendor or vendor in resolved.parents:
        return True
    if not _stat.S_ISDIR(info.st_mode):
        return True
    if info.st_uid != _os.geteuid() or info.st_mode & 0o077:
        return True
    # Every ancestor must be un-writable by others (or be a sticky shared dir such
    # as /tmp): otherwise another user can rename the directory in and put a
    # poisoned cache at the same path (r5 finding 1).
    for parent in resolved.parents:
        try:
            ancestor = parent.stat()
        except OSError:
            return True
        if ancestor.st_mode & 0o022 and not (ancestor.st_mode & 0o1000):
            return True
    return False


_inherited = _os.environ.get("PYTHONPYCACHEPREFIX")
if not _inherited or _prefix_is_unsafe(_inherited):
    _inherited = _private_pycache_prefix()
else:
    # A relative value (e.g. ".") would be re-resolved by every child in *its* cwd,
    # which may well be the vendor tree (r4 finding 2): store the absolute form.
    _inherited = str(Path(_inherited).resolve())
_os.environ["PYTHONPYCACHEPREFIX"] = _inherited
# The env var only affects future interpreters; the running pytest process reads
# sys.pycache_prefix (r3 finding 3), so point both at the same private directory.
sys.pycache_prefix = _inherited
