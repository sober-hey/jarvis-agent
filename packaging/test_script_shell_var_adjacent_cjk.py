"""fail-first：shell 脚本里 `$var` 紧挨中文会被 bash 当成变量名的一部分。

2026-11-25 实测：`scripts/backup_server.sh` 里
    [ -z "$links" ] || { echo "FATAL: 配置快照目录含符号链接 $links（拒绝复制链接）"; ... }
被 bash 解析成变量 `links（拒绝复制链接）`，`set -u` 下直接
`links（: unbound variable` —— 本该打印的 fail-closed 提示永远出不来，
备份阶段半路中止。改成 `${links}` 才正确。

这条用例把整类问题钉住：scripts/ 下任何 shell 脚本都不允许出现
`$name` 后面紧跟非 ASCII 字符（必须写 `${name}`）。
"""
from __future__ import annotations

import re
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
PATTERN = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)(?=[^\x00-\x7F])")


def _shell_files() -> list[Path]:
    return sorted(p for p in SCRIPTS.rglob("*")
                  if p.is_file() and p.suffix in {".sh", ".bash"} and "__pycache__" not in str(p))


def test_scripts_dir_has_shell_files() -> None:
    assert _shell_files(), "scripts/ 下没找到 shell 脚本，扫描逻辑失效"


def test_no_dollar_var_adjacent_to_cjk() -> None:
    bad: list[str] = []
    for path in _shell_files():
        text = path.read_text(encoding="utf-8", errors="replace")
        for lineno, raw in enumerate(text.splitlines(), 1):
            if raw.lstrip().startswith("#"):
                continue  # 注释里不执行，不算
            for m in PATTERN.finditer(raw):
                bad.append(f"{path.name}:{lineno}: {m.group(0)} 紧邻非 ASCII 字符")
    assert not bad, "以下位置必须写成 ${var}：\n" + "\n".join(bad[:20])
