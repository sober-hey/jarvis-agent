"""Runtime skill loading, capability-gated APIs and OS-enforced worker sandbox.

Untrusted skill modules run in separate macOS Seatbelt processes. Other platforms
fail closed instead of claiming Python-level restrictions are a security sandbox.
"""

from __future__ import annotations

import ctypes
import functools
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from queue import Empty, Queue
from types import MappingProxyType
from urllib.parse import urlsplit

if __package__:
    from .skill_manifest import SkillCapability, SkillManifest, compare, validate_name
    from .skill_registry import SkillRegistry
else:
    from skill_manifest import SkillCapability, SkillManifest, compare, validate_name
    from skill_registry import SkillRegistry

RUNTIME_ENABLED = True
_log = logging.getLogger(__name__)


class SkillApprovalRequired(PermissionError):
    """A skill version has no Hermes/operator approval recorded in the registry.

    Approval lives in exactly one place: self_evolution.approve_proposal ->
    apply_proposal, which registers the exact reviewed bytes. Disk presence alone
    (a dropped directory, a downloaded archive) never activates code.
    """


def self_evaluate() -> dict[str, object]:
    """Public implementation metadata, never a scan of installed/private skills."""
    return {
        "module": "skill_loader",
        "domain": "runtime skill discovery loading capability dispatch and process sandboxing",
        "current_version": "manifest-driven loader with OS-sandboxed workers (macOS Seatbelt or Linux bubblewrap+seccomp) and allowlisted parent APIs",
        "known_limitations": [
            "Execution fails closed without macOS Seatbelt or Linux bubblewrap; the Linux process filter is x86_64 only.",
            "load activates only the registry-approved version; unapproved on-disk versions "
            "are ignored with a warning and need operator cleanup.",
            "install_from_url never downloads or activates; external packages must go "
            "through self_evolution Hermes approval.",
            "Manifest checksums validate metadata consistency, not skill.py implementation bytes or authorship.",
            "Both sandbox backends allow default reads; neither is a confidential-data read allowlist.",
            "Every worker gets the whitelisted environment and a private, writable tmp by default; "
            "an isolated worker whose capabilities do not include FILE_WRITE gets the single-file "
            "RLIMIT_FSIZE cap WORKER_TMP_FSIZE_BYTES from provenance recorded in the registry, but "
            "the tmp's total size is never capped (bwrap 0.4.0 has no --size). A FILE_WRITE worker "
            "gets no RLIMIT_FSIZE because the limit is process-wide and would shrink writes the "
            "skill was granted, and a skill registered without the SELF_WRITTEN stamp (installed "
            "through self_evolution, not the self-skill pipeline) is uncapped too; that ordinary "
            "install path refuses new Python skills until the total cap exists "
            "(WORKER_TMP_TOTAL_CAPPED). Only (name, implementation sha256) pairs the embedding "
            "deployment passes in trusted_skills inherit the host environment.",
            "BUILTIN_SKILLS is empty, so nothing is trusted today; the checksum compare and the "
            "worker launch read skill.py as two separate reads (TOCTOU). Any non-empty entry must "
            "be preceded by a single-read load path (SELF_SKILL.md §12).",
        ],
        "improvement_directions": [
            "Offer a staging-to-proposal path for external packages that reuses the "
            "Hermes approval gate.",
            "Add separate implementation integrity verification and explicit trusted package provenance.",
            "Test a least-privilege read policy and equivalent fail-closed sandbox backends on other platforms.",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
    }


class SkillExecutionError(RuntimeError):
    """A worker or its API call failed."""


def _quote(path: Path) -> str:
    return '"' + str(path.resolve()).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _profile(
    skill_dir: Path,
    sandbox_dir: Path,
    caps: set[SkillCapability],
    tmp_dir: Path | None = None,
) -> str:
    lines = [
        "(version 1)",
        "(allow default)",
        "(deny file-write*)",
        "(deny network*)",
        "(deny process-exec)",
        "(deny process-fork)",
    ]
    if SkillCapability.FILE_WRITE in caps:
        lines.append(f"(allow file-write* (subpath {_quote(sandbox_dir)}))")
    if tmp_dir is not None:
        # The private temp dir is writable even for READ_ONLY: tempfile needs a
        # scratch dir, and it grants no write access to anything else.
        lines.append(f"(allow file-write* (subpath {_quote(tmp_dir)}))")
    if SkillCapability.NETWORK in caps:
        lines += ["(allow network-outbound)", "(allow network-inbound)"]
    if SkillCapability.PROCESS_EXEC in caps:
        lines += ["(allow process-exec)", "(allow process-fork)"]
    lines.append(f"(allow file-read* (subpath {_quote(skill_dir)}))")
    return "\n".join(lines)


# Isolation is the default for every worker; only a deployment-trusted builtin
# inherits the host environment.  ``tags`` live in manifest.json, which is
# skill-authored data, so they can withdraw trust but never grant it: the
# installer stamps SELF_WRITTEN on every draft it installs, and a manifest that
# lost the tag is still isolated.  Trust comes from ``trusted_skills``, a
# name -> implementation_sha256 mapping supplied by the embedding deployment
# (``builtin_skills.BUILTIN_SKILLS``, shipped with the code), which no draft can
# write.  A name alone never grants it: the loader hashes the ``skill.py`` bytes
# it is about to launch and compares them with the listed digest, so replacing
# a trusted skill's implementation falls back to isolation.  self_skill also
# refuses to install a draft whose name is in that mapping.
SELF_WRITTEN_TAG = "SELF_WRITTEN"
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")

# Isolated workers get a whitelist, never a copy of the host environment:
# the JARVIS process holds model-provider keys and service tokens, and a
# READ_ONLY skill can read os.environ and hand the values back in its return
# value or in a test assertion message (the receipt goes to the model).
_ENV_PASSTHROUGH = frozenset({"PATH", "LANG", "TZ"})
_ENV_PASSTHROUGH_PREFIXES = ("LC_",)
_ENV_FIXED = {
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONNOUSERSITE": "1",
    "PYTHONUNBUFFERED": "1",
    "PYTHONPATH": "",
}
_SECRET_NAME_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL")


def _private_worker_env(sandbox_dir: Path, tmp_dir: Path) -> dict[str, str]:
    """Environment for an isolated skill worker: allowlist only.

    Kept: the PATH/locale variables a Python process actually needs.  Rewritten:
    HOME (the skill's own sandbox), the four temp variables (its private dir) and
    the sandbox root the verification harness uses for its read guard.  Dropped:
    everything else, which includes every provider key and token in the JARVIS
    environment.  PYTHON* is pinned because the worker runs with ``-I`` and a
    future change to that flag must not reopen the door.
    """
    env = {
        name: value
        for name, value in os.environ.items()
        if name in _ENV_PASSTHROUGH or name.startswith(_ENV_PASSTHROUGH_PREFIXES)
    }
    env["HOME"] = str(sandbox_dir)
    for key in ("TMPDIR", "TMP", "TEMP", "JARVIS_SKILL_TMPDIR"):
        env[key] = str(tmp_dir)
    env["JARVIS_SKILL_SANDBOX"] = str(sandbox_dir)
    env.update(_ENV_FIXED)
    # Belt and braces: nothing whose name smells like a credential survives, even
    # if a future allowlist entry is spelled badly.
    return {
        name: value
        for name, value in env.items()
        if not any(marker in name.upper() for marker in _SECRET_NAME_MARKERS)
    }


def _ensure_private_dir(parent: Path, name: str) -> Path:
    """Return ``parent/name`` as a 0700 directory, without following symlinks.

    ``os.mkdir`` runs relative to a directory fd and the follow-up ``os.open``
    uses ``O_NOFOLLOW`` plus ``fchmod`` on the resulting fd, so a symlink planted
    at ``name`` can neither redirect the permission fix at a host path nor be
    silently accepted as the sandbox itself.
    """
    base = Path(parent)
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(base, 0o700)
    parent_fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        try:
            fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        except OSError as exc:
            raise RuntimeError(
                f"skill sandbox dir {name!r} must be a real directory, not a symlink or file"
            ) from exc
    finally:
        os.close(parent_fd)
    try:
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    return base / name


def _remove_tree(path: Path) -> None:
    """Best-effort removal of a directory we created; never follows a symlink."""
    try:
        if path.is_symlink() or not path.exists():
            return
        shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass


# The process applies Seatbelt before importing the skill. Parent runs the worker
# with a narrowly configured profile via DYLD_INSERT_LIBRARIES-independent
# bootstrap; sandbox_init is called before dynamic skill import.
class _ApiProxy:
    def __init__(self, send: Callable[..., object], prefix: str = ""):
        self._send, self._prefix = send, prefix

    def __getattr__(self, name: str) -> _ApiProxy:
        method = f"{self._prefix}.{name}" if self._prefix else name
        return _ApiProxy(self._send, method)

    def __call__(self, *args: object, **kwargs: object) -> object:
        return self._send(self._prefix, *args, **kwargs)


_SEATBELT_PRELUDE = r"""import ctypes, importlib.util, json, os, sys
path, profile = sys.argv[1:3]
lib=ctypes.CDLL('/usr/lib/libsandbox.dylib')
lib.sandbox_init.argtypes=[ctypes.c_char_p,ctypes.c_uint64,ctypes.POINTER(ctypes.c_char_p)]
err=ctypes.c_char_p()
if lib.sandbox_init(profile.encode(),0,ctypes.byref(err)) != 0:
 print(json.dumps({'type':'fatal','error':'sandbox initialization failed'}),flush=True);sys.exit(70)
# rss11: the per-file tmp cap is RLIMIT_FSIZE, which is not something a Seatbelt
# profile can express -- the profile only decides *which paths* are writable.
# The limit arrives as argv[3] and is applied here, before the skill is
# imported, exactly like the Linux prelude does with policy['fsize_bytes'].
if len(sys.argv) > 3:
 try:
  import resource, signal
  signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
  _limit=int(sys.argv[3])
  resource.setrlimit(resource.RLIMIT_FSIZE,(_limit,_limit))
 except BaseException as exc:
  print(json.dumps({'type':'fatal','error':'sandbox initialization failed: '+type(exc).__name__}),flush=True);sys.exit(70)
"""
# Shared by both backends; each prelude defines ``path`` and applies its policy
# before the skill module is imported.
_WORKER_BODY = r"""spec=importlib.util.spec_from_file_location('_jarvis_skill',path)
module=importlib.util.module_from_spec(spec);sys.modules[spec.name]=module
class Api:
 def __init__(self,name): self.name=name
 def __getattr__(self, name): return Api(self.name+'.'+name)
 def __call__(self,*args,**kwargs):
  print(json.dumps({'type':'api','id':current[0],'method':self.name,'args':args,'kwargs':kwargs},ensure_ascii=False,default=str),flush=True)
  response=json.loads(sys.stdin.readline())
  if response.get('error'): raise PermissionError(response['error'])
  return response.get('value')
class Context:
 def __getattr__(self,name): return Api(name)
current=['']
try:
 spec.loader.exec_module(module);module.context=Context()
 if callable(getattr(module,'setup',None)): module.setup()
 print(json.dumps({'type':'ready'}),flush=True)
 for line in sys.stdin:
  try:
   request=json.loads(line);current[0]=request['id']; action=request['action']
   if action=='__shutdown__': break
   fn=getattr(module,action,None)
   if not callable(fn): raise AttributeError('skill function not found')
   result=fn(*request.get('args',[]),**request.get('kwargs',{}))
   print(json.dumps({'type':'result','id':current[0],'value':result},ensure_ascii=False,default=str),flush=True)
  except BaseException as exc:
   print(json.dumps({'type':'result','id':current[0],'error':type(exc).__name__+': '+str(exc)},ensure_ascii=False),flush=True)
except BaseException as exc:
 print(json.dumps({'type':'fatal','error':type(exc).__name__+': '+str(exc)},ensure_ascii=False),flush=True)
"""


_WORKER = _SEATBELT_PRELUDE + _WORKER_BODY

# Cap on one file a worker may write into its private tmp.  The server's bwrap
# is 0.4.0 and rejects ``--size`` ("bwrap: Unknown option --size"), so a sized
# tmpfs mount is unavailable and the cap is enforced with RLIMIT_FSIZE in the
# worker prelude instead -- both preludes: bwrap reads it from the policy JSON,
# Seatbelt from argv (rss11; a Seatbelt profile can only decide which paths are
# writable).  RLIMIT_FSIZE is per file, not per directory: the total bytes a
# long-lived worker parks in its tmp stay uncapped, and the policy handed to
# the worker states that limitation verbatim so the launch arguments never
# overclaim.
WORKER_TMP_FSIZE_BYTES = 16 * 1024 * 1024
WORKER_TMP_FSIZE_SCOPE = (
    "per-file RLIMIT_FSIZE only; total tmp bytes are NOT capped "
    "(bwrap 0.4.0 has no --size, so no sized tmpfs)"
)

# Still open: nothing bounds the *total* bytes a worker may park in its private
# tmp (WORKER_TMP_FSIZE_SCOPE says so at every launch).  Hermes's adjudication is
# quoted verbatim in the prerequisite below: the total must be capped before
# the first Python skill is installed.  The ordinary install path
# (self_evolution.apply_proposal, skill_review promote) refuses while this is false; lifting it means
# fixing the total, not flipping the flag on its own.
WORKER_TMP_TOTAL_CAPPED = False
WORKER_TMP_TOTAL_PREREQUISITE = "装第一个 Python 技能前必须解决 tmp 总量上限"
# Backends whose worker can carry the per-file cap: bwrap through the policy
# JSON, Seatbelt through argv (its profile cannot express an rlimit).  A new
# backend is refused for private-tmp workers until it is listed here.
FSIZE_BACKENDS = frozenset({"bwrap", "seatbelt"})


def self_skill_mode(environ: Mapping[str, str] | None = None) -> str:
    """``JARVIS_SELF_SKILL`` as the loader sees it: unset means ``off``.

    Same three values ``self_skill`` uses; an unknown value is not trusted as
    an opt-in, so it keeps the shipped behaviour.
    """
    source = os.environ if environ is None else environ
    value = str(source.get("JARVIS_SELF_SKILL", "")).strip().lower()
    return value if value in ("off", "shadow", "on") else "off"


def _worker_fsize_cap(
    caps: set[SkillCapability], tmp_dir: Path | None, *, tags: Iterable[str]
) -> int | None:
    """Per-file RLIMIT_FSIZE to hand a worker, or ``None`` for no cap at all.

    The decision follows the provenance the installer recorded, not the
    deployment-wide ``JARVIS_SELF_SKILL`` switch: a SELF_WRITTEN skill keeps
    the 16 MiB per-file limit whether that switch is ``off``, ``shadow`` or
    ``on``.

    ``tags`` has no default.  A caller that cannot say where the skill came
    from must fail at the call, not silently hand out an uncapped worker; the
    one production caller reads the tags from the registry record for this
    exact version (``SkillLoader._approved_tags``).  A registry record without
    the stamp is a skill installed by the ordinary self_evolution path, which
    does not stamp; it is uncapped as well, and that path refuses new Python
    skills until the tmp total cap exists (``WORKER_TMP_TOTAL_CAPPED``), so the
    uncapped class cannot grow.

    RLIMIT_FSIZE is per process, not per path: it also covers the sandbox dir
    a FILE_WRITE skill was approved to write, so capping a FILE_WRITE worker
    would silently shrink writes it legitimately owns.  Those workers stay
    uncapped.
    """
    if tmp_dir is None:
        return None
    if SELF_WRITTEN_TAG not in tags:
        return None
    if SkillCapability.FILE_WRITE in caps:
        return None
    return WORKER_TMP_FSIZE_BYTES


def _worker_policy(
    caps: set[SkillCapability], tmp_dir: Path | None, *, tags: Iterable[str]
) -> dict[str, object]:
    """Worker policy for the Linux prelude; fsize keys exist only when capped.

    ``fsize_scope`` describes what ``fsize_bytes`` does and means nothing on
    its own, so an uncapped worker does not receive it: a caller must never
    read a bare scope note as evidence that a limit is in force.
    """
    policy: dict[str, object] = {"deny_process": SkillCapability.PROCESS_EXEC not in caps}
    fsize_bytes = _worker_fsize_cap(caps, tmp_dir, tags=tags)
    if fsize_bytes is not None:
        policy["fsize_bytes"] = fsize_bytes
        policy["fsize_scope"] = WORKER_TMP_FSIZE_SCOPE
    return policy


def _tmp_cap_refusal(tmp_dir: Path | None, tags: Iterable[str], backend: str) -> str:
    """Refuse a worker that would have no tmp bound; ``""`` means it may run.

    Two bounds exist for a worker's private tmp: the per-file ``RLIMIT_FSIZE``
    (``_worker_fsize_cap``) and the total cap (``WORKER_TMP_TOTAL_CAPPED``).
    rss10 refused only *unstamped* skills and assumed the per-file cap was
    always delivered, but only the Linux prelude ever received it: a stamped
    skill on the seatbelt backend ran with neither bound (rss11).  Both parts
    are answered here.  The seatbelt worker now applies the same limit from
    its argv, so a backend that can express it does; a backend that cannot is
    refused outright instead of running uncapped.

    ``tmp_dir is None`` is a deployment-trusted builtin in its own directory,
    not a self-installed package; that path is unchanged and always allowed.
    """
    if tmp_dir is None:
        return ""
    if WORKER_TMP_TOTAL_CAPPED:
        return ""
    if backend not in FSIZE_BACKENDS:
        return (
            f"worker on {backend or 'unknown'!r} cannot carry the per-file tmp "
            f"cap; {WORKER_TMP_TOTAL_PREREQUISITE}"
        )
    if SELF_WRITTEN_TAG not in tuple(tags):
        return f"skill has no SELF_WRITTEN stamp; {WORKER_TMP_TOTAL_PREREQUISITE}"
    return ""


class SkillLoader:
    """Scan/load installed skill packages, match triggers, discover and install.

    Runtime paths are ``root/<name>/<version>/{manifest.json,skill.py}``.
    The SQLite registry decides which version is active. Capability policy is
    enforced by Seatbelt (macOS) or bubblewrap+seccomp (Linux) plus a
    capability-filtered parent API dispatcher.
    """

    @staticmethod
    def self_evaluate() -> dict[str, object]:
        """Expose the same metadata without constructing a loader or opening paths."""
        return self_evaluate()

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        registry: SkillRegistry | None = None,
        context: object = None,
        logger: Callable[..., object] | None = None,
        search_fn: Callable[..., object] | None = None,
        evaluator: object = None,
        timeout: float = 60.0,
        trusted_skills: Mapping[str, str] | None = None,
    ):
        self.root = Path(root or Path.home() / ".jarvis" / "skills").expanduser().resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        # Provenance that skill content cannot write: (name, sha256 of the exact
        # skill.py bytes) pairs baked into the deployment.  Everything else --
        # including a self-written manifest with its tags stripped -- runs
        # isolated with the whitelist environment.  A name alone is not trust.
        chosen: dict[str, str] = {}
        for name, expected in dict(trusted_skills or {}).items():
            validate_name(name)
            if not isinstance(expected, str) or not _SHA256_HEX.fullmatch(expected):
                raise ValueError(
                    f"trusted skill {name!r} must map to a lowercase 64-hex sha256 of its skill.py"
                )
            chosen[name] = expected
        self._trusted_skills: Mapping[str, str] = MappingProxyType(chosen)
        self.sandbox_root = Path.home() / ".jarvis" / "sandbox"
        self.sandbox_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.sandbox_root, 0o700)
        self.registry = registry or SkillRegistry()
        self._owns_registry = registry is None
        self.context, self._logger = context, logger
        self.search_fn, self.evaluator = search_fn, evaluator
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.timeout = timeout
        self._workers: dict[str, subprocess.Popen[str]] = {}
        self._outputs: dict[str, Queue[str]] = {}
        self._manifests: dict[str, SkillManifest] = {}
        self._tmp_dirs: dict[str, Path] = {}
        self._lock = threading.RLock()
        self._sandbox_backend = ""
        if sys.platform == "darwin":
            try:
                ctypes.CDLL("/usr/lib/libsandbox.dylib")
                self._sandbox_backend = "seatbelt"
            except OSError:
                pass
        self._sandbox_available = bool(self._sandbox_backend)

    def _directory(self, name: str, version: str) -> Path:
        validate_name(name)
        path = self.root / name / version
        if path.is_symlink() or not path.resolve().is_relative_to(self.root):
            raise ValueError("skill directory escapes root or is a symlink")
        return path

    def _read(self, directory: Path) -> SkillManifest:
        mp = directory / "manifest.json"
        cp = directory / "skill.py"
        for path in (mp, cp):
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"{path.name} must be a regular file")
        manifest = SkillManifest.from_dict(
            json.loads(mp.read_text(encoding="utf-8")), require_checksum=True
        )
        if manifest.name not in (directory.name, directory.parent.name):
            raise ValueError("manifest name/path mismatch")
        if manifest.implementation_sha256:
            actual = hashlib.sha256(cp.read_bytes()).hexdigest()
            if not hmac.compare_digest(actual, manifest.implementation_sha256):
                _log.error(
                    "skill_implementation_sha256_mismatch name=%s expected=%s actual=%s",
                    manifest.name,
                    manifest.implementation_sha256[:12],
                    actual[:12],
                )
                raise ValueError(
                    f"skill {manifest.name!r}: skill.py sha256 does not match "
                    f"implementation_sha256 in manifest; refusing to load"
                )
        return manifest

    def scan_versions(self) -> dict[str, list[SkillManifest]]:
        """Every on-disk manifest per skill name, deterministically ordered.

        Directories are visited in sorted order and each name's versions are
        sorted by strict SemVer (ties by path), so the result never depends on
        filesystem iteration order. Discovery only: nothing is registered.
        """
        found: dict[str, list[tuple[SkillManifest, str]]] = {}
        for skill_dir in sorted(self.root.iterdir()):
            if not skill_dir.is_dir() or skill_dir.is_symlink():
                continue
            if (skill_dir / "manifest.json").exists():
                item = self._read(skill_dir)
                found.setdefault(item.name, []).append((item, str(skill_dir)))
            else:
                for version_dir in sorted(skill_dir.iterdir()):
                    if (
                        version_dir.is_dir()
                        and not version_dir.is_symlink()
                        and (version_dir / "manifest.json").exists()
                    ):
                        item = self._read(version_dir)
                        found.setdefault(item.name, []).append((item, str(version_dir)))

        def order(a: tuple[SkillManifest, str], b: tuple[SkillManifest, str]) -> int:
            return compare(a[0].version, b[0].version) or (a[1] > b[1]) - (a[1] < b[1])

        return {
            name: [m for m, _ in sorted(items, key=functools.cmp_to_key(order))]
            for name, items in sorted(found.items())
        }

    def _approved(self, name: str) -> SkillManifest | None:
        try:
            return self.registry.get(name)
        except KeyError:
            return None

    def _approved_tags(self, manifest: SkillManifest) -> tuple[str, ...]:
        """Provenance for a worker, taken from the registry record.

        ``manifest.json`` is skill-authored data inside the skill's own
        directory; the registry row is the version activation approved.  The
        loaded manifest must match that row's checksum, and the checksum covers
        tags, so a manifest that lost SELF_WRITTEN on disk -- with or without a
        recomputed checksum -- disagrees with the record and the worker is
        refused instead of started uncapped.
        """
        approved = self._approved(manifest.name)
        if (
            approved is None
            or approved.version != manifest.version
            or not hmac.compare_digest(approved.checksum, manifest.checksum)
        ):
            raise SkillExecutionError(
                f"skill {manifest.name!r} {manifest.version} is not the registry-approved version"
            )
        return tuple(approved.tags or ())

    def scan(self) -> list[SkillManifest]:
        """One manifest per name without executing code or registering anything.

        The registry-approved version wins when it is on disk; otherwise the
        highest SemVer is reported for discovery (it is still not loadable).
        """
        result: list[SkillManifest] = []
        for name, versions in self.scan_versions().items():
            active = self._approved(name)
            chosen = next(
                (m for m in versions if active is not None and m.version == active.version),
                versions[-1],
            )
            result.append(chosen)
        return result

    def load(self, name: str) -> SkillManifest:
        """Load only the registry-approved (active) version; never install/upgrade.

        MEM-003: disk presence is not approval. An unregistered skill, or an
        on-disk version newer/older than the active one, is never activated
        here; activation belongs to self_evolution.apply_proposal (Hermes).
        """
        versions = self.scan_versions().get(name, [])
        if not versions:
            raise KeyError(name)
        active = self._approved(name)
        if active is None:
            _log.warning(
                "skill_unapproved name=%s versions=%s", name, [m.version for m in versions]
            )
            raise SkillApprovalRequired(
                f"skill {name!r} has no approved version; submit it through "
                "self_evolution for Hermes approval"
            )
        matching = [m for m in versions if m.version == active.version]
        ignored = sorted({m.version for m in versions if m.version != active.version})
        if ignored:
            _log.warning(
                "skill_unapproved_versions_ignored name=%s active=%s ignored=%s",
                name,
                active.version,
                ignored,
            )
        if not matching:
            raise SkillApprovalRequired(
                f"approved version {active.version} of skill {name!r} is not on disk"
            )
        # Several copies of the approved version (flat + versioned layout): use
        # the one whose metadata matches the approval, deterministically.
        candidate = next((m for m in matching if m.checksum == active.checksum), matching[0])
        if candidate.checksum != active.checksum:
            raise ValueError("disk manifest checksum differs from registry")
        self._manifests[name] = candidate
        return candidate

    def _api(
        self, manifest: SkillManifest, method: str, args: list[object], kwargs: dict[str, object]
    ) -> object:
        if method.startswith("mind_store."):
            operation = method.partition(".")[2]
            if SkillCapability.READ_ONLY not in manifest.capabilities:
                raise PermissionError("mind_store requires READ_ONLY")
            if operation not in {
                "recent",
                "beliefs",
                "search",
                "get",
                "iter_entries",
                "latest_seq",
            }:
                raise PermissionError("MindStore method is not read-only/allowlisted")
            store = getattr(self.context, "mind_store", None)
            target = getattr(store, operation, None) if store is not None else None
            if not callable(target):
                raise RuntimeError(f"MindStore {operation} unavailable")
            return target(*args, **kwargs)
        required = {
            "log": SkillCapability.READ_ONLY,
            "search": SkillCapability.NETWORK,
            "outreach": SkillCapability.NETWORK,
            "emit_event": SkillCapability.FILE_WRITE,
            "model_call": SkillCapability.MODEL_CALL,
        }
        cap = required.get(method)
        if cap is None or cap not in manifest.capabilities:
            raise PermissionError(f"{method} requires declared capability {cap}")
        if method == "log":
            if self._logger:
                return self._logger(*args, **kwargs)
            import logging

            level, message = args[:2]
            getattr(logging.getLogger("jarvis.skill"), str(level).upper(), logging.info)(message)
            return None
        if method == "search":
            if self.search_fn:
                return self.search_fn(*args, **kwargs)
            if __package__:
                from .search import search
            else:
                from search import search
            return search(*args, **kwargs)
        target = getattr(self.context, method, None)
        if not callable(target):
            raise RuntimeError(f"{method} unavailable")
        return target(*args, **kwargs)

    def _inherits_host_environment(self, manifest: SkillManifest, directory: Path) -> bool:
        """True only for a builtin whose exact bytes this deployment shipped.

        The manifest is skill-authored data: a manifest that lost its
        SELF_WRITTEN tag is still isolated, and a manifest that carries one is
        never trusted even if its name is listed.  So a tag can only withdraw
        trust, and the grant lives in ``trusted_skills`` as a (name, sha256)
        pair.  The hash is recomputed from the bytes about to be launched, so
        writing different code under a listed name withdraws trust too; an
        unreadable or legacy manifest whose bytes differ is isolated.
        """
        if SELF_WRITTEN_TAG in (manifest.tags or ()):
            return False
        expected = self._trusted_skills.get(manifest.name)
        if expected is None:
            return False
        try:
            actual = hashlib.sha256((directory / "skill.py").read_bytes()).hexdigest()
        except OSError:
            _log.warning("trusted_skill_unreadable name=%s; isolating", manifest.name)
            return False
        if not hmac.compare_digest(actual, expected):
            _log.warning(
                "trusted_skill_implementation_mismatch name=%s expected=%s actual=%s; isolating",
                manifest.name,
                expected[:12],
                actual[:12],
            )
            return False
        return True

    def _start(self, manifest: SkillManifest) -> subprocess.Popen[str]:
        if not self._sandbox_available:
            raise RuntimeError("OS-enforced skill sandbox unavailable; execution refused")
        directory = self._directory(manifest.name, manifest.version).resolve()
        caps = manifest.capabilities
        env: dict[str, str] | None = None
        tmp_dir: Path | None = None
        if not self._inherits_host_environment(manifest, directory):
            # Default path: every worker that is not a deployment-trusted
            # builtin gets an owned sandbox dir created without following a
            # symlink, a freshly minted 0700 temp dir per worker start, and a
            # whitelisted environment.  An inherited TMPDIR (host /tmp, a shared
            # scratch dir) is never trusted, and neither is the host
            # environment, which carries the provider keys.
            sandbox_dir = _ensure_private_dir(self.sandbox_root, manifest.name)
            tmp_dir = self._fresh_tmp(manifest.name, sandbox_dir)
            env = _private_worker_env(sandbox_dir, tmp_dir)
        else:
            # Trusted builtin: same directory, same inherited environment as
            # before this change.
            sandbox_dir = (self.sandbox_root / manifest.name).resolve()
            sandbox_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(sandbox_dir, 0o700)
        try:
            tags = self._approved_tags(manifest)
            refusal = _tmp_cap_refusal(tmp_dir, tags, self._sandbox_backend)
            if refusal:
                # rss11: the prerequisite lives where every entry point ends
                # up.  A worker with no tmp bound does not start, however it
                # was installed and whatever backend it landed on.
                raise SkillExecutionError(f"skill {manifest.name!r}: {refusal}")
            profile = _profile(directory, sandbox_dir, caps, tmp_dir)
            argv = [sys.executable, "-I", "-B", "-u", "-c", _WORKER, str(directory / "skill.py"), profile]
            fsize_bytes = _worker_fsize_cap(caps, tmp_dir, tags=tags)
            if fsize_bytes is not None:
                # rss11: the Seatbelt profile decides which paths are
                # writable, never how large a file may grow, so the limit
                # travels as an argument and the prelude applies it before
                # the skill is imported.
                argv.append(str(fsize_bytes))
        except BaseException:
            # wrap()/_profile() resolve paths and can raise before any worker
            # exists: the tmp dir minted above then has no owner, so drop it
            # here instead of at close().
            self._release_tmp(manifest.name)
            raise
        try:
            process = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                bufsize=1,
                close_fds=True,
                env=env,
            )
        except BaseException:
            # Popen failed before any worker existed: the tmp dir minted above
            # has no owner left, so drop it now instead of at close().
            self._release_tmp(manifest.name)
            raise
        assert process.stdout
        stdout = process.stdout
        ready_queue: Queue[str] = Queue()

        def pump_ready() -> None:
            while True:
                item = stdout.readline()
                ready_queue.put(item)
                if not item:
                    return

        threading.Thread(target=pump_ready, daemon=True).start()
        deadline = time.monotonic() + self.timeout
        try:
            while time.monotonic() < deadline:
                message = json.loads(
                    ready_queue.get(timeout=max(0.01, deadline - time.monotonic()))
                )
                if message.get("type") == "ready":
                    self._workers[manifest.name] = process
                    self._outputs[manifest.name] = ready_queue
                    return process
                if message.get("type") == "api":
                    try:
                        value = self._api(
                            manifest,
                            message["method"],
                            message.get("args", []),
                            message.get("kwargs", {}),
                        )
                        response = {"value": value}
                    except Exception as exc:
                        response = {"error": f"{type(exc).__name__}: {exc}"}
                    assert process.stdin
                    process.stdin.write(
                        json.dumps(response, ensure_ascii=False, default=str) + "\n"
                    )
                    process.stdin.flush()
                    continue
                raise SkillExecutionError(message.get("error", "worker failed during setup"))
            raise TimeoutError("skill setup exceeded deadline")
        except Exception:
            self._terminate(process)
            # The worker never went live, so its tmp has no owner: drop it now
            # rather than at close(), which is unbounded else.
            self._release_tmp(manifest.name)
            raise

        self._workers[manifest.name] = process
        self._outputs[manifest.name] = ready_queue
        return process

    def _terminate(self, proc: subprocess.Popen[str]) -> None:
        """Kill a worker and reap it before its tmp dir is deleted.

        ``kill`` only delivers SIGKILL; until ``wait`` returns, the worker still
        holds its tmp files open and may be mid-write, so deleting the tree
        first would race the dying process (and leave a zombie behind).
        """
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            # SIGKILL cannot be caught; if the process is still unreaped it is
            # stuck in the kernel, and waiting longer will not help.
            pass

    def _fresh_tmp(self, name: str, sandbox_dir: Path) -> Path:
        """Mint a new private temp dir for this worker start.

        ``mkdtemp`` creates with ``O_EXCL`` under a random name, so a path the
        skill pre-created (a symlink, a plain file) is never reused and can
        neither redirect the mode fix nor wedge every later start; ``O_NOFOLLOW``
        plus ``fchmod`` then confirms nobody swapped the directory in between.
        """
        previous = self._tmp_dirs.pop(name, None)
        if previous is not None:
            # No live worker can be using it: _start only runs when the previous
            # process is gone (execute recycles, unload/close release first).
            _remove_tree(previous)
        path = Path(tempfile.mkdtemp(prefix="tmp-", dir=str(sandbox_dir)))
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)
        self._tmp_dirs[name] = path
        return path

    def _release_tmp(self, name: str) -> None:
        path = self._tmp_dirs.pop(name, None)
        if path is not None:
            _remove_tree(path)

    def execute(self, name: str, function: str = "run", *args: object, **kwargs: object) -> object:
        with self._lock:
            manifest = self._manifests.get(name) or self.load(name)
            proc = self._workers.get(name)
            if proc is None or proc.poll() is not None:
                proc = self._start(manifest)
            assert proc.stdin and proc.stdout
            request_id = uuid.uuid4().hex
            proc.stdin.write(
                json.dumps(
                    {"id": request_id, "action": function, "args": args, "kwargs": kwargs},
                    ensure_ascii=False,
                )
                + "\n"
            )
            proc.stdin.flush()
            deadline = time.monotonic() + self.timeout
            output = self._outputs[name]
            while time.monotonic() < deadline:
                try:
                    line = output.get(timeout=max(0.01, deadline - time.monotonic()))
                except Empty:
                    break
                if not line:
                    stderr = proc.stderr.read()[-1000:] if proc.stderr else ""
                    raise SkillExecutionError(f"worker exited: {stderr}")
                msg = json.loads(line)
                if msg.get("type") == "api":
                    try:
                        value = self._api(
                            manifest, msg["method"], msg.get("args", []), msg.get("kwargs", {})
                        )
                        response = {"value": value}
                    except Exception as exc:
                        response = {"error": f"{type(exc).__name__}: {exc}"}
                    proc.stdin.write(json.dumps(response, ensure_ascii=False, default=str) + "\n")
                    proc.stdin.flush()
                elif msg.get("type") == "result" and msg.get("id") == request_id:
                    if "error" in msg:
                        raise SkillExecutionError(msg["error"])
                    return msg.get("value")
                else:
                    raise SkillExecutionError("unexpected worker response")
            self._terminate(proc)
            self._workers.pop(name, None)
            self._outputs.pop(name, None)
            self._release_tmp(name)
            raise TimeoutError("skill execution exceeded deadline")

    def match(self, input_text: str) -> list[SkillManifest]:
        return [m for m in self.registry.list_installed() if m.matches(input_text)]

    def unload(self, name: str) -> None:
        """Forget a worker and its cached manifest after a version change.

        ``execute`` prefers the manifest cached by the last ``load``; after an
        upgrade or a rollback that cache is stale, so callers that change the
        active version must drop it.  The next ``execute`` re-reads the registry
        and starts a worker for the now-active version.
        """
        with self._lock:
            proc = self._workers.pop(name, None)
            self._outputs.pop(name, None)
            self._manifests.pop(name, None)
            if proc is not None and proc.poll() is None:
                self._terminate(proc)
            self._release_tmp(name)

    def discover(self, query: str) -> list[dict[str, object]]:
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be nonempty text")
        if self.search_fn:
            results = self.search_fn(query, max_results=10)
        else:
            if __package__:
                from .search import search
            else:
                from search import search
            results = search(query, max_results=10)
        output = []
        for item in (results or [])[:10]:
            url = item.get("url") or item.get("href")
            if (
                not isinstance(url, str)
                or urlsplit(url).scheme != "https"
                or urlsplit(url).netloc != "github.com"
            ):
                continue
            candidate: dict[str, object] = {
                "url": url,
                "title": item.get("title"),
                "snippet": item.get("snippet") or item.get("body"),
            }
            if self.evaluator:
                repo = "https://github.com/" + "/".join(
                    urlsplit(url).path.strip("/").split("/")[:2]
                )
                try:
                    eco = self.evaluator.eco_score(repo)
                    candidate["eco_score"] = eco
                    content = None
                    if self.evaluator.should_review_content([eco]):
                        content = self.evaluator.review_content(
                            repo, str(candidate["snippet"] or "")
                        )
                        candidate["content_score"] = content
                    candidate["final_score"] = self.evaluator.final_score(eco, content)
                except Exception as exc:
                    candidate["evaluation_error"] = type(exc).__name__
            output.append(candidate)
        return output

    def install_from_url(self, url: str) -> SkillManifest:
        """Refuse direct installation; external packages need Hermes approval.

        MEM-003: this used to download an HTTPS zip and immediately install or
        upgrade it in the registry, bypassing self_evolution's Hermes gate
        (approve_proposal binds the exact code/manifest bytes, apply_proposal
        installs them). It now performs no network I/O and never touches the
        registry or the skill root. The signature is kept so any future caller
        fails loudly instead of silently gaining an unreviewed activation path;
        a staging-to-proposal flow must reuse self_evolution, not this loader.
        """
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.username or parsed.password:
            raise ValueError("URL must use HTTPS")
        _log.warning("skill_install_from_url_refused host=%s", parsed.hostname)
        raise SkillApprovalRequired(
            "direct skill installation is disabled; submit the package as a "
            "self_evolution proposal and install it only after Hermes approval"
        )

    def close(self) -> None:
        with self._lock:
            for proc in self._workers.values():
                if proc.poll() is None:
                    try:
                        assert proc.stdin
                        proc.stdin.write('{"id":"stop","action":"__shutdown__"}\n')
                        proc.stdin.flush()
                        proc.wait(timeout=1)
                    except Exception:
                        proc.kill()
            self._workers.clear()
            for name in list(self._tmp_dirs):
                self._release_tmp(name)
            if self._owns_registry:
                self.registry.close()

    def __enter__(self) -> SkillLoader:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
