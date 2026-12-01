"""Credential vault for JARVIS's own accounts, backed by the macOS keychain.

Why this exists: JARVIS is given its own Alipay account (and later its own
accounts on other sites).  The passwords have to be *usable by JARVIS* and
still not end up in a file, a log line, a traceback, or a chat transcript.
The keychain is the only store on this machine that gives us that: encrypted
at rest, readable only by processes running as the logged-in user, and never
serialised by us.

Rules this module enforces, in code rather than by good intentions:

  * There is no plaintext fallback.  If the keychain is unavailable, secrets
    are unavailable - the caller gets VaultUnavailable and must degrade.
  * A secret is returned as `Secret`, which does not implement __repr__,
    __str__, __format__ or __eq__ against other types, so an accidental
    f-string or log call prints a placeholder instead of the password.
  * Every failure path raises with a fixed message.  `security` writes the
    password to stdout, and we never put child stdout/stderr into an
    exception, because a partial read would leak the very thing we are
    protecting.
  * Nothing here writes to disk.  Session cookies for sites that need them go
    through the same store (kind="session"), not into a temp file.

Callers that need to type a secret into a page should keep the value in a
local variable and drop it as soon as possible; see `with_secret`.
"""

from __future__ import annotations

import contextlib
import secrets
import string
import subprocess
from dataclasses import dataclass, field

__all__ = [
    "Secret",
    "VaultError",
    "VaultUnavailable",
    "VaultMissing",
    "VaultDuplicate",
    "KeychainVault",
    "generate_password",
    "SERVICE_PREFIX",
]

# Every item this project writes is namespaced, so a stray `security` query
# cannot accidentally land on an unrelated item, and an operator can list
# everything JARVIS owns with one prefix match.
SERVICE_PREFIX = "jarvis."

_PLACEHOLDER = "<secret>"

# `security` exits 44 for "item could not be found".
_EXIT_NOT_FOUND = 44


class VaultError(Exception):
    """Base class. Messages are fixed strings - never interpolated secrets."""


class VaultUnavailable(VaultError):
    """The keychain could not be reached (locked, missing binary, sandbox)."""


class VaultMissing(VaultError):
    """No item exists for this service/account."""


class VaultDuplicate(VaultError):
    """An item already exists and overwrite was not requested."""


@dataclass(frozen=True)
class Secret:
    """A secret that refuses to be printed.

    `reveal()` is the only way out, and it is deliberately a named method so
    that every call site is greppable during review.
    """

    _value: str = field(repr=False)

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return _PLACEHOLDER

    __str__ = __repr__

    def __format__(self, spec: str) -> str:  # f"{secret}" -> placeholder
        return _PLACEHOLDER

    def __eq__(self, other: object) -> bool:
        # Compare through reveal only against another Secret; comparing to a
        # bare string would invite `if password == "..."` in tests and shells.
        if not isinstance(other, Secret):
            return NotImplemented
        return secrets.compare_digest(self._value, other._value)

    def __hash__(self) -> int:
        return hash(self._value)  # non-reversible, needed for dict keys


def generate_password(length: int = 24) -> Secret:
    """A strong password for a site JARVIS registers on its own.

    Alphanumeric only: several sites still reject punctuation, and a rejected
    password at signup time is worse than 24 unambiguous alphanumerics
    (about 143 bits for the default length).
    """
    if length < 16:
        raise ValueError("length must be at least 16")
    alphabet = string.ascii_letters + string.digits
    return Secret("".join(secrets.choice(alphabet) for _ in range(length)))


def _service(name: str) -> str:
    """Normalise a service name into the project namespace."""
    name = name.strip()
    if not name:
        raise ValueError("service name required")
    return name if name.startswith(SERVICE_PREFIX) else SERVICE_PREFIX + name


class KeychainVault:
    """Thin, defensive wrapper over `security`(1).

    Only four operations exist - has, get, put, delete - because every extra
    operation is another place a secret could escape. `put` shells out with
    the password on the child's stdin (`-w` with no argument prompts for it),
    never as an argv element: argv is visible to every process on the box via
    `ps`.
    """

    def __init__(self, binary: str = "/usr/bin/security", timeout: float = 10.0):
        self._binary = binary
        self._timeout = timeout

    # -- reads ---------------------------------------------------------

    def has(self, service: str, account: str) -> bool:
        proc = self._run(
            ["find-generic-password", "-s", _service(service), "-a", account],
            capture=False,
        )
        return proc.returncode == 0

    def get(self, service: str, account: str) -> Secret:
        proc = self._run(
            ["find-generic-password", "-s", _service(service), "-a", account, "-w"],
            capture=True,
        )
        if proc.returncode == _EXIT_NOT_FOUND:
            # Deliberately does not echo the account: it is the login name.
            raise VaultMissing("no keychain item for this service")
        if proc.returncode != 0:
            raise VaultUnavailable("keychain read failed")
        # `security -w` appends one newline.
        out: str = proc.stdout or ""
        value = out[:-1] if out.endswith("\n") else out
        if not value:
            raise VaultMissing("empty keychain item")
        return Secret(value)

    # -- writes --------------------------------------------------------

    def put(self, service: str, account: str, secret: Secret, *,
            overwrite: bool = False) -> None:
        if overwrite:
            # `security ... -w <no value> -U` cannot update: with an
            # interactive password prompt it still takes the create path and
            # fails with "The specified item already exists". Delete first;
            # the window where the item is missing is a few milliseconds and
            # only ever affects a value we are replacing anyway.
            self.delete(service, account)
        argv = ["add-generic-password", "-s", _service(service), "-a", account,
                "-w"]
        # The password goes in on stdin so it never appears in argv or in the
        # process list; `security` prompts for it exactly once when -w has no
        # value.
        proc = self._run(argv, capture=False, stdin=secret.reveal() + "\n")
        if proc.returncode != 0:
            # Exit 45 is "item already exists". `security` is not precise
            # about it across versions, so we report it as a duplicate only
            # when no overwrite was requested and the item is now present.
            if not overwrite and self.has(service, account):
                raise VaultDuplicate("keychain item already exists")
            raise VaultUnavailable("keychain write failed")

    def delete(self, service: str, account: str) -> bool:
        proc = self._run(
            ["delete-generic-password", "-s", _service(service), "-a", account],
            capture=False,
        )
        return proc.returncode == 0

    # -- plumbing ------------------------------------------------------

    def _run(self, argv: list[str], *, capture: bool,
             stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        cmd = [self._binary, *argv]
        try:
            return subprocess.run(
                cmd,
                input=stdin,
                stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,  # never surfaces a partial secret
                text=True,
                timeout=self._timeout,
                check=False,
            )
        except FileNotFoundError:
            raise VaultUnavailable("security(1) not available") from None
        except subprocess.TimeoutExpired:
            raise VaultUnavailable("keychain timed out") from None
        except OSError:
            raise VaultUnavailable("keychain could not be reached") from None


@contextlib.contextmanager
def with_secret(vault: KeychainVault, service: str, account: str):
    """Read a secret, hand it to the caller, and drop the reference after.

    Python cannot scrub a str from memory, but keeping the usable value inside
    one `with` block makes the window small and the call sites auditable.
    """
    secret = vault.get(service, account)
    try:
        yield secret
    finally:
        del secret

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "alipay_vault",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
