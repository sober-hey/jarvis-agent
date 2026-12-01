"""Shared owner-only (0600) credential/token file safety check.

Extracted so voice_gateway/voice_dashscope/voice_stream_tts/voice_volcengine
stop reimplementing the same stat-based check (previously three copies, with
voice_volcengine's key reader missing the check entirely -- see
docs/reports/AUDIT_COWORK_20261023/06_voice.md VOICE-003). This module does
not read any real credential itself, does not log any value, and has no
network or product dependency: it is a pure stdlib leaf utility.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path
from typing import Literal

CredentialReason = Literal["key_missing", "key_file_unsafe", "key_file_unreadable"]


class CredentialFileError(RuntimeError):
    """A key/token file failed the owner-only safety check or could not be read.

    ``reason`` is a stable, log-safe code (never a path or a value):

    - ``key_missing``: nothing exists at the path (a dangling symlink is NOT
      "missing" -- it is a symlink, so it is ``key_file_unsafe``);
    - ``key_file_unsafe``: a symlink (dangling or not), not a regular file,
      not mode 0600, not owned by this user, or larger than the size bound;
    - ``key_file_unreadable``: any other open/read/decode failure.

    Deliberately not an OSError subclass: callers that wrap this call in their
    own ``except OSError`` handling (for unrelated I/O) will not accidentally
    re-catch this. Callers translate it into their own specific exception
    type and message, and perform any further content validation (ASCII-only,
    single line, nonempty, etc) themselves. The message never contains the path.
    """

    def __init__(self, reason: CredentialReason, message: str) -> None:
        self.reason: CredentialReason = reason
        super().__init__(message)


def read_owner_only_file(path: Path, *, encoding: str = "ascii", max_bytes: int = 4096) -> str:
    """Read a small owner-only (0600) regular file without following a symlink.

    Rejects anything that is not a regular file, not mode 0600, not owned by
    the current user, or larger than ``max_bytes``. Raises
    :class:`CredentialFileError` (with a ``reason`` code) for any such safety
    problem as well as for any I/O or decode failure while opening/reading the
    file. Content beyond permission/ownership/size (stripping, ASCII-only,
    single line, etc.) is the caller's responsibility.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        # O_NOFOLLOW never resolves a final-component symlink, so ENOENT here
        # means nothing (not even a dangling link) exists at the path.
        raise CredentialFileError("key_missing", "credential file does not exist") from None
    except OSError as exc:
        if exc.errno == errno.ELOOP or os.path.islink(path):
            raise CredentialFileError("key_file_unsafe", "credential file is a symlink") from None
        raise CredentialFileError(
            "key_file_unreadable", "credential file cannot be opened"
        ) from None
    try:
        with os.fdopen(fd, "r", encoding=encoding) as handle:
            info = os.fstat(handle.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.getuid()
                or info.st_size > max_bytes
            ):
                raise CredentialFileError(
                    "key_file_unsafe",
                    f"credential file must be an owner-only 0600 regular file under "
                    f"{max_bytes} bytes",
                )
            return handle.read(max_bytes + 1)
    except (OSError, UnicodeError):
        raise CredentialFileError("key_file_unreadable", "credential file cannot be read") from None


def self_evaluate() -> dict[str, object]:
    """Offline declaration only; opens no file and reads no credential here."""
    return {
        "module": "voice_credentials",
        "domain": (
            "Shared owner-only (0600 + uid + O_NOFOLLOW) credential/token file safety "
            "check used by voice_gateway, voice_dashscope, voice_stream_tts and "
            "voice_volcengine"
        ),
        "current_version": "1.0.0",
        "known_limitations": [
            "Checks permission bits, ownership, type and size only; it does not validate "
            "key/token content (ASCII-only, single line, nonempty, etc) -- callers do that.",
            "No rotation, caching or reload-on-change; every call re-opens the file.",
        ],
        "improvement_directions": [
            "Have every remaining owner-only file reader in voice/ call this instead of "
            "reimplementing the stat check.",
        ],
        "last_evaluated_at": None,
    }
