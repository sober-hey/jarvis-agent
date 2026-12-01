"""Explicit product wiring ledger; importing never starts product components.

A declaration is not proof of runtime delivery. Pending legacy debt is visible,
not silently upgraded to connected. New modules must be explicitly registered;
this module NEVER scans the directory to auto-register future files.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from enum import Enum
from pathlib import Path


class ComponentKind(str, Enum):  # noqa: UP042 - keep str+Enum: str(member) stays 'Class.MEMBER', StrEnum would alter it
    FEATURE = "feature"
    SKILL = "skill"
    MEMORY = "memory"
    KNOWLEDGE = "knowledge"
    SENSE = "sense"
    TOOL = "tool"
    MODEL = "model"
    EXTERNAL = "external"
    GOAL = "goal"
    PERSONA = "persona"
    EVOLUTION = "evolution"
    NOTIFY = "notify"
    UI = "ui"
    OBSERVABILITY = "observability"


@dataclass(frozen=True)
class WiringContract:
    # None/empty collections are explicit missing wiring, never an invented ID.
    capability_id: str | None
    writes_mind_category: tuple[str, ...]
    kg_node_types: tuple[str, ...]
    reads_from: tuple[str, ...]
    self_evaluate: bool
    ui_entry: str | None
    tests: tuple[str, ...]
    ui_entry_reason: str = ""
    pending: bool = False
    pending_reason: str = ""
    pending_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class Component:
    component_id: str
    kind: ComponentKind
    wiring: WiringContract
    source_paths: tuple[str, ...]
    core: bool = False
    core_reason: str = ""

    @property
    def pending(self) -> bool:
        return self.wiring.pending

    @property
    def pending_reason(self) -> str:
        return self.wiring.pending_reason


# 语音子系统（voice/ 目录）的模块，路径与 packaging/ 下的组件不同。
VOICE_MODULES = frozenset(
    {
        "voice_credentials",
        "voice_dashscope",
        "voice_gateway",
        "voice_ledger",
        "voice_live",
        "piper_worker",
        "voice_piper",
        "voice_port",
        "sensevoice_worker",
        "voice_sensevoice",
        "voice_speaker",
        "voice_stream_tts",
        "voice_volcengine",
        "voice_xiaoai",
        "voice",
    }
)


class IntegrationRegistry:
    def __init__(
        self, source_root: Path | None = None, *, nonresident_orphans: dict[str, str] | None = None
    ):
        self.source_root = Path(source_root or Path(__file__).parent)
        # 语音子系统隔离在仓库根 voice/，路径形如 "voice/x.py"；
        # 统一按仓库根解析，避免只认 packaging/ 下的裸名。
        self.repo_root = self.source_root.parent
        self._components: dict[str, Component] = {}
        reviews = dict(nonresident_orphans or {})
        if reviews and (
            self.source_root.resolve() != Path(__file__).parent.resolve()
            or any(
                identity not in NONRESIDENT_ORPHAN_WHITELIST
                or reason != NONRESIDENT_ORPHAN_WHITELIST[identity]
                for identity, reason in reviews.items()
            )
        ):
            raise ValueError("nonresident orphans require exact reviewed product-root reasons")
        self._nonresident_orphans = reviews

    def register(
        self,
        component_id: str,
        kind: ComponentKind,
        wiring: WiringContract,
        *,
        source_paths: tuple[str, ...],
        core: bool = False,
        core_reason: str = "",
    ) -> Component:
        if not isinstance(component_id, str) or not component_id.strip():
            raise ValueError("component_id is required")
        if component_id in self._components:
            raise ValueError(f"duplicate component: {component_id}")
        if not isinstance(kind, ComponentKind) or not isinstance(wiring, WiringContract):
            raise TypeError("ComponentKind and WiringContract are required")
        for name in (
            "writes_mind_category",
            "kg_node_types",
            "reads_from",
            "tests",
            "pending_fields",
        ):
            values = getattr(wiring, name)
            if not isinstance(values, tuple) or any(
                not isinstance(v, str) or not v.strip() for v in values
            ):
                raise ValueError(f"{name} must be a tuple of nonempty strings")
            if len(values) != len(set(values)):
                raise ValueError(f"{name} contains duplicates")
        if type(wiring.self_evaluate) is not bool or type(wiring.pending) is not bool:
            raise ValueError("self_evaluate and pending must be explicit booleans")
        if wiring.capability_id is not None and (
            not isinstance(wiring.capability_id, str) or not wiring.capability_id.strip()
        ):
            raise ValueError("capability_id must be nonempty or explicitly pending")
        if wiring.ui_entry is not None and (
            not isinstance(wiring.ui_entry, str) or not wiring.ui_entry.strip()
        ):
            raise ValueError("ui_entry must be nonempty or None with a reason")
        if wiring.ui_entry is None and not wiring.ui_entry_reason.strip():
            raise ValueError("ui_entry_reason is required when there is no UI entry")
        if not source_paths or not isinstance(source_paths, tuple):
            raise ValueError("source_paths is required")
        if any(
            not isinstance(p, str) or not p or Path(p).is_absolute() or ".." in Path(p).parts
            for p in source_paths
        ):
            raise ValueError("source_paths must be product-relative paths")
        if len(source_paths) != 1:
            raise ValueError(
                "one explicit owning source per component; split resources into components"
            )
        for test in wiring.tests:
            path = Path(test)
            if (
                path.is_absolute()
                or ".." in path.parts
                or path.suffix != ".py"
                or not path.name.startswith("test_")
                or not (self.source_root / path)
                .resolve()
                .is_relative_to(self.source_root.resolve())
            ):
                raise ValueError("tests must be product-relative test_*.py files")
        if type(core) is not bool or (core and not core_reason.strip()):
            raise ValueError("core exemption requires a reason")
        missing = []
        if wiring.capability_id is None:
            missing.append("capability_id")
        if not wiring.writes_mind_category:
            missing.append("writes_mind_category")
        if not wiring.kg_node_types:
            missing.append("kg_node_types")
        if not wiring.tests:
            missing.append("tests")
        if not wiring.self_evaluate and not core:
            missing.append("self_evaluate")
        if wiring.pending:
            if not isinstance(wiring.pending_reason, str) or not wiring.pending_reason.strip():
                raise ValueError("pending_reason is required")
            if not wiring.pending_fields or not set(missing).issubset(wiring.pending_fields):
                raise ValueError(f"pending_fields must explain missing wiring: {missing}")
        elif missing or wiring.pending_reason or wiring.pending_fields:
            raise ValueError(f"incomplete non-pending contract: {missing}")
        if wiring.pending and not isinstance(wiring.ui_entry_reason, str):
            raise ValueError("ui_entry_reason must be a string")
        if wiring.capability_id is not None:
            descriptions = capability_descriptions(self.source_root)
            if not descriptions.get(wiring.capability_id, "").startswith("我"):
                raise ValueError("capability_id must have a first-person trusted descriptor")
        if not isinstance(wiring.ui_entry_reason, str) or not isinstance(
            wiring.pending_reason, str
        ):
            raise ValueError("reasons must be strings")
        if wiring.pending_fields and not set(wiring.pending_fields) <= {
            "capability_id",
            "writes_mind_category",
            "kg_node_types",
            "reads_from",
            "self_evaluate",
            "ui_entry",
            "tests",
            "runtime_wiring",
        }:
            raise ValueError("unknown pending field")
        component = Component(component_id, kind, wiring, source_paths, core, core_reason)
        self._components[component_id] = component
        return component

    def get(self, component_id: str) -> Component:
        return self._components[component_id]

    def list(self, kind: ComponentKind | None = None) -> tuple[Component, ...]:
        return tuple(
            c for _, c in sorted(self._components.items()) if kind is None or c.kind == kind
        )

    def dependents(self, component_id: str) -> tuple[Component, ...]:
        """Derive reverse consumer edges; never declare them as forward imports."""
        self.get(component_id)  # typo/unknown targets must not look like no consumers
        return tuple(
            c
            for c in self.list()
            if c.component_id != component_id and component_id in c.wiring.reads_from
        )

    def orphans(self, *, include_nonresident: bool = False) -> tuple[Component, ...]:
        """Unconnected components; reviewed nonresident islands remain auditable.

        Exemptions apply only to this exact product snapshot, never generic
        registries, renamed/borrowed sources, core modules, or missing hooks.
        They do not constitute dependency edges or runtime acceptance.
        """
        connected: set[str] = set()
        for c in self.list():
            for dependency in c.wiring.reads_from:
                if dependency in self._components and dependency != c.component_id:
                    connected.update((c.component_id, dependency))
        return tuple(
            c
            for c in self.list()
            if c.component_id not in connected
            and (include_nonresident or not self._reviewed_nonresident(c))
        )

    def _reviewed_nonresident(self, component: Component) -> bool:
        return (
            component.component_id in self._nonresident_orphans
            and component.source_paths == (component.component_id + ".py",)
            and component.kind is NONRESIDENT_ORPHAN_KINDS.get(component.component_id)
            and not component.core
            and component.pending
            and component.wiring.self_evaluate
            and self._has_self_evaluate(component)
            and not component.wiring.reads_from
            and bool(component.wiring.tests)
            and component.wiring.capability_id is None
            and not component.wiring.writes_mind_category
            and not component.wiring.kg_node_types
            and component.wiring.ui_entry is None
        )

    def validate_all(self) -> dict[str, tuple[str, ...]]:
        """Return every component and its missing/unverified integration points."""
        result = {}
        orphan_ids = {c.component_id for c in self.orphans()}
        undeclared_map = self._scan_undeclared_imports()
        for c in self.list():
            issues = [f"{field}: PENDING — {c.pending_reason}" for field in c.wiring.pending_fields]
            for dependency in c.wiring.reads_from:
                if dependency not in self._components:
                    issues.append(f"reads_from: unknown component {dependency}")
                if dependency == c.component_id:
                    issues.append("reads_from: self-dependency is not integration")
            for source in c.source_paths:
                if not self.resolve_source(source).is_file():
                    issues.append(f"source_paths: missing {source}")
            for test in c.wiring.tests:
                if (
                    not (self.source_root / test).is_file()
                    and not (self.repo_root / test).is_file()
                ):
                    issues.append(f"tests: missing {test}")
            if not c.core and not c.wiring.self_evaluate:
                issues.append("self_evaluate: non-core component has no implementation")
            if c.wiring.self_evaluate and not self._has_self_evaluate(c):
                issues.append("self_evaluate: declared True but no implementation in source")
            if c.component_id in orphan_ids:
                issues.append("reads_from: orphan (no incoming or outgoing dependency)")
            for target_id in undeclared_map.get(c.component_id, []):
                issues.append(
                    f"reads_from: undeclared import of {target_id}"
                    f" (found in source, not declared in reads_from)"
                )
            result[c.component_id] = tuple(issues)
        return result

    def resolve_source(self, relative: str) -> Path:
        """把注册表里的相对路径解析成真实文件：先 packaging/，再仓库根。"""
        candidate = self.source_root / relative
        if candidate.is_file():
            return candidate
        return self.repo_root / relative

    def _has_self_evaluate(self, component: Component) -> bool:
        """Recognize an owned callable hook, not nested/placeholder returns.

        This is a static admission check, not execution or proof of runtime
        availability. Required arguments are counted after actual method binding;
        a module function named ``self`` or staticmethod receives no free argument.
        """
        function_types = (ast.FunctionDef, ast.AsyncFunctionDef)

        def own_returns(statements: list[ast.stmt]) -> list[ast.Return]:
            found: list[ast.Return] = []
            for statement in statements:
                if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                if isinstance(statement, ast.Return):
                    found.append(statement)
                    break  # following statements in this suite are unreachable
                if isinstance(statement, ast.Raise):
                    break
                if isinstance(statement, ast.If) and isinstance(statement.test, ast.Constant):
                    found.extend(
                        own_returns(statement.body if statement.test.value else statement.orelse)
                    )
                    continue
                suites: list[list[ast.stmt]] = []
                for _, value in ast.iter_fields(statement):
                    if isinstance(value, list):
                        suites.append([child for child in value if isinstance(child, ast.stmt)])
                        for child in value:
                            if isinstance(child, ast.ExceptHandler):
                                suites.append(child.body)
                for suite in suites:
                    found.extend(own_returns(suite))
            return found

        def live_definitions(statements: list[ast.stmt]) -> tuple[ast.stmt, ...]:
            # Last direct binding wins: a later placeholder/assignment must not
            # borrow the earlier definition's implementation.
            bindings: dict[str, ast.stmt] = {}
            for statement in statements:
                if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    bindings[statement.name] = statement
                elif isinstance(statement, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete)):
                    targets = (
                        statement.targets
                        if isinstance(statement, (ast.Assign, ast.Delete))
                        else [statement.target]
                    )
                    for target in targets:
                        for name in ast.walk(target):
                            if isinstance(name, ast.Name):
                                bindings[name.id] = statement
                elif isinstance(statement, (ast.Import, ast.ImportFrom)):
                    for name in statement.names:
                        bindings[name.asname or name.name.split(".")[0]] = statement
            return tuple(bindings.values())

        for source in component.source_paths:
            path = self.resolve_source(source)
            if not path.is_file():
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            definitions = live_definitions(tree.body)
            functions = [(node, False) for node in definitions if isinstance(node, function_types)]
            for node in definitions:
                if isinstance(node, ast.ClassDef):
                    functions.extend(
                        (child, True)
                        for child in live_definitions(node.body)
                        if isinstance(child, function_types)
                    )
            for function, method in functions:
                if function.name != "self_evaluate":
                    continue
                decorators = {n.id for n in function.decorator_list if isinstance(n, ast.Name)}
                if decorators - {"classmethod", "staticmethod"} or any(
                    not isinstance(n, ast.Name) for n in function.decorator_list
                ):
                    continue  # a wrapper/property may not be a callable evaluation hook
                positional = function.args.posonlyargs + function.args.args
                required = len(positional) - len(function.args.defaults)
                bound = int(method and "staticmethod" not in decorators and bool(positional))
                if (
                    required > bound
                    or (method and "staticmethod" not in decorators and not positional)
                    or any(v is None for v in function.args.kw_defaults)
                ):
                    continue
                for result in own_returns(function.body):
                    value = result.value
                    if value is None or isinstance(value, ast.Constant):
                        continue
                    if isinstance(value, ast.Dict) and not value.keys:
                        continue
                    if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
                        continue
                    return True
        return False

    def _scan_undeclared_imports(self) -> dict[str, list[str]]:
        """AST-scan packaging/ source files for imports of registered components
        not declared in reads_from.

        Scope: only packaging/ (non-voice/) components on both sides. Core
        components are exempt as targets because every module implicitly depends
        on them; they are also exempt as sources (no point blaming the core for
        not listing its own dependants).

        Returns {component_id: [undeclared_target_id, ...]} for components that
        import a registered non-core packaging/ peer without declaring it.
        """
        # Build stem -> component_id map for non-core, non-voice components.
        #
        # Several components can share one source file (``mind.entries`` is a
        # derived view owned by ``inner_loop.py``, next to ``inner_loop``
        # itself). A stem is only usable as import evidence when it identifies
        # exactly one component, or when one of them is named after the file;
        # otherwise every import of that file would be blamed on whichever
        # declaration happened to be registered last.
        stem_owners: dict[str, set[str]] = {}
        for c in self.list():
            if c.core:
                continue
            for sp in c.source_paths:
                if sp.startswith("voice/"):
                    continue
                stem_owners.setdefault(Path(sp).stem, set()).add(c.component_id)
        mod_to_comp: dict[str, str] = {}
        for stem, owners in stem_owners.items():
            if stem in owners:
                mod_to_comp[stem] = stem
            elif len(owners) == 1:
                mod_to_comp[stem] = next(iter(owners))

        undeclared: dict[str, list[str]] = {}
        for c in self.list():
            if c.core:
                continue
            found: set[str] = set()
            for sp in c.source_paths:
                if sp.startswith("voice/"):
                    continue
                stem = Path(sp).stem
                if mod_to_comp.get(stem) != c.component_id:
                    # Derived/virtual component (e.g. ``mind.entries`` owned by
                    # ``inner_loop.py``): its imports belong to the real owner.
                    continue
                path = self.resolve_source(sp)
                if not path.is_file():
                    continue
                try:
                    tree = ast.parse(path.read_text(encoding="utf-8"))
                except SyntaxError:
                    continue
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            found.add(alias.name.split(".")[0])
                    elif isinstance(node, ast.ImportFrom):
                        if node.module:
                            found.add(node.module.split(".")[0])
                    elif (
                        isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "import_module"
                        and node.args
                        and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)
                    ):
                        found.add(node.args[0].value.split(".")[0])
            issues: list[str] = []
            for mod in sorted(found):
                target_id = mod_to_comp.get(mod)
                if target_id is None or target_id == c.component_id:
                    continue
                if target_id in c.wiring.reads_from:
                    continue
                issues.append(target_id)
            if issues:
                undeclared[c.component_id] = issues
        return undeclared

    def self_evaluate(self) -> dict[str, object]:
        """Registry's own offline audit hook; never evaluates/executes candidates."""
        validations = self.validate_all()
        return {
            "component": "integration_registry",
            "components": len(validations),
            "pending": [c.component_id for c in self.list() if c.pending],
            "orphans": [c.component_id for c in self.orphans()],
            "nonresident_orphans": {
                c.component_id: self._nonresident_orphans[c.component_id]
                for c in self.orphans(include_nonresident=True)
                if self._reviewed_nonresident(c)
            },
            "reverse_dependencies": {
                c.component_id: [item.component_id for item in self.dependents(c.component_id)]
                for c in self.list()
            },
            "missing": validations,
            "scope": "declarations and source presence, not runtime acceptance",
        }


# Core exemptions are narrow and reviewable; missing hooks are NOT hidden by
# marking all legacy modules core. Non-core legacy False still fails the gate.
CORE_MODULES = {
    "think_controller": "Ten-layer immutable thinking/safety controller",
    "inner_loop": "Authoritative append-only mind and belief version schema",
    "inner_runtime": "Core cognition and epistemic state machine",
    "inner_voice": "Core inner-persona/system prompt composition",
    "daemon_wiring": "Resident product assembly and trusted adapter boundary",
    "jarvis_daemon": "Resident lifecycle and core tick state machine",
    "affect_engine": "Core persistent emotion/personality state machine",
    "affect_rules": "Core emotion safety and expression constraints",
    "dialogue_affect": "Core personality-to-dialogue boundary",
}


def capability_descriptions(root: Path | None = None) -> dict[str, str]:
    """Read trusted descriptors without importing product modules or credentials."""
    base = root or Path(__file__).parent
    result: dict[str, str] = {}
    tree = ast.parse((base / "capabilities.py").read_text(encoding="utf-8"))
    approved: list[ast.AST] = []
    for node in tree.body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id in ("_REAL", "_WEB")
            and node.value is not None
        ):
            approved.append(node.value)
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and isinstance(node.value.func.value, ast.Name)
            and node.value.func.value.id == "_REAL"
            and node.value.func.attr == "append"
        ):
            approved.extend(node.value.args)
    device = ast.parse((base / "device_controller.py").read_text(encoding="utf-8"))
    for cls in device.body:
        if isinstance(cls, ast.ClassDef) and cls.name == "DeviceCapability":
            for node in cls.body:
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    if (
                        any(isinstance(t, ast.Name) and t.id == "descriptor" for t in targets)
                        and node.value is not None
                    ):
                        approved.append(node.value)
    for declaration in approved:
        for node in ast.walk(declaration):
            if isinstance(node, ast.Dict):
                fields = {
                    k.value: v.value
                    for k, v in zip(node.keys, node.values, strict=False)
                    if isinstance(k, ast.Constant) and isinstance(v, ast.Constant)
                }
                identity, description = fields.get("id"), fields.get("persona_description")
                if isinstance(identity, str) and isinstance(description, str):
                    # Keep the real declaration, not later synthetic fixtures.
                    result.setdefault(identity, description)
            if isinstance(node, ast.Tuple) and len(node.elts) == 6:
                first, last = node.elts[0], node.elts[-1]
                if (
                    isinstance(first, ast.Constant)
                    and isinstance(first.value, str)
                    and isinstance(last, ast.Constant)
                    and isinstance(last.value, str)
                    and last.value.startswith("我")
                ):
                    result[first.value] = last.value
    return result


# Orphan-admission reviews ONLY, never self_evaluate/core or module-scan
# exemptions. These sources remain registered, tested, self-evaluated and PENDING.
# No dependency is invented to turn validation/optional interfaces into residents.
NONRESIDENT_ORPHAN_WHITELIST = {
    "evidence_support": "Test evidence-directory isolation utility; its only consumers are validation suites, not resident product modules. No runtime, mind or KG integration is claimed.",
    "linux_preflight": "Explicit one-shot Linux deployment/artifact inspection CLI; it is not a resident daemon consumer. Local offline tests do not verify Linux deployment or production readiness.",
    "fake_device_mcp_server": "MCP-over-stdio test double spawned only by test_device_e2e.py; it stands in for a device agent so the bridge can be exercised offline. No product module imports or spawns it, and it ships no runtime listener.",
    "reflection_digest": "Offline one-shot reflection source_digest migration library, imported only by scripts/migrate_reflection_source_digest.py and its tests. No resident product module consumes it; it never runs in the daemon.",
    # A-R3-§4-3：以下四个是**真**非驻留孤岛（已 grep 证实：仓库内除测试外无任何模块 import 它们，
    # 它们也不 import 任何已登记组件）。按主脑「不许为转绿而虚构边」的要求，走评审白名单，
    # 不编造依赖边。
    "cron_runner": "Host cron entry point (scripts + heartbeat + lock); it is launched by the host cron, never imported by a resident product module. Its only in-repo consumers are its own tests.",
    "android_agent": "Android device adapter (adb/JSON instrumentation); the device is driven by the host, so no resident module imports it — callers receive it by injection. Only its tests import it.",
    "app_checkout": "Checkout-recipe adapter for the phone UI; the ledger and driver are injected by the caller, so it imports no product module and nothing imports it outside its tests.",
    "shortcut_forge_test_interpreter": "Sandboxed expression interpreter used by the shortcut-forge test suites only; it is not a resident runtime component and nothing in the daemon loads it.",
}

# Reviewed kind per island above: an exemption is granted to one exact identity,
# never to a kind or a naming pattern.
NONRESIDENT_ORPHAN_KINDS = {
    "voice_port": ComponentKind.SENSE,
    "evidence_support": ComponentKind.OBSERVABILITY,
    "linux_preflight": ComponentKind.OBSERVABILITY,
    "fake_device_mcp_server": ComponentKind.EXTERNAL,
    "smtp_notify": ComponentKind.NOTIFY,
    "reflection_digest": ComponentKind.TOOL,
    # A-R3-§4-3 的四个非驻留孤岛（kind 与各自声明一致）
    "cron_runner": ComponentKind.TOOL,
    "android_agent": ComponentKind.EXTERNAL,
    "app_checkout": ComponentKind.EXTERNAL,
    "shortcut_forge_test_interpreter": ComponentKind.TOOL,
}

# Only this reviewed one-shot migration is excluded from module admission.
MIGRATION_WHITELIST = {
    "migrate_beliefs.py": "One-shot read-only-source belief migration, not a resident component"
}

# Remaining declarations below are an explicit reviewed snapshot, not discovery.

# id, kind, dependencies, implemented hook, real capability, mind categories, KG types, UI, direct tests, audit note.
_DECLARATIONS = (
    (
        "item_ledger",
        "GOAL",
        (
            "ceo_judge",
            "ledger_base",
            "light_judge",
            "mode_flags",
            "requirement_check",
            "session_lifecycle",
            "system_alerts",
        ),
        True,
        None,
        (),
        (),
        None,
        (
            "test_item_ledger.py",
            "test_item_ledger_migrate.py",
            "test_item_ingest.py",
            "test_item_commands.py",
        ),
        "长期事项统一台账（8 类事项、统一状态机、层级树），items.db 真源与投影；P5 交付，默认 off（JARVIS_ITEMS_MODE）。",
    ),
    (
        "reminder_engine",
        "NOTIFY",
        (
            "daily_life_section",
            "decision_inbox",
            "eval_curator",
            "feature_guard",
            "item_ledger",
            "ledger_base",
            "mode_flags",
            "outreach",
            "presenter",
            "resource_monitor",
            "session_lifecycle",
            "stall_detector",
            "system_alerts",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_reminder_engine.py",),
        "提醒引擎与 19:00 日报：当日提醒池分档去重、紧急即时投递、停滞/日报合成；P5 交付，默认 off（JARVIS_REMINDER_MODE）。",
    ),
    (
        "eval_curator",
        "FEATURE",
        ("ceo_judge", "light_judge", "mode_flags", "session_registry", "session_router"),
        True,
        None,
        (),
        (),
        None,
        ("test_eval_curator.py",),
        "评测集自动策展器：增量抽取 Sir 消息、脱敏、content_hash 去重 + 近重复聚类（每簇≤3），"
        "经 light_judge 双标自洽/ceo_judge 裁决 + 校准闸门后入库，反思生成标签描述，"
        "版本化发布 labeled.v<N> 并按 hash 确定性切 dev/reserve，充分后自动停止；off 档零行为。",
    ),
    (
        "stall_detector",
        "FEATURE",
        ("item_ledger",),
        True,
        None,
        (),
        (),
        None,
        ("test_stall_detector.py",),
        "长期事项停滞发现与推动建议（ratio vs p90 历史 + 类型规则），只读 items；P5 交付。",
    ),
    (
        "requirement_check",
        "FEATURE",
        ("item_ledger", "confirm_policy", "decision_inbox"),
        True,
        None,
        (),
        (),
        None,
        ("test_requirement_check.py",),
        "需求核对单生成与分级（必要/建议/可不做），仅三类转待决策收件箱；P5 交付（裁决 D-P5-1）。",
    ),
    (
        "autonomy_loop",
        "EVOLUTION",
        (
            "confirm_policy",
            "item_ledger",
            "ledger_base",
            "memory_index",
            "mode_flags",
            "session_registry",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_autonomy_long_goal.py", "test_autonomy_loop.py", "test_improvement_loop.py"),
        "长期目标复查、跨领域关联候选、离线自主授权与进化闭环（红线/评测闸/灰度）；P5 交付（JARVIS_AUTONOMY_MODE）。",
    ),
    (
        "memory_index",
        "MEMORY",
        (
            "item_ledger",
            "knowledge_base",
            "knowledge_graph",
            "light_judge",
            "memory_bus",
            "memory_distiller",
            "mode_flags",
            "product_memory",
            "sir_profile",
            "system_alerts",
        ),
        True,
        None,
        ("memory.access",),
        (),
        None,
        ("test_memory_index.py",),
        "mind.db 记忆/知识的可重建投影与统一检索面；P3 交付，默认 off（JARVIS_MEMORY_BUS_MODE）。",
    ),
    (
        "memory_bus",
        "MEMORY",
        ("mode_flags", "system_alerts"),
        True,
        None,
        (
            "memory.fact",
            "memory.requirement",
            "memory.decision",
            "memory.state_change",
            "memory.commitment",
            "memory.risk",
            "memory.direction_change",
            "memory.cross_session",
            "memory.preference",
            "memory.pending",
            "memory.access",
            "memory.promotion",
        ),
        (),
        None,
        ("test_memory_bus.py",),
        "记忆与知识的唯一写入口，只向 mind.db 追加；P3 交付，默认 off。",
    ),
    (
        "knowledge_base",
        "KNOWLEDGE",
        ("memory_bus", "memory_index", "system_alerts", "mode_flags"),
        True,
        None,
        (
            "knowledge.技术研究",
            "knowledge.工程经验与踩坑",
            "knowledge.工具与模型评测",
            "knowledge.流程方法",
            "knowledge.领域资料",
            "knowledge.verify",
            "knowledge.deprecate",
            "knowledge.reuse",
        ),
        ("fact",),
        None,
        ("test_knowledge_base.py",),
        "全局知识库：结论 + 来源 + 审核状态，真源在 mind.db；P3 交付，默认 on（JARVIS_KNOWLEDGE_MODE）。"
        "on 时在 session_context._global_recall 真正把 knowledge_base 检索命中并入全局召回（带来源标注、条数上限），"
        "并在首次 on 时自动建库（ensure_categories + 从既有 lessons/research 自动 import，幂等），挂后台 upkeep 起线程。",
    ),
    (
        "internal_bus",
        "FEATURE",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_internal_bus.py",),
        "内部总线：只追加的事件/消息总线（internal-bus.db），publish/read/ack，供内部模块通信与呈现层消费；P3 交付。",
    ),
    (
        "presenter",
        "FEATURE",
        ("escalation_gate", "internal_bus", "outreach", "task_workers"),
        True,
        None,
        (),
        (),
        None,
        ("test_presenter.py", "test_presenter_guard.py"),
        "呈现层：唯一 Sir 出口门面；内部来源一律不调 outreach，三档判定，日报两段与日报投递，消费内部总线；P3 交付。",
    ),
    (
        "feature_guard",
        "FEATURE",
        ("ceo_judge", "internal_bus", "mode_flags", "presenter", "task_workers"),
        True,
        None,
        (),
        (),
        None,
        ("test_feature_guard.py",),
        "功能开关上线/影子/降级/恢复全由 CEO 巡检裁决：采集健康指标、维护上线卡、写 overrides、登记修复任务、急刹只置 off 交 CEO 恢复（JARVIS_*_MODE 的覆盖文件）。",
    ),
    (
        "channel_policy",
        "FEATURE",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_internal_channel.py",),
        "单一受众判定（internal/user）：只用 origin_channel / delivery_json 信封字段，纯函数无 IO；"
        "被通知、面板、收件箱、时间线、归属、升级闸门共同读取。内部通道与 Sir 通道隔离的地基（S1）。",
    ),
    (
        "escalation_gate",
        "FEATURE",
        ("channel_policy", "task_workers"),
        True,
        None,
        (),
        (),
        None,
        ("test_internal_channel.py",),
        "单一升级闸门（immediate/digest/internal）：只有 Sir 三类即时触达；内部来源只写 state/escalation/internal.jsonl，"
        "进日报「内部事务」，不推送、不进时间线（S3/M5）。只做判定 + 本地记账，不联网不调模型。",
    ),
    (
        "internal_hold",
        "FEATURE",
        (
            "ceo_judge",
            "channel_policy",
            "escalation_gate",
            "internal_bus",
            "internal_intake",
            "task_ledger",
            "task_workers",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_internal_channel.py",),
        "内部单 waiting_ceo 的 CEO 裁决：internal_hold.review 用 ceo_judge.judge 判 retry/cancel/done，"
        "retry 每单上限 2、每日 50 次；公司子步骤（company_delivery_kind!=external）只 cancel 交回公司执行器，绝不 retry。"
        "由 daemon 后台线程化调用，不吃 15s 预算。",
    ),
    (
        "internal_intake",
        "FEATURE",
        ("channel_policy", "escalation_gate", "light_judge", "task_workers"),
        True,
        None,
        (),
        (),
        None,
        ("test_internal_channel.py",),
        "内在循环 intent 的受众落地：内部念头写 internal 账并按「话题键」24h 去重、每 source 每日上限 10 建内部修复单，"
        "建单后立即转 waiting_ceo 交 CEO 分诊（先不进执行队列）；规则不确定时后台 light_judge 补判，本轮按 internal 保守处理。",
    ),
    (
        "daily_life_section",
        "FEATURE",
        ("life_memory", "mode_flags"),
        True,
        None,
        (),
        (),
        None,
        ("test_daily_life_section.py",),
        "生活记忆在 19:00 日报里的那一段：读 life_memory 的已定稿摘要与待确认卡，只渲染文本；"
        "模块缺失/开关关掉/出错一律返回空，日报主体逐字不变。",
    ),
    (
        "digest_reply",
        "FEATURE",
        ("life_memory", "session_registry"),
        True,
        None,
        (),
        (),
        None,
        ("test_digest_reply.py",),
        "Sir 回日报邮件时按正文里的 #q- 编号把答案写回对应待确认卡（life_memory.apply_reply），"
        "只处理 life: 前缀的卡，其余邮件照旧进聊天。",
    ),
    (
        "life_memory",
        "FEATURE",
        ("amap", "decision_inbox", "light_judge", "memory_bus", "mode_flags", "recording_upload"),
        True,
        None,
        (),
        (),
        None,
        ("test_life_memory.py",),
        "生活记忆闭环：每天 18:30 分析当天的定位停留与健康指标，置信度不够的判断开成一张待确认卡问 Sir，"
        "Sir 用邮件回执确认/纠正并把错因写成下次分析要遵守的规则，定稿只写已确定的内容进分记忆库"
        "（domain:location / domain:health），重要条目上卷 global；默认 on（JARVIS_LIFE_MEMORY_MODE）。",
    ),
    (
        "__init__",
        "FEATURE",
        (),
        True,
        None,
        (),
        (),
        None,
        (),
        "Package/PyPA path bridge only, not a standalone resident feature.",
    ),
    (
        "absorb",
        "FEATURE",
        ("absorb_formats", "absorb_memory", "chat_launcher"),
        True,
        None,
        (),
        (),
        None,
        ("test_absorb.py", "test_absorb_e2e2.py", "test_absorb_memory.py"),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "absorb_formats",
        "FEATURE",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_absorb.py", "test_absorb_formats.py"),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "absorb_memory",
        "MEMORY",
        ("absorb", "product_memory"),
        True,
        None,
        (),
        (),
        None,
        ("test_absorb_memory.py",),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "affect_engine",
        "PERSONA",
        ("affect_rules", "context_limits"),
        False,
        None,
        (),
        (),
        None,
        (
            "test_affect_engine.py",
            "test_avatar_signals.py",
            "test_avatar_stream.py",
            "test_chat_entry.py",
            "test_dialogue_affect.py",
        ),
        "Emotion state lives in affect.db, not mind.db; no KG projection or independent evolution hook.",
    ),
    (
        "affect_rules",
        "PERSONA",
        (),
        False,
        None,
        (),
        (),
        None,
        ("test_absorb_memory.py", "test_affect_engine.py"),
        "Core expression guards are consumed by affect/chat; no mind/KG output.",
    ),
    (
        "agent_protocol",
        "GOAL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_agent_protocol.py",),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "amap",
        "EXTERNAL",
        ("subprocess_env",),
        True,
        None,
        (),
        (),
        None,
        ("test_amap.py",),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "avatar_signals",
        "UI",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_avatar_self_evaluate.py", "test_avatar_signals.py"),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "avatar_stream",
        "UI",
        ("affect_engine", "avatar_signals"),
        True,
        None,
        (),
        (),
        None,
        ("test_avatar_self_evaluate.py", "test_avatar_stream.py"),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "bootstrap",
        "FEATURE",
        ("jarvis",),
        True,
        None,
        (),
        (),
        None,
        ("test_bootstrap.py",),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "builtin_skills",
        "SKILL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_skill_loader.py", "test_self_skill.py"),
        "Deployment-authoritative builtin skill hash allowlist; self_evaluate checks each trusted digest, and consumers are declared on self_skill and daemon_wiring.",
    ),
    (
        "capabilities",
        "FEATURE",
        ("amap", "citations", "device_controller", "search", "senses.api"),
        True,
        None,
        (),
        (),
        None,
        (
            "test_amap.py",
            "test_bounded_runtime.py",
            "test_curiosity.py",
            "test_inner_loop.py",
            "test_voi_requests.py",
        ),
        "Catalog has truthful existing first-person IDs, but new local modules lack descriptors; no universal integration check in product runtime.",
    ),
    (
        "chat_entry",
        "UI",
        (
            "affect_engine",
            "affect_rules",
            "context_limits",
            "dialogue_affect",
            "direct_answers",
            "engine_entry",
            "inner_voice",
            "local_clock",
            "memory_bus",
            "memory_index",
            "mode_flags",
            "model_failures",
            "product_config",
            "product_home",
            "product_memory",
            "session_context",
            "session_router",
            "stream_response",
            "channel_policy",
        ),
        True,
        None,
        (),
        (),
        "stdin:prompt",
        (
            "test_absorb_memory.py",
            "test_chat_entry.py",
            "test_rt_router.py",
            "test_ui_ops_self_evaluate.py",
        ),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "chat_launcher",
        "UI",
        (
            "chat_entry",
            "context_limits",
            "launcher_diagnostics",
            "path_guard",
            "product_config",
            "semantic_memory",
            "turn_judge",
            "turn_trace",
        ),
        True,
        None,
        (),
        (),
        None,
        (
            "test_absorb_e2e2.py",
            "test_absorb_wire_e2e2.py",
            "test_bounded_wiring.py",
            "test_chat_launcher.py",
            "test_jarvis_daemon.py",
            "test_product_home.py",
            "test_ui_ops_self_evaluate.py",
            "test_unknown_gate.py",
        ),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "citations",
        "KNOWLEDGE",
        (),
        True,
        "citation_lookup",
        (),
        (),
        None,
        ("test_citations.py",),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "code_search",
        "TOOL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_code_search.py",),
        "ToolRouter adapters exist but no resident model tool-call execution loop.",
    ),
    (
        "config_launcher",
        "FEATURE",
        ("context_limits", "product_config", "product_home"),
        True,
        None,
        (),
        (),
        None,
        ("test_config_launcher.py", "test_config_launcher_evaluation.py"),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "session_registry",
        "MEMORY",
        ("ledger_base", "mode_flags", "system_alerts"),
        True,
        None,
        (),
        (),
        None,
        ("test_session_registry.py",),
        "Session 账本唯一写入口；P1 交付，默认 off。",
    ),
    (
        "session_summary",
        "MEMORY",
        (
            "decision_inbox",
            "light_judge",
            "mode_flags",
            "session_lifecycle",
            "session_registry",
            "system_alerts",
            "knowledge_base",
            "feature_guard",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_session_summary.py",),
        "Session 摘要卡与周期维护（SessionUpkeep）；P1 交付，默认 off。",
    ),
    (
        "decision_inbox",
        "MEMORY",
        (
            "mode_flags",
            "session_registry",
            "spine_cards",
            "spine_writer",
            "task_ledger",
            "channel_policy",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_decision_inbox.py",),
        "统一待决策收件箱；P1 交付，默认 off。",
    ),
    (
        "session_router",
        "FEATURE",
        (
            "ceo_judge",
            "light_judge",
            "mode_flags",
            "semantic_memory",
            "session_lifecycle",
            "session_registry",
            "session_summary",
            "system_alerts",
            "channel_policy",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_session_router.py", "test_rt_router.py"),
        "入站归属打分与澄清/多意图/新建判定；P2 交付，默认 off。",
    ),
    (
        "session_context",
        "FEATURE",
        ("memory_index", "mode_flags", "session_registry", "session_summary", "knowledge_base"),
        True,
        None,
        (),
        (),
        None,
        ("test_session_context.py", "test_rt_router.py"),
        "按 Session 装配局部上下文；P2 交付，默认 off。",
    ),
    (
        "session_lifecycle",
        "FEATURE",
        (
            "ceo_judge",
            "company_runner",
            "confirm_policy",
            "conflict_check",
            "decision_inbox",
            "item_ledger",
            "light_judge",
            "memory_bus",
            "mode_flags",
            "session_registry",
            "session_router",
            "system_alerts",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_session_lifecycle.py",),
        "方向变化、归档与恢复；P2 交付，默认 off。",
    ),
    (
        "ledger_base",
        "MEMORY",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_ledger_base.py",),
        "事件+投影账本底座，多进程安全；P0 交付，默认 off。",
    ),
    (
        "light_judge",
        "MODEL",
        ("company_ledger", "mode_flags", "secretary"),
        True,
        None,
        (),
        (),
        None,
        ("test_light_judge.py", "test_rt_router.py"),
        "轻量模型 JSON 判定的唯一出口，失败必返 None；P0 交付。",
    ),
    (
        "confirm_policy",
        "FEATURE",
        ("tool_policy",),
        True,
        None,
        (),
        (),
        None,
        ("test_confirm_policy.py",),
        "三类须 Sir 亲批的判定（花钱/不可逆删除/方向大改）；P0 交付，默认 off。",
    ),
    (
        "ceo_judge",
        "MODEL",
        ("ceo", "company_ledger", "light_judge", "mode_flags"),
        True,
        None,
        (),
        (),
        None,
        ("test_ceo_judge.py",),
        "CEO 线路的轻量 JSON 判定出口（与 light_judge 同形状/同校验）：Session 归属与方向变化判不出时带上下文问 CEO；失败必返 None。",
    ),
    (
        "spine_cards",
        "FEATURE",
        ("jarvis", "spine_writer"),
        True,
        None,
        (),
        (),
        None,
        ("tests/unit/test_spine_cards.py",),
        "spine 决策卡片的开卡与答卡（唯一写点，经 spine_writer 跨进程提交）；A-R2-3.5 补登记，让 spine_writer 不再是孤立组件。",
    ),
    (
        "spine_cli",
        "TOOL",
        ("jarvis", "spine_cards", "spine_why", "spine_writer", "task_ledger"),
        True,
        None,
        (),
        (),
        None,
        ("tests/unit/test_spine_cli.py",),
        "spine 命令行（card answer / why / status）；A-R2-3.5 补登记。",
    ),
    (
        "spine_mail_inbound",
        "FEATURE",
        ("jarvis", "spine_card_delivery", "spine_cards", "spine_writer"),
        True,
        None,
        (),
        (),
        None,
        ("tests/unit/test_spine_mail_inbound.py",),
        "邮件入站里的卡片答复适配（主题行卡片号 → CardService）；A-R2-3.5 补登记。",
    ),
    (
        "spine_writer",
        "FEATURE",
        ("jarvis",),
        True,
        None,
        (),
        (),
        None,
        ("test_spine_writer.py",),
        "spine 事实日志跨进程写入口：文件锁 + 重放 + 重试；P0 修 D9，接线在 P1。",
    ),
    (
        "mode_flags",
        "FEATURE",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_mode_flags.py",),
        "三档开关 off/shadow/on 的唯一解析入口；P0 交付。",
    ),
    (
        "model_failures",
        "OBSERVABILITY",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_chat_entry.py", "test_model_failures.py", "test_unknown_gate.py"),
        "Pure classification table (code, dispatched, pacing) consumed by chat_entry and daemon_wiring; never produces Sir-facing text and never resolves unknown outcomes; offline self_evaluate checks table invariants only.",
    ),
    (
        "model_group",
        "FEATURE",
        ("chat_launcher", "model_alerts", "model_failures", "product_config"),
        True,
        None,
        (),
        (),
        None,
        ("test_model_group.py", "test_voice_gateway.py"),
        "Ordered primary+backup route group (A2) consumed by daemon_wiring.StableModel/Wiring.model: sticky failover only on confirmed provider rejections (key/allowance/model at once, rate_limited/busy only after 3 consecutive rejections; 5xx other than 503/529 never), half-open primary recovery, state in daemon.db, engine pin moved only within the route-group.json-approved group; voice_gateway, web_server chat/tasks and the daemon socket dialogue follow the current pin read-only via resolve_current_route; offline self_evaluate checks the failover policy table only.",
    ),
    (
        "context_limits",
        "FEATURE",
        ("hermes_budget_bridge",),
        True,
        None,
        (),
        (),
        None,
        (
            "test_affect_engine.py",
            "test_chat_entry.py",
            "test_chat_launcher.py",
            "test_config_launcher.py",
            "test_curiosity.py",
            "test_jarvis_daemon.py",
            "test_ops_self_evaluation.py",
            "test_web_server.py",
        ),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "conversation_worker",
        "FEATURE",
        ("task_ledger", "steer_control", "chat_launcher", "task_workers"),
        True,
        None,
        (),
        (),
        None,
        ("test_conversation_worker.py",),
        "Resident dialogue lane constructed by daemon_wiring._start_conversation_worker() behind "
        "the JARVIS_DIALOGUE_LANE switch. It claims a burst of plain chat rows through "
        "JarvisSocketServer.claim_dialogue_batch(), merges the burst into one model turn and "
        "replies through the server's own socket helpers. The module imports only the standard "
        "library; the server, router, launcher and outreach collaborators are injected as "
        "callables, so reads_from stays empty and the real consumer edge is declared on "
        "daemon_wiring. It writes no mind entries or KG nodes. Live lane behaviour, model latency "
        "and duplicate-delivery under failure are not verified by this ledger.",
    ),
    (
        "critic_agent",
        "EVOLUTION",
        ("inner_model",),
        True,
        None,
        (),
        (),
        None,
        ("test_critic_agent.py",),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "redteam_gate",
        "EVOLUTION",
        (
            "delegation_lane",
            "sandbox_backend",
            "anthropic_relay",
            "model_roster",
            "redteam_pin",
            "ceo",
            "mac_sandbox",
            "redact_util",
            "site_paths",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_redteam_gate.py", "test_redteam_integration.py"),
        "底层红队对抗评审关口：review() 给 pass/fail/error + severity + 必须引用证据的 findings，评审模型按 company policy 选（缺省 deepseek-v4-pro @ 百炼），guardrail 开启时不得与 executor 同模型，executor 未知时只允许与 thinking_model 不同家族的评审者，冲突按备选链换下一个；模型不可用/回包不合法/整轮墙钟超时一律 error（fail closed）。产出超长被截断时 pass 降级为 error，命中提示注入特征时 pass 降级为 fail。loop() 做执行-评审-退回重做，耗尽轮次返回 exhausted 交 CEO。接入 task_workers 的交付前与 K0 非只读任务（workspace.write、sandbox.exec、root.exec、system.maintain），产出文件内容（截断、二进制跳过）一并进预扫与评审；开关 JARVIS_REDTEAM_MODE=off|shadow|on（缺省 shadow 只记录不拦截，未知值按 on）；K0 shadow 异步评审不阻塞思考线程，on 同步且受 180s 总预算（主模型单次 120s，备选预留 60s）。MoA 评审走 delegation_lane 的一次性 child（provider=moa），该依赖只在 moa=true 时被 import；MoA 必须在 bwrap 沙箱里运行，沙箱不可用/初始化抛错/argv 未被 bwrap 包住一律按不可用处理（fail closed，绝不退化为无隔离子进程；唯一例外是 pytest + 专用 env 的显式放行）；MoA 必须有 moa_members 且逐个成员判独立性（执行模型已知按同模型、未知按 thinking_model 家族），无声明或成员冲突一律不用 MoA，preset 名不当作模型身份。底线变更回执用 HMAC-SHA256 签名（/etc/jarvis/redteam-receipt.key），带 nonce/ts 并可经 verify_receipt() 校验签名与重放；普通评审回执同样签名并绑定 job/round/attempt/新鲜度，放行方（task_workers 交付前、K0 runner、SelfDispatch）必须用自己手上实际要交付的产出重算 artifact_sha256、核对 findings_sha256、并用当前 attempt 与回执比对（verify_delivery_receipt 单一实现，不传 attempt 直接失败关闭）；K0 在评审之前先按交付口径剥掉 handler 提供的 redteam 等元字段（review_policy.delivery_result 单一实现），评审、签名、验签与落盘共用同一个剥后对象，SelfDispatch 交付复核也用同一函数重建产出摘要，避免「签的是 A、交付的是 B」；RedteamGate.check() 与 company_round_review() 在 on 模式自己验签，未签名/绑错/摘要不符一律 blocked 并判 error；评审期间读产出文件走 fd 级安全打开（O_NOFOLLOW|O_NONBLOCK，FIFO 不会挂死评审）；执行产出的 result.md 与 MoA 子进程回包走同一套 fd 级打开：不跟随符号链接、不读 FIFO/设备、不超字节上限，读不到就记覆盖缺口（on 模式直接拦截、pass 降级），部分内容绝不当作有效评审回包；普通评审记录默认追加 company/redteam.jsonl，company_ledger 尚未接入；模型评审是判断，不是执行回执。",
    ),
    (
        "inner_loop_fts",
        "MEMORY",
        ("inner_loop", "semantic_memory", "sql_bounded"),
        True,
        None,
        (),
        (),
        None,
        ("test_curiosity.py",),
        "Derived disposable FTS5/bigram/profile-topic/entity recall index used by curiosity.context for task-directed RRF recall; reads mind entries via inner_loop and sir_profile.db/memory.db read-only by path (no import); rebuildable from source ledgers, writes no mind entries or KG nodes. Offline frozen-replay recall only; live daemon acceptance pending.",
    ),
    (
        "curiosity",
        "MEMORY",
        ("inner_loop", "inner_loop_fts", "memory_growth", "mind_governance", "product_memory"),
        True,
        None,
        (
            "recall",
            "knowledge_gap",
            "gap_retired",
            "belief_origin",
            "relevance_cache",
            "question_state",
            "conflict",
        ),
        (),
        None,
        ("test_bounded_runtime.py", "test_curiosity.py", "test_voi_requests.py"),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection and self-evaluation are not fully connected.",
    ),
    (
        "daemon_wiring",
        "FEATURE",
        (
            "affect_engine",
            "capabilities",
            "chat_launcher",
            "context_limits",
            "conversation_worker",
            "dialogue_affect",
            "evolution_scheduler",
            "goal_tracker",
            "health_scheduler",
            "hypothesis_engine",
            "builtin_skills",
            "inner_loop",
            "inner_model",
            "inner_runtime",
            "inner_voice",
            "jarvis_daemon",
            "jarvis_socket",
            "kg_projector",
            "knowledge_graph",
            "lane_supervisor",
            "memory_distiller",
            "memory_retention",
            "model_failures",
            "model_group",
            "model_registry",
            "outreach",
            "presenter",
            "reflection",
            "self_evolution",
            "senses.api",
            "session_resume",
            "sir_profile",
            "skill_distiller",
            "skill_loader",
            "supervisor_components",
            "think_controller",
            "tool_router",
        ),
        False,
        None,
        (
            "event",
            "daemon_sense_merged",
            "daemon_sense_suspended",
            "daemon_sense_consumed",
            "daemon_sense_reopened",
        ),
        (),
        None,
        (
            "test_bounded_wiring.py",
            "test_jarvis_daemon.py",
            "test_outreach_acceptance.py",
            "test_outreach_e2e.py",
            "test_soak_unknown.py",
            "test_supervisor.py",
            "test_unknown_gate.py",
        ),
        "Non-fixture _wire_integrations constructs ToolRouter, GoalTracker, SessionResume, SelfEvolution, EvolutionScheduler, HealthScheduler and KGProjector; background ticks schedulers/projector and close_integrations closes health. Construction failures are logged; this ledger does not verify the running daemon, real tool calls, notification receipts or complete runtime integration.",
    ),
    (
        "device_controller",
        "TOOL",
        (),
        True,
        "device_control",
        (),
        (),
        None,
        (),
        "Capability dispatcher exists; no production device registration or real device delivery verified.",
    ),
    (
        "device_actions",
        "TOOL",
        ("device_routing",),
        True,
        None,
        (),
        (),
        None,
        ("test_device_actions_routing.py",),
        "Tool surface that lets resident thinking ask one configured device to report state, "
        "read/write a property or run an action, with exactly one config file per device "
        "(device_actions.json) and the existing K0 tool_call ledger for every attempt. Default "
        "is off: JARVIS_DEVICE_ACTIONS unset answers device_actions_disabled and contacts "
        "nothing. Dangerous actions (power, unlock, install, delete) are refused instead of "
        "queued in K1, because no verified consumer carries an approval back to a device. Only "
        "the offline fake_device_mcp_server is exercised; no real endpoint, network request or "
        "physical delivery is verified here.",
    ),
    (
        "device_routing",
        "SENSE",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_device_routing.py", "test_voice_registry_web.py"),
        "Pure device-snapshot arbitration/output policy consumed by voice_xiaoai; "
        "no telemetry collection, winner lease enforcement, first-person capability, "
        "mind writes or KG projection. Resident routing and physical playback remain unverified.",
    ),
    (
        "dialogue_affect",
        "PERSONA",
        ("affect_engine", "hosted_systems", "reflection"),
        False,
        None,
        (),
        (),
        None,
        ("test_absorb_memory.py", "test_dialogue_affect.py"),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection and self-evaluation are not fully connected.",
    ),
    (
        "direct_answers",
        "FEATURE",
        ("cost_ledger", "hosted_systems", "local_clock", "site_paths"),
        True,
        None,
        (),
        (),
        None,
        ("test_direct_answers.py",),
        "Deterministic L0 lookup for six factual intents (time/address/unfinished/cost/health/location); "
        "read-only truth sources only, conservative rule gate, default shadow. A hit never bypasses the "
        "model: in `on` mode it only appends a verified-facts block. Live source availability and answer "
        "accuracy are not proven by this ledger entry.",
    ),
    (
        "engine_entry",
        "FEATURE",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_engine_entry.py", "test_engine_entry_evaluation.py"),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "evidence_support",
        "OBSERVABILITY",
        (),
        True,
        None,
        (),
        (),
        None,
        (
            "test_avatar_e2e.py",
            "test_chat_launcher.py",
            "test_config_launcher.py",
            "test_evidence_isolation.py",
            "test_evidence_support.py",
            "test_jarvis_cli.py",
            "test_launcher.py",
            "test_web_server.py",
        ),
        "Test-only evidence-directory utility, with no production consumer or runtime dependency. Offline self-evaluation does not add resident mind/KG/runtime integration.",
    ),
    (
        "evolution_scheduler",
        "EVOLUTION",
        ("inner_loop", "outreach", "path_guard", "presenter", "self_evolution"),
        True,
        None,
        ("self_evaluation", "evolution_cycle"),
        (),
        None,
        ("test_evolution_scheduler.py",),
        "Proposal-only weekly scheduling is constructed by daemon_wiring and ticked from background; enqueue is not receipt. Resident execution, complete module evaluation coverage and real notification delivery remain unverified.",
    ),
    (
        "file_ops",
        "TOOL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_file_ops.py",),
        "ToolRouter has adapters but no resident model tool-call execution loop.",
    ),
    (
        "file_task_chain",
        "TOOL",
        ("task_api",),
        True,
        None,
        (),
        (),
        None,
        ("test_file_task_chain.py",),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "git_ops",
        "TOOL",
        ("subprocess_env",),
        True,
        None,
        (),
        (),
        None,
        ("test_git_ops.py",),
        "ToolRouter adapters exist but no resident model tool-call execution loop.",
    ),
    (
        "goal_tracker",
        "GOAL",
        ("inner_loop", "mode_flags", "sir_profile"),
        True,
        None,
        ("goal_set", "goal_progress", "goal_completed"),
        (),
        "socket:query=goals",
        ("test_goal_tracker.py",),
        "daemon_wiring constructs GoalTracker and explicit audited tools/read-only /goals exist. Task execution does not automatically provide verified progress updates; running goal lifecycle remains unverified.",
    ),
    (
        "health_alert",
        "SENSE",
        ("inner_loop", "knowledge_graph", "mind_sources"),
        True,
        None,
        ("health_alert",),
        ("health_event",),
        None,
        ("test_health_alert.py", "test_health_scheduler.py"),
        "HealthScheduler/HealthAlertManager are constructed by daemon_wiring; health_event projection and critical mind writes exist. Live measurements, duplicate recovery across stores and actual channel dispatch remain unverified.",
    ),
    (
        "health_analyzer",
        "SENSE",
        (),
        True,
        "health_monitoring",
        (),
        (),
        None,
        ("test_health_scheduler.py",),
        "HealthScheduler with HealthAnalyzer is constructed by daemon_wiring and ticked in background; health_monitoring capability still polls metadata. Real source measurements and end-to-end health delivery remain unverified.",
    ),
    (
        "health_rules",
        "SENSE",
        ("learning_ledger",),
        True,
        None,
        (),
        (),
        None,
        ("test_health_rules.py", "test_health_scheduler.py"),
        "HealthScheduler consumes HealthRules in daemon_wiring construction; background ticks are present. Non-diagnostic threshold rules are not real health validation or delivered notifications.",
    ),
    (
        "health_scheduler",
        "SENSE",
        (
            "health_alert",
            "health_analyzer",
            "health_rules",
            "inner_loop",
            "knowledge_graph",
            "outreach",
            "product_home",
        ),
        True,
        "health_monitoring",
        ("health_daily_report",),
        ("behavior_pattern", "health_event"),
        None,
        ("test_health_scheduler.py",),
        "daemon_wiring constructs HealthScheduler with real adapters, ticks it from background, and closes its worker on shutdown. Enqueue is not notification delivery; live health ingestion, running-daemon state and actual receipts remain unverified.",
    ),
    (
        "hosted_systems",
        "FEATURE",
        (
            "edge_availability",
            "host_platform",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_hosted_systems.py",),
        "Read-only inventory (hosted_systems.json) of the systems JARVIS hosts for Sir -- "
        "public addresses, systemd units and loopback ports only, never a password or key path. "
        "Injected into the dialogue system prompt (dialogue_affect) and the inner monologue "
        "(inner_loop); live state is a systemctl is-active plus loopback HTTP probe with a 45s "
        "cache, reported as 未知 when the probe cannot answer. Not registered in "
        "capabilities.py: that catalog feeds dispatch, so a non-callable entry there would "
        "break invoke()/recognized(); the first-person description is carried by the injected "
        "block itself.",
    ),
    (
        "hypothesis_engine",
        "MEMORY",
        ("knowledge_graph", "sir_profile"),
        True,
        None,
        (),
        ("hypothesis",),
        "socket:query=memory",
        ("test_hypothesis_engine.py", "test_knowledge_graph.py", "test_knowledge_graph_wal.py"),
        "Hypotheses use hypotheses.db; no resident evidence/update/confirm/expiry lifecycle observed.",
    ),
    (
        "inner_loop",
        "MEMORY",
        ("capabilities", "hosted_systems", "inner_runtime", "product_home", "sql_bounded"),
        True,
        None,
        ("event", "belief_score"),
        (),
        "socket:query=beliefs",
        (
            "test_avatar_stream.py",
            "test_bounded_history.py",
            "test_bounded_runtime.py",
            "test_curiosity.py",
            "test_evolution_scheduler.py",
            "test_health_scheduler.py",
            "test_inner_loop.py",
            "test_voi_requests.py",
        ),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection and self-evaluation are not fully connected.",
    ),
    (
        "inner_model",
        "MODEL",
        ("chat_launcher", "context_limits"),
        True,
        None,
        (),
        (),
        None,
        ("test_chat_entry.py", "test_inner_model.py", "test_jarvis_daemon.py"),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "inner_runtime",
        "FEATURE",
        (
            "capabilities",
            "chat_launcher",
            "context_limits",
            "curiosity",
            "delegation_lane",
            "inner_loop",
            "inner_model",
            "inner_voice",
            "k0_tasks_runtime",
            "local_clock",
            "product_memory",
            "thought_diagnostics",
        ),
        False,
        None,
        (
            "question_state",
            "action_request",
            "context_scan",
            "model_call",
            "model_response",
            "question_generation_intent",
            "action",
            "event",
            "context_error",
            "question_rejected",
            "action_blocked",
            "outreach_reconciled",
            "thought",
            "model_error",
            "question_generation_failure",
            "action_error",
            "validation_error",
            "thought_suppressed",
            "outreach_intent",
        ),
        (),
        "socket:query=24thoughts",
        (
            "test_bounded_runtime.py",
            "test_curiosity.py",
            "test_inner_loop.py",
            "test_outreach_e2e.py",
            "test_voi_requests.py",
        ),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection and self-evaluation are not fully connected.",
    ),
    (
        "inner_voice",
        "PERSONA",
        ("capabilities", "inner_loop", "skill_loader"),
        False,
        None,
        (),
        (),
        None,
        (
            "test_chat_entry.py",
            "test_chat_launcher.py",
            "test_curiosity.py",
            "test_jarvis_daemon.py",
        ),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection and self-evaluation are not fully connected.",
    ),
    (
        "jarvis",
        "UI",
        (
            "file_task_chain",
            "global_view",
            "product_config",
            "product_home",
            "spine_cli",
            "task_api",
        ),
        True,
        None,
        (),
        (),
        "CLI:jarvis",
        ("test_jarvis_cli.py", "test_jarvis_evaluation.py"),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "jarvis_daemon",
        "FEATURE",
        ("context_limits", "daemon_wiring", "mode_flags"),
        False,
        None,
        (),
        (),
        None,
        (
            "test_bounded_wiring.py",
            "test_jarvis_daemon.py",
            "test_outreach_e2e.py",
            "test_soak_unknown.py",
        ),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection and self-evaluation are not fully connected.",
    ),
    (
        "jarvis_socket",
        "UI",
        (
            "capabilities",
            "chat_entry",
            "company_runner",
            "k1_approval_bridge",
            "secretary",
            "site_paths",
            "stream_response",
            "task_workers",
            "tool_router",
        ),
        True,
        None,
        (),
        (),
        "socket:query",
        ("test_ui_ops_self_evaluate.py",),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "jarvis_ui",
        "UI",
        ("jarvis_socket",),
        True,
        None,
        (),
        (),
        "slash:/status",
        ("test_ui_ops_self_evaluate.py",),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "k0_tasks_runtime",
        "FEATURE",
        ("jarvis", "seatbelt_sandbox"),
        True,
        None,
        ("k0_result",),
        (),
        None,
        ("test_k0_self_tasks.py",),
        "Thinking-loop seam for self-initiated K0 tasks. Constructed by the resident inner runtime/thinking loop (inner_runtime.py:2126-2128: from k0_tasks_runtime import K0TaskService). Imports jarvis.k0.tasks.errors (TaskRejected), i.e. depends on the 'jarvis' package component. Appends unseen finished results into the mind event log as RESULT_EVENT='k0_result' via store.append (k0_tasks_runtime.py:31,123,132). The service enforces no isolation or limits itself.",
    ),
    (
        "mind_sources",
        "MEMORY",
        (),
        True,
        None,
        (),
        (),
        None,
        (
            "test_probe_off_mode.py",
            "test_think_schedule.py",
            "test_health_alert.py",
            "test_cost_ledger.py",
        ),
        "Dependency-free shared identities for trusted health/cost alert producers; self_evaluate checks that both category/source pairs remain complete.",
    ),
    (
        "mind_governance",
        "FEATURE",
        ("inner_loop",),
        True,
        None,
        ("topic_shelved", "topic_shelve_rejected"),
        (),
        None,
        ("test_mind_governance.py",),
        "Read-only self-awareness seam for the resident thinking loop. Called from InnerLoop.context (inner_runtime.py) to build k0_feedback (this round's k0_intent requests with job_id/turn/round correlation, structured legal params and a minimal example from jarvis.k0.tasks.contract; results only when their job_id/turn matches, late results labelled), a 24h self-checkup (turn-traces/current.jsonl usage, mind.db thought/action/refusal/recall-timeout counts, daemon.db sense_retry backlog, shelve-capped count; the scan is cached but the delivery gate runs every round) and topic_escalations for gap/belief-ref and keyword-pair topics repeated >=20 times without a successful action, filtered before the output cap, returning expired shelves in a bounded recovery band ranked below every protected topic and announced once, and emitting at most TOPIC_VIEW_SLOTS entries. apply_shelves parks a topic for 24h only when it was actually shown to the model this round, is not a Sir request/security alert/server fault (structural ref provenance, an independent text overlap with recent Sir/alert rows, an unresolvable origin, or keywords), is not already shelved, and stays under 72h cumulative; refusals are recorded as topic_shelve_rejected. State writes are flock-guarded and atomically replaced. Never executes actions, never edits source ledgers, never reads credentials; a missing file/table renders — instead of a number.",
    ),
    (
        "k1_approval_outbox",
        "FEATURE",
        ("ceo", "company_ledger", "company_policy", "jarvis", "site_paths", "system_alerts"),
        True,
        None,
        (),
        (),
        None,
        ("test_k1_approval_outbox.py",),
        "K1 自审闸门 + 出站记账（src/jarvis/k1_approval_outbox.py）。由 JARVIS_K1_MODE 控制，缺省 off 时不参与任何路径。on/shadow 时在 K0 提交前按代码事实分三档：auto（规则放行，直接执行）/ self_review（交由独立模型复核）/ deny（规则直接拒，不调用模型）。self_review 由与提出者不同的独立模型复核；复核 approve 才执行，reject / 显式 defer / 复核失败 / 超时 / 返回非法一律 defer（fail-closed，不执行、不静默改判）。不可撤回动作先记 planned，执行后按 committed / failed / unknown 记账；unknown（如发出后无回执）不自动重做。邮件仅 FYI 知会（写 .eml 到 outbox、带 X-JARVIS-Urgency/Kind），不等回复、不阻塞执行；fyi_enabled 由 JARVIS_K1_FYI 控制（缺省开，显式 off 关）且需配置 sir_address 才会发信，否则只记账。滚动小时预算超限一律 defer 到下一窗口（不发审批、不静默停止）。shadow 为观察态：只判定记账、照旧执行（预算也只记账不拦，超限写 budget.shadow_over_quota 观测事件）。出站记录区分 queued/sent/failed 与 SMTP 接受、人工已读三档。TaskRunner 通过 approval_gate/budget_guard 注入（k0/tasks/runner.py）；历史邮件批复状态机（一次性 token、EXPIRED）代码保留、老账本仍可追溯，但产品路径已不再等待 Sir 批复，邮件批复经 k1_approval_bridge 在守护进程侧处理（mail_bridge 保持零产品依赖）。",
    ),
    (
        "k1_approval_bridge",
        "FEATURE",
        ("jarvis", "redteam_gate", "task_api", "tool_policy", "task_workers"),
        True,
        None,
        (),
        (),
        None,
        ("test_k1_approval_outbox.py", "test_sir_confirm.py", "test_sir_confirm2.py"),
        "K1 邮件批复窄桥（packaging/k1_approval_bridge.py）：JARVIS_K1_MODE=off 时直接返回 None（不改变聊天路径）；on/shadow 时把邮件渠道消息交给 jarvis.k1_approval_outbox.inbound_decision 判定，返回确认文案。邮件桥复用该模块签发一次性解除凭证；共享 receipt key 的同 uid 仍是信任边界，From 白名单不是 DKIM 身份证明。同一套一次性凭证也放行 Sir 的一行确认（放行/重做/取消 <编号>：apr-… 是执行审批门，t-… 是停在 waiting_sir 的后台任务，两个账本互不冒充）：放行 = tool_policy.approve_pending 按原参数执行一次；重做 = 先 reject 再 task_api.redo_paused_step 让下次重跑重新申请；取消 = reject + task_api.cancel 阻断后续步骤。命令行必须整行精确匹配、凭证先消费，所以同一封信重放只能得到拒绝。不自动续跑任务本身（仍需一次同参数重提交）。",
    ),
    (
        "knowledge_graph",
        "KNOWLEDGE",
        ("hypothesis_engine", "sir_profile"),
        True,
        None,
        (),
        ("fact", "hypothesis", "observation", "health_event", "behavior_pattern"),
        "socket:query=memory",
        ("test_health_scheduler.py", "test_knowledge_graph.py", "test_knowledge_graph_wal.py"),
        "Profile/hypothesis projection and daemon-owned KGProjector construction/background ticks exist. Projector is an incoming graph writer, not an import made by knowledge_graph; running projection, complete category coverage and bounded maintenance/retrieval remain unverified.",
    ),
    (
        "task_workers",
        "FEATURE",
        (
            "task_ledger",
            "steer_control",
            "delegation_lane",
            "chat_launcher",
            "cost_ledger",
            "task_api",
            "chat_entry",
            "codex_line",
            "company_ledger",
            "sandbox_backend",
            "product_config",
            "subprocess_env",
            "turn_judge",
            "redteam_gate",
            "review_lane",
            "model_roster",
            "wb_pool",
            "secretary",
            "acceptance_ledger",
            "agent_quota",
            "ceo",
            "channel_policy",
            "company_model_selection",
            "company_runner",
            "coord_ledger",
            "host_platform",
            "internal_bus",
            "internal_hold",
            "mode_flags",
            "model_alerts",
            "model_recommendations",
            "model_router",
            "priority",
            "presenter",
            "redact_util",
            "retry_policy",
            "search",
            "secretary_reads",
            "site_paths",
            "spine_cards",
            "system_alerts",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_task_workers.py", "test_sir_confirm2.py"),
        "Opt-in background pool; bwrap engine, durable revision fence and channel delivery. "
        "Every pause in waiting_sir queues exactly one Sir-notice outbox draft, deduplicated by "
        "task+revision+state_seq (so a re-run of the same pause, or a backfill pass racing the "
        "daemon, never sends a second letter); scripts/sir_notice_backfill.py is the 存量补发 "
        "entrypoint and is idempotent. Sir's one-line reply (放行/重做/取消 t-…) is applied by "
        "sir_confirm_task: 放行 delivers the already-durable attempt once and closes the pause "
        "(waiting_sir -> done), never replaying an execution the pool could not confirm; 重做 "
        "voids this attempt, closes an unknown attempt the pool refuses to replay, bumps the "
        "revision and re-queues; 取消 stops the task. The notice carries no credential and "
        "changing a task needs a registered-sender, single-use mail_bridge credential. "
        "Company steps carry a strict-bool read_only in their meta: EngineExecutor then hands "
        "the child only the read-only toolsets (web,vision -- no file/delegation/image_gen/"
        "video_gen) and WorkBuddy steps get allow_write=False, so a step that claims "
        "task_kind=read cannot write files. read_only can only be tightened by the step, never "
        "relaxed; a non-bool value is rejected before the task is written. "
        "Default workers=0; paid providers and deployment not verified.",
    ),
    (
        "company_ledger",
        "MEMORY",
        ("ceo_pin", "company_policy", "redteam_pin", "session_registry", "site_paths"),
        True,
        None,
        (),
        (),
        None,
        ("test_company_ledger.py", "test_company_runner.py"),
        "SQLite company task ledger (company.db) plus a tolerant local policy.json reader: WAL, bounded lock retries, read API for the console. Sir's raw text is never stored (tasks keep only a SHA-256 and a word-count label); plan goals and step outputs are work content and live in ceo_plan_json/steps. Tasks carry an owner token (service name/pid/start id) so two processes sharing company.db never claim or fail each other's work, and origin ids (web attempt / email Message-ID) are unique in the database. Never calls a model and never delivers anything.",
    ),
    (
        "secretary",
        "FEATURE",
        ("company_ledger", "anthropic_relay", "secretary_reads"),
        True,
        None,
        (),
        (),
        None,
        ("test_secretary.py", "test_secretary_first.py", "test_secretary_answer_v2.py"),
        "Default-off v2 adds closed read queries and short replies with JARVIS_SECRETARY_ANSWER=on; "
        "all execution/uncertainty fails closed to CEO. With the answer switch off this is the original classifier "
        "classification is entirely a model decision on the official deepseek-flash with low "
        "reasoning (thinking enabled, no temperature), no deterministic rule fast path. A strict "
        "output limiter rejects unknown kinds, non-integer difficulty, out-of-range confidence and "
        "oversize replies; any failure conservatively falls back to ceo/new_task, and a "
        "low-confidence 'no work' verdict is escalated to ceo. Uses its own line via "
        "JARVIS_SECRETARY_BASE_URL (default https://api.deepseek.com) and JARVIS_SECRETARY_KEY_FILE, "
        "not the caller's current route. task_workers.classify uses it only when "
        "JARVIS_SECRETARY_CLASSIFY=on or JARVIS_COMPANY_MODE=on and the key file is readable; with "
        "both off it stays on turn_judge with no secretary call, and with the key file missing it "
        "logs a warning and stays on turn_judge instead of switching lines. Company triage keeps "
        "its fallback to the company endpoint when unset. Never executes work.",
    ),
    (
        "secretary_reads",
        "FEATURE",
        ("approval_view", "sir_profile"),
        True,
        None,
        (),
        (),
        None,
        ("test_secretary_reads_v2.py", "test_secretary_answer_v2.py"),
        "Closed local read capability set for secretary v2: mode=ro immutable SELECTs, bounded task/timeline/memory/profile queries, clock and regular-file heartbeat. No executors or writers. Live WAL/journals fail closed, not stale success.",
    ),
    (
        "ceo",
        "FEATURE",
        (
            "anthropic_relay",
            "codex_line",
            "company_ledger",
            "company_model_selection",
            "company_policy",
            "moa_ceo",
            "model_recommendations",
            "model_roster",
            "redteam_gate",
            "redteam_pin",
            "role_alerts",
            "secretary",
            "wb_pool",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_ceo.py", "test_ceo_relay_line.py"),
        "CEO planning and acceptance only: structured plan JSON, model/effort/MoA per step, always rejects non-chat plans that omit the red team or set needs_redteam=false (policy cannot switch the red team off), rejects model/provider values outside the policy registry, and requires why_not_self / why_self. normalize_plan only fills missing defaults and never coerces types: a non-bool moa/needs_redteam (e.g. the string \"false\") is rejected by validate_plan instead of being guessed into True. Acceptance is fail-closed and identity-bound: the report's model is the model the completer was actually built with (JARVIS_COMPANY_CEO_MODEL included), never a caller-supplied expectation (review() has no model= parameter), and an untagged completer yields source=model_unbound; the receipt also carries task_sha256/results_sha256 so an old pass cannot be replayed onto new results. Missing model, timeout or invalid JSON returns verdict=error ('acceptance not done') instead of a silent pass. Acceptance sources are a whitelist (model / model_batch, the only values ceo.review writes) plus a structure check, so a callback that invents a source cannot mark a task done (in-process callback injection is an accepted risk: production wiring never exposes an accept hook). 0.95-rate injected lines stay usable as a fallback (one relay down -> another), but every plan/review that succeeded on an injected line is tagged relay_line=0.95 (line identity is decided by the key actually used: an env endpoint key file matching *-095.key, or registered with injection_tokens>0, is 0.95 even when the fallback branch ran). validate_plan allows only an explicit low-risk whitelist of task kinds (read/search/summarize/draft, side_effect=false) on a 0.95 plan and rejects everything else, including missing/unknown kinds, with relay_line_095_high_risk (re-plan on a non-injected line); a high-risk step naming an injected provider is rejected even without the tag, and the red team can never sit on an injected provider. Line identity is decided by the CONTENT fingerprint of the key actually used (constant-time digest compare against every roster route plus *095* key files; realpath for path comparison), so a 0.95 key passed via JARVIS_COMPANY_API_KEY or copied/symlinked to claude.key is still 0.95; when it cannot be checked at all (no roster, no key file, key passed directly) a 77api.top + Anthropic endpoint fails closed to 0.95, and a key_file on that endpoint only earns 1.0 when its CONTENT matches a registered direct route -- a disabled relay's key, a renamed copy whose *095* original is gone, or an unrecognised key all stay 0.95. The line marker travels with the reply (RelayedText), not in thread-local state, so a completer run through a timeout wrapper or thread pool still carries it; an unreadable marker is treated as 0.95 in plan() and in review receipts (fail closed). The text later only backs this up: boundaries are ASCII lookarounds (\\b never matched when Chinese text touches the word), Chinese high-risk verbs are included, and EVERY string field of a step is scanned breadth-first (instructions/command/nested params, not just goal/role) with no field-count or per-value length cap -- long values are scanned in overlapping segments, and a step that exceeds the total scan budget or the nesting-depth cap is refused as high risk instead of truncated and allowed. acceptance_trusted refuses a 0.95 receipt unless a same-task same-results non-Claude-family red-team pass is attached; no producer for redteam_review exists today, so a 0.95 acceptance never counts as complete (fail closed, stated here instead of pretending the channel is wired). Only anthropic_messages roster routes use the new relay path: chat_completions routes keep the old secretary completer (caller route > env endpoint) and the env endpoint is only used as a fallback when its host AND protocol match a registered route. No execution; company_runner schedules the steps.",
    ),
    (
        "moa_ceo",
        "FEATURE",
        (
            "agent_quota",
            "anthropic_relay",
            "company_ledger",
            "cost_ledger",
            "host_platform",
            "mode_flags",
            "model_roster",
            "model_router",
        ),
        True,
        None,
        (),
        (),
        None,
        (
            "test_moa_ceo.py",
            "test_moa_r4.py",
            "test_moa_r5_cost.py",
            "test_moa_r5_slots.py",
            "test_moa_r5_state.py",
            "test_moa_r6_booking.py",
            "test_moa_r6_bypass.py",
            "test_moa_r6_context.py",
            "test_moa_r6_fallback.py",
            "test_moa_r6_gate.py",
            "test_moa_r6_review.py",
            "test_moa_r7_fallback.py",
            "test_moa_r7_infra.py",
            "test_moa_r7_negative.py",
            "test_moa_selfeval.py",
        ),
        "On-demand CEO MoA library called by ceo and company_runner for plan validation and run_step; not a resident service and importing does not start model calls. Company mode remains off unless JARVIS_COMPANY_MODE=on; registration does not enable it. Selects exactly three roster references after the durable failure/difficulty gate, with company_ledger task state, cost_ledger usage receipts, bounded slot leases and model_roster/anthropic_relay routes. CEO synthesis and review remain with the caller. The owned self_evaluate hook checks pure offline invariants only; capability/mind/KG/UI/runtime acceptance remain pending.",
    ),
    (
        "company_steer",
        "FEATURE",
        ("company_ledger", "company_runner", "ceo", "task_workers", "mail_bridge"),
        True,
        None,
        (),
        (),
        None,
        (
            "test_company_steer.py",
            "test_company_steer_e2e.py",
            "test_company_steer_races.py",
            "test_company_steer_negative.py",
            "test_company_steer_rcst1.py",
            "test_company_steer_rcst2.py",
        ),
        "Company-only durable Sir steering inbox, revision-fenced step checkpoints and phase queues. "
        "Default on inside company mode; JARVIS_COMPANY_STEER=off preserves audit-only behaviour. "
        "CEO replans with the task-bound model; completed external effects never auto-replay. "
        "Cancellation and continue are matched on the service lane (not a process owner token), so "
        "they still work after a restart; cancel/continue receipts are keyed by message identity, so "
        "a replay never opens a new task; explicit task ids must belong to this service and channel. "
        "The tasks.status CHECK is widened once, with a database backup and FK checks, and is never "
        "rebuilt a second time. PlanChanged re-entry is bounded. Replan refuses to invent a relay "
        "line. Independent SQLite tables; no model calls or services start on import. "
        "self_evaluate is static metadata, not proof of live runtime acceptance.",
    ),
    (
        "company_runner",
        "FEATURE",
        (
            "blackboard",
            "ceo",
            "ceo_pin",
            "codex_line",
            "company_ledger",
            "company_model_selection",
            "company_steer",
            "conflict_check",
            "coord_ledger",
            "cost_ledger",
            "file_lease",
            "moa_ceo",
            "mode_flags",
            "model_alerts",
            "model_recommendations",
            "model_router",
            "redact_util",
            "redteam_gate",
            "redteam_pin",
            "retry_policy",
            "role_alerts",
            "secretary",
            "session_lifecycle",
            "session_registry",
            "session_router",
            "subprocess_env",
            "task_workers",
            "wb_pool",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_company_runner.py", "test_task_workers.py"),
        "Opt-in company mode (JARVIS_COMPANY_MODE=on): secretary → CEO plan → multi-step task_workers execution with per-step model/effort/MoA overrides (step tasks keep the original web/email channel) → red-team rounds → CEO acceptance → one final report. Every plan's capabilities are derived from the plan-level relay_line ONLY (never from a step's self-declared task_kind/kind/side_effect): anything that is not exactly 1.0 (including a missing marker) runs read-only, i.e. the step runner gets capabilities(read_only=True) in its context, a write/process/exec/message effect is refused with CapabilityDenied → StepFailed('step_rejected:relay_line_095_high_risk') and recorded as step_capability_denied, and the child task is submitted with read_only=True so the engine keeps only web,vision tools and WorkBuddy gets no write mode. The red-team callback defaults to a factory: when redteam_gate exposes both the company_round_review adapter and the real RedteamGate class it is used (the plan's redteam{model_id,effort} travels with the plan), otherwise the callback FAILS CLOSED (verdict=error, 'redteam_gate 未接'); a pass verdict must also carry the gate's own audit fields AND recomputable evidence: reviewed=True, review_id, effort, artifact_sha256 (recomputed by the executor over this round's plan/results with redteam_gate's artifact_digest algorithm) and findings_sha256, plus reviewer identity, untruncated, no injection signals; a missing or mismatching field is error. A pass must also name the planned red-team model (normalized compare, or a policy-registered candidate) and must NOT be one of this plan's execution models (same model or same family = self-review, rejected), and the self-reported effort must match; otherwise it is treated as un-reviewed. The executor computes the execution-model set and passes it to the gate as executor_model/executor_models. Before any step runs, every WorkBuddy step's requested model is resolved through wb_pool's measured alias table (fast-model → glm-5.3-flash): a known collision with the planned reviewer family rejects the whole plan with zero steps executed (plan_rejected), and an unresolvable alias is recorded as unknown rather than assumed independent. Each step's verified actual model is then re-checked immediately: a pool result with no explicit model_verified=True, an off-whitelist model, or a model in the reviewer's family stops every later step (side-effect steps included) and the report lists the side effects that already happened. The executor never fills in a missing redteam section: such plans fail validation and run zero steps. Both the 4-arg (task, plan, results, round) and legacy 3-arg signatures work. Plans from an injected planner go through the same ceo.normalize_plan + ceo.validate_plan before any step runs, and the executor re-checks every step (model/provider whitelist, needs_redteam, side_effect type) so one bad step stops the whole round. Red-team findings that name a step but cannot be resolved (unknown/out-of-range/empty refs) force a full redo instead of reusing checkpoints. Side-effect idempotency keys are released only when the executor definitely failed before acting (submit failure, missing task, still queued); unknown outcomes stay locked and are recorded for manual review. The same policy whitelist that gates step models is re-checked on the red-team config before any step runs, so an injected planner cannot point the red team at an unregistered model. On the default (non-injected) acceptance path the executor re-checks that CEO acceptance names a policy-registered CEO model (primary or fallback) and that task_sha256/results_sha256 match this request and this round's outputs, so an env-overridden model or a stale receipt cannot mark a task done. A red-team or acceptance that returns error/unknown fails the task with an honest 'not verified' report, never 'done'. Every delivery path (web timeline or an injected deliverer) reserves an idempotency slot before sending; a raising deliverer is recorded as delivery_failed and retried by retry_deliveries instead of being thrown into the failure handler, so one task never yields two user-visible replies. Email results are left in the ledger for mail_bridge.",
    ),
    (
        "wb_sandbox",
        "EXTERNAL",
        ("sandbox_backend",),
        True,
        None,
        (),
        (),
        None,
        ("test_wb_pool.py",),
        "bubblewrap jail for the third-party WorkBuddy CLI: an empty tmpfs root with a curated "
        "read-only whitelist (/usr, /bin, /sbin, /lib*, the /etc files node needs for DNS/users/"
        "CA, /opt/jarvis-cbc) and nothing else — /etc/jarvis (account store), /var/lib/jarvis, "
        "/opt/jarvis, /root and /home are not mounted at all. The task directory is bound "
        "read-write only when allow_write=True and read-only otherwise; the per-attempt HOME/"
        "config directory is writable; network stays shared; --unshare-pid hides the host "
        "process table so one account's CLI cannot read another's /proc/<pid>/environ. "
        "available() probes the real construct and callers must fail closed when it is false. "
        "Verified on the server with a probe CLI (account store and canary unreadable, RO task "
        "dir rejects writes with EROFS) and one real deepseek-v4.1-flash call.",
    ),
    (
        "wb_pool",
        "EXTERNAL",
        ("site_paths", "wb_sandbox"),
        True,
        None,
        (),
        (),
        None,
        ("test_wb_pool.py",),
        "WorkBuddy/CodeBuddy account pool: one official CLI subprocess per attempt inside the "
        "wb_sandbox bwrap jail (empty root + whitelist; the task dir is RO unless allow_write, "
        "so -y is a request and the mount is the enforcement; sandbox unavailable -> "
        "error_class=sandbox_unavailable, never a host run), with a "
        "per-run config/HOME directory, CODEBUDDY_AUTH_TOKEN injection and the task text fed "
        "over stdin (not argv), business-code "
        "normalisation (14018/14001/14019/14012-14014 = exhausted; 14003/HTTP 429 = rate "
        "limit), a JSON cooldown state file guarded by flock, and one non-blocking flock per "
        "account so two workers never run the same account at once (busy -> next account, or "
        "error_class=busy after a bounded wait; occupancy never writes cooldown). The cooldown "
        "is written while the account lock is still held, so the next worker's re-check sees "
        "it. Every "
        "returned/persisted text is redacted against all pool tokens (including any >=12-char "
        "prefix fragment left by truncation) plus Bearer/long-random/long-lowercase-hex "
        "shapes. Verified with fake CLIs, mutation negative controls and one real "
        "deepseek-v4.1-flash call on the server; NOT deployed to /opt/jarvis and not "
        "reachable from the production task pool until the branch is merged/released.",
    ),
    (
        "codex_line",
        "EXTERNAL",
        ("sandbox_backend", "subprocess_env", "redact_util", "site_paths"),
        True,
        None,
        (),
        (),
        None,
        ("test_codex_line.py",),
        "Codex 线路的可用性判定与执行。解析 codex exec --json 的结构化事件：失败事件含 'usage limit' 才判 exhausted；rc=0、turn.completed 且有 agent_message 才判 available；其余 unknown。官方自报的恢复时刻只记录备查，不参与判断。状态文件原子写并由文件锁保护；探测按配置节奏执行，真实任务结果也更新状态。company_runner 与 task_workers 是调用方，由各自代码导入本模块；本模块不依赖它们。systemd 单元只写进仓库、未安装；真实额度恢复过程未验证.",
    ),
    (
        "wb_refresh",
        "NOTIFY",
        ("site_paths", "wb_pool"),
        True,
        None,
        (),
        (),
        None,
        ("test_wb_refresh.py",),
        "Threshold token renewal for the WorkBuddy accounts (access<7d or refresh<20d) against "
        "/v2/plugin/auth/token/refresh, and a best-effort email when a refresh "
        "fails or the refresh token is under 10 days. Each successful refresh is persisted "
        "immediately inside the refresh lock (re-read, replace only that account, fsync file "
        "and directory, os.replace) instead of at the end of the loop, so a later stall, "
        "timeout kill or crash cannot lose a token the server already rotated; a write failure "
        "alerts and stops further refreshes. Failure text from the endpoint is reduced "
        "to a status code plus whitelisted code/message fields, redacted BEFORE truncation, so "
        "a body that echoes a token (or its truncated prefix) never reaches the report or the "
        "email. Endpoint shape comes from reading the "
        "official CLI source; the live rotation path was only dry-run in this delivery and the "
        "systemd timer was not installed on the server.",
    ),
    (
        "task_ledger",
        "FEATURE",
        ("session_registry", "site_paths"),
        True,
        None,
        (),
        (),
        None,
        ("test_task_ledger.py",),
        "Independent SQLite dialogue ledger; default shadow records inbound only. "
        "No task pool, K0 execution or external delivery. Production recovery not verified. "
        "The state machine keeps one extra edge on purpose: waiting_sir -> done exists only for "
        "Sir's mail '放行' closing a pause, so a stopped task is never finished off silently.",
    ),
    (
        "steer_control",
        "FEATURE",
        ("chat_launcher",),
        True,
        None,
        (),
        (),
        None,
        ("test_steer_control.py",),
        "ConversationWorker owns the controller; revision acceptance, dispatch and "
        "publication share its decision lock. Launcher context is per handler thread. "
        "Only ledger=on plus steer enabled changes dialogue behavior.",
    ),
    (
        "lane_supervisor",
        "FEATURE",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_dialogue_lane_selfheal.py",),
        "Supervises the dialogue and socket lane threads: restarts a dead thread and "
        "publishes lane liveness in the daemon heartbeat. Thread supervision only; it "
        "emits no user-visible answer, so no capability descriptor, mind category or KG "
        "projection is claimed.",
    ),
    (
        "library_evaluator",
        "EVOLUTION",
        ("citations", "context_limits", "inner_model", "product_config", "search"),
        True,
        None,
        (),
        (),
        None,
        ("test_library_evaluator.py",),
        "Standalone evaluator has no product instance/injection/caller; no runtime optimization loop.",
    ),
    (
        "linux_preflight",
        "OBSERVABILITY",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_linux_preflight.py", "test_linux_preflight_evaluation.py"),
        "Explicit one-shot deployment/environment/artifact inspection CLI; no resident consumer or runtime dependency. Offline evaluation is not Linux deployment, production readiness or verified server operation.",
    ),
    (
        "mcp_bridge",
        "TOOL",
        ("subprocess_env",),
        True,
        None,
        (),
        (),
        None,
        ("test_mcp_bridge.py",),
        "MCP adapter exists but no resident tool-call loop or verified configured server connection.",
    ),
    (
        "memory_distiller",
        "MEMORY",
        (
            "agent_protocol",
            "context_limits",
            "entity_extractor",
            "hypothesis_engine",
            "mode_flags",
            "model_registry",
            "product_config",
            "sir_profile",
            "task_scheduler",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_memory_distiller.py",),
        "Background distillation is present; transactional pattern upsert does not project to KG; no direct mind entry output.",
    ),
    (
        "memory_growth",
        "MEMORY",
        (),
        True,
        None,
        (),
        (),
        None,
        (
            "test_memory_growth_belief.py",
            "test_memory_growth_context.py",
            "test_memory_growth_negative_probe.py",
        ),
        "Suppression keys and handled-origin markers are derived mind tables consumed by curiosity; no KG projection, no first-person capability id and no UI of its own.",
    ),
    (
        "memory_retention",
        "MEMORY",
        ("knowledge_graph",),
        True,
        None,
        (),
        (),
        None,
        (
            "test_daemon_memory_retention.py",
            "test_memory_retention.py",
            "test_memory_retention_probe.py",
        ),
        "Seven-day bounded retention deletes mind entries plus derived projections and reuses knowledge_graph tokenisation under the projector lock; it owns no KG node, capability id or UI.",
    ),
    (
        "model_registry",
        "MODEL",
        (),
        True,
        "model_search",
        (),
        (),
        None,
        ("test_model_registry.py",),
        "model_search descriptor exists but its executor only searches/cites; it does not update ModelRegistry.",
    ),
    (
        "outreach",
        "NOTIFY",
        ("local_clock",),
        True,
        None,
        (),
        (),
        "HTTP:SSE",
        ("test_evolution_scheduler.py", "test_outreach.py", "test_outreach_intents.py"),
        "Durable queue/receipts use outreach.db; no direct mind/KG projection or resident evaluation delivery; an owned offline self_evaluate hook exists.",
    ),
    (
        "product_config",
        "EXTERNAL",
        ("model_roster", "path_guard", "site_paths", "subprocess_env"),
        True,
        None,
        (),
        (),
        None,
        (
            "test_config_launcher.py",
            "test_jarvis_cli.py",
            "test_product_config.py",
            "test_task_api.py",
        ),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "product_home",
        "FEATURE",
        (),
        True,
        None,
        (),
        (),
        None,
        (
            "test_evolution_scheduler.py",
            "test_health_scheduler.py",
            "test_jarvis_cli.py",
            "test_product_home.py",
            "test_product_home_evaluation.py",
        ),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "product_memory",
        "MEMORY",
        ("semantic_memory",),
        True,
        None,
        (),
        (),
        None,
        (
            "test_absorb_e2e2.py",
            "test_absorb_memory.py",
            "test_absorb_wire_e2e2.py",
            "test_dialogue_affect.py",
            "test_inner_loop.py",
            "test_product_memory.py",
        ),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "reflection",
        "PERSONA",
        ("chat_launcher",),
        True,
        None,
        (),
        (),
        None,
        ("test_dialogue_affect.py", "test_reflection.py"),
        "Reflections/lessons persist in reflect.db, not mind.db; no unified KG projection.",
    ),
    (
        "search",
        "TOOL",
        (),
        True,
        "web_search",
        (),
        (),
        None,
        ("test_search.py",),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "self_evolution",
        "EVOLUTION",
        (
            "capabilities",
            "capability_catalog",
            "context_limits",
            "inner_loop",
            "moa_ceo",
            "path_guard",
            "presenter",
            "search",
            "site_paths",
            "skill_loader",
            "skill_manifest",
            "skill_registry",
        ),
        True,
        None,
        (
            "evolution_research_error",
            "evolution_search",
            "evolution_review",
            "evolution_research_session",
            "evolution_notification_queued",
            "evolution_proposal_approval",
            "evolution_proposal_processed",
            "evolution_weekly_completed",
            "evolution_proposal",
        ),
        (),
        "socket:query=evolution",
        ("test_evolution_scheduler.py", "test_self_evolution.py"),
        "daemon_wiring constructs SelfEvolution and EvolutionScheduler and background ticks weekly scheduling. Proposal-only research writes mind entries; running execution, proposal approval/activation and real delivered receipts remain unverified.",
    ),
    (
        "session_resume",
        "GOAL",
        ("inner_loop", "product_home"),
        True,
        None,
        (),
        (),
        "socket:query=sessions",
        ("test_session_resume.py",),
        "daemon_wiring constructs SessionResume and explicit tools/read-only /sessions exist. Construction is not automatic checkpoint/resume scheduling or verified execution continuity.",
    ),
    (
        "shell_executor",
        "TOOL",
        ("sandbox_backend", "subprocess_env"),
        True,
        None,
        (),
        (),
        None,
        ("test_shell_executor.py",),
        "ToolRouter adapters exist but no resident model tool-call execution loop; argv execution is not an OS sandbox.",
    ),
    (
        "subprocess_env",
        "TOOL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_subprocess_env.py",),
        "Pure environment-scrubbing/redaction utility consumed by shell_executor, mcp_bridge, git_ops and tool_router; never produces Sir-facing text and performs no resident capability of its own.",
    ),
    (
        "sir_profile",
        "MEMORY",
        ("knowledge_graph", "product_home"),
        True,
        None,
        (),
        ("fact",),
        "socket:query=memory",
        ("test_knowledge_graph.py", "test_knowledge_graph_wal.py", "test_sir_profile.py"),
        "SirProfile uses sir_profile.db, not mind.db; automatic self-report extraction/think profile consumption still unverified.",
    ),
    (
        "skill_distiller",
        "SKILL",
        ("context_limits", "memory_distiller", "skill_loader", "skill_manifest", "skill_registry"),
        True,
        None,
        (),
        (),
        None,
        ("test_skill_distiller.py",),
        "Task completion hook exists, but generated skills remain inert PENDING/inactive proposals; approval/implementation/activation is not closed.",
    ),
    (
        "skill_loader",
        "SKILL",
        ("search", "skill_manifest", "skill_registry"),
        True,
        None,
        (),
        (),
        None,
        ("test_skill_loader.py",),
        "Prompt skills are loaded; task match/execute and LibraryEvaluator injection are not observed; Wiring context API does not match loader API.",
    ),
    (
        "skill_manifest",
        "SKILL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_skill_manifest.py",),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "skill_registry",
        "SKILL",
        ("skill_manifest",),
        True,
        None,
        (),
        (),
        "socket:query=skills",
        ("test_skill_registry.py",),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "skill_review",
        "SKILL",
        ("site_paths", "skill_loader", "skill_manifest", "skill_registry"),
        True,
        None,
        (),
        (),
        None,
        ("test_skill_review.py",),
        "Offline review pipeline for distilled skill proposals: static checks, independent-model review, candidate state, Hermes-reviewed promote with version+sha256, and retire that the loader then refuses. Default JARVIS_SKILL_REVIEW=shadow only records reviews and never activates; it is not yet called by the daemon's task-completion hook.",
    ),
    (
        "self_skill",
        "SKILL",
        (
            "builtin_skills",
            "self_evolution",
            "site_paths",
            "skill_loader",
            "skill_manifest",
            "skill_registry",
            "skill_review",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_self_skill.py", "test_self_skill_e2e.py"),
        "Self-written skill pipeline: draft, static check, real sandbox test, versioned install, call, "
        "runtime quarantine. Default JARVIS_SELF_SKILL=off keeps deployed behaviour unchanged; "
        "shadow records checks without installing; on installs low-risk drafts automatically. "
        "High-risk capabilities stay denied until a CEO/red-team approver is wired, and no daemon "
        "call site invokes the pipeline yet — the K0 kind skill.generate is the entry point.",
    ),
    (
        "stream_response",
        "UI",
        ("context_limits",),
        True,
        None,
        (),
        (),
        "socket:stream_chat",
        ("test_ui_ops_self_evaluate.py",),
        "Streaming protocol/UI path exists, but daemon socket construction has no stream_handler/config; defaults to stream_chat_unavailable.",
    ),
    (
        "supervisor",
        "OBSERVABILITY",
        ("supervisor_components",),
        True,
        None,
        (),
        (),
        None,
        ("test_jarvis_daemon.py", "test_supervisor.py", "test_supervisor_evaluation.py"),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "supervisor_components",
        "OBSERVABILITY",
        ("daemon_wiring",),
        True,
        None,
        (),
        (),
        None,
        ("test_supervisor.py", "test_supervisor_components_evaluation.py"),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "switch_model",
        "TOOL",
        ("path_guard", "product_config"),
        True,
        None,
        (),
        (),
        None,
        ("test_switch_model.py",),
        "One-shot engine-home migration CLI: dry-run by default, takes the existing launcher-session lock, refuses in-flight attempts and symbol links, backs up and verifies by read-back. It has no resident caller and never switches a live model by itself; the integration registry entry is declaration only.",
    ),
    (
        "task_api",
        "GOAL",
        (
            "chat_launcher",
            "context_limits",
            "product_config",
            "product_home",
            "site_paths",
            "tool_policy",
            "tool_router",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_task_api.py",),
        "Fixture-only candidate task ledger/CLI exists, not an approved execution kernel or TaskScheduler integration. A step answered awaiting_approval pauses the task at awaiting_execution_approval (later steps never run) and queues exactly one outbox draft naming the approval id; Sir answers one line 放行/重做/取消 <apr-…> through the mail ingress (k1_approval_bridge), which approves once, voids-then-re-asks, or voids-and-cancels. Nothing resumes the task by itself: a same-parameter re-submit adopts the approval outcome and never re-runs the effect.",
    ),
    (
        "task_executor",
        "GOAL",
        ("chat_launcher", "context_limits", "model_registry"),
        True,
        None,
        (),
        (),
        None,
        ("test_task_executor.py",),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "task_scheduler",
        "GOAL",
        (
            "agent_protocol",
            "critic_agent",
            "model_registry",
            "process_runner",
            "product_config",
            "task_executor",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_task_scheduler.py",),
        "TaskScheduler has no daemon/inbox driver; existing daemon task hooks are a different scheduler.",
    ),
    (
        "think_controller",
        "FEATURE",
        ("inner_loop", "knowledge_graph", "model_registry", "sir_profile", "task_executor"),
        False,
        None,
        (),
        (),
        None,
        (),
        "Wiring constructs controller, but route/execute/feedback are not invoked by the resident cognition/chat loop; answer cache is not mind.db.",
    ),
    (
        "think_plan",
        "GOAL",
        ("cost_ledger", "inner_loop", "mode_flags"),
        True,
        None,
        ("think_topic", "think_round", "think_skipped", "plan_without_action", "think_agenda_run"),
        (),
        None,
        ("test_think_plan.py",),
        "CEO 日程读取/节律/关注清单/待办/复盘接口；默认 off（JARVIS_THINK_PLAN）。off 时提示词与调度逐字节不变。真正定期调用 CEO 改写 policy.json 的调度器不在本模块；company_policy 模块由另一分支提供，这里只读 policy.json 的 think 段。证据判定是类别白名单+payload 子串，非语义；生产 on 节律未观测。",
    ),
    (
        "think_schedule",
        "GOAL",
        ("mind_governance", "mind_sources"),
        True,
        None,
        (),
        (),
        None,
        ("test_think_schedule.py", "test_think_schedule_daemon.py"),
        "Self-determined wake cadence, bounded decision parsing and shared trusted alert identities; self_evaluate checks fixed rails, and runtime mode defaults off.",
    ),
    (
        "thought_diagnostics",
        "OBSERVABILITY",
        ("product_home",),
        True,
        None,
        (),
        (),
        None,
        ("test_thought_format.py",),
        "Resident observability sink called by inner_runtime.record_rejection() on the rejected "
        "thought path. Inert unless <data root>/thought-diagnostics.flag exists; when enabled it "
        "only appends one JSON line per rejection to <data root>/rejected-thoughts.jsonl (0600, "
        "last MAX_RECORDS=200 lines kept) and the runtime never reads the log back. Every OSError/"
        "ValueError/TypeError inside the module is swallowed so diagnostics cannot fail a think "
        "round. Writes no mind categories, KG nodes or UI. Human review material only.",
    ),
    (
        "tool_router",
        "TOOL",
        (
            "capability_catalog",
            "code_search",
            "device_actions",
            "device_registry",
            "file_ops",
            "git_ops",
            "goal_tracker",
            "inner_loop",
            "mcp_bridge",
            "product_home",
            "session_resume",
            "shell_executor",
            "skill_markdown",
            "subprocess_env",
            "mode_flags",
            "tool_health",
            "tool_policy",
            "vision_input",
        ),
        True,
        None,
        ("event",),
        (),
        None,
        ("test_tool_router.py",),
        "daemon_wiring constructs ToolRouter, and audited adapters write execution events. Construction is not a resident model tool-call loop or end-to-end execution receipt; argv root restrictions are not an OS sandbox.",
    ),
    (
        "verify_avatar_web",
        "OBSERVABILITY",
        ("affect_engine", "inner_loop", "web_server"),
        True,
        None,
        (),
        (),
        None,
        ("test_ui_ops_self_evaluate.py",),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "vision",
        "SENSE",
        ("product_config",),
        True,
        None,
        (),
        (),
        None,
        ("test_vision.py",),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "vision_input",
        "SENSE",
        ("chat_entry", "inner_loop", "vision"),
        True,
        None,
        ("vision_input", "event"),
        (),
        None,
        ("test_vision_input.py",),
        "Image storage and mind event writes exist; resident tool-call loop and KG projection not connected.",
    ),
    (
        "voice",
        "SENSE",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_avatar_signals.py", "test_voice.py", "test_voice_live.py"),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "voice_credentials",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        (
            "test_voice_volcengine.py",
            "test_voice_gateway_service.py",
            "test_voice_dashscope.py",
            "test_voice_stream_tts.py",
        ),
        "Shared owner-only (0600 + uid + O_NOFOLLOW) credential/token file safety check "
        "extracted so voice_gateway/voice_dashscope/voice_stream_tts/voice_volcengine stop "
        "reimplementing it (previously three copies, with voice_volcengine missing the check "
        "entirely -- docs/reports/AUDIT_COWORK_20261023/06_voice.md VOICE-003). Failures carry a "
        "log-safe reason code (key_missing/key_file_unsafe/key_file_unreadable; symlinks, "
        "dangling or not, are unsafe). Pure stdlib "
        "utility with no mind/KG output and no resident caller of its own.",
    ),
    (
        "voice_dashscope",
        "EXTERNAL",
        ("voice_credentials", "voice_stream_tts"),
        True,
        None,
        (),
        (),
        None,
        ("test_voice_dashscope.py", "test_voice_registry_web.py"),
        "Consumed by voice_gateway's async off-loop Bailian adapter, including ASR emotion and "
        "bounded MP3 synthesis. No resident service, capability or KG projection is claimed; the "
        "owned offline self_evaluate reports declared limits only, never a live request.",
    ),
    (
        "voice_gateway",
        "SENSE",
        (
            "chat_launcher",
            "device_routing",
            "inner_loop",
            "model_group",
            "voice_credentials",
            "voice_dashscope",
            "voice_ledger",
            "voice_live",
            "voice_piper",
            "voice_port",
            "voice_sensevoice",
            "voice_speaker",
            "voice_volcengine",
            "watch_gateway",
        ),
        True,
        None,
        ("voice_user", "voice_assistant", "voice_playback"),
        (),
        "WebSocket:127.0.0.1:8765,100.64.0.1:8765",
        (
            "test_voice_gateway.py",
            "test_voice_gateway_integration.py",
            "test_voice_registry_web.py",
        ),
        "Authenticated explicit-private-address WebSocket CLI uses voice_port BRAIN sink, existing "
        "launcher/timeline, emotion-aware voice_dashscope and device_routing arbitration. "
        "VoiceLedger writes transcript/answer/TTS/playback/interrupt observations. "
        "No KG projection or first-person "
        "capability is claimed; resident startup and physical delivery remain unverified.",
    ),
    (
        "voice_ledger",
        "MEMORY",
        ("inner_loop",),
        True,
        None,
        ("voice_user", "voice_assistant", "voice_playback", "voice_interrupt"),
        (),
        None,
        ("test_voice_ledger.py", "test_voice_registry_web.py"),
        "Append-only voice observations write the existing MindStore entries; Web reads the "
        "same ledger and records playback observations. Caller metadata does not verify physical "
        "playback; gateway callback coverage, first-person capability, KG projection and resident "
        "delivery remain unverified.",
    ),
    (
        "voice_live",
        "SENSE",
        ("voice",),
        True,
        None,
        (),
        (),
        None,
        ("test_voice_live.py",),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "piper_worker",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_voice_piper.py",),
        "Resident Piper synthesis subprocess spawned by voice_piper.PiperWorkerClient, "
        "never imported by product code: it runs under the isolated piper-venv "
        "interpreter (scripts/install_piper_voice.sh), not the main .venv, and speaks "
        "only a small framed stdin/stdout protocol (no product imports, so no "
        "reads_from dependency). Its pure protocol-adjacent helpers are covered by "
        "test_voice_piper.py; the real piper-backed synthesis path is not exercised "
        "in this sandbox (no piper package installed), only a fake worker speaking "
        "the same protocol.",
    ),
    (
        "voice_piper",
        "EXTERNAL",
        ("voice_stream_tts", "voice_volcengine", "piper_worker"),
        True,
        None,
        (),
        (),
        None,
        ("test_voice_piper.py",),
        "Language-routed TTS wrapper consumed by voice_gateway: Piper's English 'Jarvis' "
        "voice (community-trained clone, provenance unclear, owner-authorized self-use "
        "only) for English replies via a resident worker subprocess (piper_worker.py, "
        "spawned in an isolated venv -- piper and onnxruntime are never installed into "
        "the main product .venv -- not a Python import but still the dependency this "
        "'reads_from' edge records), the existing Volcengine/Bailian Sisi voice for "
        "Chinese replies. Language is decided from the reply text's CJK-character "
        "density, not a real language-ID model. Piper unavailable (missing venv/model, "
        "worker crash loop) degrades silently to the Chinese voice; no resident caller, "
        "mind provenance or KG projection exists.",
    ),
    (
        "voice_port",
        "SENSE",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_voice_port.py",),
        "Duplex protocol and BRAIN sink are consumed by voice_gateway. This dependency does not "
        "verify resident startup, microphone/speaker access, physical playback, first-person "
        "capability or mind/KG projection.",
    ),
    (
        "voice_speaker",
        "SENSE",
        (),
        True,
        None,
        (),
        (),
        None,
        (),
        "Owner speaker verification (sherpa-onnx CAM++ embedding, one enrolled reference) "
        "consumed by voice_gateway before a transcribed turn is attributed to Sir. Model and "
        "reference files stay host-local and a missing file yields 'cannot tell', never a "
        "false reject. The threshold is one-session evidence, not a calibrated "
        "false-accept rate; no mind provenance, KG projection or resident caller exists, "
        "and no dedicated test file covers it yet.",
    ),
    (
        "voice_stream_tts",
        "EXTERNAL",
        ("voice_credentials",),
        True,
        None,
        (),
        (),
        None,
        ("test_voice_stream_tts.py",),
        "Bailian CosyVoice duplex WebSocket adapter: incremental text in, raw PCM16 chunks "
        "out, cancellable, exposed as voice_dashscope.tts_stream_pcm(). No gateway caller "
        "yet (devices still take the REST MP3 path), so streaming playback is not claimed.",
    ),
    (
        "voice_volcengine",
        "EXTERNAL",
        ("voice_credentials",),
        True,
        None,
        (),
        (),
        None,
        ("test_voice_volcengine.py",),
        "Volcengine seed-tts-2.0 bidirectional streaming MP3 TTS adapter consumed by "
        "voice_gateway as an alternative synthesis backend, plus the timbre_fx FFmpeg "
        "metallic-timbre post-process (VOICE-002/VOICE-003 remediation added FailoverSpeech "
        "in voice_gateway and a validated key reader in voice_credentials). Latency figures "
        "come from a single session, only MP3 chunks are returned (no duplex PCM path) and "
        "the voice id is a fixed enrollment. No resident caller, mind provenance or KG "
        "projection is provided.",
    ),
    (
        "voice_xiaoai",
        "EXTERNAL",
        ("device_routing",),
        True,
        None,
        (),
        (),
        None,
        ("test_voice_xiaoai.py", "test_voice_registry_web.py"),
        "Guarded single-LX05 cloud TTS uses device_routing's fresh home/room policy. Cloud "
        "submission is not heard confirmation; no resident caller, microphone, custom voice, "
        "mind/KG projection or first-person capability is claimed. The owned offline "
        "self_evaluate reports declared limits only.",
    ),
    (
        "web_server",
        "UI",
        (
            "avatar_stream",
            "chat_launcher",
            "company_runner",
            "context_limits",
            "global_view",
            "hosted_systems",
            "mode_flags",
            "model_group",
            "product_memory",
            "secretary_reads",
            "task_presentation",
            "task_workers",
            "turn_trace",
            "voice_gateway",
            "voice_ledger",
            "voice_web",
            "web_tasks",
            "channel_policy",
        ),
        True,
        None,
        (),
        (),
        "HTTP:loopback",
        (
            "test_avatar_stream.py",
            "test_voice_live.py",
            "test_voice_registry_web.py",
            "test_web_server.py",
            "test_web_tasks.py",
            "test_web_voice.py",
        ),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "voice_web",
        "UI",
        (
            "voice_dashscope",
            "voice_piper",
            "voice_sensevoice",
            "voice_speaker",
            "voice_volcengine",
        ),
        True,
        None,
        (),
        (),
        "HTTP:loopback /api/voice/asr,/api/voice/tts",
        ("test_voice_web.py", "test_web_voice_endpoints.py"),
        "Same-origin web speech adapter: POST /api/voice/asr (Bailian ASR with local SenseVoice fallback) and POST /api/voice/tts (whole-reply single voice: 思思 for Chinese, Piper Jarvis for English, 【中文】 subtitle split). No mind/KG write; the front end feeds recognized text into the existing /api/chat path.",
    ),
    (
        "web_tasks",
        "GOAL",
        ("file_task_chain",),
        True,
        None,
        (),
        (),
        None,
        ("test_web_tasks.py",),
        "Existing product adapter/consumer exists; unified first-person capability, mind provenance, KG projection are not fully connected; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "integration_registry",
        "OBSERVABILITY",
        ("capabilities",),
        True,
        None,
        (),
        (),
        None,
        ("test_integration_contract.py",),
        "Offline admission ledger only; no runtime persistence or resident evolution scheduler integration.",
    ),
    (
        "senses.api",
        "SENSE",
        (
            "__init__",
            "senses.base",
            "senses.health",
            "senses.location",
            "senses.activitywatch",
            "senses.browser",
            "senses.speech",
        ),
        True,
        None,
        (),
        (),
        None,
        ("senses/test_senses.py",),
        "Poll emits metadata to caller; daemon owns mind event ingestion. No source-level mind/KG or resident evaluation delivery; an owned offline hook exists.",
    ),
    (
        "senses.base",
        "SENSE",
        (),
        True,
        None,
        (),
        (),
        None,
        ("senses/test_senses.py",),
        "Source/cursor abstractions and private senses_cursor.db; not mind.db or KG.",
    ),
    (
        "senses.health",
        "SENSE",
        ("senses.base",),
        True,
        "health_record",
        (),
        (),
        None,
        ("senses/test_senses.py",),
        "Read-only health metadata source; daemon owns event ingestion; metadata is not measurements/health analytics.",
    ),
    (
        "senses.location",
        "SENSE",
        ("senses.base",),
        True,
        "location_track",
        (),
        (),
        None,
        ("senses/test_senses.py",),
        "Read-only location source; daemon owns event ingestion; no source-level graph projection.",
    ),
    (
        "senses.activitywatch",
        "SENSE",
        ("senses.base",),
        True,
        "activity_usage",
        (),
        (),
        None,
        ("senses/test_senses.py",),
        "Read-only activity metadata source; daemon owns event ingestion; no source-level graph projection.",
    ),
    (
        "senses.browser",
        "SENSE",
        ("senses.base",),
        True,
        None,
        (),
        (),
        None,
        ("senses/test_senses.py",),
        "Browser metadata source participates in polling; lacks trusted first-person capability, mind/KG output and resident evaluation delivery; an owned offline self_evaluate hook exists.",
    ),
    (
        "senses.speech",
        "SENSE",
        ("senses.base",),
        True,
        "speech_record",
        (),
        (),
        None,
        ("senses/test_senses.py",),
        "Read-only speech metadata source; daemon owns event ingestion; no source-level graph projection.",
    ),
    (
        "imessage_input",
        "SENSE",
        ("daemon_wiring",),
        True,
        None,
        (),
        (),
        None,
        ("test_imessage_input.py", "test_jarvis_daemon.py"),
        "Owned offline evaluation lives in imessage_input.py; actual mailbox/inbox ingress remains daemon_wiring._poll_imessage. The documented resource-owner dependency is not a Python import or runtime migration; this module itself does not write mind/KG, and real mailbox permissions/delivery remain unverified.",
    ),
    (
        "mcp_servers",
        "EXTERNAL",
        ("mcp_bridge",),
        True,
        None,
        (),
        (),
        None,
        ("test_integration_contract.py",),
        "Configuration boundary in mcp_bridge; explicit server registration does not prove configured server delivery or model access.",
    ),
    (
        "api_credentials",
        "EXTERNAL",
        ("product_config",),
        True,
        None,
        (),
        (),
        None,
        ("test_api_credentials.py", "test_integration_contract.py", "test_product_config.py"),
        "Credential boundary in product_config; secrets must never be mirrored into mind or KG. Audit non-secret metadata only, not yet connected.",
    ),
    (
        "mind.entries",
        "MEMORY",
        ("inner_loop",),
        True,
        None,
        ("event", "belief_score"),
        (),
        "socket:query=status",
        ("test_inner_loop.py", "test_integration_contract.py"),
        "Authoritative entries in mind.db; KG fusion from entries is not universally connected.",
    ),
    (
        "mind.belief_versions",
        "MEMORY",
        ("inner_loop",),
        True,
        None,
        (),
        (),
        "socket:query=beliefs",
        ("test_inner_loop.py", "test_integration_contract.py"),
        "belief_versions in mind.db is versioned belief state, not an entries category; no direct KG projection.",
    ),
    (
        "kg_projector",
        "KNOWLEDGE",
        ("inner_loop", "knowledge_graph", "product_home"),
        True,
        None,
        (),
        ("observation", "health_event"),
        None,
        ("test_kg_projector.py",),
        "daemon_wiring constructs KGProjector and background ticks its bounded MindStore-to-KG projection. Recorded intentions/assessments remain observations, not verified world facts; unmapped categories require explicit policy and acknowledged cursors require explicit replay. Running-daemon projection and exhaustive historical coverage are not verified.",
    ),
    (
        "replay_quota",
        "MEMORY",
        ("context_limits", "curiosity", "inner_runtime"),
        True,
        None,
        (),
        (),
        None,
        ("test_replay_quota.py", "test_recalled_aliases.py"),
        (
            "Pure fixed-quota request projection called by bound_context when two recalled "
            "rows fit; the baseline bounded allocator is the fallback for an indivisible "
            "floor. It writes no mind/KG row and calls no model. Offline paired evaluation "
            "with the current-round validator only: running-daemon effect, live delivery "
            "and semantic evidence truth remain unverified."
        ),
    ),
    (
        "context_metrics",
        "OBSERVABILITY",
        ("curiosity", "inner_runtime", "inner_voice"),
        True,
        None,
        (),
        (),
        None,
        ("test_context_metrics.py",),
        "Offline caller-supplied context/response observer uses inner_voice system and inner_runtime/curiosity validators. It does not observe live transport/cache receipts, commit mind/KG, start the daemon or prove semantic evidence truth; all resident runtime acceptance remains unverified.",
    ),
    (
        "replay_harness",
        "OBSERVABILITY",
        (
            "build_replay_set",
            "curiosity",
            "inner_loop",
            "knowledge_graph",
            "product_home",
            "product_memory",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_replay_harness.py",),
        "Offline frozen-replay evaluator over copied private snapshots; runs existing curiosity.context() and KG query as baseline. Not a resident daemon component; writes no live mind/KG and sends no model request. Scores are ledger-assertion recall, not answer correctness.",
    ),
    (
        "build_replay_set",
        "OBSERVABILITY",
        ("replay_harness",),
        True,
        None,
        (),
        (),
        None,
        ("test_replay_harness.py",),
        "One-shot deterministic replay-set builder from private backups with as_of filtering; no model question generation. Labels need independent human review; not resident runtime integration.",
    ),
    (
        "semantic_memory",
        "MEMORY",
        ("inner_loop_fts", "product_config", "product_memory"),
        True,
        None,
        (),
        (),
        None,
        ("test_semantic_memory.py", "tests/unit/test_memory_eval.py"),
        "Bailian embedding/rerank hybrid recall hooked into product_memory and inner_loop_fts "
        "search entrypoints; JARVIS_SEMANTIC_RECALL_MODE defaults off (byte-identical FTS5 "
        "results), shadow only records metrics. Chat turns reach it through the launcher's "
        "parent-side prefetch (child processes only fuse ids: no key, no network); inner "
        "loop/background paths call it directly. Budget/breaker bound cost. Live API field "
        "names remain unverified in this sandbox and every cloud failure falls back to FTS5.",
    ),
    (
        "skill_markdown",
        "SKILL",
        ("skill_manifest",),
        True,
        None,
        (),
        (),
        None,
        ("test_skill_markdown.py",),
        "SKILL.md instruction skills: import -> pending, approve -> active, index/body on demand; "
        "scripts/ are never executed. Not yet injected into the main-brain context "
        "(daemon_wiring hookup pending).",
    ),
    (
        "tool_policy",
        "TOOL",
        (
            "confirm_policy",
            "decision_inbox",
            "mode_flags",
            "product_home",
            "subprocess_env",
            "tool_router",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_tool_policy.py", "tests/test_tool_router_real.py", "tests/test_task_api_real.py"),
        "Pre-execution approval gate (Sentinel-style decision order, tool:target grants, taint, warnings-only-once) consulted by tool_router.route and task_api; ask -> awaiting_approval, deny -> denied. Owner notification is wired for the task path only: a pause queues one outbox draft (no secrets) and Sir's one-line mail reply re-enters this module through approve_pending, the same execute-once path as the CLI. No web approval panel, and a queued draft proves nothing about delivery.",
    ),
    (
        "turn_judge",
        "PERSONA",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_turn_judge.py", "test_turn_trace.py", "test_chat_launcher.py"),
        "Per-turn utterance classifier (chat/new_task/amend/cancel/status/query): deterministic "
        "rules first, then one cheap model call; failure or illegal output falls back to 'chat'. "
        "JARVIS_TURN_JUDGE=off|shadow|on, default shadow -- shadow only writes kind/confidence/"
        "source into the turn_trace judge field and never changes routing.",
    ),
    (
        "turn_trace",
        "OBSERVABILITY",
        ("product_home", "subprocess_env"),
        True,
        None,
        (),
        (),
        None,
        ("test_turn_trace.py", "test_chat_launcher.py", "test_web_server.py"),
        "Per-call record of the messages the model actually saw, written by chat_launcher from a "
        "chat_entry temp handoff, credential-checked and redacted, bounded and expiring; read-only "
        "loopback Web view apps/web/turn-trace.html. Pre-dispatch rejections and unknown outcomes "
        "are not traced.",
    ),
    (
        "cost_ledger",
        "OBSERVABILITY",
        ("mind_sources",),
        True,
        None,
        (),
        (),
        None,
        ("test_cost_ledger.py", "test_cost_gate_wiring.py"),
        "Daily CNY spend ledger + cost gate. Aggregates turn-traces, delegation usage and "
        "image/video receipts by Beijing calendar day x provider x model x purpose, priced from "
        "deploy/model-prices.yaml (unknown models use conservative defaults and are marked "
        "price_unknown, never 0). off/shadow record only; on stretches the thinking cadence at "
        ">=80% and pauses self-initiated thought/delegation/image/video at >=100% while dialogue "
        "always passes. Exposes a read-only cost-snapshot.json. Shadow enforcement is not yet "
        "observed in production.",
    ),
    (
        "voice_sensevoice",
        "SENSE",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_voice_sensevoice.py",),
        "Local SenseVoice ASR fallback when cloud ASR fails/times out, plus optional emotion/event "
        "tags; resident worker subprocess, silently disabled when the model or sherpa-onnx is "
        "missing. Real model path not exercised in this sandbox.",
    ),
    (
        "sensevoice_worker",
        "EXTERNAL",
        ("voice_sensevoice",),
        True,
        None,
        (),
        (),
        None,
        ("test_voice_sensevoice.py",),
        "Resident SenseVoice recognition subprocess spawned by voice_sensevoice; speaks a small "
        "framed stdin/stdout protocol. Only a fake worker is exercised in this sandbox.",
    ),
    (
        "device_registry",
        "FEATURE",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_device_registry.py",),
        "Private ledger of Sir's devices and the catalog capabilities reported installed on "
        "them (devices.json 0600, flock, bounded). Configuration facts only: status never "
        "proves reachability, and no real device agent exists in this sandbox.",
    ),
    (
        "capability_catalog",
        "FEATURE",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_capability_catalog.py",),
        "Heavy capabilities stay off the server and are installed on a device on demand; "
        "L2.5 items may be installed autonomously, L3 and unknown items wait for Sir. Install "
        "steps are instructions for the device agent and are unverified here; licenses flagged "
        "for owner judgement.",
    ),
    (
        "learning_ledger",
        "FEATURE",
        ("mode_flags", "product_home"),
        True,
        None,
        (),
        (),
        None,
        ("test_learning_ledger.py",),
        "Shadow ledger for JARVIS's own judgments and observations; stores only "
        "structured features and input sha256, never raw text. "
        "JARVIS_LEARNING_MODE=shadow (default) collects only; "
        "active treated as shadow until a model is approved via self_evolution. "
        "Not yet wired to the scheduler for hourly collection ticks.",
    ),
    (
        "learning_eval",
        "FEATURE",
        ("learning_ledger", "product_home"),
        True,
        None,
        (),
        (),
        None,
        ("test_learning_eval.py",),
        "Offline evaluation: compares candidate model against the rule baseline; "
        "returns insufficient_data until ≥200 labelled outcomes exist. "
        "SetFit/Chronos training stubs check for the optional dependency and "
        "return dependency_missing if absent. Activation requires Sir's approval "
        "through self_evolution; no auto-activation path exists yet.",
    ),
    (
        "entity_extractor",
        "MODEL",
        ("learning_ledger", "mode_flags"),
        True,
        None,
        (),
        (),
        None,
        ("test_entity_extractor.py",),
        "GLiNER shadow mode: extracts entities in parallel with the rule extractor and records "
        "feature deltas in the learning ledger. Off by default and never authoritative; the "
        "optional gliner/torch dependency is not installed on the server, so every run there "
        "is a logged no-op.",
    ),
    (
        "fake_device_mcp_server",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_device_e2e.py",),
        "In-repo MCP-over-stdio test double spoken to as a subprocess by test_device_e2e.py. "
        "It exists so the device bridge can be exercised without a real device agent; it is "
        "not part of the shipped runtime.",
    ),
    (
        "sandbox_backend",
        "FEATURE",
        ("mac_sandbox",),
        True,
        None,
        (),
        (),
        None,
        ("test_delegation_lane.py", "test_redteam_gate.py", "test_seatbelt_rlimit.py"),
        "The single place that answers 'which OS sandbox wraps this child' (available / wrap / "
        "is_wrapped). macOS is the only deployment platform, so Seatbelt is the backend: whole host "
        "read-only, only the named directories writable, network off unless asked. wrap() raises "
        "instead of ever handing back an unsandboxed argv.",
    ),
    (
        "mac_sandbox",
        "FEATURE",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_shell_executor.py",),
        "Seatbelt profile builder (sandbox-exec -p): whole host read-only, only the listed paths "
        "writable, optional child-side alarm for the wall clock. Fails closed when sandbox-exec is "
        "absent.",
    ),
    (
        "seatbelt_sandbox",
        "FEATURE",
        ("mac_sandbox",),
        True,
        None,
        (),
        (),
        None,
        ("test_seatbelt_rlimit.py",),
        "K0 sandbox.exec backend for macOS. Applies the ceilings Seatbelt cannot express itself "
        "(RLIMIT_AS / RLIMIT_FSIZE via a trampoline) and refuses a per-job process ceiling, because "
        "macOS counts RLIMIT_NPROC per real uid.",
    ),
    (
        "process_runner",
        "FEATURE",
        (),
        True,
        None,
        (),
        (),
        None,
        (),
        "Bounded subprocess runner: argv + timeout + output caps, so a child can never hang a lane "
        "or flood its log.",
    ),
    (
        "smtp_notify",
        "NOTIFY",
        ("site_paths",),
        True,
        None,
        (),
        (),
        None,
        ("test_smtp_notify.py",),
        "Outbound SMTP mail channel (SMTP_SSL, config at /etc/jarvis/smtp.env, 100 KiB body "
        "cap, two attempts with backoff). No product code path calls it yet: it is only "
        "reachable as a CLI, so delivery is unproven.",
    ),
    (
        "local_clock",
        "FEATURE",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_local_time_freshness.py",),
        "Shared local-clock formatting helper (Asia/Shanghai aware). Imported by "
        "inner_runtime.py:18, chat_entry.py:71 and outreach.py:34; owns no mind/KG "
        "projection and no UI. Registered as FEATURE only so the ledger accounts for an "
        "imported cross-cutting module; see report's mechanism-gap note. An owned offline "
        "self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "delegation_lane",
        "FEATURE",
        (
            "sandbox_backend",
            "subprocess_env",
            "delegation_child",
            "cost_ledger",
            "acceptance_ledger",
            "agent_quota",
            "coord_ledger",
            "mac_sandbox",
            "mode_flags",
            "redact_util",
            "retry_policy",
            "session_registry",
            "site_paths",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_delegation_lane.py",),
        "Resident DelegationService constructed by inner_runtime.py:2137 when mode!=off; "
        "each lane runs a sandboxed child via sandbox_backend.wrap with a scrubbed env "
        "(delegation_lane.py:49-50). The child it spawns is delegation_child.py, resolved "
        "as a path at delegation_lane.py:294 (subprocess edge, never an import; the child "
        "docstring says so at delegation_child.py:1-6 and test_delegation_lane.py:502-503 "
        "asserts the argv). Shipped default is shadow/off, where lane events are audited but "
        "never written to the mind (an optional mind_sink exists only when mode=on, "
        "delegation_lane.py:728-729), so no mind category or KG node is claimed here; an "
        "owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "delegation_child",
        "FEATURE",
        ("engine_entry",),
        True,
        None,
        (),
        (),
        None,
        ("test_delegation_lane.py",),
        "Headless worker spawned by delegation_lane inside the seatbelt jail "
        "(delegation_lane.py:294 resolves delegation_child.py; the child itself says it is "
        "'started by packaging/delegation_lane.py; never imported by the product'). It only "
        "forwards a prompt to hermes_cli.oneshot.run_oneshot (delegation_child.py:74-90; when the "
        "task asks for verify_vendor it first runs engine_entry.verify_vendor on its cwd) and "
        "writes result.md/usage.json/meta.json into the job dir; it owns no mind category, no "
        "KG node and no UI. Declared as a subprocess dependency of delegation_lane, not an "
        "import; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "mail_bridge",
        "EXTERNAL",
        (
            "company_ledger",
            "company_runner",
            "digest_reply",
            "k1_approval_bridge",
            "mode_flags",
            "site_paths",
            "smtp_notify",
            "spine_mail_inbound",
            "task_workers",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_contact_email.py",),
        "Standalone email bridge daemon: outbound sends loop-data/outbox/*.eml via SMTP (smtplib, mail_bridge.py:113-115) and inbound polls IMAP and asks the daemon over /run/jarvis/jarvis.sock (imaplib mail_bridge.py:189-190; sock_call mail_bridge.py:172-175). No product module imports or spawns it; it imports task_workers only to deliver background-task results into the original mail thread. It never admits company tasks itself. Explicit review-resolution commands carry a single-use domain-separated receipt-key HMAC, and the same credential is issued for Sir's one-line task confirmations (放行/重做/取消 apr-… for the execution gate and t-… for a paused background task), which are forwarded verbatim instead of being wrapped as a chat prompt; ordinary messages carry only transport facts (channel/from/message-id/subject), the daemon's K1 approval judgement runs first and jarvis_socket.company_email_admit then checks the envelope sender against the Sir address the daemon reads itself (JARVIS_SIR_EMAIL / mail_bridge's MAIL_TO) plus the connecting uid; only a 'company_task_id' in the reply turns a letter into a company task. The off-mode request payload stays byte-identical to the pre-company build. It owns no mind/KG projection; an owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "sql_bounded_write",
        "MEMORY",
        ("sql_bounded",),
        True,
        None,
        (),
        (),
        None,
        ("test_sql_bounded_write.py",),
        "Write half of the bounded-SQL pair: bounded_write retries only database-is-locked "
        "(2 attempts, 0.2s/0.5s backoff) and raises interrupted/other OperationalError "
        "unchanged, reporting one line per retry and per final failure through the caller's "
        "existing ledger hook plus a journal line on the final failure; enable_wal switches "
        "daemon.db to WAL idempotently and never fatally. Used by daemon_wiring for log, "
        "once_keys, cognitive_rounds, jobs and queue accounting. Pure library: no mind "
        "category, no KG node, no UI, no resident state of its own; post-deploy lock-reduction "
        "numbers are not verified here.",
    ),
    (
        "reflection_digest",
        "TOOL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_reflection_digest.py",),
        "Offline one-shot migration that rewrites reflections.source_digest into a verifiable "
        "digest-summary-v1 (sqlite3 rewrite with sha256 proof, reflection_digest.py:1-30). "
        "Imported only by scripts/migrate_reflection_source_digest.py and tests, never by a "
        "resident module; it writes no mind category through MindStore and no KG node. An "
        "owned offline self_evaluate hook exists but is not runtime acceptance.",
    ),
    (
        "sql_bounded",
        "MEMORY",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_bounded_wiring.py", "test_sql_bounded.py"),
        "Shared helper for idempotent SQLite reads: bounded retry (2 attempts by default), "
        "budget re-arm after OperationalError interrupted, 0.2s/0.5s backoff for database "
        "is locked, and one accounting line per retry and per final failure through the "
        "caller's existing ledger hook (Wiring.log -> daemon.db log table). Pure library: "
        "no mind category, no KG node, no UI, no resident state of its own.",
    ),
    (
        "anthropic_relay",
        "MODEL",
        ("redact_util",),
        True,
        None,
        (),
        (),
        None,
        ("test_anthropic_relay.py",),
        "Anthropic Messages（POST /v1/messages）直连与协议选择：花名册 api_mode=anthropic_messages 的线路（77api Claude）必须带 Claude Code 客户端标识头（user-agent / x-app）；头部白名单只允许这两个与 anthropic-*，类型/长度/控制字符全部校验，anthropic-version 由本模块自己写、调用方覆盖不了；回包转换成 OpenAI 形态（choices[0].message.content / usage / 实际 model）；HTTP 错误只暴露状态码与**脱敏后**的 error.type（密钥及其前后缀一律替换，非法头值异常只回报类型名）；stop_reason 为 max_tokens/refusal 等半截回包按失败处理。call_model 按 api_mode 分流，纯标准库，无网络副作用（transport 可注入，测试离线）。",
    ),
    (
        "company_policy",
        "FEATURE",
        ("ceo_pin", "host_platform", "redteam_gate", "redteam_pin"),
        True,
        None,
        (),
        (),
        None,
        ("test_company_policy.py",),
        "CEO-owned policy file under <data-root>/company/policy.json: roles/model ids and reasoning effort, MoA presets, red-team model/rounds, thinking cadence, worker concurrency, plan provider/model allowlists (providers.allow / models.allow, strict {allow: [str]} blocks that update preserves so ceo.validate_plan keeps working), three baseline guardrails. Pure library with atomic private writes and two-phase <data-root>/company/policy-audit.jsonl (pending -> replace -> committed, recoverable; a partial trailing line is isolated before the next append so records can never fuse); guardrails changes require a verifier-approved, one-time red-team receipt (HMAC gate) and the verifier is not injectable by callers (test doubles only via a private pytest-gated hook); redteam_differs_from_executor is enforced on write, on load and in role_plan against BOTH fact sources (the policy roles and the roster's active_roles, resolved to real model names, read-only from company/roster.json with a fail-closed read), and relaxing it is a deliberate CEO decision that keeps warning on every load. No resident loop, no runtime consumer wired yet (runtime_wiring pending).",
    ),
    (
        "model_roster",
        "MODEL",
        ("anthropic_relay", "company_policy", "cost_ledger", "redteam_pin", "site_paths"),
        True,
        None,
        (),
        (),
        None,
        ("test_model_roster.py", "test_roster_key_binding.py"),
        "Model roster under <data-root>/company/roster.json: relay/base_url/api_mode/key_file "
        "PATH ONLY (secret-shaped strings refused), capability tags, CNY prices, context "
        "length, sources; per-model calls/success/elapsed from turn-traces and CNY cost "
        "through cost_ledger over the same exact closed [now-days, now] window (both bounds "
        "really applied); canary propose_swap "
        "-> promote/rollback with two-phase (pending -> replace -> committed, recoverable) "
        "roster-audit.jsonl and no public unaudited write path (save() is the private, "
        "init-only _save()); swaps read company_policy first and refuse an executor on the "
        "red-team model (or the red team on an executor model), failing closed when the policy "
        "is unreadable. Independence compares the RESOLVED model name of each entry (never the "
        "entry id) across both fact sources (policy declarations/fallback and active_roles), and "
        "the same gate runs on propose_swap, promote, rollback and on add_model updates to an "
        "entry a role references; an unresolvable entry counts as a conflict. base_url with "
        "embedded credentials or a fragment is refused. key_file is a PATH ONLY and must hit "
        "the code-constant key-file/host table (api.key & 77api-*.key -> 77api.top, "
        "dashscope*.key -> dashscope.aliyuncs.com, deepseek-*.key -> api.deepseek.com) inside "
        "/etc/jarvis, https only; reads re-check realpath, symlinks, owner and 0600 perms, "
        "so a roster edit cannot turn an arbitrary readable file into another host's key. "
        "Loading is lenient for that upgrade: an entry whose key_file name is outside the "
        "binding table is marked disabled and skipped (audit record roster.entry_disabled on "
        "the initialising load/commit path; read-only queries such as model_route or "
        "relay_injection_tokens only log -- the read-only path has its own dedupe table, so it "
        "can never swallow the audit a later initialising/commit load must write -- and each "
        "per-roster dedupe keeps two digests, "
        "scripts/migrate_roster_key_files.py drops it via the audited commit path) instead of "
        "failing the whole roster; in-table names paired with the wrong host are still "
        "rejected as tampering. "
        "Pure "
        "library: active_roles is not yet consumed by the live router.",
    ),
    (
        "model_intel",
        "MODEL",
        ("company_policy", "model_roster", "site_paths"),
        True,
        None,
        (),
        (),
        None,
        ("test_model_intel.py",),
        "CEO-owned model intelligence: periodic collector + news search produce observations; "
        "scorecard() scores every JARVIS function (7 roles + vision/image_gen/video_gen/tts/asr/"
        "embedding) on normalised capability, rank, category fit, per-call price, speed, roster "
        "usage stats and availability, merges model spellings by model_key, downweights evidence "
        "older than policy.intel.freshness_days and marks single-source candidates "
        "swap-ineligible. decide() sends a compact evidence packet (structured numbers, model "
        "names, source/date, <=200-char excerpts; excerpts declared untrusted data) to the CEO "
        "model and requires strict JSON; invalid JSON, unknown evidence ids, a target outside "
        "the roster, or a single-source swap are voided. apply() takes the cycle_id of the "
        "scorecard snapshot run() persisted, re-reads that scorecard.json from disk, checks its "
        "sha256 against the append-only audit receipt, and re-scores the cycle observations the "
        "snapshot also persisted (observations.json: raw observations + roster/usage/policy "
        "inputs), requiring every field of the disk card to match that recomputation; the "
        "snapshot entry point is private and refuses to mint a receipt for a card the "
        "observations do not reproduce. apply only accepts the latest scorecard cycle (no "
        "replaying older cycles), runs the same cycle+function+target at most once, and refuses a "
        "target still within its rollback cooldown; it also rejects missing/tampered/expired/"
        "future snapshots and any supplied card whose digest differs, and only then re-runs the "
        "same swap gate as decide on the disk copy (recomputed swap_eligible, independent "
        "sources, freshness, evidence belonging to the target candidate, a fresh capability "
        "citation) before a red-team pass; future-dated evidence is rejected or never fresh, "
        "undated observations are never fresh, and a "
        "missing redteam_gate stays fail-closed to pending_review. evaluate_canaries() is decoupled from the CEO cadence (run --if-due "
        "always evaluates first; `canaries` runs it alone), only counts calls inside "
        "[change.created_at, now], filters to the canary's own model pair, refuses to attribute a "
        "new OR baseline model shared with another roster role, another canary, a media binding, "
        "a policy role/fallback declaration, the red-team gate or an MoA preset, "
        "and promotes/rolls back at policy.intel.canary_min/canary_max_hours (insufficient "
        "samples at the deadline roll back). Snapshots/latest.json "
        "are 0600 under 0700 with atomic replace, flock and append-only JSONL audit; need_keys "
        "notifications dedupe into the outreach email queue. Pure library + CLI; no resident "
        "loop, and model_intel_sources is an optional sibling module imported lazily (absent "
        "means collector=unavailable, news-only). Media functions are scored/bound for display "
        "but cannot be executed through the roster's role-only canary surface.",
    ),
    (
        "model_intel_sources",
        "TOOL",
        ("company_policy", "search"),
        True,
        None,
        (),
        (),
        None,
        ("test_model_intel_sources.py",),
        "模型情报「数据源」层：8 个来源适配器（OpenRouter 价目与上下文、Artificial Analysis 智力指数/价格/速度、"
        "SWE-bench、Aider polyglot、LiveBench、DeepSeek 官方人民币价、MiniMax 官方人民币价、search.py 新闻检索）"
        "统一产出 Observation（source/url/fetched_at/published_at/model_name/model_key/category/metric/value/unit/"
        "rank/raw_excerpt）。只取数与解析：不评分、不选模型、不写任何生产路径。抓取受 https+域名白名单、单次 5MB、"
        "20s 超时约束，单源失败只写进 source_status，不外抛。网络与新闻检索均可注入以便离线测试。"
        "纯库：无常驻循环，模型情报部门（评分/决策，model_intel）尚未接上运行时消费者，故 runtime_wiring pending。",
    ),
    (
        "upstream_watch",
        "TOOL",
        ("company_policy", "jarvis", "model_intel_sources", "site_paths"),
        True,
        None,
        (),
        (),
        None,
        ("test_upstream_watch.py",),
        "外部项目监控：JARVIS 自己盯着关注的 GitHub 库（首批 mashangshui/digital-life-core、"
        "shitoudaidi/GDDXX-Jarvis），关注表 loop-data/company/watch_repos.json 由 JARVIS 自行增删"
        "（原子写、0600、上限 50、owner/repo 严格校验）。抓取只走 api.github.com 并复用 "
        "model_intel_sources 的 https 白名单/按 IP 建连/5MB+20s 硬期限，用 ETag 条件请求 + 匿名限额预算"
        "（单轮 40 次、剩余低于 10 停手、403/429 按 Retry-After 退避）。没有新提交 = 零模型调用、零更新"
        "记录；同一个 head sha 只判一次。"
        "CEO 回执严格 JSON（adopt/watch/ignore + 价值/风险档位/license/模块/理由/要解决的问题），"
        "坏 JSON fail closed 且重试最多 3 次；adopt 只登记 devmap todo 并落一份固定模板的自研任务草稿"
        "（commit 标题只进「不可信数据」区，任务限定 selfdev 分支、不许合入/部署、不跑对方的安装/构建脚本，"
        "采纳的代码按 Sir 2026-10-30 裁决可搬进 vendor/<项目>/ 并保留署名，"
        "只在 K0 sandbox.exec 里跑：闸门 vendor_run_plan() 逐条拒（生产路径/分支/非专用沙箱账号/uid=0/gid=0/"
        "网络/宿主只读/CPU·内存·时长/构建脚本，路径先解析软链再判），唯一入口 run_vendor_tests() 在**空的受控"
        "父目录**下 mkdtemp 自建 job 目录、把工作树拷进去、以专用无特权账号在 bwrap 里跑、只删自己建的那一个，"
        "原工作树只读；该入口**尚未接进 jarvis-dev-run**，接线前搬入代码一律不得运行（fail closed），"
        "宿主侧另有技术拦截（pytest 不收集 vendor/、宿主 import vendor 直接报错、jarvis-dev-run 见到 vendor/ "
        "改动就拒跑）；"
        "动内核级操作前须备份并写交接文档）。**CEO 判 adopt 就入队**：写 "
        "company/upstream/queue/<node>.json（同 head sha 只落一次、待开工上限 20、原子写、带草稿 "
        "sha256、带来源版本/采纳理由/要解决的问题）；风险与 license 由 CEO 判断并只作记录字段写进 "
        "JSON 与任务说明，代码不拿它们当入队闸门（Sir 2026-10-30 口径），watch/ignore 不入队。"
        "队列由 next_queued()/mark_started()/mark_finished() 推进，devmap 随之 doing/done；"
        "真正跑活的是 jarvis-dev-run，接线由 Hermes 上线时做。开关 JARVIS_UPSTREAM_WATCH "
        "缺省 off（不建目录/不发请求），shadow 抓取+记录不调 CEO。纯库：无常驻循环，守护进程宿主尚未"
        "调用 run_if_due()，故 runtime_wiring pending。",
    ),
    (
        "watch_gateway",
        "EXTERNAL",
        (
            "chelaile_bus",
            "health_upload",
            "mobile_approval_bridge",
            "recording_upload",
            "ride_state",
            "shortcut_studio",
            "site_paths",
            "spend_executor",
            "spend_ledger",
            "spend_notify",
            "system_alerts",
            "watch_capabilities",
            "watch_chat_origin",
            "watch_minutes",
        ),
        True,
        None,
        (),
        (),
        None,
        (
            "test_watch_gateway.py",
            "test_mobile_approval_bridge.py",
            "test_mobile_approval_bridge_http.py",
        ),
        "Device-token reverse proxy for the Apple Watch client plus server-authoritative mobile approval routes. Owns no business data: it authenticates a paired device and forwards an allow-list to jarvis-web on 127.0.0.1:8767. Env: JARVIS_WATCH_DEVICES_FILE (0600 token ledger), JARVIS_WATCH_STATE_DIR (0700 pairing state), JARVIS_WATCH_UPSTREAM (loopback host:port), JARVIS_WATCH_BIND. Not installed in production yet; nginx fragments and the systemd unit live in deploy/ for Hermes to review and install. Hermes 07 additions: GET /v1/tasks (background task list, validated status/limit), GET /v1/devices + POST /v1/devices/{id}/revoke (served from the token ledger, never leaking token material, self-revoke refused), and health reveals gateway_version + brain_reachable only to authenticated devices.",
    ),
    (
        "company_model_selection",
        "MODEL",
        ("model_roster", "company_ledger", "model_choice", "model_intel"),
        True,
        None,
        (),
        (),
        None,
        ("test_company_model_selection.py", "test_company_ceo_pick.py"),
        "Available roster projection and audited CEO bootstrap; query paths remain read-only.",
    ),
    (
        "model_choice",
        "MODEL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_company_model_selection.py",),
        "Pure evidence/price selection helper; no runtime side effects.",
    ),
    (
        "review_lane",
        "EVOLUTION",
        (),
        True,
        None,
        (),
        (),
        None,
        (
            "test_review_lane.py",
            "test_redteam_low_regressions.py",
            "test_review_integration_evaluation.py",
            "test_task_review_parallel.py",
            "tests/unit/test_k0_review_parallel.py",
        ),
        "Process-wide 16 live review invocations; overflow waits without skipping. "
        "A 600s end-to-end deadline includes admission. Timed-out invocation threads "
        "retain slots until they exit; redteam_gate separately bounds transport threads at 40. "
        "Consumed by task_workers.BackgroundPool and src/jarvis/k0/tasks/runner.py. "
        "The K0 runner is outside this packaging registry, not the packaging/jarvis.py CLI. "
        "Owned offline self-evaluation inspects bounds only; production rollout requires separate acceptance.",
    ),
    (
        "task_presentation",
        "UI",
        ("task_workers",),
        True,
        None,
        (),
        (),
        None,
        ("test_review_integration_evaluation.py", "test_task_review_parallel.py"),
        "Read-only review phase projection consumed by web_server task list and detail handlers. "
        "Uses task_workers._review_checkpoint for current-revision completed attempts; never changes durable state. "
        "waiting_sir status_label is per reason (task_workers.waiting_label over tasks.error), "
        "so the console says why a task stopped instead of one sentence for every reason; "
        "an unknown reason code is shown verbatim. "
        "Owned offline self-evaluation does not query live task state or claim HTTP/production acceptance.",
    ),
    (
        "redteam_pin",
        "MODEL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_redteam_gate_pin.py",),
        "Owner-pinned reviewer identity and execution independence predicate.",
    ),
    (
        "coord_ledger",
        "FEATURE",
        ("ledger_base", "mode_flags"),
        True,
        None,
        (),
        (),
        None,
        ("test_coord_ledger.py",),
        "coord.db 依赖图/租约/冲突/黑板/对账底座；P4 交付，默认 off。",
    ),
    (
        "priority",
        "FEATURE",
        ("mode_flags",),
        True,
        None,
        (),
        (),
        None,
        ("test_priority.py",),
        "优先级纯打分；P4 交付，默认 off。",
    ),
    (
        "file_lease",
        "FEATURE",
        ("ledger_base", "mode_flags"),
        True,
        None,
        (),
        (),
        None,
        ("test_file_lease.py",),
        "文件与资源租约逻辑层；P4 交付，默认 off。",
    ),
    (
        "conflict_check",
        "FEATURE",
        ("ceo_judge", "coord_ledger", "light_judge", "mode_flags", "session_lifecycle"),
        True,
        None,
        (),
        (),
        None,
        ("test_conflict_check.py",),
        "跨 Session 四类冲突检测与升级（升级带上下文问 CEO，不问 Sir）；P4 交付，默认 off。",
    ),
    (
        "retry_policy",
        "FEATURE",
        ("mode_flags", "presenter"),
        True,
        None,
        (),
        (),
        None,
        ("test_retry_policy.py",),
        "统一重试与结果未知语义；P4 交付，默认 off。",
    ),
    (
        "acceptance_ledger",
        "FEATURE",
        ("ledger_base", "mode_flags"),
        True,
        None,
        (),
        (),
        None,
        ("test_acceptance_ledger.py",),
        "独立验收台账；P4 交付，默认 off。",
    ),
    (
        "blackboard",
        "FEATURE",
        ("coord_ledger", "ledger_base", "mode_flags"),
        True,
        None,
        (),
        (),
        None,
        ("test_blackboard.py",),
        "共享黑板；P4 交付，默认 off。",
    ),
    (
        "global_view",
        "FEATURE",
        ("mode_flags",),
        True,
        None,
        (),
        (),
        None,
        ("test_global_view.py",),
        "全局任务视图（只读聚合）；P4 交付，默认 off。",
    ),
    (
        "site_paths",
        "OBSERVABILITY",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_site_paths.py",),
        "Offline platform/layout metadata only; no production acceptance.",
    ),
    (
        "host_platform",
        "OBSERVABILITY",
        ("site_paths",),
        True,
        None,
        (),
        (),
        None,
        ("test_host_platform.py",),
        "Offline platform/layout metadata only; no production acceptance.",
    ),
    (
        "edge_availability",
        "OBSERVABILITY",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_edge_availability.py",),
        "Offline platform/layout metadata only; no production acceptance.",
    ),
    (
        "resource_monitor",
        "OBSERVABILITY",
        (
            "agent_quota",
            "ceo_pin",
            "coord_ledger",
            "host_platform",
            "ledger_base",
            "mode_flags",
            "model_group",
            "model_roster",
            "system_alerts",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_resource_monitor.py",),
        "资源采样与压力等级；P6 交付，默认 off。",
    ),
    (
        "agent_quota",
        "FEATURE",
        (
            "acceptance_ledger",
            "host_platform",
            "ledger_base",
            "moa_ceo",
            "mode_flags",
            "resource_monitor",
            "system_alerts",
            "task_workers",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_agent_quota.py",),
        "全局代理上限三层夹取 + AIMD + 优先级分区 + 租约计数；P6 交付，默认 off。",
    ),
    (
        "model_router",
        "MODEL",
        (
            "ceo_pin",
            "confirm_policy",
            "cost_ledger",
            "decision_inbox",
            "ledger_base",
            "light_judge",
            "mode_flags",
            "model_roster",
            "redteam_pin",
            "resource_monitor",
            "system_alerts",
        ),
        True,
        None,
        (),
        (),
        None,
        ("test_model_router.py",),
        "分层模型路由与运行中升降档；只在花名册内选，CEO/红队不参与；P6 交付，默认 off。",
    ),
    (
        "tool_health",
        "OBSERVABILITY",
        ("ledger_base", "mode_flags", "resource_monitor"),
        True,
        None,
        (),
        (),
        None,
        ("test_tool_health.py",),
        "工具健康台账与同类替代；替代仍过 tool_policy；P6 交付，默认 off。",
    ),
    (
        "alipay_browser",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        (),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "alipay_cdp",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        (),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "alipay_driver",
        "EXTERNAL",
        ("alipay_browser", "alipay_cdp", "alipay_vault"),
        True,
        None,
        (),
        (),
        None,
        ("test_alipay_driver.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "alipay_vault",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_alipay_vault.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "android_agent",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_android_agent.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "android_ui",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_android_ui.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "app_checkout",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_app_checkout.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "app_savings",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_app_savings.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "approval_reason",
        "OBSERVABILITY",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_approval_reason.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "approval_view",
        "OBSERVABILITY",
        ("redact_util", "site_paths"),
        True,
        None,
        (),
        (),
        None,
        ("test_approval_view.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "archive_baidu",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        (),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "attempt_reconcile",
        "TOOL",
        ("chat_launcher", "system_alerts", "channel_policy", "task_workers"),
        True,
        None,
        (),
        (),
        None,
        ("test_attempt_reconcile.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "ceo_pin",
        "FEATURE",
        (),
        True,
        None,
        (),
        (),
        None,
        (),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "chelaile_bus",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        (),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "coupon_daily",
        "EXTERNAL",
        ("android_ui", "coupon_runner"),
        True,
        None,
        (),
        (),
        None,
        (),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "coupon_runner",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_coupon_runner.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "cron_runner",
        "TOOL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_cron_runner.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "health_upload",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_health_upload.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "hermes_budget_bridge",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_hermes_budget_bridge.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "launcher_diagnostics",
        "TOOL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_launcher_diagnostics.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "mobile_approval_bridge",
        "EXTERNAL",
        ("approval_reason", "task_ledger", "task_workers", "tool_policy"),
        True,
        None,
        (),
        (),
        None,
        ("test_mobile_approval_bridge.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "model_alerts",
        "OBSERVABILITY",
        ("spend_notify", "system_alerts"),
        True,
        None,
        (),
        (),
        None,
        (),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "model_recommendations",
        "OBSERVABILITY",
        ("model_roster",),
        True,
        None,
        (),
        (),
        None,
        (),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "order_flow",
        "EXTERNAL",
        ("app_savings", "coupon_runner"),
        True,
        None,
        (),
        (),
        None,
        ("test_order_flow.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "path_guard",
        "TOOL",
        (),
        True,
        None,
        (),
        (),
        None,
        (),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "recording_upload",
        "EXTERNAL",
        ("archive_baidu", "light_judge", "memory_bus", "product_memory"),
        True,
        None,
        (),
        (),
        None,
        ("test_recording_upload.py", "test_recording_whitelist.py"),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "redact_util",
        "TOOL",
        ("subprocess_env",),
        True,
        None,
        (),
        (),
        None,
        ("test_redact_util.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "ride_state",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_ride_state.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "ride_tracker",
        "EXTERNAL",
        ("ride_state",),
        True,
        None,
        (),
        (),
        None,
        ("test_ride_tracker.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "role_alerts",
        "FEATURE",
        ("system_alerts",),
        True,
        None,
        (),
        (),
        None,
        (),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "shortcut_forge",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        (),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "shortcut_forge_test_interpreter",
        "TOOL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_watch_api_r10.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "shortcut_studio",
        "EXTERNAL",
        ("shortcut_forge",),
        True,
        None,
        (),
        (),
        None,
        ("test_shortcut_studio.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "spend_executor",
        "EXTERNAL",
        ("alipay_driver",),
        True,
        None,
        (),
        (),
        None,
        ("test_spend_executor.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "spend_ledger",
        "EXTERNAL",
        ("redact_util",),
        True,
        None,
        (),
        (),
        None,
        ("test_spend_ledger.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "spend_notify",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_spend_notify.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "spine_card_delivery",
        "FEATURE",
        ("spine_cards", "task_api"),
        True,
        None,
        (),
        (),
        None,
        ("tests/unit/test_spine_card_delivery.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "spine_company_backend",
        "FEATURE",
        ("company_ledger",),
        True,
        None,
        (),
        (),
        None,
        ("tests/unit/test_spine_company_backend.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "spine_delegation_backend",
        "FEATURE",
        ("delegation_lane",),
        True,
        None,
        (),
        (),
        None,
        ("tests/unit/test_spine_delegation_backend.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "spine_k0_backend",
        "FEATURE",
        ("jarvis",),
        True,
        None,
        (),
        (),
        None,
        ("tests/unit/test_spine_k0_backend.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "spine_rules",
        "FEATURE",
        ("jarvis",),
        True,
        None,
        (),
        (),
        None,
        ("tests/unit/test_spine_rules.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "spine_runtime",
        "FEATURE",
        (
            "company_runner",
            "delegation_lane",
            "jarvis",
            "k0_tasks_runtime",
            "session_registry",
            "spine_card_delivery",
            "spine_cards",
            "spine_company_backend",
            "spine_delegation_backend",
            "spine_k0_backend",
            "spine_rules",
            "spine_task_backend",
            "spine_upstream_source",
            "spine_writer",
            "upstream_watch",
        ),
        True,
        None,
        (),
        (),
        None,
        ("tests/unit/test_spine_runtime.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "spine_task_backend",
        "FEATURE",
        ("task_workers",),
        True,
        None,
        (),
        (),
        None,
        ("tests/unit/test_spine_task_backend.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "spine_upstream_source",
        "FEATURE",
        (),
        True,
        None,
        (),
        (),
        None,
        ("tests/unit/test_spine_upstream_source.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "spine_why",
        "TOOL",
        ("jarvis", "task_ledger"),
        True,
        None,
        (),
        (),
        None,
        ("tests/unit/test_spine_why.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "system_alerts",
        "FEATURE",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_system_alerts.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "watch_capabilities",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        ("test_watch_capabilities.py",),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "watch_chat_origin",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        (),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
    (
        "watch_minutes",
        "EXTERNAL",
        (),
        True,
        None,
        (),
        (),
        None,
        (),
        "A-R3-§4-3 历史欠账补登记（kind 按模块名前缀与真实 import 边粗分；边只登记源码里存在的 import）。",
    ),
)


_RESOURCE_SOURCES = {
    "k1_approval_outbox": ("src/jarvis/k1_approval_outbox.py",),
    "mcp_servers": ("mcp_bridge.py",),
    "api_credentials": ("product_config.py",),
    "mind.entries": ("inner_loop.py",),
    "mind.belief_versions": ("inner_loop.py",),
}
_TEST_OVERRIDES = {
    "evolution_scheduler": ("test_evolution_scheduler.py",),
    "reflection": ("test_reflection.py", "test_dialogue_affect.py"),
    "avatar_stream": ("test_avatar_stream.py",),
    "vision": ("test_vision.py",),
    "file_task_chain": ("test_file_task_chain.py", "test_semantic_file_chain.py"),
    "web_tasks": ("test_web_tasks.py",),
    "absorb_memory": ("test_absorb_memory.py", "test_absorb_wire_e2e2.py"),
    "product_home": ("test_product_home.py",),
    "product_config": ("test_product_config.py",),
    "tool_router": ("tests/test_tool_router_real.py",),
    "file_ops": ("tests/test_tool_router_real.py",),
}


def build_registry() -> IntegrationRegistry:
    registry = IntegrationRegistry(nonresident_orphans=NONRESIDENT_ORPHAN_WHITELIST)
    for (
        identity,
        kind,
        dependencies,
        evaluate,
        capability,
        categories,
        nodes,
        ui,
        tests,
        note,
    ) in _DECLARATIONS:
        fields = []
        if capability is None:
            fields.append("capability_id")
        if not categories:
            fields.append("writes_mind_category")
        if not nodes:
            fields.append("kg_node_types")
        tests = tuple(sorted(set(tests + _TEST_OVERRIDES.get(identity, ()))))
        if not tests:
            fields.append("tests")
        core = identity in CORE_MODULES
        if not evaluate and not core:
            fields.append("self_evaluate")
        if not dependencies and not any(identity in row[2] for row in _DECLARATIONS):
            fields.append("reads_from")
        # 每个组件无条件带 runtime_wiring 缺口：注册表是「谁依赖谁」的台账，
        # 不是「做完没有」的完成表。任何"注册表已登记=已接线"的解读都是错的。
        # 真正的完成判据看对应测试与 docs/reports/REVIEW_*.md 的证据。
        fields.append("runtime_wiring")
        sources = _RESOURCE_SOURCES.get(identity, (identity.replace(".", "/") + ".py",))
        if identity in VOICE_MODULES:
            # 语音子系统已隔离到仓库根 voice/，模块不在 packaging/ 下。
            sources = (f"voice/{identity}.py",)
        # 测试文件同理：在 packaging/ 找不到、但在 voice/tests/ 里有的，改记带前缀的路径。
        # 这样引用语音测试的非语音组件（device_routing、web_server）也能校验通过。
        packaging_root = Path(__file__).parent
        repo_root = packaging_root.parent
        tests = tuple(
            f"voice/tests/{name}"
            if not (packaging_root / name).is_file()
            and (repo_root / "voice" / "tests" / name).is_file()
            else name
            for name in tests
        )
        registry.register(
            identity,
            ComponentKind[kind],
            WiringContract(
                capability_id=capability,
                writes_mind_category=categories,
                kg_node_types=nodes,
                reads_from=dependencies,
                self_evaluate=evaluate,
                ui_entry=ui,
                tests=tests,
                ui_entry_reason=""
                if ui
                else "Internal adapter/library or no dedicated public UI; see pending_reason for runtime gaps.",
                pending=True,
                pending_reason=note,
                pending_fields=tuple(fields),
            ),
            source_paths=sources,
            core=core,
            core_reason=CORE_MODULES.get(identity, ""),
        )
    return registry


REGISTRY = build_registry()
registry = REGISTRY


def self_evaluate() -> dict[str, object]:
    return REGISTRY.self_evaluate()
