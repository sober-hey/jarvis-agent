"""Job runner: validation → ledger → isolated execution → ledger.

The runner is the only place that moves a job between states. Handlers get a
:class:`JobContext` and can do three things: check cancellation, write inside
their job directory, and return an :class:`Outcome`. They cannot touch the
ledger, and they cannot widen their own ceilings.

Failure discipline:

- a rejection before execution is journalled as ``REJECTED`` and never queued;
- a failure during execution is ``FAILED`` with ``effect_applied`` telling
  reconciliation whether a side effect may exist;
- a job that was ``RUNNING`` when the process died becomes ``UNKNOWN`` with
  ``effect_applied = 1`` and is never replayed automatically;
- a cancel that arrives mid-flight is recorded as ``cancel.too_late`` together
  with whatever result exists, instead of pretending nothing happened.
"""

from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import json
import os
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import handlers
from .errors import Canceled, TaskFailure, TaskRejected
from .journal import (
    STATE_CANCELED,
    STATE_FAILED,
    STATE_PENDING,
    STATE_REVIEWING,
    STATE_RUNNING,
    STATE_SUCCEEDED,
    STATE_UNKNOWN,
    TERMINAL_STATES,
    Journal,
    now_ms,
    review_unresolved,
)
from .kinds import ACTIVE, SHADOW, KindSpec, get_kind, shadow_only_kinds
from .live import guard_live_access, is_live
from .outcome import Outcome  # noqa: F401 - re-exported by jarvis.k0.tasks
from .paths import FileState, Workspace, split_relpath
from .review_policy import (  # noqa: F401 - 判定口径只有一份，见 review_policy 模块
    REDTEAM_KINDS,
    delivery_receipt,
    delivery_result,
    effective_redteam_mode,
    job_artifact,
    job_review_mode,
)
from .spec import JOB_ID_RE, ORIGIN_KEYS, TaskRequest, digest_of, normalise_request


def _k1_gate_from(environ: Mapping[str, str]) -> Any:
    """K1 闸门工厂：off（缺省）时连模块都不 import，保证零影响。"""

    mode = str(environ.get("JARVIS_K1_MODE", "")).strip().lower()
    if mode not in {"shadow", "on"}:
        return None
    from jarvis.k1_approval_outbox import gate_from_env

    return gate_from_env(environ)


#: 需要过红队评审的 K0 kind 见 ``review_policy.REDTEAM_KINDS``（导入自那里，避免两处口径）。
#: K0 执行器本身不调模型；评审要隔离的是「产生这个任务的那个思考模型」。
THINKING_MODEL_KEYS = (
    "JARVIS_REDTEAM_EXECUTOR_MODEL",
    "JARVIS_THINKING_MODEL",
    "JARVIS_ENGINE_MODEL",
)
DEFAULT_ENGINE_CONFIG = _site_path("/var/lib/jarvis/loop-data/lane-home/config.yaml")


def _thinking_model_from(environ: Mapping[str, str]) -> str:
    """思考模型：thought route > 引擎配置；配置不可用或身份冲突时为空。"""

    thought_config = str(environ.get("JARVIS_THOUGHT_CONFIG", "")).strip()
    if thought_config:
        try:
            import product_config

            route, _key_file = product_config.read_thought_config(Path(thought_config))
        except (ImportError, OSError, ValueError):
            return ""
        model = str(route.get("model") or "").strip()
        provider = str(route.get("provider") or "").strip()
        if not model:
            return ""
        route_identity = f"{provider}/{model}" if provider else model
        configured_identity = str(environ.get("JARVIS_THINKING_MODEL", "")).strip()
        if configured_identity and configured_identity not in {model, route_identity}:
            return ""
        return route_identity
    for key in THINKING_MODEL_KEYS:
        value = str(environ.get(key, "")).strip()
        if value:
            return value
    path = str(environ.get("JARVIS_TASK_ENGINE_CONFIG") or DEFAULT_ENGINE_CONFIG).strip()
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""
    model = provider = ""
    in_model_block = False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        top = not line[:1].isspace()
        key, _, raw = line.strip().partition(":")
        value = raw.strip().strip("'\"")
        if top:
            in_model_block = key == "model" and not value
            if key == "model" and value:
                model = value
            elif key == "provider":
                provider = value
            continue
        if in_model_block:
            if key in {"default", "model"} and value:
                model = value
            elif key == "provider" and value:
                provider = value
    if model and provider:
        return f"{provider}/{model}"
    return model


def _import_redteam() -> Any:
    """单独一层，测试可以替换它来模拟「关口没装/装坏」。"""

    from redteam_gate import RedteamGate

    return RedteamGate


def _mark_k0_unknown(job_id: str, reason: str) -> None:
    """K0 结果未知（handler 崩溃/进程重启）统一落 ``coord.db reconcile_queue``。

    只在 ``JARVIS_COORD_MODE`` 非 off 时生效；off 时不打开任何库、不改变运行结果。
    """
    try:
        import mode_flags

        if mode_flags.mode("JARVIS_COORD_MODE") == "off":
            return
        import coord_ledger
        import retry_policy

        root = Path(os.environ.get("JARVIS_DATA_ROOT") or ".")
        retry_policy.mark_unknown(
            coord_ledger.open_ledger(root), ("k0_job", str(job_id)), session_id=None, reason=reason
        )
    except Exception:  # noqa: BLE001 - 对账写不进去不能改变 job 结论
        pass


class UnavailableRedteamGate:
    """mode=on 但关口装配不起来时的哨兵：恒拦截，绝不 fail open。"""

    def __init__(self, reason: str) -> None:
        self.mode = "on"
        self.reason = reason

    def _report(self) -> dict[str, Any]:
        return {
            "mode": "on",
            "verdict": "error",
            "severity": "critical",
            "findings": [],
            "reviewer_model": "",
            "reviewer_provider": "",
            "round": 1,
            "review_id": "",
            "reason": f"redteam_gate_unavailable:{self.reason}",
        }

    def check_job(self, **_kwargs: Any) -> dict[str, Any]:
        return {"mode": "on", "blocked": True, "report": self._report()}

    def check(self, **_kwargs: Any) -> dict[str, Any]:
        return {"mode": "on", "blocked": True, "report": self._report()}


# --------------------------------------------------------------------------- #
# 交付口径：接入层自己按 mode + 回执重算，不读关口返回的 blocked 字段
# --------------------------------------------------------------------------- #

_PASS_SEVERITIES = {"none", "low"}


def _redteam_mode(gate: Any) -> str:
    """生效模式取关口声明与 ``JARVIS_REDTEAM_MODE`` 中更严的那个。"""

    return effective_redteam_mode(gate, dict(os.environ))


def _redteam_blocks(mode: str, report: object) -> bool:
    """on 模式只放行结构完整、无 findings、且回执验证通过的 pass。"""

    if mode != "on":
        return False
    if not isinstance(report, Mapping):
        return True
    verdict = str(report.get("verdict") or "").strip().lower()
    if verdict != "pass":
        return True
    review_id = str(report.get("review_id") or "").strip()
    reviewer_model = str(report.get("reviewer_model") or "").strip()
    declared_mode = str(report.get("mode") or "").strip().lower()
    severity = str(report.get("severity") or "").strip().lower()
    findings = report.get("findings")
    if not review_id or not reviewer_model:
        return True
    if declared_mode != "on":
        return True
    if not isinstance(findings, (list, tuple)) or list(findings):
        return True
    if severity not in _PASS_SEVERITIES:
        return True
    if report.get("artifact_truncated") is True or report.get("evidence_truncated") is True:
        return True
    if report.get("brief_truncated") is True:
        # 简报被截断＝有要求没被看到，同样算覆盖缺口。
        return True
    if report.get("receipt_verified") is not True:
        # 只有显式 True 才算验过：缺失/None/False 一律拦截（红队 r8 low）。
        return True
    return False


def _redteam_independence(gate: Any) -> bool:
    """评审者与执行者是否仍然独立；普通策略文件关不掉，这里只是把状态记进 journal。"""

    policy = getattr(gate, "policy", None)
    section = policy.get("guardrails") if isinstance(policy, Mapping) else None
    if isinstance(section, Mapping) and "redteam_differs_from_executor" in section:
        return bool(section.get("redteam_differs_from_executor"))
    return True


def _redteam_gate_from(environ: Mapping[str, str]) -> Any:
    """红队关口工厂。

    缺省（``JARVIS_REDTEAM_MODE`` 未设）按 shadow：评审、记录、不拦截。
    ``off`` 时连模块都不 import。``on``（或写错的未知值）下 import/构造失败返回
    恒拦截的哨兵关口 —— 装配失败不能等于放行；只有 shadow 才允许降级为 None。
    """

    raw = str(environ.get("JARVIS_REDTEAM_MODE", "")).strip().lower()
    if raw == "off":
        return None
    fail_closed = raw not in {"", "shadow"}
    try:
        gate_cls = _import_redteam()
        return gate_cls.from_env(environ, source="k0_runner")
    except Exception as exc:  # noqa: BLE001 - on 模式必须拦截，shadow 只记录
        if fail_closed:
            return UnavailableRedteamGate(type(exc).__name__)
        return None


class JobWorkspace:
    """Workspace view scoped to one job directory.

    While a kind is in the ``shadow`` release stage the prefix is
    ``shadow/<job_id>``; a handler physically cannot address a path outside it
    because every call is rewritten to live under the prefix.
    """

    def __init__(
        self,
        workspace: Workspace,
        prefix: str,
        *,
        job_id: str = "",
        timeout_s: float | None = None,
    ) -> None:
        self._workspace = workspace
        self._prefix = "/".join(split_relpath(prefix)) if prefix else ""
        # 写租约上下文：job_id 作 owner_ref，timeout_s 作 TTL（缺省由 file_lease 兜底）。
        # off 档这些字段不参与任何计算（lease 模块直返 None）。
        self._job_id = str(job_id or "")
        self._timeout_s = None if timeout_s is None else float(timeout_s)
        self._lease = None

    @property
    def prefix(self) -> str:
        return self._prefix

    def _lease_helper(self):
        """惰性构造写租约助手；off 档也只构造对象、不碰库。"""

        if self._lease is None:
            from .lease import WorkspaceLease

            self._lease = WorkspaceLease(
                self._workspace.root, job_id=self._job_id, timeout_s=self._timeout_s
            )
        return self._lease

    @property
    def root_path(self) -> Path:
        """Absolute path of the workspace root shared by every job."""

        return self._workspace.root

    def full(self, rel: object) -> str:
        tail = "" if rel in ("", None) else "/".join(split_relpath(rel))
        if not self._prefix:
            return tail
        return f"{self._prefix}/{tail}" if tail else self._prefix

    def under(self, rel: object) -> JobWorkspace:
        """A view of a subdirectory, used for per-job private artifacts."""

        return JobWorkspace(
            self._workspace,
            self.full(rel),
            job_id=self._job_id,
            timeout_s=self._timeout_s,
        )

    def path_of(self, rel: object = "") -> Path:
        return self._workspace.path_of(self.full(rel))

    def ensure_dir(self, rel: object = "") -> Path:
        return self._workspace.ensure_dir(self.full(rel))

    def read(self, rel: object, *, max_bytes: int) -> bytes:
        return self._workspace.read(self.full(rel), max_bytes=max_bytes)

    def stat(self, rel: object, *, max_bytes: int = 8 * 1024 * 1024) -> FileState:
        return self._workspace.stat(self.full(rel), max_bytes=max_bytes)

    def exists(self, rel: object) -> bool:
        return self._workspace.exists(self.full(rel))

    def write(self, rel: object, data: bytes, *, mode: str):
        target = self.full(rel)
        helper = self._lease_helper()
        lease_id = helper.acquire(target)
        try:
            return self._workspace.write(target, data, mode=mode)
        finally:
            helper.release(target, lease_id)

    def snapshot(self, source_rel: object, dest_rel: object) -> FileState:
        target = self.full(dest_rel)
        helper = self._lease_helper()
        lease_id = helper.acquire(target)
        try:
            return self._workspace.snapshot(self.full(source_rel), target)
        finally:
            helper.release(target, lease_id)


@dataclass
class JobContext:
    """Everything a handler is allowed to know or touch."""

    request: TaskRequest
    workspace: JobWorkspace
    job_dir: Path
    timeout_s: float
    max_output_bytes: int
    network: bool
    release: str
    started_monotonic: float
    check_cancel: Callable[[], bool]
    delivery: Any = None
    fetcher: Any = None
    router: Any = None
    sandbox: Any = None
    journal: Any = None
    effect_applied: bool = False
    extras: dict[str, Any] = field(default_factory=dict)

    @property
    def job_id(self) -> str:
        return self.request.job_id

    @property
    def private(self) -> JobWorkspace:
        """Per-job private directory inside the outputs tree (logs, envelopes)."""

        return self.workspace.under(self.request.job_id)

    @property
    def kind(self) -> str:
        return self.request.kind

    @property
    def params(self) -> Mapping[str, Any]:
        return self.request.params

    @property
    def spec(self) -> KindSpec:
        return self.request.spec

    def remaining(self) -> float:
        return max(0.0, self.timeout_s - (time.monotonic() - self.started_monotonic))

    def guard(self) -> None:
        """Checkpoint: raise :class:`Canceled` when a cancel was requested."""

        if self.check_cancel():
            raise Canceled()

    def mark_effect(self) -> None:
        self.effect_applied = True

    def out_rel(self, name: object = "") -> str:
        """Job-relative path (already including the shadow prefix)."""

        return self.workspace.full(name) if name not in ("", None) else self.workspace.prefix


MAX_REVIEW_WORKER_ERRORS = 3
REVIEW_TOTAL_TIMEOUT_S = 600.0
# A gate receipt whose job never reached the journal is an orphan, not an
# in-flight registration: reap it only after a submit could no longer be running.
ORPHAN_PLANNED_GRACE_MS = 300_000
#: Substrings that mark an event as "the handler was (or may have been)
#: dispatched". ``start`` is the only name this runner writes, and the journal now
#: refuses any other name on a transition into RUNNING; the rest are a deliberate
#: fail-toward-UNKNOWN net for new entry points (retry, restart, resume).
DISPATCH_EVENT_MARKERS = (
    "start",
    "dispatch",
    "run",
    "execute",
    "exec",
    "recover",
    "resume",
    "retry",
)


def _proven_nonexecution(state: str, job: Mapping[str, Any] | None, dispatched: bool) -> bool:
    """A blocking denial is non-execution only on positive evidence.

    ``effect_applied`` must be a positive zero: a missing value (None), a
    non-numeric string, or a value that raises while being coerced is *unknown*,
    not zero, and lands as UNKNOWN rather than denied (rrtp8 medium: the old
    ``int(job.get("effect_applied") or 0) == 0`` turned unknown into proof, and a
    non-numeric value raised inside the pump and left the receipt planned).
    """
    if state not in {"REJECTED", "CANCELED"} or job is None or dispatched:
        return False
    applied = job.get("effect_applied")
    return applied in (0, False)


def _dispatch_evidence(
    job: Mapping[str, Any] | None, events: Sequence[Mapping[str, Any]] | None
) -> bool:
    """Anything that shows the handler may have run; empty means never dispatched.

    "No ``start`` event" is not proof of non-execution (rrtp8 medium): a retry,
    a post-restart recovery or a future entry point could reach RUNNING under
    another event name. So the evidence is asked for positively -- attempts,
    ``started_ms``, a dispatch-shaped event, or any event naming RUNNING as its
    target. An unreadable job is unknown, never "never ran".
    """
    if job is None:
        return True
    attempts = job.get("attempts")
    # Only an actual integer zero proves no attempts; malformed/missing is unknown.
    if type(attempts) is not int or attempts != 0 or job.get("started_ms") is not None:
        return True
    for event in events or ():
        name = str(event.get("event") or "").casefold()
        if any(marker in name for marker in DISPATCH_EVENT_MARKERS):
            return True
        payload = event.get("payload")
        if isinstance(payload, Mapping):
            target = str(payload.get("to") or payload.get("state") or "").upper()
            if target == STATE_RUNNING:
                return True
    return False


def _orphan_expired(review: Any, now_ms: int) -> bool:
    return now_ms - int(review.get("created_ms") or 0) >= ORPHAN_PLANNED_GRACE_MS


def _reviewed_result(result: Mapping[str, Any], report: Mapping[str, Any]) -> dict[str, Any]:
    """把评审报告并入交付结果；关口若给了脱敏正文，就用它替换 text。

    凭据预扫判出明文时，关口会带回 ``redacted_artifact``（已按同一套规则脱敏）。
    这里只"读一个可选字段"，不引入任何自研层依赖；没有该字段时行为完全不变。
    """
    merged = {**result, "redteam": dict(report)}
    safe = report.get("redacted_artifact")
    if isinstance(safe, str) and safe and isinstance(merged.get("text"), str):
        merged["text"] = safe
    return merged


class TaskRunner:
    """Queue + ledger + executor for the task-layer kinds."""

    def __init__(
        self,
        root: Path,
        *,
        journal: Journal | None = None,
        clock_ms: Callable[[], int] = now_ms,
        monotonic: Callable[[], float] = time.monotonic,
        delivery: Any = None,
        fetcher: Any = None,
        router: Any = None,
        sandbox: Any = None,
        approval_gate: Any = None,
        budget_guard: Any = None,
        redteam: Any = None,
        executor_model: str = "",
        redteam_shadow_workers: int | None = None,
        redteam_shadow_backlog: int | None = None,
    ) -> None:
        self.root = Path(root)
        self.workspace = Workspace(self.root / "workspace", create=True)
        self.journal = journal or Journal(self.root / "journal" / "k0_tasks.sqlite3")
        self._clock_ms = clock_ms
        self._monotonic = monotonic
        self.delivery = delivery
        self.fetcher = fetcher
        self.router = router
        self.sandbox = sandbox
        # K1：None 表示未接闸门（JARVIS_K1_MODE=off 时的唯一形态）。
        self.approval_gate = approval_gate
        self.budget_guard = budget_guard
        # 红队：None 表示 off/未安装；未显式传入时按环境变量装配（缺省 shadow）。
        self.redteam = redteam if redteam is not None else _redteam_gate_from(dict(os.environ))
        # 产生任务的思考模型：评审独立性要拿它比对；拿不到就留空（gate 按未知 fail closed）。
        self.executor_model = str(executor_model or "").strip() or _thinking_model_from(
            dict(os.environ)
        )
        # Legacy constructor knobs remain accepted, but admission is process-wide:
        # sixteen live calls, wait rather than skip, ten-minute end-to-end bound.
        self._redteam_cv = threading.Condition(threading.Lock())
        self._redteam_jobs: set[str] = set()
        self._redteam_inflight = 0
        self._redteam_running = 0
        self._redteam_workers: list[threading.Thread] = []

    # -- construction helpers -----------------------------------------
    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        sandbox: Any = None,
    ) -> TaskRunner | None:
        """Build a runner from ``JARVIS_K0_MODE`` / ``JARVIS_K0_ROOT``.

        When ``JARVIS_K1_MODE`` is ``shadow``/``on`` the K1 approval gate and the
        autonomy-budget guard are attached; ``off`` (default) attaches nothing.
        """

        env = os.environ if environ is None else environ
        if str(env.get("JARVIS_K0_MODE", "")).strip().lower() not in {"on", "1", "true", "yes"}:
            return None
        root = str(env.get("JARVIS_K0_ROOT", "")).strip()
        if not root:
            return None
        gate = _k1_gate_from(env)
        return cls(
            Path(root),
            approval_gate=gate,
            budget_guard=(gate.budget if gate is not None else None),
            sandbox=sandbox,
        )

    # -- submit --------------------------------------------------------
    def submit(
        self,
        payload: Mapping[str, Any],
        *,
        actor: str = "submitter",
        bypass_gate: bool = False,
    ) -> dict[str, Any]:
        """Validate and queue one job; returns the ledger view.

        ``bypass_gate`` 只给审批放行动作使用（``release``），调用方不得自行传 True
        来跳过闸门——这一点由唯一的放行入口 ``release()`` 内部保证。
        """

        try:
            proposed = dict(payload)
            kind = proposed.get("kind")
            if isinstance(kind, str) and is_live(self.root, kind):
                proposed.setdefault("release", ACTIVE)
            request = normalise_request(proposed, live_kinds=live_kinds_for(self.root))
        except TaskRejected as exc:
            self._journal_rejection(payload, exc, actor=actor)
            raise
        replay = self.journal.replay(
            job_id=request.job_id,
            kind=request.kind,
            request_digest=request.digest,
            request=request.record(),
            actor=actor,
        )
        if replay is not None:
            return self.view(replay)
        gate_store = getattr(self.approval_gate, "store", None)
        owned_reviews: list[str] = []
        if self.approval_gate is not None and not bypass_gate:
            decision = self.approval_gate.consider(
                task_kind=request.kind,
                params=request.params,
                network=request.network,
                payload=request.record(),
                actor=actor,
                on_review=owned_reviews.append,
            )
            if decision is not None and decision.blocks:
                return decision.view()
        try:
            row, _created = self.journal.register(
                job_id=request.job_id,
                kind=request.kind,
                request_digest=request.digest,
                request=request.record(),
                release=request.release,
                network=request.network,
                timeout_s=request.timeout_s,
                max_output_bytes=request.max_output_bytes,
                origin=request.origin,
                actor=actor,
                review_ids=tuple(owned_reviews),
            )
        except TaskRejected as exc:
            # Registration can lose a same-ID/different-request race after K1
            # approved this call. Close only its still-planned review, not the
            # competing job's review or any already-terminal outcome.
            if gate_store is not None:
                for review_id in owned_reviews:
                    try:
                        gate_store.finish_planned_self_review(
                            review_id,
                            outcome="rejected",
                            event="self_review.rejected",
                            payload={"incoming_job_id": request.job_id, "error_code": exc.code},
                        )
                    except Exception:
                        # Cleanup must never replace the original request_conflict.
                        import logging

                        logging.getLogger(__name__).warning(
                            "K1 rejected-review cleanup failed: %s", review_id, exc_info=True
                        )

            raise
        # A competing submit may win after preflight. Only this consider call's
        # review belongs to the unqueued action; never scan shared job history.
        if not _created and gate_store is not None:
            for review_id in owned_reviews:
                gate_store.finish_planned_self_review(
                    review_id,
                    outcome="replayed",
                    event="self_review.replayed",
                    payload={
                        "incoming_job_id": request.job_id,
                        "original_job_id": row["job_id"],
                        "state": row["state"],
                        "effect_applied": bool(row["effect_applied"]),
                    },
                )
        # The matching journal operation owns exactly one replay event.
        try:
            from session_registry import register_dispatch_ref

            register_dispatch_ref(None, "k0_job", str(row["job_id"]))
        except Exception:
            pass  # 登记层失败不得影响开单（S1.2.4，铁律 7）
        return self.view(row)

    def release(self, approval_id: str, *, actor: str = "approval") -> dict[str, Any]:
        """审批通过后放行：只有 APPROVED 的审批单能把动作送进执行队列。"""

        if self.approval_gate is None:
            raise TaskRejected("gate_absent", "no approval gate attached")
        record = self.approval_gate.store.get(approval_id)
        if record is None:
            raise TaskRejected("approval_missing", approval_id)
        if record["status"] != "APPROVED":
            raise TaskRejected("approval_not_approved", str(record["status"]))
        payload = self.approval_gate.approved_payload(approval_id)
        if not self.approval_gate.store.mark_released(approval_id):
            raise TaskRejected("approval_already_released", approval_id)
        payload.pop("job_id", None)  # 重新分配，避免与历史 job 冲突
        payload["job_id"] = "k0t-" + digest_of({"approval": approval_id, "payload": payload})[:24]
        view = self.submit(payload, actor=actor, bypass_gate=True)
        self.approval_gate.store.event(
            approval_id, "approval.released", payload={"job_id": view.get("job_id")}
        )
        return view

    def _journal_rejection(self, payload: Any, exc: TaskRejected, *, actor: str) -> None:
        record = dict(payload) if isinstance(payload, Mapping) else {"payload": repr(payload)}
        job_id = record.get("job_id")
        if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id):
            job_id = "k0t-" + digest_of({"refused": record})[:32]
        origin_raw = record.get("origin") if isinstance(record.get("origin"), Mapping) else {}
        origin = {key: value for key, value in origin_raw.items() if key in ORIGIN_KEYS}
        kind = record.get("kind") if isinstance(record.get("kind"), str) else "unknown"
        self.journal.record_rejection(
            job_id=job_id,
            kind=kind,
            request_digest=digest_of({"refused": record}),
            request={"refused_payload": record, "release": record.get("release") or SHADOW},
            origin=origin,
            code=exc.code,
            detail=exc.detail,
            actor=actor,
        )

    # -- execute -------------------------------------------------------
    def run(self, job_id: str, *, actor: str = "runner") -> dict[str, Any]:
        """Execute one pending job to a terminal state."""

        row = self.journal.get(job_id)
        if row is None:
            raise TaskRejected("job_missing", job_id)
        if row["state"] != STATE_PENDING:
            return self.view(row)

        stamp = self._clock_ms()
        if self.journal.cancel_requested(job_id):
            self.journal.transition(
                job_id,
                STATE_CANCELED,
                expect=(STATE_PENDING,),
                actor=actor,
                event="cancel.effective",
                payload={"reason": row["cancel_reason"], "before_start": True},
                finished_ms=stamp,
                error_code="canceled",
                error_detail="cancel requested before the job started",
            )
            return self.view(self.journal.get(job_id) or row)

        request = TaskRequest.from_record(json.loads(row["request_json"]))
        if self.budget_guard is not None:
            budget = self.budget_guard.before_action(f"k0.{request.kind}")
            if not budget.get("allowed"):
                # r4：预算超限 defer 到下一个窗口。不取消、不重排队、不发审批邮件；
                # job 保持 PENDING，下一次 run_pending 再尝试（窗口推进后自会放行）。
                self.journal.event(
                    job_id,
                    "budget.deferred",
                    actor=actor,
                    payload={
                        "state": budget.get("state"),
                        "reason": budget.get("reason"),
                        "retry": "next_window",
                    },
                )
                view = self.view(row)
                view["budget"] = budget
                return view
            self.budget_guard.note_action(f"k0.{request.kind}")
        deadline_ms = stamp + int(request.timeout_s * 1000)
        moved = self.journal.transition(
            job_id,
            STATE_RUNNING,
            expect=(STATE_PENDING,),
            actor=actor,
            event="start",
            payload={
                "kind": request.kind,
                "timeout_s": request.timeout_s,
                "max_output_bytes": request.max_output_bytes,
                "network": request.network,
                "release": request.release,
                "attempt": int(row["attempts"]) + 1,
            },
            started_ms=stamp,
            deadline_ms=deadline_ms,
            attempts=int(row["attempts"]) + 1,
        )
        if not moved:  # another worker won the CAS
            return self.view(self.journal.get(job_id) or row)
        if request.release == ACTIVE:
            try:
                guard_live_access(root=self.root, params=request.params, kind=request.kind)
            except TaskRejected as exc:
                return self._finish(
                    job_id,
                    STATE_FAILED,
                    actor=actor,
                    event="live.refused",
                    error_code=exc.code,
                    error_detail=exc.detail,
                    effect_applied=False,
                )

        started_monotonic = self._monotonic()
        # Shadow-stage kinds write into the shared ``shadow/`` tree; anything
        # else (once a kind is promoted) writes at the workspace root. Either
        # way the runner — not the handler — decides where outputs may land.
        outputs_prefix = "shadow" if request.release == SHADOW else ""
        private_rel = f"{outputs_prefix}/{job_id}" if outputs_prefix else f"jobs/{job_id}"
        job_workspace = JobWorkspace(
            self.workspace, outputs_prefix, job_id=job_id, timeout_s=request.timeout_s
        )
        try:
            self.workspace.ensure_dir(private_rel)
        except TaskRejected as exc:
            return self._finish(
                job_id,
                STATE_FAILED,
                actor=actor,
                event="finish",
                error_code=exc.code,
                error_detail=exc.detail,
                effect_applied=False,
            )
        context = JobContext(
            request=request,
            workspace=job_workspace,
            job_dir=self.workspace.path_of(private_rel),
            timeout_s=request.timeout_s,
            max_output_bytes=request.max_output_bytes,
            network=request.network,
            release=request.release,
            started_monotonic=started_monotonic,
            check_cancel=lambda: self.journal.cancel_requested(job_id),
            delivery=self.delivery,
            fetcher=self.fetcher,
            router=self.router,
            sandbox=self.sandbox,
            journal=self.journal,
        )
        try:
            outcome = handlers.run(request, context)
            elapsed = self._monotonic() - started_monotonic
            if elapsed > request.timeout_s:
                raise TaskFailure(
                    "timeout_exceeded",
                    f"{elapsed:.3f}s > {request.timeout_s}s (handler returned after the ceiling)",
                    effect_applied=context.effect_applied,
                    result=outcome.result,
                )
            if outcome.output_bytes > request.max_output_bytes:
                raise TaskFailure(
                    "output_too_large",
                    f"{outcome.output_bytes} > {request.max_output_bytes}",
                    effect_applied=context.effect_applied,
                    result=outcome.result,
                )
        except Canceled as exc:
            return self._finish(
                job_id,
                STATE_CANCELED,
                actor=actor,
                event="finish.canceled",
                error_code="canceled",
                error_detail=exc.detail,
                effect_applied=context.effect_applied,
                extra={"elapsed_s": round(self._monotonic() - started_monotonic, 3)},
            )
        except TaskFailure as exc:
            return self._finish(
                job_id,
                STATE_FAILED,
                actor=actor,
                event="finish",
                error_code=exc.code,
                error_detail=exc.detail,
                effect_applied=context.effect_applied or exc.effect_applied,
                # 失败留档同样按交付口径落盘：handler 给的 redteam 字段不能冒充回执。
                result=delivery_result(exc.result),
                extra={"elapsed_s": round(self._monotonic() - started_monotonic, 3)},
            )
        except TaskRejected as exc:
            return self._finish(
                job_id,
                STATE_FAILED,
                actor=actor,
                event="finish",
                error_code=exc.code,
                error_detail=exc.detail,
                effect_applied=context.effect_applied,
                extra={"rejected_during_execution": True},
            )
        except BaseException as exc:  # noqa: BLE001 - must never leave RUNNING behind
            # 结果未知：可能已经对外产生副作用，绝不重放；落对账队列（coord off 时 no-op）。
            _mark_k0_unknown(job_id, "handler_error:" + type(exc).__name__)
            return self._finish(
                job_id,
                STATE_FAILED,
                actor=actor,
                event="finish",
                error_code="handler_error",
                error_detail=type(exc).__name__,
                effect_applied=True,
                extra={"uncertain": True},
            )

        elapsed = self._monotonic() - started_monotonic
        # r7：评审之前先把「最终要保存/交付的那一份」定下来 —— 剥掉 handler 提供的
        # redteam 等元字段。之后评审、签名、验签、落盘都只认这一个对象，不再变换；
        # 否则验签通过只能证明「某个中间形态」被批过，不能证明交付内容被批过。
        deliverable = delivery_result(outcome.result)
        if self.journal.cancel_requested(job_id):
            return self._finish(
                job_id,
                STATE_CANCELED,
                actor=actor,
                event="cancel.too_late",
                error_code="canceled_after_completion",
                error_detail="cancel arrived after the handler finished; result kept for audit",
                effect_applied=True,
                result=deliverable,
                output_bytes=outcome.output_bytes,
                extra={"elapsed_s": round(elapsed, 3)},
            )
        if (
            self.redteam is not None
            and request.kind in REDTEAM_KINDS
            and _redteam_mode(self.redteam) in {"on", "shadow"}
        ):
            # Persist the delivery checkpoint before scheduling review. Recovery
            # only reviews this checkpoint and never replays completed execution.
            moved = self.journal.transition(
                job_id,
                STATE_REVIEWING,
                expect=(STATE_RUNNING,),
                actor=actor,
                event="redteam.review_queued",
                payload={"mode": _redteam_mode(self.redteam), "elapsed_s": round(elapsed, 3)},
                result_json=json.dumps(deliverable, sort_keys=True, ensure_ascii=False),
                output_bytes=outcome.output_bytes,
                effect_applied=int(outcome.effect_applied),
            )
            row = self.journal.get(job_id)
            pending = self.view(row)
            if moved:
                self._start_review(row, actor=actor)
            return pending
        result_payload = deliverable
        finished = self._finish(
            job_id,
            STATE_SUCCEEDED,
            actor=actor,
            event="finish",
            result=result_payload,
            output_bytes=outcome.output_bytes,
            effect_applied=outcome.effect_applied,
            extra={"elapsed_s": round(elapsed, 3)},
        )
        return finished

    def _start_review(self, row: Mapping[str, Any], *, actor: str) -> bool:
        """One independent thread per checkpoint; duplicate recover calls coalesce."""
        job_id = str(row["job_id"])
        gate = self.redteam
        thread_name = f"k0-review-{job_id}:{self.journal.path.resolve()}"
        with self._redteam_cv:
            if job_id in self._redteam_jobs:
                return False
            # A different runner in this PID may still own the checkpoint even
            # when its durable claim expired. Only orphaned threads are harvested.
            if any(
                worker.name == thread_name and worker.is_alive() for worker in threading.enumerate()
            ):
                return False
            claim = self.journal.claim_review(
                job_id,
                actor=actor,
                owner=f"{os.getpid()}:{id(self)}",
                now_ms=self._clock_ms(),
                timeout_ms=int(REVIEW_TOTAL_TIMEOUT_S * 1000),
            )
            if claim is None:
                return False
            row = {
                **dict(row),
                "_review_deadline": self._monotonic()
                + max(0.0, (claim["deadline_ms"] - self._clock_ms()) / 1000),
            }
            self._redteam_jobs.add(job_id)
            self._redteam_inflight += 1
            worker = threading.Thread(
                target=self._review_checkpoint,
                args=(dict(row), gate, actor),
                name=thread_name,
                daemon=True,
            )
            self._redteam_workers = [w for w in self._redteam_workers if w.is_alive()]
            self._redteam_workers.append(worker)
            try:
                worker.start()
            except BaseException:
                self._redteam_jobs.remove(job_id)
                self._redteam_inflight -= 1
                self._redteam_cv.notify_all()
                self._review_release(job_id, actor)
                raise
        return True

    def _review_failure(self, row: Mapping[str, Any], gate: Any, actor: str, reason: str) -> None:
        """Infrastructure exhaustion is not approval; keep execution evidence."""
        from .review_policy import job_review_mode as durable_mode

        job_id = str(row["job_id"])
        mode = durable_mode(row["kind"], gate=gate, events=self.journal.events(job_id))
        report = {"verdict": "error", "severity": "critical", "findings": [], "reason": reason}
        self._review_event(job_id, "redteam.review", actor=actor, payload={"mode": mode, **report})
        try:
            result = delivery_result(json.loads(row["result_json"]))
        except (TypeError, ValueError):
            result = {"checkpoint_unreadable": True}
        if not isinstance(result, Mapping):
            result = {"checkpoint_result": result}
        state = (
            STATE_UNKNOWN
            if mode == "on"
            else STATE_FAILED
            if row.get("error_code")
            else STATE_SUCCEEDED
        )
        self._finish(
            job_id,
            state,
            actor=actor,
            event="redteam.worker_exhausted",
            error_code=reason,
            error_detail="review infrastructure exhausted; no approval",
            result=_reviewed_result(result, report),
            effect_applied=bool(row["effect_applied"]),
            output_bytes=row["output_bytes"],
        )

    def _review_event(
        self, job_id: str, event: str, *, actor: str, payload: Mapping[str, Any] | None = None
    ) -> bool:
        """Diagnostic events must never control worker liveness."""
        try:
            self.journal.event(job_id, event, actor=actor, payload=payload)
            return True
        except Exception:
            return False

    def _review_release(self, job_id: str, actor: str) -> None:
        if self._review_event(job_id, "redteam.review_released", actor=actor):
            return
        # The public event writer may itself be broken. Persist the release via
        # the journal transaction primitive so another runner in this live PID
        # can reclaim immediately, not only after process death/the deadline.
        try:
            connection = self.journal._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                self.journal._event(
                    connection,
                    job_id,
                    "redteam.review_released",
                    actor,
                    {"fallback": True},
                    self._clock_ms(),
                )
                connection.commit()
            finally:
                connection.close()
        except Exception:
            # A fully unavailable DB cannot be fixed by a worker. The periodic
            # harvester retries once it recovers; expired live claims are eligible.
            pass

    def _review_closeout(self, row: Mapping[str, Any], gate: Any, actor: str, reason: str) -> None:
        """Bound closeout itself, then try an event-independent terminal CAS."""
        job_id = str(row["job_id"])
        for attempt in range(3):
            try:
                self._review_failure(row, gate, actor, reason)
                return
            except Exception:
                if attempt < 2:
                    time.sleep(0.05 * (2**attempt))
        try:
            from .review_policy import job_review_mode as durable_mode

            try:
                mode = durable_mode(row["kind"], gate=gate, events=self.journal.events(job_id))
            except Exception:
                mode = "on"  # Cannot prove the durable checkpoint was shadow.
            report = {"verdict": "error", "severity": "critical", "findings": [], "reason": reason}
            try:
                result = delivery_result(json.loads(row["result_json"]))
            except (TypeError, ValueError):
                result = {"checkpoint_unreadable": True}
            if not isinstance(result, Mapping):
                result = {"checkpoint_result": result}
            state = (
                STATE_UNKNOWN
                if mode == "on"
                else STATE_FAILED
                if row.get("error_code")
                else STATE_SUCCEEDED
            )
            moved = self.journal.transition(
                job_id,
                state,
                expect=(STATE_REVIEWING,),
                actor=actor,
                finished_ms=self._clock_ms(),
                error_code=reason,
                error_detail="review closeout exhausted; no approval",
                result_json=json.dumps(_reviewed_result(result, report), ensure_ascii=False),
                effect_applied=int(bool(row["effect_applied"])),
                output_bytes=row["output_bytes"],
            )
            if moved and self.approval_gate is not None:
                final = self.journal.get(job_id)
                self._note_owned_outcome(
                    job_id, state=final["state"], error_code=final["error_code"]
                )
        except Exception:
            # Release in the caller's finally; harvest can retry after DB repair.
            pass

    def _note_owned_outcome(
        self, job_id: str, *, state: str, error_code: str | None = None, reviews: Any = None
    ) -> list[str]:
        gate = self.approval_gate
        store = getattr(gate, "store", None)
        if store is None:
            # Lightweight observer adapters have no approval rows to misattribute.
            return gate.note_outcome(job_id, state=state, error_code=error_code)
        if state == STATE_REVIEWING:
            return []
        owned: set[str] = set()
        events = self.journal.events(job_id)
        submits = [event.get("payload", {}) for event in events if event["event"] == "submit"]
        ownership_proven = bool(submits)
        for payload in submits:
            ids = payload.get("k1_review_ids")
            # Every submission must prove ownership; mixed/invalid history is
            # uncertainty, not evidence that an unlisted review never executed.
            if not isinstance(ids, (list, tuple)) or not all(isinstance(i, str) for i in ids):
                ownership_proven = False
                continue
            owned.update(ids)
        job = self.journal.get(job_id)
        # A canceled RUNNING job was dispatched: its handler may have acted even
        # with effect_applied still 0, so cancel/closeout proves nothing there.
        # Evidence is asked for positively, never inferred from a missing event.
        dispatched = _dispatch_evidence(job, events)
        blocked = _proven_nonexecution(state, job, dispatched)
        pending = reviews if reviews is not None else store.planned_self_reviews(job_id=job_id)
        updated: list[str] = []
        for review in pending:
            review_id = review["review_id"]
            if review["decision"] == "deny" and review.get("mode") == "on" and blocked:
                # A blocking denial is non-execution even when the receipt owns it.
                outcome = "denied"
            elif review_id not in owned:
                # Shadow/off never intercept: unlisted is not superseded there.
                outcome = (
                    "superseded" if ownership_proven and review.get("mode") == "on" else "unknown"
                )
            else:
                outcome = {"SUCCEEDED": "committed", "FAILED": "failed"}.get(state, "unknown")
            if store.finish_planned_self_review(
                review_id,
                outcome=outcome,
                event="self_review.outcome",
                payload={"state": state, "error_code": error_code, "outcome": outcome},
            ):
                updated.append(review_id)
        return updated

    def harvest_outcomes(self) -> list[str]:
        """Repair terminal K0 receipts still planned in K1, without execution.

        K1's durable planned rows are the retry queue; its transactional CAS
        makes concurrent pumps and a crash after notification idempotent.
        """
        gate = self.approval_gate
        store = getattr(gate, "store", None)
        reviews = getattr(store, "planned_self_reviews", None)
        if store is None or not callable(reviews):
            return []
        try:
            # This is a scan hint, not an acknowledgement watermark. Concurrent
            # pumps may repeat/defer pages; wraparound revisits them and receipt
            # CAS makes completion idempotent (no strict latency guarantee).
            cursor = getattr(self, "_outcome_cursor", 0)
            pending = reviews(after_id=cursor, limit=200)
            if not pending and cursor:
                pending = reviews(after_id=0, limit=200)
            self._outcome_cursor = pending[-1]["id"] if pending else 0
        except Exception:
            return []  # Store recovery is retried by the next periodic pump.
        repaired: list[str] = []
        for review in pending:
            job_id = review.get("job_id")
            try:
                row = self.journal.get(str(job_id)) if job_id else None
                if row is not None and row["state"] in TERMINAL_STATES:
                    if self._note_owned_outcome(
                        job_id, state=row["state"], error_code=row["error_code"], reviews=[review]
                    ):
                        if job_id not in repaired:
                            repaired.append(job_id)
                elif row is None and _orphan_expired(review, self._clock_ms()):
                    # Gate wrote the receipt but registration never committed, so
                    # no terminal state will ever close it: reaping keeps a failed
                    # submit from pinning an in-flight receipt forever.
                    store.finish_planned_self_review(
                        review["review_id"],
                        outcome="unknown",
                        event="self_review.orphaned",
                        payload={"job_id": job_id, "reason": "no_journal_job"},
                    )
            except Exception:
                continue  # One unavailable receipt must not starve other jobs.
        return repaired

    def harvest_reviews(self, *, actor: str = "review-harvest") -> list[str]:
        """Periodic pump recovery, without restarting or rerunning execution.

        claim_review preserves the original 600s budget and allows expired live
        PID claims to finalize. _start_review coalesces a still-live local thread.
        """
        started: list[str] = []
        for row in self.journal.jobs(state=STATE_REVIEWING, limit=2147483647):
            try:
                if self._start_review(row, actor=actor):
                    started.append(str(row["job_id"]))
            except Exception:
                continue  # One unavailable checkpoint must not starve the rest.
        return started

    def _review_checkpoint(self, row: Mapping[str, Any], gate: Any, actor: str) -> None:
        job_id = str(row["job_id"])
        deadline = row.get("_review_deadline", self._monotonic() + REVIEW_TOTAL_TIMEOUT_S)
        try:
            # Reading the retry ledger is not itself proof of exhausted workers.
            # Never reset an unreadable count to zero and approve the checkpoint.
            # Bound transient read retries separately from actual worker failures.
            errors = MAX_REVIEW_WORKER_ERRORS  # Fail-closed until the ledger is read.
            for attempt in range(3):
                try:
                    errors = sum(
                        e["event"] == "redteam.worker_error" for e in self.journal.events(job_id)
                    )
                    break
                except Exception as exc:
                    self._review_event(
                        job_id,
                        "redteam.journal_error",
                        actor=actor,
                        payload={
                            "error": type(exc).__name__,
                            "count": attempt + 1,
                            "pid": os.getpid(),
                        },
                    )
                    if attempt == 2 or self._monotonic() >= deadline:
                        self._review_closeout(row, gate, actor, "review_journal_unavailable")
                        return
                    time.sleep(min(0.05 * (2**attempt), max(0.0, deadline - self._monotonic())))
            while True:
                if errors >= MAX_REVIEW_WORKER_ERRORS:
                    self._review_closeout(row, gate, actor, "review_worker_errors_exhausted")
                    return
                if self._monotonic() >= deadline:
                    self._review_closeout(row, gate, actor, "review_deadline_exceeded")
                    return
                try:
                    self._review_checkpoint_once(row, gate, actor, deadline)
                    return
                except Exception as exc:
                    errors += 1
                    self._review_event(
                        job_id,
                        "redteam.worker_error",
                        actor=actor,
                        payload={"error": type(exc).__name__, "count": errors, "pid": os.getpid()},
                    )
        finally:
            # Release before notifying waiters: wait_redteam implies ownership
            # has been relinquished even when the public release event failed.
            try:
                self._review_release(job_id, actor)
            finally:
                with self._redteam_cv:
                    self._redteam_jobs.discard(job_id)
                    self._redteam_inflight -= 1
                    self._redteam_cv.notify_all()

    def _review_checkpoint_once(
        self, row: Mapping[str, Any], gate: Any, actor: str, deadline: float
    ) -> None:
        job_id = str(row["job_id"])
        import review_lane

        request = TaskRequest.from_record(json.loads(row["request_json"]))
        result = delivery_result(json.loads(row["result_json"]))
        required_mode = job_review_mode(request.kind, gate=gate, events=self.journal.events(job_id))

        def evaluate() -> dict[str, Any]:
            with self._redteam_cv:
                self._redteam_running += 1
            try:
                return self._redteam_evaluate(
                    gate, request, dict(request.params), result, actor=actor
                )
            finally:
                with self._redteam_cv:
                    self._redteam_running -= 1

        try:
            # Translate injected clocks; retries keep the checkpoint's budget.
            decision = review_lane.run_review(
                evaluate,
                deadline=review_lane.time.monotonic() + max(0.0, deadline - self._monotonic()),
            )
            report = decision["report"]
            if self._monotonic() >= deadline:
                raise review_lane.ReviewDeadlineExceeded("checkpoint deadline exceeded")
        except review_lane.ReviewDeadlineExceeded:
            self._review_closeout(row, gate, actor, "review_deadline_exceeded")
            return
        except Exception as exc:
            report = {
                "verdict": "error",
                "severity": "critical",
                "findings": [],
                "reason": f"review_failed:{type(exc).__name__}",
            }
            self.journal.event(
                job_id, "redteam.review", actor=actor, payload={"mode": required_mode, **report}
            )
        blocked = _redteam_blocks(required_mode, report)
        self._finish(
            job_id,
            STATE_FAILED if blocked else STATE_SUCCEEDED,
            actor=actor,
            event="redteam.rejected" if blocked else "finish",
            error_code="redteam_rejected" if blocked else None,
            error_detail="红队评审未通过：执行已发生，结果保留但未采纳" if blocked else None,
            effect_applied=bool(row["effect_applied"]),
            output_bytes=row["output_bytes"],
            result=_reviewed_result(result, report),
        )

    def _job_attempt(self, job_id: str) -> str:
        """当前交付 attempt（journal 的 attempts 计数）；读不到返回空串（放行侧失败关闭）。"""

        try:
            row = self.journal.get(job_id) or {}
        except Exception:  # noqa: BLE001 - 读不到不等于放行
            return ""
        value = row.get("attempts") if isinstance(row, Mapping) else None
        if value in (None, ""):
            return ""
        try:
            return str(int(value))
        except (TypeError, ValueError):
            return ""

    def _redteam_evaluate(
        self,
        gate: Any,
        request: TaskRequest,
        params: Mapping[str, Any],
        result: Any,
        *,
        actor: str,
    ) -> dict[str, Any]:
        decision: dict[str, Any]
        attempt = self._job_attempt(request.job_id)
        # r7：被审产出只有一份 —— 传进来的就是交付口径的结果（元字段已剥）。
        # 评审、签名、验签全部用这个构造，保存出去的也是同一份内容。
        artifact_result = dict(result or {})
        artifact = job_artifact(request.kind, params, artifact_result)
        try:
            decision = gate.check_job(
                kind=request.kind,
                params=dict(params),
                result=dict(artifact_result),
                summary=str(params.get("command") or params.get("path") or "")[:200],
                executor_model=self.executor_model,
                job_id=request.job_id,
                attempt=attempt,
            )
        except Exception as exc:  # noqa: BLE001 - 评审崩溃按 fail closed 处理，不改执行事实
            mode = str(getattr(gate, "mode", "shadow"))
            decision = {
                "mode": mode,
                "blocked": mode == "on",
                "report": {
                    "verdict": "error",
                    "severity": "critical",
                    "findings": [],
                    "reviewer_model": "",
                    "round": 1,
                    "review_id": "",
                    "reason": f"redteam_gate_crashed:{type(exc).__name__}",
                },
            }
        report = decision.get("report") if isinstance(decision, Mapping) else None
        if not isinstance(report, Mapping):
            report = {
                "mode": _redteam_mode(gate),
                "verdict": "error",
                "severity": "critical",
                "findings": [],
                "reviewer_model": "",
                "round": 1,
                "review_id": "",
                "reason": "redteam_receipt_malformed",
            }
        report = dict(report)
        mode = _redteam_mode(gate)
        # 同步接入层自己验回执：签名 + job/round 绑定 + 新鲜度 + **本次产出的摘要**。
        # 结构完整但没签名、或签的是别的产出的 pass，不能因为「长得像回执」就放行：
        # 自称 pass 的一律改写成 error，并记下 receipt_verified=False 供下游再判。
        verification: dict[str, Any] = {"valid": False, "reason": "not_enforced"}
        if mode == "on":
            verification = delivery_receipt(
                report,
                job_id=request.job_id,
                artifact=artifact,
                round_no=1,
                attempt=attempt,
            )
            if not verification.get("valid"):
                # 只在它自称 pass 时改判：已经 fail/error 的回执保持原结论与原文，
                # 但同样记下「没验过」，下游只看 blocked 也一样拦。
                if str(report.get("verdict") or "").strip().lower() == "pass":
                    report.update(
                        verdict="error",
                        severity="critical",
                        findings=[],
                        reason="redteam_receipt_unverified:"
                        + str(verification.get("reason") or "unknown"),
                    )
                report.update(
                    receipt_verified=False,
                    receipt_problem=str(verification.get("reason") or ""),
                )
            else:
                report.update(receipt_verified=True, receipt_problem="")
        # 交付口径由接入层自己算：关口返回的 blocked 只是它的自述，不采信。
        blocked = _redteam_blocks(mode, report)
        self.journal.event(
            request.job_id,
            "redteam.review",
            actor=actor,
            payload={
                "mode": mode,
                "verdict": report.get("verdict"),
                "severity": report.get("severity"),
                "review_id": report.get("review_id"),
                "reviewer_model": report.get("reviewer_model"),
                "reviewer_provider": report.get("reviewer_provider"),
                "finding_count": len(report.get("findings") or []),
                # 回执摘要一并入 journal：SelfDispatch 靠它证明「展示的 findings 没被改」，
                # 以及「这张回执批的就是这份产出」。
                "findings_sha256": report.get("findings_sha256"),
                "artifact_sha256": report.get("artifact_sha256"),
                "round": report.get("round"),
                # 这次评审批的是哪一版交付：SelfDispatch 用它与回执签过的 attempt 比对。
                "attempt": attempt,
                "receipt_error": report.get("receipt_error"),
                "receipt_verified": report.get("receipt_verified"),
                "receipt_problem": report.get("receipt_problem") or verification.get("reason"),
                "blocked": blocked,
                "executor_model": self.executor_model,
                "reviewer_independent": _redteam_independence(gate),
            },
        )
        return {"mode": mode, "blocked": blocked, "report": dict(report)}

    def redteam_shadow_stats(self) -> dict[str, int]:
        """Compatibility snapshot; process-wide admission is sixteen, no skips."""
        with self._redteam_cv:
            return {
                "workers": 16,
                "backlog": 0,
                "capacity": 16,
                "inflight": self._redteam_inflight,
                "running": self._redteam_running,
                "queued": max(0, self._redteam_inflight - self._redteam_running),
                "threads": sum(item.is_alive() for item in self._redteam_workers),
                "skipped": 0,
            }

    def wait_redteam(self, timeout: float = 10.0) -> bool:
        """等所有后台评审结束（测试/收尾用）；返回是否全部在期限内结束。"""

        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._redteam_cv:
            while self._redteam_inflight:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._redteam_cv.wait(remaining)
        return True

    def _audit_live(self, request: TaskRequest, finished: Mapping[str, Any], *, actor: str) -> None:
        """Append a queryable live receipt; beat failure never changes the job result."""

        actual = finished.get("result") if isinstance(finished.get("result"), Mapping) else {}
        self.journal.event(
            request.job_id,
            "live.audit",
            actor=actor,
            payload={
                "kind": request.kind,
                "input_sha256": request.digest,
                "state": finished.get("state"),
                "sandbox_result": actual if request.kind == "sandbox.exec" else None,
                "actual_change": actual,
                "success": finished.get("state") == STATE_SUCCEEDED,
            },
        )
        try:
            subprocess.run(["devmap", "beat", "k0"], check=False, capture_output=True, timeout=5)
        except OSError:
            self.journal.event(
                request.job_id, "live.beat_failed", actor=actor, payload={"reason": "unavailable"}
            )

    def _finish(
        self,
        job_id: str,
        state: str,
        *,
        actor: str,
        event: str,
        error_code: str | None = None,
        error_detail: str | None = None,
        effect_applied: bool = False,
        result: Mapping[str, Any] | None = None,
        output_bytes: int | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"state": state, "effect_applied": bool(effect_applied)}
        if error_code:
            payload["error_code"] = error_code
        if result:
            payload["result_keys"] = sorted(result)
        payload.update(dict(extra or {}))
        moved = self.journal.transition(
            job_id,
            state,
            expect=(STATE_RUNNING, STATE_REVIEWING),
            actor=actor,
            event=event,
            payload=payload,
            finished_ms=self._clock_ms(),
            error_code=error_code,
            error_detail=error_detail,
            effect_applied=1 if effect_applied else 0,
            result_json=json.dumps(dict(result), sort_keys=True, ensure_ascii=False)
            if result is not None
            else None,
            output_bytes=output_bytes,
        )
        row = self.journal.get(job_id)
        if row is None:  # pragma: no cover - row cannot disappear
            raise TaskRejected("job_missing", job_id)
        view = self.view(row)
        if not moved:
            return view
        state = row["state"]
        error_code = row["error_code"]
        # r4：把该 job 的 planned 记账回填成 committed/failed/unknown。
        # 结果未知（UNKNOWN/KILLED 之类）只记 unknown，不自动重做。
        if self.approval_gate is not None:
            try:
                note = self._note_owned_outcome(job_id, state=state, error_code=error_code)
            except Exception as exc:  # pragma: no cover - 记账失败不能改变 job 结论
                self.journal.event(
                    job_id,
                    "self_review.note_failed",
                    actor=actor,
                    payload={"error": type(exc).__name__},
                )
            else:
                if note:
                    view["self_review_outcomes"] = note
        if row["release"] == ACTIVE:
            self._audit_live(
                TaskRequest.from_record(json.loads(row["request_json"])), view, actor=actor
            )
        return view

    def run_pending(self, *, limit: int = 1, actor: str = "runner") -> list[dict[str, Any]]:
        done: list[dict[str, Any]] = []
        for row in self.journal.pending(limit=limit):
            done.append(self.run(row["job_id"], actor=actor))
        return done

    # -- cancel / recover ---------------------------------------------
    def cancel(self, job_id: str, *, reason: str, actor: str) -> dict[str, Any]:
        row = self.journal.get(job_id)
        if row is None:
            raise TaskRejected("job_missing", job_id)
        accepted = self.journal.request_cancel(job_id, actor=actor, reason=reason)
        if accepted and row["state"] == STATE_PENDING:
            self.journal.transition(
                job_id,
                STATE_CANCELED,
                expect=(STATE_PENDING,),
                actor=actor,
                event="cancel.effective",
                payload={"reason": reason, "before_start": True},
                finished_ms=self._clock_ms(),
                error_code="canceled",
                error_detail="cancel requested before the job started",
            )
        return self.view(self.journal.get(job_id) or row)

    def recover(self) -> list[str]:
        recovered = self.journal.recover_unfinished()
        for row in self.journal.jobs(state=STATE_REVIEWING, limit=2147483647):
            if self._start_review(row, actor="recovery"):
                recovered.append(row["job_id"])
        return recovered

    # -- reads ---------------------------------------------------------
    def view(self, row: Mapping[str, Any], *, include_events: bool = False) -> dict[str, Any]:
        reviewing = row["state"] == STATE_REVIEWING
        unresolved = review_unresolved(row)
        result = (
            json.loads(row["result_json"]) if row.get("result_json") and not reviewing else None
        )
        if unresolved:
            # Diagnostics remain inspectable; unaccepted execution output does not.
            diagnostic = result.get("redteam") if isinstance(result, Mapping) else None
            result = {"redteam": diagnostic} if diagnostic is not None else None
        view: dict[str, Any] = {
            "job_id": row["job_id"],
            "kind": row["kind"],
            "state": row["state"],
            "release": row["release"],
            "created_ms": row["created_ms"],
            "started_ms": row["started_ms"],
            "finished_ms": row["finished_ms"],
            "deadline_ms": row["deadline_ms"],
            "attempts": row["attempts"],
            "timeout_s": row["timeout_s"],
            "max_output_bytes": row["max_output_bytes"],
            "output_bytes": row["output_bytes"],
            "network": bool(row["network"]),
            "origin": json.loads(row["origin_json"]) if row["origin_json"] else {},
            "effect_applied": bool(row["effect_applied"]),
            "error_code": row["error_code"],
            "error_detail": row["error_detail"],
            "result": result,
        }
        if reviewing:
            view.update(
                phase="reviewing",
                status_label="已执行，审查中",
                review_pending=True,
                approved=False,
                execution_completed=True,
            )
        if unresolved:
            view.update(
                phase="review_unresolved",
                status_label="已执行、审查未决，需要 Sir 确认",
                summary="已执行、审查未决，需要 Sir 确认",
                review_unresolved=True,
                do_not_replay=True,
                approved=False,
                execution_completed=True,
            )
        if row["cancel_requested_ms"]:
            view["cancel"] = {
                "requested_ms": row["cancel_requested_ms"],
                "reason": row["cancel_reason"],
                "actor": row["cancel_actor"],
            }
        if include_events:
            view["events"] = self.journal.events(row["job_id"])
        return view

    def status(self, job_id: str, *, include_events: bool = True) -> dict[str, Any] | None:
        row = self.journal.get(job_id)
        if row is None:
            return None
        return self.view(row, include_events=include_events)

    def list_jobs(self, *, state: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return [self.view(row) for row in self.journal.jobs(state=state, limit=limit)]

    def describe(self) -> dict[str, Any]:
        return {
            "root": str(self.root),
            "workspace": str(self.workspace.root),
            "journal": str(self.journal.path),
            "shadow_only": list(shadow_only_kinds()),
            "kinds": {
                name: {
                    "release": spec.release,
                    "network_capable": spec.network_capable,
                    "writes_files": spec.writes_files,
                    "default_timeout_s": spec.default_timeout_s,
                    "max_timeout_s": spec.max_timeout_s,
                    "default_max_output_bytes": spec.default_max_output_bytes,
                    "max_output_bytes": spec.max_output_bytes,
                    "effects": list(spec.effects),
                }
                for name, spec in sorted(handlers.registry().items())
            },
        }


def active_kinds() -> tuple[str, ...]:
    return tuple(name for name, spec in handlers.registry().items() if spec.release == ACTIVE)


def kind_spec(name: str) -> KindSpec:
    return get_kind(name)


def live_kinds_for(root: Path) -> frozenset[str]:
    """Keep operator-file IO out of request-shape validation."""

    from .live import is_live, live_kinds

    return frozenset(kind for kind in live_kinds(root) if is_live(root, kind))
