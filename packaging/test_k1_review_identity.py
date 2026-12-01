"""Thinking-model identity and family exclusions for K1 review routing."""
from __future__ import annotations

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


def setup_registry(tmp_path: Path, monkeypatch, model_ids: tuple[str, ...]):
    import model_roster

    key_dir = tmp_path / "keys"
    key_dir.mkdir()
    monkeypatch.setattr(model_roster, "KEY_DIRS", (key_dir,))
    monkeypatch.setattr(model_roster, "KEY_FILE_HOSTS", {"*.key": "review.invalid"})
    monkeypatch.setattr(review, "MODEL_VENDORS_PATH", Path(__file__).resolve().parents[1] / "deploy" / "model_vendors.json")
    monkeypatch.setattr(review, "MODEL_VENDORS_TRUST_ROOT", Path(__file__).resolve().parents[1])
    monkeypatch.setattr(review, "MODEL_VENDORS_OWNER_UID", os.getuid())
    registry = ModelRegistry(tmp_path)
    routes = {}
    for index, model_id in enumerate(model_ids):
        key_path = key_dir / f"model-{index}.key"
        key_path.write_text(f"temporary-{index}", encoding="utf-8")
        key_path.chmod(0o600)
        registry.upsert(model_id, provider="test", name=model_id, task_types=["review"],
                        quality_score=1.0 - index * 0.01, has_key=1, key_path=str(key_path))
        routes[model_id] = {"base_url": "https://review.invalid/v1", "model": model_id,
                            "api_mode": "chat_completions", "headers": {}, "key_file": str(key_path)}
    monkeypatch.setattr(model_roster, "model_route", lambda _root, model_id: routes.get(model_id))
    monkeypatch.setattr(model_roster, "model_routes", lambda _root, model_id: [routes[model_id]] if model_id in routes else [])
    return registry, routes


def test_api_model_alias_cannot_bypass_thinking_model_exclusion(tmp_path: Path, monkeypatch) -> None:
    import model_roster

    _registry, routes = setup_registry(tmp_path, monkeypatch,
                                       ("deepseek-thinking-id", "deepseek-review-alias", "qwen-review-other"))
    routes["deepseek-thinking-id"]["model"] = "deepseek-api-model-x"
    routes["deepseek-review-alias"]["model"] = "deepseek-api-model-x"
    routes["deepseek-review-alias"]["key_file"] = routes["deepseek-thinking-id"]["key_file"]
    routes["qwen-review-other"]["model"] = "qwen-api-model-y"
    client = review.reviewer_from_env({"JARVIS_DATA_ROOT": str(tmp_path),
                                       "JARVIS_THINKING_MODEL": "deepseek-thinking-id"})
    assert client is not None
    assert "deepseek-review-alias" not in client.candidates()
    assert "qwen-review-other" in client.candidates()


def test_thinking_id_and_matching_alias_are_both_used_for_vendor_check(
    tmp_path: Path, monkeypatch
) -> None:
    _registry, routes = setup_registry(
        tmp_path, monkeypatch,
        ("qwen-alias-id", "deepseek-thinking-id", "deepseek-review", "glm-review"),
    )
    routes["deepseek-thinking-id"]["model"] = "vendor-neutral-fixture"
    routes["qwen-alias-id"]["model"] = "vendor-neutral-fixture"
    routes["qwen-alias-id"]["key_file"] = routes["deepseek-thinking-id"]["key_file"]
    client = review.reviewer_from_env({
        "JARVIS_DATA_ROOT": str(tmp_path), "JARVIS_THINKING_MODEL": "deepseek-thinking-id",
    })
    assert client is None


def test_thinking_fallback_api_model_is_excluded(tmp_path: Path, monkeypatch) -> None:
    import model_roster

    _registry, routes = setup_registry(
        tmp_path, monkeypatch,
        ("deepseek-thinking-id", "deepseek-review-fallback-alias", "qwen-review-other"),
    )
    routes["deepseek-thinking-id"]["model"] = "deepseek-primary-model"
    routes["deepseek-thinking-id"]["fallbacks"] = ["deepseek-review-fallback-alias"]
    routes["deepseek-review-fallback-alias"]["model"] = "deepseek-fallback-model"
    routes["qwen-review-other"]["model"] = "qwen-other-model"
    monkeypatch.setattr(
        model_roster, "model_routes",
        lambda _root, model_id: ([routes[model_id], routes["deepseek-review-fallback-alias"]]
                                 if model_id == "deepseek-thinking-id" else [routes[model_id]]
                                 if model_id in routes else []),
    )
    client = review.reviewer_from_env({"JARVIS_DATA_ROOT": str(tmp_path),
                                       "JARVIS_THINKING_MODEL": "deepseek-thinking-id"})
    assert client is not None
    assert "deepseek-review-fallback-alias" not in client.candidates()
    assert "qwen-review-other" in client.candidates()


def test_review_identity_is_recomputed_after_thinking_model_switch(
    tmp_path: Path, monkeypatch
) -> None:
    _registry, routes = setup_registry(
        tmp_path, monkeypatch,
        ("deepseek-thinking-id", "qwen-thinking-id", "deepseek-review-id", "qwen-review-id"),
    )
    env = {"JARVIS_DATA_ROOT": str(tmp_path), "JARVIS_THINKING_MODEL": "deepseek-thinking-id"}
    client = review.reviewer_from_env(env)
    assert client is not None
    assert "deepseek-review-id" not in client.candidates()
    env["JARVIS_THINKING_MODEL"] = "qwen-thinking-id"
    attempted: list[str] = []
    client._post = lambda model, _messages: (attempted.append(model) or (503, ""))
    client.review([])
    assert "qwen-thinking-id" not in attempted
    assert "deepseek-review-id" in attempted


@pytest.mark.parametrize("thinking,reviewer", [
    ("deepseek-flash", "deepseek-v4.1-flash"),
    ("deepseek-flash", "deepseek-v4.1-flash-1017"),
    ("deepseek-v4.1-flash-1017", "deepseek-v4.1-flash"),
    ("deepseek-flash", "deepseek-flash-2030-01-01"),
])
def test_same_vendor_models_are_excluded(tmp_path: Path, monkeypatch,
                                         thinking: str, reviewer: str) -> None:
    _registry, _routes = setup_registry(tmp_path, monkeypatch,
                                        (thinking, reviewer, "qwen-unrelated-model"))
    client = review.reviewer_from_env({"JARVIS_DATA_ROOT": str(tmp_path),
                                       "JARVIS_THINKING_MODEL": thinking})
    assert client is not None
    assert reviewer not in client.candidates()
    assert "qwen-unrelated-model" in client.candidates()


def test_unknown_candidate_vendor_is_excluded(tmp_path: Path, monkeypatch) -> None:
    _registry, _routes = setup_registry(
        tmp_path, monkeypatch, ("deepseek-thinking-id", "unmapped-review-id", "qwen-review-id")
    )
    client = review.reviewer_from_env({"JARVIS_DATA_ROOT": str(tmp_path),
                                       "JARVIS_THINKING_MODEL": "deepseek-thinking-id"})
    assert client is not None
    assert "unmapped-review-id" not in client.candidates()
    assert "qwen-review-id" in client.candidates()


def test_conflicting_model_id_and_route_vendors_are_excluded(tmp_path: Path, monkeypatch) -> None:
    _registry, routes = setup_registry(
        tmp_path, monkeypatch, ("deepseek-thinking-id", "qwen-review-id", "glm-review-id")
    )
    routes["qwen-review-id"]["model"] = "claude-route-model"
    client = review.reviewer_from_env({"JARVIS_DATA_ROOT": str(tmp_path),
                                       "JARVIS_THINKING_MODEL": "deepseek-thinking-id"})
    assert client is not None
    assert "qwen-review-id" not in client.candidates()
    assert "glm-review-id" in client.candidates()


def test_path_prefix_and_final_model_segment_vendor_conflict_is_unknown() -> None:
    rules = {
        "deepseek": {"prefixes": ("deepseek/",), "patterns": ()},
        "alibaba": {"prefixes": ("qwen",), "patterns": ()},
    }
    assert review._vendor_for("DeepSeek/Qwen-Max", rules) is None


@pytest.mark.parametrize("contents", ["{broken", "{}", ""])
def test_invalid_model_vendor_manifest_fails_closed(tmp_path: Path, monkeypatch,
                                                    contents: str) -> None:
    _registry, _routes = setup_registry(tmp_path, monkeypatch,
                                        ("deepseek-thinking-id", "qwen-review-id"))
    manifest = tmp_path / "model_vendors.json"
    manifest.write_text(contents, encoding="utf-8")
    manifest.chmod(0o600)
    monkeypatch.setattr(review, "MODEL_VENDORS_PATH", manifest)
    monkeypatch.setattr(review, "MODEL_VENDORS_TRUST_ROOT", tmp_path)
    monkeypatch.setattr(review, "MODEL_VENDORS_OWNER_UID", os.getuid())
    assert review.reviewer_from_env({"JARVIS_DATA_ROOT": str(tmp_path),
                                    "JARVIS_THINKING_MODEL": "deepseek-thinking-id"}) is None


@pytest.mark.parametrize("mode", ["symlink", "group_write", "other_write", "other_owner"])
def test_unsafe_model_vendor_manifest_fails_closed(tmp_path: Path, monkeypatch, mode: str) -> None:
    _registry, _routes = setup_registry(tmp_path, monkeypatch,
                                        ("deepseek-thinking-id", "qwen-review-id"))
    manifest = tmp_path / "model_vendors.json"
    target = tmp_path / "vendor-data.json"
    target.write_text(
        '{"version":1,"source":"fixture","vendors":{'
        '"deepseek":{"prefixes":["deepseek-"],"source":"fixture"},'
        '"alibaba":{"prefixes":["qwen"],"source":"fixture"}}}',
        encoding="utf-8",
    )
    target.chmod(0o600)
    if mode == "symlink":
        manifest.symlink_to(target)
    else:
        target.rename(manifest)
        manifest.chmod({"group_write": 0o620, "other_write": 0o602,
                        "other_owner": 0o600}[mode])
        if mode == "other_owner":
            monkeypatch.setattr(review.os, "getuid", lambda: 24680)
            real_fstat = review.os.fstat

            class ForeignOwnerStat:
                def __init__(self, metadata):
                    self.metadata = metadata
                    self.st_uid = 987654321

                def __getattr__(self, name):
                    return getattr(self.metadata, name)

            monkeypatch.setattr(
                review.os, "fstat", lambda fd: ForeignOwnerStat(real_fstat(fd))
            )
    monkeypatch.setattr(review, "MODEL_VENDORS_PATH", manifest)
    monkeypatch.setattr(review, "MODEL_VENDORS_TRUST_ROOT", tmp_path)
    monkeypatch.setattr(review, "MODEL_VENDORS_OWNER_UID", os.getuid())
    with pytest.raises((OSError, ValueError)):
        review._load_model_vendors()


def test_model_vendor_manifest_rejects_unsafe_parent_directory(
    tmp_path: Path, monkeypatch
) -> None:
    _registry, _routes = setup_registry(
        tmp_path, monkeypatch, ("deepseek-thinking-id", "qwen-review-id")
    )
    trusted = tmp_path / "trusted"
    target = tmp_path / "target"
    trusted.mkdir()
    (target / "deploy").mkdir(parents=True)
    manifest = target / "deploy" / "model_vendors.json"
    manifest.write_text(
        '{"version":1,"source":"fixture","vendors":{"deepseek":'
        '{"prefixes":["deepseek"],"source":"fixture"}}}', encoding="utf-8"
    )
    manifest.chmod(0o600)
    (trusted / "deploy").symlink_to(target / "deploy", target_is_directory=True)
    monkeypatch.setattr(review, "MODEL_VENDORS_PATH", trusted / "deploy" / "model_vendors.json")
    monkeypatch.setattr(review, "MODEL_VENDORS_TRUST_ROOT", trusted)
    monkeypatch.setattr(review, "MODEL_VENDORS_OWNER_UID", os.getuid())
    with pytest.raises(ValueError, match="symlink"):
        review._load_model_vendors()


def test_model_vendor_manifest_rejects_group_writable_parent(
    tmp_path: Path, monkeypatch
) -> None:
    _registry, _routes = setup_registry(
        tmp_path, monkeypatch, ("deepseek-thinking-id", "qwen-review-id")
    )
    trusted = tmp_path / "trusted"
    deploy = trusted / "deploy"
    deploy.mkdir(parents=True)
    manifest = deploy / "model_vendors.json"
    manifest.write_text(
        '{"version":1,"source":"fixture","vendors":{"deepseek":'
        '{"prefixes":["deepseek"],"source":"fixture"}}}', encoding="utf-8"
    )
    manifest.chmod(0o600)
    deploy.chmod(0o770)
    monkeypatch.setattr(review, "MODEL_VENDORS_PATH", manifest)
    monkeypatch.setattr(review, "MODEL_VENDORS_TRUST_ROOT", trusted)
    monkeypatch.setattr(review, "MODEL_VENDORS_OWNER_UID", os.getuid())
    with pytest.raises(ValueError):
        review._load_model_vendors()


def test_model_vendor_manifest_requires_root_owner_by_default() -> None:
    assert review._vendor_owner_uid({}) == 0


def test_model_vendor_manifest_owner_is_run_user_on_local_site() -> None:
    # 本机部署（macOS + JARVIS_BASE）整棵树归运行用户。
    assert review._vendor_owner_uid({"JARVIS_BASE": "/Volumes/x/JARVIS"}, platform="darwin") == os.getuid()
    assert review._vendor_owner_uid({"JARVIS_BASE": ""}, platform="darwin") == 0
    assert review._vendor_owner_uid({}, platform="darwin") == 0


def test_model_vendor_manifest_server_requires_root_even_with_base() -> None:
    # 服务器（Linux）即使设了 JARVIS_BASE 也只认 root。
    assert review._vendor_owner_uid({"JARVIS_BASE": "/srv/x"}, platform="linux") == 0
    assert review._vendor_owner_uid({}, platform="linux") == 0


def test_model_vendor_manifest_local_site_still_rejects_group_writable(
    tmp_path: Path, monkeypatch
) -> None:
    manifest = tmp_path / "model_vendors.json"
    manifest.write_text(
        '{"version":1,"source":"fixture","vendors":{"deepseek":'
        '{"prefixes":["deepseek"],"source":"fixture"}}}', encoding="utf-8"
    )
    manifest.chmod(0o620)
    monkeypatch.setattr(review, "MODEL_VENDORS_PATH", manifest)
    monkeypatch.setattr(review, "MODEL_VENDORS_TRUST_ROOT", tmp_path)
    monkeypatch.setattr(review, "MODEL_VENDORS_OWNER_UID",
                        review._vendor_owner_uid({"JARVIS_BASE": str(tmp_path)}, platform="darwin"))
    with pytest.raises(ValueError):
        review._load_model_vendors()


def test_model_vendor_manifest_rejects_nonroot_file_owner(
    tmp_path: Path, monkeypatch
) -> None:
    manifest = tmp_path / "model_vendors.json"
    manifest.write_text(
        '{"version":1,"source":"fixture","vendors":{"deepseek":'
        '{"prefixes":["deepseek"],"source":"fixture"}}}', encoding="utf-8"
    )
    manifest.chmod(0o600)
    monkeypatch.setattr(review, "MODEL_VENDORS_PATH", manifest)
    monkeypatch.setattr(review, "MODEL_VENDORS_TRUST_ROOT", tmp_path)
    monkeypatch.setattr(review, "MODEL_VENDORS_OWNER_UID", 0)
    real_lstat = review.os.lstat

    class RootOwnedStat:
        def __init__(self, metadata):
            self.metadata = metadata
            self.st_uid = 0

        def __getattr__(self, name):
            return getattr(self.metadata, name)

    class ForeignOwnerStat:
        def __init__(self, metadata):
            self.metadata = metadata
            self.st_uid = 24680

        def __getattr__(self, name):
            return getattr(self.metadata, name)

    def fake_lstat(path):
        metadata = real_lstat(path)
        return ForeignOwnerStat(metadata) if Path(path) == manifest else RootOwnedStat(metadata)

    monkeypatch.setattr(review.os, "getuid", lambda: 24680)
    monkeypatch.setattr(review.os, "lstat", fake_lstat)
    real_fstat = review.os.fstat
    monkeypatch.setattr(review.os, "fstat", lambda fd: ForeignOwnerStat(real_fstat(fd)))
    with pytest.raises(ValueError, match="ownership"):
        review._load_model_vendors()


def test_unknown_thinking_vendor_has_no_candidate(tmp_path: Path, monkeypatch) -> None:
    _registry, _routes = setup_registry(tmp_path, monkeypatch,
                                        ("unmapped-thinking-id", "qwen-review-id"))
    assert review.reviewer_from_env({"JARVIS_DATA_ROOT": str(tmp_path),
                                    "JARVIS_THINKING_MODEL": "unmapped-thinking-id"}) is None


def test_unresolvable_thinking_model_fails_closed(tmp_path: Path, monkeypatch) -> None:
    setup_registry(tmp_path, monkeypatch, ("review-id",))
    assert review.reviewer_from_env({"JARVIS_DATA_ROOT": str(tmp_path),
                                    "JARVIS_THINKING_MODEL": "not-in-roster"}) is None
