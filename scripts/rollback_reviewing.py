#!/usr/bin/env python3
"""Quarantine REVIEWING jobs before reverting to code without review lanes.

Stop all K0 writers first. Dry-run: python scripts/rollback_reviewing.py DB
Apply explicitly: python scripts/rollback_reviewing.py DB --apply
Include separate ledgers explicitly with --task-database TASKS --k1-database K1.
CLI apply refuses unless systemctl proves jarvis-daemon inactive/failed; stop all
other writers manually too. Attached ledgers share rollback on SQL errors, but
WAL mode does not guarantee cross-file atomicity after a host crash: back up all
ledgers before applying. Pending results are quarantined, never re-executed.
No executor imports, schema changes, result deletion or automatic execution.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import time
from pathlib import Path


def _task_checkpoints(db, schema):
    matches = []
    for task in db.execute(
        f"SELECT task_id,revision FROM {schema}.tasks WHERE state='running'"
    ).fetchall():
        tid, revision = task
        rows = db.execute(
            f"SELECT payload FROM {schema}.task_events WHERE task_id=? AND revision=?"
            " AND event='review_pending' ORDER BY id DESC",
            (tid, revision),
        )
        for (raw,) in rows:
            try:
                payload = json.loads(raw)
                aid, result = payload["attempt_id"], payload["result"]
                if (
                    not isinstance(result, dict)
                    or result.get("attempt_id") != aid
                    or result.get("revision") != revision
                ):
                    continue
                valid = db.execute(
                    f"SELECT 1 FROM {schema}.task_attempts WHERE attempt_id=?"
                    " AND task_id=? AND revision=? AND state='completed'",
                    (aid, tid, revision),
                ).fetchone()
                if valid:
                    matches.append((tid, revision, aid))
                    break
            except (ValueError, TypeError, KeyError):
                continue
    return matches


def rollback_reviewing(
    database: str | Path,
    *,
    apply: bool = False,
    task_database: str | Path | None = None,
    k1_database: str | Path | None = None,
) -> dict:
    mode = "?mode=rw" if apply else "?mode=ro"
    uri = Path(database).resolve().as_uri() + mode
    db = sqlite3.connect(uri, uri=True, timeout=30, isolation_level=None)
    try:
        task_schema = None
        if task_database is not None:
            if Path(task_database).resolve() == Path(database).resolve():
                task_schema = "main"
            else:
                db.execute(
                    "ATTACH DATABASE ? AS task_rollback",
                    (Path(task_database).resolve().as_uri() + mode,),
                )
                task_schema = "task_rollback"
        k1_schema = None
        if k1_database is not None:
            if Path(k1_database).resolve() == Path(database).resolve():
                k1_schema = "main"
            elif (
                task_database is not None
                and Path(k1_database).resolve() == Path(task_database).resolve()
            ):
                k1_schema = task_schema
            else:
                db.execute(
                    "ATTACH DATABASE ? AS k1_rollback",
                    (Path(k1_database).resolve().as_uri() + mode,),
                )
                k1_schema = "k1_rollback"
        # Lock before selecting: conversion and its append-only receipts are one batch.
        db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        jobs = [
            row[0]
            for row in db.execute(
                "SELECT job_id FROM k0_jobs WHERE state='REVIEWING' ORDER BY job_id"
            )
        ]
        at_ms = time.time_ns() // 1_000_000
        if apply:
            payload = json.dumps(
                {
                    "from_state": "REVIEWING",
                    "to_state": "UNKNOWN",
                    "reason": "code rollback; execution completed but review not accepted; do not replay",
                },
                sort_keys=True,
            )
            for job_id in jobs:
                db.execute(
                    "UPDATE k0_jobs SET state='UNKNOWN', finished_ms=COALESCE(finished_ms, ?),"
                    " error_code='rollback_reviewing', error_detail=?"
                    " WHERE job_id=? AND state='REVIEWING'",
                    (
                        at_ms,
                        "execution completed; review pending at rollback; do not replay",
                        job_id,
                    ),
                )
                db.execute(
                    "INSERT INTO k0_job_events (job_id,event,actor,payload_json,at_ms)"
                    " VALUES (?, 'rollback.reviewing', 'rollback', ?, ?)",
                    (job_id, payload, at_ms),
                )
        checkpoints = _task_checkpoints(db, task_schema) if task_schema else []
        if apply:
            for tid, revision, aid in checkpoints:
                db.execute(
                    f"UPDATE {task_schema}.tasks SET state='waiting_sir',state_seq=state_seq+1,"
                    "updated_at=?,error='rollback_reviewing' WHERE task_id=? AND state='running' AND revision=?",
                    (at_ms / 1000, tid, revision),
                )
                db.execute(
                    f"INSERT INTO {task_schema}.task_events(task_id,revision,event,payload,at)"
                    " VALUES (?,?,'rollback.reviewing',?,?)",
                    (
                        tid,
                        revision,
                        json.dumps(
                            {
                                "from_state": "running",
                                "to_state": "waiting_sir",
                                "attempt_id": aid,
                                "reason": "review pending at code rollback; do not replay",
                            },
                            sort_keys=True,
                        ),
                        at_ms / 1000,
                    ),
                )
        reviews = []
        if k1_schema:
            # Include jobs quarantined by an earlier run that omitted this K1 ledger.
            # Other UNKNOWN causes are not evidence of review rollback.
            job_set = set(jobs)
            job_set.update(
                row[0]
                for row in db.execute(
                    "SELECT job_id FROM k0_jobs WHERE state='UNKNOWN' AND error_code='rollback_reviewing'"
                )
            )
            reviews = [
                (review_id,)
                for review_id, job_id in db.execute(
                    f"SELECT review_id,job_id FROM {k1_schema}.k1_self_reviews WHERE outcome='planned'"
                )
                if job_id in job_set
            ]
        if apply:
            for (review_id,) in reviews:
                db.execute(
                    f"UPDATE {k1_schema}.k1_self_reviews SET outcome='unknown',updated_ms=?"
                    " WHERE review_id=? AND outcome='planned'",
                    (at_ms, review_id),
                )
                db.execute(
                    f"INSERT INTO {k1_schema}.k1_events(approval_id,event,created_ms,payload_json)"
                    " VALUES (?,'self_review.outcome',?,?)",
                    (
                        review_id,
                        at_ms,
                        json.dumps(
                            {
                                "state": "UNKNOWN",
                                "error_code": "rollback_reviewing",
                                "outcome": "unknown",
                            },
                            sort_keys=True,
                        ),
                    ),
                )
        db.execute("COMMIT")
        return {
            "dry_run": not apply,
            "matched": len(jobs),
            "changed": len(jobs) if apply else 0,
            "task_matched": len(checkpoints),
            "task_changed": len(checkpoints) if apply else 0,
            "k1_matched": len(reviews),
            "k1_changed": len(reviews) if apply else 0,
        }
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "database", type=Path, help="existing K0 SQLite journal (no default production path)"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="atomically quarantine REVIEWING rows; stop K0 writers first",
    )
    parser.add_argument(
        "--task-database",
        type=Path,
        help="existing TaskPool ledger; explicitly include pending checkpoints",
    )
    parser.add_argument(
        "--k1-database", type=Path, help="existing K1 approval ledger; backfill planned receipts"
    )
    args = parser.parse_args()
    if args.apply:
        try:
            service = subprocess.run(
                ["systemctl", "is-active", "jarvis-daemon"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            parser.error(f"cannot verify jarvis-daemon stopped: {type(exc).__name__}")
        if service.returncode != 3 or service.stdout.strip() not in {"inactive", "failed"}:
            parser.error("refusing --apply: jarvis-daemon must be stopped (systemctl is-active)")
    print(
        json.dumps(
            rollback_reviewing(
                args.database,
                apply=args.apply,
                task_database=args.task_database,
                k1_database=args.k1_database,
            ),
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
