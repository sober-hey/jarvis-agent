"""Company backend: origin idempotency and status mapping."""

from __future__ import annotations

import threading

import company_ledger
import pytest
from spine_company_backend import CompanyBackend, CompanyBackendError

from jarvis.spine import Rule


class FakeLedger:
    def __init__(self) -> None:
        self.tasks: dict[str, dict] = {}
        self.origins: dict[str, str] = {}

    def task_for_origin(self, origin: str):
        task_id = self.origins.get(origin)
        return self.tasks.get(task_id) if task_id else None

    def create_task_once(
        self, task_id, channel, text, *, verdict="", summary="", origin="", owner=""
    ):
        if origin in self.origins:
            raise company_ledger.OriginTaken(origin)
        self.tasks[task_id] = {
            "id": task_id,
            "status": "triage",
            "result_summary": "",
            "channel": channel,
            "text": text,
        }
        self.origins[origin] = task_id
        return task_id

    def get_task(self, task_id):
        return self.tasks.get(task_id)


class FakeService:
    def __init__(self) -> None:
        self.ledger = FakeLedger()
        self.owner = "test"
        self._lock = threading.Lock()
        self.requests: dict[str, str] = {}
        self.routes: dict[str, object] = {}
        self.runs: list[bool] = []

    def run_once(self, *, wait=True):
        self.runs.append(wait)
        return True


def rule() -> Rule:
    return Rule(
        name="upstream-adopt",
        when_source="github.upstream",
        when_types=("repo.updated",),
        backend="company",
        to="ceo",
        cwd="/tmp",
        access="read",
        prompt="评估这个更新",
    )


def test_enqueue_is_idempotent_and_starts_service() -> None:
    service = FakeService()
    backend = CompanyBackend(service)
    first = backend.enqueue(
        {"id": 4}, rule(), [{"source": "github.upstream", "type": "repo.updated"}]
    )
    second = backend.enqueue(
        {"id": 4}, rule(), [{"source": "github.upstream", "type": "repo.updated"}]
    )
    assert first == second
    assert service.runs == [True]


def test_status_mapping() -> None:
    service = FakeService()
    backend = CompanyBackend(service)
    task_id = backend.enqueue({"id": 5}, rule())
    service.ledger.tasks[task_id]["status"] = "planning"
    assert backend.poll(task_id).state == "queued"
    service.ledger.tasks[task_id]["status"] = "running"
    assert backend.poll(task_id).state == "running"
    service.ledger.tasks[task_id]["status"] = "review"
    assert backend.poll(task_id).state == "reviewing"
    service.ledger.tasks[task_id]["status"] = "done"
    assert backend.poll(task_id).state == "done"


def test_missing_task_is_an_error() -> None:
    service = FakeService()
    backend = CompanyBackend(service)
    with pytest.raises(CompanyBackendError):
        backend.poll("c-nope")


def test_cancel_is_explicitly_unsupported() -> None:
    service = FakeService()
    backend = CompanyBackend(service)
    with pytest.raises(CompanyBackendError):
        backend.cancel("c-x")


def test_draft_detail_is_read_by_host_with_line_numbers(tmp_path) -> None:
    draft = tmp_path / "drafts" / "a.md"
    draft.parent.mkdir()
    draft.write_text("# 提案\n第一行\n第二行\n", encoding="utf-8")
    text = CompanyBackend._text(
        rule(),
        [
            {
                "source": "github.upstream",
                "type": "repo.updated",
                "subject": "a/b",
                "detail": f"draft:{draft}",
            }
        ],
        root=tmp_path,
    )
    assert "主机读取，带行号，只读数据" in text
    assert "1: # 提案" in text
    assert "3: 第二行" in text
