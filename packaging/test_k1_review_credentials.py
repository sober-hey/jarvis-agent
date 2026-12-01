"""Credential path/host/permission checks using temporary key material only."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

SRC = str(Path(__file__).resolve().parent.parent / "src")
if sys.path[:1] != [SRC]:
    sys.path.insert(0, SRC)
if "jarvis" in sys.modules and not hasattr(sys.modules["jarvis"], "__path__"):
    sys.modules.pop("jarvis", None)

from jarvis import k1_self_review as review
from model_registry import ModelRegistry


@pytest.fixture(autouse=True)
def _manifest_test_trust(monkeypatch) -> None:
    monkeypatch.setattr(review, "MODEL_VENDORS_PATH", Path(__file__).resolve().parents[1] / "deploy" / "model_vendors.json")
    monkeypatch.setattr(review, "MODEL_VENDORS_TRUST_ROOT", Path(__file__).resolve().parents[1])
    monkeypatch.setattr(review, "MODEL_VENDORS_OWNER_UID", os.getuid())


@pytest.mark.parametrize("invalid_case", ["outside_path", "host_mismatch", "broad_permissions"])
def test_invalid_key_file_is_skipped_and_never_sent(
    tmp_path: Path, monkeypatch, invalid_case: str,
) -> None:
    import model_roster

    key_dir = tmp_path / "allowed-keys"
    key_dir.mkdir()
    monkeypatch.setattr(model_roster, "KEY_DIRS", (key_dir,))
    monkeypatch.setattr(model_roster, "KEY_FILE_HOSTS", {"review-*.key": "review.invalid"})
    root = tmp_path / "data"
    registry = ModelRegistry(root)
    routes = {}

    def register(model_id: str, path: Path, base_url: str, score: float) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("temporary-fixture-key-" + model_id, encoding="utf-8")
        path.chmod(0o600)
        registry.upsert(model_id, provider="test", name=model_id, task_types=["review"],
                        quality_score=score, has_key=1, key_path=str(path))
        routes[model_id] = {"base_url": base_url, "model": model_id,
                            "api_mode": "chat_completions", "headers": {}, "key_file": str(path)}

    thinker_key = key_dir / "review-thinker.key"
    bad_key = (tmp_path / "outside" / "review-bad.key"
               if invalid_case == "outside_path" else key_dir / "review-bad.key")
    bad_url = "https://wrong.invalid/v1" if invalid_case == "host_mismatch" else "https://review.invalid/v1"
    register("deepseek-thinking-model", thinker_key, "https://review.invalid/v1", 0.5)
    register("qwen-bad-review", bad_key, bad_url, 1.0)
    register("qwen-good-review", key_dir / "review-good.key", "https://review.invalid/v1", 0.9)
    if invalid_case == "broad_permissions":
        bad_key.chmod(0o644)

    monkeypatch.setattr(model_roster, "model_route", lambda _root, model_id: routes.get(model_id))
    monkeypatch.setattr(model_roster, "model_routes", lambda _root, model_id: [routes[model_id]] if model_id in routes else [])
    sent: list[tuple[str, str]] = []

    class Response:
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return None
        def read(self):
            content = json.dumps({"decision": "approve", "reason": "fixture"})
            return json.dumps({"choices": [{"message": {"content": content}}]}).encode()

    def opener(request, timeout):
        del timeout
        sent.append((request.full_url, request.get_header("Authorization") or ""))
        return Response()

    client = review.reviewer_from_env(
        {"JARVIS_DATA_ROOT": str(root), "JARVIS_THINKING_MODEL": "deepseek-thinking-model"},
        opener=opener,
    )
    assert client is not None
    assert client.candidates() == ("qwen-good-review",)
    result = client.review([{"role": "user", "content": "fixture review"}])
    assert result.decision == review.DECISION_APPROVE
    assert sent == [("https://review.invalid/v1/chat/completions", "Bearer temporary-fixture-key-qwen-good-review")]
    assert all("wrong.invalid" not in url for url, _auth in sent)
    assert all("temporary-fixture-key-bad-review" not in auth for _url, auth in sent)
