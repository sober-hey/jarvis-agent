"""Faithful Python port of ``vendor/digital-life-core/organ-guard.ts``.

Upstream: digital-life-core v1.0.1, commit d984665, MIT (see NOTICE).
Every public function names the upstream file and line range it mirrors.
Thresholds, defaults and user-facing strings are copied verbatim; the
differential test in ``packaging/test_self_skill_organ_port.py`` runs the
original TypeScript under Node and requires byte-identical output.

Two things are deliberately *not* Pythonic here because parity matters more:

* ``basename`` semantics follow Node's POSIX ``path.basename`` (a backslash is
  an ordinary character on POSIX, not a separator).
* ``lastError`` is truncated to 400 UTF-16 code units, exactly like
  ``String.prototype.slice(0, 400)``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterable
from typing import Any

# ---------------------------------------------------------------------------
# ① Circuit breaker — upstream organ-guard.ts:32-220
# ---------------------------------------------------------------------------

DEFAULT_THRESHOLD = 3
DEFAULT_PENALTY_CORTISOL = 30


def _basename(value: object) -> str:
    """Node ``path.basename(String(name))`` on POSIX (organ-guard.ts:88-90).

    Node ignores trailing separators (``basename("a/") == "a"``) and returns
    ``""`` for an empty string, unlike :func:`os.path.basename` on Python.
    """
    text = str(value)
    if not text:
        return ""
    stripped = text.rstrip("/")
    if not stripped:
        return ""
    name = stripped.rsplit("/", 1)[-1]
    return name.removesuffix(".ts")


def _utf16_slice(text: str, limit: int) -> str:
    """``String.prototype.slice(0, limit)`` counts UTF-16 code units."""
    encoded = text.encode("utf-16-le", "surrogatepass")
    if len(encoded) <= limit * 2:
        return text
    return encoded[: limit * 2].decode("utf-16-le", "surrogatepass")


def _now_ms() -> int:
    import time

    return int(time.time() * 1000)


def _empty_record(key: str) -> dict[str, Any]:
    """``peek()`` default record (organ-guard.ts:92-96)."""
    return {"key": key, "failures": 0, "successes": 0, "locked": False, "trips": 0}


def _public_record(record: dict[str, Any]) -> dict[str, Any]:
    """Drop ``None`` optional fields, matching what JSON.stringify writes."""
    return {key: value for key, value in record.items() if value is not None}


class OrganCircuitBreaker:
    """Port of ``OrganCircuitBreaker`` (organ-guard.ts:74-220).

    Config defaults are the upstream ones: threshold 3, penalty cortisol 30,
    blockOnTrip true.  ``lock_file`` is optional; without it the breaker is
    memory-only, exactly like the upstream class.
    """

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        lock_file: str | os.PathLike[str] | None = None,
    ) -> None:
        config = config or {}
        threshold = config.get("threshold")
        self.threshold = max(1, DEFAULT_THRESHOLD if threshold is None else int(threshold))
        penalty = config.get("penaltyCortisol")
        self.penalty_cortisol = max(
            0, DEFAULT_PENALTY_CORTISOL if penalty is None else int(penalty)
        )
        self.block_on_trip = config.get("blockOnTrip") is not False
        self.lock_file = os.fspath(lock_file) if lock_file is not None else None
        self.records: dict[str, dict[str, Any]] = {}
        self.restore()

    # -- queries -------------------------------------------------------
    def _key_of(self, name: object) -> str:
        """organ-guard.ts:88-90."""
        return _basename(name)

    def peek(self, name: object) -> dict[str, Any]:
        """organ-guard.ts:92-96."""
        key = self._key_of(name)
        record = self.records.get(key)
        return dict(record) if record is not None else _empty_record(key)

    def list(self) -> list[dict[str, Any]]:
        """organ-guard.ts:98-100."""
        return [dict(item) for item in self.records.values()]

    def is_locked(self, name: object) -> bool:
        """organ-guard.ts:102-105."""
        return bool(self.peek(name)["locked"])

    # -- transitions ---------------------------------------------------
    def record_success(self, name: object) -> dict[str, bool]:
        """organ-guard.ts:107-123."""
        key = self._key_of(name)
        current = self.peek(name)
        unlocked = bool(current["locked"])
        next_record = dict(current)
        next_record.update(
            {
                "failures": 0,
                "successes": int(current["successes"]) + 1,
                "locked": False,
                "unlockedAt": _now_ms() if unlocked else current.get("unlockedAt"),
                "lastError": None,
            }
        )
        self.records[key] = next_record
        if unlocked or int(current["failures"]) > 0:
            self.persist()
        return {"unlocked": unlocked}

    def record_failure(self, name: object, error: str | None = None) -> dict[str, Any]:
        """organ-guard.ts:125-152."""
        key = self._key_of(name)
        current = self.peek(name)
        failures = int(current["failures"]) + 1
        tripped = not bool(current["locked"]) and failures >= self.threshold
        next_record = dict(current)
        next_record.update(
            {
                "failures": failures,
                "locked": bool(current["locked"]) or tripped,
                "lockedAt": _now_ms() if tripped else current.get("lockedAt"),
                "trips": int(current["trips"]) + (1 if tripped else 0),
            }
        )
        if error is None:
            next_record.pop("lastError", None)
        else:
            next_record["lastError"] = _utf16_slice(str(error), 400)
        self.records[key] = next_record
        self.persist()
        return {
            "failures": failures,
            "locked": bool(next_record["locked"]),
            "tripped": tripped,
            "penalty": (
                {
                    "cortisol": self.penalty_cortisol,
                    "reason": f"器官 {key} 连续 {failures} 次装不上，宿主已冻结它",
                }
                if tripped
                else None
            ),
        }

    def unlock(self, name: object) -> bool:
        """organ-guard.ts:154-167."""
        key = self._key_of(name)
        current = self.records.get(key)
        if not current or not current.get("locked"):
            return False
        next_record = dict(current)
        next_record.update(
            {"locked": False, "failures": 0, "unlockedAt": _now_ms(), "lastError": None}
        )
        self.records[key] = next_record
        self.persist()
        return True

    def failure_message(
        self, name: object, verdict: dict[str, Any], error: str | None = None
    ) -> str:
        """organ-guard.ts:169-190; strings are upstream-verbatim."""
        key = self._key_of(name)
        if verdict.get("tripped"):
            lines = [
                f"器官 {key} 已冻结：连续 {verdict['failures']} 次装载失败（上限 {self.threshold} 次）。",
                "宿主不会再尝试装载它，也不会再去读这个文件——你继续改同一行代码是无效的。",
                "要么等主人手动解锁（/digital-life organs unlock），要么换一个器官名重开一局。",
                f"最后一次的错误：{error}" if error else "",
            ]
            return "\n".join(line for line in lines if line)
        if verdict.get("locked"):
            return f"器官 {key} 当前处于冻结状态，跳过装载。改动不会被采纳，请先解锁。"
        left = self.threshold - int(verdict["failures"])
        detail = error if error is not None else "（无详情）"
        return f"器官 {key} 第 {verdict['failures']} 次装载失败，再失败 {left} 次就会被冻结：{detail}"

    # -- persistence ---------------------------------------------------
    def persist(self) -> None:
        """organ-guard.ts:197-205. Write failures degrade to memory-only."""
        if not self.lock_file:
            return
        try:
            payload = {
                "version": 1,
                "records": {
                    key: _public_record(record) for key, record in self.records.items()
                },
            }
            with open(self.lock_file, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        except Exception:  # noqa: BLE001 - upstream swallows every write error
            pass

    def restore(self) -> None:
        """organ-guard.ts:207-219. A broken lock file means "start clean"."""
        if not self.lock_file or not os.path.exists(self.lock_file):
            return
        try:
            with open(self.lock_file, encoding="utf-8") as handle:
                parsed = json.load(handle)
            records = parsed.get("records") or {}
            if not isinstance(records, dict):
                return
            for key, record in records.items():
                if isinstance(record, dict):
                    self.records[str(key)] = {**record, "key": str(key)}
        except Exception:  # noqa: BLE001 - upstream swallows every read error
            pass


# ---------------------------------------------------------------------------
# ② L0 safety lock — upstream organ-guard.ts:222-345
# ---------------------------------------------------------------------------

L0_PREFIXES: tuple[str, ...] = (
    "src/",
    "index.ts",
    "package.json",
    "tsconfig.json",
    "tsconfig.organs.json",
    "genome.json",
    "lib/",
)

WRITABLE_PREFIXES: tuple[str, ...] = ("web-ui/organs/self-made/",)

L0_WATCHED_FILES: tuple[str, ...] = (
    "index.ts",
    "src/life-organ.ts",
    "src/organ-host.ts",
    "src/organ-loader.ts",
    "src/organ-net.ts",
    "src/organ-secret.ts",
    "src/organ-compiler.ts",
    "src/auto-approve.ts",
    "genome.json",
)


def _resolve(*parts: str) -> str:
    """Node ``path.resolve`` for the POSIX cases this guard is used on."""
    # os.path.join resets on an absolute later component, like resolve().
    path = os.path.normpath(os.path.abspath(os.path.join(*parts)))
    # POSIX allows an implementation-defined "//" prefix; Node's path.resolve
    # collapses it to a single slash.
    if path.startswith("//"):
        path = "/" + path.lstrip("/")
    return path


def assert_writable_target(target: str, root_dir: str) -> str | None:
    """organ-guard.ts:256-291. ``None`` means writable; else the refusal text."""
    root = _resolve(root_dir)
    full = _resolve(root, target)
    rel_source = full[len(root) :] if full.startswith(root) else "../" + full
    rel = os.path.normpath(rel_source)
    rel = re.sub(r"^[/\\]+", "", rel)
    rel = "/".join(re.split(r"[\\/]", rel))

    if rel.startswith("..") or "../" in rel or full == root:
        return f"「{target}」越出了沙盒目录：器官只能写进 web-ui/organs/self-made/"
    if not full.startswith(root + os.sep) and full != root:
        return f"「{target}」不在插件根目录下，拒绝写入"
    for prefix in L0_PREFIXES:
        if rel == prefix or rel.startswith(prefix):
            return (
                f"「{target}」是 L0 核心源码，不可修改。"
                '这里是定义"什么是安全"的地方——包括能力白名单、网络三把锁与你自己那层沙盒，'
                "让被约束者去改约束条件，这套约束就作废了。"
                "如果你在里面发现了 Bug：写一个**运行时补丁器官**（capabilities 加 patch:runtime），"
                "它能在不改一行源码的前提下拦截并改写目标行为。详见 design/self-made-prompt.md。"
            )
    allowed = any(rel.startswith(prefix) for prefix in WRITABLE_PREFIXES)
    if not allowed:
        return f"「{target}」不在可写白名单里（只允许 {', '.join(WRITABLE_PREFIXES)}）"
    if not rel.endswith(".ts"):
        base = os.path.basename(rel) or "目录"
        return f"只接受 .ts 文件（收到的是 {base}）"
    return None


def safe_organ_file_name(name: str) -> str | None:
    """organ-guard.ts:301-310. Never sanitises: a bad name is refused."""
    raw = str(name).strip().strip("\ufeff")
    if not raw:
        return None
    if "/" in raw or "\\" in raw or ".." in raw or raw.startswith("."):
        return None
    if re.fullmatch(r"[a-zA-Z0-9_-]+", raw) is None:
        return None
    if raw.startswith("_"):
        return None
    return raw


def core_fingerprint(root_dir: str, files: Iterable[str]) -> str:
    """organ-guard.ts:320-332."""
    digest = hashlib.sha256()
    for relative in files:
        # Node's path.join does NOT reset on an absolute later component
        # (unlike Python's os.path.join), so concatenate explicitly.
        full = os.path.normpath(root_dir + os.sep + str(relative))
        try:
            info = os.stat(full)
            digest.update(
                f"{relative}:{info.st_size}:{info.st_mtime_ns // 1_000_000};".encode()
            )
        except OSError:
            digest.update(f"{relative}:missing;".encode())
    return digest.hexdigest()[:16]


__all__ = [
    "DEFAULT_PENALTY_CORTISOL",
    "DEFAULT_THRESHOLD",
    "L0_PREFIXES",
    "L0_WATCHED_FILES",
    "OrganCircuitBreaker",
    "WRITABLE_PREFIXES",
    "assert_writable_target",
    "core_fingerprint",
    "safe_organ_file_name",
]
