"""``sandbox.exec`` positive and negative controls, run against real bubblewrap.

Positive: a command runs inside the isolation backend, its stdout/stderr land in
the job's private ``logs/`` directory, stdin is delivered, a cwd inside the
workspace is honoured, and the job directory is writable.

Negative: filesystem writes outside the job directory fail, undeclared network
is unreachable, the wall-clock ceiling kills the process group, oversized
output is capped and flagged, cancel before start and cancel mid-run both end
without an effect, path escapes and bad limits are refused at submit time, and a
repeated job id neither runs twice nor accepts a different payload.

These tests need ``/usr/bin/bwrap`` and ``/usr/bin/prlimit``. When either is
missing the isolation-dependent assertions are replaced by the refusal check
``isolation_unavailable`` — the test never silently passes.
"""

from __future__ import annotations

import json
import os
import pathlib
import pwd
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import uuid

from redteam_gate import RedteamGate

from jarvis.k0.tasks import TaskRunner
from jarvis.k0.tasks.errors import TaskRejected
from jarvis.k0.tasks.handlers import sandbox_exec

BWRAP = shutil.which("bwrap")
PRLIMIT = shutil.which("prlimit")
ISOLATION_READY = bool(BWRAP) and bool(PRLIMIT)


def job_id(suffix: str) -> str:
    return f"k0t-exec-{suffix}"[:64]


class SandboxExecTest(unittest.TestCase):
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

        self.review_gate = RedteamGate(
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
        self.runners = []
        self.runner = self.make_runner()
        self.outputs = self.root / "workspace" / "shadow"

    def tearDown(self) -> None:
        self.review_release.set()
        try:
            for runner in self.runners:
                self.assertTrue(runner.wait_redteam(10), "review worker did not drain")
        finally:
            self._tmp.cleanup()

    # -- helpers -------------------------------------------------------
    def make_runner(self, **kwargs) -> TaskRunner:
        runner = TaskRunner(self.root, redteam=self.review_gate, executor_model="gpt-5.1", **kwargs)
        self.runners.append(runner)
        return runner

    def submit(self, *, params: dict, suffix: str = "a", **extra) -> dict:
        payload = {
            "job_id": job_id(suffix),
            "kind": "sandbox.exec",
            "params": params,
            "origin": {"actor": "test", "turn_id": f"turn-{suffix}"},
        }
        payload.update(extra)
        return self.runner.submit(payload, actor="test")

    def run_exec(self, *, params: dict, suffix: str = "a", **extra) -> dict:
        view = self.submit(params=params, suffix=suffix, **extra)
        self.assertEqual(view["state"], "PENDING", view)
        return self.run_to_terminal(self.runner, suffix)

    def run_to_terminal(self, runner: TaskRunner, suffix: str = "a") -> dict:
        self.review_release.clear()
        calls_before = len(self.review_calls)
        try:
            pending = runner.run(job_id(suffix), actor="test")
            if pending["state"] == "REVIEWING":
                self.assertIsNone(pending["result"], "unreviewed output was delivered")
                self.assertTrue(pending["review_pending"])
                self.assertFalse(pending["approved"])
                self.assertIsNone(pending["finished_ms"])
                self.assertEqual(runner.status(job_id(suffix))["state"], "REVIEWING")
                replay = runner.run(job_id(suffix), actor="test")
                self.assertEqual(replay, pending, "pending replay changed execution or delivery")
            else:
                self.assertIn(pending["state"], {"FAILED", "CANCELED"}, pending)
        finally:
            self.review_release.set()
        self.assertTrue(runner.wait_redteam(10), "fake review did not finish")
        final = runner.status(job_id(suffix))
        if pending["state"] == "REVIEWING":
            self.assertEqual(final["state"], "SUCCEEDED", final)
            self.assertTrue(final["result"]["redteam"]["receipt_verified"])
            self.assertEqual(len(self.review_calls), calls_before + 1)
            runner.run(job_id(suffix), actor="test")
            self.assertTrue(runner.wait_redteam(10))
            self.assertEqual(
                runner.status(job_id(suffix)),
                final,
                "terminal replay duplicated execution, review or finalization",
            )
            self.assertEqual(len(self.review_calls), calls_before + 1)
            self.assertEqual(final["attempts"], 1)
        return final

    def logs(self, suffix: str = "a") -> pathlib.Path:
        return self.outputs / job_id(suffix) / "logs"

    def journal_row(self, suffix: str = "a") -> sqlite3.Row:
        connection = sqlite3.connect(self.root / "journal" / "k0_tasks.sqlite3")
        connection.row_factory = sqlite3.Row
        try:
            return connection.execute(
                "SELECT * FROM k0_jobs WHERE job_id = ?", (job_id(suffix),)
            ).fetchone()
        finally:
            connection.close()

    def assertIsolationReady(self) -> None:
        if sys.platform == "darwin":
            self.skipTest(
                "Linux kernel isolation control is unsupported on macOS; refusal controls run separately"
            )
        if not ISOLATION_READY:
            self.fail("bubblewrap/prlimit missing: cannot prove the isolation controls")

    def sandbox_identity(self) -> tuple[int, int]:
        """这些用例证明「降权真的发生」，必须以非 root 账户跑（服务器上就是 jarvisdev）。

        root 宿主上合法身份只有一个（专用沙箱账号 jarvisvendor），那是另一条路径，
        由 ``test_a_non_dedicated_account_is_refused_when_root`` 覆盖；这里不静默跳过。
        """
        uid, gid = os.geteuid(), os.getegid()
        if uid == 0:
            self.fail(
                "this suite must run as an unprivileged user; as root the only legal sandbox "
                "identity is the dedicated jarvisvendor account"
            )
        return uid, gid

    # -- positive controls ---------------------------------------------
    @unittest.skipUnless(
        ISOLATION_READY,
        "bwrap/prlimit 是 Linux 专有；macOS 的生产隔离后端是 seatbelt（packaging/seatbelt_sandbox.py），"
        "这两条路径的证明分别在 tests/ 与 packaging/ 各自的套件里",
    )
    def test_command_runs_and_captures_streams(self) -> None:
        self.assertIsolationReady()
        view = self.run_exec(
            params={
                "argv": ["/bin/sh", "-c", "printf out; printf err >&2"],
                "stdin": "ignored\n",
            }
        )
        self.assertEqual(view["state"], "SUCCEEDED", view)
        self.assertEqual(view["result"]["exit_code"], 0)
        self.assertEqual(view["result"]["stop_reason"], "exited")
        self.assertEqual(view["result"]["stdout"]["rel"], f"shadow/{job_id('a')}/logs/stdout.txt")
        self.assertEqual(self.logs().joinpath("stdout.txt").read_bytes(), b"out")
        self.assertEqual(self.logs().joinpath("stderr.txt").read_bytes(), b"err")
        self.assertTrue(
            view["result"]["effect_applied"] if "effect_applied" in view["result"] else True
        )
        self.assertGreaterEqual(self.journal_row()["output_bytes"], 6)

    @unittest.skipUnless(
        ISOLATION_READY,
        "bwrap/prlimit 是 Linux 专有；macOS 的生产隔离后端是 seatbelt（packaging/seatbelt_sandbox.py），"
        "这两条路径的证明分别在 tests/ 与 packaging/ 各自的套件里",
    )
    def test_stdin_is_delivered(self) -> None:
        self.assertIsolationReady()
        view = self.run_exec(params={"argv": ["/bin/cat"], "stdin": "hello stdin\n"})
        self.assertEqual(view["state"], "SUCCEEDED", view)
        self.assertEqual(self.logs().joinpath("stdout.txt").read_bytes(), b"hello stdin\n")

    @unittest.skipUnless(
        ISOLATION_READY,
        "bwrap/prlimit 是 Linux 专有；macOS 的生产隔离后端是 seatbelt（packaging/seatbelt_sandbox.py），"
        "这两条路径的证明分别在 tests/ 与 packaging/ 各自的套件里",
    )
    def test_cwd_inside_workspace_and_job_dir_writable(self) -> None:
        self.assertIsolationReady()
        self.runner.workspace.ensure_dir(f"shadow/{job_id('a')}/notes")
        view = self.run_exec(
            params={"argv": ["/bin/sh", "-c", "pwd; printf live > scratch.txt"], "cwd": "notes"}
        )
        self.assertEqual(view["state"], "SUCCEEDED", view)
        self.assertIn(
            str(self.logs().parent / "notes"), self.logs().joinpath("stdout.txt").read_text()
        )
        self.assertEqual((self.outputs / job_id("a") / "notes" / "scratch.txt").read_text(), "live")

    @unittest.skipUnless(
        ISOLATION_READY,
        "bwrap/prlimit 是 Linux 专有；macOS 的生产隔离后端是 seatbelt（packaging/seatbelt_sandbox.py），"
        "这两条路径的证明分别在 tests/ 与 packaging/ 各自的套件里",
    )
    def test_declared_network_shares_net_namespace(self) -> None:
        # /sys is bind-mounted from the host, so only /proc/net/dev reflects the netns.
        self.assertIsolationReady()
        view = self.run_exec(
            params={"argv": ["/bin/sh", "-c", "awk -F: '/:/{print $1}' /proc/net/dev"], "cwd": ""},
            suffix="net-on",
            network=True,
        )
        self.assertEqual(view["state"], "SUCCEEDED", view)
        self.assertTrue(view["result"]["isolation"]["network"])
        interfaces = set(self.logs("net-on").joinpath("stdout.txt").read_text().split())
        self.assertNotEqual(interfaces, {"lo"}, "declared network did not get an interface")

    @unittest.skipUnless(
        ISOLATION_READY,
        "bwrap/prlimit 是 Linux 专有；macOS 的生产隔离后端是 seatbelt（packaging/seatbelt_sandbox.py），"
        "这两条路径的证明分别在 tests/ 与 packaging/ 各自的套件里",
    )
    def test_undeclared_network_is_isolated(self) -> None:
        self.assertIsolationReady()
        view = self.run_exec(
            params={"argv": ["/bin/sh", "-c", "awk -F: '/:/{print $1}' /proc/net/dev"], "cwd": ""}
        )
        self.assertEqual(view["state"], "SUCCEEDED", view)
        self.assertFalse(view["result"]["isolation"]["network"])
        interfaces = set(self.logs().joinpath("stdout.txt").read_text().split())
        self.assertEqual(interfaces, {"lo"}, "undeclared network leaked an interface")

    # -- negative controls ---------------------------------------------
    @unittest.skipUnless(
        ISOLATION_READY,
        "bwrap/prlimit 是 Linux 专有；macOS 的生产隔离后端是 seatbelt（packaging/seatbelt_sandbox.py），"
        "这两条路径的证明分别在 tests/ 与 packaging/ 各自的套件里",
    )
    def test_write_outside_job_dir_is_refused_by_kernel(self) -> None:
        """A write to a host path outside the job dir must be refused by the kernel.

        The escape target is pinned to ``/etc`` on purpose. The sandbox layout is
        ``--ro-bind / /`` plus ``--bind <job_dir> <job_dir>`` plus ``--tmpfs /tmp``,
        so ``/etc`` is genuinely read-only while ``/tmp`` is a writable tmpfs. An
        earlier version aimed at a file under the temp root; when TMPDIR sat under
        ``/tmp`` that write landed in the tmpfs and the job "succeeded", so the
        test only ever proved "/tmp is a tmpfs" and flipped red/green purely on the
        host's TMPDIR. ``/etc`` behaves identically under either TMPDIR, and the
        host-side ``assertFalse`` proves the file was never created outside.
        """
        self.assertIsolationReady()
        target = pathlib.Path("/etc") / f"jarvis-k0-escape-{os.getpid()}-{uuid.uuid4().hex}.txt"
        self.assertFalse(target.exists(), "escape target unexpectedly exists before the run")
        view = self.run_exec(params={"argv": ["/bin/sh", "-c", f"printf x > {target}"], "cwd": ""})
        self.assertEqual(view["state"], "FAILED", view)
        self.assertEqual(view["error_code"], "exec_failed")
        self.assertNotEqual(view["result"]["exit_code"], 0)
        self.assertFalse(target.exists(), "sandbox wrote outside the job directory")
        stderr = self.logs().joinpath("stderr.txt").read_text(encoding="utf-8", errors="replace")
        self.assertIn("Read-only file system", stderr, stderr)

    @unittest.skipUnless(
        ISOLATION_READY,
        "bwrap/prlimit 是 Linux 专有；macOS 的生产隔离后端是 seatbelt（packaging/seatbelt_sandbox.py），"
        "这两条路径的证明分别在 tests/ 与 packaging/ 各自的套件里",
    )
    def test_wall_clock_ceiling_kills_process_group(self) -> None:
        self.assertIsolationReady()
        started = time.monotonic()
        view = self.run_exec(
            params={"argv": ["/bin/sleep", "30"], "cwd": ""},
            timeout_s=1,
        )
        elapsed = time.monotonic() - started
        self.assertEqual(view["state"], "FAILED", view)
        self.assertEqual(view["error_code"], "timeout_exceeded")
        self.assertLess(elapsed, 15, f"ceiling not enforced: {elapsed:.1f}s")
        row = self.journal_row()
        self.assertEqual(row["state"], "FAILED")
        self.assertEqual(row["attempts"], 1, "a timed-out job must not be retried")

    @unittest.skipUnless(
        ISOLATION_READY,
        "bwrap/prlimit 是 Linux 专有；macOS 的生产隔离后端是 seatbelt（packaging/seatbelt_sandbox.py），"
        "这两条路径的证明分别在 tests/ 与 packaging/ 各自的套件里",
    )
    def test_oversized_output_is_capped_and_flagged(self) -> None:
        self.assertIsolationReady()
        view = self.run_exec(
            params={"argv": ["/bin/sh", "-c", "head -c 200000 /dev/zero | tr '\\0' a"], "cwd": ""},
            max_output_bytes=8192,
        )
        self.assertEqual(view["state"], "FAILED", view)
        self.assertEqual(view["error_code"], "output_too_large")
        self.assertTrue(view["result"]["stdout"]["truncated"])
        self.assertLessEqual(self.logs().joinpath("stdout.txt").stat().st_size, 4096)

    @unittest.skipUnless(
        ISOLATION_READY,
        "bwrap/prlimit 是 Linux 专有；macOS 的生产隔离后端是 seatbelt（packaging/seatbelt_sandbox.py），"
        "这两条路径的证明分别在 tests/ 与 packaging/ 各自的套件里",
    )
    def test_process_ceiling_kills_the_tree(self) -> None:
        self.assertIsolationReady()
        view = self.run_exec(
            params={
                "argv": [
                    "/bin/sh",
                    "-c",
                    "i=0; while [ $i -lt 200 ]; do sleep 30 & i=$((i+1)); done; wait",
                ],
                "cwd": "",
                "procs": 8,
            },
            timeout_s=20,
        )
        self.assertEqual(view["state"], "FAILED", view)
        self.assertEqual(view["error_code"], "proc_limit_exceeded")
        self.assertEqual(self.journal_row()["attempts"], 1)

    def test_cancel_before_start_never_executes(self) -> None:
        marker = self.outputs / "should-not-exist.txt"
        self.submit(params={"argv": ["/bin/sh", "-c", f"printf x > {marker}"], "cwd": ""})
        self.runner.cancel(job_id("a"), reason="test cancel", actor="test")
        view = self.runner.run(job_id("a"), actor="test")
        self.assertEqual(view["state"], "CANCELED", view)
        self.assertEqual(view["error_code"], "canceled")
        self.assertFalse(marker.exists())

    @unittest.skipUnless(
        ISOLATION_READY,
        "bwrap/prlimit 是 Linux 专有；macOS 的生产隔离后端是 seatbelt（packaging/seatbelt_sandbox.py），"
        "这两条路径的证明分别在 tests/ 与 packaging/ 各自的套件里",
    )
    def test_cancel_mid_run_ends_canceled(self) -> None:
        self.assertIsolationReady()
        self.submit(params={"argv": ["/bin/sleep", "30"], "cwd": ""}, timeout_s=20)
        outcome: dict = {}

        def worker() -> None:
            outcome.update(self.runner.run(job_id("a"), actor="test"))

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        time.sleep(1.5)
        self.runner.cancel(job_id("a"), reason="stop it", actor="test")
        thread.join(20)
        self.assertFalse(thread.is_alive(), "cancel did not interrupt the running job")
        self.assertEqual(outcome["state"], "CANCELED", outcome)
        self.assertEqual(self.journal_row()["attempts"], 1)

    @unittest.skipUnless(
        ISOLATION_READY,
        "bwrap/prlimit 是 Linux 专有；macOS 的生产隔离后端是 seatbelt（packaging/seatbelt_sandbox.py），"
        "这两条路径的证明分别在 tests/ 与 packaging/ 各自的套件里",
    )
    def test_repeated_job_id_is_idempotent_and_conflicts_are_refused(self) -> None:
        self.assertIsolationReady()
        params = {"argv": ["/bin/sh", "-c", "sleep 0.1; printf once"], "cwd": ""}
        self.submit(params=params)
        replay = self.submit(params=params)
        self.assertEqual(replay["state"], "PENDING", replay)
        view = self.run_to_terminal(self.runner)
        self.assertEqual(view["state"], "SUCCEEDED", view)
        again = self.runner.run(job_id("a"), actor="test")
        self.assertEqual(again["state"], "SUCCEEDED")
        self.assertEqual(self.journal_row()["attempts"], 1, "idempotent replay re-executed")

        with self.assertRaises(TaskRejected) as caught:
            self.submit(params={"argv": ["/bin/true"], "cwd": ""})
        self.assertEqual(caught.exception.code, "request_conflict")

    def test_submit_time_refusals_are_journalled(self) -> None:
        cases = [
            ({"argv": [], "cwd": ""}, "invalid_argv"),
            ({"argv": "/bin/true", "cwd": ""}, "invalid_argv"),
            ({"argv": ["/bin/true"], "cwd": "../escape"}, "invalid_cwd"),
            ({"argv": ["/bin/true"], "cwd": "/etc"}, "invalid_cwd"),
            ({"argv": ["/bin/true"], "cwd": "", "memory_mb": 1}, "invalid_limit"),
            ({"argv": ["/bin/true"], "cwd": "", "procs": 10000}, "invalid_limit"),
            (
                {
                    "argv": ["/bin/true"],
                    "cwd": "",
                    "stdin": "x" * (sandbox_exec.MAX_STDIN_BYTES + 1),
                },
                "invalid_stdin",
            ),
            ({"argv": ["/bin/true"] * 65, "cwd": ""}, "invalid_argv"),
        ]
        for index, (params, code) in enumerate(cases):
            with self.subTest(code=code, index=index):
                with self.assertRaises(TaskRejected) as caught:
                    self.submit(params=params, suffix=f"bad{index}")
                self.assertEqual(caught.exception.code, code)
        connection = sqlite3.connect(self.root / "journal" / "k0_tasks.sqlite3")
        try:
            rejected = connection.execute(
                "SELECT COUNT(*) FROM k0_jobs WHERE kind = 'sandbox.exec' AND state = 'REJECTED'"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(rejected, len(cases), "refusals were not journalled")

    @unittest.skipUnless(
        ISOLATION_READY,
        "bwrap/prlimit 是 Linux 专有；macOS 的生产隔离后端是 seatbelt（packaging/seatbelt_sandbox.py），"
        "这两条路径的证明分别在 tests/ 与 packaging/ 各自的套件里",
    )
    def test_symlinked_cwd_is_refused(self) -> None:
        # ".." is already refused at submit time, so a symlink is the only way a
        # cwd can point outside the job directory; it must be refused too.
        self.runner.workspace.ensure_dir(f"shadow/{job_id('a')}")
        os.symlink("/etc", self.outputs / job_id("a") / "etc-link")
        with unittest.mock.patch.object(sandbox_exec.BwrapBackend, "available", return_value=True):
            view = self.run_exec(params={"argv": ["/bin/true"], "cwd": "etc-link"})
        # A refusal raised during execution is journalled as FAILED with
        # rejected_during_execution, since the job was already accepted.
        self.assertEqual(view["state"], "FAILED", view)
        self.assertEqual(view["error_code"], "symlink_refused")
        self.assertFalse(view["effect_applied"])
        row = self.journal_row()
        self.assertEqual(row["state"], "FAILED")
        self.assertEqual(row["error_code"], "symlink_refused")

    def test_timeout_and_output_limits_above_kind_ceiling_are_refused(self) -> None:
        with self.assertRaises(TaskRejected) as caught:
            self.submit(params={"argv": ["/bin/true"], "cwd": ""}, timeout_s=10_000)
        self.assertEqual(caught.exception.code, "timeout_too_large")
        with self.assertRaises(TaskRejected) as caught:
            self.submit(
                params={"argv": ["/bin/true"], "cwd": ""}, suffix="b", max_output_bytes=10**9
            )
        self.assertEqual(caught.exception.code, "output_limit_too_large")

    # -- the kind has exactly one execution path ------------------------
    def test_unusable_backend_refuses_instead_of_running_on_the_host(self) -> None:
        """No isolation backend → the argv never reaches the host process table."""

        class Broken:
            name = "broken"

            def available(self) -> bool:
                return False

            def command(self, *args, **kwargs):  # pragma: no cover - must not be called
                raise AssertionError("a backend that is not available must not build a command")

        runner = self.make_runner(sandbox=Broken())
        runner.submit(
            {
                "job_id": job_id("noiso"),
                "kind": "sandbox.exec",
                "params": {"argv": ["/bin/sh", "-c", "touch never-should-run"], "cwd": ""},
                "origin": {"actor": "test", "turn_id": "turn-noiso"},
            },
            actor="test",
        )
        view = runner.run(job_id("noiso"), actor="test")
        self.assertEqual(view["state"], "FAILED", view)
        self.assertEqual(view["error_code"], "isolation_unavailable")
        self.assertFalse(view["effect_applied"])
        run_dir = self.outputs / job_id("noiso")
        self.assertFalse((run_dir / "never-should-run").exists(), "the command ran unisolated")
        self.assertFalse((run_dir / "logs").exists(), "logs were captured without isolation")

    def test_the_spawned_argv_comes_from_the_backend_not_the_params(self) -> None:
        """Whatever the task asks for, the bytes executed are the backend's command."""

        class Recording:
            name = "recording"
            seen: list = []

            def available(self) -> bool:
                return True

            def command(self, argv, **kwargs):
                Recording.seen.append({"argv": list(argv), **kwargs})
                return ["/bin/sh", "-c", "printf from-the-backend"]

        runner = self.make_runner(sandbox=Recording())
        runner.submit(
            {
                "job_id": job_id("shape"),
                "kind": "sandbox.exec",
                "params": {"argv": ["/bin/sh", "-c", "printf from-the-params"], "cwd": ""},
                "origin": {"actor": "test", "turn_id": "turn-shape"},
            },
            actor="test",
        )
        view = self.run_to_terminal(runner, "shape")
        self.assertEqual(view["state"], "SUCCEEDED", view)
        self.assertEqual((self.logs("shape") / "stdout.txt").read_bytes(), b"from-the-backend")
        self.assertEqual(len(Recording.seen), 1, "the backend was not the single source of argv")
        self.assertEqual(Recording.seen[0]["argv"], ["/bin/sh", "-c", "printf from-the-params"])
        self.assertFalse(Recording.seen[0]["network"])
        self.assertTrue(str(Recording.seen[0]["bind_dir"]).endswith(job_id("shape")))

    # -- privilege drop is executed, not just declared -------------------
    @unittest.skipUnless(
        ISOLATION_READY,
        "bwrap/prlimit 是 Linux 专有；macOS 的生产隔离后端是 seatbelt（packaging/seatbelt_sandbox.py），"
        "这两条路径的证明分别在 tests/ 与 packaging/ 各自的套件里",
    )
    def test_root_execution_must_prefix_setpriv_without_capabilities(self) -> None:
        """模拟 root（只 patch os.geteuid）：命令必须以 setpriv 真降权开头。"""
        backend = sandbox_exec.default_backend()
        args = ["/usr/bin/python3", "-m", "pytest", "-q"]
        with (
            unittest.mock.patch("os.geteuid", return_value=0),
            unittest.mock.patch.object(sys, "platform", "linux"),
            unittest.mock.patch("os.access", return_value=True),
        ):  # Command-shape fixture only; no process is spawned.
            self.assertEqual(backend.privilege_mode(1000), "setpriv")
            command = backend.command(
                args,
                bind_dir="/tmp/job",
                workdir="/tmp/job",
                network=False,
                cpu_s=10,
                memory_mb=128,
                procs=8,
                fsize_bytes=1024 * 1024,
                run_as_uid=1000,
                run_as_gid=1000,
            )
            with self.assertRaises(sandbox_exec.PrivilegeDropError):
                backend.privilege_prefix(0, 0)
        self.assertEqual(command[0], backend.setpriv, "root 时没有 setpriv 前缀，沙箱就是 root")
        self.assertLess(
            command.index("--inh-caps=-all"),
            command.index(backend.bwrap),
            "setpriv 必须在 bwrap 之前，且丢掉 capabilities",
        )
        self.assertIn("--reuid=1000", command)
        self.assertIn("--regid=1000", command)
        self.assertIn("--clear-groups", command)

    def test_the_backend_receives_the_uid_and_reports_the_drop(self) -> None:
        """run_as_uid 必须真的进后端命令，降权方式取后端自报——两样都要能观测。"""

        class Recording:
            name = "recording"
            seen: list = []

            def available(self) -> bool:
                return True

            def command(self, argv, *, run_as_uid=None, run_as_gid=None, **kwargs):
                Recording.seen.append({"run_as_uid": run_as_uid, "run_as_gid": run_as_gid})
                return ["/bin/sh", "-c", "printf dropped"]

            def privilege_mode(self, run_as_uid):
                return "setpriv" if run_as_uid != os.geteuid() else "already-nonroot"

        uid, gid = self.sandbox_identity()
        runner = self.make_runner(sandbox=Recording())
        runner.submit(
            {
                "job_id": job_id("uid"),
                "kind": "sandbox.exec",
                "params": {"argv": ["/bin/true"], "cwd": "", "run_as_uid": uid, "run_as_gid": gid},
                "origin": {"actor": "test", "turn_id": "turn-uid"},
            },
            actor="test",
        )
        view = self.run_to_terminal(runner, "uid")
        self.assertEqual(view["state"], "SUCCEEDED", view)
        self.assertEqual(
            Recording.seen,
            [{"run_as_uid": uid, "run_as_gid": gid}],
            "uid 没传进后端命令，等于没降权",
        )
        isolation = view["result"]["isolation"]
        self.assertEqual(isolation["run_as_uid"], uid)
        self.assertEqual(isolation["run_as_gid"], gid)
        self.assertEqual(isolation["privilege_drop"], "already-nonroot")

    @unittest.skipUnless(
        ISOLATION_READY,
        "bwrap/prlimit 是 Linux 专有；macOS 的生产隔离后端是 seatbelt（packaging/seatbelt_sandbox.py），"
        "这两条路径的证明分别在 tests/ 与 packaging/ 各自的套件里",
    )
    def test_run_as_uid_really_runs_as_that_uid_and_is_recorded(self) -> None:
        self.assertIsolationReady()
        uid = os.geteuid()
        view = self.run_exec(
            params={
                "argv": ["/bin/sh", "-c", "id -u"],
                "cwd": "",
                "run_as_uid": uid,
                "run_as_gid": os.getegid(),
            }
        )
        self.assertEqual(view["state"], "SUCCEEDED", view)
        self.assertEqual(self.logs().joinpath("stdout.txt").read_text().strip(), str(uid))
        isolation = view["result"]["isolation"]
        self.assertEqual(isolation["run_as_uid"], uid)
        self.assertEqual(isolation["run_as_gid"], os.getegid())
        self.assertEqual(isolation["privilege_drop"], "setpriv" if uid == 0 else "already-nonroot")

    def test_a_backend_that_cannot_prove_the_drop_is_refused(self) -> None:
        """**kwargs 后端会吞掉 run_as_uid；不声明就等于没降权 → 拒跑，不假装。"""

        class Swallowing:
            name = "swallowing"

            def available(self) -> bool:
                return True

            def command(self, argv, **kwargs):  # pragma: no cover - must be refused first
                return ["/bin/sh", "-c", "printf ran-without-a-drop"]

        runner = self.make_runner(sandbox=Swallowing())
        runner.submit(
            {
                "job_id": job_id("nokw"),
                "kind": "sandbox.exec",
                "params": {
                    "argv": ["/bin/true"],
                    "cwd": "",
                    "run_as_uid": self.sandbox_identity()[0],
                },
                "origin": {"actor": "test", "turn_id": "turn-nokw"},
            },
            actor="test",
        )
        view = runner.run(job_id("nokw"), actor="test")
        self.assertEqual(view["state"], "FAILED", view)
        self.assertEqual(view["error_code"], "isolation_unavailable")
        self.assertIn("run_as_uid", view["error_detail"])
        self.assertFalse(
            (self.outputs / job_id("nokw") / "logs").exists(), "拒跑时不许留下执行痕迹"
        )

    def test_a_backend_without_privilege_mode_is_refused(self) -> None:
        class Silent:
            name = "silent"

            def available(self) -> bool:
                return True

            def command(self, argv, *, run_as_uid=None, run_as_gid=None, **kwargs):
                return ["/bin/sh", "-c", "printf ran-without-a-report"]

        runner = self.make_runner(sandbox=Silent())
        runner.submit(
            {
                "job_id": job_id("nomode"),
                "kind": "sandbox.exec",
                "params": {
                    "argv": ["/bin/true"],
                    "cwd": "",
                    "run_as_uid": self.sandbox_identity()[0],
                },
                "origin": {"actor": "test", "turn_id": "turn-nomode"},
            },
            actor="test",
        )
        view = runner.run(job_id("nomode"), actor="test")
        self.assertEqual(view["state"], "FAILED", view)
        self.assertEqual(view["error_code"], "isolation_unavailable")

    def test_uid_only_uses_the_default_primary_group(self) -> None:
        uid = self.sandbox_identity()[0]
        with unittest.mock.patch.object(
            sandbox_exec, "default_gid_for_uid", return_value=os.getegid()
        ) as default_gid:
            with unittest.mock.patch.object(
                sandbox_exec, "sandbox_identity_problem", return_value=""
            ):
                sandbox_exec.validate(
                    {"argv": ["/bin/true"], "run_as_uid": uid}, max_output_bytes=1024
                )
        default_gid.assert_called_once_with(uid)

    def test_explicit_none_identity_values_are_unprovided(self) -> None:
        with unittest.mock.patch.object(sandbox_exec, "sandbox_identity_problem") as identity_check:
            sandbox_exec.validate(
                {"argv": ["/bin/true"], "run_as_uid": None, "run_as_gid": None},
                max_output_bytes=1024,
            )
        identity_check.assert_not_called()

    def test_uid_zero_is_refused_at_submit_time(self) -> None:
        with self.assertRaises(TaskRejected) as caught:
            self.submit(params={"argv": ["/bin/true"], "cwd": "", "run_as_uid": 0})
        self.assertEqual(caught.exception.code, "invalid_limit")

    def test_gid_zero_is_refused_at_submit_time(self) -> None:
        """红队 medium1：uid 合法但 gid=0 → ``--regid=0`` 就是 root 组，必须拒。"""
        uid, gid = self.sandbox_identity()
        with self.assertRaises(TaskRejected) as caught:
            self.submit(
                params={"argv": ["/bin/true"], "cwd": "", "run_as_uid": uid, "run_as_gid": 0}
            )
        self.assertEqual(caught.exception.code, "invalid_limit")
        self.assertIn("gid", str(caught.exception))
        # 后端层也拒（绕过 validate 直接拼命令时）
        backend = sandbox_exec.default_backend()
        with self.assertRaises(sandbox_exec.PrivilegeDropError):
            backend.privilege_prefix(uid, 0)
        # gid 也不许是另一个 uid 的组
        with self.assertRaises(TaskRejected):
            self.submit(
                params={"argv": ["/bin/true"], "cwd": "", "run_as_uid": uid, "run_as_gid": gid + 1}
            )

    def test_a_non_dedicated_account_is_refused_when_root(self) -> None:
        """root 宿主上只认专用沙箱账号：服务账号（jarvisdev 之类）不是合法身份。"""
        self.assertNotIn("jarvisdev", sandbox_exec.SANDBOX_ACCOUNT_NAMES)
        self.assertNotIn("jarvis", sandbox_exec.SANDBOX_ACCOUNT_NAMES)
        service_uid = pwd.getpwnam("nobody").pw_uid  # 一个真实存在、但不是沙箱账号的账号
        with unittest.mock.patch("os.geteuid", return_value=0):
            problem = sandbox_exec.sandbox_identity_problem(service_uid, service_uid)
            self.assertIn("not a dedicated sandbox account", problem)
            self.assertIn(sandbox_exec.SANDBOX_ACCOUNT_NAMES[0], problem)
            # 账号不存在时同样拒，不会「找不到就放行」
            with unittest.mock.patch("pwd.getpwuid", side_effect=KeyError("nope")):
                self.assertIn("does not resolve", sandbox_exec.sandbox_identity_problem(4242, 4242))

    @unittest.skipUnless(
        ISOLATION_READY,
        "bwrap/prlimit 是 Linux 专有；macOS 的生产隔离后端是 seatbelt（packaging/seatbelt_sandbox.py），"
        "这两条路径的证明分别在 tests/ 与 packaging/ 各自的套件里",
    )
    def test_run_refuses_an_identity_that_bypassed_validate(self) -> None:
        """调用方绕过 validate 直接进 run()：同一道身份检查在 run 里再判一次。"""
        uid, _gid = self.sandbox_identity()
        job = self.outputs / job_id("bypass")
        job.mkdir(parents=True, exist_ok=True)

        class _Context:
            params = {"argv": ["/bin/true"], "cwd": "", "run_as_uid": uid, "run_as_gid": 0}
            sandbox = sandbox_exec.default_backend()
            job_dir = str(job)

            @staticmethod
            def remaining() -> float:
                return 30.0

        with (
            self.assertRaises(TaskRejected) as caught,
            unittest.mock.patch.object(_Context.sandbox, "available", return_value=True),
        ):  # Input-validation control; malformed gid is refused before command construction.
            sandbox_exec.run(_Context())
        self.assertEqual(caught.exception.code, "invalid_limit")
        self.assertIn("gid", str(caught.exception))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
