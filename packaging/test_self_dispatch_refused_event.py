"""The refusal event name must exist in this module: a denial must not NameError."""

from __future__ import annotations

import importlib
import unittest

import sys as _sys
import pathlib as _pathlib
_src = str(_pathlib.Path(__file__).resolve().parents[1] / "src")
while _src in _sys.path:
    _sys.path.remove(_src)
_sys.path.insert(0, _src)
_j = _sys.modules.get("jarvis")
if _j is not None and not hasattr(_j, "__path__"):
    del _sys.modules["jarvis"]

from jarvis.k0.tasks import self_dispatch


class RefusedEventTests(unittest.TestCase):
    def test_refused_event_constant_exists_and_matches_the_product_contract(self) -> None:
        # packaging/k0_tasks_runtime defines REFUSED_EVENT = "k0_refused"; the
        # kernel may not import that module, so the name has to live here too.
        self.assertEqual(self_dispatch.REFUSED_EVENT, "k0_refused")

    def test_result_event_constant_matches_the_product_contract(self) -> None:
        self.assertEqual(self_dispatch.RESULT_EVENT, "k0_result")

    def test_refused_view_is_buildable_without_a_name_error(self) -> None:
        view = {"state": "denied", "error_code": "risk"}
        built = {**dict(view), "type": self_dispatch.REFUSED_EVENT, "state": "refused"}
        self.assertEqual(built["type"], "k0_refused")


if __name__ == "__main__":
    unittest.main()
