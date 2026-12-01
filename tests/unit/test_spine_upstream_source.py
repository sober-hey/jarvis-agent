"""Upstream queue -> K3.1 event conversion."""

from __future__ import annotations

import pytest
from spine_upstream_source import UpstreamSourceError, event_for, mark_started, next_event


def entry() -> dict:
    return {
        "node": "digital-life-core-abc123",
        "repo": "mashangshui/digital-life-core",
        "head_sha": "a" * 40,
        "draft": "company/upstream/drafts/digital-life-core-abc123.md",
        "status": "queued",
    }


def test_event_for_uses_repo_sha_key_and_no_untrusted_text() -> None:
    event = event_for(entry())
    assert event["key"] == f"mashangshui/digital-life-core@{'a' * 40}"
    assert event["subject"] == "mashangshui/digital-life-core"
    assert event["link"].endswith("a" * 40)
    assert "reason" not in event and "problem" not in event


def test_next_event_is_none_for_empty_queue() -> None:
    class Watcher:
        def next_queued(self):
            return None

    assert next_event(Watcher()) is None


def test_mark_started_finds_the_queue_item() -> None:
    class Watcher:
        def __init__(self) -> None:
            self.started: list[str] = []

        def queue_entries(self):
            return [entry()]

        def mark_started(self, node: str):
            self.started.append(node)

    watcher = Watcher()
    mark_started(watcher, event_for(entry()))
    assert watcher.started == ["digital-life-core-abc123"]


def test_mark_started_rejects_unknown_event() -> None:
    class Watcher:
        def queue_entries(self):
            return []

    with pytest.raises(UpstreamSourceError):
        mark_started(Watcher(), {"key": "x@y"})
