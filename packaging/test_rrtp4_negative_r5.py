"""Frozen release-10 function controls; never deployed or allowed real I/O."""
import os
from types import SimpleNamespace
import pytest
from k0_tasks_runtime import K0TaskService
import k1_approval_bridge
from test_k0_outcome_ownership_r5 import rig, insert
from pathlib import Path


def record(message):
    with (Path(os.environ['TMPDIR']) / 'rrtp4-negative.jsonl').open('a') as stream:
        stream.write(message + '\n')

LEGACY = {'harvest_outcomes': 'def harvest_outcomes(self) -> list[str]:\n    """Repair terminal K0 receipts still planned in K1, without execution.\n\n    K1\'s durable planned rows are the retry queue; its transactional CAS\n    makes concurrent pumps and a crash after notification idempotent.\n    """\n    gate = self.approval_gate\n    reviews = getattr(getattr(gate, "store", None), "self_reviews", None)\n    if not callable(reviews):\n        return []\n    try:\n        pending = reviews(limit=2147483647)\n    except Exception:\n        return []  # Store recovery is retried by the next periodic pump.\n    repaired: list[str] = []\n    seen: set[str] = set()\n    for review in pending:\n        job_id = review.get("job_id")\n        if review.get("outcome") != "planned" or not job_id or job_id in seen:\n            continue\n        seen.add(job_id)\n        try:\n            row = self.journal.get(job_id)\n            if row is not None and row["state"] in TERMINAL_STATES:\n                if gate.note_outcome(job_id, state=row["state"], error_code=row["error_code"]):\n                    repaired.append(job_id)\n        except Exception:\n            continue  # One unavailable receipt must not starve other jobs.\n    return repaired', 'deliver_only': 'def deliver_only(self, store: Any, *, max_results: int = 20) -> int:\n    """Write back finished jobs without running new ones."""\n\n    self._inspect_reviews("harvest_reviews")\n\n    reconcile = getattr(self.runner, "harvest_outcomes", None)\n    if callable(reconcile):\n        reconcile()\n\n    def sink(note: Mapping[str, Any]) -> None:\n        store.append(RESULT_EVENT, dict(note), source="k0")\n\n    self._inspect_reviews("report_reviewing", store)\n    return int(self.dispatch.deliver(sink, limit=int(max_results)))', 'review_resolution_for_email': 'def review_resolution_for_email(request: dict[str, Any], *, runner: Any,\n                                peer_uid: int | None) -> dict[str, Any] | None:\n    """Explicit command on the existing Sir mail ingress, before model routing.\n\n    Same trust boundary as company_email_admit: daemon-owned Sir address plus\n    same-uid Unix socket peer. No caller-provided actor/confirmation is trusted.\n    """\n    text = request.get("text")\n    if not isinstance(text, str) or not text.strip().startswith("解除审查"):\n        return None\n    allowed = os.environ.get("JARVIS_SIR_EMAIL", "").strip().lower()\n    sender = request.get("from")\n    if (request.get("channel") != "email" or peer_uid != os.geteuid() or not allowed\n            or not isinstance(sender, str) or sender.strip().lower() != allowed):\n        return {"error": "review_resolution_forbidden", "reply": "拒绝解除：需要 Sir 注册邮箱和可信邮件通道。"}\n    import re\n    # Only the new first line is a command; quoted mail cannot authorize a retry.\n    match = re.fullmatch(r"解除审查[ \\t]+([A-Za-z0-9][A-Za-z0-9_.:-]{0,127})[ \\t]+([^\\r\\n]{1,1000})",\n                         text.strip())\n    if match is None or not match[2].strip():\n        return {"error": "invalid_review_resolution", "reply": "格式：解除审查 <job_id> <明确解除原因>"}\n    if runner is None:\n        return {"error": "k0_disabled", "reply": "K0 未启用，未写入解除事件。"}\n    try:\n        result = runner.journal.resolve_review(match[1], actor="sir", reason=match[2],\n            apply=True, source="email", message_id=str(request.get("message_id") or "")[:500])\n    except Exception as exc:  # no model fallback and no leaked ledger details\n        from jarvis.k0.tasks.errors import TaskRejected\n        code = exc.code if isinstance(exc, TaskRejected) else "review_resolution_failed"\n        return {"error": code, "reply": "未解除：" + code}\n    return {"review_resolution": result,\n            "reply": f"已确认解除 {match[1]} 的跨任务去重。原任务仍为 UNKNOWN，不采纳未审结果，也不会自动重做；请重新提交请求（使用新 job_id）。"}'}


def old(name):
    scope = {'TERMINAL_STATES': {'SUCCEEDED', 'FAILED', 'UNKNOWN'},
             'Any': object, 'os': os}
    exec(LEGACY[name], scope)
    return scope[name]


def test_release10_misattributed_loser_and_deny_receipts(rig):
    runner, store = rig
    job = 'negative-owner'
    runner.submit({'job_id': job, 'kind': 'workspace.write',
        'params': {'path': 'negative.txt', 'content': 'once'}})
    winner = store.self_reviews(job_id=job)[0]['review_id']
    store.update_self_review(winner, outcome='planned')
    insert(store, 'negative-loser', job)
    insert(store, 'negative-deny', job, decision='deny')
    assert runner.journal.transition(job, 'SUCCEEDED', expect=('PENDING',))
    old('harvest_outcomes')(runner)
    outcomes = {r['review_id']: r['outcome'] for r in store.self_reviews(job_id=job)}
    assert set(outcomes.values()) == {'committed'}
    record('NEGATIVE release-10: winner/loser/deny all committed (reproduced)')


def test_release_gate_environment():
    import resource
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    assert soft <= 1024
    record(f'RELGATE uid={os.geteuid()} FD_soft={soft} FD_hard={hard}')


def test_release10_unbounded_history_read(rig, monkeypatch):
    runner, store = rig
    limits = []
    monkeypatch.setattr(store, 'self_reviews', lambda **kw: limits.append(kw['limit']) or [])
    old('harvest_outcomes')(runner)
    assert limits == [2147483647]
    record('NEGATIVE release-10: all-history limit=2147483647 (reproduced)')


def test_release10_reconcile_error_blocks_delivery(rig, monkeypatch):
    runner, _ = rig
    called = []
    def broken():
        raise OSError('negative injected reconciliation error')
    monkeypatch.setattr(runner, 'harvest_outcomes', broken)
    service = K0TaskService(runner, session_id='negative',
        dispatch=SimpleNamespace(deliver=lambda *a, **kw: called.append(True)))
    with pytest.raises(OSError, match='negative injected'):
        old('deliver_only')(service, SimpleNamespace())
    assert called == []
    record('NEGATIVE release-10: reconciliation error blocked deliver (reproduced)')


def test_release10_same_uid_self_asserted_email_is_accepted(monkeypatch):
    monkeypatch.setenv('JARVIS_SIR_EMAIL', 'sir@example.invalid')
    calls = []
    runner = SimpleNamespace(journal=SimpleNamespace(resolve_review=lambda *a, **kw:
        calls.append(a) or {'resolved': True}))
    request = {'type':'chat','channel':'email','from':'sir@example.invalid',
               'text':'解除审查 negative-job allow retry', 'message_id':'negative'}
    result = old('review_resolution_for_email')(request, runner=runner, peer_uid=os.geteuid())
    assert calls and result['review_resolution']['resolved']
    calls.clear()
    result = k1_approval_bridge.review_resolution_for_email(request, runner=runner, peer_uid=os.geteuid())
    assert not calls and result['error'] == 'review_resolution_forbidden'
    record('NEGATIVE release-10: same-uid self-asserted email accepted; r5 rejected')
