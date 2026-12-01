"""Three-position feature switches for JARVIS: off / shadow / on.

Import has no side effects. Values are read from the environment on every call
(so tests can monkeypatch), and an unknown value raises instead of silently
degrading -- the root cause of D1/D2.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Literal, Mapping

Mode = Literal["off", "shadow", "on"]
MODES: tuple[str, ...] = ("off", "shadow", "on")

MODULE = "mode_flags"
VERSION = "1.0"


class ModeFlagError(ValueError):
    def __init__(self, name: str, value: str, allowed: tuple[str, ...]):
        super().__init__(f"invalid switch {name}={value!r}; allowed: {'/'.join(allowed)}")
        self.name, self.value, self.allowed = name, value, allowed


# 名字 -> (允许值, 默认值)。新开关必须先在这里登记，mode() 对未登记名字直接抛 KeyError。
# 12 个新功能开关默认值改为 on（可直接上线，不再停在影子）；GLINER/LEARNING 维持既有允许值与默认。
REGISTERED: dict[str, tuple[tuple[str, ...], str]] = {
    "JARVIS_SESSION_MODE": (MODES, "on"),        # P1 Session 账本与登记
    "JARVIS_SESSION_ROUTER_MODE": (MODES, "on"), # P2 归属器
    "JARVIS_SESSION_ARCHIVE_MODE": (MODES, "on"),# P2 归档/恢复
    "JARVIS_MEMORY_BUS_MODE": (MODES, "on"),     # P3 记忆总线
    "JARVIS_KNOWLEDGE_MODE": (MODES, "on"),      # P3 知识库
    "JARVIS_COORD_MODE": (MODES, "on"),          # P4 依赖/优先级/租约/冲突
    "JARVIS_ITEMS_MODE": (MODES, "on"),          # P5 长期事项
    "JARVIS_REMINDER_MODE": (MODES, "on"),       # P5 提醒与日报
    "JARVIS_AUTONOMY_MODE": (MODES, "on"),       # P5 离线自主与进化
    "JARVIS_RESOURCE_MODE": (MODES, "on"),       # P6 资源监测与配额
    "JARVIS_ROUTER_MODEL_MODE": (MODES, "on"),   # P6 模型路由
    "JARVIS_CONFIRM_POLICY_MODE": (MODES, "on"), # 三类须 Sir 亲批（4.7）
    "JARVIS_EVAL_CURATOR_MODE": (MODES, "on"),    # 评测集自动策展器（增量抽取/标注/反思/版本化；默认直接 on 上线）
    "JARVIS_LIFE_MEMORY_MODE": (MODES, "on"),        # 生活记忆闭环（定位/健康分析 → 日报确认 → 分记忆库）
    "JARVIS_INTERNAL_SPLIT_MODE": (MODES, "on"),   # internal-split 总闸：P2 起默认 on（Sir 规则：新功能默认上线，off 仅作刹车）
    # 既有开关：只收编校验，不改其语义
    "JARVIS_GLINER_MODE": (("off", "shadow"), "off"),
    "JARVIS_LEARNING_MODE": (("off", "shadow"), "shadow"),
}

#: CEO 巡检写入的覆盖文件（相对 data root）；优先于环境变量，用于自动上线/降级/恢复。
OVERRIDES_RELPATH = ("state", "feature_guard", "overrides.json")

# 小缓存：按 (路径, mtime_ns) 缓存覆盖内容，避免每次 mode() 都重读文件（热路径高频调用）。
_OVERRIDES_CACHE: dict[str, tuple[int, dict]] = {}


def _overrides_path() -> Path:
    root = os.environ.get("JARVIS_DATA_ROOT") or "."
    return Path(root).joinpath(*OVERRIDES_RELPATH)


def _load_overrides() -> dict[str, str]:
    """读覆盖文件 {flag: mode}；不存在/损坏返回 {}（覆盖只降不抛错，绝不影响启动）。"""
    path = _overrides_path()
    try:
        info = path.stat()
    except OSError:
        return {}
    key = str(path)
    cached = _OVERRIDES_CACHE.get(key)
    if cached is not None and cached[0] == info.st_mtime_ns:
        return cached[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 覆盖文件坏了按“无覆盖”，绝不阻断启动
        data = {}
    if not isinstance(data, dict):
        data = {}
    clean = {str(k): str(v) for k, v in data.items() if isinstance(v, str)}
    _OVERRIDES_CACHE[key] = (info.st_mtime_ns, clean)
    return clean


def mode(name: str, environ: Mapping[str, str] | None = None) -> Mode:
    allowed, default = REGISTERED[name]
    # 覆盖文件优先于环境变量（CEO 巡检据此自动上线/降级/恢复）。
    try:
        override = _load_overrides().get(name)
    except Exception:  # noqa: BLE001
        override = None
    if override is not None:
        value = override.strip().lower()
        if value in allowed:
            return value  # type: ignore[return-value]
        # 覆盖值非法：忽略覆盖，退回环境变量/默认（不误拦、不误开）。
    raw = (environ if environ is not None else os.environ).get(name, default)
    value = raw.strip().lower()
    if value not in allowed:
        raise ModeFlagError(name, raw, allowed)
    return value  # type: ignore[return-value]


def is_on(name: str, environ=None) -> bool:
    return mode(name, environ) == "on"


def is_shadow(name: str, environ=None) -> bool:
    return mode(name, environ) == "shadow"


def active(name: str, environ=None) -> bool:
    return mode(name, environ) != "off"


def validate_all(environ: Mapping[str, str] | None = None) -> list[str]:
    """进程启动时调用。返回所有非法开关的错误信息列表；调用方非空即拒绝启动。"""
    errors = []
    for name in REGISTERED:
        try:
            mode(name, environ)
        except ModeFlagError as exc:
            errors.append(str(exc))
    return errors


def shadow_dir(root: Path) -> Path:
    return Path(os.environ.get("JARVIS_SHADOW_DIR") or (Path(root) / "state" / "shadow"))


def shadow_record(root: Path, feature: str, would_do: Mapping, actually_did: Mapping | None = None) -> None:
    """影子档统一留痕：<root>/state/shadow/<feature>/<YYYY-MM-DD>.jsonl，0600，一行一条。

    任何异常吞掉（影子记录坏了不能影响主路径）。would_do/actually_did 里禁止放原话，
    只放 id、哈希、枚举、数字。
    """
    try:
        directory = shadow_dir(root) / _safe_feature(feature)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
        day = time.strftime("%Y-%m-%d", time.localtime())
        line = json.dumps(
            {"would_do": dict(would_do), "actually_did": dict(actually_did or {}), "ts": time.time()},
            ensure_ascii=False,
            sort_keys=True,
        )
        fd = os.open(directory / f"{day}.jsonl", os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, (line + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    except Exception:  # 影子记录失败绝不能影响主路径
        return


def _safe_feature(feature: str) -> str:
    keep = [ch for ch in str(feature) if ch.isalnum() or ch in "-_."]
    value = "".join(keep).strip(".") or "unknown"
    return value[:64]


def self_evaluate() -> dict[str, object]:
    """Static metadata only: no database, no network, no environment read."""
    return {
        "module": MODULE,
        "domain": "feature_switches",
        "current_version": VERSION,
        "known_limitations": [
            "只解析开关值，不证明功能在 shadow/on 档下真的正确",
            "未登记的开关名直接 KeyError，新增功能必须先登记",
        ],
        "registered_switches": len(REGISTERED),
    }
