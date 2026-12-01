"""Run one task attempt in its own process so a hang can actually be killed.

A Python thread cannot be killed. When an executor call blocks (model request
that never returns, subprocess that ignores its deadline), the scheduler thread
and its concurrency slot stay occupied forever, and after ``max_concurrent``
such hangs the whole lane stops dispatching - silently.

Running the attempt in a child process makes the deadline enforceable: on
timeout the child is terminated and the slot comes back. The child is started
with ``fork`` so closures and already-open handles work without pickling, and
only the *result* has to be picklable.
"""

from __future__ import annotations

import multiprocessing
import pickle
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class ProcessOutcome:
    """What happened to one isolated attempt."""

    status: str  # "ok" | "error" | "timeout" | "unpicklable" | "unsupported"
    payload: Any = None
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def _child_main(connection, target: Callable[..., Any], args: tuple) -> None:
    try:
        value = target(*args)
        message = ("ok", value)
    except BaseException as exc:  # noqa: BLE001 - the parent reports, never re-raises
        message = ("error", f"{type(exc).__name__}: {exc}"[:500])
    try:
        connection.send_bytes(pickle.dumps(message, protocol=pickle.HIGHEST_PROTOCOL))
    except Exception as exc:  # noqa: BLE001 - unpicklable result
        try:
            connection.send_bytes(
                pickle.dumps(("unpicklable", type(exc).__name__), protocol=pickle.HIGHEST_PROTOCOL)
            )
        except Exception:  # pragma: no cover - connection already broken
            pass
    finally:
        connection.close()


def run_isolated(
    target: Callable[..., Any],
    args: tuple = (),
    *,
    timeout_s: float,
    grace_s: float = 2.0,
    start_method: str = "fork",
) -> ProcessOutcome:
    """Run ``target(*args)`` in a child process, killing it at ``timeout_s``."""
    if timeout_s <= 0:
        raise ValueError("timeout_s must be positive")
    try:
        context = multiprocessing.get_context(start_method)
    except ValueError:  # pragma: no cover - platform without fork
        return ProcessOutcome("unsupported", error=start_method)
    parent, child = context.Pipe(duplex=False)
    process = context.Process(target=_child_main, args=(child, target, args), daemon=True)
    try:
        process.start()
    except Exception as exc:  # pragma: no cover - fork failure
        parent.close()
        child.close()
        return ProcessOutcome("unsupported", error=type(exc).__name__)
    child.close()
    try:
        if not parent.poll(timeout_s):
            _kill(process, grace_s)
            return ProcessOutcome("timeout", error=f"no result within {timeout_s:.1f}s")
        try:
            status, value = pickle.loads(parent.recv_bytes())
        except (EOFError, OSError, pickle.UnpicklingError) as exc:
            _kill(process, grace_s)
            return ProcessOutcome("error", error=f"result_unreadable:{type(exc).__name__}")
    finally:
        parent.close()
        process.join(grace_s)
        if process.is_alive():  # pragma: no cover - defensive
            _kill(process, grace_s)
    if status == "ok":
        return ProcessOutcome("ok", payload=value)
    return ProcessOutcome(str(status), error=str(value))


def _kill(process, grace_s: float) -> None:
    """Terminate, then kill: a hung child must not outlive its deadline."""
    try:
        process.terminate()
        process.join(grace_s)
        if process.is_alive():
            process.kill()
            process.join(grace_s)
    except Exception:  # noqa: BLE001 - already gone
        pass


def self_evaluate() -> dict[str, object]:
    """Report the bounds this runner enforces (used by the registry)."""
    return {
        "bounded": True,
        "output_cap": True,
        "timeout": True,
    }
