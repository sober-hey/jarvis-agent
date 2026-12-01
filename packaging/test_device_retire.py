"""One physical device per kind: a later login retires earlier live tokens."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import watch_gateway as wg  # noqa: E402


class _Device:
    def __init__(self, device_id: str, kind: str, revoked: bool = False) -> None:
        self.device_id = device_id
        self.kind = kind
        self.revoked_at = 1 if revoked else None


class _Devices:
    def __init__(self, rows: list[_Device]) -> None:
        self.rows = rows
        self.revoked: list[str] = []

    def list_devices(self) -> list[_Device]:
        return self.rows

    def revoke(self, device_id: str) -> bool:
        self.revoked.append(device_id)
        for row in self.rows:
            if row.device_id == device_id:
                row.revoked_at = 1
        return True


class _Gateway:
    def __init__(self, rows: list[_Device]) -> None:
        self.devices = _Devices(rows)


class _Handler:
    _retire_previous = wg.Handler._retire_previous

    def __init__(self, rows: list[_Device]) -> None:
        self.gateway = _Gateway(rows)


class RetirePreviousTests(unittest.TestCase):
    def test_login_retires_other_live_devices_of_same_kind(self) -> None:
        rows = [_Device("phone-a", "phone"), _Device("phone-b", "phone"), _Device("watch-a", "watch")]
        handler = _Handler(rows)
        retired = handler._retire_previous("phone", keep="phone-b")
        self.assertEqual(retired, 1)
        self.assertEqual(handler.gateway.devices.revoked, ["phone-a"])

    def test_keeps_the_new_device_and_other_kinds(self) -> None:
        rows = [_Device("phone-b", "phone"), _Device("watch-a", "watch")]
        handler = _Handler(rows)
        self.assertEqual(handler._retire_previous("phone", keep="phone-b"), 0)
        self.assertEqual(handler.gateway.devices.revoked, [])

    def test_skips_already_revoked_devices(self) -> None:
        rows = [_Device("phone-a", "phone", revoked=True), _Device("phone-b", "phone")]
        handler = _Handler(rows)
        self.assertEqual(handler._retire_previous("phone", keep="phone-b"), 0)
        self.assertEqual(handler.gateway.devices.revoked, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
