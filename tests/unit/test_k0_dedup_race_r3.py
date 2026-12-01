"""Deterministic same-ID K1 interleavings; real SQLite, fixture reviewer/I/O."""

import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "packaging")]
from jarvis.k0.tasks.handlers.web_fetch import FetchResult  # noqa: E402 - import after sys.path setup for the kernel
from jarvis.k0.tasks.journal import Journal  # noqa: E402 - import after sys.path setup for the kernel
from jarvis.k0.tasks.runner import TaskRunner  # noqa: E402 - import after sys.path setup for the kernel
from jarvis.k1_approval_outbox import ApprovalStore, K1ApprovalGate  # noqa: E402 - import after sys.path setup for the kernel
from jarvis.k1_self_review import ReviewOutcome  # noqa: E402 - import after sys.path setup for the kernel


@pytest.fixture
def pair(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_REDTEAM_MODE", "off")
    calls = []

    class Reviewer:
        def review(self, messages):
            return ReviewOutcome(decision="approve", reason="fixture", model="fixture")

    class Fetcher:
        def fetch(self, url, **kwargs):
            calls.append(url)
            return FetchResult(
                url=url,
                final_url=url,
                status=200,
                content_type="text/plain",
                body=b"ok",
                provider="fixture",
            )

    runners = []
    for _ in range(2):
        store = ApprovalStore(tmp_path / "approvals.sqlite3", clock_ms=lambda: 1000000)
        gate = K1ApprovalGate(
            store,
            mode="on",
            reviewer=Reviewer(),
            outbox_dir=tmp_path / "outbox",
            fyi_enabled=False,
            clock_ms=lambda: 1000000,
        )
        runners.append(
            TaskRunner(
                tmp_path,
                journal=Journal(tmp_path / "tasks.sqlite3", clock=lambda: 1000000),
                approval_gate=gate,
                fetcher=Fetcher(),
                clock_ms=lambda: 1000000,
            )
        )
    yield *runners, calls
    for runner in runners:
        runner.approval_gate.store.close()


def payload():
    return {
        "job_id": "same-id-race",
        "kind": "web.fetch",
        "network": True,
        "params": {"url": "https://example.com/test", "dest": "test.txt"},
    }


def test_same_id_loser_closes_only_its_own_review(pair, monkeypatch):
    loser, winner, calls = pair
    real_consider = loser.approval_gate.consider
    winner_review = []

    def interleave(**kwargs):
        # Loser already passed preflight; winner creates its review after that.
        assert winner.submit(payload())["state"] == "PENDING"
        winner_review.append(
            winner.approval_gate.store.self_reviews(job_id="same-id-race")[0]["review_id"]
        )
        return real_consider(**kwargs)

    monkeypatch.setattr(loser.approval_gate, "consider", interleave)
    assert loser.submit(payload())["state"] == "PENDING"
    store = winner.approval_gate.store
    rows = {row["review_id"]: row for row in store.self_reviews(job_id="same-id-race")}
    assert len(rows) == 2
    assert rows[winner_review[0]]["outcome"] == "planned", rows
    (loser_id,) = set(rows) - set(winner_review)
    assert rows[loser_id]["outcome"] == "replayed"
    assert [e["event"] for e in store.events(loser_id)].count("self_review.replayed") == 1
    assert not any(e["event"] == "self_review.replayed" for e in store.events(winner_review[0]))
    assert winner.run("same-id-race")["state"] == "SUCCEEDED"
    rows = {row["review_id"]: row for row in store.self_reviews(job_id="same-id-race")}
    assert rows[winner_review[0]]["outcome"] == "committed"
    assert rows[loser_id]["outcome"] == "replayed"
    assert calls == ["https://example.com/test"]


@pytest.mark.parametrize("terminal", ["committed", "failed", "unknown"])
def test_note_outcome_cas_preserves_concurrent_terminal(pair, monkeypatch, terminal):
    runner, other, _ = pair
    assert runner.submit(payload())["state"] == "PENDING"
    store, competitor = runner.approval_gate.store, other.approval_gate.store
    review_id = store.self_reviews(job_id="same-id-race")[0]["review_id"]
    original_immediate = store._immediate
    raced = []

    @contextmanager
    def interleave_before_write():
        # note_outcome has read planned; another connection wins before its write.
        if not raced:
            raced.append(True)
            assert competitor.finish_planned_self_review(
                review_id, outcome=terminal, event="fixture.terminal", payload={}
            )
        with original_immediate() as conn:
            yield conn

    monkeypatch.setattr(store, "_immediate", interleave_before_write)
    updated = runner.approval_gate.note_outcome("same-id-race", state="FAILED")
    assert raced == [True]
    assert store.self_reviews(job_id="same-id-race")[0]["outcome"] == terminal
    assert updated == []
    assert not any(e["event"] == "self_review.outcome" for e in store.events(review_id))


@pytest.mark.parametrize("terminal", ["committed", "failed", "unknown"])
def test_replay_cleanup_cas_preserves_concurrent_terminal(pair, monkeypatch, terminal):
    loser, winner, _ = pair
    store = loser.approval_gate.store
    competitor = winner.approval_gate.store
    real_consider, original_immediate = loser.approval_gate.consider, store._immediate
    owned, armed, raced = [], [], []

    @contextmanager
    def interleave_before_write():
        if armed and not raced:
            raced.append(True)
            assert competitor.finish_planned_self_review(
                owned[0], outcome=terminal, event="fixture.terminal", payload={}
            )
        with original_immediate() as conn:
            yield conn

    def interleave_consider(**kwargs):
        assert winner.submit(payload())["state"] == "PENDING"
        callback = kwargs["on_review"]

        def capture(review_id):
            owned.append(review_id)
            callback(review_id)

        kwargs["on_review"] = capture
        result = real_consider(**kwargs)
        armed.append(True)
        return result

    monkeypatch.setattr(store, "_immediate", interleave_before_write)
    monkeypatch.setattr(loser.approval_gate, "consider", interleave_consider)
    assert loser.submit(payload())["state"] == "PENDING"
    assert raced == [True]
    rows = {row["review_id"]: row for row in store.self_reviews(job_id="same-id-race")}
    assert rows[owned[0]]["outcome"] == terminal
    assert not any(e["event"] == "self_review.replayed" for e in store.events(owned[0]))
    assert [row["outcome"] for key, row in rows.items() if key != owned[0]] == ["planned"]
