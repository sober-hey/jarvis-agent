"""Task-kind registry: what each kind may read, write, run and reach.

The registry is the single place that decides the ceilings for a kind. A
request may ask for less than the ceiling, never more; validation refuses
oversized limits instead of silently clamping them, so the ledger always shows
what the caller asked for.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# Release stages. Every new kind starts in ``shadow``: its outputs may only be
# written below ``workspace/shadow/<job_id>/``. Promotion to ``active`` is a
# reviewed change to this file, not something a task can request at runtime.
SHADOW = "shadow"
ACTIVE = "active"
RELEASE_STAGES = (SHADOW, ACTIVE)


@dataclass(frozen=True)
class KindSpec:
    """Static rules for one task kind."""

    name: str
    summary: str
    writes_files: bool
    network_capable: bool
    default_timeout_s: float
    max_timeout_s: float
    default_max_output_bytes: int
    max_output_bytes: int
    release: str = SHADOW
    # Highest privilege each kind holds; documentation/ledger only.
    effects: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if self.release not in RELEASE_STAGES:
            raise ValueError(f"unknown release stage {self.release!r}")
        if not 0 < self.default_timeout_s <= self.max_timeout_s:
            raise ValueError(f"invalid timeouts for {self.name}")
        if not 0 < self.default_max_output_bytes <= self.max_output_bytes:
            raise ValueError(f"invalid output ceilings for {self.name}")


KINDS: dict[str, KindSpec] = {
    "workspace.write": KindSpec(
        name="workspace.write",
        summary="create/overwrite/append/patch a file inside the K0 workspace, with a pre-write snapshot",
        writes_files=True,
        network_capable=False,
        default_timeout_s=30.0,
        max_timeout_s=120.0,
        default_max_output_bytes=8 * 1024 * 1024,
        max_output_bytes=8 * 1024 * 1024,
        effects=("workspace.write", "workspace.snapshot"),
    ),
    "sandbox.exec": KindSpec(
        name="sandbox.exec",
        summary="run one argv in the bubblewrap isolation backend with cwd inside the workspace",
        writes_files=True,
        network_capable=True,
        default_timeout_s=60.0,
        max_timeout_s=300.0,
        default_max_output_bytes=256 * 1024,
        max_output_bytes=1024 * 1024,
        effects=("workspace.write", "process.exec.isolated", "network.egress.optional"),
    ),
    "web.fetch": KindSpec(
        name="web.fetch",
        summary="fetch one allowlisted HTTP(S) document into the workspace",
        writes_files=True,
        network_capable=True,
        default_timeout_s=30.0,
        max_timeout_s=120.0,
        default_max_output_bytes=8 * 1024 * 1024,
        max_output_bytes=8 * 1024 * 1024,
        effects=("workspace.write", "network.egress"),
    ),
    "skill.read": KindSpec(
        name="skill.read",
        summary="read one approved markdown skill body or reference document",
        writes_files=False,
        network_capable=False,
        default_timeout_s=30.0,
        max_timeout_s=30.0,
        default_max_output_bytes=64 * 1024,
        max_output_bytes=64 * 1024,
    ),
    "device.agent": KindSpec(
        name="device.agent",
        summary="hand one instruction to the agent CLI on an allowlisted device",
        writes_files=False,
        network_capable=False,
        default_timeout_s=120.0,
        max_timeout_s=300.0,
        default_max_output_bytes=64 * 1024,
        max_output_bytes=64 * 1024,
    ),
    "device.command": KindSpec(
        name="device.command",
        summary="enqueue one allowlisted device command envelope for the relay (server side only)",
        writes_files=True,
        network_capable=False,
        default_timeout_s=30.0,
        max_timeout_s=120.0,
        default_max_output_bytes=64 * 1024,
        max_output_bytes=64 * 1024,
        effects=("workspace.write", "device.command.enqueue"),
    ),
    "device.receipt": KindSpec(
        name="device.receipt",
        summary="record a device command receipt against an existing envelope (ledger plus receipt file)",
        writes_files=True,
        network_capable=False,
        default_timeout_s=15.0,
        max_timeout_s=60.0,
        default_max_output_bytes=16 * 1024,
        max_output_bytes=16 * 1024,
        effects=("ledger.append",),
    ),
    "system.maintain": KindSpec(
        name="system.maintain",
        summary="call the fixed privileged maintenance helper and record its JSON receipt",
        writes_files=False,
        network_capable=False,
        default_timeout_s=900.0,
        max_timeout_s=3600.0,
        default_max_output_bytes=64 * 1024,
        max_output_bytes=64 * 1024,
        effects=("system.maintain",),
    ),
    "root.exec": KindSpec(
        name="root.exec",
        summary="queue one argv for the root broker, which backs up before system-level changes",
        writes_files=False,
        network_capable=False,
        # The ceiling covers a synchronous Baidu upload plus the command itself.
        default_timeout_s=1800.0,
        max_timeout_s=7200.0,
        default_max_output_bytes=64 * 1024,
        max_output_bytes=256 * 1024,
        effects=("root.exec", "root.backup.upload"),
    ),
    "skill.generate": KindSpec(
        name="skill.generate",
        summary=(
            "draft a skill, statically check it, run its own tests in the skill sandbox, "
            "then version-install it under capability grading"
        ),
        writes_files=True,
        network_capable=False,
        default_timeout_s=120.0,
        max_timeout_s=300.0,
        default_max_output_bytes=256 * 1024,
        max_output_bytes=1024 * 1024,
        effects=("skill.install", "workspace.write"),
    ),
}


def get_kind(name: str) -> KindSpec:
    """Return the spec for ``name`` or raise KeyError-free ValueError."""

    spec = KINDS.get(name)
    if spec is None:
        raise ValueError(f"unknown task kind {name!r}")
    return spec


def shadow_only_kinds() -> tuple[str, ...]:
    return tuple(name for name, spec in KINDS.items() if spec.release == SHADOW)
