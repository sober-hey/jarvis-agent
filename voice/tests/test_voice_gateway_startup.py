"""Startup resilience: optional subsystems degrade, they never abort the gateway."""

from __future__ import annotations

import importlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace


class LoadOptionalDuplexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.gateway = importlib.import_module("voice_gateway")

    def test_malformed_duplex_block_degrades_instead_of_raising(self) -> None:
        # A one-character typo in voice_config.json used to raise NameError inside
        # run_cli, so the whole voice entry point failed to start.
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "voice_config.json"
            config.write_text(json.dumps({"duplex": "mosslive"}), encoding="utf-8")
            args = SimpleNamespace(voice_config=str(config), device_store=None)
            duplex, persona, device_store = self.gateway.load_optional_duplex(args)
        self.assertIsNone(duplex)
        self.assertIsNone(persona)
        self.assertIsNone(device_store)

    def test_missing_voice_config_degrades(self) -> None:
        args = SimpleNamespace(voice_config="/nonexistent/voice_config.json", device_store=None)
        self.assertEqual(self.gateway.load_optional_duplex(args), (None, None, None))

    def test_shipped_config_loads_duplex_settings(self) -> None:
        args = SimpleNamespace(voice_config=None, device_store=None)
        duplex, _persona, _device_store = self.gateway.load_optional_duplex(args)
        self.assertIsNotNone(duplex)
        self.assertTrue(duplex.providers)


if __name__ == "__main__":
    unittest.main()
