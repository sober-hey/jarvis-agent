"""The secret gate must not be bypassable by a substring of a fixture word."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_secrets.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_secrets_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


FAKE_KEY = b"sk-" + b"A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


class FixtureExemptionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = _load()
        self.gate.HITS.clear()

    def _hits(self, line: bytes) -> int:
        self.gate.HITS.clear()
        self.gate.scan("fixture.py", line + b"\n", None)
        return len(self.gate.HITS)

    def test_words_containing_test_do_not_exempt_a_real_key(self) -> None:
        self.assertEqual(self._hits(b'latest_key = "' + FAKE_KEY + b'"'), 1)
        self.assertEqual(self._hits(b'contest_token = "' + FAKE_KEY + b'"'), 1)

    def test_whole_word_fixture_markers_still_exempt(self) -> None:
        self.assertEqual(self._hits(b'test_key = "' + FAKE_KEY + b'"'), 0)
        self.assertEqual(self._hits(b'# example: "' + FAKE_KEY + b'"'), 0)
        self.assertEqual(self._hits(b'placeholder = "' + FAKE_KEY + b'"'), 0)

    def test_aws_key_on_a_latest_line_is_reported(self) -> None:
        self.assertEqual(self._hits(b'latest = "AKIA' + b"Q" * 16 + b'"'), 1)


if __name__ == "__main__":
    unittest.main()
