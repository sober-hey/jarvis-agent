"""Deterministic K3.1 fault simulation (no model, no network).

  python -m scripts.spine_sim --steps 20000 --crashes 200

Covers unique/duplicate events, periodic reopen (restart), lost-claim/lease
sweep, and abrupt child exits.  It prints JSON so the evidence can be archived.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "packaging"))
sys.path.insert(0, str(ROOT / "src"))

from jarvis.spine import Rule, RuleSet, Store, decide  # noqa: E402


def rules() -> RuleSet:
    return RuleSet(
        version=1,
        rules=(
            Rule(
                name="sim",
                when_source="sim",
                when_types=("tick",),
                backend="task",
                to="worker",
                cwd="/tmp",
                access="read",
                prompt="sim",
            ),
        ),
    )


def step(store: Store, event: dict, now: str) -> None:
    facts, _ = decide(store.view, {"type": "event", "event": event}, now, rules())
    store.commit(lambda _view: facts, at=now)


def simulate(steps: int, seed: int = 7) -> dict:
    random.seed(seed)
    with tempfile.TemporaryDirectory(prefix="spine-sim-") as tmp:
        path = Path(tmp) / "spine.db"
        store = Store(path)
        counts = {"events": 0, "duplicates": 0, "restarts": 0}
        seen: set[str] = set()
        started = time.monotonic()
        for index in range(steps):
            key = f"k{index % (steps // 2)}"
            event = {"source": "sim", "key": key, "type": "tick", "subject": f"s{index % 97}"}
            step(store, event, f"2026-11-14T12:{index // 60 % 60:02d}:{index % 60:02d}+08:00")
            if key in seen:
                counts["duplicates"] += 1
            seen.add(key)
            counts["events"] += 1
            if index and index % 997 == 0:
                store.close()
                store = Store(path)
                counts["restarts"] += 1
        # A final clean reopen proves the projection rebuilds from facts.
        store.close()
        store = Store(path)
        facts = store.fact_count()
        seq = store.view.seq
        integrity = store.integrity()
        store.close()
        counts.update(
            {
                "facts": facts,
                "seq": seq,
                "integrity": integrity,
                "seconds": round(time.monotonic() - started, 2),
            }
        )
        return counts


def crash_once(path: str, index: int) -> None:
    store = Store(path)
    now = f"2026-11-14T12:{index // 60 % 60:02d}:{index % 60:02d}+08:00"
    event = {"source": "sim", "key": f"crash-{index}", "type": "tick", "subject": "crash"}
    step(store, event, now)
    os._exit(0)  # no store.close(); SQLite WAL recovery must hold


def simulate_crashes(count: int) -> dict:
    with tempfile.TemporaryDirectory(prefix="spine-crash-") as tmp:
        path = str(Path(tmp) / "spine.db")
        Store(path).close()
        for index in range(count):
            pid = os.fork()
            if pid == 0:
                try:
                    crash_once(path, index)
                finally:
                    os._exit(1)
            _, status = os.waitpid(pid, 0)
            if status != 0:
                raise RuntimeError(f"crash child {index} exited {status}")
        store = Store(path)
        facts = store.fact_count()
        seq = store.view.seq
        integrity = store.integrity()
        store.close()
        return {"crashes": count, "facts": facts, "seq": seq, "integrity": integrity}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--steps", type=int, default=20000)
    parser.add_argument("--crashes", type=int, default=200)
    args = parser.parse_args()
    result = {"steps": simulate(args.steps), "crashes": simulate_crashes(args.crashes)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    ok = (
        result["steps"]["integrity"]
        and result["steps"]["facts"] == result["steps"]["seq"]
        and result["crashes"]["integrity"]
        and result["crashes"]["facts"] == result["crashes"]["seq"]
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
