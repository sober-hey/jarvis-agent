"""Explicitly imported fixtures for the two company self-check test modules only."""
import builtins
import io
import os
from pathlib import Path
import socket

import pytest

import ceo
import company_model_selection
import delegation_lane
import model_roster


MODES = [None, "off", "on", "ON", "", "invalid"]
HOST_CREDENTIAL_PATHS = frozenset(Path(p).expanduser().resolve()
                                  for p in delegation_lane.KEY_FILES.values())


@pytest.fixture
def offline_company_root(tmp_path, monkeypatch):
    """Keep real roster loading/key checks, but reject host data and credential I/O."""
    host_roots = {Path(p).expanduser().resolve() for p in model_roster.KEY_DIRS}
    host_roots.add(model_roster.default_data_root().resolve())
    host_keys = {Path(p).expanduser().resolve() for p in delegation_lane.KEY_FILES.values()}
    keys = tmp_path / "keys"
    keys.mkdir()
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("JARVIS_COMPANY_ROOT", str(tmp_path))
    monkeypatch.delenv("JARVIS_COMPANY_CEO_MODEL", raising=False)
    monkeypatch.setattr(model_roster, "KEY_DIRS", (keys,))
    monkeypatch.setattr(model_roster, "KEY_DIR", keys)
    monkeypatch.setattr(model_roster, "KEY_FILE_HOSTS", {"fixture.key": "fixture.invalid"})
    monkeypatch.setattr(delegation_lane, "KEY_FILES", {
        k: str(keys / "fixture.key") for k in delegation_lane.KEY_FILES})
    real_roster_path = model_roster.roster_path
    accesses = []

    def roster_path(root):
        path = real_roster_path(root).resolve()
        assert path.is_relative_to(tmp_path.resolve()), "host roster access"
        accesses.append(path)
        return path

    def guard(opener):
        def checked(file, *args, **kwargs):
            if isinstance(file, (str, bytes, os.PathLike)):
                path = Path(os.fsdecode(file)).expanduser().resolve()
                assert path.is_relative_to(tmp_path.resolve()) or not (
                    path in host_keys or any(path.is_relative_to(p) for p in host_roots)
                ), "host data/credential open"
            return opener(file, *args, **kwargs)
        return checked

    for module in (builtins, io, os):
        monkeypatch.setattr(module, "open", guard(module.open))

    def forbidden(*_args, **_kwargs):
        raise AssertionError("self-check must not use network or host CLI")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(ceo, "cli_line_available", lambda *_a, **_kw: False)
    monkeypatch.setattr(model_roster, "roster_path", roster_path)
    assert model_roster.default_data_root() == tmp_path
    assert model_roster.roster_path(tmp_path).is_relative_to(tmp_path)
    yield tmp_path
    assert accesses and all(path.is_relative_to(tmp_path) for path in accesses)


@pytest.fixture
def self_evaluate_offline(offline_company_root):
    """Write an explicit finite roster; candidates() itself is never replaced."""
    root = offline_company_root
    key = root / "keys" / "fixture.key"
    key.write_text("offline-fixture-not-a-credential\n")
    key.chmod(0o600)
    relay = model_roster.Relay("test-direct", "https://fixture.invalid", str(key))
    # CEO 身份被 ceo_pin 钉死为 claude-fable-5-2：夹具花名册里必须有它，
    # 否则自检会如实报"花名册没有 CEO 模型 → ok=False"。
    names = ("claude-fable-5-2", "claude-opus-5-5", "deepseek-v4-pro", "deepseek-flash",
             "deepseek-v4.1-flash", "glm-5.3", "gpt-6.1-sol")
    models = {name: model_roster.ModelEntry(
        id=name, model=name, relay=relay.name, base_url=relay.base_url,
        key_file=str(key), api_mode=relay.api_mode,
        capabilities=("chat", "reasoning", "code")) for name in names}
    model_roster._save(root, model_roster.Roster(relays={relay.name: relay}, models=models))
    rows = company_model_selection.candidates()
    assert {row["id"] for row in rows} == set(names)
    assert rows == company_model_selection.candidates(root)
    return root
