"""S0.4.2: rollback drill is dry-run only and knows each stage's switches."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    path = ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


drill = _load("rollback_drill")


def test_flags_for_known_stage():
    assert drill.flags_for("p1") == ("JARVIS_SESSION_MODE",)


def test_unknown_stage_returns_2():
    assert drill.main(["--stage", "zzz"]) == 2


def test_build_env_all_off():
    env = drill.build_env("p2", "off")
    assert set(env.values()) == {"off"}
    assert set(env) == set(drill.STAGE_FLAGS["p2"])


def test_dry_run_prints_no_restart(capsys, monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("rollback drill must never restart a service")

    monkeypatch.setattr("subprocess.run", boom)
    monkeypatch.setattr("os.system", boom)
    assert drill.main(["--stage", "p1", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "重启" in out
    assert "main-brain" not in out


def test_flags_exist_in_mode_flags():
    import mode_flags

    for stage, flags in drill.STAGE_FLAGS.items():
        for flag in flags:
            assert flag in mode_flags.REGISTERED, (stage, flag)
