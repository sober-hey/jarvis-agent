"""Semantic recall layer: switches, Bailian parsing, vector store, hooks, fallback.

No test touches the network: the provider is a fake client or a fake transport.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

import product_memory
import pytest
import semantic_memory as sm
from inner_loop import MindStore
from inner_loop_fts import RecallIndex

Record = dict[str, Any]


def stat_mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)
SECRET = "sk-test-SECRET-0123456789abcdef"
AS_OF = "2030-01-01T00:00:00+00:00"
CONCEPTS: tuple[tuple[str, ...], ...] = (
    ("猫", "cat", "kitten", "喵星人"),
    ("咖啡", "coffee", "拿铁", "latte"),
    ("天水", "tianshui", "hometown", "老家"),
    ("跑步", "running", "jog", "马拉松"),
)


def concept_vector(text: str) -> list[float]:
    """Deterministic fake embedding: synonym concepts share a dimension."""
    lowered = text.casefold()
    vector = [0.0] * sm.DIMENSIONS
    for dim, words in enumerate(CONCEPTS):
        if any(word in lowered for word in words):
            vector[dim] = 1.0
    noise = int(hashlib.sha256(lowered.encode()).hexdigest(), 16) % 500
    vector[500 + noise] = 0.1
    return vector


class FakeClient:
    def __init__(self, model: str = sm.DEFAULT_EMBEDDING_MODEL) -> None:
        self._model = model
        self._usage = sm.Usage()
        self.embedded: list[str] = []
        self.reranked = 0
        self.fail: sm.SemanticError | None = None

    @property
    def model(self) -> str:
        return self._model

    @property
    def usage(self) -> sm.Usage:
        return self._usage

    def embed(self, texts: Sequence[str], *, timeout: float) -> list[list[float]]:
        if self.fail is not None:
            raise self.fail
        self.embedded.extend(texts)
        self._usage.embed_tokens += sum(len(t) for t in texts)
        return [concept_vector(t) for t in texts]

    def rerank(
        self, query: str, documents: Sequence[str], *, top_n: int, timeout: float
    ) -> list[tuple[int, float]]:
        if self.fail is not None:
            raise self.fail
        self.reranked += 1
        self._usage.rerank_tokens += len(query) + sum(len(d) for d in documents)
        q = concept_vector(query)
        scores = [sum(a * b for a, b in zip(q, concept_vector(d), strict=True)) for d in documents]
        # Reverse ties so a rerank visibly changes the fused order.
        return sorted(enumerate(scores), key=lambda p: (-p[1], -p[0]))[:top_n]


class Base(unittest.TestCase):
    def setUp(self) -> None:
        sm.reset()
        self.client = FakeClient()
        sm.set_client_factory(lambda model: self.client)
        self.addCleanup(sm.reset)
        self.tmp = tempfile.TemporaryDirectory(dir=Path.home())
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.root.chmod(0o700)
        env = {k: v for k, v in os.environ.items() if not k.startswith("JARVIS_SEMANTIC")}
        env.pop(sm.MODEL_ENV, None)
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tables(self, path: Path) -> set[str]:
        with sqlite3.connect(path) as db:
            return {row[0] for row in db.execute("SELECT name FROM sqlite_master")}


class SwitchTests(Base):
    def test_defaults_and_unknown_values_fall_back_with_one_warning(self) -> None:
        self.assertEqual(sm.recall_mode(), "off")
        self.assertFalse(sm.rerank_enabled())
        self.assertEqual(sm.embedding_model(), "text-embedding-v4")
        with patch.dict(
            os.environ,
            {sm.MODE_ENV: " Shadow ", sm.RERANK_ENV: "ON", sm.MODEL_ENV: "qwen3.7-text-embedding"},
        ):
            self.assertEqual(sm.recall_mode(), "shadow")
            self.assertTrue(sm.rerank_enabled())
            self.assertEqual(sm.embedding_model(), "qwen3.7-text-embedding")
        with patch.dict(os.environ, {sm.MODE_ENV: "maybe", sm.MODEL_ENV: "gpt-x"}):
            with self.assertLogs("semantic_memory", logging.WARNING) as logs:
                self.assertEqual(sm.recall_mode(), "off")
                self.assertEqual(sm.recall_mode(), "off")  # rate-limited: no 2nd warning
                self.assertEqual(sm.embedding_model(), "text-embedding-v4")
            self.assertEqual(len(logs.records), 2)

    def test_self_evaluate_declares_constrained_control(self) -> None:
        report = sm.self_evaluate()
        self.assertEqual(report["module"], "semantic_memory")
        self.assertTrue(report["control"]["level"].startswith("⚠️"))
        self.assertIn("Apache-2.0", report["control"]["exit_path"])
        limitations = " ".join(report["known_limitations"])
        self.assertIn("restricted_child", limitations)
        self.assertIn("JARVIS_SEMANTIC_DAILY_TOKENS", limitations)


class RestrictedChildTests(Base):
    """P1-A: the chat child cannot dial out; it must say so once, not every turn."""

    def setUp(self) -> None:
        super().setUp()
        self.path = self.root / "memory.db"
        self.store = product_memory.MemoryStore(self.path)
        self.coffee = self.store.add("我每天早上喝一杯拿铁", "s", "1")
        self.city = self.store.add("我住在天水", "s", "2")

    def deny_dns(self) -> None:
        """Stand in for chat_entry.ModelPolicy.audit denying socket.getaddrinfo.

        A real ``sys.addaudithook`` cannot be removed once installed and would
        leak into every later test in the process, so the probe is stubbed and
        the real hook is exercised in ``ChildProcessTests`` below.
        """
        patcher = patch.object(sm, "_audit_hook_denies_dns", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        sm.reset()

    def test_restricted_child_reports_once_and_never_retries(self) -> None:
        self.deny_dns()
        self.assertEqual(sm.restricted_reason(), "restricted_child")
        with (
            patch.dict(os.environ, {sm.MODE_ENV: "on"}),
            patch.object(sm, "get_client", side_effect=AssertionError("no client in a child")),
            self.assertLogs("semantic_memory", logging.WARNING) as logs,
        ):
            for _ in range(3):
                self.assertEqual(self.store.search("coffee habit"), [])
        self.assertEqual(len(logs.records), 1)
        self.assertIn("semantic_disabled reason=restricted_child", logs.output[0])
        state = sm.disabled_state()["disabled"]["product_memory"]
        self.assertEqual(
            (state["status"], state["reason"]), ("semantic_disabled", "restricted_child")
        )
        self.assertNotIn("semantic_vectors_v1", self.tables(self.path))
        # The status is persisted for the day: a fresh child stays quiet.
        ledger = json.loads((self.root / sm.USAGE_FILE).read_text())
        self.assertEqual(ledger["reported"]["restricted_child"], sm._today())
        self.assertEqual(self.store.search("天水")[0]["id"], self.city["id"])

    def test_remapped_home_without_key_is_restricted_even_without_hook(self) -> None:
        with (
            patch.object(sm, "_home_is_remapped", return_value=True),
            patch.object(sm, "_audit_hook_denies_dns", return_value=False),
            patch.object(sm, "key_path", return_value=self.root / "absent.key"),
        ):
            self.assertEqual(sm.restricted_reason(), "restricted_child")
        with (
            patch.object(sm, "_home_is_remapped", return_value=True),
            patch.object(sm, "_audit_hook_denies_dns", return_value=False),
            patch.object(sm, "key_path", return_value=self.root / "memory.db"),
        ):
            self.assertIsNone(sm.restricted_reason())

    def test_parent_prefetch_feeds_the_child_without_a_key_or_network(self) -> None:
        # Parent side: allowed to call the provider, writes ids for this query.
        sm.sync_product(self.store, self.client, limit=None)
        with patch.dict(os.environ, {sm.MODE_ENV: "on"}):
            summary = sm.prefetch_for(self.root, "coffee habit")
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(summary["hits"]["product"], 1)
        stored = json.loads((self.root / sm.PREFETCH_FILE).read_text())
        self.assertNotIn("coffee", json.dumps(stored))  # ids only, never the query
        self.assertEqual(stat_mode(self.root / sm.PREFETCH_FILE), 0o600)

        # Child side: same DB, no client, DNS denied -- still fuses the delivered id.
        self.deny_dns()
        before = len(self.client.embedded)
        with (
            patch.dict(os.environ, {sm.MODE_ENV: "on"}),
            patch.object(sm, "get_client", side_effect=AssertionError("no client in a child")),
        ):
            hits = self.store.search("coffee habit")
        self.assertEqual([h["id"] for h in hits], [self.coffee["id"]])
        self.assertEqual(len(self.client.embedded), before)  # nothing embedded in the child

    def test_prefetch_is_ignored_for_a_different_or_stale_query(self) -> None:
        sm.sync_product(self.store, self.client, limit=None)
        sm.write_prefetch(self.root, {"product": [self.city["id"]]}, "天水")
        with (
            patch.dict(os.environ, {sm.MODE_ENV: "on"}),
            patch.object(sm, "get_client", side_effect=AssertionError("must not dial out")),
        ):
            self.assertEqual(self.store.search("coffee habit"), [])  # hash mismatch
        payload = json.loads((self.root / sm.PREFETCH_FILE).read_text())
        payload["created_at"] = 1.0  # ancient
        (self.root / sm.PREFETCH_FILE).write_text(json.dumps(payload))
        with patch.dict(os.environ, {sm.MODE_ENV: "on"}):
            self.assertIsNone(sm._read_prefetch(self.root, "天水", "product"))


CHILD_PROBE = """
import json, logging, sys
from pathlib import Path

records = []

class Capture(logging.Handler):
    def emit(self, record):
        records.append(record.getMessage())

logging.getLogger("semantic_memory").addHandler(Capture())
logging.getLogger("semantic_memory").setLevel(logging.WARNING)

def audit(event, args):
    if event == "socket.getaddrinfo":
        raise PermissionError("DNS outside fixed model endpoint denied")

sys.addaudithook(audit)

import product_memory
import semantic_memory as sm

root = Path(sys.argv[1])
store = product_memory.MemoryStore(root / "memory.db")
results = [store.search("coffee habit") for _ in range(3)]
statuses = []
for state in sm.disabled_state()["disabled"].values():
    statuses.append(state["reason"])
import sqlite3
with sqlite3.connect(root / "memory.db") as db:
    tables = sorted(r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE name='semantic_vectors_v1'"))
print(json.dumps({
    "reason": sm.restricted_reason(),
    "results": results,
    "warnings": len([m for m in records if "semantic_disabled" in m]),
    "statuses": statuses,
    "key_exists": sm.key_path().exists(),
    "tables": tables,
}))
"""


class ChildProcessTests(unittest.TestCase):
    """The real audit hook, in a real child: HOME remapped and DNS denied."""

    def test_child_with_denied_dns_reports_restricted_once_and_keeps_fts5(self) -> None:
        with tempfile.TemporaryDirectory(dir=Path.home()) as name:
            root = Path(name)
            root.chmod(0o700)
            (root / "home").mkdir(mode=0o700)
            product_memory.MemoryStore(root / "memory.db").add("我每天早上喝一杯拿铁", "s", "1")
            env = {k: v for k, v in os.environ.items() if not k.startswith("JARVIS_SEMANTIC")}
            env.update(
                {
                    "HOME": str(root / "home"),
                    "JARVIS_SEMANTIC_RECALL_MODE": "on",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    # Keep the harness's own import path (sandbox 3.10 shims) plus packaging.
                    "PYTHONPATH": os.pathsep.join(
                        [
                            str(Path(__file__).resolve().parent),
                            *[p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p],
                        ]
                    ),
                }
            )
            completed = subprocess.run(
                [sys.executable, "-B", "-c", CHILD_PROBE, str(root)],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
                check=False,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout.strip().splitlines()[-1])
        self.assertEqual(payload["reason"], "restricted_child")
        self.assertEqual(payload["results"], [[], [], []])  # FTS5 answers, no crash
        self.assertEqual(payload["warnings"], 1)  # once, not once per turn
        self.assertEqual(payload["statuses"], ["restricted_child"])
        self.assertFalse(payload["key_exists"])
        self.assertEqual(payload["tables"], [])  # no vector table created in the child


class ForwardedChildPrefetchTests(unittest.TestCase):
    """F1 end to end: a *real* child, started with ``engine_entry.environment``.

    The regression this pins down: ``environment()`` is a fixed allowlist, so
    ``JARVIS_SEMANTIC_RECALL_MODE`` never reached the child, the child read
    ``off``, took the lexical branch, and the prefetch file the parent wrote was
    dead mail. These cases use the production env builder -- not a hand-rolled
    dict -- so dropping the forwarding turns them red.
    """

    PROBE = """
import importlib.util, json, sys
from pathlib import Path

# Sandbox-only 3.10 shim (production runs 3.12); loaded by path, never by name,
# so it cannot shadow a real module inside the child.
shim = Path(sys.argv[4]) / "sitecustomize.py"
if shim.is_file():
    spec = importlib.util.spec_from_file_location("_sandbox_310_shim", shim)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

sys.path.insert(0, sys.argv[2])  # packaging/
root = Path(sys.argv[1])

import product_memory
import semantic_memory as sm

store = product_memory.MemoryStore(root / "memory.db")
query = sys.argv[3]
prefetch = root / sm.PREFETCH_FILE
opened = 0
real_read_text = Path.read_text


def counting_read_text(self, *args, **kwargs):
    global opened
    if self == prefetch:
        opened += 1
    return real_read_text(self, *args, **kwargs)


Path.read_text = counting_read_text
fused = store.search(query)
lexical = store.lexical_search(query)
print(json.dumps({
    "mode": sm.recall_mode(),
    "rerank": sm.rerank_enabled(),
    "model": sm.embedding_model(),
    "fused": [fact["id"] for fact in fused],
    "lexical": [fact["id"] for fact in lexical],
    "prefetch_opened": opened,
    "prefetch_exists": prefetch.exists(),
    "home": str(Path.home()),
}))
"""

    QUERY = "我喝什么咖啡"
    SWITCHES = ("JARVIS_SEMANTIC_RECALL_MODE", "JARVIS_SEMANTIC_RERANK", "JARVIS_EMBEDDING_MODEL")

    def setUp(self) -> None:
        import engine_entry

        self.engine = engine_entry
        self.prior = dict(os.environ)
        self.addCleanup(self._restore)
        for name in self.SWITCHES:
            os.environ.pop(name, None)
        self.tmp = tempfile.TemporaryDirectory(dir=Path.home())
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.root.chmod(0o700)
        for name in ("home", "engine-home", "runtime", "tmp", "cache", "config"):
            (self.root / name).mkdir(mode=0o700, exist_ok=True)
        store = product_memory.MemoryStore(self.root / "memory.db")
        self.coffee = store.add("我每天早上喝一杯拿铁", "s", "1")
        self.city = store.add("我住在天水", "s", "2")

    def _restore(self) -> None:
        os.environ.clear()
        os.environ.update(self.prior)
        self.engine._forward_warned_at.clear()

    def _environment(self) -> dict[str, str]:
        """Exactly what ``engine_entry.environment`` produced, plus the sandbox path.

        ``PYTHONPATH`` is a sandbox-only crutch (production gets packaging/ from
        the fixed interpreter layout); every other key -- HOME, PATH, the three
        switches -- is untouched, so removing the forwarding still changes this.
        """
        env = self.engine.environment(self.root)
        env["PYTHONPATH"] = os.pathsep.join(
            [str(Path(__file__).resolve().parent), "/tmp/jarvis-overlay"]
        )
        return env

    def _run_child(self) -> dict[str, Any]:
        completed = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                self.PROBE,
                str(self.root),
                str(Path(__file__).resolve().parent),
                self.QUERY,
                "/tmp/jarvis-overlay",
            ],
            capture_output=True,
            text=True,
            env=self._environment(),
            timeout=60,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr[-2000:])
        payload: dict[str, Any] = json.loads(completed.stdout.strip().splitlines()[-1])
        return payload

    def child(self, *, mode: str | None, prefetch_ids: list[str] | None) -> dict[str, Any]:
        """Write the parent's prefetch file, then run one real child process."""
        if mode is None:
            os.environ.pop("JARVIS_SEMANTIC_RECALL_MODE", None)
        else:
            os.environ["JARVIS_SEMANTIC_RECALL_MODE"] = mode
        prefetch = self.root / sm.PREFETCH_FILE
        prefetch.unlink(missing_ok=True)
        if prefetch_ids is not None:
            sm.write_prefetch(self.root, {"product": prefetch_ids}, self.QUERY)
        before = prefetch.stat().st_atime_ns if prefetch.exists() else None
        payload = self._run_child()
        if before is not None:
            payload["prefetch_atime_unchanged"] = prefetch.stat().st_atime_ns == before
        return payload

    def test_on_mode_fuses_the_prefetched_id_in_a_real_child(self) -> None:
        payload = self.child(mode="on", prefetch_ids=[self.coffee["id"]])
        self.assertEqual(payload["mode"], "on")  # the switch actually crossed over
        self.assertEqual(payload["fused"], [self.coffee["id"]])
        self.assertEqual(payload["prefetch_opened"], 1)
        self.assertNotEqual(payload["fused"], payload["lexical"])  # not the lexical answer
        self.assertEqual(payload["home"], str(self.root / "home"))  # isolation intact

    def test_off_mode_is_identical_to_lexical_and_never_reads_prefetch(self) -> None:
        payload = self.child(mode="off", prefetch_ids=[self.coffee["id"]])
        self.assertEqual(payload["mode"], "off")
        # Byte-identical to the lexical answer: same ids, same order, same facts.
        self.assertEqual(payload["fused"], payload["lexical"])
        self.assertEqual(payload["prefetch_opened"], 0)
        self.assertTrue(payload["prefetch_exists"])  # untouched, not deleted
        self.assertTrue(payload["prefetch_atime_unchanged"])
        self.assertEqual(payload["fused"], [])  # FTS5 cannot match "喝什么咖啡"

    def test_missing_mode_defaults_to_off_and_ignores_prefetch(self) -> None:
        payload = self.child(mode=None, prefetch_ids=[self.coffee["id"]])
        self.assertEqual(payload["mode"], "off")
        self.assertEqual(payload["fused"], payload["lexical"])
        self.assertEqual(payload["prefetch_opened"], 0)

    def test_prefetch_for_a_different_or_stale_query_is_not_used(self) -> None:
        os.environ["JARVIS_SEMANTIC_RECALL_MODE"] = "on"
        sm.write_prefetch(self.root, {"product": [self.city["id"]]}, "天水")
        payload = self._run_child()
        self.assertEqual(payload["mode"], "on")
        # Hash mismatch: the child reads the slot, rejects it, and keeps FTS5.
        self.assertEqual(payload["prefetch_opened"], 1)
        self.assertEqual(payload["fused"], payload["lexical"])

        stored = json.loads((self.root / sm.PREFETCH_FILE).read_text())
        stored["created_at"] = 1.0  # ancient, but still this query
        (self.root / sm.PREFETCH_FILE).write_text(json.dumps(stored))
        payload = self._run_child()
        self.assertEqual(payload["prefetch_opened"], 1)
        self.assertEqual(payload["fused"], payload["lexical"])  # stale: not fused

    def test_rerank_and_model_switches_also_cross_over(self) -> None:
        os.environ["JARVIS_SEMANTIC_RECALL_MODE"] = "on"
        os.environ["JARVIS_SEMANTIC_RERANK"] = "on"
        os.environ["JARVIS_EMBEDDING_MODEL"] = "qwen3.7-text-embedding"
        sm.write_prefetch(self.root, {"product": [self.coffee["id"]]}, self.QUERY)
        payload = self._run_child()
        self.assertTrue(payload["rerank"])
        self.assertEqual(payload["model"], "qwen3.7-text-embedding")
        self.assertEqual(payload["fused"], [self.coffee["id"]])


class BudgetAndBreakerTests(Base):
    """P1-B: a daily token ceiling, a cooldown, and no backfill inside a search."""

    def setUp(self) -> None:
        super().setUp()
        self.path = self.root / "memory.db"
        self.store = product_memory.MemoryStore(self.path)
        for index in range(3):
            self.store.add(f"我每天早上喝第{index}杯拿铁", "s", str(index))

    def test_search_never_backfills_vectors(self) -> None:
        with patch.dict(os.environ, {sm.MODE_ENV: "on"}):
            self.store.search("coffee habit")
        self.assertEqual(self.client.embedded, ["coffee habit"])  # query only
        with sqlite3.connect(self.path) as db:
            stored = db.execute("SELECT COUNT(*) FROM semantic_vectors_v1").fetchone()[0]
        self.assertEqual(stored, 0)  # no metered backfill on a search entry
        # The explicit path is what fills them.
        self.assertEqual(sm.sync_product(self.store, self.client, limit=2), 2)
        self.assertEqual(len(self.client.embedded), 3)

    def test_daily_budget_stops_spending_and_reports_once(self) -> None:
        sm.sync_product(self.store, self.client, limit=None)
        with (
            patch.dict(os.environ, {sm.MODE_ENV: "on", sm.DAILY_TOKENS_ENV: "1"}),
            self.assertLogs("semantic_memory", logging.WARNING) as logs,
        ):
            for _ in range(3):
                self.assertEqual(self.store.search("coffee habit"), [])
        self.assertEqual(len(logs.records), 1)
        self.assertIn("daily_token_budget", logs.output[0])
        state = sm.disabled_state()["disabled"]["product_memory"]
        self.assertEqual(state["reason"], "daily_token_budget")
        with patch.dict(os.environ, {sm.DAILY_TOKENS_ENV: "1"}):
            self.assertEqual(sm.budget_for(self.root).limit, 1)
            self.assertTrue(sm.budget_for(self.root).exhausted())
        self.assertNotIn("coffee", (self.root / sm.USAGE_FILE).read_text())

    def test_query_spend_is_counted_in_the_daily_budget(self) -> None:
        sm.sync_product(self.store, self.client, limit=None)
        before = sm.budget_for(self.root).tokens
        self.assertGreater(before, 0)  # the backfill was metered
        with patch.dict(os.environ, {sm.MODE_ENV: "on"}):
            self.store.search("coffee habit")
        self.assertGreater(sm.budget_for(self.root).tokens, before)  # the query was too
        self.assertNotIn("coffee", (self.root / sm.USAGE_FILE).read_text())

    def test_budget_survives_a_new_process_view(self) -> None:
        sm.sync_product(self.store, self.client, limit=None)
        spent = sm.budget_for(self.root).tokens
        self.assertGreater(spent, 0)
        sm.reset()
        self.assertEqual(sm.budget_for(self.root).tokens, spent)  # reloaded from disk
        ledger = json.loads((self.root / sm.USAGE_FILE).read_text())
        self.assertEqual(ledger["tokens"], spent)
        self.assertEqual(stat_mode(self.root / sm.USAGE_FILE), 0o600)

    def test_three_failures_open_a_cooldown_that_stops_retrying(self) -> None:
        self.client.fail = sm.SemanticError("network")
        with (
            patch.dict(os.environ, {sm.MODE_ENV: "on"}),
            self.assertLogs("semantic_memory", logging.WARNING),
        ):
            for index in range(3):
                self.store.search(f"coffee habit {index}")
        self.assertTrue(sm.circuit_open())
        self.client.fail = None
        self.client.embedded.clear()
        with patch.dict(os.environ, {sm.MODE_ENV: "on"}):
            self.store.search("coffee habit fresh")
        self.assertEqual(self.client.embedded, [])  # cooldown: no provider call at all
        sm.reset_breaker()
        self.assertFalse(sm.circuit_open())

    def test_success_resets_the_failure_count(self) -> None:
        # Distinct queries: a repeated query would be answered from the query cache.
        self.client.fail = sm.SemanticError("network")
        with patch.dict(os.environ, {sm.MODE_ENV: "on"}):
            self.store.search("coffee one")
            self.store.search("coffee two")
        self.assertFalse(sm.circuit_open())
        self.client.fail = None
        with patch.dict(os.environ, {sm.MODE_ENV: "on"}):
            self.store.search("coffee three")
        self.assertFalse(sm.circuit_open())
        self.client.fail = sm.SemanticError("network")
        with patch.dict(os.environ, {sm.MODE_ENV: "on"}):
            self.store.search("coffee four")
            self.store.search("coffee five")
        self.assertFalse(sm.circuit_open())  # 2 after the success, not 4
        with patch.dict(os.environ, {sm.MODE_ENV: "on"}):
            self.store.search("coffee six")
        self.assertTrue(sm.circuit_open())

    def test_backfill_cli_fails_cleanly_without_a_key_or_a_data_root(self) -> None:
        missing = self.root / "absent"
        with pytest.raises(SystemExit) as caught:
            sm.main(["--data-root", str(missing), "--limit", "1"])
        self.assertEqual(caught.value.code, 2)
        self.assertFalse(missing.exists())  # never creates the directory
        # No key here: a clean argparse error with a sanitized code, not a traceback.
        sm.set_client_factory(None)
        with patch.object(sm, "key_path", return_value=self.root / "absent.key"):
            with pytest.raises(SystemExit) as caught:
                sm.main(["--data-root", str(self.root), "--limit", "1"])
        self.assertEqual(caught.value.code, 2)

    def test_backfill_command_is_bounded_and_honours_the_budget(self) -> None:
        result = sm.backfill(self.root, limit=2)
        self.assertEqual((result["status"], result["product"]), ("ok", 2))
        self.assertGreater(result["tokens"], 0)
        with patch.dict(os.environ, {sm.DAILY_TOKENS_ENV: "1"}):
            sm.reset()
            blocked = sm.backfill(self.root, limit=2)
        self.assertEqual(blocked["status"], "semantic_disabled")
        self.assertEqual(blocked["reason"], "daily_token_budget")


class ProviderTests(Base):
    def response(self, count: int, *, reverse: bool = False) -> bytes:
        order = list(range(count))[::-1] if reverse else list(range(count))
        data = [{"index": i, "embedding": [float(i + 1)] * sm.DIMENSIONS} for i in order]
        return json.dumps({"data": data, "usage": {"total_tokens": 7}}).encode()

    def key(self, mode: int = 0o600) -> Path:
        path = self.root / "dashscope.key"
        path.write_text(SECRET + "\n")
        path.chmod(mode)
        return path

    def test_parse_embedding_restores_index_order_and_rejects_bad_shapes(self) -> None:
        payload = json.loads(self.response(3, reverse=True))
        vectors, tokens = sm.parse_embedding_response(payload, 3)
        self.assertEqual([v[0] for v in vectors], [1.0, 2.0, 3.0])
        self.assertEqual(tokens, 7)
        bad: list[object] = [
            [],
            {"data": []},
            {"data": [{"index": 0, "embedding": [1.0]}]},
            {"data": [{"index": 5, "embedding": [1.0] * sm.DIMENSIONS}]},
            {"data": [{"index": 0, "embedding": ["x"] * sm.DIMENSIONS}]},
        ]
        for item in bad:
            with self.assertRaises(sm.SemanticError):
                sm.parse_embedding_response(item, 1)
        pairs, tokens = sm.parse_rerank_response(
            {"output": {"results": [{"index": 1, "relevance_score": 0.9}]}, "usage": {}}, 2
        )
        self.assertEqual((pairs, tokens), ([(1, 0.9)], 0))
        with self.assertRaises(sm.SemanticError):
            sm.parse_rerank_response({"output": {"results": [{"index": 9}]}}, 2)

    def test_client_batches_by_ten_sends_documented_body_and_counts_tokens(self) -> None:
        calls: list[tuple[str, Record, Mapping[str, str]]] = []

        def transport(
            url: str, body: bytes, headers: Mapping[str, str], timeout: float
        ) -> tuple[int, bytes]:
            payload = json.loads(body)
            calls.append((url, payload, headers))
            return 200, self.response(len(payload["input"]))

        client = sm.BailianClient(key_path=self.key(), transport=transport, sleep=lambda s: None)
        vectors = client.embed([f"t{i}" for i in range(25)], timeout=5)
        self.assertEqual(len(vectors), 25)
        self.assertEqual([len(c[1]["input"]) for c in calls], [10, 10, 5])
        url, body, headers = calls[0]
        self.assertEqual(url, sm.EMBED_ENDPOINT)
        self.assertEqual(
            {k: body[k] for k in ("model", "dimensions", "encoding_format")},
            {"model": "text-embedding-v4", "dimensions": 1024, "encoding_format": "float"},
        )
        self.assertEqual(headers["Authorization"], "Bearer " + SECRET)
        self.assertEqual((client.usage.embed_tokens, client.usage.embed_requests), (21, 3))
        self.assertNotIn(SECRET, repr(client))

    def test_retry_only_network_and_one_5xx_never_429(self) -> None:
        script: list[int | Exception] = []

        def transport(
            url: str, body: bytes, headers: Mapping[str, str], timeout: float
        ) -> tuple[int, bytes]:
            step = script.pop(0)
            if isinstance(step, Exception):
                raise step
            if step == 200:
                return 200, self.response(1)
            return step, json.dumps({"code": "Err", "message": SECRET}).encode()

        sleeps: list[float] = []
        client = sm.BailianClient(key_path=self.key(), transport=transport, sleep=sleeps.append)
        # Network errors still retry (3 attempts max), then succeed.
        script[:] = [OSError("down"), OSError("down"), 200]
        self.assertEqual(len(client.embed(["a"], timeout=5)), 1)
        self.assertEqual(len(sleeps), 2)
        # 429 is metered already: exactly one attempt, no sleep, no retry.
        script[:] = [429, 200]
        with self.assertRaises(sm.SemanticError) as caught:
            client.embed(["a"], timeout=5)
        self.assertEqual(caught.exception.code, "rate_limited")
        self.assertEqual(script, [200])  # the second response was never requested
        self.assertEqual(len(sleeps), 2)
        # 5xx retries exactly once, never a third time.
        for statuses in ([500, 500], [502, 503]):
            script[:] = list(statuses)
            with self.assertRaises(sm.SemanticError) as caught:
                client.embed(["a"], timeout=5)
            self.assertEqual(caught.exception.code, "provider_error")
            self.assertEqual(script, [])
        for statuses, code in (([400], "invalid_parameter"), ([401], "invalid_key")):
            script[:] = list(statuses)
            with self.assertRaises(sm.SemanticError) as caught:
                client.embed(["a"], timeout=5)
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(script, [])  # 4xx: exactly one attempt
            self.assertNotIn(SECRET, str(caught.exception))
            self.assertIsNone(caught.exception.__cause__)

        def arrears(
            url: str, body: bytes, headers: Mapping[str, str], timeout: float
        ) -> tuple[int, bytes]:
            return 400, b'{"code":"Arrearage"}'

        with self.assertRaises(sm.SemanticError) as caught:
            sm.BailianClient(key_path=self.key(), transport=arrears).embed(["a"], timeout=5)
        self.assertEqual(caught.exception.code, "quota_exhausted")

    def test_key_file_must_be_owner_only_and_not_a_symlink(self) -> None:
        def never(url: str, body: bytes, headers: Mapping[str, str], t: float) -> tuple[int, bytes]:
            raise AssertionError("no request without a safe key")

        for path in (self.key(0o644), self.root / "missing.key"):
            with self.assertRaises(sm.SemanticError) as caught:
                sm.BailianClient(key_path=path, transport=never).embed(["a"], timeout=1)
            self.assertEqual(caught.exception.code, "key_file")
        target = self.key()
        link = self.root / "link.key"
        link.symlink_to(target)
        with self.assertRaises(sm.SemanticError):
            sm.BailianClient(key_path=link, transport=never).embed(["a"], timeout=1)



class VectorStoreTests(Base):
    def test_hash_skip_change_reembed_persist_and_prune(self) -> None:
        path = self.root / "memory.db"
        product_memory.MemoryStore(path)
        index = sm.VectorIndex(path, "unit", self.client.model)
        pair = [("a", "猫"), ("b", "咖啡")]
        self.assertEqual(index.upsert(self.client, pair, limit=None, timeout=5), 2)
        self.assertEqual(index.upsert(self.client, pair, limit=None, timeout=5), 0)
        self.assertEqual(index.upsert(self.client, [("a", "跑步")], limit=None, timeout=5), 1)
        reopened = sm.VectorIndex(path, "unit", self.client.model)
        self.assertEqual(len(reopened), 2)
        self.assertEqual(reopened.nearest(concept_vector("running"), top_n=1)[0][0], "a")
        self.assertEqual(reopened.prune({"b"}), 1)
        self.assertEqual(len(sm.VectorIndex(path, "unit", self.client.model)), 1)
        other_model = sm.VectorIndex(path, "unit", "qwen3.7-text-embedding")
        self.assertEqual(len(other_model), 0)
        self.assertEqual(index.upsert(self.client, [("c", "x"), ("d", "y")], limit=1, timeout=5), 1)


class ProductHookTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.path = self.root / "memory.db"
        self.store = product_memory.MemoryStore(self.path)
        self.coffee = self.store.add("我每天早上喝一杯拿铁", "s", "1")
        self.city = self.store.add("我住在天水", "s", "2")

    def test_off_is_exact_lexical_with_zero_semantic_calls_or_io(self) -> None:
        with (
            patch.object(sm, "product_memory_hook", side_effect=AssertionError),
            patch.object(sm, "get_client", side_effect=AssertionError),
        ):
            for query in ("我住哪", "天水", "coffee", "", "拿铁咖啡"):
                self.assertEqual(
                    json.dumps(self.store.search(query), sort_keys=True),
                    json.dumps(self.store.lexical_search(query), sort_keys=True),
                )
        self.assertNotIn("semantic_vectors_v1", self.tables(self.path))
        self.assertFalse((self.root / sm.SHADOW_LOG).exists())
        self.assertEqual(self.client.embedded, [])

    def test_on_finds_cross_lingual_paraphrase_and_skips_deleted(self) -> None:
        self.assertEqual(self.store.lexical_search("coffee habit"), [])
        sm.sync_product(self.store, self.client, limit=None)  # explicit backfill, not per search
        with patch.dict(os.environ, {sm.MODE_ENV: "on"}):
            hits = self.store.search("coffee habit")
            self.assertEqual([h["id"] for h in hits], [self.coffee["id"]])
            self.assertEqual(set(hits[0]), set(self.coffee))
            self.store.delete(self.coffee["id"])
            self.assertEqual(self.store.search("coffee habit"), [])
            self.assertEqual(self.store.search("天水")[0]["id"], self.city["id"])

    def test_shadow_returns_lexical_and_logs_machine_metrics_only(self) -> None:
        sm.sync_product(self.store, self.client, limit=None)
        with patch.dict(os.environ, {sm.MODE_ENV: "shadow"}):
            self.assertEqual(self.store.search("hometown"), [])
        lines = (self.root / sm.SHADOW_LOG).read_text().splitlines()
        metrics = json.loads(lines[-1])
        self.assertEqual(metrics["surface"], "product_memory")
        self.assertEqual((metrics["status"], metrics["new_hits"]), ("ok", 1))
        self.assertEqual(metrics["semantic_ids"], [self.city["id"]])
        self.assertGreater(metrics["embed_tokens"], 0)
        self.assertNotIn("hometown", lines[-1])
        self.assertNotIn("天水", lines[-1])
        self.assertEqual(os.stat(self.root / sm.SHADOW_LOG).st_mode & 0o777, 0o600)

    def test_cloud_failure_falls_back_to_lexical_with_rate_limited_warning(self) -> None:
        self.client.fail = sm.SemanticError("quota_exhausted")
        with patch.dict(os.environ, {sm.MODE_ENV: "on"}):
            with self.assertLogs("semantic_memory", logging.WARNING) as logs:
                first = self.store.search("天水")
                second = self.store.search("天水")
        self.assertEqual(first, self.store.lexical_search("天水"))
        self.assertEqual(second, first)
        self.assertEqual(len(logs.records), 1)
        self.assertIn("quota_exhausted", logs.output[0])

    def test_rerank_switch_reorders_fused_head(self) -> None:
        self.store.add("我老家的猫很胖", "s", "3")
        sm.sync_product(self.store, self.client, limit=None)
        with patch.dict(os.environ, {sm.MODE_ENV: "on", sm.RERANK_ENV: "on"}):
            hits = self.store.search("hometown cat")
        self.assertEqual(self.client.reranked, 1)
        self.assertEqual(hits[0]["content"], "我老家的猫很胖")


class RecallHookTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.store = MindStore(self.root)
        self.cat = self.store.ingest("conversation", {"text": "我的喵星人叫小橘"}, source="sir")
        self.store.ingest("conversation", {"text": "今天的会议推迟到周五"}, source="sir")
        self.index = RecallIndex(self.store)

    def ids(self, rows: list[Record]) -> list[str]:
        return [str(r["id"]) for r in rows]

    def test_off_is_exact_lexical_with_zero_semantic_calls_or_io(self) -> None:
        with (
            patch.object(sm, "recall_index_hook", side_effect=AssertionError),
            patch.object(sm, "get_client", side_effect=AssertionError),
        ):
            for query in ("喵星人", "会议 周五", "kitten", ""):
                self.assertEqual(
                    json.dumps(self.index.search(query, [], as_of=AS_OF), sort_keys=True),
                    json.dumps(self.index.ranked_search(query, [], as_of=AS_OF), sort_keys=True),
                )
        self.assertNotIn("semantic_vectors_v1", self.tables(self.store.path))
        self.assertFalse((self.root / sm.SHADOW_LOG).exists())

    def test_on_adds_semantic_channel_hit_with_source_id(self) -> None:
        self.assertEqual(self.index.ranked_search("kitten name", [], as_of=AS_OF)[0], [])
        sm.sync_recall(self.index, self.client, [], limit=None)  # explicit, not per search
        with patch.dict(os.environ, {sm.MODE_ENV: "on"}):
            results, diagnostics = self.index.search("kitten name", [], as_of=AS_OF)
        self.assertEqual(self.ids(results), [self.cat["id"]])
        self.assertEqual(results[0]["evidence_id"], "mind:entries:" + self.cat["id"])
        self.assertEqual(diagnostics["channels"]["semantic"], 1)
        self.assertEqual(diagnostics["semantic"]["status"], "ok")
        self.assertIn("semantic_vectors_v1", self.tables(self.store.path))

    def test_on_respects_as_of_filter_for_vector_hits(self) -> None:
        with patch.dict(os.environ, {sm.MODE_ENV: "on"}):
            results, _ = self.index.search("kitten", [], as_of="2000-01-01T00:00:00+00:00")
        self.assertEqual(results, [])

    def test_shadow_returns_baseline_and_failure_labels_diagnostics(self) -> None:
        baseline = self.index.ranked_search("会议", [], as_of=AS_OF)
        with patch.dict(os.environ, {sm.MODE_ENV: "shadow"}):
            self.assertEqual(self.index.search("会议", [], as_of=AS_OF), baseline)
        metrics = json.loads((self.root / sm.SHADOW_LOG).read_text().splitlines()[-1])
        self.assertEqual(metrics["surface"], "inner_recall")
        self.client.fail = sm.SemanticError("network")
        baseline = self.index.ranked_search("会议推迟", [], as_of=AS_OF)  # uncached query
        with patch.dict(os.environ, {sm.MODE_ENV: "on"}):
            with self.assertLogs("semantic_memory", logging.WARNING):
                results, diagnostics = self.index.search("会议推迟", [], as_of=AS_OF)
        self.assertTrue(results)
        self.assertEqual(results, baseline[0])
        self.assertEqual(diagnostics["semantic"]["status"], "network")
        self.assertNotIn("semantic", diagnostics["channels"])

    def test_incremental_sync_embeds_each_text_once(self) -> None:
        sm.sync_recall(self.index, self.client, [], limit=None)
        with patch.dict(os.environ, {sm.MODE_ENV: "on"}):
            self.index.search("kitten", [], as_of=AS_OF)
            first = len(self.client.embedded)
            self.index.search("kitten", [], as_of=AS_OF)  # cached query + no new docs
            self.assertEqual(len(self.client.embedded), first)
            self.store.ingest("conversation", {"text": "周末去跑步"}, source="sir")
            self.index.sync()
            sm.sync_recall(self.index, self.client, [], limit=None)  # explicit backfill
            self.index.search("jog", [], as_of=AS_OF)
        self.assertEqual(self.client.embedded[first:], ["周末去跑步", "jog"])


if __name__ == "__main__":
    unittest.main()
