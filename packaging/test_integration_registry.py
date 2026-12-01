"""Unit tests for IntegrationRegistry._scan_undeclared_imports and validate_all."""

from __future__ import annotations

import tempfile
import textwrap
import unittest
from pathlib import Path

from integration_registry import (
    Component,
    ComponentKind,
    IntegrationRegistry,
    WiringContract,
)


def _make_contract(
    reads_from: tuple[str, ...] = (),
    *,
    evaluate: bool = True,
) -> WiringContract:
    return WiringContract(
        capability_id=None,
        writes_mind_category=(),
        kg_node_types=(),
        reads_from=reads_from,
        self_evaluate=evaluate,
        ui_entry=None,
        tests=(),
        ui_entry_reason="no ui",
        pending=True,
        pending_reason="test stub",
        pending_fields=tuple(
            f
            for f in (
                "capability_id",
                "writes_mind_category",
                "kg_node_types",
                "tests",
                *(("self_evaluate",) if not evaluate else ()),
                "reads_from",
                "runtime_wiring",
            )
        ),
    )


def _register(registry: IntegrationRegistry, name: str, src: str, **kw: object) -> Component:
    """Register a component whose source file is already written at `src`."""
    return registry.register(
        name,
        ComponentKind.FEATURE,
        _make_contract(**kw),  # type: ignore[arg-type]
        source_paths=(src,),
    )


class TestScanUndeclaredImports(unittest.TestCase):
    """_scan_undeclared_imports detects packaging-internal undeclared imports."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _registry(self) -> IntegrationRegistry:
        return IntegrationRegistry(source_root=self.root)

    def _write(self, name: str, code: str) -> str:
        """Write `name`.py and return its basename (product-relative path)."""
        path = self.root / f"{name}.py"
        path.write_text(textwrap.dedent(code), encoding="utf-8")
        return f"{name}.py"

    def test_undeclared_import_reported(self) -> None:
        """alpha imports beta but does not declare it in reads_from."""
        self._write("beta", "def self_evaluate(): return {'ok': True}")
        self._write("alpha", "import beta\ndef self_evaluate(): return {'ok': True}")
        # Write stub test files so register() validation passes.
        (self.root / "test_alpha.py").write_text("")
        (self.root / "test_beta.py").write_text("")
        r = self._registry()
        r.register(
            "beta",
            ComponentKind.FEATURE,
            WiringContract(
                capability_id=None,
                writes_mind_category=(),
                kg_node_types=(),
                reads_from=(),
                self_evaluate=True,
                ui_entry=None,
                tests=("test_beta.py",),
                ui_entry_reason="no ui",
                pending=True,
                pending_reason="test stub",
                pending_fields=(
                    "capability_id",
                    "writes_mind_category",
                    "kg_node_types",
                    "reads_from",
                    "runtime_wiring",
                ),
            ),
            source_paths=("beta.py",),
        )
        r.register(
            "alpha",
            ComponentKind.FEATURE,
            WiringContract(
                capability_id=None,
                writes_mind_category=(),
                kg_node_types=(),
                reads_from=(),
                self_evaluate=True,
                ui_entry=None,
                tests=("test_alpha.py",),
                ui_entry_reason="no ui",
                pending=True,
                pending_reason="test stub",
                pending_fields=(
                    "capability_id",
                    "writes_mind_category",
                    "kg_node_types",
                    "reads_from",
                    "runtime_wiring",
                ),
            ),
            source_paths=("alpha.py",),
        )
        result = r._scan_undeclared_imports()
        self.assertIn("alpha", result)
        self.assertIn("beta", result["alpha"])

    def test_declared_import_not_reported(self) -> None:
        """alpha imports beta and correctly declares reads_from=('beta',)."""
        self._write("beta", "def self_evaluate(): return {'ok': True}")
        self._write("alpha", "import beta\ndef self_evaluate(): return {'ok': True}")
        (self.root / "test_alpha.py").write_text("")
        (self.root / "test_beta.py").write_text("")
        r = self._registry()
        r.register(
            "beta",
            ComponentKind.FEATURE,
            WiringContract(
                capability_id=None,
                writes_mind_category=(),
                kg_node_types=(),
                reads_from=(),
                self_evaluate=True,
                ui_entry=None,
                tests=("test_beta.py",),
                ui_entry_reason="no ui",
                pending=True,
                pending_reason="test stub",
                pending_fields=(
                    "capability_id",
                    "writes_mind_category",
                    "kg_node_types",
                    "runtime_wiring",
                ),
            ),
            source_paths=("beta.py",),
        )
        r.register(
            "alpha",
            ComponentKind.FEATURE,
            WiringContract(
                capability_id=None,
                writes_mind_category=(),
                kg_node_types=(),
                reads_from=("beta",),
                self_evaluate=True,
                ui_entry=None,
                tests=("test_alpha.py",),
                ui_entry_reason="no ui",
                pending=True,
                pending_reason="test stub",
                pending_fields=(
                    "capability_id",
                    "writes_mind_category",
                    "kg_node_types",
                    "runtime_wiring",
                ),
            ),
            source_paths=("alpha.py",),
        )
        result = r._scan_undeclared_imports()
        self.assertNotIn("alpha", result)

    def test_core_component_exempt_as_target(self) -> None:
        """Imports of core components (e.g. inner_loop) are never flagged."""
        self._write("inner_loop", "# core stub")
        self._write("alpha", "import inner_loop\ndef self_evaluate(): return {'ok': True}")
        (self.root / "test_alpha.py").write_text("")
        r = self._registry()
        r.register(
            "inner_loop",
            ComponentKind.FEATURE,
            WiringContract(
                capability_id=None,
                writes_mind_category=(),
                kg_node_types=(),
                reads_from=(),
                self_evaluate=False,
                ui_entry=None,
                tests=("test_alpha.py",),  # reuse; just needs to exist
                ui_entry_reason="no ui",
                pending=True,
                pending_reason="core test stub",
                pending_fields=(
                    "capability_id",
                    "writes_mind_category",
                    "kg_node_types",
                    "self_evaluate",
                    "reads_from",
                    "runtime_wiring",
                ),
            ),
            source_paths=("inner_loop.py",),
            core=True,
            core_reason="core test stub",
        )
        r.register(
            "alpha",
            ComponentKind.FEATURE,
            WiringContract(
                capability_id=None,
                writes_mind_category=(),
                kg_node_types=(),
                reads_from=(),
                self_evaluate=True,
                ui_entry=None,
                tests=("test_alpha.py",),
                ui_entry_reason="no ui",
                pending=True,
                pending_reason="test stub",
                pending_fields=(
                    "capability_id",
                    "writes_mind_category",
                    "kg_node_types",
                    "reads_from",
                    "runtime_wiring",
                ),
            ),
            source_paths=("alpha.py",),
        )
        result = r._scan_undeclared_imports()
        self.assertNotIn("alpha", result)

    def test_unregistered_module_not_reported(self) -> None:
        """Imports of modules not in the registry (stdlib, third-party) are ignored."""
        self._write("alpha", "import os\nimport json\ndef self_evaluate(): return {'ok': True}")
        (self.root / "test_alpha.py").write_text("")
        r = self._registry()
        r.register(
            "alpha",
            ComponentKind.FEATURE,
            WiringContract(
                capability_id=None,
                writes_mind_category=(),
                kg_node_types=(),
                reads_from=(),
                self_evaluate=True,
                ui_entry=None,
                tests=("test_alpha.py",),
                ui_entry_reason="no ui",
                pending=True,
                pending_reason="test stub",
                pending_fields=(
                    "capability_id",
                    "writes_mind_category",
                    "kg_node_types",
                    "reads_from",
                    "runtime_wiring",
                ),
            ),
            source_paths=("alpha.py",),
        )
        result = r._scan_undeclared_imports()
        self.assertNotIn("alpha", result)

    def test_validate_all_includes_undeclared_import_message(self) -> None:
        """validate_all surfaces the undeclared import as a reads_from issue."""
        self._write("beta", "def self_evaluate(): return {'ok': True}")
        self._write("alpha", "import beta\ndef self_evaluate(): return {'ok': True}")
        (self.root / "test_alpha.py").write_text("")
        (self.root / "test_beta.py").write_text("")
        r = self._registry()
        r.register(
            "beta",
            ComponentKind.FEATURE,
            WiringContract(
                capability_id=None,
                writes_mind_category=(),
                kg_node_types=(),
                reads_from=(),
                self_evaluate=True,
                ui_entry=None,
                tests=("test_beta.py",),
                ui_entry_reason="no ui",
                pending=True,
                pending_reason="test stub",
                pending_fields=(
                    "capability_id",
                    "writes_mind_category",
                    "kg_node_types",
                    "reads_from",
                    "runtime_wiring",
                ),
            ),
            source_paths=("beta.py",),
        )
        r.register(
            "alpha",
            ComponentKind.FEATURE,
            WiringContract(
                capability_id=None,
                writes_mind_category=(),
                kg_node_types=(),
                reads_from=(),
                self_evaluate=True,
                ui_entry=None,
                tests=("test_alpha.py",),
                ui_entry_reason="no ui",
                pending=True,
                pending_reason="test stub",
                pending_fields=(
                    "capability_id",
                    "writes_mind_category",
                    "kg_node_types",
                    "reads_from",
                    "runtime_wiring",
                ),
            ),
            source_paths=("alpha.py",),
        )
        validation = r.validate_all()
        alpha_issues = " ".join(validation["alpha"])
        self.assertIn("undeclared import of beta", alpha_issues)

    def test_from_import_detected(self) -> None:
        """'from beta import something' is also caught."""
        self._write("beta", "def self_evaluate(): return {'ok': True}")
        self._write("alpha", "from beta import something\ndef self_evaluate(): return {'ok': True}")
        (self.root / "test_alpha.py").write_text("")
        (self.root / "test_beta.py").write_text("")
        r = self._registry()
        r.register(
            "beta",
            ComponentKind.FEATURE,
            WiringContract(
                capability_id=None,
                writes_mind_category=(),
                kg_node_types=(),
                reads_from=(),
                self_evaluate=True,
                ui_entry=None,
                tests=("test_beta.py",),
                ui_entry_reason="no ui",
                pending=True,
                pending_reason="test stub",
                pending_fields=(
                    "capability_id",
                    "writes_mind_category",
                    "kg_node_types",
                    "reads_from",
                    "runtime_wiring",
                ),
            ),
            source_paths=("beta.py",),
        )
        r.register(
            "alpha",
            ComponentKind.FEATURE,
            WiringContract(
                capability_id=None,
                writes_mind_category=(),
                kg_node_types=(),
                reads_from=(),
                self_evaluate=True,
                ui_entry=None,
                tests=("test_alpha.py",),
                ui_entry_reason="no ui",
                pending=True,
                pending_reason="test stub",
                pending_fields=(
                    "capability_id",
                    "writes_mind_category",
                    "kg_node_types",
                    "reads_from",
                    "runtime_wiring",
                ),
            ),
            source_paths=("alpha.py",),
        )
        result = r._scan_undeclared_imports()
        self.assertIn("alpha", result)
        self.assertIn("beta", result["alpha"])


if __name__ == "__main__":
    unittest.main()
