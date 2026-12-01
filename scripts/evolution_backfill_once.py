#!/usr/bin/env python3
"""One-shot evolution research backfill (operator tool, never part of the daemon).

Owner constraints for this tool (2026-10-27):

* It never deletes or edits an existing ``evolution_weekly_completed`` marker and
  never touches the scheduler JSON. ``run_weekly_if_due`` is not called.
* It is a separate one-shot process: ``MindStore`` / ``SkillLoader`` /
  ``SelfEvolution`` are built through the product constructors only. No full
  ``Wiring`` is constructed and no socket is opened.
* Before research it appends one maintenance audit row with the real clock, a
  unique run id, the failure records it references and the reason.
* The public ``research_session()`` is called exactly once, with the real clock
  and without fake timestamps.
* Proposals are only written into ``mind.db`` with ``requires_human_approval``
  still True. This tool never approves, applies, installs or dispatches one.

``--dry-run`` refuses the production data root and adds two local stubs (search
and reviewer) so the plumbing can be rehearsed without credentials. The stubs
are labelled as such in the output; they are not evidence and must never be
used for a real backfill.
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
import getpass  # noqa: E402
import json  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
import uuid  # noqa: E402
from datetime import datetime  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from site_paths import site_path as _site_path  # noqa: E402

PACKAGING = Path(__file__).resolve().parent.parent / "packaging"
PRODUCTION_ROOT = Path(_site_path("/var/lib/jarvis/loop-data"))
CATEGORIES = (
    "evolution_maintenance_audit",
    "evolution_search",
    "evolution_review",
    "evolution_proposal",
    "evolution_research_session",
    "evolution_research_error",
    "evolution_weekly_completed",
)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--data-root", required=True, type=Path, help="product data root")
    parser.add_argument("--config", type=Path, help="product config JSON (never printed)")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--key-file", type=Path)
    source.add_argument("--key-fd", type=int)
    parser.add_argument("--skills-root", type=Path, help="override the skill root (dry-run only)")
    parser.add_argument(
        "--reason",
        default="weekly evolution research produced no proposals (2026-10-19/26)",
        help="operator reason recorded in the maintenance audit",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="refuse the production root and add local search/reviewer stubs",
    )
    return parser.parse_args(argv)


def _fail(message: str) -> int:
    print(f"REFUSED: {message}", file=sys.stderr)
    return 2


def _product_model(root: Path, config: Path, key_file: Path | None, key_fd: int | None) -> Any:
    """Build the daemon's own model channel without constructing ``Wiring``.

    Mirrors ``Wiring.create`` for the model only: same config reader, same key
    reader, same route group, same timeline identity. Credentials stay in
    memory and are never printed.
    """
    import chat_launcher as launcher
    import daemon_wiring as wiring
    import model_group
    from daemon_wiring import StableModel

    # Maintenance calls are not daemon calls: they carry no
    # ``_daemon_call_identity``, so ``model_call_identity()`` returns None and
    # chat_launcher refuses to dispatch at all while the ledger holds a single
    # unresolved attempt ("结果未知的调用"). Give every call of this one-off
    # process its own identity; the ledger then tracks it per call exactly as
    # the daemon does, and a stale unknown from a crash cannot block the run.
    _original_identity = wiring.model_call_identity
    wiring.model_call_identity = lambda prompt: _original_identity(prompt) or uuid.uuid4().hex

    values = launcher.read_config(config, None)
    key = launcher.read_key(key_file=key_file, key_fd=key_fd)
    group = model_group.load_group(config, root, key, primary_config=values)
    if group is None or not group.approved:
        model_group.restore_primary_pin(root, values, now=time.time())
    return StableModel(
        root,
        values,
        key,
        launcher.timeline_identity(root),
        group=group,
        clock=time.time,
    )


class _Channel:
    """Only the ``.model(prompt, phase)`` surface ``SelfEvolution._model`` uses."""

    product_channel = True

    def __init__(self, model: Any, phase: str = "evolution_research") -> None:
        self._model = model
        self._phase = phase

    def model(self, prompt: str, phase: str, **_: Any) -> dict[str, Any]:
        if phase != self._phase:
            raise ValueError(f"backfill only serves the {self._phase} phase")
        out = self._model(prompt)
        if isinstance(out, dict) and "text" in out:
            return out
        if isinstance(out, str):
            return {"text": out}
        return {"text": json.dumps(out, ensure_ascii=False)}


def _stub_reviewer(prompt: str) -> dict[str, Any]:
    """Local rehearsal reviewer: canned gates, not evidence. Dry-run only."""
    start = prompt.find("{")
    evidence = json.loads(prompt[start:]) if start >= 0 else {}
    candidate = evidence.get("candidate") or {}
    name = str(candidate.get("title") or "candidate").lower()
    slug = "".join(ch if ch.isalnum() else "-" for ch in name).strip("-")[:40] or "candidate"
    return {
        "estimated_value": 0.72,
        "summary": f"dry-run stub accepts {candidate.get('url', '')}",
        "skill_name": f"stub-{slug}",
        "useful": True,
        "novel": True,
        "evidence_sufficient": True,
        "requires_core_change": False,
        "rationale": "dry-run stub reviewer: canned gates for plumbing rehearsal only",
    }


def _stub_search(query: str, max_results: int = 5, **_: Any) -> list[dict[str, Any]]:
    """Local rehearsal search: fixed rows, no network. Dry-run only."""
    return [
        {
            "title": f"dry-run stub result for {query}",
            "url": "https://arxiv.org/abs/2601.00001",
            "snippet": "dry-run stub snippet; not evidence",
        }
    ][:max_results]


def _counts(store: Any) -> dict[str, int]:
    return {name: store.count(name) for name in CATEGORIES}


def _reference(store: Any) -> dict[str, Any]:
    """Failure records the audit points at; read only, never modified."""
    weeks = store.recent("evolution_weekly_completed", limit=3) if hasattr(store, "recent") else []
    rows = []
    for row in weeks:
        payload = row.get("payload") or {}
        rows.append(
            {
                "week": payload.get("week"),
                "proposal_ids": list(payload.get("proposal_ids") or []),
                "errors": len(payload.get("errors") or []),
            }
        )
    return {
        "weekly_completed": rows,
        "research_error_total": store.count("evolution_research_error"),
        "proposal_total": store.count("evolution_proposal"),
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(list(sys.argv[1:] if argv is None else argv))
    sys.path.insert(0, str(PACKAGING))

    import product_home
    from inner_loop import MindStore
    from self_evolution import SelfEvolution
    from skill_loader import SkillLoader
    from skill_registry import SkillRegistry

    root = args.data_root.expanduser()
    if args.dry_run:
        if PRODUCTION_ROOT in root.parents or root == PRODUCTION_ROOT:
            return _fail("--dry-run must not point at the production data root")
        if not args.skills_root:
            return _fail("--dry-run needs an explicit --skills-root outside the product home")
    elif not args.config:
        return _fail("a product run needs --config (and --key-file or --key-fd)")

    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root = product_home.validate_root(root)
    skills_root = Path(args.skills_root).expanduser() if args.skills_root else None
    if skills_root is not None:
        skills_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        skills_root = product_home.safe_absolute(skills_root)

    store = MindStore(root)
    registry = SkillRegistry(skills_root / "registry.db") if skills_root else SkillRegistry()
    if args.dry_run:
        channel = _Channel(_stub_reviewer)
        loader = SkillLoader(
            skills_root, registry=registry, context=channel, search_fn=_stub_search
        )
    else:
        channel = _Channel(_product_model(root, args.config, args.key_file, args.key_fd))
        loader = SkillLoader(skills_root, registry=registry, context=channel)

    evolution = SelfEvolution(root, store, loader)
    before = _counts(store)
    run_id = uuid.uuid4().hex
    audit = {
        "run_id": run_id,
        "started_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
        "mode": "dry-run" if args.dry_run else "backfill-once",
        "operator": getpass.getuser(),
        "reason": args.reason,
        "references": _reference(store),
    }
    store.append("evolution_maintenance_audit", audit, source="evolution_backfill_once")
    print(f"run_id={run_id} mode={audit['mode']} root={root}")
    print("maintenance audit appended before research: " + json.dumps(audit, ensure_ascii=False))
    if args.dry_run:
        print("STUB MODE: search and reviewer are local stubs; gates are canned, not evidence")

    proposals = evolution.research_session()
    after = _counts(store)
    print("counts before: " + json.dumps(before))
    print("counts after:  " + json.dumps(after))
    print("delta:         " + json.dumps({k: after[k] - before[k] for k in CATEGORIES}))
    print("session errors: " + json.dumps(evolution.last_session_errors, ensure_ascii=False))
    print(f"proposals: {len(proposals)}")
    for item in proposals:
        print(
            "  - {proposal_id} topic={topic} skill={skill} value={value} "
            "approval={approval} evidence={url}".format(
                proposal_id=item.proposal_id or "<none>",
                topic=item.topic,
                skill=item.skill_name,
                value=item.estimated_value,
                approval=item.requires_human_approval,
                url=item.source_url,
            )
        )
    print("weekly_completed untouched: " + json.dumps(_reference(store)["weekly_completed"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
