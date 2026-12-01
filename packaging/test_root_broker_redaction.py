"""argv uploaded to a third-party cloud must never carry a secret."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
import unittest
from pathlib import Path

BROKER = Path(__file__).resolve().parents[1] / "scripts" / "jarvis-root-broker"


def _load_broker():
    loader = importlib.machinery.SourceFileLoader("jarvis_root_broker_under_test", str(BROKER))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module
    loader.exec_module(module)
    return module


class ArgvRedactionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.broker = _load_broker()

    def test_short_option_with_attached_password_is_masked(self) -> None:
        self.assertEqual(
            self.broker.redact_argv(["mysql", "-pP@ssw0rd123"]),
            ["mysql", "-p***"],
        )

    def test_userinfo_is_masked_in_all_three_forms(self) -> None:
        self.assertEqual(
            self.broker.redact_argv(["curl", "-uadmin:Hunter2Secret"]),
            ["curl", "-u***"],
        )
        self.assertEqual(
            self.broker.redact_argv(["curl", "-u", "admin:Hunter2Secret"]),
            ["curl", "-u", "***"],
        )
        self.assertEqual(
            self.broker.redact_argv(["curl", "--user", "admin:Hunter2Secret"]),
            ["curl", "--user", "***"],
        )

    def test_ordinary_host_and_port_arguments_are_untouched(self) -> None:
        self.assertEqual(
            self.broker.redact_argv(["ping", "-c", "4", "127.0.0.1:8080"]),
            ["ping", "-c", "4", "127.0.0.1:8080"],
        )
        self.assertEqual(
            self.broker.redact_argv(["psql", "-h", "db.internal"]),
            ["psql", "-h", "db.internal"],
        )


if __name__ == "__main__":
    unittest.main()
