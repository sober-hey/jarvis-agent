"""``workspace.write`` positive and negative controls.

Positive: create → overwrite → append → patch all land in the shared ``shadow/``
tree, and every overwrite leaves a recoverable snapshot of the previous version.

Negative: path escapes, symlinks, hard links, FIFOs, oversize payloads,
mismatched patch context and double-create are all refused, and the refusal is
recorded in the ledger.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sqlite3
import tempfile
import threading
import unittest
import unittest.mock

from redteam_gate import RedteamGate

from jarvis.k0.tasks import TaskRunner
from jarvis.k0.tasks.errors import TaskRejected


def job_id(suffix: str) -> str:
    return f"k0t-write-{suffix}"[:64]


class WorkspaceWriteTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        receipt_env = unittest.mock.patch.dict(
            os.environ, {"JARVIS_REDTEAM_RECEIPT_KEY": str(self.root / "receipt.key")}
        )
        receipt_env.start()
        self.addCleanup(receipt_env.stop)
        self.review_release = threading.Event()
        self.review_calls = []

        def reviewer(**kwargs) -> str:
            self.review_calls.append(kwargs)
            if not self.review_release.wait(10):
                raise AssertionError("test did not release the fake reviewer")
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
        self.outputs = self.root / "workspace" / "shadow"

    def tearDown(self) -> None:
        self.review_release.set()
        try:
            self.assertTrue(self.runner.wait_redteam(10), "review worker did not drain")
        finally:
            self._tmp.cleanup()

    # -- helpers -------------------------------------------------------
    def submit(self, *, params: dict, suffix: str = "a", **extra) -> dict:
        payload = {
            "job_id": job_id(suffix),
            "kind": "workspace.write",
            "params": params,
            "origin": {"actor": "test", "turn_id": f"turn-{suffix}"},
        }
        payload.update(extra)
        return self.runner.submit(payload, actor="test")

    def run_write(self, *, params: dict, suffix: str = "a", **extra) -> dict:
        view = self.submit(params=params, suffix=suffix, **extra)
        self.assertEqual(view["state"], "PENDING", view)
        self.review_release.clear()
        calls_before = len(self.review_calls)
        try:
            pending = self.runner.run(job_id(suffix), actor="test")
            if pending["state"] == "REVIEWING":
                self.assertIsNone(pending["result"], "unreviewed output was delivered")
                self.assertTrue(pending["review_pending"])
                self.assertFalse(pending["approved"])
                self.assertIsNone(pending["finished_ms"])
                self.assertEqual(self.runner.status(job_id(suffix))["state"], "REVIEWING")
                replay = self.runner.run(job_id(suffix), actor="test")
                self.assertEqual(replay, pending, "pending replay changed execution or delivery")
            else:
                self.assertIn(pending["state"], {"FAILED", "CANCELED"}, pending)
        finally:
            self.review_release.set()
        self.assertTrue(self.runner.wait_redteam(10), "fake review did not finish")
        final = self.runner.status(job_id(suffix))
        if pending["state"] == "REVIEWING":
            self.assertEqual(final["state"], "SUCCEEDED", final)
            self.assertTrue(final["result"]["redteam"]["receipt_verified"])
            self.assertEqual(len(self.review_calls), calls_before + 1)
            self.runner.run(job_id(suffix), actor="test")
            self.assertTrue(self.runner.wait_redteam(10))
            self.assertEqual(
                self.runner.status(job_id(suffix)),
                final,
                "terminal replay duplicated execution, review or finalization",
            )
            self.assertEqual(len(self.review_calls), calls_before + 1)
            self.assertEqual(final["attempts"], 1)
        return final

    # -- positive controls ---------------------------------------------
    def test_create_overwrite_append_patch_with_snapshots(self) -> None:
        first = self.run_write(
            params={"path": "notes/hello.txt", "mode": "create", "content": "one\n"},
            suffix="a",
        )
        self.assertEqual(first["state"], "SUCCEEDED", first)
        target = self.outputs / "notes" / "hello.txt"
        self.assertEqual(target.read_text(encoding="utf-8"), "one\n")

        second = self.run_write(
            params={"path": "notes/hello.txt", "mode": "overwrite", "content": "two\n"},
            suffix="b",
        )
        self.assertEqual(second["state"], "SUCCEEDED", second)
        self.assertEqual(target.read_text(encoding="utf-8"), "two\n")

        third = self.run_write(
            params={"path": "notes/hello.txt", "mode": "append", "content": "three\n"},
            suffix="c",
        )
        self.assertEqual(third["state"], "SUCCEEDED", third)
        self.assertEqual(target.read_text(encoding="utf-8"), "two\nthree\n")

        diff = "--- a/hello.txt\n+++ b/hello.txt\n@@ -1,2 +1,2 @@\n two\n-three\n+four\n"
        fourth = self.run_write(
            params={"path": "notes/hello.txt", "mode": "patch", "patch": diff},
            suffix="d",
        )
        self.assertEqual(fourth["state"], "SUCCEEDED", fourth)
        self.assertEqual(target.read_text(encoding="utf-8"), "two\nfour\n")

        # Every overwriting write copies the previous version aside first.
        snapshots = sorted((self.outputs / "snapshots").iterdir())
        self.assertEqual(len(snapshots), 3, [p.name for p in snapshots])
        self.assertTrue(all(p.is_file() for p in snapshots))
        newest = max(snapshots, key=lambda p: p.stat().st_mtime_ns)
        self.assertEqual(newest.read_text(encoding="utf-8"), "two\nthree\n")

        expected = hashlib.sha256(b"two\nfour\n").hexdigest()
        self.assertEqual(fourth["result"]["sha256_after"], expected)
        self.assertEqual(fourth["result"]["path"], "shadow/notes/hello.txt")

    # -- negative controls ---------------------------------------------
    def test_escape_is_refused_and_journalled(self) -> None:
        bad_paths = ("../escape.txt", "/etc/passwd", "a/../../b.txt", "notes/../../../x")
        for index, bad in enumerate(bad_paths):
            with self.subTest(path=bad):
                with self.assertRaises(TaskRejected) as caught:
                    self.submit(
                        params={"path": bad, "mode": "create", "content": "x"},
                        suffix=f"esc{index}",
                    )
                self.assertIn(caught.exception.code, {"invalid_path", "path_escape"})

        row = (
            sqlite3.connect(self.root / "journal" / "k0_tasks.sqlite3")
            .execute("SELECT state, error_code FROM k0_jobs WHERE state = 'REJECTED'")
            .fetchall()
        )
        self.assertEqual(len(row), 4, row)
        self.assertEqual({code for _state, code in row}, {"path_escape"})

    def test_symlink_is_refused(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("secret", encoding="utf-8")
        self.outputs.mkdir(parents=True, exist_ok=True)
        os.symlink(outside / "secret.txt", self.outputs / "link.txt")

        view = self.run_write(params={"path": "link.txt", "mode": "overwrite", "content": "x"})
        self.assertEqual(view["state"], "FAILED", view)
        self.assertEqual(view["error_code"], "symlink_refused")
        self.assertEqual((outside / "secret.txt").read_text(encoding="utf-8"), "secret")

    def test_hardlink_is_refused(self) -> None:
        self.outputs.mkdir(parents=True, exist_ok=True)
        original = self.outputs / "original.txt"
        original.write_text("keep", encoding="utf-8")
        os.link(original, self.outputs / "linked.txt")

        view = self.run_write(params={"path": "linked.txt", "mode": "overwrite", "content": "x"})
        self.assertEqual(view["state"], "FAILED", view)
        self.assertEqual(view["error_code"], "hardlink_refused")
        self.assertEqual(original.read_text(encoding="utf-8"), "keep")

    def test_fifo_is_refused(self) -> None:
        self.outputs.mkdir(parents=True, exist_ok=True)
        os.mkfifo(self.outputs / "pipe")

        view = self.run_write(params={"path": "pipe", "mode": "overwrite", "content": "x"})
        self.assertEqual(view["state"], "FAILED", view)
        self.assertEqual(view["error_code"], "not_regular_file")

    def test_oversize_payload_is_refused_before_writing(self) -> None:
        payload = "A" * 4096
        with self.assertRaises(TaskRejected) as caught:
            self.submit(
                params={"path": "big.txt", "mode": "create", "content": payload},
                max_output_bytes=1024,
            )
        self.assertEqual(caught.exception.code, "max_output_bytes")
        self.assertFalse((self.outputs / "big.txt").exists())

    def test_patch_context_mismatch_is_refused(self) -> None:
        self.run_write(params={"path": "f.txt", "mode": "create", "content": "alpha\n"}, suffix="a")
        diff = "--- a/f.txt\n+++ b/f.txt\n@@ -1,1 +1,1 @@\n-beta\n+gamma\n"
        view = self.run_write(params={"path": "f.txt", "mode": "patch", "patch": diff}, suffix="b")
        self.assertEqual(view["state"], "FAILED", view)
        self.assertEqual(view["error_code"], "patch_context_mismatch")
        self.assertEqual((self.outputs / "f.txt").read_text(encoding="utf-8"), "alpha\n")

    def test_create_on_existing_file_is_refused(self) -> None:
        self.run_write(params={"path": "f.txt", "mode": "create", "content": "a\n"}, suffix="a")
        view = self.run_write(
            params={"path": "f.txt", "mode": "create", "content": "b\n"}, suffix="b"
        )
        self.assertEqual(view["state"], "FAILED", view)
        self.assertEqual(view["error_code"], "target_exists")
        self.assertEqual((self.outputs / "f.txt").read_text(encoding="utf-8"), "a\n")

    def test_append_requires_existing_file(self) -> None:
        view = self.run_write(
            params={"path": "nope.txt", "mode": "append", "content": "x"}, suffix="a"
        )
        self.assertEqual(view["state"], "FAILED", view)
        self.assertEqual(view["error_code"], "target_missing")

    def test_outputs_stay_under_shadow(self) -> None:
        view = self.run_write(
            params={"path": "deep/er/file.txt", "mode": "create", "content": "x"}, suffix="a"
        )
        self.assertEqual(view["state"], "SUCCEEDED", view)
        self.assertTrue((self.outputs / "deep" / "er" / "file.txt").is_file())
        workspace = self.root / "workspace"
        self.assertEqual(
            sorted(p.name for p in workspace.iterdir() if p.name != "shadow"),
            [],
            "shadow-stage jobs must not write outside shadow/",
        )
        self.assertNotIn("..", json.dumps(view["result"], sort_keys=True))


if __name__ == "__main__":
    unittest.main()
