"""K0 工作区写租约：写/快照的目标相对路径先经 ``packaging/file_lease.py`` 取租约。

作用域＝工作区内的目标相对路径 ``JobWorkspace.full(rel)``；前缀为 ``shadow/`` 的
私有路径不加租约（影子阶段的私有产物由 runner 隔离在 ``shadow/<job_id>/`` 下，
彼此不争用同一目标）。``JARVIS_COORD_MODE == "off"`` 时本模块一行都不做：
不建库、不取租约、不写事件，写入照常成功（负控锁定）。

开关非 off 时：``write()`` / ``snapshot()`` 的目标路径先经 ``LeaseGuard`` 取
独占租约（不阻塞；TTL＝该 job 的 ``timeout_s``，缺省回落到 file_lease 默认值）。
取不到（被别的 job 持有）抛 K0 既有错误体系里的 ``TaskFailure``（code
``lease_conflict``，``effect_applied=False``）——runner 现有的 ``except
TaskFailure`` 失败路径会把它记为可重试的 ``FAILED``，绝不静默覆盖。

fencing 令牌＝coord.db 租约行（``path_leases.fencing``）的自增序号，由
``CoordLedger.acquire_lease`` 生成并在同一事务里随 ``lease.acquired`` 事件写入
``coord_events``（事件体含该行与 ``lease_counters`` 的 ``last_fencing``），令牌
即记在 coord 事件里。单机场景不另做跨机单调。
"""

from __future__ import annotations

import os
from pathlib import Path

from .errors import TaskFailure

#: ``shadow/`` 私有路径前缀（与 runner 的 shadow 产物前缀一致）。
SHADOW_PREFIX = "shadow"


def coord_mode() -> str:
    """读取协调开关；任何异常按 off 处理（off 必须是最安全的默认）。"""

    try:
        import mode_flags

        return mode_flags.mode("JARVIS_COORD_MODE")
    except Exception:  # noqa: BLE001 - 读开关出错不能把写入变成硬失败
        return "off"


def is_private_shadow(rel_full: str) -> bool:
    """``shadow`` 或 ``shadow/`` 开头的目标相对路径＝影子私有路径，不加租约。"""

    text = str(rel_full or "")
    return text == SHADOW_PREFIX or text.startswith(SHADOW_PREFIX + "/")


def _data_root() -> Path:
    return Path(os.environ.get("JARVIS_DATA_ROOT") or ".")


class WorkspaceLease:
    """为 ``JobWorkspace`` 的目标路径取放独占租约的轻对象（无状态缓存）。

    只在 ``JARVIS_COORD_MODE != off`` 且目标非 ``shadow/`` 私有路径时生效；其余
    情形 ``acquire`` 直返 ``None``、``release`` 直返，不碰 coord.db。
    """

    def __init__(self, root, *, job_id: str = "", timeout_s: float | None = None) -> None:
        self.root = str(root)
        self.job_id = str(job_id or "k0-workspace")
        self.timeout_s = None if timeout_s is None else float(timeout_s)

    def _enabled(self) -> bool:
        return coord_mode() != "off"

    def _guard(self):
        import coord_ledger
        import file_lease

        ttl = self.timeout_s if self.timeout_s is not None else file_lease.DEFAULT_TTL_S
        ledger = coord_ledger.open_ledger(_data_root())
        return file_lease.LeaseGuard(ledger, root=self.root, default_ttl_s=ttl)

    def acquire(self, rel_full: str) -> str | None:
        """取独占租约，返回 ``lease_id``；off/私有路径返回 ``None``。

        取不到抛 ``TaskFailure("lease_conflict", effect_applied=False)``：写不得
        静默覆盖；该错误由 runner 现有 ``except TaskFailure`` 记为可重试失败。
        """

        if not self._enabled() or is_private_shadow(rel_full):
            return None
        from ledger_base import Conflict

        guard = self._guard()
        try:
            got = guard.acquire(rel_full, self.job_id, ttl_s=self.timeout_s)
        except Conflict as exc:
            raise TaskFailure(
                "lease_conflict",
                f"{rel_full} 已被占用，写入拒绝（不静默覆盖）：{exc}",
                effect_applied=False,
            ) from exc
        if not got.get("leased"):
            # 不阻塞：排队/未拿到都按冲突处理，绝不等待后覆盖。
            raise TaskFailure(
                "lease_conflict",
                f"{rel_full} 未取到租约（不阻塞，不覆盖）：{got}",
                effect_applied=False,
            )
        return got.get("lease_id") or None

    def release(self, rel_full: str, lease_id: str | None) -> None:
        """写完成后释放租约；释放失败不改变写入结论（TTL 兜底回收）。"""

        if not self._enabled() or is_private_shadow(rel_full) or not lease_id:
            return
        try:
            self._guard().release(rel_full, self.job_id)
        except Exception:  # noqa: BLE001 - 释放不成功不能把成功的写判成失败
            pass
