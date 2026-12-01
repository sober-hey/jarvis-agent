"""Failure-frame forensics for the dialogue launcher (no free text, no secrets).

Incident 20261114-0730: every dialogue turn for hours ended in
``launcher_unknown 引擎对话失败；诊断内容已抑制。（error_type=RuntimeError）``.
The child *does* report where it died — ``error_frames`` lists file/line/function
for each traceback frame — but the launcher dropped that list on the floor, so a
RuntimeError raised at ``chat_entry.py:1261`` was indistinguishable from one
raised anywhere else, and the only way to find the real fault was to re-read the
whole product.

This module persists a screened subset of those frames next to the data root,
keyed by ``attempt_id``.

Trust boundary: ``error_frames`` comes from a child process, so it is treated as
**attacker-controlled input**, not trusted code metadata. A frame is kept only
when *every* field passes:

* the file's **basename** (directories are never persisted: real paths carry the
  operator's home and the product layout) matches ``[A-Za-z0-9_.-]{1,64}``,
  ends in ``.py`` — every frame of interest is Python source — and is free of
  secret-shaped tokens;
* the line number is an ``int`` in ``1..10**7``;
* the function name matches ``[A-Za-z0-9_.<>-]{1,64}`` and is free of
  secret-shaped tokens. A frame with a bad function name is **dropped whole**
  rather than kept with an empty name: "unusable field" and "field was absent"
  must not become indistinguishable after the fact.

Screening (not a proof): a value is rejected when it carries a vendor key prefix
(``sk-…``/``pk-…``/``rk-…``), the word ``bearer``, a hex run of 20+ chars, or a
24+ char base64-ish run that mixes upper case, lower case and digits. This is a
**heuristic against accidental leakage**, not a confidentiality guarantee: a
hostile child can still encode data in any identifier-shaped name
(``password_example123`` passes). What bounds the risk is the surrounding
design — 64-char field limits, records written ``0600`` inside a ``0700``
directory owned by this user, and only this product's own child ever producing
frames. Known cost of the screen: a legitimate identifier that happens to be a
20+ hex run or a 24+ mixed-case alphanumeric name is dropped; the record then
reports ``frames_dropped`` and the journal shows ``+Nhidden`` instead of
pretending the surviving frame is the death point.

Never persisted: exception messages, provider payloads, prompts, replies, keys.
The four classification fields (error_type / model_request_state /
provider_status / provider_error_code) keep the launcher's existing
value-validated vocabulary.

Isolation: diagnostics must never change a turn's outcome. ``record()`` returns
None instead of raising on I/O problems; the launcher wraps every call —
sanitising, rendering and writing — so a diagnostics bug can only ever cost the
extra ``where=`` suffix, never the classification message or the "unknown,
never resend" semantics.

Filesystem discipline (mirrors ``delegation_lane.stage_engine_config``): the
diagnostics directory is opened once with ``O_DIRECTORY|O_NOFOLLOW``, verified to
be this user's directory and tightened to ``0700`` with ``fchmod`` on that same
fd; records are created with ``O_CREAT|O_EXCL|O_NOFOLLOW`` **relative to that fd**,
``fsync``-ed, renamed with ``dir_fd`` and the directory fsync-ed. Reads open with
``O_NOFOLLOW``, ``fstat``-verify a regular file owned by this user, and stop at a
hard byte cap, so a swapped-in symlink or a growing file can neither escape the
root nor exhaust memory.
"""

from __future__ import annotations

import ast
import contextlib
import errno
import fcntl
import json
import logging
import math
import os
import re
import secrets
import stat
import threading
import time
from pathlib import Path
from typing import Any

_LOG = logging.getLogger(__name__)


def _warn(event: str) -> None:
    """Best-effort diagnostics logging: never raise, even from the log handler.

    A full disk or a broken custom handler must not be able to replace the
    launcher's classification error (r3 finding 1).
    """

    try:
        _LOG.warning(event)
    except BaseException:  # a handler may raise anything, even SystemExit
        pass


DIAGNOSTICS_DIR_NAME = "launcher-diagnostics"

#: Keep the directory bounded: one file per failed turn at ~15 turns/hour would
#: otherwise grow without limit (360 files/day).
MAX_DIAGNOSTICS_FILES = 500

#: Hard cap on directory entries inspected by one sweep (r14 finding 5).
MAX_SWEEP_SCAN_ENTRIES = 2000

#: Abandoned temp files beyond this many are reclaimed regardless of the clock
#: (r14 finding 7): a wall-clock rule alone can be defeated by a rollback.
MAX_DIAGNOSTICS_TEMPS = 20

#: How long the launcher waits for diagnostics before giving up on them.
RECORD_DEADLINE_S = 0.5

#: At most one diagnostics job may run at a time (r15 finding 7): a permanently
#: blocked disk must not accumulate one abandoned thread per failure.
_capture_slot = threading.Lock()

#: Last-resort guard against an absurd frame list bloating one record. The tail
#: is what matters: that is where the product's own code died.
MAX_FRAMES = 8

#: A single record is a handful of small strings; anything larger is not ours.
MAX_RECORD_BYTES = 64 * 1024

_ATTEMPT_ID = re.compile(r"[A-Za-z0-9_-]{1,80}\Z")
_FRAME_FILE = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")
_FRAME_FUNCTION = re.compile(r"[A-Za-z0-9_.<>-]{1,64}\Z")
_ERROR_TYPE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,63}\Z")
_STATE = re.compile(r"[a-z][a-z0-9_]{1,31}\Z")
_CODE = re.compile(r"[A-Za-z0-9_-]{1,32}\Z")

#: Vendor key prefixes and auth schemes: effectively zero false positives.
_SECRET_PREFIXED = re.compile(r"(?i)(?:sk|pk|rk)-[A-Za-z0-9]{4,}|bearer")

#: A long hex run is a digest/key body; no Python identifier looks like that.
_SECRET_HEX = re.compile(r"[0-9a-fA-F]{20,}")

#: A key-shaped base64 run: long AND mixed case AND containing a digit. A plain
#: identifier (``tokenize``, ``next_token``, ``a_very_long_function_name``) is
#: single-case or has no digit, so it survives; ``Ab3dEf6hIj9kLm2nOp5qRs8t``
#: does not.
_B64_RUN = re.compile(r"[A-Za-z0-9+/]{24,}")


def _base64_shaped(value: str) -> bool:
    """True when some 24+ char run mixes cases and digits (a key body, not a name).

    The composition check is done per run in Python: a regex with look-aheads can
    see characters outside the run and would reject long ordinary identifiers
    (r13 finding 6).
    """

    for run in _B64_RUN.findall(value):
        if (
            any(c.islower() for c in run)
            and any(c.isupper() for c in run)
            and any(c.isdigit() for c in run)
        ):
            return True
    return False


_MAX_LINE = 10**7


def _screen(value: str) -> bool:
    """True when the value carries no key-shaped token.

    Deliberately narrow: the words ``token``/``secret``/``password`` are ordinary
    Python identifiers (``tokenize``, ``get_secret``), so screening them would
    silently drop real frames — the very failure this module exists to prevent.
    What is screened is what only a credential looks like.
    """

    if not value:
        return False
    return not (
        _SECRET_PREFIXED.search(value) or _SECRET_HEX.search(value) or _base64_shaped(value)
    )


TRUSTED_PLACEHOLDER = "<other>"

#: Names that exist all over the place: whichever file we matched, the name says
#: nothing, so they keep only the line number.
AMBIGUOUS_BASENAMES = frozenset({"__init__.py", "__main__.py"})
UNKNOWN_FUNCTION = "<unknown>"

MAX_TRUSTED_FILES = 5000

#: Hard ceiling on directory entries visited per scan (r9 finding 4): the walk is
#: iterative and stops on this budget, so a giant venv under the tree can not
#: turn a failure into a long synchronous scan.
MAX_TRUSTED_SCAN_ENTRIES = 20000

#: Never hold more than this many directory fds at once (r15 finding 5).
MAX_OPEN_DIR_FDS = 32

#: Skip anything bigger than this when looking for a frame's function name.
MAX_SOURCE_BYTES = 2 * 1024 * 1024

#: How long a truncated product scan is reused before another attempt.
PARTIAL_SCAN_COOLDOWN_S = 60.0

#: Directories that can never hold a frame worth naming, and that can eat the
#: scan budget (r10 finding 5).
SCAN_SKIP_DIRS = frozenset(
    {
        ".git",
        "__pycache__",
        ".venv",
        "venv",
        "site-packages",
        "node_modules",
        "runtime",
        "build",
        "dist",
    }
)

_trusted_cache: dict[str, Path] | None = None
_trusted_partial = False
_trusted_partial_until = 0.0
_names_cache: dict[str, tuple[int, int, frozenset[str]]] = {}


def _trusted_files() -> dict[str, Path]:
    """Basename -> path for this product's own modules (the only trusted names).

    ``error_frames`` is child-supplied, so identifier-shaped strings are not
    evidence of anything. What *is* trusted is this product's own source tree.

    The walk keeps **directory fds** (``O_DIRECTORY|O_NOFOLLOW``) and scans from
    them, so a directory replaced by a symlink mid-walk can not be followed
    (r14 finding 2); the file count and entry budget are enforced inside the
    inner loops, not only between directories (r14 finding 3).
    """

    global _trusted_cache, _trusted_partial, _trusted_partial_until
    if _trusted_cache is not None and (
        not _trusted_partial or time.monotonic() < _trusted_partial_until
    ):
        return _trusted_cache
    base = Path(__file__).resolve().parent
    found: dict[str, Path] = {}
    failures = 0
    budget = MAX_TRUSTED_SCAN_ENTRIES
    try:
        root_fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        _partial_scan(found)
        return found
    stack: list[tuple[int, str]] = [(root_fd, "")]
    while stack and len(found) < MAX_TRUSTED_FILES and budget > 0:
        handle, relative = stack.pop()
        try:
            with os.scandir(handle) as entries:
                for entry in entries:
                    budget -= 1
                    if budget <= 0 or len(found) >= MAX_TRUSTED_FILES:
                        break
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name in SCAN_SKIP_DIRS:
                                continue
                            sub = os.open(
                                entry.name,
                                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                dir_fd=handle,
                            )
                            if len(stack) + 1 >= MAX_OPEN_DIR_FDS:  # + this handle
                                os.close(sub)
                                failures += 1
                                continue
                            stack.append((sub, f"{relative}{entry.name}/"))
                        elif entry.name.endswith(".py") and entry.is_file(follow_symlinks=False):
                            found.setdefault(entry.name, base / relative / entry.name)
                    except OSError:
                        failures += 1
                        continue
        except OSError:
            failures += 1
        finally:
            try:
                os.close(handle)
            except OSError:
                failures += 1
    for handle, _ in stack:  # anything still queued
        try:
            os.close(handle)
        except OSError:
            failures += 1
    truncated = (budget <= 0) or (len(found) >= MAX_TRUSTED_FILES)
    if truncated or failures:
        _partial_scan(found)
    else:
        _trusted_partial = False
        _trusted_partial_until = 0.0
        _trusted_cache = found
    return found


def _partial_scan(found: dict[str, Path]) -> None:
    """Serve this failure from a truncated scan; re-attempt after a cool-down."""

    global _trusted_cache, _trusted_partial, _trusted_partial_until
    _trusted_partial = True
    _trusted_partial_until = time.monotonic() + PARTIAL_SCAN_COOLDOWN_S
    _trusted_cache = found


_base_fd_cache: list[int] = []


def _base_directory_fd() -> int | None:
    """The product packaging directory, opened once and held (r16 finding 2)."""

    if _base_fd_cache:
        return _base_fd_cache[0]
    try:
        handle = os.open(
            Path(__file__).resolve().parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
    except OSError:
        return None
    _base_fd_cache.append(handle)
    return handle


def _open_source(path: Path) -> int | None:
    """Open a product source file relative to the held base fd, never by path."""

    base_fd = _base_directory_fd()
    if base_fd is None:
        return None
    try:
        relative = path.relative_to(Path(__file__).resolve().parent)
    except ValueError:
        return None
    try:
        return os.open(str(relative), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=base_fd)
    except OSError:
        return None


def _defined_names(path: Path) -> frozenset[str]:
    """Every identifier that appears in the module's source, cached by mtime/size."""

    try:
        info = path.stat()
    except OSError:
        return frozenset()
    key = str(path)
    cached = _names_cache.get(key)
    if cached is not None and cached[0] == info.st_mtime_ns and cached[1] == info.st_size:
        return cached[2]
    handle = _open_source(path)
    if handle is None:
        return frozenset()
    try:
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SOURCE_BYTES:
            return frozenset()  # size is checked on the fd we actually read
        chunks: list[bytes] = []
        remaining = MAX_SOURCE_BYTES + 1
        while remaining > 0:
            chunk = os.read(handle, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    except OSError:
        return frozenset()
    finally:
        try:
            os.close(handle)
        except OSError:
            pass
    if len(raw) > MAX_SOURCE_BYTES:
        return frozenset()  # grew while we were reading it
    try:
        tree = ast.parse(raw.decode("utf-8", "replace"))
    except (SyntaxError, ValueError, RecursionError):
        return frozenset()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
    frozen = frozenset(names)
    _names_cache[key] = (info.st_mtime_ns, info.st_size, frozen)
    return frozen


def _frame_file(value: object) -> str:
    """Map a child-supplied path to a trusted basename, ``<other>``, or ''.

    '' means the path itself is unusable (not a string, absurdly long, or not an
    identifier-shaped ``*.py`` basename) and the whole frame must be dropped.
    ``<other>`` is different: the path is well formed but names something outside
    this product's trusted tree, so only the line number is kept.
    """

    if not isinstance(value, str) or not value or len(value) > 4096:
        return ""
    name = value.replace("\\", "/").rsplit("/", 1)[-1]
    if not _FRAME_FILE.fullmatch(name) or not name.endswith(".py"):
        return ""
    if name in AMBIGUOUS_BASENAMES or not _screen(name):
        return TRUSTED_PLACEHOLDER
    # Only names that exist in this product's own source are persisted: an
    # identifier-shaped string from the child is not evidence of anything, and a
    # filename is a perfectly good carrier for 60 characters of anything (r10
    # finding 3). Frames outside the tree keep the line number only.
    return name if name in _trusted_files() else TRUSTED_PLACEHOLDER


def _frame_function(value: object, basename: str, verified: bool) -> str:
    """Map a child-supplied function name onto a name that exists in that file."""

    if basename == TRUSTED_PLACEHOLDER:
        return TRUSTED_PLACEHOLDER
    if not isinstance(value, str) or not _FRAME_FUNCTION.fullmatch(value) or not _screen(value):
        return UNKNOWN_FUNCTION
    if not verified:
        return TRUSTED_PLACEHOLDER  # unverifiable name: do not echo it
    return value if value in _defined_names(_trusted_files()[basename]) else UNKNOWN_FUNCTION


def sanitized_frames(result: Any) -> list[dict[str, Any]]:
    """Project ``result['error_frames']`` onto the persistable subset.

    Keeps the **last** MAX_FRAMES frames. Any unusable field drops its whole
    frame; nothing is "repaired" into a misleading empty value.
    """

    if not isinstance(result, dict):
        return []
    raw = result.get("error_frames")
    if not isinstance(raw, list):
        return []
    frames: list[dict[str, Any]] = []
    for item in raw[-MAX_FRAMES:]:
        if not isinstance(item, dict):
            continue
        raw_file = item.get("file")
        line = item.get("line")
        if not isinstance(raw_file, str) or not raw_file:
            continue  # no source location: nothing to record
        if type(line) is not int or not (1 <= line <= _MAX_LINE):
            continue
        function = item.get("function")
        if not isinstance(function, str) or not _FRAME_FUNCTION.fullmatch(function):
            continue  # unusable name is dropped whole, never "repaired"
        if not _screen(function):
            continue  # a key-shaped name drops the frame as well
        name = _frame_file(raw_file)
        if not name:
            continue  # malformed path: the frame is unusable, not "repaired"
        verified = name in _trusted_files()
        frames.append(
            {
                "file": name,
                "line": line,
                "function": _frame_function(function, name, verified),
                "verified": verified,
            }
        )
    return frames


def screen(result: Any) -> tuple[list[dict[str, Any]], int]:
    """Return ``(kept_frames, dropped_count)`` for the last MAX_FRAMES frames.

    ``dropped`` exists so a caller can say "the death point was filtered out"
    instead of silently presenting an outer frame as the innermost one.
    """

    if not isinstance(result, dict):
        return [], 0
    raw = result.get("error_frames")
    if not isinstance(raw, list):
        return [], 0
    window = raw[-MAX_FRAMES:]
    kept = sanitized_frames({"error_frames": window})
    return kept, max(0, len(window) - len(kept))


def describe_where(frames: list[dict[str, Any]], *, dropped: int = 0) -> str:
    """Render the innermost frame as ``file:line`` for a one-line journal entry.

    ``dropped`` marks that some frames were filtered out, so the rendered line is
    not claimed to be the real death point when it may be an outer frame.
    """

    suffix = f" +{dropped}hidden" if dropped else ""
    if not frames:
        return f"?{suffix}" if suffix else ""
    last = frames[-1]
    name = last.get("file")
    line = last.get("line")
    if (
        not isinstance(name, str)
        or type(line) is not int
        or not (name == TRUSTED_PLACEHOLDER or _FRAME_FILE.fullmatch(name))
    ):
        return f"?{suffix}" if suffix else ""
    return f"{name}:{line}{suffix}"


def _classification(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        return {}
    out: dict[str, Any] = {}
    error_type = result.get("error_type")
    if isinstance(error_type, str) and _ERROR_TYPE.fullmatch(error_type) and _screen(error_type):
        out["error_type"] = error_type
    state = result.get("model_request_state")
    if isinstance(state, str) and _STATE.fullmatch(state) and _screen(state):
        out["model_request_state"] = state
    status = result.get("provider_status")
    if type(status) is int and 100 <= status <= 599:
        out["provider_status"] = status
    code = result.get("provider_error_code")
    if isinstance(code, str) and _CODE.fullmatch(code) and _screen(code):
        out["provider_error_code"] = code
    return out


def build_record(
    frames: list[dict[str, Any]],
    result: Any,
    *,
    attempt_id: str,
    at: float,
    dropped: int = 0,
) -> dict[str, Any]:
    """Assemble the record from **already screened** frames (pure, no I/O).

    Screening reads product source (AST lookups), so it belongs to ``record()``;
    this function only lays out values its caller has vouched for. That keeps it
    deterministic: the same arguments always produce the same record.
    """

    if not _ATTEMPT_ID.fullmatch(attempt_id or ""):
        raise ValueError("attempt_id 无效")
    if type(at) not in (int, float):
        raise ValueError("at 必须是时间戳")
    try:
        stamp = float(at)
    except (OverflowError, ValueError):
        raise ValueError("at 必须是有界有限时间戳") from None
    if not math.isfinite(stamp) or abs(stamp) > 10**12:
        raise ValueError("at 必须是有界有限时间戳")
    record: dict[str, Any] = {
        "attempt_id": attempt_id,
        "at": stamp,
        "error_frames": list(frames),
        "frames_dropped": int(dropped),
    }
    record.update(_classification(result))
    return record


def _normalized(root: Path) -> Path:
    """The single normalisation used for both opening and returned paths."""

    return Path(root).expanduser().absolute()


def _directory(root: Path) -> Path:
    return _normalized(root) / DIAGNOSTICS_DIR_NAME


def _open_private_directory(root: Path) -> int:
    """Open (creating if needed) the diagnostics directory for this user only.

    The data root is opened first with ``O_DIRECTORY|O_NOFOLLOW`` and the
    diagnostics directory is created/opened **relative to that fd**, so a root
    swapped for a symlink after the check can not redirect writes (r11 finding 4).
    Returns a directory fd that every later create/replace/unlink/sweep uses.
    """

    root_fd = os.open(_normalized(root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    fd: int | None = None
    try:
        try:
            os.mkdir(DIAGNOSTICS_DIR_NAME, 0o700, dir_fd=root_fd)
        except FileExistsError:
            pass
        except OSError as exc:
            if exc.errno != errno.EEXIST:
                raise
        fd = os.open(
            DIAGNOSTICS_DIR_NAME,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=root_fd,
        )
    finally:
        try:
            os.close(root_fd)
        except OSError:
            # A failing close is a failure to guarantee the boundary: drop the fd
            # we just opened (never leak it, never let None reach os.* dir_fd) and
            # surface the error to the caller.
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                fd = None
            raise
    assert fd is not None
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise OSError("not a directory")
        if info.st_uid != os.geteuid():
            raise OSError("directory owned by another user")
        if info.st_mode & 0o077:
            os.fchmod(fd, 0o700)
            if os.fstat(fd).st_mode & 0o077:
                raise OSError("unable to tighten directory")
    except BaseException:
        os.close(fd)
        raise
    return fd


LOCK_FILE_NAME = ".sweep.lock"


class LockBusy(Exception):
    """Another process holds the sweep lock; diagnostics yield instead of waiting."""


@contextlib.contextmanager
def _exclusive(dir_fd: int):
    """Serialise replace+sweep against other processes doing the same.

    Without it, one sweeper's stale snapshot can delete a record another process
    has just renamed into place. The lock is **non-blocking**: if another process
    holds it, diagnostics yield immediately instead of stalling the launcher's
    failure path.
    """

    handle = os.open(
        LOCK_FILE_NAME,
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
        0o600,
        dir_fd=dir_fd,
    )
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise LockBusy("sweep lock held") from None
        try:
            yield
        finally:
            try:
                fcntl.flock(handle, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        try:
            os.close(handle)
        except OSError:
            pass


def _sweep(dir_fd: int, keep: str = "") -> None:
    """Best-effort bound on the directory: drop the oldest surplus records."""

    names: list[str] = []
    leftovers: list[str] = []
    try:
        with os.scandir(dir_fd) as entries:
            visited = 0
            for entry in entries:
                visited += 1
                if visited > MAX_SWEEP_SCAN_ENTRIES:
                    _warn("launcher_diagnostics_sweep_budget_exhausted")
                    break
                if entry.name.endswith(".json"):
                    names.append(entry.name)
                elif entry.name.startswith(".diag-"):
                    leftovers.append(entry.name)
    except OSError:
        return
    stale_temps: list[tuple[float, str]] = []
    for name in leftovers:  # a crashed writer's temp file must not accumulate
        try:
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            stale_temps.append((info.st_mtime, name))
    for index, (mtime, name) in enumerate(sorted(stale_temps)):
        # Age-based for the normal case, count-based so a clock rollback can not
        # pin them forever.
        if (time.time() - mtime) > 300 or index < len(stale_temps) - MAX_DIAGNOSTICS_TEMPS:
            try:
                os.unlink(name, dir_fd=dir_fd)
            except OSError:
                continue
    entries: list[tuple[float, str]] = []
    for name in names:
        if not _ATTEMPT_ID.fullmatch(name[:-5]):
            continue
        try:
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        entries.append((info.st_mtime, name))
    entries.sort()
    surplus = max(0, len(entries) - MAX_DIAGNOSTICS_FILES)
    removed = 0
    for _, stale in entries:
        if removed >= surplus:
            break
        if stale == keep:
            continue  # clock skew or a future-dated file must not eat this record
        try:
            os.unlink(stale, dir_fd=dir_fd)
            removed += 1
        except OSError:
            continue


def record(root: Path, result: Any, *, attempt_id: str, at: float | None = None) -> Path | None:
    """Persist one failed turn's frames. Returns the path, or None when unusable.

    Raises only on an invalid ``attempt_id`` (programmer error); every I/O and
    serialisation problem is logged and reported as None so the caller's error
    handling stays deterministic.
    """

    if not _ATTEMPT_ID.fullmatch(attempt_id or ""):
        raise ValueError("attempt_id 无效")  # the one deliberate exception
    try:
        frames, dropped = screen(result)
    except Exception:
        _warn("launcher_diagnostics_sanitize_failed")
        return None
    try:
        payload = json.dumps(
            build_record(
                frames,
                result,
                attempt_id=attempt_id,
                at=time.time() if at is None else at,
                dropped=dropped,
            ),
            ensure_ascii=False,
        )
    except (ValueError, TypeError, OverflowError, RecursionError):
        _warn("launcher_diagnostics_record_unbuildable")
        return None
    if len(payload.encode("utf-8")) > MAX_RECORD_BYTES:
        _warn("launcher_diagnostics_oversize")
        return None
    target_name = f"{attempt_id}.json"
    try:
        temporary = f".diag-{secrets.token_hex(8)}"  # before any fd exists (r6-5)
    except OSError:
        _warn("launcher_diagnostics_tempname_failed")
        return None
    try:
        dir_fd = _open_private_directory(root)
    except OSError:
        _warn("launcher_diagnostics_directory_unusable")
        return None
    handle: int | None = None
    outcome: Path | None = None
    try:
        try:
            # The lock is taken *before* the temp file exists and released only
            # after the sweep: a sweeper can therefore never delete a record that
            # is still being written (r5 finding 3).
            with _exclusive(dir_fd):
                try:
                    handle = os.open(
                        temporary,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        0o600,
                        dir_fd=dir_fd,
                    )
                except OSError:
                    _warn("launcher_diagnostics_write_failed")
                    return None
                try:
                    with os.fdopen(handle, "w", encoding="utf-8") as stream:
                        handle = None  # ownership moved to the stream
                        stream.write(payload)
                        stream.flush()
                        os.fsync(stream.fileno())
                except OSError:
                    _warn("launcher_diagnostics_write_failed")
                    return None
                try:
                    os.replace(temporary, target_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                    os.fsync(dir_fd)
                except OSError:
                    # The rename may already have happened; a failing directory
                    # fsync still means "no trusted record", so report failure.
                    _warn("launcher_diagnostics_write_failed")
                    return None
                _sweep(dir_fd, keep=target_name)
                outcome = _directory(root) / target_name
        except LockBusy:
            # Another process is publishing; drop this record rather than block
            # the launcher's failure path. The next failure records again.
            _warn("launcher_diagnostics_lock_busy")
            return None
        except OSError:
            _warn("launcher_diagnostics_write_failed")
            return None
    finally:
        if handle is not None:
            try:
                os.close(handle)
            except OSError:
                _warn("launcher_diagnostics_close_failed")
                outcome = None
        try:
            os.unlink(temporary, dir_fd=dir_fd)
        except OSError:
            pass
        try:
            os.close(dir_fd)
        except OSError:
            _warn("launcher_diagnostics_close_failed")
            outcome = None
    return outcome


def _path_is_link_free(root: Path) -> bool:
    """Reject a data root or diagnostics directory that is itself a symlink.

    Only the two components this module owns are checked: system-level ancestors
    (``/var`` -> ``/private/var`` on macOS, home-directory mounts) are outside the
    product's control and rejecting them would disable forensics on every stock
    system. Both opens additionally use ``O_NOFOLLOW``, so a link swapped in
    between this check and the open still fails closed.
    """

    try:
        directory = _directory(Path(root).expanduser().absolute())
        return not (os.path.islink(directory) or os.path.islink(directory.parent))
    except (OSError, RuntimeError, ValueError):
        return False


def capture(
    root: Path, result: Any, *, attempt_id: str, deadline: float = RECORD_DEADLINE_S
) -> str:
    """Screen, persist and render **within a deadline**, off the caller's stack.

    A slow disk can block ``open``/``write``/``fsync`` for a long time and no
    ``except`` can cut that short, so the whole diagnostics job runs in a daemon
    thread and is abandoned when it overruns (r14 findings 1, 4, 6). The caller
    gets ``""`` and raises its normal error on time.
    """

    if not _capture_slot.acquire(blocking=False):
        _warn("launcher_diagnostics_busy")
        return ""
    outcome: dict[str, str] = {}

    def work() -> None:
        try:
            frames, dropped = screen(result)
            record(root, result, attempt_id=attempt_id)
            outcome["where"] = describe_where(frames, dropped=dropped)
        except Exception:
            _warn("launcher_diagnostics_thread_failed")
        finally:
            try:
                _capture_slot.release()
            except RuntimeError:
                pass

    try:
        worker = threading.Thread(target=work, name="jarvis-launcher-diagnostics", daemon=True)
        worker.start()
    except Exception:
        _warn("launcher_diagnostics_thread_failed")
        _capture_slot.release()
        return ""
    worker.join(deadline)
    if worker.is_alive():
        _warn("launcher_diagnostics_deadline")
        return ""
    return outcome.get("where") or ""


def load(root: Path, attempt_id: str) -> dict[str, Any] | None:
    """Read one persisted record back (read-only helper for ops/console code).

    Every filesystem failure — open, fstat, read, close — collapses to None: an
    unreadable record is simply no record, never an exception for the caller.
    """

    if not _ATTEMPT_ID.fullmatch(attempt_id or ""):
        return None
    name = f"{attempt_id}.json"
    try:
        with contextlib.ExitStack() as close:
            # Resolve the data root once, refusing a symlinked final component, then
            # open every child relative to its verified parent fd (r10 finding 6).
            root_fd = os.open(_normalized(root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            close.callback(os.close, root_fd)
            dir_fd = os.open(
                DIAGNOSTICS_DIR_NAME, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd
            )
            close.callback(os.close, dir_fd)
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
            close.callback(os.close, fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                return None
            chunks: list[bytes] = []
            remaining = MAX_RECORD_BYTES + 1
            while remaining > 0:
                chunk = os.read(fd, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            blob = b"".join(chunks)
        if len(blob) > MAX_RECORD_BYTES:
            return None
    except OSError:
        return None
    try:
        value = json.loads(blob.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "launcher_diagnostics",
        "domain": "tool_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
