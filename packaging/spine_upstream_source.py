"""Turn one `upstream_watch` queue entry into a K3.1 event.

The queue stays authoritative until `mark_started` is called after the event is
committed.  Only routing words go in the event; the draft path is data.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


class UpstreamSourceError(RuntimeError):
    """The upstream queue entry cannot become a valid event."""


def event_for(entry: Mapping[str, Any]) -> dict[str, Any]:
    repo = str(entry.get("repo") or "").strip()
    sha = str(entry.get("head_sha") or "").strip()
    node = str(entry.get("node") or "").strip()
    if not repo or not sha or not node:
        raise UpstreamSourceError("upstream entry needs repo/head_sha/node")
    draft = str(entry.get("draft") or "").strip()
    if draft and not draft.startswith("company/"):
        draft = "company/" + draft
    return {
        "source": "github.upstream",
        "key": f"{repo}@{sha}",
        "type": "repo.updated",
        "subject": repo,
        "summary": f"upstream {repo} {sha[:8]}",
        "detail": f"draft:{draft}" if draft else "",
        "link": f"https://github.com/{repo}/commit/{sha}",
        "hops": 0,
    }


def next_event(watcher: Any) -> dict[str, Any] | None:
    entry = watcher.next_queued()
    if entry is None:
        return None
    return event_for(entry)


def mark_started(watcher: Any, event: Mapping[str, Any]) -> None:
    """Mark the queue item behind ``event`` started after a successful commit."""

    key = str(event.get("key") or "")
    if "@" not in key:
        raise UpstreamSourceError("event key is not repo@sha")
    repo, sha = key.split("@", 1)
    for entry in watcher.queue_entries():
        if entry.get("repo") == repo and entry.get("head_sha") == sha and entry.get("status") == "queued":
            watcher.mark_started(str(entry["node"]))
            return
    raise UpstreamSourceError("no queued entry matches the event")

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "spine_upstream_source",
        "domain": "feature_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
