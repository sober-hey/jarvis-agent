"""Pending review must not irreversibly finalize the K1 execution receipt."""

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))


def test_review_pending_keeps_k1_planned_until_terminal_outcome():
    from jarvis.k1_approval_outbox import K1ApprovalGate

    mutations = []
    store = SimpleNamespace(
        self_reviews=lambda **kw: [{"review_id": "review", "outcome": "planned"}],
        finish_planned_self_review=lambda *a, **kw: mutations.append((a, kw)) is None,
    )
    gate = K1ApprovalGate.__new__(K1ApprovalGate)
    gate.store = store
    assert gate.note_outcome("job", state="REVIEWING") == []
    assert mutations == []
    assert gate.note_outcome("job", state="SUCCEEDED") == ["review"]
    assert mutations[0][1]["outcome"] == "committed"
