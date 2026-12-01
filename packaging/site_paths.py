"""Host filesystem layout. JARVIS_HOME remains the engine's own home.

No directory is created at import. Without JARVIS_BASE every legacy path is
returned verbatim. Explicit per-feature overrides continue to win at callers.
"""
from __future__ import annotations

import os
from pathlib import Path
from collections.abc import Mapping

# Longest-prefix matching preserves distinct jarvis-watch/dev/egress roots.
_LAYOUT = (
    ("/var/lib/jarvis-watch", "data-watch"),
    ("/var/lib/jarvisdev", "data-dev"),
    ("/var/lib/jarvis-browser", "data-browser"),
    ("/var/lib/jarvis-egress", "data-egress"),
    ("/var/lib/jarvis", "data"),
    ("/etc/jarvis-egress", "etc/jarvis-egress"),
    ("/etc/jarvis", "etc/jarvis"),
    ("/opt/jarvis-dev", "code-dev"),
    ("/opt/jarvis-cbc", "code-cbc"),
    ("/opt/jarvis", "code"),
    ("/srv/jarvis-k0-scratch.git", "repos/jarvis-k0-scratch.git"),
    ("/srv/jarvis.git", "repos/jarvis.git"),
    ("/srv/jarvis-archive", "data/archive"),
    ("/run/jarvis-watch", "run/watch-gateway"),
    ("/run/jarvis-root-exec", "run/root-exec"),
    ("/run/jarvis-sysmaint", "run/sysmaint"),
    ("/run/jarvis", "run"),
    ("/usr/local/etc/jarvis-k0", "etc/jarvis-k0"),
    ("/usr/local/libexec", "bin"),
    ("/usr/local/sbin", "bin"),
    ("/var/tmp", "run/tmp"),
    ("/tmp/jarvis.sock", "run/jarvis.sock"),
)


def site_path(legacy: str, environ: Mapping[str, str] | None = None) -> str:
    """Map an absolute server path, not arbitrary substrings or shell commands."""
    env = os.environ if environ is None else environ
    base = env.get("JARVIS_BASE", "")
    if not base:
        return legacy
    root = Path(base).expanduser()
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError("JARVIS_BASE must be an absolute, traversal-free directory")
    if legacy == "/usr/bin/python3.11":
        return str(root / "code/.venv/bin/python")
    for prefix, relative in _LAYOUT:
        if legacy == prefix or legacy.startswith(prefix + "/"):
            return str(root / relative) + legacy[len(prefix):]
    return legacy


DATA_ROOT = Path(site_path("/var/lib/jarvis"))
ETC_ROOT = Path(site_path("/etc/jarvis"))
CODE_ROOT = Path(site_path("/opt/jarvis"))
WATCH_ROOT = Path(site_path("/var/lib/jarvis-watch"))
DEV_ROOT = Path(site_path("/var/lib/jarvisdev"))
RUN_ROOT = Path(site_path("/run/jarvis"))


def self_evaluate() -> dict[str, object]:
    return {"ok": site_path("/var/lib/jarvis", {}) == "/var/lib/jarvis",
            "scope": "layout_only", "reads_from": ("environment.JARVIS_BASE",),
            "creates_directories": False}
