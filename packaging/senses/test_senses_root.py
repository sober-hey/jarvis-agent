"""default_adapters() 必须跟随 JARVIS_SENSES_ROOT（Hermes 2026-10-27）。"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from senses import api  # noqa: E402


def _paths(adapters):
    out = []
    for adapter in adapters:
        out.extend(str(v) for v in vars(adapter).values() if isinstance(v, Path))
    return out


class SensesRootTest(unittest.TestCase):
    def test_env_root_is_used_for_every_source(self):
        with mock.patch.dict(os.environ, {"JARVIS_SENSES_ROOT": "/srv/senses-x"}):
            paths = _paths(api.default_adapters())
        self.assertEqual(len(paths), 5)
        for p in paths:
            self.assertTrue(p.startswith("/srv/senses-x/"), p)
        self.assertNotIn("/srv/senses-x/activitywatch/peewee-sqlite.v2.db", paths)

    def test_without_env_keeps_mac_default(self):
        env = {k: v for k, v in os.environ.items() if k != "JARVIS_SENSES_ROOT"}
        with mock.patch.dict(os.environ, env, clear=True):
            paths = _paths(api.default_adapters())
        self.assertIn("/Volumes/扩展硬盘/hermes/tracks", paths)


if __name__ == "__main__":
    unittest.main()
