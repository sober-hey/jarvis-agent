#!/usr/bin/env python3
"""One-shot operator tool: shrink ``reflections.source_digest`` (see packaging/reflection_digest.py).

Never part of the daemon. Runs against an explicit database file; the production
data root is refused unless ``--allow-production`` is given so that a rehearsal
copy cannot be confused with the real ``/var/lib/jarvis``.

Example (rehearsal on a copy):

    python3 scripts/migrate_reflection_source_digest.py \
        --db /var/tmp/mh-rehearsal/reflection.db \
        --backup-dir /var/tmp/mh-rehearsal/backup

Rollback is "stop the daemon, copy the snapshot printed as ``backup`` back over
the database". ``--verify-manifest`` re-proves a finished run against that
snapshot row by row.
"""

from __future__ import annotations

# Direct script execution must also find the shared product layout.
import sys as _site_sys
from pathlib import Path as _SitePath

_site_repo = next(
    p for p in _SitePath(__file__).resolve().parents if (p / "packaging/site_paths.py").is_file()
)
_site_sys.path.insert(0, str(_site_repo / "packaging"))
import argparse  # noqa: E402
import json  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

from site_paths import site_path as _site_path  # noqa: E402

PACKAGING = Path(__file__).resolve().parent.parent / "packaging"
sys.path.insert(0, str(PACKAGING))

import reflection_digest  # noqa: E402

FORBIDDEN_ROOTS = (Path(_site_path("/var/lib/jarvis")), Path(_site_path("/opt/jarvis")))


def _guard(path: Path, allow_production: bool) -> None:
    resolved = path.resolve()
    if allow_production:
        return
    for root in FORBIDDEN_ROOTS:
        if resolved == root or root in resolved.parents:
            raise SystemExit(
                f"refusing to migrate {resolved}: production path; hand this to Hermes "
                "or pass --allow-production explicitly"
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--backup-dir", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-vacuum", action="store_true")
    parser.add_argument("--allow-production", action="store_true")
    parser.add_argument("--verify-manifest", type=Path, default=None)
    parser.add_argument("--backup-db", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.verify_manifest is not None:
        if args.backup_db is None:
            raise SystemExit("--verify-manifest needs --backup-db")
        result = reflection_digest.verify_manifest(args.backup_db, args.verify_manifest)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1

    _guard(args.db, args.allow_production)
    report = reflection_digest.migrate_database(
        args.db, backup_dir=args.backup_dir, vacuum=not args.no_vacuum, dry_run=args.dry_run
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    # Idempotent re-run (every row already a summary) and a real migration both
    # succeed with 0; only rows we could NOT migrate (an unknown source_digest
    # format) are an actionable error worth a distinct 2. Exceptions unwind to
    # the interpreter and exit 1.
    if any(row["reason"] != "already-summary" for row in report["skipped"]):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
