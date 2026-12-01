"""Offline behavior of the capability catalog (no network, no installs)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import capability_catalog


def private_root(test: unittest.TestCase, name: str = "wave-catalog-") -> Path:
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


def write_override(root: Path, payload: dict[str, object], mode: int = 0o600) -> Path:
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = root / "capability_catalog.json"
    path.write_text(json.dumps(payload, ensure_ascii=False))
    os.chmod(path, mode)
    return path


class SelfEvaluationTests(unittest.TestCase):
    def test_evaluation_touches_no_state(self):
        with (
            patch.object(Path, "open", side_effect=AssertionError("unexpected file IO")),
            patch.object(Path, "mkdir", side_effect=AssertionError("unexpected mkdir")),
            patch("subprocess.Popen", side_effect=AssertionError("unexpected process")),
        ):
            report = capability_catalog.self_evaluate()
        self.assertEqual(report["module"], "capability_catalog")

    def test_evaluation_admits_unverified_steps_and_licenses(self):
        report = capability_catalog.self_evaluate()
        text = " ".join(report["known_limitations"]).lower()
        self.assertIn("not been executed", text)
        self.assertIn("license", text)
        self.assertIsNotNone(datetime.fromisoformat(report["last_evaluated_at"]).utcoffset())
        json.dumps(report)


class BuiltinCatalogTests(unittest.TestCase):
    def setUp(self):
        self.catalog = capability_catalog.CapabilityCatalog()

    def test_builtin_entries_have_a_complete_schema(self):
        entries = self.catalog.list()
        self.assertEqual(
            [entry["id"] for entry in entries],
            ["lama", "locate-anything", "open-design", "real-esrgan"],
        )
        for entry in entries:
            self.assertEqual(set(entry), set(capability_catalog._ENTRY_FIELDS))
            self.assertTrue(entry["provides"].strip())
            self.assertTrue(entry["why_heavy"].strip())
            self.assertTrue(entry["platforms"])
            self.assertIn(entry["license"]["control"], {"✅", "⚠️"})
            self.assertIn(entry["authorization"], {"L2.5", "L3"})
            self.assertGreaterEqual(len(entry["install"]["steps"]), 3)
            self.assertTrue(entry["verify"]["commands"])
            self.assertTrue(entry["verify"]["expect"].strip())
            self.assertIsInstance(entry["costs_money"], bool)
            self.assertTrue(entry["size_hint"].strip())
            # Every step is an instruction with an official-source hint or a
            # concrete location; none may be empty.
            self.assertTrue(all(step.strip() for step in entry["install"]["steps"]))
            for url in entry["install"]["source_urls"]:
                self.assertTrue(url.startswith("https://"), url)

    def test_constrained_license_is_never_l2_5(self):
        for entry in self.catalog.list():
            if entry["license"]["control"] == "⚠️":
                self.assertEqual(entry["authorization"], "L3", entry["id"])
            if entry["source_status"] != "verified":
                self.assertEqual(entry["authorization"], "L3", entry["id"])

    def test_expected_authorization_levels(self):
        self.assertEqual(self.catalog.classify("real-esrgan"), "L2.5")
        self.assertEqual(self.catalog.classify("lama"), "L2.5")
        self.assertEqual(self.catalog.classify("locate-anything"), "L3")
        self.assertEqual(self.catalog.classify("open-design"), "L3")

    def test_unknown_ids_classify_as_unknown(self):
        for value in ("nope", "", "../x", "a/b", "x" * 80, "A"):
            self.assertEqual(self.catalog.classify(value), "unknown", value)
        with self.assertRaises(capability_catalog.CatalogError) as caught:
            self.catalog.get("nope")
        self.assertEqual(caught.exception.code, "unknown_capability")

    def test_search_matches_provides_and_name(self):
        self.assertIn("lama", [entry["id"] for entry in self.catalog.search("擦")])
        self.assertIn("real-esrgan", [entry["id"] for entry in self.catalog.search("ESRGAN")])
        self.assertEqual(self.catalog.search("no-such-capability-xyz"), [])
        with self.assertRaises(capability_catalog.CatalogError):
            self.catalog.search("   ")

    def test_install_plan_is_structured_and_executes_nothing(self):
        with (
            patch("subprocess.Popen", side_effect=AssertionError("process")),
            patch("subprocess.run", side_effect=AssertionError("process")),
            patch("os.system", side_effect=AssertionError("process")),
            patch("urllib.request.urlopen", side_effect=AssertionError("network")),
        ):
            plan = self.catalog.install_plan("lama", "mac")
        self.assertEqual(plan["catalog_id"], "lama")
        self.assertEqual(plan["device_id"], "mac")
        self.assertFalse(plan["requires_owner_approval"])
        self.assertEqual(plan["approval_reasons"], [])
        self.assertIn("lama", plan["instruction"])
        self.assertIn(plan["target_dir"], plan["instruction"])
        self.assertIn(plan["verify"]["commands"][0], plan["instruction"])
        self.assertIsInstance(plan["steps"], list)

    def test_l3_plan_requires_approval_with_reasons(self):
        plan = self.catalog.install_plan("locate-anything", "mac")
        self.assertTrue(plan["requires_owner_approval"])
        self.assertIn("authorization:L3", plan["approval_reasons"])
        self.assertIn("license_constrained", plan["approval_reasons"])
        self.assertEqual(plan["license"]["control"], "⚠️")
        self.assertEqual(plan["size_hint"], "约 4-6 GB 内存 + 数 GB 权重")
        self.assertFalse(plan["costs_money"])

    def test_plan_rejects_a_bad_device_id(self):
        with self.assertRaises(capability_catalog.CatalogError):
            self.catalog.install_plan("lama", "")

    def test_list_and_get_return_copies(self):
        entry = self.catalog.get("lama")
        entry["install"]["steps"].append("mutated")
        self.assertNotIn("mutated", self.catalog.get("lama")["install"]["steps"])


class OverrideFileTests(unittest.TestCase):
    def setUp(self):
        self.root = private_root(self)
        self.data = self.root / "data"

    def _payload(self, entries: dict[str, object], **extra: object) -> dict[str, object]:
        payload: dict[str, object] = {
            "version": 1,
            "source": "test fixture",
            "reviewed_on": "2026-10-24",
            "entries": entries,
        }
        payload.update(extra)
        return payload

    def test_override_may_describe_an_entry_with_source_and_date(self):
        write_override(
            self.data,
            self._payload(
                {
                    "lama": {
                        "notes": "已核对上游仓库与 big-lama 权重来源（2026-10-24）。",
                        "install": {
                            "source_urls": ["https://github.com/advimman/lama"],
                            "target_dir": "~/.jarvis-devices/capabilities/lama",
                            "requirements": ["python3.10+", "pip"],
                            "disk": "约 1 GB",
                            "memory": "约 2 GB",
                            "steps": ["checkout", "install deps", "download weights"],
                        },
                    }
                }
            ),
        )
        catalog = capability_catalog.CapabilityCatalog(self.data)
        entry = catalog.get("lama")
        self.assertEqual(entry["install"]["steps"], ["checkout", "install deps", "download weights"])
        self.assertEqual(entry["authorization"], "L2.5")
        self.assertEqual(catalog.overrides[0]["source"], "test fixture")

    def test_override_cannot_relax_l3_to_l2_5(self):
        write_override(
            self.data,
            self._payload({"locate-anything": {"authorization": "L2.5"}}),
        )
        with self.assertRaises(capability_catalog.CatalogError) as caught:
            capability_catalog.CapabilityCatalog(self.data)
        self.assertEqual(caught.exception.code, "override_relaxes_authorization")

    def test_override_cannot_relax_a_license_control_into_l2_5(self):
        write_override(
            self.data,
            self._payload(
                {
                    "locate-anything": {
                        "license": {
                            "name": "英伟达 LocateAnything",
                            "control": "✅",
                            "notes": "relabelled as fully controllable",
                        }
                    }
                }
            ),
        )
        with self.assertRaises(capability_catalog.CatalogError) as caught:
            capability_catalog.CapabilityCatalog(self.data)
        self.assertEqual(caught.exception.code, "override_relaxes_control")

    def test_override_cannot_add_an_out_of_list_capability_as_l2_5(self):
        write_override(
            self.data,
            self._payload(
                {
                    "brand-new": {
                        "name": "New thing",
                        "provides": "does something new",
                        "why_heavy": "big",
                        "platforms": ["macos"],
                        "license": {"name": "MIT", "control": "✅", "notes": ""},
                        "install": {
                            "source_urls": ["https://example.com/new"],
                            "target_dir": "~/x",
                            "requirements": ["python"],
                            "disk": "1 GB",
                            "memory": "1 GB",
                            "steps": ["download", "install"],
                        },
                        "verify": {"commands": ["true"], "expect": "ok"},
                        "authorization": "L2.5",
                        "costs_money": False,
                        "size_hint": "1 GB",
                        "source_status": "verified",
                        "notes": "",
                    }
                }
            ),
        )
        with self.assertRaises(capability_catalog.CatalogError) as caught:
            capability_catalog.CapabilityCatalog(self.data)
        self.assertEqual(caught.exception.code, "override_relaxes_authorization")

    def test_out_of_list_capability_can_only_enter_as_l3(self):
        write_override(
            self.data,
            self._payload(
                {
                    "brand-new": {
                        "name": "New thing",
                        "provides": "does something new",
                        "why_heavy": "big",
                        "platforms": ["macos"],
                        "license": {"name": "MIT", "control": "✅", "notes": ""},
                        "install": {
                            "source_urls": ["https://example.com/new"],
                            "target_dir": "~/x",
                            "requirements": ["python"],
                            "disk": "1 GB",
                            "memory": "1 GB",
                            "steps": ["download", "install"],
                        },
                        "verify": {"commands": ["true"], "expect": "ok"},
                        "authorization": "L3",
                        "costs_money": False,
                        "size_hint": "1 GB",
                        "source_status": "verified",
                        "notes": "",
                    }
                }
            ),
        )
        catalog = capability_catalog.CapabilityCatalog(self.data)
        self.assertEqual(catalog.classify("brand-new"), "L3")
        self.assertTrue(catalog.install_plan("brand-new", "mac")["requires_owner_approval"])

    def test_override_requires_source_and_date(self):
        write_override(self.data, {"version": 1, "entries": {}})
        with self.assertRaises(capability_catalog.CatalogError) as caught:
            capability_catalog.CapabilityCatalog(self.data)
        self.assertEqual(caught.exception.code, "catalog_override_needs_source")
        write_override(
            self.data,
            {"version": 1, "source": "x", "reviewed_on": "not-a-date", "entries": {}},
        )
        with self.assertRaises(capability_catalog.CatalogError) as caught:
            capability_catalog.CapabilityCatalog(self.data)
        self.assertEqual(caught.exception.code, "catalog_override_needs_date")

    def test_override_file_must_be_private(self):
        write_override(self.data, self._payload({}), mode=0o644)
        with self.assertRaises(capability_catalog.CatalogError) as caught:
            capability_catalog.CapabilityCatalog(self.data)
        self.assertEqual(caught.exception.code, "catalog_not_private")

    def test_symlinked_override_is_refused(self):
        self.data.mkdir(parents=True, mode=0o700)
        target = self.root / "target.json"
        target.write_text(json.dumps(self._payload({})))
        os.chmod(target, 0o600)
        (self.data / "capability_catalog.json").symlink_to(target)
        with self.assertRaises(capability_catalog.CatalogError) as caught:
            capability_catalog.CapabilityCatalog(self.data)
        self.assertEqual(caught.exception.code, "catalog_unreadable")

    def test_corrupt_and_oversized_override_files(self):
        self.data.mkdir(parents=True, mode=0o700)
        path = self.data / "capability_catalog.json"
        path.write_text("{nope")
        os.chmod(path, 0o600)
        with self.assertRaises(capability_catalog.CatalogError) as caught:
            capability_catalog.CapabilityCatalog(self.data)
        self.assertEqual(caught.exception.code, "catalog_corrupt")
        with path.open("wb") as stream:
            stream.write(b"x" * (capability_catalog.MAX_FILE_BYTES + 1))
        with self.assertRaises(capability_catalog.CatalogError) as caught:
            capability_catalog.CapabilityCatalog(self.data)
        self.assertEqual(caught.exception.code, "catalog_too_large")

    def test_a_missing_override_file_keeps_the_builtin_catalog(self):
        catalog = capability_catalog.CapabilityCatalog(self.data)
        self.assertEqual(len(catalog.list()), 4)
        self.assertEqual(catalog.overrides, [])
        self.assertFalse((self.data / "capability_catalog.json").exists())


class CliTests(unittest.TestCase):
    def test_cli_lists_and_plans_without_side_effects(self):
        root = private_root(self, "wave-catalog-cli-")
        data = root / "data"
        listing = capability_catalog.main(["--data-dir", str(data), "list"])
        self.assertEqual(listing, 0)
        self.assertFalse((data / "capability_catalog.json").exists())


if __name__ == "__main__":
    unittest.main()
