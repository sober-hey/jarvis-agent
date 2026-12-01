"""Self-initiated K0 tasks: provenance ledger, idempotence, write-back feed.

Positives: an intent born in a thinking round becomes one journalled job whose
``k0_self_inits`` row names the session, the turn, the round, the ordinal and a
hash of the sentence that triggered it; the job runs in shadow and its result is
handed back exactly once; the second read returns nothing.

Negatives: an unknown kind, a missing trace field, a zero round index, an
oversized field and a path escape are refused, and every refusal is journalled;
the same intent re-sent twice is one job; a sink that raises does not advance
the cursor, so no result is lost; the audit table refuses UPDATE and DELETE.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import sqlite3
import tempfile
import threading
import unittest
from typing import Any

from redteam_gate import RedteamGate

from jarvis.k0.tasks import TaskRunner
from jarvis.k0.tasks import self_dispatch as self_dispatch_mod
from jarvis.k0.tasks.errors import TaskRejected
from jarvis.k0.tasks.self_dispatch import SelfDispatch

SUCCEEDED = "SUCCEEDED"
PENDING = "PENDING"
REJECTED = "REJECTED"


def trace(**overrides) -> dict:
    base = {
        "session_id": "sess-self-1",
        "turn_id": "call-7",
        "round_index": 3,
        "intent_seq": 1,
        "utterance": "把今天的清单落到 work 里",
    }
    base.update(overrides)
    return base


def write_params(name: str = "notes/self.txt", content: str = "one\n") -> dict:
    return {"path": name, "mode": "create", "content": content}


class SelfInitTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self._review_release = threading.Event()

        def reviewer(**_kwargs: Any) -> str:
            assert self._review_release.wait(10), "test did not release the reviewer"
            return json.dumps({"verdict": "pass", "severity": "none", "findings": []})

        gate = RedteamGate(
            mode="on",
            policy={
                "redteam": {
                    "model_id": "deepseek-v4-pro",
                    "provider": "dashscope",
                    "effort": "high",
                    "max_rounds": 1,
                    "fallback": [],
                },
                "guardrails": {"redteam_differs_from_executor": True},
            },
            reviewer=reviewer,
            recorder=lambda _report: None,
            source="test",
        )
        self.runner = TaskRunner(self.root, redteam=gate, executor_model="gpt-5.1")
        self.journal = self.runner.journal
        self.dispatch = SelfDispatch(self.runner)
        self.shadow = self.root / "workspace" / "shadow"

    def tearDown(self) -> None:
        self._review_release.set()
        try:
            self.assertTrue(self.runner.wait_redteam(10), "review workers did not drain")
        finally:
            self._tmp.cleanup()

    def run_reviewed(self, *, limit: int = 5) -> list[dict[str, Any]]:
        pending = self.dispatch.run(limit=limit)
        self.assertTrue(pending)
        self.assertEqual({job["state"] for job in pending}, {"REVIEWING"})
        self.assertTrue(all(job["result"] is None for job in pending))
        self.assertTrue(all(job["review_pending"] and not job["approved"] for job in pending))
        self.assertEqual(self.dispatch.pending_results(), [])
        seen: list[dict] = []
        self.assertEqual(self.dispatch.deliver(seen.append), 0)
        self.assertEqual(seen, [])
        self.assertEqual(self.journal.cursor(self_dispatch_mod.RESULT_CURSOR), (0, ""))
        self._review_release.set()
        self.assertTrue(self.runner.wait_redteam(10), "review workers did not drain")
        done: list[dict[str, Any]] = []
        for job in pending:
            final = self.runner.status(job["job_id"])
            assert final is not None, f"job {job['job_id']} missing after review"
            done.append(final)
        self.assertEqual({job["state"] for job in done}, {SUCCEEDED})
        self.assertTrue(all(job["result"]["redteam"]["verdict"] == "pass" for job in done))
        notes = self.dispatch.pending_results()
        self.assertEqual(len(notes), len(done))
        self.assertTrue(all(note["approved"] and note["redteam"]["trusted"] for note in notes))
        return done

    # -- helpers -------------------------------------------------------
    def propose(self, *, kind="workspace.write", params=None, **trace_over):
        return self.dispatch.propose(
            kind=kind,
            params=write_params() if params is None else params,
            trace=trace(**trace_over),
        )

    def origin(self, job_id: str) -> dict:
        row = self.journal.get(job_id)
        self.assertIsNotNone(row, f"job {job_id} missing")
        return json.loads(row["origin_json"])

    def rows(self, **kwargs):
        return self.journal.self_inits(**kwargs)

    def assert_refused(self, code: str, **trace_over):
        with self.assertRaises(TaskRejected) as caught:
            self.dispatch.propose(
                kind="workspace.write", params=write_params(), trace=trace(**trace_over)
            )
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    # -- positive controls ---------------------------------------------
    def test_accepted_intent_is_journalled_with_full_provenance(self) -> None:
        view = self.propose()

        self.assertEqual(view["state"], PENDING)
        self.assertEqual(view["release"], "shadow")
        origin = self.origin(view["job_id"])
        self.assertEqual(origin["actor"], "jarvis.self")
        self.assertEqual(origin["request_key"], "self:call-7:3:1")
        self.assertEqual(origin["session_id"], "sess-self-1")
        self.assertEqual(origin["turn_id"], "call-7")
        self.assertEqual(origin["utterance_excerpt"], "把今天的清单落到 work 里")
        self.assertEqual(
            origin["utterance_sha256"],
            hashlib.sha256("把今天的清单落到 work 里".encode()).hexdigest(),
        )

        rows = self.rows(job_id=view["job_id"])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["decision"], "accepted")
        self.assertEqual(row["actor"], "jarvis.self")
        self.assertEqual(row["session_id"], "sess-self-1")
        self.assertEqual(row["turn_id"], "call-7")
        self.assertEqual(row["round_index"], 3)
        self.assertEqual(row["intent_seq"], 1)
        self.assertEqual(row["kind"], "workspace.write")
        self.assertEqual(row["params"], write_params())
        self.assertEqual(
            row["utterance_sha256"],
            hashlib.sha256("把今天的清单落到 work 里".encode()).hexdigest(),
        )
        self.assertIsNone(row["code"])

    def test_trace_can_be_read_back_by_turn(self) -> None:
        self.propose(intent_seq=1)
        self.propose(intent_seq=2, params=write_params("notes/two.txt", "two\n"))

        rows = self.rows(session_id="sess-self-1")
        self.assertEqual([r["intent_seq"] for r in rows], [1, 2])
        self.assertEqual({r["turn_id"] for r in rows}, {"call-7"})
        self.assertEqual({r["decision"] for r in rows}, {"accepted"})

    def test_run_then_results_are_delivered_exactly_once(self) -> None:
        first = self.propose(intent_seq=1)
        second = self.propose(intent_seq=2, params=write_params("notes/two.txt", "two\n"))

        done = self.run_reviewed()
        self.assertEqual({d["state"] for d in done}, {SUCCEEDED})
        self.assertTrue((self.shadow / "notes" / "self.txt").is_file())
        self.assertTrue((self.shadow / "notes" / "two.txt").is_file())

        notes = self.dispatch.pending_results()
        self.assertEqual({n["job_id"] for n in notes}, {first["job_id"], second["job_id"]})
        self.assertTrue(all(n["type"] == "k0_result" for n in notes))
        self.assertTrue(all(n["self_initiated"] for n in notes))
        self.assertTrue(all(n["trace"]["turn_id"] == "call-7" for n in notes))
        self.assertTrue(all(n["release"] == "shadow" for n in notes))

        seen: list[dict] = []
        self.assertEqual(self.dispatch.deliver(seen.append), 2)
        self.assertEqual(len(seen), 2)
        # Second pass: the cursor moved, so nothing is re-delivered.
        self.assertEqual(self.dispatch.pending_results(), [])
        self.assertEqual(self.dispatch.deliver(seen.append), 0)

    def test_pending_results_is_a_peek_and_mark_consumed_advances_it(self) -> None:
        job = self.propose()
        self.run_reviewed()

        # Reading must not move the cursor: a peek that consumed the batch would
        # silently drop the result on the way to the mind log.
        first_read = self.dispatch.pending_results()
        second_read = self.dispatch.pending_results()
        self.assertEqual([n["job_id"] for n in first_read], [job["job_id"]])
        self.assertEqual([n["job_id"] for n in second_read], [job["job_id"]])
        self.assertEqual(self.journal.cursor(self_dispatch_mod.RESULT_CURSOR), (0, ""))

        # Explicit consumption is what advances it, and only then.
        self.dispatch.mark_consumed(first_read)
        self.assertNotEqual(self.journal.cursor(self_dispatch_mod.RESULT_CURSOR), (0, ""))
        self.assertEqual(self.dispatch.pending_results(), [])
        self.assertEqual(self.dispatch.deliver([].append), 0)

    def test_mark_consumed_never_moves_the_cursor_backwards(self) -> None:
        older = self.propose(intent_seq=1)
        newer = self.propose(intent_seq=2, params=write_params("notes/two.txt", "two\n"))
        self.run_reviewed()
        notes = self.dispatch.pending_results()
        self.assertEqual(len(notes), 2)
        self.assertEqual({note["job_id"] for note in notes}, {older["job_id"], newer["job_id"]})
        # Reviews finish concurrently: cursor order is (finished_ms, job_id),
        # not proposal order. Exercise forward then backward in that order.
        older_note, newer_note = notes

        self.dispatch.mark_consumed([newer_note])
        before = self.journal.cursor(self_dispatch_mod.RESULT_CURSOR)
        # Replaying the older note must not rewind, or the newer one would be
        # delivered twice.
        self.dispatch.mark_consumed([older_note])
        self.assertEqual(self.journal.cursor(self_dispatch_mod.RESULT_CURSOR), before)
        self.assertEqual(self.dispatch.pending_results(), [])

    def test_same_intent_twice_is_one_job(self) -> None:
        first = self.propose()
        again = self.propose()

        self.assertEqual(first["job_id"], again["job_id"])
        self.assertEqual(self.journal.get(first["job_id"])["state"], PENDING)
        self.assertEqual(len(self.rows(job_id=first["job_id"])), 2, "both attempts are audited")
        done = self.run_reviewed()
        self.assertEqual([d["job_id"] for d in done], [first["job_id"]])
        self.assertEqual(len(self.dispatch.pending_results()), 1)
        seen: list[dict] = []
        self.assertEqual(self.dispatch.deliver(seen.append), 1)
        self.assertEqual(self.dispatch.deliver(seen.append), 0)
        self.assertEqual(len(seen), 1)

    def test_kind_specific_intents_do_not_collide(self) -> None:
        a = self.dispatch.propose(
            kind="workspace.write", params=write_params(), trace=trace(intent_seq=1)
        )
        b = self.dispatch.propose(
            kind="web.fetch",
            params={"url": "https://example.com/", "dest": "web/example.html"},
            trace=trace(intent_seq=2),
        )
        self.assertNotEqual(a["job_id"], b["job_id"])

    def test_failed_job_reports_its_code_back(self) -> None:
        self.dispatch.propose(
            kind="web.fetch",
            params={"url": "https://example.com/", "dest": "web/example.html"},
            trace=trace(),
        )
        self.assertEqual([d["state"] for d in self.dispatch.run(limit=5)], ["FAILED"])

        note = self.dispatch.pending_results()[0]
        self.assertEqual(note["state"], "FAILED")
        self.assertEqual(note["error_code"], "network_not_declared")
        self.assertFalse(note["effect_applied"])

    # -- negative controls ---------------------------------------------
    def test_unknown_kind_is_refused_and_still_journalled(self) -> None:
        with self.assertRaises(TaskRejected) as caught:
            self.dispatch.propose(kind="rm.rf", params={}, trace=trace())
        self.assertEqual(caught.exception.code, "unknown_kind")

        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["decision"], "refused")
        self.assertEqual(rows[0]["code"], "unknown_kind")
        self.assertEqual(rows[0]["kind"], "rm.rf")
        self.assertEqual(rows[0]["turn_id"], "call-7")
        self.assertIsNone(self.journal.get(rows[0]["job_id"]), "a refusal must not queue a job")

    def test_runner_refusal_is_also_journalled(self) -> None:
        with self.assertRaises(TaskRejected) as caught:
            self.dispatch.propose(
                kind="workspace.write",
                params={"path": "../escape.txt", "mode": "create", "content": "x"},
                trace=trace(),
            )
        self.assertEqual(caught.exception.code, "path_escape")

        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["decision"], "refused")
        self.assertEqual(rows[0]["code"], "path_escape")
        self.assertEqual(self.journal.get(rows[0]["job_id"])["state"], REJECTED)

    def test_missing_provenance_is_refused_without_a_job(self) -> None:
        cases = (
            {"session_id": ""},
            {"session_id": None},
            {"turn_id": ""},
            {"utterance": ""},
        )
        for case in cases:
            with self.subTest(case=case):
                self.assert_refused("trace_incomplete", **case)
        self.assert_refused("trace_invalid", utterance="   ")
        self.assertEqual(self.rows(), [])
        self.assertFalse(self.shadow.exists(), "a refused intent must write nothing")

    def test_out_of_range_provenance_is_refused(self) -> None:
        for case in (
            {"round_index": 0},
            {"round_index": -1},
            {"intent_seq": 0},
            {"intent_seq": "first"},
            {"round_index": True},
        ):
            with self.subTest(case=case):
                self.assert_refused("trace_invalid", **case)
        self.assertEqual(self.rows(), [])

    def test_oversized_provenance_is_refused(self) -> None:
        self.assert_refused("trace_invalid", utterance="x" * 4001)
        self.assert_refused("trace_invalid", turn_id="t" * 129)
        self.assert_refused("trace_invalid", session_id="s" * 129)
        self.assertEqual(self.rows(), [])
        self.assertFalse(self.shadow.exists())

    def test_different_ordinal_is_a_different_job(self) -> None:
        first = self.propose(intent_seq=1)
        second = self.propose(intent_seq=2)
        self.assertNotEqual(first["job_id"], second["job_id"])

    def test_sink_failure_does_not_advance_the_cursor(self) -> None:
        job = self.propose()
        self.run_reviewed()

        def explode(_note: dict) -> None:
            raise RuntimeError("mind log unavailable")

        with self.assertRaises(RuntimeError):
            self.dispatch.deliver(explode)
        self.assertEqual(self.journal.cursor(self_dispatch_mod.RESULT_CURSOR), (0, ""))

        recovered: list[dict] = []
        self.assertEqual(self.dispatch.deliver(recovered.append), 1)
        self.assertEqual(recovered[0]["job_id"], job["job_id"])
        self.assertEqual(self.dispatch.pending_results(), [])
        self.assertEqual(self.dispatch.deliver(recovered.append), 0)
        self.assertEqual(len(recovered), 1)

    def test_audit_table_is_append_only(self) -> None:
        job = self.propose()
        connection = sqlite3.connect(str(self.journal.path))
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                connection.execute(
                    "UPDATE k0_self_inits SET decision = 'accepted' WHERE job_id = ?",
                    (job["job_id"],),
                )
            connection.rollback()
            with self.assertRaises(sqlite3.DatabaseError):
                connection.execute("DELETE FROM k0_self_inits WHERE job_id = ?", (job["job_id"],))
            connection.rollback()
        finally:
            connection.close()
        self.assertEqual(len(self.rows(job_id=job["job_id"])), 1)


if __name__ == "__main__":
    unittest.main()
