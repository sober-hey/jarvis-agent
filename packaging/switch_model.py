#!/usr/bin/env python3
"""Fail-closed, offline-safe model-route migration for JARVIS data roots.

The command is dry-run by default.  ``--apply`` requires explicit operator
consent and explicit data roots; production application is intentionally not
performed by this task.  Use it only after an independent maintenance window.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import stat
import tempfile
import time
from collections.abc import Generator, Mapping
from pathlib import Path
from typing import Any, cast

import product_config

VERSION = 1
ENGINE_RELATIVE = Path("engine-home/config.yaml")
# Every state chat_launcher can leave on disk. "resolved" (an unknown reconciled after
# the fact) and "local_invalid" (refused before dispatch) are settled, so they must not
# be mistaken for a corrupt ledger; only "started" still blocks a migration.
_ALLOWED_LEDGER_STATES = {"started", "completed", "unknown", "resolved", "local_invalid"}
Report = dict[str, Any]


class MigrationError(RuntimeError):
    """A migration precondition or safe-write check failed."""


def _sha_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _private(path: Path, *, directory: bool) -> None:
    try:
        info = path.stat()
    except OSError as exc:
        raise MigrationError("migration path is not readable") from exc
    wanted = stat.S_ISDIR if directory else stat.S_ISREG
    if not wanted(info.st_mode) or info.st_uid != os.getuid():
        raise MigrationError("migration paths must be owned by the current user")
    if directory:
        if stat.S_IMODE(info.st_mode) != 0o700:
            raise MigrationError("migration directories must be mode 0700")
    elif stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
        raise MigrationError("migration files must be regular 0600 files")


def _safe_existing(path: Path, *, directory: bool = False) -> Path:
    # 2026-11-16 自查：统一 path_guard（系统别名放行，用户软链仍拒）。
    from path_guard import reject_symlinks
    path = path.absolute()
    reject_symlinks(path, "symlink paths are rejected")
    if not path.exists():
        raise MigrationError("migration path is missing")
    _private(path, directory=directory)
    return path


def _safe_child(path: Path, *, directory: bool = False) -> Path:
    from path_guard import reject_symlinks
    path = path.absolute()
    reject_symlinks(path, "symlink paths are rejected")
    if path.exists():
        _private(path, directory=directory)
    return path


def _canonical_config(values: Mapping[str, object]) -> bytes:
    return json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def expected_engine(values: Mapping[str, object], root: Path | None = None) -> bytes:
    """Return precisely the generated engine JSON used by chat_launcher.

    Includes the derived sections (media plug-ins when the mode is on, the
    auxiliary block from policy) because this is the text written to a root;
    fingerprints and settled-checks use :func:`expected_engine_identity`
    instead, so a mode/policy change never looks like a route change.
    """
    return product_config.engine_pin_text(
        values,
        plugins=product_config.media_plugin_dirs(),
        auxiliary=product_config.engine_auxiliary(root=root),
    ).encode()


def expected_engine_identity(values: Mapping[str, object]) -> str:
    """Comparison key of the route identity (no derived sections)."""
    return product_config.engine_pin_identity_key(values)


def _validate_apply_scope(config_path: Path, candidate_path: Path, roots: list[Path]) -> None:
    """Reject symlinked paths; explicit --apply is the production consent gate."""
    paths = [config_path, candidate_path, *roots]
    from path_guard import reject_symlinks
    for path in paths:
        reject_symlinks(path.absolute(), "--apply refuses symlink paths")


def discover_runtime_roots(
    config_path: Path, explicit_roots: list[Path] | None = None
) -> list[Path]:
    """Discover source-configured roots without creating or changing anything."""
    if explicit_roots:
        roots = [Path(value).absolute() for value in explicit_roots]
    else:
        home = config_path.absolute().parent
        candidates = [
            home,
            home / "loop-data",
            home / "sessions",
            home / "tasks",
        ]
        env_home = os.environ.get("JARVIS_HOME")
        if env_home:
            candidates.extend([Path(env_home).absolute(), Path(env_home).absolute() / "loop-data"])
        roots = candidates
    result: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        root = root.absolute()
        if root in seen:
            continue
        seen.add(root)
        if not root.exists():
            continue
        _safe_existing(root, directory=True)
        result.append(root)
    return result


@contextlib.contextmanager
def _lock(path: Path, *, create: bool) -> Generator[int, None, None]:
    path = _safe_child(path)
    flags = os.O_RDWR | (os.O_CREAT if create else 0) | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise MigrationError("migration lock is unavailable") from exc
    try:
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise MigrationError("migration lock is busy") from exc
        yield fd
    finally:
        os.close(fd)


def _lock_all(config_path: Path, roots: list[Path]) -> contextlib.ExitStack:
    stack = contextlib.ExitStack()
    try:
        # Stable order prevents two migrations from deadlocking each other.
        paths = [config_path.with_name("." + config_path.name + ".lock")]
        paths.extend(root / "launcher-session.lock" for root in roots)
        for path in sorted({p.absolute() for p in paths}, key=str):
            stack.enter_context(_lock(path, create=True))
        return stack
    except BaseException:
        stack.close()
        raise


def _check_ledgers(roots: list[Path]) -> None:
    for root in roots:
        directory = root / "launcher-attempts"
        if not directory.exists():
            continue
        _safe_existing(directory, directory=True)
        for path in sorted(directory.iterdir(), key=lambda item: item.name):
            if path.is_symlink() or not path.is_file():
                raise MigrationError("attempt ledger contains an unsafe entry")
            _private(path, directory=False)
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise MigrationError("attempt ledger is corrupt") from exc
            if not isinstance(payload, dict):
                raise MigrationError("attempt ledger is corrupt")
            record = cast(dict[str, object], payload)
            if record.get("state") not in _ALLOWED_LEDGER_STATES:
                raise MigrationError("attempt ledger is corrupt")
            if record.get("state") == "started":
                raise MigrationError("a started attempt makes migration unsafe")


def _existing_engine_files(roots: list[Path]) -> list[Path]:
    files: list[Path] = []
    for root in roots:
        engine = root / ENGINE_RELATIVE
        if engine.exists():
            _safe_existing(engine)
            files.append(engine)
    return files


def _route_engines(snapshot: product_config.ConfigSnapshot) -> set[str]:
    """Route identities any route of this config may legitimately have left (A2).

    A daemon with approved fallbacks may leave a root pinned to a backup route
    of the CURRENT config; that is a settled state, not a mismatch.
    """
    return {expected_engine_identity(snapshot.values)} | {
        expected_engine_identity(item.values) for item in snapshot.fallbacks
    }


def _engine_settled(engine: Path, route_identities: set[str]) -> bool:
    """Is this root's engine pin a state the current config may have left?

    Either a route of the current config, or (A2) any route recorded as
    approved in that root's own ``route-group.json`` -- a root the daemon left
    on a backup route whose fallback entry was edited or removed since. A
    malformed record approves nothing extra. Only the route identity is
    compared, so a media-mode or auxiliary-policy section in the file does not
    block a legitimate migration.
    """
    try:
        text = engine.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    identity = product_config.engine_pin_identity_of_text(text)
    if identity is not None and identity in route_identities:
        return True
    try:
        record = product_config.read_route_group(engine.parent.parent)
    except (product_config.ConfigError, OSError):
        return False
    digest = product_config.engine_pin_identity_digest_of_text(text)
    return record is not None and digest is not None and digest in record.engine_pins


def _group_pin_bytes(snapshot: product_config.ConfigSnapshot) -> bytes:
    routes = (snapshot.values, *(item.values for item in snapshot.fallbacks))
    return product_config.route_group_pin_bytes(
        product_config.snapshot_route_digests(snapshot),
        [product_config.engine_pin_identity_sha256(values) for values in routes],
    )


def _existing_group_pins(roots: list[Path]) -> list[Path]:
    pins: list[Path] = []
    for root in roots:
        pin = root / product_config.ROUTE_GROUP_PIN
        if pin.exists() or pin.is_symlink():
            _safe_existing(pin)
            pins.append(pin)
    return pins


def _atomic_bytes(path: Path, payload: bytes) -> None:
    parent = _safe_existing(path.parent, directory=True)
    fd, temporary = tempfile.mkstemp(prefix=".migration-", dir=parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        dir_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    finally:
        Path(temporary).unlink(missing_ok=True)


def _backup_file(source: Path, destination: Path) -> None:
    payload = source.read_bytes()
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(destination.parent, 0o700)
    _atomic_bytes(destination, payload)


def _manifest_dir(config_path: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime()) + "-" + os.urandom(3).hex()
    target = config_path.parent / "model-migrations" / stamp
    target.mkdir(mode=0o700, parents=True, exist_ok=False)
    return target


def _read_candidate(candidate_path: Path, test_port: int | None) -> product_config.ConfigSnapshot:
    try:
        return product_config.read_config(candidate_path, test_port=test_port)
    except (product_config.ConfigError, OSError, TypeError) as exc:
        raise MigrationError("candidate route is invalid") from exc


def _read_current(config_path: Path, test_port: int | None) -> product_config.ConfigSnapshot:
    try:
        # Runtime view (A2): a broken backup entry must not block the very
        # migration that repairs or removes it; the primary must still be valid.
        return product_config.read_config(
            config_path, test_port=test_port, strict_fallbacks=False
        )
    except (product_config.ConfigError, OSError, TypeError) as exc:
        raise MigrationError("current route is invalid") from exc


def migrate(
    candidate_path: Path,
    *,
    config_path: Path | None = None,
    data_roots: list[Path] | None = None,
    apply: bool = False,
    test_port: int | None = None,
) -> Report:
    """Plan or apply a route migration after strict precondition checks."""
    config_path = (config_path or product_config.default_config_path()).absolute()
    candidate_path = candidate_path.absolute()
    if apply:
        if not data_roots:
            raise MigrationError("--apply requires explicit --data-root values")
        _validate_apply_scope(config_path, candidate_path, [Path(p).absolute() for p in data_roots])
    roots = discover_runtime_roots(config_path, data_roots)
    if not roots:
        raise MigrationError("no existing runtime roots were discovered")
    current = _read_current(config_path, test_port)
    candidate = _read_candidate(candidate_path, test_port)
    old_document_sha = current.document_sha256
    new_values = product_config.document_values(candidate)
    old_engines = _route_engines(current)
    # Report value only; each root's file is written with its own policy below.
    new_engine = expected_engine(candidate.values)
    # A2: approving a backup-route group is part of this explicit migration;
    # the daemon never pins a new group onto an existing root by itself.
    new_group_pin = _group_pin_bytes(candidate) if candidate.fallbacks else None
    engine_files = _existing_engine_files(roots)
    if not all(_engine_settled(path, old_engines) for path in engine_files):
        raise MigrationError("existing engine configuration does not match current route")
    report: Report = {
        "version": VERSION,
        "status": "apply_pending" if apply else "dry_run",
        "config_path": str(config_path),
        "roots": [str(root) for root in roots],
        "engine_files": [str(path) for path in engine_files],
        "old_config_sha256": current.sha256,
        "new_config_sha256": candidate.sha256,
        "old_engine_sha256": _sha_bytes(expected_engine(current.values)),
        "new_engine_sha256": _sha_bytes(new_engine),
    }
    if current.fallbacks or candidate.fallbacks:
        # Only present for grouped configs, so single-route reports are unchanged.
        report["old_document_sha256"] = old_document_sha
        report["new_document_sha256"] = candidate.document_sha256
        report["new_route_group_sha256"] = (
            product_config.route_group_sha256(product_config.snapshot_route_digests(candidate))
            if candidate.fallbacks
            else None
        )
    if not apply:
        return report
    with _lock_all(config_path, roots):
        # Re-read all guarded state after acquiring every lock.
        _check_ledgers(roots)
        current = _read_current(config_path, test_port)
        if current.document_sha256 != old_document_sha:
            raise MigrationError("current route changed while migration was preparing")
        engine_files = _existing_engine_files(roots)
        if not all(_engine_settled(path, old_engines) for path in engine_files):
            raise MigrationError("engine configuration changed or mismatches current route")
        group_pins = _existing_group_pins(roots)
        migration_dir = _manifest_dir(config_path)
        backup_dir = migration_dir / "backup"
        backup_dir.mkdir(mode=0o700)
        backup_paths: dict[str, str] = {}
        _backup_file(config_path, backup_dir / "config.json")
        backup_paths[str(config_path)] = str(backup_dir / "config.json")
        engine_originals = {engine: engine.read_bytes() for engine in engine_files}
        for index, engine in enumerate(engine_files):
            backup = backup_dir / f"engine-{index:03d}.config.yaml"
            _backup_file(engine, backup)
            backup_paths[str(engine)] = str(backup)
        pin_originals = {pin: pin.read_bytes() for pin in group_pins}
        for index, pin in enumerate(group_pins):
            backup = backup_dir / f"route-group-{index:03d}.json"
            _backup_file(pin, backup)
            backup_paths[str(pin)] = str(backup)
        target_pins = [root / product_config.ROUTE_GROUP_PIN for root in roots]
        manifest = {
            **report,
            "status": "applied",
            "backup_paths": backup_paths,
        }
        manifest_path = migration_dir / "manifest.json"
        try:
            _atomic_bytes(config_path, _canonical_config(new_values))
            engine_texts = {
                engine: expected_engine(candidate.values, engine.parent.parent)
                for engine in engine_files
            }
            for engine, text in engine_texts.items():
                _atomic_bytes(engine, text)
            for pin in target_pins:
                if new_group_pin is not None:
                    _atomic_bytes(pin, new_group_pin)
                elif pin in pin_originals:
                    # Single-route candidate: a stale group approval must not
                    # outlive the routes it approved.
                    pin.unlink()
            readback = _read_current(config_path, test_port)
            if (
                readback.document_sha256 != candidate.document_sha256
                or any(engine.read_bytes() != text for engine, text in engine_texts.items())
                or any(
                    (pin.read_bytes() if pin.exists() else None) != new_group_pin
                    for pin in target_pins
                )
            ):
                raise MigrationError("migration readback mismatch")
            _atomic_bytes(manifest_path, json.dumps(manifest, sort_keys=True).encode())
        except BaseException as exc:
            try:
                _atomic_bytes(config_path, (backup_dir / "config.json").read_bytes())
                for engine, original in engine_originals.items():
                    _atomic_bytes(engine, original)
                for pin in target_pins:
                    if pin in pin_originals:
                        _atomic_bytes(pin, pin_originals[pin])
                    else:
                        pin.unlink(missing_ok=True)
                if _read_current(config_path, test_port).document_sha256 != old_document_sha:
                    raise MigrationError("rollback readback mismatch")
                if any(path.read_bytes() != engine_originals[path] for path in engine_files):
                    raise MigrationError("rollback engine readback mismatch")
            except BaseException as rollback_exc:
                raise MigrationError(
                    "migration failed and rollback could not be verified"
                ) from rollback_exc
            if isinstance(exc, MigrationError):
                raise
            raise MigrationError("migration write failed; originals restored") from exc
        report = manifest
        report["manifest_path"] = str(manifest_path)
        return report


def refresh_engine_pins(
    config_path: Path | None = None,
    data_roots: list[Path] | None = None,
    *,
    apply: bool = False,
    test_port: int | None = None,
) -> Report:
    """Re-derive each root's ``route-group.json`` engine fingerprints in place.

    The fingerprints cover the *route identity* only (model, provider, endpoint,
    context window), so since the derived sections (media plug-ins, auxiliary
    block) stopped being hashed this command normally reports ``unchanged``.
    It is the explicit, auditable repair for a root whose record was written by
    an older build or whose ``engine_pins`` no longer match the current config:
    it never touches the route list (that is a migration), never touches the
    engine pin file, and refuses anything that is not a private regular file.
    Dry-run unless ``--apply`` is passed.
    """
    config_path = (config_path or product_config.default_config_path()).absolute()
    roots = discover_runtime_roots(config_path, data_roots)
    if not roots:
        raise MigrationError("no existing runtime roots were discovered")
    if apply:
        for path in (config_path, *roots):
            absolute = path.absolute()
            if any(part.is_symlink() for part in (absolute, *absolute.parents)):
                raise MigrationError("--apply refuses symlink paths")

    def plan() -> tuple[product_config.ConfigSnapshot, bytes, list[Report]]:
        snapshot = _read_current(config_path, test_port)
        routes = (snapshot.values, *(item.values for item in snapshot.fallbacks))
        expected = product_config.route_group_pin_bytes(
            product_config.snapshot_route_digests(snapshot),
            [product_config.engine_pin_identity_sha256(values) for values in routes],
        )
        route_digests = list(product_config.snapshot_route_digests(snapshot))
        entries: list[Report] = []
        for root in roots:
            pin = root / product_config.ROUTE_GROUP_PIN
            if not pin.exists() and not pin.is_symlink():
                entries.append({"root": str(root), "status": "absent"})
                continue
            _safe_existing(pin)
            try:
                record = product_config.read_route_group(root)
            except (product_config.ConfigError, OSError):
                raise MigrationError("route group record is unreadable") from None
            if record is None:
                entries.append({"root": str(root), "status": "absent"})
                continue
            if list(record.routes) != route_digests:
                entries.append({"root": str(root), "status": "route_mismatch"})
                continue
            if pin.read_bytes() == expected:
                entries.append({"root": str(root), "status": "unchanged"})
                continue
            entries.append({"root": str(root), "status": "would_refresh", "pin": str(pin)})
        return snapshot, expected, entries

    snapshot, expected, entries = plan()
    report: Report = {
        "version": VERSION,
        "status": "apply_pending" if apply else "dry_run",
        "config_path": str(config_path),
        "roots": entries,
        "engine_pin_sha256": [
            product_config.engine_pin_identity_sha256(values)
            for values in (snapshot.values, *(item.values for item in snapshot.fallbacks))
        ],
    }
    if not apply:
        return report
    with _lock_all(config_path, roots):
        _, expected, entries = plan()
        for entry in entries:
            if entry["status"] != "would_refresh":
                continue
            pin = Path(str(entry["pin"]))
            _safe_existing(pin)
            _atomic_bytes(pin, expected)
            entry["status"] = "refreshed"
        report["roots"] = entries
        report["status"] = "applied"
    return report


def strip_engine_derivations(
    config_path: Path | None = None,
    data_roots: list[Path] | None = None,
    *,
    apply: bool = False,
    test_port: int | None = None,
) -> Report:
    """Rewrite each root's engine pin as the pre-ceo-pins identity text.

    The previous build compares ``engine-home/config.yaml`` byte-for-byte with
    the six-field identity text, so a pin carrying the derived ``plugins`` or
    ``auxiliary`` block is refused by it.  This is the verifiable rollback step
    that fixes exactly that and nothing else: the pin's core must equal one of
    the configured routes, otherwise the root is reported ``route_mismatch``
    and left untouched (a strip is not a route repair).  Run it after
    disabling the auxiliary policy and before rolling the code back, or the
    next turn re-derives the block.  Dry-run unless ``--apply``.
    """
    config_path = (config_path or product_config.default_config_path()).absolute()
    roots = discover_runtime_roots(config_path, data_roots)
    if not roots:
        raise MigrationError("no existing runtime roots were discovered")
    if apply:
        for path in (config_path, *roots):
            absolute = path.absolute()
            if any(part.is_symlink() for part in (absolute, *absolute.parents)):
                raise MigrationError("--apply refuses symlink paths")

    def plan() -> tuple[dict[str, Mapping[str, object]], list[Report]]:
        snapshot = _read_current(config_path, test_port)
        route_values = [snapshot.values, *(item.values for item in snapshot.fallbacks)]
        identities = {
            product_config.engine_pin_identity_key(values): values for values in route_values
        }
        entries: list[Report] = []
        for root in roots:
            pin = root / product_config.ENGINE_PIN_RELATIVE
            if not pin.exists() and not pin.is_symlink():
                entries.append({"root": str(root), "status": "absent"})
                continue
            _safe_existing(pin)
            try:
                text = pin.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                raise MigrationError("engine pin is unreadable") from None
            key = product_config.engine_pin_identity_of_text(text)
            values = identities.get(key) if key is not None else None
            if values is None:
                entries.append({"root": str(root), "status": "route_mismatch"})
                continue
            target = product_config.engine_pin_identity_text(values)
            if text == target:
                entries.append({"root": str(root), "status": "clean"})
                continue
            entries.append({"root": str(root), "status": "would_strip", "pin": str(pin)})
        return identities, entries

    known, entries = plan()
    report: Report = {
        "version": VERSION,
        "status": "apply_pending" if apply else "dry_run",
        "config_path": str(config_path),
        "roots": entries,
    }
    if not apply:
        return report
    with _lock_all(config_path, roots):
        known, entries = plan()
        for entry in entries:
            if entry["status"] != "would_strip":
                continue
            pin = Path(str(entry["pin"]))
            _safe_existing(pin)
            text = pin.read_text(encoding="utf-8")
            key = product_config.engine_pin_identity_of_text(text)
            values = known.get(key) if key is not None else None
            if values is None:
                raise MigrationError("engine pin changed while stripping")
            _atomic_bytes(pin, product_config.engine_pin_identity_text(values).encode("utf-8"))
            entry["status"] = "stripped"
        report["roots"] = entries
        report["status"] = "applied"
    return report


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", type=Path, help="validated route JSON")
    parser.add_argument("--config", type=Path, help="current config.json")
    parser.add_argument("--data-root", action="append", type=Path, dest="data_roots")
    parser.add_argument(
        "--apply", action="store_true", help="apply after explicit locks and precondition checks"
    )
    parser.add_argument(
        "--refresh-engine-pins",
        action="store_true",
        help="re-derive each root's route-group.json engine fingerprints (no route change)",
    )
    parser.add_argument(
        "--strip-engine-derived",
        action="store_true",
        help="rollback aid: rewrite each root's engine pin without the derived plugins/auxiliary sections",
    )
    parser.add_argument("--test-port", type=int)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.refresh_engine_pins:
            result = refresh_engine_pins(
                config_path=args.config,
                data_roots=args.data_roots,
                apply=args.apply,
                test_port=args.test_port,
            )
        elif args.strip_engine_derived:
            result = strip_engine_derivations(
                config_path=args.config,
                data_roots=args.data_roots,
                apply=args.apply,
                test_port=args.test_port,
            )
        else:
            if args.candidate is None:
                raise MigrationError(
                    "--candidate is required unless --refresh-engine-pins/--strip-engine-derived"
                )
            result = migrate(
                args.candidate,
                config_path=args.config,
                data_roots=args.data_roots,
                apply=args.apply,
                test_port=args.test_port,
            )
    except MigrationError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, sort_keys=True))
        return 2
    print(json.dumps({"ok": True, **result}, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


def self_evaluate() -> dict[str, object]:
    """Offline declaration only; never reads a live config or writes a data root."""
    return {
        "module": "switch_model",
        "domain": "One-shot engine-home model configuration migration CLI",
        "current_version": "1.0.0",
        "known_limitations": [
            "Dry-run is the default; nothing changes until --apply is passed explicitly.",
            "It never restarts a service or a daemon, so a running process keeps its old model.",
            "It refuses symbol links, damaged ledgers and in-flight started attempts; a stuck "
            "lock must be cleared by an operator.",
            "Offline tests use temporary data roots only; no production migration is verified.",
            "With backup routes (fallbacks) --apply also writes route-group.json into each "
            "data root; that file is the only approval for automatic failover there.",
        ],
        "improvement_directions": [
            "Record an operator-visible migration receipt next to the config backup.",
            "Add a read-back diff summary so an operator can see exactly which roots changed.",
        ],
        "last_evaluated_at": None,
    }
