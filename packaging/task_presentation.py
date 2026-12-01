"""Read-only task phase projection; durable task state remains unchanged."""
from datetime import UTC, datetime

from task_workers import _review_checkpoint, waiting_label


def _reason(task):
    """原因码：账本行有 ``error`` 就读，读不到就当没有（不猜、不报错）。"""
    try:
        return task["error"]
    except (KeyError, IndexError):
        return getattr(task, "error", None)


def review_phase(db, task):
    pending = task["state"] == "running" and _review_checkpoint(db, task) is not None
    if pending:
        label = "已执行，审查中"
    elif task["state"] == "waiting_sir":
        # 停下的原因不同，标签就不同：Sir 在控制台读到的是「为什么停下」，
        # 不是同一个英文状态码。原因码读 tasks.error，只读不写。
        label = waiting_label(_reason(task))
    else:
        label = task["state"]
    return {
        "phase": "reviewing" if pending else task["state"],
        "review_pending": pending,
        "status_label": label,
    }


def self_evaluate() -> dict[str, object]:
    """Inspect the read-only projection seam without opening a task database."""
    checks = {
        "phase_entrypoint": callable(review_phase),
        "checkpoint_resolver": callable(_review_checkpoint),
    }
    return {
        "module": "task_presentation",
        "domain": "Read-only background task review phase projection",
        "current_version": "review-phase-v1",
        "last_evaluated_at": datetime.now(UTC).isoformat(),
        "ok": all(checks.values()),
        "checks": checks,
        "known_limitations": [
            "Reviewing is a presentation phase; durable task state remains running.",
            "Offline inspection does not query checkpoints or validate a live HTTP response.",
        ],
        "improvement_directions": ["Verify checkpoint freshness and HTTP projection with offline fixtures."],
    }
