"""End-to-end drill for self-written skills, against the real OS sandbox.

Run with ``-s`` to read the transcript: each stage prints the receipt it wrote,
so the output is evidence, not a re-narration.

    pytest packaging/test_self_skill_e2e.py -s

Three drills:

1. low-risk draft -> static -> sandbox tests -> install -> call returns 30
2. high-risk draft -> denied by the unwired approver, nothing installed
3. three identical failures -> frozen (fourth refused) -> changed content installs
"""

from __future__ import annotations

import errno
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from self_skill import (
    BREAKER_THRESHOLD,
    RUNTIME_FAILURE_THRESHOLD,
    SelfSkillPipeline,
    SkillDraft,
)

CODE = '''
"""Sum of squares 1..n: pure computation, no imports, no IO."""


def run(value):
    number = int(value)
    if number <= 0:
        return 0
    return sum(index * index for index in range(1, number + 1))
'''

TESTS = '''
import unittest

import skill


class TestSumOfSquares(unittest.TestCase):
    def test_four(self):
        self.assertEqual(skill.run(4), 30)

    def test_negative(self):
        self.assertEqual(skill.run(-2), 0)
'''

BAD_TESTS = '''
import unittest

import skill


class TestWrong(unittest.TestCase):
    def test_wrong(self):
        self.assertEqual(skill.run(4), 31)
'''


def show(title: str, receipt: dict) -> None:
    print(f"\n=== {title} ===")
    for event in receipt["events"]:
        detail = {key: value for key, value in event.items() if key not in {"stage", "at_ms"}}
        print(f"  stage={event['stage']:<9} ok={str(event['ok']):<5} {json.dumps(detail, ensure_ascii=False)}")
    summary = {
        key: receipt[key]
        for key in (
            "ok",
            "decision",
            "risk",
            "error_code",
            "summary",
            "next_step",
            "install",
            "breaker",
        )
    }
    summary["tests"] = {
        key: receipt["tests"].get(key) for key in ("ran", "failures", "errors", "skipped")
    }
    print("  receipt " + json.dumps(summary, ensure_ascii=False))


class EndToEndDrill(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "skills"
        self.pipeline = SelfSkillPipeline(self.root, mode="on")
        self.addCleanup(self.pipeline.close)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_1_low_risk_installs_and_runs(self) -> None:
        draft = SkillDraft(
            name="e2e-sum-squares",
            version="1.0.0",
            description="sum of squares 1..n",
            code=CODE,
            tests=TESTS,
            trigger_patterns=["平方和:*"],
        )
        receipt = self.pipeline.run(draft)
        show("drill 1: low-risk draft", receipt)
        self.assertTrue(receipt["ok"], receipt)
        self.assertTrue(self.pipeline.loader._sandbox_available)
        self.assertEqual(receipt["tests"]["ran"], 2)
        self.assertEqual(receipt["install"]["action"], "install")
        self.assertEqual(self.pipeline.call("e2e-sum-squares", "run", 4), 30)
        print("  call run(4) -> 30  (installed bytes executed in the sandbox)")
        print("  registry version ->", self.pipeline.registry.get("e2e-sum-squares").version)

    def test_2_high_risk_is_denied(self) -> None:
        draft = SkillDraft(
            name="e2e-net-skill",
            version="1.0.0",
            description="would need the network",
            capabilities=("NETWORK",),
            code="def run():\n    return context.search('anything')\n",
            tests=TESTS,
        )
        receipt = self.pipeline.run(draft)
        show("drill 2: high-risk draft", receipt)
        self.assertEqual(receipt["decision"], "denied")
        self.assertFalse((self.root / "e2e-net-skill").exists())
        print("  files on disk for e2e-net-skill:", list(self.root.glob("e2e-net-skill*")))

    def test_3_three_failures_freeze(self) -> None:
        failing = SkillDraft(
            name="e2e-frozen",
            version="1.0.0",
            description="deliberately wrong tests",
            code=CODE,
            tests=BAD_TESTS,
        )
        last = None
        for attempt in range(1, BREAKER_THRESHOLD + 1):
            last = self.pipeline.run(failing)
            show(f"drill 3.{attempt}: failing attempt {attempt}", last)
        self.assertTrue(last["breaker"]["frozen"])

        fourth = self.pipeline.run(failing)
        show("drill 3.4: identical retry", fourth)
        self.assertEqual(fourth["error_code"], "skill_frozen")
        self.assertEqual(fourth["stage"], "breaker")

        fixed = SkillDraft(
            name="e2e-frozen",
            version="1.0.0",
            description="fixed tests",
            code=CODE,
            tests=TESTS,
        )
        reopened = self.pipeline.run(fixed)
        show("drill 3.5: changed content hash reopens", reopened)
        self.assertTrue(reopened["ok"], reopened)
        self.assertEqual(self.pipeline.call("e2e-frozen", "run", 4), 30)

    def test_4_rolled_back_version_is_still_capped(self) -> None:
        """rss9: the per-file cap survives a real install, upgrade and rollback."""
        code = """
import os


def run(mib):
    path = os.path.join(os.environ['JARVIS_SKILL_TMPDIR'], 'big.bin')
    handle = open(path, 'wb')
    try:
        for _ in range(mib):
            handle.write(b'x' * (1024 * 1024))
            handle.flush()
    except OSError as exc:
        return ['failed', exc.errno]
    finally:
        try:
            handle.close()
        except OSError:
            pass
    return ['written', os.path.getsize(path)]
"""
        tests = """
import unittest

import skill


class TestSmallWrite(unittest.TestCase):
    def test_one(self):
        self.assertEqual(skill.run(1), ['written', 1024 * 1024])
"""
        name = "e2e-rollback-cap"
        # 只绕过静态检查：它不许低风险草稿写文件，而这里要测的正是写文件时的上限。
        with patch.object(self.pipeline, "static_check", return_value=[]):
            for version, marker in (("1.0.0", ""), ("1.1.0", "\n# newer\n")):
                receipt = self.pipeline.run(
                    SkillDraft(
                        name=name,
                        version=version,
                        description="write to tmp",
                        code=code + marker,
                        tests=tests,
                        trigger_patterns=["写临时文件:*"],
                    )
                )
                self.assertTrue(receipt["ok"], receipt)
        outcome = {}
        for _ in range(RUNTIME_FAILURE_THRESHOLD):
            outcome = self.pipeline.record_runtime(name, ok=False, error="drill")
        self.assertEqual(outcome.get("action"), "rolled_back", outcome)
        self.assertEqual(self.pipeline.registry.get(name).version, "1.0.0")
        self.assertEqual(self.pipeline.loader.execute(name, "run", 17), ["failed", errno.EFBIG])


if __name__ == "__main__":
    unittest.main()
