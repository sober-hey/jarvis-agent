"""路径守卫：拒绝用户自建符号链接，放行系统别名。

macOS 上 `/var` 是 `/private/var`、`/tmp` 是 `/private/tmp`、`/etc` 是 `/private/etc`
的符号链接。逐个模块各写一遍"路径上不许有任何符号链接"，会把这些系统别名也判成攻击面，
导致临时目录、验收目录、以及运维别名路径一律起不来（本项目已因此踩过五处）。

统一口径：**只放行上面三个系统别名**，其余任何符号链接分量照旧拒绝。
"""
from __future__ import annotations

import os
from pathlib import Path

_SYSTEM_ALIASES = {
    "/var": "/private/var",
    "/tmp": "/private/tmp",
    "/etc": "/private/etc",
}


def is_system_alias(component: Path) -> bool:
    target = _SYSTEM_ALIASES.get(str(component))
    if target is None:
        return False
    try:
        return os.path.realpath(str(component)) == target
    except OSError:
        return False


def symlink_component(path: Path) -> Path | None:
    """返回路径上第一个**不被放行**的符号链接分量；没有则返回 None。"""
    for part in (path, *Path(path).parents):
        if part.is_symlink() and not is_system_alias(part):
            return part
    return None


def reject_symlinks(path: Path, message: str = "path must not contain symlinks") -> None:
    bad = symlink_component(Path(path))
    if bad is not None:
        raise ValueError(f"{message}: {bad}")

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "path_guard",
        "domain": "tool_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
