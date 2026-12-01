"""Duplex config + ledger fields (offline, real MindStore in a temp dir)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from duplex import config
from inner_loop import MindStore
from voice_ledger import VoiceLedger


class ConfigTest(unittest.TestCase):
    def test_missing_block_defaults_to_cascade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "voice_config.json"
            path.write_text(json.dumps({"model": "x"}), encoding="utf-8")
            settings = config.load(path)
        self.assertEqual(settings.active, "cascade")
        self.assertEqual(settings.max_sessions, 1)

    def test_parses_block_and_provider(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "voice_config.json"
            path.write_text(
                json.dumps(
                    {
                        "duplex": {
                            "active": "mosslive",
                            "fallback": ["mosslive", "cascade"],
                            "max_sessions": 2,
                            "providers": {
                                "mosslive": {
                                    "model": "moss-live-1.0",
                                    "key_file": "~/.jarvis/moss.key",
                                    "voice_id": "v1",
                                    "send_timezone": False,
                                }
                            },
                            "cost": {
                                "monthly_limit": 500,
                                "warn_ratio": 0.8,
                                "price_per_minute": 0,
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            settings = config.load(path)
            provider = settings.provider_config("mosslive")
        self.assertEqual(settings.active, "mosslive")
        self.assertEqual(settings.max_sessions, 2)
        self.assertEqual(provider.model, "moss-live-1.0")
        self.assertEqual(provider.voice_id, "v1")
        self.assertFalse(provider.option("send_timezone"))

    def test_active_without_block_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "voice_config.json"
            path.write_text(json.dumps({"duplex": {"active": "mosslive"}}), encoding="utf-8")
            with self.assertRaises(ValueError):
                config.load(path)


class DuplexLedgerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="jarvis-duplex-ledger-")
        self.addCleanup(self.temp.cleanup)
        with patch("product_home.protected_paths", return_value=()):
            self.store = MindStore(Path(self.temp.name).resolve())
        self.ledger = VoiceLedger(self.store)

    def rows(self, category: str) -> list[dict[str, object]]:
        with self.store.connection() as db:
            return [
                {"category": row["category"], "payload": json.loads(row["payload"])}
                for row in db.execute(
                    "SELECT category,payload FROM entries WHERE category=? ORDER BY seq",
                    (category,),
                )
            ]

    def test_turn_fields_and_origin(self) -> None:
        self.ledger.record_duplex_turn(
            "t1",
            device_id="mac",
            user_text="打开灯",
            assistant_text="好的，Sir",
            run_id="r1",
            first_audio_ms=280,
            origin="foreground",
            interrupted=True,
            played_audio_ms=120,
            timestamp="2026-11-14T10:00:00+00:00",
        )
        rows = self.rows("voice_duplex_turn")
        self.assertEqual(len(rows), 1)
        payload = rows[0]["payload"]
        self.assertEqual(payload["turn_id"], "t1")
        self.assertEqual(payload["origin"], "foreground")
        self.assertTrue(payload["interrupted"])
        self.assertEqual(payload["played_audio_ms"], 120)

    def test_session_and_cost(self) -> None:
        self.ledger.record_duplex_session(
            "s1",
            provider="mosslive",
            device_id="mac",
            started_at="2026-11-14T10:00:00+00:00",
            ended_at="2026-11-14T10:05:00+00:00",
            duration_ms=300000,
            reason="hangup",
        )
        self.ledger.record_duplex_cost("s1", seconds=300, amount=0.0)
        self.assertEqual(len(self.rows("voice_duplex_session")), 1)
        self.assertEqual(len(self.rows("voice_duplex_cost")), 1)

    def test_month_spend_sums_costs(self) -> None:
        self.ledger.record_duplex_cost("s1", seconds=60, amount=1.5)
        self.ledger.record_duplex_cost("s2", seconds=30, amount=0.5)
        spend = self.ledger.duplex_month_spend()
        self.assertEqual(spend["count"], 2)
        self.assertAlmostEqual(spend["amount"], 2.0)

    def test_bad_origin_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.ledger.record_duplex_turn(
                "t2",
                device_id="mac",
                user_text="x",
                assistant_text="",
                run_id="r",
                first_audio_ms=1,
                origin="other",
            )


if __name__ == "__main__":
    unittest.main()
