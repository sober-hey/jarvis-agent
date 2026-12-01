"""Vendor .ps1 files must be checked out byte-identical to what is committed (LF).

VENDOR_MANIFEST.json's tree hash is over the committed bytes. The vendored
``components/agent_engine/upstream/.gitattributes`` says ``*.ps1 text eol=crlf``, and a
nested .gitattributes outranks any root-level rule, so on a fresh checkout/worktree git
converts the 37 vendor .ps1 files to CRLF and ``engine_entry.verify_vendor`` refuses the
engine ("Fixed vendor manifest mismatch").

The vendor tree is hash-pinned, so the nested file cannot be edited. The override lives in
the repository's ``info/attributes`` (shared by every worktree of the repo):

    components/agent_engine/upstream/**/*.ps1 -text -eol
    components/agent_engine/upstream/*.ps1 -text -eol

This test fails on any checkout that lacks that override.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENDOR = "components/agent_engine/upstream"


def test_vendor_ps1_checked_out_without_eol_conversion():
    done = subprocess.run(
        ["git", "ls-files", "--eol", "-z", "--", f"{VENDOR}/*.ps1"],
        cwd=ROOT, capture_output=True, check=True, timeout=60,
    )
    rows = [r for r in done.stdout.decode("utf-8").split("\0") if r]
    assert rows, "no vendor .ps1 files tracked"
    bad = [r for r in rows if not (r.startswith("i/lf ") and " w/lf " in r)]
    assert not bad, f"vendor .ps1 eol-converted on checkout ({len(bad)}): {bad[:3]}"


def test_vendor_manifest_verifies_on_this_checkout():
    import engine_entry

    report = engine_entry.verify_vendor()
    assert report["file_count"] == 18556
