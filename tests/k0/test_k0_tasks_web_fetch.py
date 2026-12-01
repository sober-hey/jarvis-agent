"""``web.fetch`` positive and negative controls.

Positive: an allowlisted document is written inside the job's private directory
together with its provenance metadata, the provider is recorded, and an explicit
``accept`` list narrows what is acceptable.

Negative: network must be declared; SSRF guard refuses loopback, private,
link-local and metadata addresses (checked directly against the guard, since a
local test server would itself be a non-public target); a content type outside
the allowlist is refused; a body above the output ceiling is refused instead of
truncated; a non-2xx status fails without an effect; a ``dest`` that escapes the
workspace is refused at submit time; and a repeated job id neither fetches twice
nor accepts a different payload.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import sqlite3
import tempfile
import unittest

from jarvis.k0.tasks import TaskRunner
from jarvis.k0.tasks.errors import TaskFailure, TaskRejected
from jarvis.k0.tasks.handlers import web_fetch


def job_id(suffix: str) -> str:
    return f"k0t-fetch-{suffix}"[:64]


class FakeFetcher:
    """Stand-in for :class:`HttpFetcher`: no sockets, scripted answers."""

    name = "fake"

    def __init__(
        self,
        *,
        body: bytes = b"# hi\n",
        content_type: str = "text/markdown",
        status: int = 200,
        final_url: str | None = None,
        error: Exception | None = None,
        honour_ceiling: bool = True,
    ):
        self.body = body
        self.content_type = content_type
        self.status = status
        self.final_url = final_url
        self.error = error
        self.honour_ceiling = honour_ceiling
        self.calls: list[tuple[str, int]] = []

    def fetch(self, url: str, *, max_bytes: int, timeout_s: float = 20.0) -> web_fetch.FetchResult:
        self.calls.append((url, max_bytes))
        if self.error is not None:
            raise self.error
        if self.honour_ceiling and len(self.body) > max_bytes:
            raise TaskFailure(
                "output_too_large",
                f"body {len(self.body)} > {max_bytes}",
                effect_applied=False,
            )
        return web_fetch.FetchResult(
            url=url,
            final_url=self.final_url or url,
            status=self.status,
            content_type=self.content_type,
            body=self.body,
            provider="fake",
        )


class WebFetchTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.fetcher = FakeFetcher()
        self.runner = TaskRunner(self.root, fetcher=self.fetcher)
        self.outputs = self.root / "workspace" / "shadow"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # -- helpers -------------------------------------------------------
    def submit(self, *, params: dict, suffix: str = "a", **extra) -> dict:
        payload = {
            "job_id": job_id(suffix),
            "kind": "web.fetch",
            "params": params,
            "origin": {"actor": "test", "turn_id": f"turn-{suffix}"},
        }
        payload.update(extra)
        return self.runner.submit(payload, actor="test")

    def run_fetch(self, *, params: dict, suffix: str = "a", **extra) -> dict:
        view = self.submit(params=params, suffix=suffix, **extra)
        self.assertEqual(view["state"], "PENDING", view)
        return self.runner.run(job_id(suffix), actor="test")

    def job_dir(self, suffix: str = "a") -> pathlib.Path:
        return self.outputs / job_id(suffix)

    def journal_row(self, suffix: str = "a") -> sqlite3.Row:
        connection = sqlite3.connect(self.root / "journal" / "k0_tasks.sqlite3")
        connection.row_factory = sqlite3.Row
        try:
            return connection.execute(
                "SELECT * FROM k0_jobs WHERE job_id = ?", (job_id(suffix),)
            ).fetchone()
        finally:
            connection.close()

    # -- positive controls ---------------------------------------------
    def test_declared_network_writes_body_and_provenance(self) -> None:
        view = self.run_fetch(
            params={"url": "https://example.com/a", "dest": "page.md", "note": "fetch"},
            network=True,
        )
        self.assertEqual(view["state"], "SUCCEEDED", view)
        body = self.job_dir() / "page.md"
        meta_path = self.job_dir() / "page.md.meta.json"
        self.assertEqual(body.read_bytes(), b"# hi\n")
        meta = json.loads(meta_path.read_text())
        self.assertEqual(meta["url"], "https://example.com/a")
        self.assertEqual(meta["provider"], "fake")
        self.assertEqual(meta["bytes"], 5)
        self.assertEqual(meta["job_id"], job_id("a"))
        self.assertEqual(meta["sha256"], hashlib.sha256(b"# hi\n").hexdigest())
        self.assertEqual(self.journal_row()["state"], "SUCCEEDED")
        self.assertEqual(
            self.fetcher.calls, [("https://example.com/a", self.journal_row()["max_output_bytes"])]
        )

    def test_accept_list_admits_listed_type(self) -> None:
        self.fetcher.body = b'{"a": 1}'
        self.fetcher.content_type = "application/json"
        view = self.run_fetch(
            params={
                "url": "https://example.com/data.json",
                "dest": "data.json",
                "accept": ["application/json"],
            },
            network=True,
        )
        self.assertEqual(view["state"], "SUCCEEDED", view)
        self.assertEqual((self.job_dir() / "data.json").read_bytes(), b'{"a": 1}')

    def test_redirect_target_must_still_be_public(self) -> None:
        self.fetcher.final_url = "http://127.0.0.1/admin"
        with self.assertRaises(TaskRejected) as caught:
            web_fetch.assert_public_url(self.fetcher.final_url)
        self.assertEqual(caught.exception.code, "private_address")

    # -- negative controls ---------------------------------------------
    def test_undeclared_network_is_refused(self) -> None:
        view = self.submit(params={"url": "https://example.com/a", "dest": "page.md"})
        self.assertEqual(view["state"], "PENDING", view)
        result = self.runner.run(job_id("a"), actor="test")
        self.assertEqual(result["state"], "FAILED", result)
        self.assertEqual(result["error_code"], "network_not_declared")
        self.assertEqual(self.fetcher.calls, [])
        self.assertEqual(self.journal_row()["state"], "FAILED")

    def test_ssrf_guard_refuses_non_public_targets(self) -> None:
        for url in (
            "http://127.0.0.1/",
            "http://localhost:8080/",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/",
            "http://192.168.1.1/",
            "http://[::1]/",
            "http://[::ffff:127.0.0.1]/",
            "http://0.0.0.0/",
        ):
            with self.subTest(url=url):
                with self.assertRaises(TaskRejected) as caught:
                    web_fetch.assert_public_url(url)
                self.assertIn(caught.exception.code, {"private_address", "invalid_url"})

    def test_content_type_outside_allowlist_is_refused(self) -> None:
        self.fetcher.content_type = "application/octet-stream"
        view = self.run_fetch(
            params={"url": "https://example.com/bin", "dest": "bin"}, network=True
        )
        self.assertEqual(view["state"], "FAILED", view)
        self.assertEqual(view["error_code"], "content_type_refused")
        self.assertFalse((self.job_dir() / "bin").exists())

    def test_body_above_output_ceiling_is_refused_not_truncated(self) -> None:
        # A provider that ignores the ceiling must not be able to smuggle an
        # oversized body past the handler's own check.
        self.fetcher.body = b"x" * 4096
        self.fetcher.honour_ceiling = False
        view = self.run_fetch(
            params={"url": "https://example.com/big", "dest": "big.txt"},
            network=True,
            max_output_bytes=1024,
        )
        self.assertEqual(view["state"], "FAILED", view)
        self.assertEqual(view["error_code"], "output_too_large")
        self.assertFalse((self.job_dir() / "big.txt").exists())

    def test_non_2xx_status_fails_without_effect(self) -> None:
        self.fetcher.status = 404
        view = self.run_fetch(
            params={"url": "https://example.com/missing", "dest": "m.md"}, network=True
        )
        self.assertEqual(view["state"], "FAILED", view)
        self.assertEqual(view["error_code"], "http_status")
        self.assertFalse((self.job_dir() / "m.md").exists())

    def test_network_error_is_reported_without_effect(self) -> None:
        self.fetcher.error = OSError("boom")
        view = self.run_fetch(
            params={"url": "https://example.com/a", "dest": "page.md"}, network=True
        )
        self.assertEqual(view["state"], "FAILED", view)
        self.assertEqual(view["error_code"], "fetch_failed")

    def test_path_escape_and_bad_params_are_refused_at_submit(self) -> None:
        cases = (
            ({"url": "https://example.com/a", "dest": "../escape.md"}, "invalid_dest"),
            ({"url": "https://example.com/a", "dest": "/etc/passwd"}, "invalid_dest"),
            ({"url": "file:///etc/passwd", "dest": "x"}, "invalid_url"),
            ({"url": "http://user:pw@example.com/", "dest": "x"}, "invalid_url"),
            ({"url": "http://example.com:22/", "dest": "x"}, "invalid_url"),
            (
                {"url": "https://example.com/a", "dest": "x", "accept": ["application/x-sh"]},
                "invalid_accept",
            ),
            ({"url": "https://example.com/a", "dest": "x", "unknown": 1}, "unknown_param"),
        )
        for index, (params, code) in enumerate(cases):
            suffix = f"r{index}"
            with self.subTest(params=params):
                with self.assertRaises(TaskRejected) as caught:
                    self.submit(params=params, suffix=suffix)
                self.assertEqual(caught.exception.code, code, params)
                self.assertEqual(self.journal_row(suffix)["state"], "REJECTED")

    def test_network_on_incapable_kind_is_refused(self) -> None:
        payload = {
            "job_id": job_id("w"),
            "kind": "workspace.write",
            "params": {"path": "x.txt", "content": "x", "mode": "create"},
            "network": True,
        }
        with self.assertRaises(TaskRejected) as caught:
            self.runner.submit(payload, actor="test")
        self.assertEqual(caught.exception.code, "network_not_supported")

    def test_repeated_job_id_is_idempotent_and_conflicts_are_refused(self) -> None:
        params = {"url": "https://example.com/a", "dest": "page.md"}
        first = self.submit(params=params, network=True)
        second = self.submit(params=params, network=True)
        self.assertEqual(first["state"], "PENDING")
        self.assertEqual(second["state"], "PENDING")
        self.runner.run(job_id("a"), actor="test")
        self.assertEqual(len(self.fetcher.calls), 1)
        with self.assertRaises(TaskRejected) as caught:
            self.submit(params={"url": "https://example.com/b", "dest": "page.md"}, network=True)
        self.assertEqual(caught.exception.code, "request_conflict")


if __name__ == "__main__":
    unittest.main()
