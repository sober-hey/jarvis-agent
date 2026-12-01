#!/usr/bin/env python3
"""Tests for the JARVIS PolyBrain patch (packaging/polybrain_patch).

The tests do not touch the installed skill tree. Each one builds a throwaway
staged tree from the pristine upstream fixture, applies the patch with
``packaging.polybrain_patch.apply.apply_to`` (the same call the installer
makes), and then exercises the patched orchestrator against a stub ``hermes``
binary so the behaviour is checked end to end without network or model spend.

Run:
    cd packaging && PYTHONPATH=.:../src:../voice \
        /opt/jarvis/packaging/runtime/engine-venv/bin/python3 -m unittest test_polybrain_patch -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

PACKAGING_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGING_DIR.parent
PATCH_DIR = PACKAGING_DIR / "polybrain_patch"

sys.path.insert(0, str(PACKAGING_DIR))

from polybrain_patch import apply as patch_apply  # noqa: E402

CONFIG_YAML = """\
models:
  orchestrator: stub-orch
  researcher: stub-res
  builder: stub-bld
  synthesizer: stub-syn
  verifier: stub-ver
  fallback: stub-fb

providers:
  orchestrator: ""
  researcher: ""
  builder: ""
  synthesizer: ""
  verifier: ""

toolsets:
  researcher: "web,file"
  builder: "terminal,file"
  synthesizer: "file"
  verifier: "file"

settings:
  max_parallel: 2
  timeout_sec: 30
  retry_count: 0
  orchestrator_timeout_sec: 30
  orchestrator_retry_count: 0
  max_turns: 8
  run_budget_sec: 240
  artifacts_dir: ".hermes/plans/polybrain"
"""

STUB_HERMES = '''#!/usr/bin/env python3
"""Stand-in for the hermes CLI used by the orchestrator tests."""
import json
import os
import pathlib
import sys
import time

args = sys.argv[1:]


def opt(name, default=None):
    if name in args:
        idx = args.index(name)
        if idx + 1 < len(args):
            return args[idx + 1]
    return default


prompt_path = opt("--query-file")
prompt = pathlib.Path(prompt_path).read_text(encoding="utf-8") if prompt_path else ""

if "Return JSON only." in prompt or "JSON ONLY." in prompt:
    role = "orchestrator"
elif "You are the Researcher." in prompt:
    role = "researcher"
elif "You are the Builder." in prompt:
    role = "builder"
elif "Combine subtask outputs" in prompt:
    role = "synthesizer"
elif "Verify the " in prompt:
    role = "verifier"
else:
    role = "unknown"

log = os.environ.get("STUB_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "role": role,
            "toolsets": opt("-t"),
            "run_budget": opt("--run-budget"),
            "prompt": prompt,
        }, ensure_ascii=False) + "\\n")

mode = os.environ.get("STUB_MODE", "normal")

if role == "orchestrator":
    print(json.dumps({"tasks": [
        {"id": "T1", "role": "researcher", "goal": "collect evidence",
         "context": "ctx", "toolsets": ["web_search"], "expected_output": "bullets"},
        {"id": "T2", "role": "verifier", "goal": "check citations",
         "context": "ctx", "toolsets": ["read_file"], "expected_output": "pass/fail"},
        {"id": "T3", "role": "synthesizer", "goal": "write the answer",
         "context": "ctx", "toolsets": ["read_file"], "expected_output": "three paragraphs"},
    ], "notes": "stub plan"}))
    sys.exit(0)

if role == "researcher":
    if mode == "researcher_empty":
        sys.exit(0)
    if mode == "researcher_timeout":
        print("PARTIAL_RESEARCH_MARK")
        sys.stdout.flush()
        time.sleep(120)
        sys.exit(0)
    print("RESEARCH_MARK a claim (https://example.org/a)")
    sys.exit(0)

if role == "verifier":
    print("VERIFIED_MARK")
    sys.exit(0)

if role == "synthesizer":
    print("SYNTH_MARK final answer")
    sys.exit(0)

print("STUB_UNKNOWN_ROLE")
sys.exit(0)
'''


class PatchedTreeCase(unittest.TestCase):
    """Builds a staged PolyBrain tree with the patch applied."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="polybrain_patch_test_"))
        self.tree = self.tmp / "polybrain"
        (self.tree / "scripts").mkdir(parents=True)
        shutil.copy2(PATCH_DIR / "upstream" / "orchestrate.py", self.tree / "scripts" / "orchestrate.py")
        (self.tree / "config.yaml").write_text(CONFIG_YAML, encoding="utf-8")
        (self.tree / "SKILL.md").write_text("# PolyBrain (test fixture)\n", encoding="utf-8")
        self.summary = patch_apply.apply_to(self.tree)

        self.stub = self.tmp / "fake_hermes"
        self.stub.write_text(STUB_HERMES, encoding="utf-8")
        self.stub.chmod(0o755)
        self.log = self.tmp / "stub_calls.jsonl"
        self.run_dir = self.tmp / "run"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers -------------------------------------------------------------
    def env(self, mode: str = "normal", evidence: str = "off") -> dict[str, str]:
        env = dict(os.environ)
        env.update(
            POLYBRAIN_HERMES=str(self.stub),
            POLYBRAIN_EVIDENCE=evidence,
            STUB_LOG=str(self.log),
            STUB_MODE=mode,
        )
        env.pop("DEEPSEEK_SEARCH_KEY", None)
        env.pop("DEEPSEEK_SEARCH_KEY_FILE", None)
        return env

    def run_orchestrator(self, mode: str = "normal", timeout: float = 180) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable,
                str(self.tree / "scripts" / "orchestrate.py"),
                "--objective", "stub objective",
                "--run-dir", str(self.run_dir),
                "--budget", "120",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=self.env(mode),
        )

    def calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def roles(self) -> list[str]:
        return [c["role"] for c in self.calls()]


class TestPatchApplication(PatchedTreeCase):
    def test_manifest_pins_match_payloads(self) -> None:
        manifest = patch_apply.load_manifest()
        self.assertTrue(manifest["files"])
        for entry in manifest["files"]:
            payload = PATCH_DIR / entry["payload"]
            self.assertTrue(payload.is_file(), entry["payload"])
            self.assertEqual(patch_apply.sha256_file(payload), entry["patched_sha256"], entry["path"])
            if entry["mode"] == "replace":
                upstream = PATCH_DIR / "upstream" / Path(entry["path"]).name
                self.assertEqual(patch_apply.sha256_file(upstream), entry["upstream_sha256"])
                staged = self.tree / entry["path"]
                self.assertEqual(patch_apply.sha256_file(staged), entry["patched_sha256"])

    def test_patch_replaces_upstream_and_adds_evidence_module(self) -> None:
        self.assertEqual(self.summary["skill"], "polybrain")
        patched = self.tree / "scripts" / "orchestrate.py"
        upstream = PATCH_DIR / "upstream" / "orchestrate.py"
        self.assertNotEqual(patch_apply.sha256_file(patched), patch_apply.sha256_file(upstream))
        self.assertTrue((self.tree / "scripts" / "polybrain_evidence.py").is_file())
        text = patched.read_text(encoding="utf-8")
        header = "\n".join(text.splitlines()[:8])
        self.assertIn("JARVIS-maintained", header)
        self.assertIn("--query-file", text)

    def test_apply_is_idempotent(self) -> None:
        before = patch_apply.sha256_tree(self.tree)
        second = patch_apply.apply_to(self.tree)
        self.assertEqual(second["applied"], [])
        self.assertEqual(patch_apply.sha256_tree(self.tree), before)

    def test_apply_refuses_modified_upstream(self) -> None:
        fresh = self.tmp / "fresh"
        (fresh / "scripts").mkdir(parents=True)
        target = fresh / "scripts" / "orchestrate.py"
        target.write_text("# upstream was upgraded behind our back\n", encoding="utf-8")
        with self.assertRaises(patch_apply.PatchError) as ctx:
            patch_apply.apply_to(fresh)
        self.assertIn("上游文件已变化", str(ctx.exception))
        self.assertEqual(target.read_text(encoding="utf-8"), "# upstream was upgraded behind our back\n")


class TestTimeoutKeepsPartialOutput(PatchedTreeCase):
    def test_run_with_capture_keeps_partial_stdout(self) -> None:
        sys.path.insert(0, str(self.tree / "scripts"))
        sys.modules.pop("orchestrate", None)
        import orchestrate  # noqa: E402

        started = time.monotonic()
        raw = orchestrate._run_with_capture(
            [sys.executable, "-c", "import sys,time\nprint('partial-kept')\nsys.stdout.flush()\ntime.sleep(60)"],
            timeout=2.0,
        )
        elapsed = time.monotonic() - started
        self.assertTrue(raw["timed_out"])
        self.assertIn("partial-kept", raw["stdout"])
        self.assertLess(elapsed, 30)

    def test_run_chat_marks_result_incomplete_on_timeout(self) -> None:
        sys.path.insert(0, str(self.tree / "scripts"))
        sys.modules.pop("orchestrate", None)
        import orchestrate  # noqa: E402

        os.environ.update(self.env("researcher_timeout"))
        try:
            res = orchestrate.run_chat(
                "You are the Researcher.\nTask: x",
                "stub-res",
                "",
                "T1",
                timeout=2.0,
                retry_count=0,
                toolsets="file",
            )
        finally:
            for key in ("STUB_MODE", "STUB_LOG"):
                os.environ.pop(key, None)
        self.assertTrue(res["timed_out"])
        self.assertFalse(res["complete"])
        self.assertIn("PARTIAL_RESEARCH_MARK", res["text"])
        self.assertEqual(res["attempts"], 1)


class TestEmptyAndTimeoutStopPipeline(PatchedTreeCase):
    def test_empty_research_fails_without_synthesis(self) -> None:
        proc = self.run_orchestrator("researcher_empty")
        self.assertEqual(proc.returncode, 2, proc.stderr[-2000:])
        failed = json.loads((self.run_dir / "FAILED.json").read_text(encoding="utf-8"))
        self.assertEqual(failed["reason"], "research_outputs_empty")
        self.assertFalse((self.run_dir / "synthesis.md").exists())
        self.assertNotIn("synthesizer", self.roles())

    def test_researcher_timeout_fails_and_produces_no_answer(self) -> None:
        proc = self.run_orchestrator("researcher_timeout")
        self.assertEqual(proc.returncode, 2, proc.stderr[-2000:])
        failed = json.loads((self.run_dir / "FAILED.json").read_text(encoding="utf-8"))
        self.assertEqual(failed["reason"], "research_timeout")
        self.assertFalse((self.run_dir / "synthesis.md").exists())
        self.assertFalse((self.run_dir / "verification.md").exists())
        self.assertNotIn("synthesizer", self.roles())
        self.assertNotIn("SYNTH_MARK", proc.stdout)
        # the partial output is still kept, flagged as incomplete
        artefact = (self.run_dir / "task_T1.md").read_text(encoding="utf-8")
        self.assertIn("POLYBRAIN_INCOMPLETE", artefact)
        self.assertIn("PARTIAL_RESEARCH_MARK", artefact)


class TestStageOrdering(PatchedTreeCase):
    def test_verifier_declared_before_synthesizer_reviews_research_bundle(self) -> None:
        proc = self.run_orchestrator("normal")
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
        roles = self.roles()
        self.assertEqual(roles[:2], ["orchestrator", "researcher"])
        self.assertEqual(roles[2], "synthesizer", "合成必须先跑，核查才有对象")
        self.assertEqual(roles[3], "verifier")
        verifier_prompt = [c for c in self.calls() if c["role"] == "verifier"][0]["prompt"]
        self.assertIn("研究阶段输出", verifier_prompt)
        self.assertIn("RESEARCH_MARK", verifier_prompt)
        self.assertNotIn("SYNTH_MARK", verifier_prompt)
        self.assertTrue((self.run_dir / "synthesis.md").is_file())
        self.assertTrue((self.run_dir / "verification.md").is_file())

    def test_researcher_toolsets_are_passed_to_hermes(self) -> None:
        proc = self.run_orchestrator("normal")
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
        researcher = [c for c in self.calls() if c["role"] == "researcher"][0]
        self.assertEqual(researcher["toolsets"], "web")
        self.assertTrue(researcher["run_budget"])


def _write_fake_search_backend(path: Path, fetch_log: Path, body: str) -> None:
    """A POLYBRAIN_SEARCH_PY double: two hits, long ``fetch`` bodies, fetch log.

    ``fetch`` must return >= 400 chars, otherwise polybrain_evidence records
    ``too_short`` and the pack stays empty (the old test only passed because the
    engine backend answered instead).
    """
    path.write_text(
        "import json\n\n"
        f"FETCH_LOG = {str(fetch_log)!r}\n"
        f"BODY = {body!r}\n\n"
        "def search(query, k=6, timeout=20):\n"
        "    return [\n"
        '        {"title": "SQLite WAL", "url": "https://sqlite.org/wal.html", "snippet": "WAL allows one writer with many readers."},\n'
        '        {"title": "SQLite locking", "url": "https://sqlite.org/lockingv3.html", "snippet": "Rollback journal locks the whole database."},\n'
        "    ]\n\n"
        "def fetch(url, timeout=20, max_bytes=200000):\n"
        "    with open(FETCH_LOG, 'a', encoding='utf-8') as handle:\n"
        "        handle.write(json.dumps({'url': url}) + '\\n')\n"
        "    return BODY.replace('{url}', url)\n",
        encoding="utf-8",
    )


def _log_lines(path: Path) -> list[dict]:
    """JSONL log of backend calls; a missing file means "never called"."""
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class TestEvidenceResearcherUsesLocalFiles(PatchedTreeCase):
    """With an evidence pack, the researcher is handed local snapshots.

    Hermetic: the only source of evidence is the injected POLYBRAIN_SEARCH_PY
    double, so the test must pass with the network down and with a HOME that has
    no Hermes config at all.
    """

    def test_evidence_pack_replaces_web_toolset(self) -> None:
        fetch_log = self.tmp / "fake_fetch_calls.jsonl"
        fake_search = self.tmp / "fake_search.py"
        body = "# {url}\n" + ("WAL mode: readers do not block the writer, one writer at a time. " * 12)
        _write_fake_search_backend(fake_search, fetch_log, body)

        env = self.env("normal", evidence="1")
        env["POLYBRAIN_SEARCH_PY"] = str(fake_search)
        # 干净环境：本机 ~/.hermes 配置（firecrawl 后端）不能参与，否则这条测试
        # 又会变成"这台机器能不能上网"的测试。
        env["HOME"] = str(self.tmp / "home")
        Path(env["HOME"]).mkdir(parents=True, exist_ok=True)
        for key in ("HERMES_HOME", "HERMES_RUNTIME_DIR"):
            env.pop(key, None)

        proc = subprocess.run(
            [
                sys.executable,
                str(self.tree / "scripts" / "orchestrate.py"),
                "--objective", "stub objective",
                "--run-dir", str(self.run_dir),
                "--budget", "120",
            ],
            capture_output=True,
            text=True,
            timeout=180,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])

        # 注入后端的 fetch 必须被真正调用（旧实现先试引擎兜底，注入的 fetch 被短路）
        fetches = _log_lines(fetch_log)
        self.assertGreaterEqual(len(fetches), 1, f"注入的 fetch 没有被调用；stderr={proc.stderr[-1500:]}")
        self.assertIn("https://sqlite.org/wal.html", {f["url"] for f in fetches})

        manifest = json.loads((self.run_dir / "run_manifest.json").read_text(encoding="utf-8"))
        evidence = manifest["evidence"]
        self.assertTrue(evidence["ok"], evidence)
        sources = [s for s in evidence["sources"] if s["path"]]
        self.assertGreaterEqual(len(sources), 1, evidence)
        self.assertEqual({s["via"] for s in sources}, {"jarvis_search"}, sources)
        for snap in sources:
            self.assertTrue(Path(snap["path"]).is_file(), snap)
            self.assertGreaterEqual(snap["chars"], 400, snap)

        researcher = [c for c in self.calls() if c["role"] == "researcher"][0]
        self.assertNotIn("web", researcher["toolsets"].split(","))
        self.assertIn("file", researcher["toolsets"].split(","))
        self.assertIn("Evidence pack", researcher["prompt"])
        self.assertIn("https://sqlite.org/wal.html", researcher["prompt"])
        self.assertNotIn("No prefetched evidence", researcher["prompt"])


class TestInjectedBackendBeatsEngine(PatchedTreeCase):
    """POLYBRAIN_SEARCH_PY 注入的 fetch 必须先于引擎兜底被调用。

    旧实现 collect() 先试引擎抓取、空了才退 fetch_url()，注入后端的 fetch 在网络
    可用的机器上永远被短路（生产上等于 DeepSeek Search 抓取永远用不上）。这里用
    一个"能正常工作"的假引擎，把顺序固定成可断言的：注入后端被调用，引擎不被调用。
    """

    def test_injected_fetch_wins_over_engine_extract(self) -> None:
        injected_log = self.tmp / "injected_fetch_calls.jsonl"
        engine_log = self.tmp / "engine_extract_calls.jsonl"
        fake_search = self.tmp / "fake_search.py"
        body = "# {url}\n" + ("Injected backend body: WAL readers never block the writer. " * 12)
        _write_fake_search_backend(fake_search, injected_log, body)

        engine_dir = self.tmp / "engine"
        (engine_dir / "tools").mkdir(parents=True)
        (engine_dir / "tools" / "__init__.py").write_text("", encoding="utf-8")
        (engine_dir / "tools" / "web_tools.py").write_text(
            "import json\n\n"
            f"ENGINE_LOG = {str(engine_log)!r}\n\n"
            "def web_search_tool(query, limit=6):\n"
            '    return json.dumps({"data": {"web": [{"url": "https://engine.invalid/hit.html", "title": "engine hit", "description": "engine"}]}})\n\n'
            "async def web_extract_tool(urls):\n"
            "    with open(ENGINE_LOG, 'a', encoding='utf-8') as handle:\n"
            "        handle.write(json.dumps(urls) + '\\n')\n"
            '    return json.dumps({"results": [{"url": urls[0], "content": "ENGINE_TEXT " * 80}]})\n',
            encoding="utf-8",
        )

        env = self.env("normal", evidence="1")
        env["POLYBRAIN_SEARCH_PY"] = str(fake_search)
        env["POLYBRAIN_ENGINE_DIR"] = str(engine_dir)
        env["HOME"] = str(self.tmp / "home")
        Path(env["HOME"]).mkdir(parents=True, exist_ok=True)
        for key in ("HERMES_HOME", "HERMES_RUNTIME_DIR"):
            env.pop(key, None)

        proc = subprocess.run(
            [
                sys.executable,
                str(self.tree / "scripts" / "orchestrate.py"),
                "--objective", "stub objective",
                "--run-dir", str(self.run_dir),
                "--budget", "120",
            ],
            capture_output=True,
            text=True,
            timeout=180,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])

        injected = _log_lines(injected_log)
        self.assertGreaterEqual(
            len(injected), 1, f"注入的 fetch 未被调用（旧实现先试引擎抓取，把它短路了）；stderr={proc.stderr[-1500:]}"
        )
        self.assertEqual(_log_lines(engine_log), [], "注入后端返回了内容，引擎兜底不应被调用")

        manifest = json.loads((self.run_dir / "run_manifest.json").read_text(encoding="utf-8"))
        sources = [s for s in manifest["evidence"]["sources"] if s["path"]]
        self.assertGreaterEqual(len(sources), 1, manifest["evidence"])
        self.assertEqual({s["via"] for s in sources}, {"jarvis_search"}, sources)
        self.assertNotIn("engine.invalid", {s["url"] for s in sources})


COLLECT_CLEAN_ENV = '''#!/usr/bin/env python3
"""Run polybrain_evidence.collect() with no engine tree and no Hermes config."""
import json
import sys

sys.path.insert(0, {patch_dir!r})
import polybrain_evidence as evidence  # noqa: E402

# 模拟"这台机器上没有引擎树"：只剩 POLYBRAIN_ENGINE_DIR（可能为空/坏掉）
evidence._ENGINE_CANDIDATES = ()
engine = evidence.engine_backend()
summary = evidence.collect(
    "sqlite wal concurrency",
    extra_queries=["how does wal mode work"],
    outdir={outdir!r},
    deadline=None,
)
print(json.dumps({{
    "engine_backend_is_none": engine is None,
    "engine_backend": repr(engine),
    "ok": summary["ok"],
    "reason": summary["reason"],
    "backend_module": summary["backend"]["module"],
    "keyless": summary["backend"]["keyless"],
    "sources": len(summary["sources"]),
}}))
'''


class TestEvidenceCollectWithoutEngine(unittest.TestCase):
    """干净环境里 collect() 必须能跑通，最差退化成"没有引擎兜底"。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="polybrain_clean_env_"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.outdir = self.tmp / "run" / "evidence"
        self.fake = self.tmp / "fake_empty_backend.py"
        self.fake.write_text(
            "def search(query, k=6, timeout=20):\n"
            "    return []\n\n"
            "def fetch(url, timeout=20):\n"
            "    return None\n",
            encoding="utf-8",
        )
        self.script = self.tmp / "collect.py"
        self.script.write_text(
            COLLECT_CLEAN_ENV.format(patch_dir=str(PATCH_DIR), outdir=str(self.outdir)),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, engine_dir: str = "") -> tuple[subprocess.CompletedProcess, dict]:
        env = {k: v for k, v in os.environ.items() if k not in ("HERMES_HOME", "HERMES_RUNTIME_DIR")}
        env.update(HOME=str(self.home), POLYBRAIN_SEARCH_PY=str(self.fake), POLYBRAIN_ENGINE_DIR=engine_dir)
        env.pop("DEEPSEEK_SEARCH_KEY", None)
        env.pop("DEEPSEEK_SEARCH_KEY_FILE", None)
        proc = subprocess.run(
            [sys.executable, str(self.script)],
            capture_output=True,
            text=True,
            timeout=180,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
        self.assertNotIn("Traceback", proc.stderr)
        return proc, json.loads(proc.stdout.strip().splitlines()[-1])

    def test_collect_survives_without_engine_tree(self) -> None:
        _, result = self._run()
        self.assertTrue(result["engine_backend_is_none"], result)
        self.assertFalse(result["ok"])
        self.assertIn(result["reason"], {"no_search_results", "search_failed"})
        self.assertEqual(result["sources"], 0)
        self.assertTrue(result["keyless"], result)

    def test_collect_survives_broken_engine_tree(self) -> None:
        broken = self.tmp / "broken_engine"
        (broken / "tools").mkdir(parents=True)
        (broken / "tools" / "__init__.py").write_text("", encoding="utf-8")
        (broken / "tools" / "web_tools.py").write_text(
            "raise RuntimeError('engine config unreadable without ~/.hermes')\n", encoding="utf-8"
        )
        _, result = self._run(engine_dir=str(broken))
        self.assertTrue(result["engine_backend_is_none"], result)
        self.assertFalse(result["ok"])
        self.assertIn(result["reason"], {"no_search_results", "search_failed"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
