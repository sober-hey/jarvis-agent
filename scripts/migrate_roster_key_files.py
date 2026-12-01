#!/usr/bin/env python3
"""List (and optionally drop) roster entries disabled by the key_file migration.

The roster used to accept any absolute ``key_file`` path; it now requires the
file name to be in ``model_roster.KEY_FILE_HOSTS``.  Loading is lenient: such
entries are marked ``disabled`` and skipped, the rest of the roster keeps
working (red team rc2 medium).  This script is the migration step:

* default: print the disabled entries as JSON, touching nothing;
* ``--drop-disabled``: remove them through the audited commit path
  (``model_roster.drop_disabled``), so the roster stops warning on every load.

It never prints key material — only relay/model names and reason codes.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "packaging"))

import model_roster  # noqa: E402


def _root(value: str | None) -> Path:
    if value:
        return Path(value).expanduser()
    env = (os.environ.get("JARVIS_DATA_ROOT") or os.environ.get("JARVIS_LOOP_DATA") or "").strip()
    if env:
        return Path(env).expanduser()
    return model_roster.default_data_root()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root", default=None, help="data root (default: JARVIS_DATA_ROOT/JARVIS_HOME)"
    )
    parser.add_argument(
        "--drop-disabled",
        action="store_true",
        help="remove disabled entries through the audited commit path",
    )
    parser.add_argument("--json", action="store_true", help="print the plan as JSON")
    args = parser.parse_args(argv)

    root = _root(args.root)
    roster = model_roster.load_existing(root)
    if roster is None:
        print(json.dumps({"root": str(root), "roster": None, "disabled": {}}))
        return 0

    disabled = dict(sorted(roster.disabled.items()))
    if args.drop_disabled:
        dropped = model_roster.drop_disabled(root, reason="migrate roster key_file binding")
        payload = {"root": str(root), "disabled": disabled, "dropped": dropped}
    else:
        payload = {"root": str(root), "disabled": disabled, "dropped": None}

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"roster: {model_roster.roster_path(root)}")
        if not disabled:
            print("no disabled entries")
        for key, reason in disabled.items():
            print(f"  disabled {key}: {reason}")
        if args.drop_disabled:
            print(
                "dropped: "
                + ", ".join(f"{kind}={len(names)}" for kind, names in payload["dropped"].items())
            )
        elif disabled:
            print("re-run with --drop-disabled to remove them (audited commit)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
