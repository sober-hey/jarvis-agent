"""Offline self-evaluation and in-memory negative controls; no real model calls."""

import builtins
import json
import os
import socket
import subprocess
from pathlib import Path

import pytest

import moa_ceo


def _deny_external_io(monkeypatch, forbidden):
    for name in ("load_roster", "roster_caller", "run_step", "_book"):
        monkeypatch.setattr(moa_ceo, name, forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(Path, "open", forbidden)
    monkeypatch.setattr(builtins, "open", forbidden)
    monkeypatch.setattr(os, "open", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)


def test_self_evaluate_checks_pass_without_external_io(monkeypatch):
    attempts = []

    def forbidden(*args, **kwargs):
        attempts.append(True)
        raise AssertionError("offline self_evaluate attempted external I/O")

    _deny_external_io(monkeypatch, forbidden)
    result = moa_ceo.self_evaluate()
    assert attempts == []
    assert result["mode"] == "offline_invariants_only"
    assert result["checks"]
    assert all(value is True for value in result["checks"].values()), result
    assert result["ok"] is True


@pytest.mark.parametrize("entrypoint", ["builtins.open", "os.open", "subprocess.Popen"])
def test_io_guard_detects_self_evaluation_io_regression(monkeypatch, entrypoint):
    # Sentinels ensure even a broken guard cannot read a file or spawn a process.
    def escaped(*args, **kwargs):
        raise RuntimeError("I/O escaped the self-evaluation guard")

    module, name = {"builtins.open": (builtins, "open"), "os.open": (os, "open"),
                    "subprocess.Popen": (subprocess, "Popen")}[entrypoint]
    monkeypatch.setattr(module, name, escaped)

    def regressed():
        getattr(module, name)("synthetic-no-resource")
        return {"ok": True}

    monkeypatch.setattr(moa_ceo, "self_evaluate", regressed)
    with pytest.raises(AssertionError, match="offline self_evaluate attempted external I/O"):
        test_self_evaluate_checks_pass_without_external_io(monkeypatch)


def test_self_evaluate_detects_two_reference_admission(monkeypatch):
    original = moa_ceo.validate_spec

    def accepts_two(spec, **kwargs):
        if len(spec.get("reference_models", [])) == 2:
            return []
        return original(spec, **kwargs)

    monkeypatch.setattr(moa_ceo, "validate_spec", accepts_two)
    result = moa_ceo.self_evaluate()
    print("NEGATIVE_CONTROL " + json.dumps(result, sort_keys=True))
    assert result["checks"]["two_references_rejected"] is False
    assert result["ok"] is False


@pytest.mark.parametrize("name", ["parse_spec", "_moa_step_identity", "requires_tool_or_action",
                                  "_moa_infra_failure"])
def test_self_evaluate_reports_broken_helpers(monkeypatch, name):
    def broken(*args, **kwargs):
        raise RuntimeError("in-memory self-evaluation negative control")

    monkeypatch.setattr(moa_ceo, name, broken)
    result = moa_ceo.self_evaluate()
    assert result["ok"] is False
    assert any(value is False for value in result["checks"].values())
