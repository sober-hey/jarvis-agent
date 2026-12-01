"""S0.2.2: the term checker flags a fourth meaning of "session" and allows the known ones."""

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


check_terms = _load("check_terms")


def test_flags_unknown_session_identifier(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("def load(timeline_session):\n    return timeline_session\n", encoding="utf-8")
    assert len(check_terms.scan([bad])) == 1


def test_allows_known_identifier(tmp_path):
    good = tmp_path / "good.py"
    good.write_text(
        "import session_registry\n\ndef run(session_id):\n    return session_id\n",
        encoding="utf-8",
    )
    assert check_terms.scan([good]) == []


def test_main_zero_on_clean_tree(tmp_path):
    assert check_terms.main([str(tmp_path)]) == 0


def test_empty_allowlist_flags_known_token(tmp_path):
    good = tmp_path / "good.py"
    good.write_text("def run(session_id):\n    return session_id\n", encoding="utf-8")
    assert check_terms.scan([good], allowlist=frozenset()) != []
