"""fail-first：uid 没有 passwd 条目时，shortcut_studio 仍必须能被 import。

2026-11-25 实测：本机（uid 501 无 passwd 条目）收集 packaging/test_root_exec.py 时
直接 KeyError: 'getpwuid(): uid not found: 501' —— 因为 TOOLKIT_DIR 在**模块级**
调了 pwd.getpwuid。这条用例锁住那个行为。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import shortcut_studio as ss


def test_real_home_survives_missing_passwd(monkeypatch: pytest.MonkeyPatch) -> None:
    import pwd

    def boom(uid: int):
        raise KeyError(f"getpwuid(): uid not found: {uid}")

    monkeypatch.setattr(pwd, "getpwuid", boom)
    home = ss._real_home()
    assert isinstance(home, Path)
    assert str(home)


def test_import_without_passwd_entry() -> None:
    """子进程里先把 pwd.getpwuid 换成抛 KeyError，再 import 模块。"""
    code = (
        "import pwd\n"
        "def boom(uid):\n"
        "    raise KeyError('getpwuid(): uid not found: %d' % uid)\n"
        "pwd.getpwuid = boom\n"
        "import shortcut_studio\n"
        "print('import-ok', shortcut_studio.TOOLKIT_DIR)\n"
    )
    here = Path(__file__).resolve().parent
    env = dict(os.environ)
    env["PYTHONPATH"] = str(here) + os.pathsep + env.get("PYTHONPATH", "")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         env=env, timeout=120)
    assert out.returncode == 0, out.stderr[-800:]
    assert "import-ok" in out.stdout
