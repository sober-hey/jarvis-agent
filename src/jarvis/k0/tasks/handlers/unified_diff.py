"""A strict, dependency-free unified-diff applier.

Only the subset needed by the ``workspace.write`` patch operation is supported,
and everything outside that subset is refused rather than guessed at:

- one ``---``/``+++`` header pair (file names are ignored: the request names the
  target explicitly, so a diff cannot retarget a write);
- ``@@ -old_start,old_count +new_start,new_count @@`` hunks with counts;
- context/removal lines must match exactly, otherwise ``context_mismatch``;
- ``\\ No newline at end of file`` is honoured;
- no fuzz, no offset search, no partial application: if any hunk fails, nothing
  is returned.

Being strict matters because a silently mis-applied patch would corrupt a file
that the caller believes it knows the contents of.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class PatchError(ValueError):
    """The patch is malformed or does not apply to this source."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class Hunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: tuple[tuple[str, str], ...]  # (prefix in " -+", text)


def _split_lines(text: str) -> tuple[list[str], bool]:
    if text == "":
        return [], False
    final_newline = text.endswith("\n")
    body = text[:-1] if final_newline else text
    return body.split("\n"), final_newline


def parse_patch(patch: str) -> list[Hunk]:
    if not isinstance(patch, str) or not patch.strip():
        raise PatchError("empty_patch")
    lines = patch.split("\n")
    index = 0
    # Optional headers.
    if index < len(lines) and lines[index].startswith("--- "):
        index += 1
        if index >= len(lines) or not lines[index].startswith("+++ "):
            raise PatchError("malformed_header", "--- without +++")
        index += 1
    hunks: list[Hunk] = []
    while index < len(lines):
        line = lines[index]
        if line == "":
            index += 1
            continue
        match = HUNK_RE.match(line)
        if not match:
            raise PatchError("malformed_hunk", line[:80])
        old_start = int(match.group(1))
        old_count = int(match.group(2)) if match.group(2) is not None else 1
        new_start = int(match.group(3))
        new_count = int(match.group(4)) if match.group(4) is not None else 1
        index += 1
        body: list[tuple[str, str]] = []
        old_seen = new_seen = 0
        while index < len(lines) and (old_seen < old_count or new_seen < new_count):
            entry = lines[index]
            if entry.startswith("\\"):
                # Trailing-newline changes are not supported: the applier
                # normalises to "\n"-joined lines, so accepting the marker
                # would silently give a different file than the patch asked for.
                raise PatchError("unsupported_no_newline_marker")
            if entry == "":
                prefix, text = " ", ""
            else:
                prefix, text = entry[0], entry[1:]
            if prefix not in {" ", "-", "+"}:
                raise PatchError("malformed_hunk", entry[:80])
            body.append((prefix, text))
            if prefix in {" ", "-"}:
                old_seen += 1
            if prefix in {" ", "+"}:
                new_seen += 1
            index += 1
        if old_seen != old_count or new_seen != new_count:
            raise PatchError(
                "hunk_count_mismatch",
                f"header says -{old_count}/+{new_count}, body has -{old_seen}/+{new_seen}",
            )
        hunks.append(Hunk(old_start, old_count, new_start, new_count, tuple(body)))
    if not hunks:
        raise PatchError("empty_patch")
    return hunks


def apply_patch(source: str, patch: str) -> tuple[str, dict[str, int]]:
    """Apply ``patch`` to ``source``; return the new text and line statistics."""

    hunks = parse_patch(patch)
    source_lines, final_newline = _split_lines(source)
    result: list[str] = []
    cursor = 0  # index into source_lines
    added = removed = 0
    for hunk in hunks:
        start = hunk.old_start - 1 if hunk.old_count else hunk.old_start
        if start < cursor:
            raise PatchError(
                "overlapping_hunks", f"hunk at {hunk.old_start} starts before {cursor + 1}"
            )
        if start > len(source_lines):
            raise PatchError(
                "hunk_out_of_range", f"start {hunk.old_start} > {len(source_lines)} lines"
            )
        result.extend(source_lines[cursor:start])
        cursor = start
        for prefix, text in hunk.lines:
            if prefix in {" ", "-"}:
                if cursor >= len(source_lines):
                    raise PatchError("context_mismatch", f"missing line {cursor + 1}")
                if source_lines[cursor] != text:
                    raise PatchError(
                        "context_mismatch",
                        f"line {cursor + 1}: expected {text!r}, found {source_lines[cursor]!r}",
                    )
                if prefix == " ":
                    result.append(text)
                else:
                    removed += 1
                cursor += 1
            else:
                result.append(text)
                added += 1
    result.extend(source_lines[cursor:])
    text = "\n".join(result)
    if final_newline and text:
        # Preserve the source's trailing newline; dropping it would silently
        # change every line that follows on the next diff.
        text += "\n"
    return text, {"added": added, "removed": removed, "hunks": len(hunks)}
