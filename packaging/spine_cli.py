"""`jarvis why <run>`: one run across the control plane and execution ledgers."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path


def _bind_core_package() -> None:
    """`packaging/jarvis.py` shadows the package; bind `jarvis.*` first."""
    current = sys.modules.get("jarvis")
    if current is not None and hasattr(current, "__path__"):
        return
    package_dir = Path(__file__).resolve().parent.parent / "src" / "jarvis"
    spec = importlib.util.spec_from_file_location(
        "jarvis", package_dir / "__init__.py", submodule_search_locations=[str(package_dir)]
    )
    if spec is None or spec.loader is None:
        raise ImportError("src/jarvis package not found")
    module = importlib.util.module_from_spec(spec)
    sys.modules["jarvis"] = module
    spec.loader.exec_module(module)


_bind_core_package()

import spine_writer  # noqa: E402
from spine_cards import CardService  # noqa: E402
from spine_why import WhyError, collect, format_text  # noqa: E402

from jarvis.spine import Store  # noqa: E402


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jarvis why", description="查一轮事件 run 的完整来龙去脉")
    parser.add_argument("run", type=int, help="run id")
    parser.add_argument("--root", default=os.environ.get("JARVIS_HOME") or str(Path.home() / ".jarvis"))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)
    root = Path(args.root).expanduser()
    store_path = root / "state" / "spine" / "spine.db"
    if not store_path.is_file():
        print(f"找不到控制面账本: {store_path}", file=sys.stderr)
        return 2
    store = spine_writer.open_store(store_path, root)  # A-R2-3.6：跨进程打开走统一入口
    try:
        task_ledger = None
        task_path = root / "task-ledger.db"
        if task_path.is_file():
            from task_ledger import TaskLedger

            task_ledger = TaskLedger(task_path, readonly=True)
        data = collect(
            store,
            args.run,
            root=root,
            task_ledger=task_ledger,
            k0_db=Path(os.environ.get("JARVIS_K0_ROOT") or root.parent / "k0") / "journal" / "k0_tasks.sqlite3",
            company_db=root / "company.db",
            delegation_root=Path(
                os.environ.get("JARVIS_DELEGATION_ROOT")
                or (
                    Path(os.environ["JARVIS_HOME"]) / "loop-data" / "delegation"
                    if os.environ.get("JARVIS_HOME")
                    else (
                        Path(os.environ["JARVIS_BASE"]) / "home" / ".jarvis" / "loop-data" / "delegation"
                        if os.environ.get("JARVIS_BASE")
                        else Path.home() / ".jarvis" / "loop-data" / "delegation"
                    )
                )
            ),
        )
    except WhyError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        store.close()
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(format_text(data))
    return 0


def card_main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jarvis card", description="查看/回答 K3.1 卡片")
    sub = parser.add_subparsers(dest="action", required=True)
    list_p = sub.add_parser("list")
    list_p.add_argument("--root", default=os.environ.get("JARVIS_HOME") or str(Path.home() / ".jarvis"))
    answer_p = sub.add_parser("answer")
    answer_p.add_argument("card", type=int)
    answer_p.add_argument("text")
    answer_p.add_argument("--by", default="cli")
    answer_p.add_argument("--root", default=os.environ.get("JARVIS_HOME") or str(Path.home() / ".jarvis"))
    args = parser.parse_args(list(argv) if argv is not None else None)
    root = Path(args.root).expanduser()
    store_path = root / "state" / "spine" / "spine.db"
    if not store_path.is_file():
        print(f"找不到控制面账本: {store_path}", file=sys.stderr)
        return 2
    store = spine_writer.open_store(store_path, root)  # A-R2-3.6：跨进程打开走统一入口
    try:
        service = CardService(store)
        if args.action == "list":
            for card in service.open_cards():
                print(f"#{card.id} run={card.run_id} {card.title} [{', '.join(card.options)}]")
            return 0
        value = service.answer(args.card, args.text, by=args.by, now=datetime.now().astimezone().isoformat())
        print(json.dumps(value, ensure_ascii=False, indent=2))
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())


def self_evaluate() -> dict[str, object]:
    """静态自评（A-R2-3.5 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "spine_cli",
        "domain": "spine_cli",
        "current_version": "1.0",
        "known_limitations": ["命令行只覆盖 card answer/why/status 三件事", "不负责起停服务"],
    }
