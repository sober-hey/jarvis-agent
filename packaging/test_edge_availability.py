"""Offline tests for conservative macOS edge availability markers."""
from __future__ import annotations

from edge_availability import status


def test_macos_marks_mihomo_and_headless_browser_unavailable():
    result = status(system="Darwin")
    assert result["mihomo"]["available"] is False
    assert result["mihomo"]["status"] == "unavailable"
    assert result["headless_browser"]["available"] is False
    assert result["headless_browser"]["status"] == "unavailable"


def test_linux_is_not_claimed_available_without_runtime_probe():
    result = status(system="Linux")
    assert result["mihomo"]["available"] is False
    assert result["mihomo"]["status"] == "not_verified"
    assert result["headless_browser"]["available"] is False
    assert result["headless_browser"]["status"] == "not_verified"
