"""Runtime seam for the K3.1 control plane.

`off` is a no-op.  `shadow` records the event and the rules it would match but
never creates a run or calls a backend.  `on` creates runs, dispatches them to
the configured backends, polls receipts and feeds answers back into the pool.
"""

from __future__ import annotations

import json
import os
import secrets
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

import spine_rules
from spine_cards import CardService, OpenCard

import spine_writer
from jarvis.spine import Rule, RuleSet, Store, decide

MODES = {"off", "shadow", "on"}
BACKENDS = ("task", "k0", "company", "delegation")


class RuntimeError_(RuntimeError):
    """The runtime is misconfigured or a backend is unavailable."""


class SpineRuntime:
    def __init__(
        self,
        store: Store,
        rules: RuleSet,
        backends: Mapping[str, Any],
        *,
        mode: str = "off",
        rules_path: str | Path | None = None,
        clock: Callable[[], datetime] | None = None,
        daily_cap: int = 0,
        quiet_hours: str = "",
        worker: str = "spine-runtime",
        card_to: str = "",
        root: str | Path | None = None,
    ) -> None:
        if mode not in MODES:
            raise RuntimeError_(f"unknown spine mode: {mode}")
        self.store = store
        self.rules = rules
        self._backends = dict(backends)
        self._resolved: dict[str, Any] = {}
        self.mode = mode
        self.rules_path = Path(rules_path) if rules_path is not None else None
        self.clock = clock or (lambda: datetime.now().astimezone())
        self.daily_cap = max(0, int(daily_cap))
        self.quiet_hours = quiet_hours
        self.worker = worker
        self.card_to = card_to
        self.root = Path(root) if root is not None else None
        self.last_rule_error: str | None = None
        self._rules_sig: tuple[int, int] | None = None
        if self.rules_path is not None and self.rules_path.is_file():
            try:
                self.rules = spine_rules.load(self.rules_path)
                self._rules_sig = spine_rules.signature(self.rules_path)
            except spine_rules.RuleFileError as exc:
                self.last_rule_error = str(exc)

    # ---- ingress -------------------------------------------------------
    def ingest_event(self, event: Mapping[str, Any]) -> dict[str, Any]:
        if self.mode == "off":
            return {"mode": "off", "accepted": False}
        if self.mode == "shadow":
            matched = self.rules.match(str(event.get("source", "")), str(event.get("type", "")))
            self._commit({"type": "event", "event": dict(event)}, RuleSet(version=self.rules.version, rules=()))
            return {"mode": "shadow", "accepted": True, "would_route": [rule.name for rule in matched], "runs": []}
        value = self._commit({"type": "event", "event": dict(event)}, self._event_rules(event))
        self.dispatch()
        return {"mode": "on", "accepted": True, "runs": value.get("runs", [])}

    def _event_rules(self, event: Mapping[str, Any]) -> RuleSet:
        matched = self.rules.match(str(event.get("source", "")), str(event.get("type", "")))
        return RuleSet(
            version=self.rules.version,
            rules=tuple(rule for rule in matched if not self._daily_exceeded(rule)),
        )

    def tick(self, due: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        if self.mode == "off":
            return {"mode": "off"}
        self.reload_rules()
        if due:
            self._commit({"type": "tick", "due": due})
        self._commit({"type": "sweep"})
        self._ingest_upstream_once()
        self.dispatch()
        self.poll()
        return self.summary()

    def _ingest_upstream_once(self) -> dict[str, Any] | None:
        """Pull one real `upstream_watch` queue item into the control plane."""
        if self.root is None:
            return None
        try:
            from upstream_watch import UpstreamWatch

            import spine_upstream_source as source

            watcher = UpstreamWatch(self.root)
            event = source.next_event(watcher)
            if event is None:
                return None
            result = self.ingest_event(event)
            source.mark_started(watcher, event)
            return result
        except Exception:  # noqa: BLE001 - a bad queue item must not kill the loop
            return None

    def summary(self) -> dict[str, Any]:
        runs = self.store.view.rows("runs")
        counts: dict[str, int] = {}
        for run in runs:
            counts[str(run["state"])] = counts.get(str(run["state"]), 0) + 1
        return {"mode": self.mode, "rules": len(self.rules.rules), "runs": counts}

    # ---- explicit control ---------------------------------------------
    def claim(self, token: str | None = None, *, run_id: int | None = None, lease_seconds: int = 300) -> dict[str, Any] | None:
        token = token or secrets.token_hex(16)
        value = self._commit(
            {"type": "claim", "worker": self.worker, "token": token, "lease_seconds": lease_seconds, "run": run_id}
        )
        return value or None

    def start(self, run_id: int, token: str) -> dict[str, Any]:
        return self._commit({"type": "start", "run": run_id, "token": token})

    def finish(self, run_id: int, token: str, *, outcome: str, summary: str = "", error: str = "", attempt: int = 1, usage: Mapping[str, Any] | None = None, ask: list[Mapping[str, Any]] | None = None) -> dict[str, Any]:
        receipt: dict[str, Any] = {"run": run_id, "attempt": attempt, "outcome": outcome, "summary": summary[:200], "error": error[:500]}
        if usage:
            receipt["usage"] = dict(usage)
        if ask:
            receipt["ask"] = [dict(item) for item in ask]
        value = self._commit({"type": "finish", "run": run_id, "token": token, "receipt": receipt})
        if self.root is not None:
            self._finish_upstream_for_run(run_id, outcome=outcome, summary=summary or error)
        if ask and self.card_to and self.root is not None:
            self._deliver_new_cards(run_id)
        return value

    def _finish_upstream_for_run(self, run_id: int, *, outcome: str, summary: str) -> None:
        """Close the real upstream queue item behind a finished run, if any."""
        try:
            link = next(
                (row for row in self.store.view.rows("run_events") if int(row.get("run_id") or 0) == run_id),
                None,
            )
            if link is None:
                return
            event = self.store.view.get("events", str(link.get("event_id")))
            key = str((event or {}).get("key") or "")
            if "@" not in key:
                return
            from upstream_watch import UpstreamWatch

            watcher = UpstreamWatch(self.root)
            for entry in watcher.queue_entries():
                if f"{entry.get('repo')}@{entry.get('head_sha')}" == key:
                    watcher.mark_finished(str(entry["node"]), f"{outcome}: {summary}"[:4000])
                    return
        except Exception:  # noqa: BLE001 - queue bookkeeping must not undo a receipt
            return

    def _deliver_new_cards(self, run_id: int) -> None:
        from spine_card_delivery import deliver_card

        root = self.root
        if root is None:
            return
        for row in self.store.view.rows("cards"):
            if int(row.get("run_id") or -1) != run_id or row.get("state") != "open":
                continue
            try:
                card = OpenCard(
                    id=int(row["id"]),
                    run_id=int(row["run_id"]) if row.get("run_id") is not None else None,
                    backend_ref=str(row["backend_ref"]) if row.get("backend_ref") else None,
                    title=str(row.get("title", "")),
                    text=str(row.get("text", "")),
                    options=tuple(json.loads(row.get("options_json") or "[]")),
                    state=str(row.get("state", "open")),
                )
                deliver_card(self.root, card, to_addr=self.card_to)
            except Exception:
                # A mail adapter failure must not turn a recorded receipt into a runtime failure.
                continue

    def answer(self, card_id: int, answer: str, *, by: str) -> dict[str, Any]:
        value = CardService(self.store).answer(card_id, answer, by=by, now=self._now())
        self.dispatch()
        return value

    def open_cards(self) -> list[Any]:
        return CardService(self.store).open_cards()

    def ingest_upstream(self, watcher: Any) -> dict[str, Any] | None:
        """Take one queued `upstream_watch` entry and mark it started after ingest."""

        from spine_upstream_source import mark_started, next_event

        event = next_event(watcher)
        if event is None:
            return None
        result = self.ingest_event(event)
        mark_started(watcher, event)
        return result

    # ---- rules ---------------------------------------------------------
    def reload_rules(self) -> bool:
        if self.rules_path is None:
            return False
        try:
            sig = spine_rules.signature(self.rules_path)
        except OSError as exc:
            self.last_rule_error = f"{type(exc).__name__}: {exc}"
            return False
        if self._rules_sig == sig:
            return False
        try:
            loaded = spine_rules.load(self.rules_path)
        except spine_rules.RuleFileError as exc:
            self.last_rule_error = str(exc)
            return False
        self.rules = loaded
        self._rules_sig = sig
        self.last_rule_error = None
        return True

    # ---- dispatch ------------------------------------------------------
    def dispatch(self) -> int:
        if self.mode != "on":
            return 0
        dispatched = 0
        for run in list(self.store.view.rows("runs")):
            if str(run["state"]) != "queued":
                continue
            rule = self.rules.named(str(run["rule"]))
            if rule is None:
                continue
            if self._quiet(rule):
                continue
            if self._daily_exceeded(rule, exclude_run_id=int(run["id"])):
                self._cancel(run, rule, "daily limit")
                continue
            if self._dispatch_one(run, rule):
                dispatched += 1
        return dispatched

    def _dispatch_one(self, run: Mapping[str, Any], rule: Rule) -> bool:
        token = secrets.token_hex(16)
        claimed = self.claim(token, run_id=int(run["id"]), lease_seconds=self._lease_for(str(run["backend"])))
        if not claimed or int(claimed["run"]["id"]) != int(run["id"]):
            return False
        try:
            self.start(int(run["id"]), token)
            backend = self._backend(str(run["backend"]))
            events = self._events(int(run["id"]))
            ref = backend.enqueue(run, rule, events)
            self._commit({"type": "attach", "run": int(run["id"]), "backend_ref": str(ref), "state": "running"})
            try:
                from session_registry import register_dispatch_ref
                register_dispatch_ref(self.root, "spine_run", str(run["id"]))
            except Exception:
                pass  # 登记层失败不得影响派发（S1.2.6，登记与派发分离）
            return True
        except Exception as exc:  # noqa: BLE001 - record the backend refusal, keep the daemon alive
            self.finish(int(run["id"]), token, outcome="failed", error=f"{type(exc).__name__}: {exc}")
            return False

    def poll(self) -> int:
        if self.mode != "on":
            return 0
        changed = 0
        for run in list(self.store.view.rows("runs")):
            if str(run["state"]) not in {"claimed", "running", "reviewing", "unknown"}:
                continue
            ref = str(run.get("backend_ref") or "")
            token = str(run.get("claim_token") or "")
            if not ref or not token:
                continue
            try:
                state = self._backend(str(run["backend"])).poll(ref)
            except Exception:
                continue
            if state.state == "waiting_input":
                ask = (state.detail or {}).get("ask") if state.detail else None
                if isinstance(ask, Mapping):
                    self.finish(int(run["id"]), token, outcome="done", summary=state.summary, ask=[ask])
                    changed += 1
                else:
                    # A backend pause with no card is not actionable; close the
                    # run rather than showing it as running forever.
                    self.finish(
                        int(run["id"]), token, outcome="failed",
                        summary=state.summary, error="backend_waiting_without_ask",
                    )
                    changed += 1
                continue
            if state.state not in {"done", "failed", "cancelled", "unknown"}:
                continue
            outcome = state.state
            self.finish(
                int(run["id"]), token,
                outcome=outcome,
                summary=state.summary,
                error=state.error or "",
            )
            changed += 1
        return changed

    def _cancel(self, run: Mapping[str, Any], rule: Rule, reason: str) -> None:
        token = secrets.token_hex(16)
        claimed = self.claim(token, run_id=int(run["id"]))
        if not claimed or int(claimed["run"]["id"]) != int(run["id"]):
            return
        self.start(int(run["id"]), token)
        self.finish(int(run["id"]), token, outcome="cancelled", summary=reason)

    # ---- helpers -------------------------------------------------------
    def _backend(self, name: str) -> Any:
        if name in self._resolved:
            return self._resolved[name]
        factory = self._backends.get(name)
        if factory is None:
            raise RuntimeError_(f"backend not configured: {name}")
        backend = factory() if callable(factory) else factory
        if backend is None:
            raise RuntimeError_(f"backend unavailable: {name}")
        self._resolved[name] = backend
        return backend

    @staticmethod
    def _lease_for(backend: str) -> int:
        # Company/delegation runs are multi-minute model work; a 300 s default
        # would mark them unknown while the backend is still healthy.
        return {"company": 3600, "delegation": 3600, "task": 1800, "k0": 600}.get(backend, 300)

    def _commit(self, input: Mapping[str, Any], rules: RuleSet | None = None) -> dict[str, Any]:
        now = self._now()
        facts, value = decide(self.store.view, dict(input), now, rules or self.rules)
        self.store.commit(lambda _view: facts, at=now)
        return value

    def _events(self, run_id: int) -> list[dict[str, Any]]:
        ids = [int(row["event_id"]) for row in self.store.view.rows("run_events") if int(row["run_id"]) == run_id]
        return [self.store.view.get("events", event_id) or {} for event_id in ids]

    def _daily_exceeded(self, rule: Rule, *, exclude_run_id: int | None = None) -> bool:
        today = self._now()[:10]
        runs = [
            row for row in self.store.view.rows("runs")
            if str(row.get("created_at", "")).startswith(today)
            and (exclude_run_id is None or int(row["id"]) != exclude_run_id)
        ]
        if rule.max_runs_per_day > 0 and sum(1 for row in runs if row["rule"] == rule.name) >= rule.max_runs_per_day:
            return True
        return self.daily_cap > 0 and len(runs) >= self.daily_cap

    def _quiet(self, rule: Rule) -> bool:
        window = rule.quiet_hours or self.quiet_hours
        if not window:
            return False
        try:
            start, end = window.split("-", 1)
            start_min = _minutes(start)
            end_min = _minutes(end)
        except ValueError:
            return False
        now = self._now()
        minute = int(now[11:13]) * 60 + int(now[14:16])
        if start_min <= end_min:
            return start_min <= minute < end_min
        return minute >= start_min or minute < end_min

    def _now(self) -> str:
        return self.clock().isoformat()


def _minutes(value: str) -> int:
    hour, minute = value.strip().split(":", 1)
    h, m = int(hour), int(minute)
    if not 0 <= h < 24 or not 0 <= m < 60:
        raise ValueError("invalid clock time")
    return h * 60 + m


def default_backends(root: str | Path) -> dict[str, Callable[[], Any]]:
    """Lazy production backends; importing a subsystem only when a rule uses it."""

    def task() -> Any:
        from spine_task_backend import TaskPoolBackend

        return TaskPoolBackend(root=root)

    def k0() -> Any:
        from k0_tasks_runtime import K0TaskService, service_session_id
        from spine_k0_backend import K0Backend

        service = K0TaskService.from_env(session_id=service_session_id(None))
        if service is None:
            raise RuntimeError_("K0 is off")
        return K0Backend(service.runner, autorun=True)

    def company() -> Any:
        import company_runner
        from spine_company_backend import CompanyBackend

        return CompanyBackend(company_runner.service_for(root, service_name="spine"))

    def delegation() -> Any:
        from delegation_lane import DelegationService
        from spine_delegation_backend import DelegationBackend

        service = DelegationService.from_env(session_id="spine")
        if service is None:
            raise RuntimeError_("delegation is off")
        return DelegationBackend(service)

    return {"task": task, "k0": k0, "company": company, "delegation": delegation}


def from_env(root: str | Path, *, mode: str | None = None, rules_path: str | Path | None = None, backends: Mapping[str, Any] | None = None) -> SpineRuntime:
    root = Path(root)
    mode = (mode or os.environ.get("JARVIS_SPINE_MODE", "off")).strip().lower()
    rules_file = Path(rules_path or os.environ.get("JARVIS_SPINE_RULES") or root / "state" / "spine" / "rules.json")
    store_path = root / "state" / "spine" / "spine.db"
    store_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        rules = spine_rules.load(rules_file) if rules_file.is_file() else RuleSet(version=0, rules=())
    except spine_rules.RuleFileError:
        rules = RuleSet(version=0, rules=())
    store = spine_writer.open_store(store_path, root)  # A-R2-3.6：跨进程打开走统一入口
    runtime = SpineRuntime(
        store, rules,
        backends or default_backends(root),
        mode=mode,
        rules_path=rules_file,
        daily_cap=int(os.environ.get("JARVIS_SPINE_DAILY_CAP", "0") or 0),
        quiet_hours=os.environ.get("JARVIS_SPINE_QUIET_HOURS", ""),
        card_to=os.environ.get("JARVIS_SIR_EMAIL", ""),
        root=root,
    )
    return runtime

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "spine_runtime",
        "domain": "feature_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
