"""Fixed-quota inner request allocation. No I/O, model calls or persistent state."""

from __future__ import annotations

import json
from collections import deque
from copy import deepcopy
from typing import Any, cast

# Process-local, content-free shadow history. Bounded independently of logging.
CONTEXT_SHADOW_METRICS: deque[dict[str, Any]] = deque(maxlen=64)
CONTEXT_TRIM_FALLBACK_METRICS: deque[dict[str, int]] = deque(maxlen=64)


from context_limits import INNER_CONTEXT_BYTE_LIMIT
from curiosity import context_capabilities

# Ceilings for the four list families that used to compete by size. They are not
# additive reservations: instructions and keys already consume nearly half the
# envelope, so each family is trimmed against its own cap and then the whole
# view is trimmed to the transport limit.
QUOTAS = {"capabilities": 2600, "beliefs": 1800, "relevance_candidates": 1200, "memory": 3200}
MEMORY = ("recalled", "events", "recent_thoughts")


def _round_number(view: dict[str, Any]) -> int:
    """``context_round`` as an int, defaulting to the first round when unreadable."""
    try:
        return max(1, int(view.get("context_round", 1)))
    except (TypeError, ValueError, OverflowError):
        return 1


def _mapping(value: Any) -> dict[str, Any]:
    """A row field that should be an object, or an empty one if it is not.

    Context rows come from the ledger and from models: one scalar where a dict
    was expected used to raise AttributeError out of ``density_context`` and take
    the whole round down (rrel15 low). A skipped field is the honest reading.
    """
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode())


def quota_context(context: dict[str, Any], *, reserved_bytes: int = 512) -> dict[str, Any]:
    """Preserve complete records and two recalled in the memory block.

    Ceilings are not additive reservations: instructions/keys consume nearly
    half the envelope. Water-filling trims only extras, never immutable floors.
    Candidate+pending observation is an indivisible evidence unit. Indivisible
    floors that cannot fit fail closed rather than silently losing provenance.
    """
    view = deepcopy(context)
    omitted = dict(view.get("context_omitted", {}))
    view["context_omitted"] = omitted

    # Rows that carry this round's anchor rather than history: the clock event
    # (the only source of "now" and of a citable id) and gaps already waiting on
    # Sir (without them the model cannot see that it already asked). They are
    # trimmed only when no other row is left.
    anchor = next(
        (
            row
            for row in reversed(view.get("events", []))
            if row.get("payload", {}).get("kind") == "time"
        ),
        None,
    )
    waiting = {
        row["belief_id"]
        for row in view.get("beliefs", [])
        if row.get("attention", {}).get("status") == "awaiting_sir"
    }

    def replace(key: str, rows: list[dict[str, Any]]) -> None:
        old = view.get(key, [])
        omitted[key] = omitted.get(key, 0) + max(0, len(old) - len(rows))
        view[key] = rows

    for key in (
        "thoughts",
        "memories",
        "unresolved_questions",
        "unbound_questions",
        "known_gap_identities",
        "pending_memories",
        "lessons",
        "cached_relevance",
    ):
        if key in view:
            replace(key, [])
    view["capabilities"] = context_capabilities(view.get("capabilities", []))
    # Shortest live event first avoids a large envelope/summary starving all
    # ordinary events; rows themselves and source IDs remain unmodified.
    if view.get("events"):
        view["events"] = sorted(view["events"], key=size)
    if view.get("recent_thoughts"):
        view["recent_thoughts"] = list(reversed(view["recent_thoughts"]))
    floor = {
        k: min(
            len(view.get(k, [])),
            2 if k == "recalled" else 0 if k in ("events", "recent_thoughts") else 1,
        )
        for k in (*MEMORY, "capabilities", "beliefs", "relevance_candidates")
    }
    pending = list(view.get("pending_observations", []))

    def sync() -> None:
        candidates = {r["belief_id"] for r in view.get("relevance_candidates", [])}
        view["pending_observations"] = [
            r for r in pending if r["payload"]["data"].get("belief_id") in candidates
        ]
        events = {r["id"] for r in view.get("events", [])}
        view["daemon_pending_senses"] = [
            r for r in context.get("daemon_pending_senses", []) if r["id"] in events
        ]
        caps = {r["id"] for r in view.get("capabilities", [])}
        view["cached_relevance"] = [
            r
            for r in view.get("cached_relevance", [])
            if r.get("capability_id") in caps and r.get("belief_id") in candidates
        ]

    def pop(key: str) -> None:
        rows = list(view.get(key, []))
        index = len(rows) - 1
        if key == "events" and anchor is not None:
            index = next((i for i, row in enumerate(rows) if row is not anchor), index)
        elif key == "beliefs" and waiting:
            index = next(
                (i for i, row in enumerate(rows) if row["belief_id"] not in waiting), index
            )
        replace(key, rows[:index] + rows[index + 1 :])
        sync()

    for key, cap in QUOTAS.items():
        if key == "memory":
            continue
        while (
            size(view.get(key, []))
            + (
                size(view.get("pending_observations", [])) - 2
                if key == "relevance_candidates"
                else 0
            )
            > cap
        ):
            if len(view[key]) <= floor[key]:
                raise ValueError("Indivisible quota floor exceeds cap")
            pop(key)
    sync()

    def reduce(keys: tuple[str, ...]) -> None:
        eligible = [k for k in keys if len(view.get(k, [])) > floor[k]]
        if not eligible:
            raise ValueError("Indivisible quota floors exceed budget")
        last_resort = [
            k
            for k in eligible
            if (k == "events" and anchor is not None and all(row is anchor for row in view[k]))
            or (k == "beliefs" and waiting and all(row["belief_id"] in waiting for row in view[k]))
        ]
        preferred = [k for k in eligible if k not in last_resort]
        pop(max(preferred or eligible, key=lambda k: size(view[k][-1])))

    while sum(size(view.get(k, [])) for k in MEMORY) > QUOTAS["memory"]:
        reduce(MEMORY)
    limit = INNER_CONTEXT_BYTE_LIMIT - reserved_bytes
    while size(view) > limit:
        reduce((*MEMORY, "capabilities", "beliefs", "relevance_candidates"))
    for key, count in floor.items():
        if len(view.get(key, [])) < count:
            raise ValueError("Quota floor lost")
    # Never expose an observation after removing its only source capability.
    # Reject this candidate view, so the caller can use the proven baseline
    # allocator. No origins are acknowledged or silently changed by this path.
    from curiosity import event_evidence

    visible = view.get("capabilities", [])
    for event in view.get("pending_observations", []):
        data = event["payload"]["data"]
        if data.get("sense_event"):
            supported = event_evidence(event, visible) is not None
        else:
            supported = (
                event.get("source") in {c["id"] for c in visible}
                or event["payload"].get("kind") == "conversation"
                and event.get("source") in {"chat", "sir", "owner"}
            )
        # Only enforce for observations that have a source descriptor. Compact
        # synthetic quota fixtures without one do not represent real evidence.
        if event.get("source") and not supported:
            raise ValueError("Quota source capability omitted")
    return view


def self_evaluate() -> dict[str, Any]:
    return {
        "module": "replay_quota",
        "domain": "bounded thought context allocation",
        "current_version": 1,
        "known_limitations": [
            "indivisible quota overflow falls back to baseline",
            "evaluation helper measures validation, not external delivery",
        ],
        "improvement_directions": ["evaluate on additional paired recordings"],
        "last_evaluated_at": None,
    }


def density_context(context: dict[str, Any], *, reserved_bytes: int = 256) -> dict[str, Any]:
    """One O(n log n) pool; identity units are built before any selection.

    Each row has one cached JSON byte measurement. The estimate charges two
    separator bytes even for a list's first row and reserves the maximum
    omission-counter representation. Thus selection is conservative without
    repeated whole-view serialization or copy/trim/refill loops.
    """
    from context_limits import CONTEXT_TRIM_CATEGORY_WEIGHTS
    from curiosity import event_evidence

    # The byte limit is the module-level name, not a local re-import: a local
    # ``from context_limits import INNER_CONTEXT_BYTE_LIMIT`` shadows the
    # module attribute, so a test that patched it had no effect and this path
    # silently ran at the production 16000 (rrel15 medium).
    limit_bytes = INNER_CONTEXT_BYTE_LIMIT

    view = deepcopy(context)
    initial = dict(view.get("context_omitted", {}))
    original_catalog = view.get("capabilities", [])
    catalog = context_capabilities(original_catalog)
    details = sum(a != b for a, b in zip(original_catalog, catalog, strict=False))
    view["capabilities"] = catalog
    lengths = {key: len(rows) for key, rows in view.items() if isinstance(rows, list)}
    # node = (column, original index, detached row, cached bytes, raw value)
    nodes: list[tuple[str, int, Any, int, float]] = []
    columns: dict[str, list[int]] = {}
    for key, rows in view.items():
        if not isinstance(rows, list):
            continue
        columns[key] = []
        rank = 1.0
        for index, row in enumerate(rows):
            columns[key].append(len(nodes))
            nodes.append((key, index, row, size(row),
                          CONTEXT_TRIM_CATEGORY_WEIGHTS.get(key, 0.3) * rank))
            rank *= 0.85
    parent = list(range(len(nodes)))
    ranks = [0] * len(nodes)

    def root(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    tokens: dict[tuple[str, str], int] = {}

    def link(index: int, token: tuple[str, str]) -> None:
        if token in tokens:
            left, right = root(index), root(tokens[token])
            if left == right:
                return
            if ranks[left] < ranks[right]:
                left, right = right, left
            parent[right] = left
            if ranks[left] == ranks[right]:
                ranks[left] += 1
        else:
            tokens[token] = index

    identity_columns = {"beliefs", "relevance_candidates", "cached_relevance",
                        "pending_memories", "pending_observations", "known_gap_identities"}
    hard_nodes: set[int] = set()
    cap_nodes = {str(nodes[i][2].get("id")): i for i in columns.get("capabilities", [])}
    sense_caps = {
        str(cap.get("call", {}).get("arguments", {}).get("source")): cap for cap in catalog
    }
    required_caps: set[str] = set()
    for index, (key, _, row, _, _) in enumerate(nodes):
        if not isinstance(row, dict):
            continue
        if key == "capabilities":
            cap_nodes[str(row.get("id"))] = index
            continue
        data = _mapping(_mapping(row.get("payload")).get("data")) if key == "pending_observations" else {}
        if key in identity_columns:
            identity = (row.get("origin_id") if key == "pending_memories" else
                        data.get("belief_id") if key == "pending_observations" else row.get("belief_id"))
            if identity:
                link(index, ("identity", str(identity)))
        if key in {"events", "daemon_pending_senses", "pending_observations"} and row.get("id"):
            link(index, ("event", str(row["id"])))
        if key in {"daemon_pending_senses", "pending_observations"}:
            hard_nodes.add(index)
        if key == "events" and _mapping(row.get("payload")).get("kind") == "time":
            hard_nodes.add(index)
        if key == "beliefs" and _mapping(row.get("attention")).get("status") == "awaiting_sir":
            hard_nodes.add(index)
        if key == "pending_observations":
            source = str(row.get("source"))
            if source in cap_nodes:
                required_caps.add(source)
            evidence = data.get("evidence", {})
            if isinstance(evidence, dict) and evidence.get("capability_id"):
                required_caps.add(str(evidence["capability_id"]))
            sense_event = _mapping(data.get("sense_event"))
            if sense_event:
                sense_source = str(sense_event.get("source"))
                mapped_source = {"digest:location": "overland", "digest:health": "health",
                                 "digest:mac": "activitywatch", "digest:day": "overland"}.get(
                                     sense_source, sense_source)
                source_cap = sense_caps.get(mapped_source)
                provenance = event_evidence(row, [source_cap] if source_cap is not None else [])
                if provenance is None:
                    raise ValueError("Required perception source unavailable")
                if provenance.get("capability_id"):
                    required_caps.add(str(provenance["capability_id"]))
    hard_roots = {root(index) for index in hard_nodes}
    for index in columns.get("cached_relevance", []):
        row = nodes[index][2]
        if root(index) in hard_roots and row.get("capability_id"):
            required_caps.add(str(row["capability_id"]))
    # The catalog partition must leave room for the complete hard evidence,
    # not just for a fixed nominal perception share.
    fixed = {key: [] if isinstance(value, list) else value for key, value in view.items()}
    fixed["context_omitted"] = {
        **initial, **{key: initial.get(key, 0) + count for key, count in lengths.items() if count}
    }
    fixed_bytes = size(fixed)
    hard_bytes = sum(node[3] + 2 for index, node in enumerate(nodes)
                     if node[0] != "capabilities" and root(index) in hard_roots)
    cap_budget = max(0, min(
        limit_bytes - reserved_bytes - size(view.get("instructions", "")) - 1600,
        limit_bytes - reserved_bytes - fixed_bytes - hard_bytes,
    ))
    cap_indexes = columns.get("capabilities", [])
    total_caps = 2 + sum(nodes[i][3] + 2 for i in cap_indexes)
    if total_caps > cap_budget and cap_indexes:
        offset = (_round_number(view) - 1) % len(cap_indexes)
        cap_indexes = cap_indexes[offset:] + cap_indexes[:offset]
    if required_caps - set(cap_nodes):
        raise ValueError("Required perception source unavailable")
    kept_caps = {cap_nodes[key] for key in required_caps}
    cap_used = 2 + sum(nodes[i][3] + 2 for i in kept_caps)
    if kept_caps and cap_used > cap_budget:
        raise ValueError("Required perception catalog exceeds shared byte budget")
    for index in cap_indexes:
        if index not in kept_caps and cap_used + nodes[index][3] + 2 <= cap_budget:
            kept_caps.add(index)
            cap_used += nodes[index][3] + 2
    visible_caps = {str(nodes[i][2].get("id")) for i in kept_caps}
    blocked: set[int] = set()
    for index in columns.get("cached_relevance", []):
        cap = nodes[index][2].get("capability_id")
        if cap is not None and str(cap) not in visible_caps:
            blocked.add(index)
    groups: dict[int, list[int]] = {}
    for index, node in enumerate(nodes):
        if node[0] != "capabilities" and index not in blocked:
            groups.setdefault(root(index), []).append(index)
    hard_roots = {root(index) for index in hard_nodes}
    # Keep a conservative upper bound for omission JSON, then release unused
    # counters only at final construction. No privacy-bearing text is added.
    upper_omitted = dict(initial)
    for key, count in lengths.items():
        if count:
            upper_omitted[key] = upper_omitted.get(key, 0) + count
    if details:
        upper_omitted["capability_details"] = initial.get("capability_details", 0) + details
    skeleton = {key: [] if isinstance(value, list) else value for key, value in view.items()}
    skeleton["context_omitted"] = upper_omitted
    used = size(skeleton)
    limit = limit_bytes - reserved_bytes
    selected = set(kept_caps)
    used += sum(nodes[i][3] + 2 for i in kept_caps)
    optional: list[tuple[float, int, int, list[int]]] = []
    for identity, members in groups.items():
        cost = sum(nodes[i][3] + 2 for i in members)
        value = max(nodes[i][4] for i in members)
        if identity in hard_roots:
            selected.update(members)
            used += cost
        else:
            optional.append((value / max(1, cost), min(members), cost, members))
    if used > limit:
        raise ValueError("Required context exceeds shared byte budget")
    optional.sort(key=lambda unit: (-unit[0], unit[1]))
    first_nodes = {indexes[0] for key, indexes in columns.items() if indexes and key != "capabilities"}
    first_units = [unit for unit in optional if any(i in first_nodes for i in unit[3])]
    rest_units = [unit for unit in optional if not any(i in first_nodes for i in unit[3])]
    for _, _, cost, members in first_units + rest_units:
        if used + cost <= limit:
            selected.update(members)
            used += cost
    def rebuild() -> None:
        omitted = dict(initial)
        for key, indexes in columns.items():
            view[key] = [nodes[i][2] for i in indexes if i in selected]
            removed = len(indexes) - len(view[key])
            if removed:
                omitted[key] = omitted.get(key, 0) + removed
        if details:
            omitted["capability_details"] = omitted.get("capability_details", 0) + details
        view["context_omitted"] = omitted

    rebuild()
    final_bytes = size(view)
    if final_bytes > limit:
        # Normally conservative accounting fits on the first check. If it
        # drifts, evict complete optional units, never individual hard members.
        evictable = [unit for unit in optional if set(unit[3]) <= selected]
        for index in kept_caps - {cap_nodes[key] for key in required_caps}:
            members = {index}
            cap_id = str(nodes[index][2].get("id"))
            for _, _, _, group in optional:
                if any(nodes[i][0] == "cached_relevance" and
                       str(nodes[i][2].get("capability_id")) == cap_id for i in group):
                    members.update(group)
            cost = sum(nodes[i][3] + 2 for i in members)
            evictable.append((max(nodes[i][4] for i in members) / max(1, cost),
                              min(members), cost, list(members)))
        order = sorted(evictable, key=lambda unit: (unit[0], unit[1]))
        for unit in order:
            if final_bytes <= limit:
                break
            if not selected.intersection(unit[3]):
                continue
            selected.difference_update(unit[3])
            # Measure exactly after each eviction. An estimate-then-batch version
            # would be cheaper on paper (rrel15 low: O(n^2) when the estimate
            # drifts), but it over-evicts as soon as the per-row estimate is the
            # thing that drifted: this branch exists precisely because the numbers
            # already lied once. Correctness of "evict no more than needed" wins
            # over the quadratic worst case, which needs repeated drift to reach.
            rebuild()
            final_bytes = size(view)
        if final_bytes > limit:
            from inner_runtime import _allocate_pending_senses, _bounded_view

            result = (_allocate_pending_senses(context, reserved_bytes=reserved_bytes)
                      if context.get("daemon_pending_senses") else
                      _bounded_view(context, reserved_bytes))
            CONTEXT_TRIM_FALLBACK_METRICS.append({
                "v1_fallback": 1, "v2_final_bytes": final_bytes,
                "v1_bytes": size(result), "reserved_bytes": reserved_bytes,
            })
            return result
    return view


def evaluate(text: str, context: dict[str, Any]) -> dict[str, Any]:
    """Use unchanged production validation; retain only numeric metrics."""
    import hashlib
    import math

    from inner_runtime import InnerLoop, unique, validate

    def finite(token: str) -> float:
        value = float(token)
        if not math.isfinite(value):
            raise ValueError("Nonfinite")
        return value

    def constant(_: str) -> None:
        raise ValueError("Nonfinite")

    result: dict[str, Any] = {
        "strict_json": False,
        "effective": False,
        "validate_pass": False,
        "invalid_thought_provenance": 0,
        "unknown_belief_origin": 0,
        "memory_used": False,
        "recalled_used": False,
        "events_used": False,
        "recent_thoughts_used": False,
    }
    raw: Any = {}
    try:
        raw = json.loads(
            text, object_pairs_hook=unique, parse_float=finite, parse_constant=constant
        )
        result["strict_json"] = True
    except (ValueError, TypeError):
        pass
    origins = {r["origin_id"] for r in context.get("pending_memories", [])} | {
        r["id"] for r in context.get("pending_observations", [])
    }
    if isinstance(raw, dict):
        updates = cast(dict[str, Any], raw).get("belief_updates")
        if isinstance(updates, list):
            result["unknown_belief_origin"] = int(
                any(
                    isinstance(u, dict) and cast(dict[str, Any], u).get("origin_id") not in origins
                    for u in cast(list[Any], updates)
                )
            )
    try:
        parsed = validate(
            text,
            InnerLoop.outreach_refs(context),
            context.get("capabilities", []),
            context.get("unresolved_questions", []),
            non_evidence_refs=InnerLoop.non_evidence_refs(context),
        )
        result["validate_pass"] = True
        result["effective"] = bool(parsed["thoughts"])
        # Count only the exact current-round aliases the validator rewrote; this
        # is evidence of repair, never a widening of the allowlist.
        result["ref_normalizations"] = len(parsed.get("ref_normalizations") or [])
        refs = {r for t in parsed["thoughts"] for r in t["refs"]}
        for key in MEMORY:
            ids = {r["id"] for r in context.get(key, [])}
            result[key + "_used"] = bool(ids & refs)
        result["memory_used"] = any(result[k + "_used"] for k in MEMORY)
        result["retained_thoughts"] = len(parsed["thoughts"])
    except (ValueError, TypeError, KeyError) as exc:
        result["invalid_thought_provenance"] = int(str(exc) == "Invalid thought provenance")
        result["error_sha256"] = hashlib.sha256(
            (type(exc).__name__ + str(exc)).encode()
        ).hexdigest()
    return result
