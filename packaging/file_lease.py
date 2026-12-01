"""文件与资源租约逻辑层：路径规范化 / 认领 / 续 / 释放 / 僵尸写比对（P4 F4.4）。

真实文件写入不在这里做；本模块只经 ``coord_ledger.CoordLedger`` 管理租约并做
fencing 比对。``JARVIS_COORD_MODE=off`` 时不拦任何写入（acquire 直返 fencing=0）。
"""

from __future__ import annotations

import os
from pathlib import Path

import mode_flags
from ledger_base import Conflict

MODULE = "file_lease"
VERSION = "1.0"

#: 默认租约时长（秒）；待确认参数 BACKUP_KEEP 无关，此处为租约 TTL（自申报，见交接文件）
DEFAULT_TTL_S = 120.0


def _off() -> bool:
    try:
        return mode_flags.mode("JARVIS_COORD_MODE") == "off"
    except Exception:
        return True


def normalize_path(root: Path | str | None, rel_or_abs: str) -> str:
    """规范化绝对路径：解软链到 realpath 并统一大小写（macOS 大小写不敏感）。"""
    text = str(rel_or_abs)
    if not os.path.isabs(text) and root is not None:
        text = os.path.join(str(root), text)
    return os.path.realpath(text).lower()


class LeaseGuard:
    def __init__(self, ledger, *, root: Path | str, default_ttl_s: float = DEFAULT_TTL_S) -> None:
        self.ledger = ledger
        self.root = Path(root)
        self.default_ttl_s = float(default_ttl_s)

    def acquire(self, path: str, owner_ref: str, *, session_id: str | None = None,
                mode: str = "exclusive", ttl_s: float | None = None) -> dict:
        if _off():
            return {"fencing": 0, "lease_id": "", "leased": False}
        norm = normalize_path(self.root, path)
        try:
            return self.ledger.acquire_lease(
                norm, mode, owner_ref=owner_ref, session_id=session_id,
                ttl_s=self.default_ttl_s if ttl_s is None else ttl_s)
        except Conflict as exc:
            # 同 Session 内排队；跨 Session 交冲突检测
            holder = self.ledger.read(
                "SELECT * FROM path_leases WHERE path=? AND released_at IS NULL", (norm,))
            holder_session = holder[0]["session_id"] if holder else None
            if session_id is not None and holder_session == session_id:
                wait_s = float(holder[0]["expires_at"]) if holder else self.default_ttl_s
                return {"queued": True, "leased": False, "wait_s": wait_s}
            raise

    def assert_fencing(self, path: str, fencing: int) -> None:
        if _off():
            return
        norm = normalize_path(self.root, path)
        current = self.ledger.current_fencing(norm)
        if int(fencing) < int(current):
            raise Conflict(f"stale_fencing:{norm}:have{fencing}<cur{current}")

    def release(self, path: str, owner_ref: str) -> None:
        if _off():
            return
        norm = normalize_path(self.root, path)
        rows = self.ledger.read(
            "SELECT lease_id FROM path_leases WHERE path=? AND owner_ref=? AND released_at IS NULL",
            (norm, owner_ref))
        for row in rows:
            self.ledger.release_lease(row["lease_id"])

    def renew(self, path: str, owner_ref: str, *, ttl_s: float | None = None) -> dict:
        if _off():
            return {"fencing": 0}
        norm = normalize_path(self.root, path)
        rows = self.ledger.read(
            "SELECT lease_id FROM path_leases WHERE path=? AND owner_ref=? AND released_at IS NULL",
            (norm, owner_ref))
        if not rows:
            raise Conflict(f"lease_not_held:{owner_ref}:{norm}")
        return self.ledger.renew_lease(
            rows[0]["lease_id"], ttl_s=self.default_ttl_s if ttl_s is None else ttl_s)


def self_evaluate() -> dict[str, object]:
    """Static metadata only."""
    return {
        "module": MODULE,
        "domain": "file and resource leasing",
        "current_version": VERSION,
        "known_limitations": [
            "只做租约与 fencing 比对，不执行真实文件写",
            "路径键统一小写，仅在租约比对使用，不改变真实文件系统",
            "off 档 acquire 直返 fencing=0，不拦写入",
        ],
    }
