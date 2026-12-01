"""Offline behavior of the private device ledger (no network, no processes)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import device_registry


def private_root(test: unittest.TestCase, name: str = "wave-devices-") -> Path:
    """A resolved temp directory (no symlinks) usable as a data root."""
    root = Path(tempfile.mkdtemp(prefix=name)).resolve()
    test.addCleanup(lambda: _remove_tree(root))
    return root


def _remove_tree(root: Path) -> None:
    for current, directories, files in os.walk(root, topdown=False):
        for name in files:
            os.chmod(os.path.join(current, name), 0o600)
            os.unlink(os.path.join(current, name))
        for name in directories:
            os.chmod(os.path.join(current, name), 0o700)
            os.rmdir(os.path.join(current, name))
    try:
        os.rmdir(root)
    except OSError:
        pass


class SelfEvaluationTests(unittest.TestCase):
    def test_evaluation_touches_no_state(self):
        with (
            patch.object(Path, "open", side_effect=AssertionError("unexpected file IO")),
            patch.object(Path, "mkdir", side_effect=AssertionError("unexpected mkdir")),
            patch("subprocess.Popen", side_effect=AssertionError("unexpected process")),
        ):
            report = device_registry.self_evaluate()
        self.assertEqual(report["module"], "device_registry")

    def test_evaluation_shape(self):
        report = device_registry.self_evaluate()
        self.assertEqual(report["module"], "device_registry")
        self.assertTrue(report["domain"].strip())
        self.assertTrue(report["known_limitations"])
        text = " ".join(report["known_limitations"]).lower()
        self.assertIn("not liveness", text)
        self.assertIn("reachable", text)
        self.assertIsNotNone(datetime.fromisoformat(report["last_evaluated_at"]).utcoffset())
        json.dumps(report)


class RegistryBasicsTests(unittest.TestCase):
    def setUp(self):
        self.root = private_root(self)
        self.data = self.root / "data"
        self.registry = device_registry.DeviceRegistry(self.data)

    def test_missing_file_lists_nothing_and_creates_nothing_on_read(self):
        self.assertEqual(self.registry.list(), [])
        self.assertFalse((self.data / "devices.json").exists())

    def test_add_get_list_show_roundtrip(self):
        added = self.registry.add("mac", "Sir 的 Mac", "macos", mcp_server="cc")
        self.assertEqual(added["status"], "configured")
        self.assertEqual(self.registry.get("mac")["mcp_server"], "cc")
        self.assertEqual(self.registry.show("mac")["name"], "Sir 的 Mac")
        self.assertEqual([item["id"] for item in self.registry.list()], ["mac"])
        self.assertEqual(stat.S_IMODE((self.data / "devices.json").stat().st_mode), 0o600)

    def test_duplicate_and_unknown_and_removal(self):
        self.registry.add("mac", "Mac", "macos")
        with self.assertRaises(device_registry.DeviceRegistryError) as caught:
            self.registry.add("mac", "Mac again", "macos")
        self.assertEqual(caught.exception.code, "device_exists")
        self.assertTrue(self.registry.remove("mac")["removed"])
        self.assertFalse(self.registry.remove("mac")["removed"])
        with self.assertRaises(device_registry.DeviceRegistryError) as caught:
            self.registry.show("mac")
        self.assertEqual(caught.exception.code, "unknown_device")

    def test_no_mcp_server_can_only_be_unknown(self):
        with self.assertRaises(device_registry.DeviceRegistryError) as caught:
            self.registry.add("mac", "Mac", "macos", status="configured")
        self.assertEqual(caught.exception.code, "device_status_unverifiable")
        device = self.registry.add("mac", "Mac", "macos")
        self.assertEqual(device["status"], "unknown")
        with self.assertRaises(device_registry.DeviceRegistryError):
            self.registry.mark_status("mac", "configured")

    def test_invalid_ids_and_platforms_are_rejected_without_writing(self):
        for bad in ("", "../x", "a/b", "x" * 65, "mac\n"):
            with self.assertRaises(device_registry.DeviceRegistryError):
                self.registry.add(bad, "Mac", "macos")
        with self.assertRaises(device_registry.DeviceRegistryError):
            self.registry.add("mac", "Mac", "windows")
        self.assertFalse((self.data / "devices.json").exists())

    def test_mark_installed_is_unverified_unless_caller_verified_it(self):
        self.registry.add("mac", "Mac", "macos")
        entry = self.registry.mark_installed("mac", "lama", version="1.0", path="~/x")
        self.assertIsNone(entry["verified_at"])
        verified = self.registry.mark_installed("mac", "lama", verified=True)
        self.assertIsNotNone(verified["verified_at"])
        self.assertEqual(len(self.registry.show("mac")["installed"]), 1)
        cleared = self.registry.mark_unverified("mac", "lama")
        self.assertIsNone(cleared["verified_at"])
        self.assertIsNone(self.registry.show("mac")["installed"][0]["verified_at"])
        with self.assertRaises(device_registry.DeviceRegistryError) as caught:
            self.registry.mark_unverified("mac", "real-esrgan")
        self.assertEqual(caught.exception.code, "capability_not_installed")

    def test_select_device_prefers_configured_then_verified(self):
        self.registry.add("linux-box", "Linux", "linux", mcp_server="box")
        self.registry.add("mac", "Mac", "macos", mcp_server="cc")
        self.registry.mark_installed("mac", "real-esrgan")
        self.registry.mark_installed("linux-box", "real-esrgan", verified=True)
        chosen = self.registry.select_device("real-esrgan")
        # configured + verified wins even though ids sort the other way
        self.assertEqual(chosen["device"]["id"], "linux-box")
        self.assertEqual(chosen["reason"], "installed_and_configured")
        self.assertEqual(self.registry.select_device("lama")["reason"], "not_installed_anywhere")
        mac_only = self.registry.select_device("real-esrgan", platforms=["macos"])
        self.assertEqual(mac_only["device"]["id"], "mac")
        self.assertEqual(mac_only["reason"], "installed_and_configured")

    def test_unreachable_devices_are_never_selected(self):
        self.registry.add("mac", "Mac", "macos", mcp_server="cc")
        self.registry.mark_installed("mac", "lama")
        self.registry.mark_status("mac", "unreachable")
        self.assertIsNone(self.registry.select_device("lama")["device"])

    def test_returned_records_are_copies(self):
        self.registry.add("mac", "Mac", "macos")
        first = self.registry.show("mac")
        first["installed"].append({"catalog_id": "x"})
        self.assertEqual(self.registry.show("mac")["installed"], [])


class FileSafetyTests(unittest.TestCase):
    def setUp(self):
        self.root = private_root(self, "wave-devices-safety-")
        self.data = self.root / "data"
        self.registry = device_registry.DeviceRegistry(self.data)
        self.registry.add("mac", "Mac", "macos")

    def test_world_readable_file_is_refused(self):
        path = self.data / "devices.json"
        os.chmod(path, 0o644)
        with self.assertRaises(device_registry.DeviceRegistryError) as caught:
            self.registry.list()
        self.assertEqual(caught.exception.code, "devices_not_private")

    def test_symlinked_file_is_refused_and_target_untouched(self):
        path = self.data / "devices.json"
        target = self.root / "elsewhere.json"
        target.write_text("{}")
        os.chmod(target, 0o600)
        os.unlink(path)
        path.symlink_to(target)
        with self.assertRaises(device_registry.DeviceRegistryError) as caught:
            self.registry.list()
        self.assertEqual(caught.exception.code, "devices_unreadable")
        with self.assertRaises(device_registry.DeviceRegistryError):
            self.registry.add("other", "Other", "linux")
        self.assertEqual(target.read_text(), "{}", "symlink target must never be written")

    def test_symlinked_lock_is_refused(self):
        lock = self.data / ".devices.lock"
        target = self.root / "lock-target"
        target.write_text("")
        os.chmod(target, 0o600)
        lock.unlink()
        lock.symlink_to(target)
        with self.assertRaises(device_registry.DeviceRegistryError) as caught:
            self.registry.list()
        self.assertIn(caught.exception.code, {"devices_unlockable", "devices_lock_not_private"})

    def test_corrupt_file_is_a_clean_error_and_is_not_overwritten(self):
        path = self.data / "devices.json"
        body = "{not json"
        path.write_text(body)
        os.chmod(path, 0o600)
        with self.assertRaises(device_registry.DeviceRegistryError) as caught:
            self.registry.list()
        self.assertEqual(caught.exception.code, "devices_corrupt")
        with self.assertRaises(device_registry.DeviceRegistryError):
            self.registry.add("other", "Other", "linux")
        self.assertEqual(path.read_text(), body)

    def test_unexpected_document_shapes_are_corrupt_not_crashes(self):
        path = self.data / "devices.json"
        for body in (
            "[]",
            '{"version": 2, "devices": {}}',
            '{"version": 1, "devices": []}',
            '{"version": 1, "devices": {"mac": {"id": "mac"}}}',
            '{"version": 1, "devices": {"mac": {}, "extra": "x"}}',
        ):
            path.write_text(body)
            os.chmod(path, 0o600)
            with self.assertRaises(device_registry.DeviceRegistryError) as caught:
                self.registry.list()
            self.assertEqual(caught.exception.code, "devices_corrupt", body)

    def test_file_size_limit(self):
        path = self.data / "devices.json"
        os.chmod(path, 0o600)
        with path.open("wb") as stream:
            stream.write(b"x" * (device_registry.MAX_FILE_BYTES + 1))
        with self.assertRaises(device_registry.DeviceRegistryError) as caught:
            self.registry.list()
        self.assertEqual(caught.exception.code, "devices_too_large")

    def test_per_record_limits_are_enforced(self):
        with self.assertRaises(device_registry.DeviceRegistryError) as caught:
            self.registry.add("mac2", "Mac", "macos", notes="n" * (device_registry.MAX_NOTES + 1))
        self.assertEqual(caught.exception.code, "invalid_notes")
        for index in range(device_registry.MAX_INSTALLED):
            self.registry.mark_installed("mac", f"cap.{index}")
        with self.assertRaises(device_registry.DeviceRegistryError) as caught:
            self.registry.mark_installed("mac", "one-too-many")
        self.assertEqual(caught.exception.code, "too_many_installed")

    def test_data_root_must_be_private(self):
        loose = self.root / "loose"
        loose.mkdir(mode=0o755)
        os.chmod(loose, 0o755)
        registry = device_registry.DeviceRegistry(loose)
        with self.assertRaises(device_registry.DeviceRegistryError) as caught:
            registry.list()
        self.assertEqual(caught.exception.code, "data_root_not_private")


class ConcurrencyTests(unittest.TestCase):
    """Two writers must not lose each other's records."""

    _SCRIPT = """
import json, sys
from pathlib import Path
import device_registry

data = Path(sys.argv[1])
tag = sys.argv[2]
registry = device_registry.DeviceRegistry(data)
for index in range(5):
    registry.add(f"{tag}{index}", f"device {tag}{index}", "linux", mcp_server="srv")
print("done")
"""

    def test_two_processes_do_not_lose_updates(self):
        root = private_root(self, "wave-devices-concurrency-")
        data = root / "data"
        script = root / "writer.py"
        script.write_text(self._SCRIPT)
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(Path(device_registry.__file__).parent)
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        processes = [
            subprocess.Popen(
                [sys.executable, "-B", str(script), str(data), tag],
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            for tag in ("a", "b")
        ]
        for process in processes:
            out, err = process.communicate(timeout=60)
            self.assertEqual(process.returncode, 0, (out, err))
        devices = device_registry.DeviceRegistry(data).list()
        self.assertEqual(len(devices), 10, [item["id"] for item in devices])

    def test_threads_share_one_lock_without_corrupting_the_file(self):
        root = private_root(self, "wave-devices-threads-")
        data = root / "data"
        registry = device_registry.DeviceRegistry(data)
        errors: list[BaseException] = []

        def worker(tag: str) -> None:
            try:
                writer = device_registry.DeviceRegistry(data)
                for index in range(5):
                    writer.add(f"{tag}{index}", f"t {tag}{index}", "linux")
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(tag,)) for tag in ("a", "b", "c")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(errors, [])
        self.assertEqual(len(registry.list()), 15)
        json.loads((data / "devices.json").read_text())


class TimestampTests(unittest.TestCase):
    def test_naive_timestamps_are_refused(self):
        root = private_root(self, "wave-devices-time-")
        registry = device_registry.DeviceRegistry(root / "data")
        registry.add("mac", "Mac", "macos", mcp_server="cc")
        with self.assertRaises(device_registry.DeviceRegistryError):
            registry.mark_installed(
                "mac", "lama", verified=True, now=datetime(2026, 1, 1, 12, 0, 0)
            )
        stamped = registry.mark_installed(
            "mac",
            "lama",
            verified=True,
            now=datetime.now(UTC) + timedelta(seconds=1),
        )
        self.assertIsNotNone(stamped["verified_at"])


if __name__ == "__main__":
    unittest.main()
