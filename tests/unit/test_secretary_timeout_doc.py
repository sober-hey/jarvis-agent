"""D8: the documented secretary timeout must match ``secretary.TIMEOUT_SECONDS``."""

from __future__ import annotations

from pathlib import Path

import secretary


def test_timeout_is_fifteen_seconds():
    assert secretary.TIMEOUT_SECONDS == 15.0


def test_constant_carries_the_documented_value():
    source = Path(secretary.__file__).read_text(encoding="utf-8")
    line = next(ln for ln in source.splitlines() if ln.startswith("TIMEOUT_SECONDS = "))
    assert line == "TIMEOUT_SECONDS = 15.0"
    previous = source.split("TIMEOUT_SECONDS = 15.0")[0].rstrip().splitlines()[-1]
    assert "15.0" in previous and "D8" in previous
