#!/usr/bin/env python3
"""One delegation lane, executed *inside* the bwrap sandbox.

Started by ``packaging/delegation_lane.py``; never imported by the product.

It does no delegation logic of its own — it hands the prompt to the engine's own
headless entry point (``hermes_cli.oneshot.run_oneshot``), which builds a normal
``AIAgent`` with the ``delegation`` toolset.  The agent then calls the engine's
``delegate_task`` tool itself, so model resolution, credential lookup, child
context isolation, child timeout, ``delegation.max_iterations`` and result
collection are all upstream behaviour.

Outputs written into the lane's job directory (the only writable path):

  result.md   final response text (redacted later by the parent before events)
  usage.json  the engine's usage ledger (api_calls / cost / exit reason)
  meta.json   exit code, duration, argv echo (no env, no secrets)
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import io
import json
import os
import sys
import time
import traceback
from pathlib import Path


def _parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="JARVIS delegation lane child")
    parser.add_argument("--task", required=True, help="task.json written by the parent")
    parser.add_argument("--out", required=True, help="result.md path")
    parser.add_argument("--usage", required=True, help="usage.json path for the engine ledger")
    parser.add_argument("--engine-root", required=True, help="engine source tree (read-only)")
    return parser.parse_args(argv)


#: 与 delegation_lane.WORKER_SOUL_PATH 同一份文件（本入口不 import delegation_lane，避免拉起宿主依赖）。
WORKER_SOUL_PATH = Path(__file__).with_name("JARVIS_WORKER_SOUL.md")


def _worker_soul_problem() -> str:
    """身份槽不是 JARVIS 工人身份时返回原因；一致返回空串。"""
    home = os.environ.get("HERMES_HOME", "").strip()
    if not home:
        return "no_hermes_home"
    slot = Path(home) / "SOUL.md"
    try:
        expected = WORKER_SOUL_PATH.read_bytes()
        # 检查与读取绑定同一文件对象（红队 identity r2）：O_NOFOLLOW 打开，槽位是符号链接
        # 直接打不开（ELOOP）；fstat 确认普通文件后从同一 fd 读，不再有先查后读的空隙。
        fd = os.open(slot, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        return "slot_is_symlink" if getattr(exc, "errno", None) == errno.ELOOP else type(exc).__name__
    try:
        import stat as _stat
        info = os.fstat(fd)
        if not _stat.S_ISREG(info.st_mode) or info.st_size > 1 << 20:
            return "slot_not_regular"
        chunks = []
        while True:
            block = os.read(fd, 65536)
            if not block:
                break
            chunks.append(block)
        actual = b"".join(chunks)
    finally:
        os.close(fd)
    return "" if actual == expected and expected.strip() else "slot_mismatch"


def _write(path: str | Path, text: str) -> None:
    Path(path).write_text(text, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    started = time.time()

    try:
        task = json.loads(Path(args.task).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        _write(args.out, f"lanes: cannot read task: {exc}\n")
        return 2

    prompt = str(task.get("prompt") or task.get("goal") or "").strip()
    if not prompt:
        _write(args.out, "lanes: empty prompt\n")
        return 2

    # 工人入口第二道闸（金字塔分层）：所有工人进程都从本文件起，引擎身份槽
    # HERMES_HOME/SOUL.md 必须与 JARVIS 工人身份逐字一致，否则拒绝上岗（fail closed）。
    # 第一道是宿主 delegation_lane.build_child_env 写入；任何绕过它的启动路径在这里被拦下。
    soul_problem = _worker_soul_problem()
    if soul_problem:
        _write(args.out, f"lanes: worker identity not staged ({soul_problem})\n")
        return 4

    engine_root = str(Path(args.engine_root).resolve())
    if engine_root not in sys.path:
        sys.path.insert(0, engine_root)

    # The engine writes caches/temp files next to its own runtime; make sure the
    # sandbox-writable dirs exist before anything tries to create them.
    for name in ("home", "tmp"):
        Path(name if Path(name).is_absolute() else Path.cwd() / name).mkdir(parents=True, exist_ok=True)

    exit_code = 3
    buffer = io.StringIO()
    error = ""
    try:
        if task.get("verify_vendor"):
            import engine_entry
            engine_entry.verify_vendor(root=Path.cwd())
        from hermes_cli.oneshot import run_oneshot

        with contextlib.redirect_stdout(buffer):
            exit_code = run_oneshot(
                prompt,
                model=task.get("model"),
                provider=task.get("provider"),
                toolsets=task.get("toolsets") or "delegation,web,file",
                usage_file=args.usage,
                resume=task.get("resume") or None,
                reasoning=task.get("reasoning"),
            )
    except BaseException as exc:  # noqa: BLE001 - must always leave a usable artifact
        error = f"{type(exc).__name__}: {exc}"
        exit_code = 3
        if os.environ.get("JARVIS_DELEGATION_CHILD_DEBUG"):
            traceback.print_exc()

    text = buffer.getvalue().strip()
    header = f"# lane {task.get('id', '?')}\n\n目标: {task.get('objective', '')}\n角度: {task.get('angle', '')}\n\n"
    _write(args.out, header + (text or f"(no output; exit={exit_code}) {error}".strip()) + "\n")

    meta = {
        "task_id": task.get("id"),
        "exit_code": exit_code,
        "duration_seconds": round(time.time() - started, 2),
        "error": error,
        "output_chars": len(text),
    }
    _write(Path(args.out).with_name("meta.json"), json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
    return exit_code


def self_evaluate() -> dict[str, object]:
    """Report this headless worker's static wiring; never launches the engine.

    Integration-registry admission/self-audit hook only, not runtime acceptance.
    """

    return {
        "module": "delegation_child",
        "domain": "sandboxed delegation-lane worker (one task per process)",
        "spawned_by": "delegation_lane (path resolved at delegation_lane.py:294; subprocess edge, not an import)",
        "outputs": ["result.md", "usage.json", "meta.json"],
        "known_limitations": [
            "Never imported by the product; runs only inside the seatbelt jail.",
            "Forwards the prompt to hermes_cli.oneshot.run_oneshot; owns no mind/KG/UI.",
            "Static wiring report only; not proof of a live lane run.",
        ],
    }


if __name__ == "__main__":
    sys.exit(main())
