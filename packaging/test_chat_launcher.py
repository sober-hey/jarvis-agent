"""Dedicated config launcher: fake HTTP, safe credentials and process cleanup."""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from evidence_support import evidence_directory
import launcher_diagnostics

if TYPE_CHECKING:
    import chat_launcher as launcher_types

ENTRY = Path(__file__).with_name("chat_launcher.py")
_spec = importlib.util.spec_from_file_location("launcher_under_test", ENTRY)
if _spec is None or _spec.loader is None:
    raise RuntimeError("Launcher missing")
launcher = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(launcher)
if TYPE_CHECKING:
    launcher = launcher_types

EVIDENCE = evidence_directory("chat-launcher")
FAKE_KEY = "FAKE-ONLY-NONSECRET-TEST-KEY"


def config(port: int) -> dict[str, Any]:
    return {
        "model": "fake-test-model",
        "provider": "custom",
        "base_url": f"http://127.0.0.1:{port}/v1",
        "api_mode": "chat_completions",
        "context_length": 256000,
        "reasoning_effort": "high",
    }


class LauncherTests(unittest.TestCase):
    def setUp(self) -> None:
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=Path.home(), prefix=".jarvis-launcher-test-")
        self.folder = Path(self.temp.name)
        self.key = self.folder / "fake-key.txt"
        self.key.write_text(FAKE_KEY + "\n")
        self.key.chmod(0o600)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_lock_wait_acquires_once_after_release_without_early_attempt(self) -> None:
        import fcntl

        root = launcher.prepare_root(self.folder / "voice-lock-wait")
        held = os.open(root / "launcher-session.lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finished = threading.Event()
        results: list[dict[str, Any]] = []
        errors: list[BaseException] = []

        def run() -> None:
            try:
                results.append(
                    launcher.launch(
                        config(8000),
                        FAKE_KEY,
                        "voice",
                        root,
                        "timeline",
                        test_port=8000,
                        source_channel="voice",
                        attempt_id="wait-once",
                        lock_wait_timeout=2.0,
                    )
                )
            except BaseException as exc:
                errors.append(exc)
            finally:
                finished.set()

        with patch.object(
            launcher, "_launch_once", return_value={"ok": True, "text": "ok"}
        ) as send:
            worker = threading.Thread(target=run)
            worker.start()
            try:
                self.assertFalse(finished.wait(0.15), errors)
                self.assertFalse((root / "launcher-attempts/wait-once.json").exists())
                send.assert_not_called()
            finally:
                os.close(held)
                worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(len(results), 1)
            send.assert_called_once()
            self.assertEqual(launcher.query_attempt(root, "wait-once")["state"], "completed")

    def test_lock_wait_deadline_has_no_attempt_or_dispatch_and_closes_fd(self) -> None:
        import fcntl

        root = launcher.prepare_root(self.folder / "voice-lock-deadline")
        held = os.open(root / "launcher-session.lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        closed: list[int] = []
        real_close = os.close

        def close(fd: int) -> None:
            closed.append(fd)
            real_close(fd)

        try:
            with (
                patch.object(launcher, "_launch_once") as send,
                patch.object(launcher.os, "close", side_effect=close),
            ):
                started = time.monotonic()
                with self.assertRaisesRegex(launcher.NotDispatched, "占用数据根"):
                    launcher.launch(
                        config(8000),
                        FAKE_KEY,
                        "voice",
                        root,
                        None,
                        test_port=8000,
                        attempt_id="expired",
                        lock_wait_timeout=0.1,
                    )
                self.assertGreaterEqual(time.monotonic() - started, 0.1)
                self.assertLess(time.monotonic() - started, 1.0)
                send.assert_not_called()
                self.assertFalse((root / "launcher-attempts/expired.json").exists())
                self.assertGreaterEqual(len(closed), 2)  # sync-directory and lock descriptors
        finally:
            os.close(held)

    def test_lock_wait_invalid_values_do_not_open_root(self) -> None:
        for invalid in (-1.0, 121.0, float("nan"), float("inf"), True):
            with self.subTest(value=invalid), patch.object(launcher, "prepare_root") as prepare:
                with self.assertRaisesRegex(launcher.LauncherError, "等待时间"):
                    launcher.launch(
                        config(8000),
                        FAKE_KEY,
                        "voice",
                        self.folder / "unopened",
                        None,
                        test_port=8000,
                        lock_wait_timeout=invalid,
                    )
                prepare.assert_not_called()

    def test_lock_wait_nonbusy_error_does_not_poll_or_dispatch(self) -> None:
        root = launcher.prepare_root(self.folder / "voice-lock-io-error")
        with (
            patch.object(launcher.fcntl, "flock", side_effect=PermissionError("fixture")) as flock,
            patch.object(launcher.time, "sleep") as sleep,
            patch.object(launcher, "_launch_once") as send,
        ):
            with self.assertRaisesRegex(launcher.NotDispatched, "未启动引擎"):
                launcher.launch(
                    config(8000),
                    FAKE_KEY,
                    "voice",
                    root,
                    None,
                    test_port=8000,
                    attempt_id="io-error",
                    lock_wait_timeout=1.0,
                )
            flock.assert_called_once()
            sleep.assert_not_called()
            send.assert_not_called()
            self.assertFalse((root / "launcher-attempts/io-error.json").exists())

    def test_lock_wait_revalidates_permissions_before_reservation(self) -> None:
        root = launcher.prepare_root(self.folder / "voice-lock-revalidate")
        real_flock = launcher.fcntl.flock

        def acquired(fd: int, operation: int) -> None:
            real_flock(fd, operation)
            root.chmod(0o755)

        try:
            with (
                patch.object(launcher.fcntl, "flock", side_effect=acquired),
                patch.object(launcher, "_launch_once") as send,
            ):
                with self.assertRaises(launcher.LauncherError):
                    launcher.launch(
                        config(8000),
                        FAKE_KEY,
                        "voice",
                        root,
                        None,
                        test_port=8000,
                        attempt_id="permissions",
                        lock_wait_timeout=1.0,
                    )
                send.assert_not_called()
                self.assertFalse((root / "launcher-attempts/permissions.json").exists())
        finally:
            root.chmod(0o700)
        # The revalidation failure must not leak ownership of the root lock.
        with patch.object(launcher, "_launch_once", return_value={"ok": True, "text": "ok"}):
            self.assertTrue(
                launcher.launch(
                    config(8000),
                    FAKE_KEY,
                    "voice",
                    root,
                    None,
                    test_port=8000,
                    attempt_id="after-permissions",
                )["ok"]
            )

    def test_lock_wait_model_failure_stays_unknown_and_is_never_replayed(self) -> None:
        root = launcher.prepare_root(self.folder / "voice-lock-model-error")
        with patch.object(launcher, "_launch_once", side_effect=RuntimeError("fixture")) as send:
            for _ in range(2):
                with self.assertRaises(launcher.LauncherError):
                    launcher.launch(
                        config(8000),
                        FAKE_KEY,
                        "voice",
                        root,
                        None,
                        test_port=8000,
                        attempt_id="unknown-voice",
                        lock_wait_timeout=1.0,
                    )
            send.assert_called_once()
        self.assertEqual(launcher.query_attempt(root, "unknown-voice")["state"], "unknown")

    def test_background_inner_call_does_not_wait_on_root_lock_for_chat_call(self) -> None:
        """ENG-005: a long-running inner call must not starve a chat/voice call.

        The root ``launcher-session.lock`` is now LOCK_SH for every launch, so
        two launches (regardless of persona) may hold it together; only a
        migration's LOCK_EX request would have to wait. This proves a chat
        call to a DIFFERENT session completes promptly while an inner call is
        still in flight, using Events for deterministic synchronization
        instead of timing.
        """
        root = launcher.prepare_root(self.folder / "root-lock-shared")
        inner_started = threading.Event()
        release_inner = threading.Event()
        order: list[str] = []

        def fake_launch_once(
            config: Any, key: str, prompt: str, root: Any, session: Any, **kwargs: Any
        ) -> dict[str, Any]:
            if kwargs.get("persona_mode") == "inner":
                order.append("inner-start")
                inner_started.set()
                self.assertTrue(release_inner.wait(5), "test fixture never released inner")
                order.append("inner-end")
                return {"ok": True, "text": "inner-done", "session_id": session}
            order.append("chat-start")
            order.append("chat-end")
            return {"ok": True, "text": "chat-done", "session_id": session}

        results: dict[str, Any] = {}
        with patch.object(launcher, "_launch_once", side_effect=fake_launch_once):
            inner_thread = threading.Thread(
                target=lambda: results.update(
                    inner=launcher.launch(
                        config(8000), FAKE_KEY, "think", root, "jarvis-timeline-inner",
                        test_port=8000, persona_mode="inner", attempt_id="inner-1",
                        lock_wait_timeout=0,
                    )
                )
            )
            inner_thread.start()
            try:
                self.assertTrue(inner_started.wait(2), "inner call never reached _launch_once")
                chat_result = launcher.launch(
                    config(8000), FAKE_KEY, "hello", root, "jarvis-timeline-chat",
                    test_port=8000, attempt_id="chat-1", lock_wait_timeout=5,
                )
            finally:
                release_inner.set()
                inner_thread.join(5)
            self.assertFalse(inner_thread.is_alive())
        self.assertEqual(chat_result["text"], "chat-done")
        self.assertEqual(results["inner"]["text"], "inner-done")
        # The chat call's whole start-to-end ran while inner was still blocked.
        self.assertEqual(order, ["inner-start", "chat-start", "chat-end", "inner-end"])

    def test_same_session_chat_calls_serialize_without_interleaving(self) -> None:
        """Single-timeline: two chat-mode calls to the SAME session must not
        interleave their read-history/dispatch/append sequence, or the second
        request would be built without the first's reply in context.
        """
        root = launcher.prepare_root(self.folder / "same-session-serialized")
        first_started = threading.Event()
        release_first = threading.Event()
        second_done = threading.Event()
        order: list[str] = []

        def fake_launch_once(
            config: Any, key: str, prompt: str, root: Any, session: Any, **kwargs: Any
        ) -> dict[str, Any]:
            order.append(f"{prompt}-start")
            if prompt == "first":
                first_started.set()
                self.assertTrue(release_first.wait(5), "test fixture never released first")
            order.append(f"{prompt}-end")
            return {"ok": True, "text": prompt, "session_id": session}

        with patch.object(launcher, "_launch_once", side_effect=fake_launch_once):
            first_thread = threading.Thread(
                target=lambda: launcher.launch(
                    config(8000), FAKE_KEY, "first", root, "jarvis-timeline-shared",
                    test_port=8000, attempt_id="first", lock_wait_timeout=5,
                )
            )
            first_thread.start()
            self.assertTrue(first_started.wait(2))

            def run_second() -> None:
                launcher.launch(
                    config(8000), FAKE_KEY, "second", root, "jarvis-timeline-shared",
                    test_port=8000, attempt_id="second", lock_wait_timeout=5,
                )
                second_done.set()

            second_thread = threading.Thread(target=run_second)
            second_thread.start()
            try:
                # Second must still be queued on the per-session lock.
                self.assertFalse(second_done.wait(0.2))
                release_first.set()
            finally:
                first_thread.join(5)
                second_thread.join(5)
            self.assertFalse(first_thread.is_alive())
            self.assertFalse(second_thread.is_alive())
        self.assertEqual(order, ["first-start", "first-end", "second-start", "second-end"])

    def test_inner_call_never_queues_behind_a_same_session_chat_call(self) -> None:
        """Inner calls take no per-session lock, so they must not wait behind
        a chat-mode call even when both name the exact same session id.
        """
        root = launcher.prepare_root(self.folder / "inner-skips-session-lock")
        chat_started = threading.Event()
        release_chat = threading.Event()

        def fake_launch_once(
            config: Any, key: str, prompt: str, root: Any, session: Any, **kwargs: Any
        ) -> dict[str, Any]:
            if kwargs.get("persona_mode") != "inner":
                chat_started.set()
                self.assertTrue(release_chat.wait(5), "test fixture never released chat")
                return {"ok": True, "text": "chat-done", "session_id": session}
            return {"ok": True, "text": "inner-done", "session_id": session}

        with patch.object(launcher, "_launch_once", side_effect=fake_launch_once):
            chat_thread = threading.Thread(
                target=lambda: launcher.launch(
                    config(8000), FAKE_KEY, "hello", root, "jarvis-timeline-both",
                    test_port=8000, attempt_id="chat-same", lock_wait_timeout=5,
                )
            )
            chat_thread.start()
            try:
                self.assertTrue(chat_started.wait(2))
                inner_result = launcher.launch(
                    config(8000), FAKE_KEY, "think", root, "jarvis-timeline-both",
                    test_port=8000, persona_mode="inner", attempt_id="inner-same",
                    lock_wait_timeout=0,
                )
            finally:
                release_chat.set()
                chat_thread.join(5)
            self.assertFalse(chat_thread.is_alive())
        self.assertEqual(inner_result["text"], "inner-done")

    def test_session_lock_lanes_are_bounded_and_stable(self) -> None:
        root = self.folder / "lanes"
        paths = {launcher.session_lock_path(root, f"task-{n}") for n in range(2000)}
        self.assertLessEqual(len(paths), launcher.SESSION_LOCK_LANES)
        self.assertEqual(
            launcher.session_lock_path(root, "jarvis-main"),
            launcher.session_lock_path(root, "jarvis-main"),
        )
        self.assertTrue(all(path.parent == root for path in paths))

    def test_session_lock_timeout_is_not_dispatched_and_safe_to_retry(self) -> None:
        """A per-session lock timeout must classify as local_invalid/NotDispatched
        (ENG-003 semantics), never the ambiguous 'unknown' outcome, because no
        child or network call was ever made for this attempt.
        """
        import fcntl as fcntl_module

        root = launcher.prepare_root(self.folder / "session-lock-deadline")
        held = os.open(
            launcher.session_lock_path(root, "jarvis-timeline-busy"),
            os.O_RDWR | os.O_CREAT,
            0o600,
        )
        fcntl_module.flock(held, fcntl_module.LOCK_EX | fcntl_module.LOCK_NB)
        try:
            with patch.object(launcher, "_launch_once") as send:
                with self.assertRaises(launcher.NotDispatched):
                    launcher.launch(
                        config(8000), FAKE_KEY, "hello", root, "jarvis-timeline-busy",
                        test_port=8000, attempt_id="session-busy", lock_wait_timeout=0.1,
                    )
                send.assert_not_called()
            self.assertEqual(
                launcher.query_attempt(root, "session-busy")["state"], "local_invalid"
            )
        finally:
            os.close(held)
        # local_invalid never blocks a fresh after_unknown="refuse" send, and
        # the session is free again now that the held lock fd is closed.
        with patch.object(launcher, "_launch_once", return_value={"ok": True, "text": "ok"}):
            launcher.launch(
                config(8000), FAKE_KEY, "hello again", root, "jarvis-timeline-busy",
                test_port=8000, attempt_id="session-busy-retry",
            )

    def test_migration_style_exclusive_lock_waits_for_any_inflight_launch(self) -> None:
        """switch_model takes LOCK_EX on the same file launch() now holds
        LOCK_SH on; this proves that invariant still holds for BOTH personas
        after the ENG-005 change (migration still correctly waits for an
        in-flight call of either kind before it may proceed).
        """
        import fcntl

        for persona in ("chat", "inner"):
            with self.subTest(persona=persona):
                root = launcher.prepare_root(self.folder / f"migration-exclusion-{persona}")
                in_flight = threading.Event()
                release = threading.Event()

                def fake_launch_once(
                    config: Any, key: str, prompt: str, root: Any, session: Any,
                    *, in_flight: Any = in_flight, release: Any = release, **kwargs: Any
                ) -> dict[str, Any]:
                    in_flight.set()
                    release.wait(5)
                    return {"ok": True, "text": "done", "session_id": session}

                kwargs: dict[str, Any] = {"persona_mode": "inner"} if persona == "inner" else {}
                with patch.object(launcher, "_launch_once", side_effect=fake_launch_once):
                    thread = threading.Thread(
                        target=lambda root=root, persona=persona, kwargs=kwargs: launcher.launch(
                            config(8000), FAKE_KEY, "busy", root, "jarvis-timeline-x",
                            test_port=8000, attempt_id=f"migrate-{persona}", lock_wait_timeout=0,
                            **kwargs,
                        )
                    )
                    thread.start()
                    try:
                        self.assertTrue(in_flight.wait(2))
                        migration_fd = os.open(
                            root / "launcher-session.lock", os.O_RDWR | os.O_CREAT, 0o600
                        )
                        try:
                            with self.assertRaises(BlockingIOError):
                                fcntl.flock(migration_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        finally:
                            os.close(migration_fd)
                    finally:
                        release.set()
                        thread.join(5)
                    self.assertFalse(thread.is_alive())
                # Once the call is done, the exclusive migration lock succeeds.
                migration_fd = os.open(
                    root / "launcher-session.lock", os.O_RDWR | os.O_CREAT, 0o600
                )
                try:
                    fcntl.flock(migration_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(migration_fd, fcntl.LOCK_UN)
                finally:
                    os.close(migration_fd)

    def test_product_config_permissions_rejected_before_child(self) -> None:
        path = self.folder / "product.json"
        path.write_text(json.dumps(config(8000)))
        path.chmod(0o644)
        with patch.object(launcher.subprocess, "Popen") as child:
            with self.assertRaises(launcher.LauncherError):
                launcher.read_config(path, 8000)
            child.assert_not_called()

    def test_product_binding_reserved_and_conflict_never_spawns(self) -> None:
        root = launcher.prepare_root(self.folder / "bound-data")
        with patch.object(
            launcher, "_launch_once", return_value={"ok": True, "text": "ok", "session_id": "s"}
        ):
            result = launcher.launch(
                config(8000), FAKE_KEY, "test", root, None, test_port=8000, attempt_id="bound"
            )
        record = launcher.query_attempt(root, "bound")
        self.assertEqual(record.get("data_root"), str(root))
        self.assertEqual(record["config_sha256"], result["config_sha256"])
        self.assertEqual(record["binding_sha256"], result["binding_sha256"])
        changed = {**config(8000), "model": "changed"}
        with patch.object(launcher.subprocess, "Popen") as child:
            with self.assertRaisesRegex(launcher.LauncherError, "配置.*冲突"):
                launcher.launch(
                    changed, FAKE_KEY, "test", root, None, test_port=8000, attempt_id="bound"
                )
            child.assert_not_called()

    def test_prompt_budget_is_utf8_inclusive_and_persona_specific(self) -> None:
        from context_limits import CHAT_CONTEXT_BYTE_LIMIT, INNER_CONTEXT_BYTE_LIMIT

        root = launcher.prepare_root(self.folder / "prompt-boundary")
        for mode, limit in (("chat", CHAT_CONTEXT_BYTE_LIMIT), ("inner", INNER_CONTEXT_BYTE_LIMIT)):
            for character in ("x", "界", "😀", "\0"):
                width = len(character.encode("utf-8"))
                exact = character * (limit // width) + "x" * (limit % width)
                with (
                    self.subTest(mode=mode, character=repr(character)),
                    patch.object(
                        launcher.subprocess, "Popen", side_effect=RuntimeError("accepted boundary")
                    ) as child,
                ):
                    with self.assertRaisesRegex(launcher.LauncherError, "结果未知"):
                        launcher.launch(
                            config(8000),
                            FAKE_KEY,
                            exact,
                            root,
                            None,
                            test_port=8000,
                            persona_mode=mode,
                        )
                    # 一次 attempt 内部允许热引擎失败后回落冷启动（两次 Popen），
                    # 但「结果未知」之后不得再派生任何新进程。
                    before = child.call_count
                    with self.assertRaises(launcher.LauncherError):
                        launcher.launch(
                            config(8000),
                            FAKE_KEY,
                            exact + "x",
                            root,
                            None,
                            test_port=8000,
                            persona_mode=mode,
                        )
                    self.assertEqual(child.call_count, before)

    def test_local_validation_failure_is_local_invalid_and_never_blocks_resend(self) -> None:
        """ENG-003: a pre-dispatch validation failure must not become 'unknown'.

        chat_launcher._launch_once rejects a blank prompt before os.pipe()/Popen
        ever runs; that is a confirmed non-dispatch, not an ambiguous outcome,
        so it must not land in UNRESOLVED_STATES and must not block a later
        after_unknown="refuse" caller the way a real unknown would.
        """
        root = launcher.prepare_root(self.folder / "local-invalid-prompt")
        with patch.object(launcher.subprocess, "Popen") as child:
            with self.assertRaises(launcher.NotDispatched):
                launcher.launch(
                    config(8000),
                    FAKE_KEY,
                    "   ",  # blank after strip(): rejected before any dispatch
                    root,
                    None,
                    test_port=8000,
                    attempt_id="blank-prompt",
                )
            child.assert_not_called()
        record = launcher.query_attempt(root, "blank-prompt")
        self.assertEqual(record["state"], "local_invalid")
        self.assertEqual(launcher.unresolved_attempts(root), [])
        with patch.object(
            launcher, "_launch_once", return_value={"ok": True, "text": "ok", "session_id": "s"}
        ):
            result = launcher.launch(
                config(8000),
                FAKE_KEY,
                "fresh prompt",
                root,
                None,
                test_port=8000,
                after_unknown="refuse",
            )
        self.assertTrue(result["ok"])

    def test_engine_config_conflict_is_local_invalid_not_unknown(self) -> None:
        """A different flavor of ENG-003: checked_binding/config-conflict checks
        inside _launch_once are also confirmed-never-dispatched failures."""
        root = launcher.prepare_root(self.folder / "local-invalid-config")
        # 同上：引擎配置必须 0600、目录 0700（产品策略，0644 属泄漏面）。
        (root / "engine-home").mkdir(mode=0o700, exist_ok=True)
        (root / "engine-home/config.yaml").write_text('{"old_model":true}')
        (root / "engine-home/config.yaml").chmod(0o600)
        with patch.object(launcher.subprocess, "Popen") as child:
            with self.assertRaises(launcher.NotDispatched):
                launcher.launch(
                    config(8000),
                    FAKE_KEY,
                    "test",
                    root,
                    None,
                    test_port=8000,
                    attempt_id="config-conflict",
                )
            child.assert_not_called()
        self.assertEqual(
            launcher.query_attempt(root, "config-conflict")["state"], "local_invalid"
        )

    def test_inner_worst_escaped_boundary_crosses_real_launcher_and_engine(self) -> None:
        from context_limits import INNER_CONTEXT_BYTE_LIMIT
        from inner_voice import SYSTEM_PROMPT

        requests: list[dict[str, Any]] = []

        class Provider(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                payload = json.dumps(
                    {
                        "id": "fake-boundary",
                        "object": "chat.completion",
                        "created": 1,
                        "model": "fake-test-model",
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {"role": "assistant", "content": "ok"},
                            }
                        ],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), Provider)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        root = launcher.prepare_root(self.folder / "worst-escaped-inner")
        prompt = "\0" * INNER_CONTEXT_BYTE_LIMIT
        try:
            result = launcher.launch(
                config(server.server_port),
                FAKE_KEY,
                prompt,
                root,
                "s" * 80,
                test_port=server.server_port,
                persona_mode="inner",
                source_channel="imessage",
            )
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["text"], "ok")
            self.assertEqual(len(requests), 1)
            self.assertEqual(
                requests[0]["messages"],
                [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
            )
            with patch.object(launcher.subprocess, "Popen") as child:
                with self.assertRaises(launcher.LauncherError):
                    launcher.launch(
                        config(server.server_port),
                        FAKE_KEY,
                        prompt + "x",
                        root,
                        "t" * 80,
                        test_port=server.server_port,
                        persona_mode="inner",
                    )
                child.assert_not_called()
            self.assertEqual(len(requests), 1)
        finally:
            server.shutdown()
            server.server_close()
            worker.join(3)

    def test_launch_forwards_inner_persona(self) -> None:
        # F5 turn-trace: _launch_once also receives attempt_id/route_id now
        # (recording hookup only); attempt_id is a fresh uuid4().hex per call
        # here, so it is checked by shape rather than pinned to one value.
        root = launcher.prepare_root(self.folder / "inner-forwarding")
        with patch.object(
            launcher, "_launch_once", return_value={"ok": True, "text": "ok", "session_id": "s"}
        ) as send:
            launcher.launch(
                config(8000), FAKE_KEY, "test", root, None, test_port=8000, persona_mode="inner"
            )
        send.assert_called_once()
        args, kwargs = send.call_args
        attempt_id = kwargs.pop("attempt_id")
        self.assertRegex(attempt_id, r"^[0-9a-f]{32}$")
        self.assertIsNone(kwargs.pop("route_id"))
        self.assertEqual(args, (config(8000), FAKE_KEY, "test", root, None))
        self.assertEqual(
            kwargs,
            {
                "test_port": 8000,
                "timeout": launcher.chat.launcher_timeout_seconds("high"),
                "persona_mode": "inner",
            },
        )

    def test_launch_default_preserves_legacy_call_signature(self) -> None:
        # F5 turn-trace: see test_launch_forwards_inner_persona above for why
        # attempt_id/route_id are checked separately rather than pinned.
        root = launcher.prepare_root(self.folder / "default-forwarding")
        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                options: dict[str, Any] = {"persona_mode": "chat"} if explicit else {}
                with patch.object(
                    launcher,
                    "_launch_once",
                    return_value={"ok": True, "text": "ok", "session_id": "s"},
                ) as send:
                    launcher.launch(
                        config(8000), FAKE_KEY, "test", root, None, test_port=8000, **options
                    )
                send.assert_called_once()
                args, kwargs = send.call_args
                attempt_id = kwargs.pop("attempt_id")
                self.assertRegex(attempt_id, r"^[0-9a-f]{32}$")
                self.assertIsNone(kwargs.pop("route_id"))
                # 边想边说：launch() always forwards on_fragment (default None);
                # legacy callers that don't pass it should still produce a clean
                # signature after popping the new optional kwarg.
                self.assertIsNone(kwargs.pop("on_fragment", None))
                self.assertEqual(args, (config(8000), FAKE_KEY, "test", root, None))
                self.assertEqual(
                    kwargs,
                    {
                        "test_port": 8000,
                        "timeout": launcher.chat.launcher_timeout_seconds("high"),
                    },
                )

    def test_launch_uses_effort_budget_and_preserves_explicit_timeout(self) -> None:
        for effort in (None, "none", "minimal", "low", "medium", "high", "xhigh"):
            for override in (None, 0.5, 300.0):
                with self.subTest(effort=effort, override=override):
                    root = launcher.prepare_root(self.folder / uuid.uuid4().hex)
                    route = {**config(8000), "reasoning_effort": effort}
                    options: dict[str, Any] = {} if override is None else {"timeout": override}
                    with patch.object(
                        launcher,
                        "_launch_once",
                        return_value={"ok": True, "text": "ok", "session_id": "s"},
                    ) as send:
                        launcher.launch(
                            route, FAKE_KEY, "test", root, None, test_port=8000, **options
                        )
                    expected = launcher.chat.launcher_timeout_seconds(effort)
                    self.assertEqual(
                        send.call_args.kwargs["timeout"],
                        expected if override is None else override,
                    )

    def test_launch_once_persona_stdin_and_fd_only_credentials(self) -> None:
        stub = self.folder / "chat_entry.py"
        stub.write_text(
            "import json,os,sys\n"
            "fd=int(sys.argv[sys.argv.index('--credentials-fd')+1])\n"
            "with os.fdopen(fd) as stream: route=json.load(stream)\n"
            "assert route['api_key']=='FAKE-ONLY-NONSECRET-TEST-KEY'\n"
            "request=json.load(sys.stdin)\n"
            "print(json.dumps({'ok':True,'text':json.dumps(request),'session_id':'s'}))\n"
        )
        for mode in (None, "chat", "inner"):
            with self.subTest(mode=mode):
                root = launcher.prepare_root(self.folder / ("stdin-" + str(mode)))
                options: dict[str, Any] = {} if mode is None else {"persona_mode": mode}
                real_spawn = launcher.subprocess.Popen
                with (
                    patch.object(launcher, "__file__", str(self.folder / "chat_launcher.py")),
                    patch.object(launcher.subprocess, "Popen", wraps=real_spawn) as spawn,
                ):
                    result = launcher.launch(
                        config(8000), FAKE_KEY, "test", root, "s", test_port=8000, **options
                    )
                # e2999791: the isolated subprocess request always carries the
                # semantic trace switch, so the assertion has to include it too.
                expected = {
                    "prompt": "test",
                    "turn_trace_mode": launcher.turn_trace.mode(),
                    "session_id": "s",
                }
                if mode == "inner":
                    expected["persona_mode"] = "inner"
                self.assertEqual(json.loads(result["text"]), expected)
                self.assertNotIn(FAKE_KEY, json.dumps(spawn.call_args.args))
                self.assertNotIn(FAKE_KEY, json.dumps(spawn.call_args.kwargs["env"]))
                self.assertEqual(len(spawn.call_args.kwargs["pass_fds"]), 1)
                for file in root.rglob("*"):
                    if file.is_file():
                        self.assertNotIn(FAKE_KEY.encode(), file.read_bytes(), str(file))

    def test_child_bootstrap_is_per_call_and_leaves_the_global_alone(self) -> None:
        # chat-concurrency: the inner-thought entry used to be installed by
        # mutating the module global, which raced with a concurrent chat launch.
        # It is now a per-call argument; the global stays the default.
        stub = self.folder / "chat_entry.py"
        stub.write_text(
            "import json,os,sys\n"
            "fd=int(sys.argv[sys.argv.index('--credentials-fd')+1])\n"
            "with os.fdopen(fd) as stream: route=json.load(stream)\n"
            "request=json.load(sys.stdin)\n"
            "print(json.dumps({'ok':True,'text':json.dumps(request),'session_id':'s'}))\n"
        )
        bootstrap = (
            "import runpy,sys;runpy.run_path(sys.argv[1],run_name='__main__')"
        )
        saved = launcher.CHILD_BOOTSTRAP
        real_spawn = launcher.subprocess.Popen
        with (
            patch.object(launcher, "__file__", str(self.folder / "chat_launcher.py")),
            patch.object(launcher.subprocess, "Popen", wraps=real_spawn) as spawn,
        ):
            root = launcher.prepare_root(self.folder / "inner-bootstrap")
            launcher.launch(
                config(8000), FAKE_KEY, "inner prompt", root, "s", test_port=8000,
                persona_mode="inner", bootstrap=bootstrap,
            )
            used = spawn.call_args.args[0]
            self.assertEqual(used[used.index("-c") + 1], bootstrap)
            self.assertEqual(launcher.CHILD_BOOTSTRAP, saved)

            spawn.reset_mock()
            root = launcher.prepare_root(self.folder / "default-bootstrap")
            launcher.launch(config(8000), FAKE_KEY, "chat prompt", root, "s", test_port=8000)
            used = spawn.call_args.args[0]
            self.assertEqual(used[used.index("-c") + 1], saved)

            spawn.reset_mock()
            root = launcher.prepare_root(self.folder / "blank-bootstrap")
            with self.assertRaises(launcher.LauncherError):
                launcher.launch(
                    config(8000), FAKE_KEY, "blank", root, "s", test_port=8000,
                    bootstrap="   ",
                )
            spawn.assert_not_called()

    def test_invalid_persona_rejected_before_attempt_or_child(self) -> None:
        root = launcher.prepare_root(self.folder / "invalid-persona")
        with patch.object(launcher.subprocess, "Popen") as child:
            with self.assertRaises(launcher.LauncherError):
                launcher.launch(
                    config(8000),
                    FAKE_KEY,
                    "test",
                    root,
                    None,
                    test_port=8000,
                    persona_mode="invalid",
                )
            child.assert_not_called()
        self.assertFalse((root / "launcher-attempts").exists())

    def test_only_default_bootstrap_may_join_or_start_a_warm_pool_entry(self) -> None:
        """ENG-002: the warm pool is keyed only by (root, binding), so without
        this gate a call made under a monkeypatched CHILD_BOOTSTRAP (how
        daemon_wiring.StableModel._call__ routes inner calls through
        deploy/daemon_model_child.py, which registers child_pid and makes the
        shared-timeline write a no-op) could silently start or reuse the SAME
        running child a later plain chat-mode call reuses -- whichever
        bootstrap started a given child then governs every later call that
        happens to share its (root, binding), regardless of what that later
        call actually needed. _launch_once must refuse the warm pool entirely
        whenever CHILD_BOOTSTRAP differs from its frozen default, cold-start
        instead (which already goes through this file's normal chat()/
        internal_chat() dispatch), and only attempt/reuse the pool when the
        bootstrap is back to the unmodified default.
        """
        root = launcher.prepare_root(self.folder / "bootstrap-pool-gate")
        original_bootstrap = launcher.CHILD_BOOTSTRAP

        def fake_cold_process(command: list[str], **_: Any) -> Any:
            process = unittest.mock.MagicMock()
            # A real, clearly-unused pid: kill_group() really calls
            # os.killpg(process.pid, SIGKILL), and an unconfigured
            # MagicMock's .pid coerces through __index__ to a small int (it
            # does NOT raise), which could signal a real process group. A
            # fixed huge pid instead makes that call a harmless
            # ProcessLookupError, exactly like a cold child that already exited.
            process.pid = 999_999_999
            process.communicate.return_value = (
                json.dumps({"ok": True, "text": "cold-reply", "session_id": "s"}),
                "",
            )
            process.returncode = 0
            return process


        with (
            patch.object(launcher, "_warm_exchange") as warm,
            patch.object(launcher.subprocess, "Popen", side_effect=fake_cold_process) as popen,
        ):
            try:
                # Mimics daemon_wiring.StableModel.__call__: same module
                # global, textually different from the frozen default.
                launcher.CHILD_BOOTSTRAP = original_bootstrap + "\n# daemon-wrapped\n"
                result = launcher._launch_once(
                    config(8000), FAKE_KEY, "think", root, "s",
                    test_port=8000, persona_mode="inner",
                )
            finally:
                launcher.CHILD_BOOTSTRAP = original_bootstrap
            warm.assert_not_called()
            popen.assert_called_once()
            self.assertEqual(result["text"], "cold-reply")

        # Back to the unmodified default: the warm path is attempted again.
        with (
            patch.object(
                launcher, "_warm_exchange",
                return_value=json.dumps({"ok": True, "text": "warm-reply", "session_id": "s"}),
            ) as warm,
            patch.object(launcher.subprocess, "Popen") as popen,
        ):
            result = launcher._launch_once(
                config(8000), FAKE_KEY, "hello", root, "s", test_port=8000,
            )
            warm.assert_called_once()
            popen.assert_not_called()
            self.assertEqual(result["text"], "warm-reply")

    def test_timeline_identity_is_stable_across_restart(self) -> None:
        root = launcher.prepare_root(self.folder / "timeline-data")
        first = launcher.timeline_identity(root)
        restarted = launcher.timeline_identity(launcher.prepare_root(root))
        self.assertEqual(first, restarted)
        self.assertEqual(first, launcher.timeline_identity(root))

    def test_legacy_session_rows_remain_readable_in_one_timeline(self) -> None:
        import sqlite3

        root = launcher.prepare_root(self.folder / "legacy-timeline")
        database = root / "engine-home/state.db"
        with sqlite3.connect(database) as db:
            db.executescript("""
                CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT,
                    role TEXT, content TEXT, timestamp REAL);
            """)
            db.executemany(
                "INSERT INTO messages VALUES(?,?,?,?,?)",
                [
                    (1, "legacy-a", "user", "older", 1000.0),
                    (2, "legacy-b", "assistant", "newer", 2000.0),
                ],
            )
        rows = launcher.read_timeline(root)
        self.assertEqual([row["content"] for row in rows], ["older", "newer"])
        self.assertEqual({row["source_channel"] for row in rows}, {"legacy"})
        self.assertEqual([row["timestamp"] for row in rows], [1000.0, 2000.0])

    def test_degraded_marker_row_is_not_timeline_speech(self) -> None:
        import sqlite3

        import dialogue_affect

        self.assertEqual(launcher.GENERATION_DEGRADED_MARKER, dialogue_affect.DEGRADED_MARKER)
        root = launcher.prepare_root(self.folder / "degraded-timeline")
        with sqlite3.connect(root / "engine-home/state.db") as db:
            db.execute(
                "CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, "
                "role TEXT, content TEXT, timestamp REAL)"
            )
            db.executemany(
                "INSERT INTO messages VALUES(?,?,?,?,?)",
                [
                    (1, "legacy-a", "user", "hello", 1000.0),
                    (2, "legacy-a", "assistant", launcher.GENERATION_DEGRADED_MARKER, 1001.0),
                ],
            )
        self.assertEqual([row["content"] for row in launcher.read_timeline(root)], ["hello"])

    def test_attempt_protocol_interface(self) -> None:
        import inspect

        self.assertIn("attempt_id", inspect.signature(launcher.launch).parameters)

    def test_expected_snapshot_and_binding_conflicts_never_spawn(self) -> None:
        root = launcher.prepare_root(self.folder / "conflict-root")
        for expected in ({"expected_sha256": "0" * 64}, {"expected_binding_sha256": "0" * 64}):
            with (
                self.subTest(expected=expected),
                patch.object(launcher.subprocess, "Popen") as child,
            ):
                with self.assertRaisesRegex(launcher.LauncherError, "配置.*冲突"):
                    launcher.launch(
                        config(8000),
                        FAKE_KEY,
                        "test",
                        root,
                        None,
                        test_port=8000,
                        expected_sha256=expected.get("expected_sha256"),
                        expected_binding_sha256=expected.get("expected_binding_sha256"),
                    )
                child.assert_not_called()
                self.assertFalse((root / "launcher-attempts").exists())

    def test_existing_engine_config_conflict_never_spawns(self) -> None:
        root = launcher.prepare_root(self.folder / "existing-root")
        # 2026-11-16 自查：产品只接受 0700 的 engine-home（且不会替你 chmod）。
        # 原来用 write_text 隐式建目录（默认 0755）→ 校验失败被吞成"数据目录"通用错误。
        (root / "engine-home").mkdir(mode=0o700, exist_ok=True)
        (root / "engine-home/config.yaml").write_text('{"old_model":true}')
        # 产品要求引擎配置 0600（0644 属泄漏面，审计 b1 finding 3）；夹具按真实权限造。
        (root / "engine-home/config.yaml").chmod(0o600)
        with patch.object(launcher.subprocess, "Popen") as child:
            with self.assertRaisesRegex(launcher.LauncherError, "配置.*冲突"):
                launcher.launch(
                    config(8000),
                    FAKE_KEY,
                    "test",
                    root,
                    None,
                    test_port=8000,
                    attempt_id="changed-root",
                )
            child.assert_not_called()

    def test_invalid_product_root_never_spawns(self) -> None:
        root = launcher.prepare_root(self.folder / "invalid-root")
        root.chmod(0o755)
        with patch.object(launcher.subprocess, "Popen") as child:
            with self.assertRaises(launcher.LauncherError):
                launcher.launch(config(8000), FAKE_KEY, "test", root, None, test_port=8000)
            child.assert_not_called()

    def test_host_config_is_never_read(self) -> None:
        path = self.folder / "product-route.json"
        launcher.product.write_config(path, config(8000), test_port=8000)
        host = self.folder / "host"
        host.mkdir(mode=0o700)
        (host / "config.yaml").write_text("poison: [")
        original = Path.read_text
        reads: list[Path] = []

        def guarded_read(target: Path, *args: Any, **kwargs: Any) -> str:
            reads.append(target)
            self.assertFalse(target == host or host in target.parents)
            return original(target, *args, **kwargs)

        with (
            patch.dict(os.environ, {"HERMES_HOME": str(host)}),
            patch.object(Path, "read_text", guarded_read),
        ):
            self.assertEqual(launcher.read_config(path, 8000), config(8000))
        self.assertEqual(reads, [path])

    def test_safe_key_file_and_pipe_and_rejected_permissions_links_owner(self) -> None:
        self.assertEqual(launcher.read_key(key_file=self.key, key_fd=None), FAKE_KEY)
        self.key.chmod(0o644)
        with self.assertRaises(launcher.LauncherError):
            launcher.read_key(key_file=self.key, key_fd=None)
        self.key.chmod(0o600)
        link = self.folder / "linked-key"
        link.symlink_to(self.key)
        with self.assertRaises(launcher.LauncherError):
            launcher.read_key(key_file=link, key_fd=None)
        with patch.object(launcher.os, "getuid", return_value=os.getuid() + 1):
            with self.assertRaises(launcher.LauncherError):
                launcher.read_key(key_file=self.key, key_fd=None)
        hard = self.folder / "hard-key"
        os.link(self.key, hard)
        with self.assertRaises(launcher.LauncherError):
            launcher.read_key(key_file=self.key, key_fd=None)
        read, write = os.pipe()
        os.write(write, FAKE_KEY.encode())
        os.close(write)
        try:
            self.assertEqual(launcher.read_key(key_file=None, key_fd=read), FAKE_KEY)
        finally:
            os.close(read)

    def test_config_has_no_key_and_loopback_requires_explicit_test_mode(self) -> None:
        path = self.folder / "jarvis.fake.json"
        launcher.product.write_config(path, config(8000), test_port=8000)
        self.assertEqual(launcher.read_config(path, 8000), config(8000))
        with self.assertRaises(launcher.LauncherError):
            launcher.read_config(path, None)
        for field in ("api_key", "tools", "hermes_config"):
            value = config(8000)
            value[field] = FAKE_KEY
            path.write_text(json.dumps(value))
            with self.assertRaises(launcher.LauncherError):
                launcher.read_config(path, 8000)

    def test_actual_cli_fake_http_reuses_saved_session_and_fd_zero(self) -> None:
        requests: list[dict[str, Any]] = []
        authorization: list[str | None] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                authorization.append(self.headers.get("Authorization"))
                payload = json.dumps(
                    {
                        "id": "fake-response",
                        "model": "fake-test-model",
                        "object": "chat.completion",
                        "created": 1,
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {"role": "assistant", "content": "FAKE_HTTP_OK"},
                            }
                        ],
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        root = launcher.prepare_root(
            getattr(self, "data_root", self.folder / ("data-" + uuid.uuid4().hex))
        )
        try:
            path = self.folder / "jarvis.fake.json"
            launcher.product.write_config(
                path, config(server.server_port), test_port=server.server_port
            )
            cmd = [
                str(ENTRY.parents[1] / ".venv/bin/python"),
                "-B",
                str(ENTRY),
                "--config",
                str(path),
                "--prompt",
                "普通文本 test",
                "--data-dir",
                str(root),
                "--test-local-port",
                str(server.server_port),
            ]
            if hasattr(self, "data_root") and self.data_root is None:
                index = cmd.index("--data-dir")
                del cmd[index : index + 2]
            first = subprocess.run(
                cmd + ["--key-file", str(self.key)], text=True, capture_output=True, timeout=65
            )
            self.assertEqual(first.returncode, 0, first.stderr)
            first_result = json.loads(first.stdout)
            second = subprocess.run(
                cmd + ["--key-fd", "0"], input=FAKE_KEY, text=True, capture_output=True, timeout=65
            )
            self.assertEqual(second.returncode, 0, second.stderr)
            second_result = json.loads(second.stdout)
            self.assertEqual(first_result["session_id"], second_result["session_id"])
            self.assertEqual(first_result["text"], "FAKE_HTTP_OK")
            self.assertEqual(second_result["mode"], "explicit fake HTTP")
            self.assertNotEqual(first_result["attempt_id"], second_result["attempt_id"])
            query = subprocess.run(
                [
                    str(ENTRY.parents[1] / ".venv/bin/python"),
                    "-B",
                    str(ENTRY),
                    "--query-attempt",
                    first_result["attempt_id"],
                    "--data-dir",
                    str(root),
                ],
                text=True,
                capture_output=True,
                timeout=5,
            )
            self.assertEqual(query.returncode, 0, query.stderr)
            self.assertEqual(json.loads(query.stdout)["state"], "completed")
            duplicate = subprocess.run(
                cmd + ["--key-file", str(self.key), "--attempt-id", first_result["attempt_id"]],
                text=True,
                capture_output=True,
                timeout=5,
            )
            self.assertEqual(duplicate.returncode, 1)
            self.assertEqual([len(r["messages"]) for r in requests], [2, 4])
            self.assertEqual(
                [[message["role"] for message in r["messages"]] for r in requests],
                [["system", "user"], ["system", "user", "assistant", "user"]],
            )
            for request in requests:
                self.assertIn("Sir", request["messages"][0]["content"])
            self.assertEqual(authorization, ["Bearer " + FAKE_KEY] * 2)
            self.assertTrue(all("tools" not in r for r in requests))
            self.assertTrue(all(r["reasoning_effort"] == "high" for r in requests))
            self.assertNotIn(FAKE_KEY, first.stdout + first.stderr + second.stdout + second.stderr)
            self.assertEqual(
                json.loads((root / "launcher-session.json").read_text()),
                {"session_id": first_result["session_id"]},
            )
            for file in root.rglob("*"):
                if file.is_file():
                    self.assertNotIn(FAKE_KEY.encode(), file.read_bytes(), str(file))
            (EVIDENCE / (self._testMethodName + "-fake-http.json")).write_text(
                json.dumps(
                    {
                        "mode": "explicit fake HTTP only; no real provider or real credentials",
                        "first": first_result,
                        "second": second_result,
                        "message_counts": [len(r["messages"]) for r in requests],
                        "credential_absent_from_output_and_data": True,
                    },
                    indent=2,
                )
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            import shutil

            shutil.rmtree(root)

    def test_default_product_home_actual_cli_restart_and_query(self) -> None:
        self.data_root = None
        with patch.dict(os.environ, {"JARVIS_HOME": str(self.folder / "product-home")}):
            self.test_actual_cli_fake_http_reuses_saved_session_and_fd_zero()

    def test_legacy_root_actual_cli_restart_and_query(self) -> None:
        # Historical RUNS fixture migrated to a dedicated product root/config.
        self.data_root = self.folder / "migrated-product-fixture"
        self.test_actual_cli_fake_http_reuses_saved_session_and_fd_zero()

    def test_cli_unknown_key_argument_is_not_echoed(self) -> None:
        process = subprocess.run(
            [str(ENTRY.parents[1] / ".venv/bin/python"), "-B", str(ENTRY), "--api-key", FAKE_KEY],
            capture_output=True,
            text=True,
        )
        self.assertEqual(process.returncode, 1)
        self.assertNotIn(FAKE_KEY, process.stdout + process.stderr)

    def test_child_failures_and_secret_output_are_suppressed(self) -> None:
        root = launcher.prepare_root(self.folder / ("data-" + uuid.uuid4().hex))
        try:
            stub = self.folder / "stub.py"
            for source in (
                'print("not-json")',
                'print(\'{"ok":false,"error_type":"Failure"}\')',
                'print(\'{"ok":true,"text":"ok","session_id":"s"}\'); raise SystemExit(3)',
                f"print({FAKE_KEY!r})",
                f"print('{json.dumps({'ok': True, 'text': FAKE_KEY, 'session_id': 's'})}')",
            ):
                stub.write_text(source)
                with (
                    patch.object(
                        launcher.chat.engine, "PYTHON", ENTRY.parents[1] / ".venv/bin/python"
                    ),
                    patch.object(launcher, "__file__", str(stub.with_name("chat_launcher.py"))),
                ):
                    stub.rename(stub.with_name("chat_entry.py"))
                    with self.assertRaises(launcher.LauncherError) as caught:
                        launcher.launch(config(8000), FAKE_KEY, "test", root, None, test_port=8000)
                    self.assertNotIn(FAKE_KEY, str(caught.exception))
                    stub.with_name("chat_entry.py").rename(stub)
            self.assertFalse((root / "launcher-session.json").exists())
        finally:
            import shutil

            shutil.rmtree(root)

    def test_attempt_bad_json_after_send_blocks_second_call(self) -> None:
        import shutil

        root = launcher.prepare_root(self.folder / ("data-" + uuid.uuid4().hex))
        counter = root / "simulated-send-counter"
        stub = self.folder / "chat_entry.py"
        stub.write_text(
            f"from pathlib import Path\np=Path({str(counter)!r})\n"
            "with p.open('a') as f: f.write('sent\\n')\nprint('broken JSON')\n"
        )
        try:
            with patch.object(launcher, "__file__", str(self.folder / "chat_launcher.py")):
                for _ in range(2):
                    with self.assertRaises(launcher.LauncherError):
                        launcher.launch(
                            config(8000),
                            FAKE_KEY,
                            "sensitive prompt",
                            root,
                            None,
                            test_port=8000,
                            attempt_id="bad-json",
                        )
            self.assertEqual(counter.read_text().splitlines(), ["sent"])
            record = launcher.query_attempt(root, "bad-json")
            self.assertEqual(record["state"], "unknown")
            self.assertNotIn("sensitive prompt", json.dumps(record))
            self.assertNotIn(FAKE_KEY, json.dumps(record))
        finally:
            shutil.rmtree(root)

    def test_attempt_persistence_failures_never_start_child(self) -> None:
        import shutil

        for target in ("fsync-file", "fsync-parent", "atomic_json"):
            root = launcher.prepare_root(self.folder / ("data-" + uuid.uuid4().hex))
            try:
                owner = launcher.os if target.startswith("fsync") else launcher
                operation = "fsync" if target.startswith("fsync") else target
                with (
                    patch.object(
                        owner,
                        operation,
                        side_effect=(
                            [None] * (1 if target == "fsync-file" else 2)
                            + [OSError("simulated disk fault")]
                        )
                        if target.startswith("fsync")
                        else OSError("simulated disk fault"),
                    ),
                    patch.object(launcher.subprocess, "Popen") as child,
                ):
                    with self.assertRaises(launcher.LauncherError):
                        launcher.launch(
                            config(8000),
                            FAKE_KEY,
                            "test",
                            root,
                            None,
                            test_port=8000,
                            attempt_id="disk-fault",
                        )
                    child.assert_not_called()
            finally:
                shutil.rmtree(root)

    def test_attempt_multiprocess_one_winner_and_crash_reentry(self) -> None:
        import shutil

        root = launcher.prepare_root(self.folder / ("data-" + uuid.uuid4().hex))
        counter = root / "simulated-send-counter"
        stub = self.folder / "chat_entry.py"
        stub.write_text(
            "import os,time\n"
            f"fd=os.open({str(counter)!r},os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600)\n"
            "os.write(fd,b'sent\\n');os.close(fd)\ntime.sleep(0.4)\nprint('broken JSON')\n"
        )
        driver = self.folder / "driver.py"
        driver.write_text(
            "import importlib.util,sys\n"
            f"s=importlib.util.spec_from_file_location('l',{str(ENTRY)!r})\n"
            "assert s and s.loader\nl=importlib.util.module_from_spec(s);s.loader.exec_module(l)\n"
            f"l.__file__={str(self.folder / 'chat_launcher.py')!r}\n"
            "try:\n"
            f" l.launch({config(8000)!r},{FAKE_KEY!r},'test',l.Path({str(root)!r}),None,"
            "test_port=8000,attempt_id=sys.argv[1])\n"
            "except l.LauncherError: pass\n"
        )
        processes: list[subprocess.Popen[str]] = []
        try:
            for _ in range(8):
                processes.append(
                    subprocess.Popen(
                        [str(ENTRY.parents[1] / ".venv/bin/python"), "-B", str(driver), "race"],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                )
            for process in processes:
                out, err = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, out + err)
            self.assertEqual(counter.read_text().splitlines(), ["sent"])
            self.assertEqual(launcher.query_attempt(root, "race")["state"], "unknown")
            # A hard launcher crash leaves the durable started marker authoritative.
            stub.write_text(
                "import os,signal\n"
                f"fd=os.open({str(counter)!r},os.O_WRONLY|os.O_APPEND)\n"
                "os.write(fd,b'sent\\n');os.close(fd)\n"
                "os.kill(os.getppid(),signal.SIGKILL)\n"
            )
            crashed = subprocess.run(
                [str(ENTRY.parents[1] / ".venv/bin/python"), "-B", str(driver), "crash"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(crashed.returncode, -signal.SIGKILL)
            self.assertEqual(counter.read_text().splitlines(), ["sent", "sent"])
            self.assertEqual(launcher.query_attempt(root, "crash")["state"], "started")
            with patch.object(launcher.subprocess, "Popen") as child:
                with self.assertRaises(launcher.LauncherError):
                    launcher.launch(
                        config(8000),
                        FAKE_KEY,
                        "test",
                        root,
                        None,
                        test_port=8000,
                        attempt_id="crash",
                    )
                child.assert_not_called()
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
            shutil.rmtree(root)

    def test_actual_http_db_failure_is_unknown_and_never_resent(self) -> None:
        import shutil
        import sqlite3

        count: list[int] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers["Content-Length"]))
                count.append(1)
                payload = json.dumps(
                    {
                        "id": "fake-db-failure",
                        "object": "chat.completion",
                        "created": 1,
                        "model": "fake-test-model",
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {"role": "assistant", "content": "FAKE_HTTP_OK"},
                            }
                        ],
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        root = launcher.prepare_root(self.folder / ("data-" + uuid.uuid4().hex))
        try:
            route_path = self.folder / "snapshot.json"
            snapshot = launcher.product.write_config(
                route_path, config(server.server_port), test_port=server.server_port
            )
            route = launcher.read_config(route_path, server.server_port)
            real_spawn = launcher.subprocess.Popen
            commands: list[list[str]] = []
            environments: list[dict[str, str]] = []

            def mutate_and_spawn(command: list[str], **kwargs: Any) -> subprocess.Popen[str]:
                commands.append(command)
                environments.append(kwargs["env"])
                launcher.product.write_config(
                    route_path,
                    {**route, "model": "changed-after-validation"},
                    expected_sha256=snapshot.sha256,
                    test_port=server.server_port,
                )
                return real_spawn(command, **kwargs)

            with patch.object(launcher.subprocess, "Popen", side_effect=mutate_and_spawn):
                first = launcher.launch(
                    route, FAKE_KEY, "baseline", root, None, test_port=server.server_port
                )
            self.assertEqual(first["config_sha256"], snapshot.sha256)
            self.assertNotIn(FAKE_KEY, json.dumps(commands) + json.dumps(environments))
            self.assertNotIn(str(route_path), json.dumps(commands))
            self.assertEqual(
                launcher.product.read_config(route_path, test_port=server.server_port).values[
                    "model"
                ],
                "changed-after-validation",
            )
            self.assertEqual(
                json.loads((root / "engine-home/config.yaml").read_text())["model"]["default"],
                "fake-test-model",
            )
            database = root / "engine-home/state.db"
            self.assertTrue(database.is_file())
            self.assertTrue((root / "memory.db").is_file())
            with sqlite3.connect(database.as_uri() + "?mode=rw", uri=True) as db:
                db.execute(
                    "CREATE TRIGGER reject_assistant BEFORE INSERT ON messages "
                    "WHEN NEW.role='assistant' BEGIN SELECT RAISE(ABORT,'fake fault'); END"
                )
            for _ in range(2):
                with self.assertRaises(launcher.LauncherError):
                    launcher.launch(
                        route,
                        FAKE_KEY,
                        "database fault",
                        root,
                        first["session_id"],
                        test_port=server.server_port,
                        attempt_id="db-fault",
                    )
            self.assertEqual(len(count), 2)  # baseline + exactly one failed local save
            self.assertEqual(launcher.query_attempt(root, "db-fault")["state"], "unknown")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            shutil.rmtree(root)

    def test_session_lock_blocks_another_attempt_before_send(self) -> None:
        import fcntl
        import shutil

        root = launcher.prepare_root(self.folder / ("data-" + uuid.uuid4().hex))
        fd = os.open(root / "launcher-session.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(launcher.subprocess, "Popen") as child:
                with self.assertRaises(launcher.LauncherError):
                    launcher.launch(
                        config(8000),
                        FAKE_KEY,
                        "test",
                        root,
                        None,
                        test_port=8000,
                        attempt_id="session-busy",
                    )
                child.assert_not_called()
        finally:
            os.close(fd)
            shutil.rmtree(root)

    def test_attempt_completed_query_and_fresh_ids_allow_identical_prompts(self) -> None:
        import shutil

        root = launcher.prepare_root(self.folder / ("data-" + uuid.uuid4().hex))
        try:
            with patch.object(
                launcher,
                "_launch_once",
                side_effect=[
                    {"ok": True, "text": "FAKE-RESULT", "session_id": "s"},
                    {"ok": True, "text": "FAKE-RESULT", "session_id": "s"},
                ],
            ) as send:
                first = launcher.launch(config(8000), FAKE_KEY, "same", root, None, test_port=8000)
                second = launcher.launch(config(8000), FAKE_KEY, "same", root, None, test_port=8000)
                self.assertNotEqual(first["attempt_id"], second["attempt_id"])
                self.assertEqual(send.call_count, 2)
                with self.assertRaises(launcher.LauncherError):
                    launcher.launch(
                        config(8000),
                        FAKE_KEY,
                        "same",
                        root,
                        None,
                        test_port=8000,
                        attempt_id=first["attempt_id"],
                    )
                self.assertEqual(send.call_count, 2)
                self.assertEqual(
                    launcher.query_attempt(root, first["attempt_id"])["state"], "completed"
                )
        finally:
            shutil.rmtree(root)

    def test_timeout_kills_child_and_grandchild_with_clean_environment(self) -> None:
        root = launcher.prepare_root(self.folder / ("data-" + uuid.uuid4().hex))
        pidfile = root / "pids.json"
        stub = self.folder / "timeout.py"
        interpreter = ENTRY.parents[1] / ".venv/bin/python"
        stub.write_text(
            "import os,json,subprocess,time\n"
            f"child=subprocess.Popen([{str(interpreter)!r},'-c','import time;time.sleep(30)'])\n"
            f"open({str(pidfile)!r},'w').write(json.dumps([os.getpid(),child.pid,dict(os.environ)]))\n"
            "time.sleep(30)\n"
        )
        try:
            with (
                patch.object(launcher.chat.engine, "PYTHON", interpreter),
                patch.object(launcher, "__file__", str(stub.with_name("chat_launcher.py"))),
                patch.dict(os.environ, {"OPENAI_API_KEY": "FAKE-parent-key", "PYTHONPATH": "/bad"}),
            ):
                stub.rename(stub.with_name("chat_entry.py"))
                with self.assertRaisesRegex(launcher.LauncherError, "超时"):
                    launcher.launch(
                        config(8000),
                        FAKE_KEY,
                        "test",
                        root,
                        None,
                        test_port=8000,
                        timeout=0.5,
                        attempt_id="timeout",
                    )
                self.assertEqual(launcher.query_attempt(root, "timeout")["state"], "unknown")
                with patch.object(launcher.subprocess, "Popen") as child:
                    with self.assertRaises(launcher.LauncherError):
                        launcher.launch(
                            config(8000),
                            FAKE_KEY,
                            "test",
                            root,
                            None,
                            test_port=8000,
                            attempt_id="timeout",
                        )
                    child.assert_not_called()
            pids = json.loads(pidfile.read_text())
            self.assertNotIn("OPENAI_API_KEY", pids[2])
            self.assertNotIn("PYTHONPATH", pids[2])
            self.assertEqual(pids[2]["HERMES_HOME"], str(root / "engine-home"))
            for pid in pids[:2]:
                for _ in range(30):
                    probe = subprocess.run(
                        ["/bin/ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True
                    )
                    if not probe.stdout.strip() or probe.stdout.strip().startswith("Z"):
                        break
                    time.sleep(0.05)
                else:
                    os.kill(pid, signal.SIGKILL)
                    self.fail("process group descendant survived")
        finally:
            import shutil

            shutil.rmtree(root)

    # -- F5 turn-trace recording hookup (no subprocess: unit-level) --------

    def test_consume_trace_capture_reads_and_deletes_valid_reference(self) -> None:
        root = launcher.prepare_root(self.folder / "consume-valid")
        directory = root / "turn-trace-raw"
        directory.mkdir(mode=0o700)
        reference = "ab" * 16
        path = directory / f"{reference}.json"
        path.write_text(json.dumps({"phase": "chat", "messages": []}))
        path.chmod(0o600)
        captured = launcher._consume_trace_capture(root, reference)
        self.assertEqual(captured, {"phase": "chat", "messages": []})
        self.assertFalse(path.exists())

    def test_consume_trace_capture_handles_missing_or_invalid_reference(self) -> None:
        root = launcher.prepare_root(self.folder / "consume-invalid")
        self.assertIsNone(launcher._consume_trace_capture(root, None))
        self.assertIsNone(launcher._consume_trace_capture(root, "not-hex!!"))
        self.assertIsNone(launcher._consume_trace_capture(root, "ab" * 16))

    def test_record_turn_traces_never_raises_when_backend_fails(self) -> None:
        root = launcher.prepare_root(self.folder / "record-hook-failure")
        result: dict[str, Any] = {"ok": True, "trace_ref": "ab" * 16, "trace_extraction_ref": None}
        with patch.object(launcher.turn_trace, "record", side_effect=RuntimeError("boom")):
            launcher._record_turn_traces(
                root,
                result,
                FAKE_KEY,
                attempt_id="x",
                route_id=None,
                persona_mode="chat",
                source_channel="web",
            )
        # Never raised, and the opaque ref fields are still popped either way.
        self.assertNotIn("trace_ref", result)
        self.assertNotIn("trace_extraction_ref", result)

    def test_record_turn_traces_persists_under_attempt_id_and_cleans_raw_file(self) -> None:
        root = launcher.prepare_root(self.folder / "record-hook-success")
        directory = root / "turn-trace-raw"
        directory.mkdir(mode=0o700)
        reference = "cd" * 16
        raw = directory / f"{reference}.json"
        raw.write_text(
            json.dumps(
                {
                    "phase": "chat",
                    "messages": [{"role": "user", "content": "hi"}],
                    "response_text": "hello",
                    "model_request_state": "response_received",
                }
            )
        )
        raw.chmod(0o600)
        result: dict[str, Any] = {"ok": True, "trace_ref": reference}
        # Need "on" mode to verify full content recording
        with patch.dict(os.environ, {launcher.turn_trace.ENV_MODE: "on"}):
            launcher._record_turn_traces(
                root,
                result,
                FAKE_KEY,
                attempt_id="trace-attempt",
                route_id="primary",
                persona_mode="chat",
                source_channel="web",
            )
        self.assertNotIn("trace_ref", result)
        entries = launcher.turn_trace.get_detail(root, "trace-attempt")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["route_id"], "primary")
        self.assertEqual(entries[0]["messages"][0]["content"], "hi")
        self.assertFalse(raw.exists())

    def test_record_turn_traces_drops_record_containing_the_live_key(self) -> None:
        root = launcher.prepare_root(self.folder / "record-hook-secret")
        # This test needs "on" mode to verify credential dropping behavior
        with patch.dict(os.environ, {launcher.turn_trace.ENV_MODE: "on"}):
            directory = root / "turn-trace-raw"
            directory.mkdir(mode=0o700)
            reference = "ef" * 16
            raw = directory / f"{reference}.json"
            raw.write_text(json.dumps({"phase": "chat", "response_text": f"leaked {FAKE_KEY} here"}))
            raw.chmod(0o600)
            result: dict[str, Any] = {"ok": True, "trace_ref": reference}
            launcher._record_turn_traces(
                root,
                result,
                FAKE_KEY,
                attempt_id="trace-secret",
                route_id=None,
                persona_mode="chat",
                source_channel="web",
            )
            self.assertEqual(launcher.turn_trace.get_detail(root, "trace-secret"), [])

    def test_semantic_prefetch_is_skipped_for_inner_persona(self) -> None:
        root = launcher.prepare_root(self.folder / "prefetch-inner")
        with patch.object(launcher.semantic_memory, "prefetch_for") as prefetch:
            launcher._prefetch_semantic_hits(root, "hello", "inner")
        prefetch.assert_not_called()

    def test_semantic_prefetch_failure_never_blocks_the_turn(self) -> None:
        root = launcher.prepare_root(self.folder / "prefetch-broken")
        with patch.object(
            launcher.semantic_memory, "prefetch_for", side_effect=RuntimeError("boom")
        ):
            launcher._prefetch_semantic_hits(root, "hello", "chat")

    def test_semantic_prefetch_runs_for_chat_before_dispatch(self) -> None:
        root = launcher.prepare_root(self.folder / "prefetch-chat")
        with patch.object(
            launcher.semantic_memory, "prefetch_for", return_value={"status": "skipped"}
        ) as prefetch:
            launcher._prefetch_semantic_hits(root, "hello", "chat")
        prefetch.assert_called_once_with(root, "hello")

    # -- Mutation tests for turn-trace integration --

    def test_record_turn_traces_called_in_shadow_mode(self) -> None:
        """Mutation test: if shadow mode recording is removed, this fails.

        _record_turn_traces should be called regardless of turn_trace mode,
        but it should pass the data to turn_trace.record which handles
        the mode logic (shadow drops content).
        """
        root = launcher.prepare_root(self.folder / "record-shadow")
        directory = root / "turn-trace-raw"
        directory.mkdir(mode=0o700)
        reference = "ab" * 16
        raw = directory / f"{reference}.json"
        raw.write_text(json.dumps({
            "phase": "chat",
            "messages": [{"role": "user", "content": "hi"}],
            "response_text": "hello",
            "model_request_state": "response_received",
        }))
        raw.chmod(0o600)
        result: dict[str, Any] = {"ok": True, "trace_ref": reference}
        with patch.dict(os.environ, {launcher.turn_trace.ENV_MODE: "shadow"}):
            launcher._record_turn_traces(
                root,
                result,
                FAKE_KEY,
                attempt_id="trace-shadow",
                route_id="primary",
                persona_mode="chat",
                source_channel="web",
            )
        # Should not raise
        self.assertNotIn("trace_ref", result)
        # In shadow mode, detail should have metrics but no content
        entries = launcher.turn_trace.get_detail(root, "trace-shadow")
        self.assertEqual(len(entries), 1)
        self.assertIn("message_count", entries[0])
        self.assertNotIn("messages", entries[0])
        self.assertNotIn("response_text", entries[0])

    def test_sweep_stale_trace_captures_on_launch_completion(self) -> None:
        """Mutation test: if finally block sweep is removed, this fails.

        launch() should call _sweep_stale_trace_captures in its finally block
        to clean up orphaned raw capture files from hard child failures.
        """
        root = launcher.prepare_root(self.folder / "sweep-finally")
        directory = root / "turn-trace-raw"
        directory.mkdir(mode=0o700)
        # Create a stale file (old mtime)
        stale = directory / "stale.json"
        stale.write_text('{"phase": "chat"}')
        stale.chmod(0o600)
        # Set mtime to be old enough to be swept
        import time
        old_time = time.time() - 700  # older than _TRACE_STALE_SECONDS (600)
        import os
        os.utime(stale, (old_time, old_time))

        with patch.object(launcher, "_launch_once", return_value={"ok": True, "text": "ok", "session_id": "s"}):
            with patch.object(launcher, "_sweep_stale_trace_captures") as sweep_mock:
                launcher.launch(config(8000), FAKE_KEY, "test", root, None, test_port=8000, attempt_id="sweep-test")
                # sweep should have been called in finally block
                sweep_mock.assert_called_once_with(root)

    def test_shadow_mode_child_writes_metrics_but_never_the_content(self) -> None:
        """Mutation guard: shadow must hand the parent metrics and no owner text.

        ``chat_launcher`` sends ``turn_trace_mode`` inside the request because the
        child inherits no product environment; the child's captures then carry
        counts and timings only.
        """
        import json as _json
        import tempfile
        from pathlib import Path

        from chat_entry import write_trace_capture

        secret = "OWNER-PRIVATE-SHADOW-ZZ94"
        with tempfile.TemporaryDirectory(prefix="jarvis-shadow-child-", dir=Path.home()) as folder:
            root = Path(folder)
            root.chmod(0o700)
            reference = write_trace_capture(
                root,
                "chat",
                {
                    "messages": [{"role": "user", "content": secret}],
                    "response_text": secret,
                    "usage": {"total_tokens": 3},
                    "turn_trace_mode": "shadow",
                },
            )
            self.assertIsNotNone(reference)
            path = root / "turn-trace-raw" / f"{reference}.json"
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(secret, text)
            body = _json.loads(text)
            self.assertEqual(body["message_count"], 1)
            self.assertEqual(body["usage"], {"total_tokens": 3})
            self.assertNotIn("messages", body)


class ChildDiagnosisTests(unittest.TestCase):
    """A total launcher failure must say *why* without quoting the child.

    Incident 20261028-101755: six launcher_unknown lines read only
    "引擎对话失败；诊断内容已抑制。", so neither a local sqlite failure nor a
    provider timeout could be told apart without re-running the turn. The
    child already classifies its own failure (error_type / model_request_state);
    this test pins that a small, value-validated subset of that classification
    reaches LauncherError while arbitrary child text still never does.
    """

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(dir=Path.home(), prefix=".jarvis-diagnosis-test-")
        self.folder = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_failure_classification_reaches_launcher_error_without_child_text(self) -> None:
        import shutil
        import sys

        root = launcher.prepare_root(self.folder / ("data-" + uuid.uuid4().hex))
        stub = self.folder / "chat_entry.py"
        stub.write_text(
            "import json\n"
            "print(json.dumps({'ok': False, 'error_type': 'OperationalError',\n"
            "  'model_request_state': 'not_started', 'provider_status': 529,\n"
            "  'provider_error_code': '<script>alert(1)</script>',\n"
            "  'detail': 'sensitive child text'}))\n"
        )
        try:
            with (
                patch.object(launcher, "__file__", str(self.folder / "chat_launcher.py")),
                patch.object(launcher.chat.engine, "PYTHON", Path(sys.executable)),
            ):
                with self.assertRaises(launcher.LauncherError) as caught:
                    launcher._launch_once(
                        config(8000), FAKE_KEY, "test", root, None, test_port=8000,
                        bootstrap=(
                            "import runpy,sys\n"
                            "entry=sys.argv[1]\n"
                            "sys.argv=[entry,*sys.argv[2:]]\n"
                            "runpy.run_path(entry,run_name='__main__')\n"
                        ),
                    )
        finally:
            shutil.rmtree(root)
        message = str(caught.exception)
        self.assertIn("error_type=OperationalError", message)
        self.assertIn("model_request_state=not_started", message)
        self.assertIn("provider_status=529", message)
        self.assertNotIn("<script>", message)
        self.assertNotIn("sensitive child text", message)


class FailureFrameForensicsTests(unittest.TestCase):
    """Incident 20261114-0730: hours of error_type=RuntimeError with no line.

    The child already reports error_frames; these tests pin that a sanitised
    subset reaches both the LauncherError message (``where=``) and a private
    on-disk record, and that no child text, prompt or key rides along.
    """

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(dir=Path.home(), prefix=".jarvis-frames-test-")
        self.folder = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _run_stub(self, body: str, attempt_id: str | None) -> tuple[str, Path]:
        import sys

        root = launcher.prepare_root(self.folder / ("data-" + uuid.uuid4().hex))
        stub = self.folder / "chat_entry.py"
        stub.write_text(body)
        try:
            with (
                patch.object(launcher, "__file__", str(self.folder / "chat_launcher.py")),
                patch.object(launcher.chat.engine, "PYTHON", Path(sys.executable)),
            ):
                with self.assertRaises(launcher.LauncherError) as caught:
                    launcher._launch_once(
                        config(8000), FAKE_KEY, "test", root, None, test_port=8000,
                        attempt_id=attempt_id,
                        bootstrap=(
                            "import runpy,sys\n"
                            "entry=sys.argv[1]\n"
                            "sys.argv=[entry,*sys.argv[2:]]\n"
                            "runpy.run_path(entry,run_name='__main__')\n"
                        ),
                    )
        finally:
            pass  # self.temp owns the root; the records must survive for assertions
        return str(caught.exception), root / launcher_diagnostics.DIAGNOSTICS_DIR_NAME

    def test_frames_reach_message_and_private_record(self) -> None:
        import launcher_diagnostics

        # Emulate a child that classified its own failure before printing.
        body = (
            "import json, sys\n"
            "print(json.dumps({'ok': False, 'error_type': 'RuntimeError',\n"
            "  'error_frames': [{'file': '/Users/secret/place/chat_entry.py',\n"
            "     'line': 1261, 'function': 'main'}],\n"
            "  'error': 'sensitive child text', 'text': 'PROMPT_AND_KEY_MUST_NOT_LEAK'}))\n"
        )
        message, directory = self._run_stub(body, "attempt-frames-1")
        self.assertIn("error_type=RuntimeError", message)
        self.assertIn("where=chat_entry.py:1261", message)
        self.assertNotIn("sensitive child text", message)
        self.assertNotIn("/Users/secret", message)
        record = json.loads((directory / "attempt-frames-1.json").read_text("utf-8"))
        self.assertEqual(
            record["error_frames"],
            [{"file": "chat_entry.py", "line": 1261, "function": "main", "verified": True}],
        )
        blob = json.dumps(record)
        self.assertNotIn("sensitive child text", blob)
        self.assertNotIn("PROMPT_AND_KEY_MUST_NOT_LEAK", blob)
        self.assertNotIn(FAKE_KEY, blob)

    def test_anonymous_attempt_still_records(self) -> None:
        import launcher_diagnostics

        body = (
            "import json\n"
            "print(json.dumps({'ok': False, 'error_type': 'ValueError',\n"
            "  'error_frames': [{'file': 'a/b/chat_entry.py', 'line': 7, 'function': 'main'}]}))\n"
        )
        message, directory = self._run_stub(body, None)
        self.assertIn("where=chat_entry.py:7", message)
        names = [p.name for p in directory.glob("anonymous-*.json")]
        self.assertEqual(len(names), 1)

    def _assert_isolated(self, target: str) -> None:
        """r1 finding 4: a diagnostics bug must not replace the classification."""

        body = (
            "import json\n"
            "print(json.dumps({'ok': False, 'error_type': 'RuntimeError',\n"
            "  'error_frames': [{'file': '/a/b/chat_entry.py', 'line': 1261, 'function': 'main'}]}))\n"
        )
        with patch.object(launcher_diagnostics, target, side_effect=RuntimeError("diagnostics boom")):
            with self.assertLogs(launcher_diagnostics._LOG, level="WARNING"):
                message, _ = self._run_stub(body, "attempt-isolated")
        self.assertIn("error_type=RuntimeError", message)
        self.assertIn("诊断内容已抑制", message)

    def test_sanitizer_failure_keeps_classification(self) -> None:
        self._assert_isolated("sanitized_frames")

    def test_writer_failure_keeps_classification(self) -> None:
        self._assert_isolated("record")

    def test_describe_failure_keeps_classification(self) -> None:
        self._assert_isolated("describe_where")

    def test_broken_log_handler_keeps_classification(self) -> None:
        """r3 finding 1: warn() itself may throw; the LauncherError must survive."""

        body = (
            "import json\n"
            "print(json.dumps({'ok': False, 'error_type': 'RuntimeError',\n"
            "  'error_frames': [{'file': '/a/b/chat_entry.py', 'line': 1261, 'function': 'main'}]}))\n"
        )
        with (
            patch.object(launcher_diagnostics, "record", side_effect=RuntimeError("hook boom")),
            patch.object(launcher._LOG, "warning", side_effect=OSError("handler boom")),
        ):
            message, _ = self._run_stub(body, "attempt-deaf-logger")
        self.assertIn("error_type=RuntimeError", message)
        self.assertNotIn("hook boom", message)
        self.assertNotIn("handler boom", message)

    def test_package_import_also_binds_diagnostics(self) -> None:
        """r4 finding 1: package mode must expose the hooks, not just script mode."""

        import subprocess
        import sys

        parent = Path(launcher.__file__).resolve().parent.parent
        probe = (
            "import sys; sys.path.insert(0, %r);"
            "import packaging.chat_launcher as m;"
            "assert m.launcher_diagnostics is not None, 'diagnostics not bound';"
            "assert callable(m._failure_where); print('ok')"
        ) % str(parent)
        done = subprocess.run([sys.executable, "-B", "-c", probe], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        self.assertIn("ok", done.stdout)

    def test_anonymous_ids_carry_sub_second_precision(self) -> None:
        """r6 finding 1: a seconds-resolution id would overwrite forensic records."""

        _, directory = self._run_stub(
            "import json\nprint(json.dumps({'ok': False, 'error_type': 'A',"
            " 'error_frames': [{'file': 'chat_entry.py', 'line': 1, 'function': 'main'}]}))\n",
            None,
        )
        names = [p.name for p in directory.glob("anonymous-*.json")]
        self.assertEqual(len(names), 1, names)
        digits = names[0][len("anonymous-"):-len(".json")]
        self.assertTrue(digits.isdigit(), digits)
        self.assertGreaterEqual(len(digits), 18, "anonymous id must be nanosecond precision")

    def test_non_string_where_cannot_break_the_error(self) -> None:
        """r7-1: a truthy non-string whose __format__ raises must not escape."""

        class Exploding:
            def __bool__(self) -> bool:
                return True

            def __format__(self, spec: str) -> str:
                raise RuntimeError("format boom")

            def __str__(self) -> str:
                raise RuntimeError("str boom")

        body = (
            "import json\n"
            "print(json.dumps({'ok': False, 'error_type': 'RuntimeError',\n"
            "  'error_frames': [{'file': 'chat_entry.py', 'line': 1, 'function': 'main'}]}))\n"
        )
        with patch.object(launcher, "_failure_where", return_value=Exploding()):
            message, _ = self._run_stub(body, "attempt-exploding-where")
        self.assertIn("error_type=RuntimeError", message)
        self.assertNotIn("where=", message)

    def test_missing_frames_keep_old_message_shape(self) -> None:
        body = (
            "import json\n"
            "print(json.dumps({'ok': False, 'error_type': 'OperationalError'}))\n"
        )
        message, directory = self._run_stub(body, "attempt-no-frames")
        self.assertIn("error_type=OperationalError", message)
        self.assertNotIn("where=", message)
        self.assertEqual(list(directory.glob("*.json"))[0].name, "attempt-no-frames.json")


class WarmExchangeContractTests(unittest.TestCase):
    """The two halves must meet: a classified failure survives _warm_exchange.

    test_chat_entry pins that warm_engine now echoes the request id; this pins
    the other side -- that chat_launcher._warm_exchange accepts exactly that
    envelope and hands the child's error_type on, while still rejecting any
    frame whose id or key set does not match. Together they cover incident
    20261028-101755 10:13:15 without loosening the launcher's strict check.
    """

    class _FakeChild:
        def __init__(self, mutate: Any) -> None:
            self.process = None
            self.fingerprint: object = None
            self.close_count = 0
            self.mutate = mutate

        def exchange(self, payload: bytes, timeout: float, key: str, on_fragment: Any = None) -> Any:
            frame = json.loads(payload.decode("utf-8"))
            reply = {
                "version": launcher.chat.WARM_PROTOCOL_VERSION,
                "id": frame["id"],
                "result": {"ok": False, "error_type": "OperationalError",
                           "model_request_state": "not_started"},
            }
            return self.mutate(reply)

        def close(self) -> None:
            self.close_count += 1

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(dir=Path.home(), prefix=".jarvis-warm-contract-")
        self.root = launcher.prepare_root(Path(self.temp.name) / ("data-" + uuid.uuid4().hex))
        self.binding = launcher.checked_binding(config(8000), self.root, 8000)

    def tearDown(self) -> None:
        with launcher._POOL_LOCK:
            launcher._WARM_POOL.clear()
        self.temp.cleanup()

    def _run(self, mutate: Any) -> tuple[str, Any]:
        fake = self._FakeChild(mutate)
        with patch.object(launcher, "_WarmChild", lambda *args, **kwargs: fake):
            try:
                raw = launcher._warm_exchange(
                    ["engine"], b"blob", self.binding, self.root, FAKE_KEY,
                    {"prompt": "hi"}, 5.0,
                )
            finally:
                with launcher._POOL_LOCK:
                    launcher._WARM_POOL.clear()
        return raw, fake

    def test_classified_failure_passes_the_strict_envelope_check(self) -> None:
        raw, fake = self._run(lambda reply: {**reply, "result": {**reply["result"], "ok": False}})
        result = json.loads(raw)
        self.assertEqual(result["error_type"], "OperationalError")
        self.assertEqual(result["model_request_state"], "not_started")
        self.assertEqual(fake.close_count, 0)

    def test_wrong_id_is_still_rejected(self) -> None:
        with self.assertRaises(launcher.LauncherError) as caught:
            self._run(lambda reply: {**reply, "id": "0" * 32})
        self.assertIn("热引擎回包无效", str(caught.exception))

    def test_extra_key_is_still_rejected(self) -> None:
        with self.assertRaises(launcher.LauncherError):
            self._run(lambda reply: {**reply, "text": "child said this"})

    def test_envelope_without_id_is_rejected_as_the_old_warm_engine_was(self) -> None:
        def strip_id(reply: dict[str, Any]) -> dict[str, Any]:
            return {"version": reply["version"], "result": reply["result"]}

        with self.assertRaises(launcher.LauncherError) as caught:
            self._run(strip_id)
        self.assertIn("热引擎回包无效", str(caught.exception))


class JudgeBackfillTests(unittest.TestCase):
    """judge 迟到时只追加一行回填，绝不把调用方按在关键路径上等它。

    真实 ``_launch_once`` + 真实 ``turn_trace`` 落盘，只把引擎子进程换成瞬时
    返回（并交回一个真实存在的 raw capture 引用）的假进程、把分类打到本机
    假 HTTP 上。这样「先写本轮行 → judge 结果再追加一行」的顺序是被真正
    执行过的，而不是被断言 mock 调用次数。
    """

    PROMPT = "谢谢你啦"  # 规则层判不出，必须走模型

    class _Binding:
        version = 1
        config_sha256 = "0" * 64
        data_root = "/tmp"
        data_root_sha256 = "0" * 64
        binding_sha256 = "0" * 64
        values: dict[str, Any] = {}

    def setUp(self) -> None:
        from http.server import ThreadingHTTPServer

        self.temp = tempfile.TemporaryDirectory(dir=Path.home(), prefix=".jarvis-judge-bf-")
        self.root = Path(self.temp.name) / "data"
        self.root.mkdir()
        self.verdict: dict[str, Any] | None = {"kind": "new_task", "confidence": 0.75,
                                               "source": "model"}
        self.raise_judge = False
        self.delay = 0.0
        self.raw_content: str | None = None
        self.requests = 0
        test = self

        class Provider(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                test.requests += 1
                time.sleep(test.delay)
                content = test.raw_content or json.dumps(
                    test.verdict or {"kind": "chat", "confidence": 0.5, "source": "model"}
                )
                payload = json.dumps({
                    "id": "fake-judge", "object": "chat.completion", "created": 1,
                    "model": "fake-test-model",
                    "choices": [{"index": 0, "finish_reason": "stop",
                                 "message": {"role": "assistant", "content": content}}],
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.config = config(self.server.server_port)
        self._Binding.values = {
            "base_url": self.config["base_url"], "model": self.config["model"],
            "provider": self.config["provider"], "api_mode": self.config["api_mode"],
            "context_length": self.config["context_length"],
        }

        saved_judge = launcher.turn_judge
        self.addCleanup(setattr, launcher, "turn_judge", saved_judge)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.temp.cleanup)
        for target, name, value in (
            (launcher, "checked_binding", lambda config, root, test_port: self._Binding()),
            (launcher, "binding_summary", lambda binding: {}),
            (launcher, "_prefetch_semantic_hits", lambda *a, **k: None),
            (launcher, "_deploy_media_plugins", lambda root: 0),
            (launcher.chat, "validate_route", lambda *a, **k: None),
            (launcher.chat.engine, "environment", lambda root: dict(os.environ)),
            (launcher.chat.home, "protected_paths", lambda root: []),
            (launcher.subprocess, "Popen", self._fake_process),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    # ---- 假引擎：瞬时返回，但交回一个真的 raw capture 引用 ----
    def _fake_process(self, *args: Any, **kwargs: Any) -> Any:
        test = self

        class Process:
            returncode = 0
            pid = 999999
            stdout = None
            stderr = None

            def communicate(self, input: Any = None, timeout: Any = None) -> tuple[str, str]:
                reference = uuid.uuid4().hex
                capture = self.capture_path(reference)
                capture.parent.mkdir(parents=True, exist_ok=True)
                capture.write_text(json.dumps({
                    "phase": "chat", "provider": "custom", "model": "fake-test-model",
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                    "timings_ms": {"total": 1.0},
                }, ensure_ascii=False), "utf-8")
                return json.dumps({"ok": True, "text": "hello", "session_id": "sess-1",
                                   "trace_ref": reference}), ""

            def capture_path(self, reference: str) -> Path:
                return test.root / "turn-trace-raw" / f"{reference}.json"

            def wait(self, timeout: Any = None) -> int:
                return 0

            def poll(self) -> int:
                return 0

            def kill(self) -> None:
                pass

            def terminate(self) -> None:
                pass

        return Process()

    # ---- 判词来源 ----
    def _install_judge(self) -> None:
        """用真实 turn_judge 打假 HTTP；可按需让它抛异常。"""
        real = launcher.turn_judge
        test = self

        class Judge:
            def judge_for_trace(self, prompt: str, route: dict[str, Any]) -> dict[str, Any]:
                if test.raise_judge:
                    raise RuntimeError("fixture judge failure")
                return real.judge_for_trace(prompt, route)

        launcher.turn_judge = Judge()

    # ---- trace 读取 ----
    def _rows(self) -> list[dict[str, Any]]:
        path = self.root / "turn-traces" / "current.jsonl"
        if not path.exists():
            return []
        rows: list[dict[str, Any]] = []
        for line in path.read_text("utf-8").splitlines():
            line = line.strip()
            if line:
                rows.append(json.loads(line))
        return rows

    def _rows_for(self, attempt_id: str) -> list[dict[str, Any]]:
        return [row for row in self._rows() if row.get("attempt_id") == attempt_id]

    def _wait_backfill(self, attempt_id: str, timeout: float) -> list[dict[str, Any]]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            rows = [r for r in self._rows_for(attempt_id)
                    if r.get("record_kind") == "judge_backfill"]
            if rows:
                return rows
            time.sleep(0.02)
        return []

    def test_late_judge_lands_as_a_second_line_and_never_waits_on_the_call(self) -> None:
        self._install_judge()
        self.delay = 1.0
        started = time.monotonic()
        result = launcher._launch_once(
            self.config, FAKE_KEY, self.PROMPT, self.root, None, attempt_id="bf-1"
        )
        call_ms = (time.monotonic() - started) * 1000.0
        # 调用方在分类返回之前就拿到结果：1s 的分类不得再出现在时延里
        self.assertEqual(result["text"], "hello")
        self.assertLess(call_ms, 800.0)
        first = self._rows_for("bf-1")
        self.assertEqual(len(first), 1, first)
        self.assertIsNone(first[0].get("record_kind"))
        self.assertNotIn("judge", first[0])
        backfills = self._wait_backfill("bf-1", timeout=5.0)
        self.assertEqual(len(backfills), 1, backfills)
        rows = self._rows_for("bf-1")
        self.assertEqual(len(rows), 2, rows)
        self.assertEqual(rows[0], first[0], "回填不得改写本轮已有的行")
        self.assertEqual(rows[1]["record_kind"], "judge_backfill")
        self.assertEqual(rows[1]["phase"], "judge")
        self.assertEqual(rows[1]["judge"]["kind"], "new_task")
        self.assertGreaterEqual(rows[1]["elapsed_ms"], 900.0)
        self.assertEqual(rows[1]["source_channel"], "web")
        # 回填行不是一次模型调用：列表里仍只有一轮
        summaries = launcher.turn_trace.list_summaries(self.root)
        self.assertEqual([item["attempt_id"] for item in summaries], ["bf-1"])

    def test_hung_judge_leaves_the_original_row_and_no_backfill(self) -> None:
        self._install_judge()
        self.delay = 30.0
        started = time.monotonic()
        result = launcher._launch_once(
            self.config, FAKE_KEY, self.PROMPT, self.root, None, attempt_id="bf-hang"
        )
        self.assertEqual(result["text"], "hello")
        self.assertLess((time.monotonic() - started) * 1000.0, 1000.0)
        rows = self._rows_for("bf-hang")
        self.assertEqual(len(rows), 1, rows)
        self.assertNotIn("judge", rows[0])
        # judge 仍在飞：不会有回填，本轮结果与 trace 都已定型
        self.assertEqual(self._wait_backfill("bf-hang", timeout=1.0), [])
        self.assertEqual(len(self._rows_for("bf-hang")), 1)

    def test_failing_judge_writes_no_backfill_at_all(self) -> None:
        self._install_judge()
        self.raise_judge = True
        result = launcher._launch_once(
            self.config, FAKE_KEY, self.PROMPT, self.root, None, attempt_id="bf-raise"
        )
        self.assertEqual(result["text"], "hello")
        time.sleep(0.3)
        rows = self._rows_for("bf-raise")
        self.assertEqual(len(rows), 1, rows)
        self.assertNotIn("judge", rows[0])

    def test_fallback_verdict_is_not_recorded_as_a_judgement(self) -> None:
        """分类失败回落 chat 不是判定：不写回填行，也不留幻影 judge。"""
        self._install_judge()
        self.delay = 0.0
        self.raw_content = "不是 JSON，模型没有给出可解析的分类"
        result = launcher._launch_once(
            self.config, FAKE_KEY, self.PROMPT, self.root, None, attempt_id="bf-fallback"
        )
        self.assertEqual(result["text"], "hello")
        time.sleep(0.5)
        self.assertEqual(len(self._rows_for("bf-fallback")), 1)

    def test_judge_threads_do_not_pile_up_across_turns(self) -> None:
        self._install_judge()
        self.delay = 0.05
        before = threading.active_count()
        for index in range(5):
            launcher._launch_once(
                self.config, FAKE_KEY, self.PROMPT, self.root, None,
                attempt_id=f"bf-threads-{index}",
            )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and threading.active_count() > before:
            time.sleep(0.02)
        self.assertEqual(threading.active_count(), before)
        for index in range(5):
            self.assertEqual(len(self._wait_backfill(f"bf-threads-{index}", 2.0)), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
