from __future__ import annotations

import os
from pathlib import Path

import chat_entry


def test_accepts_product_owned_private_plugin_directory(tmp_path: Path) -> None:
    plugins = tmp_path / "engine-home" / "plugins"
    plugins.mkdir(parents=True)
    assert chat_entry._deployed_plugin_root(tmp_path) == [plugins.resolve()]


def test_rejects_missing_file_and_symlink(tmp_path: Path) -> None:
    home = tmp_path / "engine-home"
    home.mkdir()
    plugins = home / "plugins"
    assert chat_entry._deployed_plugin_root(tmp_path) == []

    plugins.write_text("not a directory", encoding="utf-8")
    assert chat_entry._deployed_plugin_root(tmp_path) == []

    plugins.unlink()
    actual = tmp_path / "actual-plugins"
    actual.mkdir()
    plugins.symlink_to(actual, target_is_directory=True)
    assert chat_entry._deployed_plugin_root(tmp_path) == []


def test_rejects_group_or_other_writable_plugin_directory(tmp_path: Path) -> None:
    plugins = tmp_path / "engine-home" / "plugins"
    plugins.mkdir(parents=True)
    for mode in (0o770, 0o707):
        plugins.chmod(mode)
        assert chat_entry._deployed_plugin_root(tmp_path) == []


def test_rejects_plugin_directory_owned_by_another_user(tmp_path: Path, monkeypatch) -> None:
    plugins = tmp_path / "engine-home" / "plugins"
    plugins.mkdir(parents=True)
    real_uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real_uid + 1)
    assert chat_entry._deployed_plugin_root(tmp_path) == []
