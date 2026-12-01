"""Deployment-authoritative provenance for builtin skills.

``BUILTIN_SKILLS`` is the only place a skill can be granted the host
environment.  It maps a builtin skill name to the SHA-256 of the ``skill.py``
bytes shipped with this code, and it lives in the repository, not in the
skills root: a draft that can write manifests or skill code can never add
itself here.  The loader compares the hash of the bytes it is about to launch
against the value listed below before it skips isolation, so a name alone is
not enough -- replacing a trusted skill's implementation withdraws the trust.

Keep the mapping in sync with what is actually deployed.  A name that is
listed here but whose bytes differ is simply isolated (fail closed); a name
that is *not* listed runs isolated by default.  As of this commit the
production host has no installed builtin skills (``~/.jarvis/skills`` holds
only ``registry.db`` and the registry has zero rows), so the mapping is empty
and every installed skill stays isolated.

To add an entry, hash the exact shipped bytes::

    python -c "import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())" path/to/skill.py
"""

from __future__ import annotations

import re

# name -> sha256(skill.py bytes), supplied by the embedding deployment.
BUILTIN_SKILLS: dict[str, str] = {}

_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


def is_sha256_hex(value: object) -> bool:
    """True for a lowercase 64-character SHA-256 hex digest."""
    return isinstance(value, str) and _SHA256_HEX.fullmatch(value) is not None


def self_evaluate() -> dict[str, object]:
    """Report whether every deployment-authorized hash entry is well-formed."""
    invalid = sorted(
        name for name, digest in BUILTIN_SKILLS.items()
        if not name or not is_sha256_hex(digest)
    )
    return {
        "ok": not invalid,
        "authorized_count": len(BUILTIN_SKILLS),
        "invalid_names": invalid,
    }
