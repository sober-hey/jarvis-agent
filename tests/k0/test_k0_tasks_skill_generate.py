"""``skill.generate`` at the task layer: switch, receipts and the ledger.

The pipeline itself is covered in ``packaging/test_self_skill.py``; these tests
prove the task contract: the switch refuses while off, a draft that installs is
callable afterwards through the real skill loader, a high-risk draft is denied
without an approver, every stage lands in the journal, and the fourth identical
failure is refused with ``skill_frozen``.
"""

from __future__ import annotations

import json
import os
import pathlib
import sqlite3
import tempfile
import unittest
from unittest import mock

from jarvis.k0.tasks import TaskRunner
from jarvis.k0.tasks.errors import TaskRejected

CODE = '''
"""Sum of squares 1..n."""


def run(value):
    number = int(value)
    if number <= 0:
        return 0
    return sum(index * index for index in range(1, number + 1))
'''

TESTS = """
import unittest

import skill


class TestSumOfSquares(unittest.TestCase):
    def test_three(self):
        self.assertEqual(skill.run(3), 14)

    def test_zero(self):
        self.assertEqual(skill.run(0), 0)
"""

BAD_TESTS = """
import unittest

import skill


class TestAlwaysWrong(unittest.TestCase):
    def test_wrong(self):
        self.assertEqual(skill.run(3), 999)
"""


def draft_params(**changes) -> dict:
    values = {
        "name": "k0-sum-squares",
        "version": "1.0.0",
        "description": "sum of squares for a small integer",
        "code": CODE,
        "tests": TESTS,
        "trigger_patterns": ["平方和:*"],
        "capabilities": [],
        "note": "k0 integration fixture",
    }
    values.update(changes)
    return values


class SkillGenerateTest(unittest.TestCase):
    mode = "on"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.skill_root = self.root / "skills"
        env = {
            "JARVIS_SELF_SKILL": self.mode,
            "JARVIS_SELF_SKILL_ROOT": str(self.skill_root),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.runner = TaskRunner(self.root / "k0")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # -- helpers -------------------------------------------------------
    def submit(self, *, params: dict, suffix: str = "a", **extra) -> dict:
        payload = {
            "job_id": f"k0t-skill-{suffix}"[:64],
            "kind": "skill.generate",
            "params": params,
            "origin": {"actor": "test", "turn_id": f"turn-{suffix}"},
        }
        payload.update(extra)
        return self.runner.submit(payload, actor="test")

    def run_job(self, *, params: dict, suffix: str = "a") -> dict:
        view = self.submit(params=params, suffix=suffix)
        self.assertEqual(view["state"], "PENDING", view)
        return self.runner.run(f"k0t-skill-{suffix}"[:64], actor="test")

    def events(self, suffix: str = "a") -> list[tuple[str, dict]]:
        connection = sqlite3.connect(self.root / "k0" / "journal" / "k0_tasks.sqlite3")
        try:
            rows = connection.execute(
                "SELECT event, payload_json FROM k0_job_events WHERE job_id = ? ORDER BY seq",
                (f"k0t-skill-{suffix}"[:64],),
            ).fetchall()
        finally:
            connection.close()
        return [(row[0], json.loads(row[1] or "{}")) for row in rows]

    def job_dir(self, suffix: str = "a") -> pathlib.Path:
        return self.root / "k0" / "workspace" / "shadow" / f"k0t-skill-{suffix}"[:64]

    # -- positive ------------------------------------------------------
    def test_low_risk_draft_installs_and_is_callable(self) -> None:
        view = self.run_job(params=draft_params())
        self.assertEqual(view["state"], "SUCCEEDED", view)
        receipt = view["result"]
        self.assertEqual(receipt["decision"], "installed")
        self.assertEqual(receipt["risk"], "low")
        self.assertEqual(receipt["tests"]["ran"], 2)
        self.assertTrue((self.skill_root / "k0-sum-squares" / "1.0.0" / "skill.py").is_file())

        # The job directory keeps the exact authored bytes plus the receipt.
        self.assertEqual((self.job_dir() / "draft" / "skill.py").read_text(encoding="utf-8"), CODE)
        stored = json.loads((self.job_dir() / "draft" / "receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["hashes"]["skill_py"], receipt["hashes"]["skill_py"])

        names = [event for event, _ in self.events()]
        for expected in (
            "self_skill.draft",
            "self_skill.static",
            "self_skill.tests",
            "self_skill.install",
            "self_skill.finish",
        ):
            self.assertIn(expected, names)
        finish = dict(self.events())["self_skill.finish"]
        self.assertEqual(finish["decision"], "installed")
        self.assertTrue(finish["installed"])

        # Callable afterwards through the real loader: same bytes, same result.
        from self_skill import SelfSkillPipeline

        pipeline = SelfSkillPipeline(self.skill_root, mode="on")
        self.addCleanup(pipeline.close)
        self.assertEqual(pipeline.call("k0-sum-squares", "run", 5), 55)

    def test_high_risk_draft_is_denied_without_approver(self) -> None:
        params = draft_params(
            name="k0-net-skill",
            capabilities=["NETWORK"],
            code="def run():\n    return context.search('x')\n",
        )
        view = self.run_job(params=params)
        self.assertEqual(view["state"], "FAILED", view)
        self.assertEqual(view["error_code"], "approval_denied")
        self.assertEqual(view["result"]["decision"], "denied")
        self.assertFalse((self.skill_root / "k0-net-skill").exists())
        names = [event for event, _ in self.events()]
        self.assertIn("self_skill.approval", names)
        self.assertNotIn("self_skill.tests", names)

    def test_failed_tests_never_install(self) -> None:
        view = self.run_job(params=draft_params(name="k0-bad-tests", tests=BAD_TESTS))
        self.assertEqual(view["state"], "FAILED", view)
        self.assertEqual(view["error_code"], "tests_failed")
        self.assertFalse((self.skill_root / "k0-bad-tests").exists())
        self.assertIn("下一步", view["result"]["next_step"])

    def test_fourth_identical_failure_is_frozen(self) -> None:
        params = draft_params(name="k0-frozen", tests=BAD_TESTS)
        for suffix in ("1", "2", "3"):
            view = self.run_job(params=params, suffix=suffix)
            self.assertEqual(view["state"], "FAILED", view)
            self.assertEqual(view["error_code"], "tests_failed")
        fourth = self.run_job(params=params, suffix="4")
        self.assertEqual(fourth["state"], "FAILED", fourth)
        self.assertEqual(fourth["error_code"], "skill_frozen")
        self.assertIn("冻结", fourth["result"]["summary"])
        # The freeze lives on disk under the skill root, not in the job.
        state = json.loads((self.skill_root / ".self-skill" / "state.json").read_text("utf-8"))
        self.assertTrue(state["skills"]["k0-frozen"]["frozen"])

    def test_shadow_mode_reports_and_installs_nothing(self) -> None:
        with mock.patch.dict(os.environ, {"JARVIS_SELF_SKILL": "shadow"}):
            view = self.run_job(params=draft_params(name="k0-shadow"))
        self.assertEqual(view["state"], "SUCCEEDED", view)
        self.assertEqual(view["result"]["decision"], "shadow")
        self.assertFalse((self.skill_root / "k0-shadow").exists())
        self.assertEqual(view["result"]["tests"]["ran"], 2)


class SkillGenerateSwitchTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        patcher = mock.patch.dict(
            os.environ,
            {
                "JARVIS_SELF_SKILL": "off",
                "JARVIS_SELF_SKILL_ROOT": str(self.root / "skills"),
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.runner = TaskRunner(self.root / "k0")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_off_refuses_at_submit_and_records_rejection(self) -> None:
        with self.assertRaises(TaskRejected) as caught:
            self.runner.submit(
                {
                    "job_id": "k0t-skill-off",
                    "kind": "skill.generate",
                    "params": draft_params(),
                    "origin": {"actor": "test", "turn_id": "turn-off"},
                },
                actor="test",
            )
        self.assertEqual(caught.exception.code, "self_skill_disabled")
        self.assertFalse((self.root / "skills").exists())
        connection = sqlite3.connect(self.root / "k0" / "journal" / "k0_tasks.sqlite3")
        try:
            row = connection.execute(
                "SELECT state, error_code FROM k0_jobs WHERE job_id = 'k0t-skill-off'"
            ).fetchone()
        finally:
            connection.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "REJECTED")
        self.assertEqual(row[1], "self_skill_disabled")

    def test_bad_params_are_refused_before_queuing(self) -> None:
        cases = [
            ({"name": "Bad Name"}, "invalid_name"),
            ({"capabilities": ["TELEPORT"]}, "invalid_capabilities"),
        ]
        for changes, expected in cases:
            with self.subTest(changes=changes):
                params = draft_params(**changes)
                with mock.patch.dict(os.environ, {"JARVIS_SELF_SKILL": "on"}):
                    with self.assertRaises(TaskRejected) as caught:
                        self.runner.submit(
                            {
                                "job_id": f"k0t-skill-{expected}",
                                "kind": "skill.generate",
                                "params": params,
                                "origin": {"actor": "test", "turn_id": "turn"},
                            },
                            actor="test",
                        )
                self.assertEqual(caught.exception.code, expected)
