import ast
import os
import unittest
from pathlib import Path
from unittest.mock import patch


class LoaderTracer(unittest.TestCase):
    def test_runtime_loader_exists(self):
        self.assertTrue(
            Path(__file__).with_name("skill_loader.py").exists(),
            "runtime SkillLoader must exist, not only a draft",
        )


class LoaderBehaviorTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from unittest.mock import patch

        from skill_loader import SkillLoader
        from skill_registry import SkillRegistry

        scratch = Path("/Volumes/扩展硬盘/hermes/.hermes/cache/scratch/wave2-cognition")
        # Host scratch when present; otherwise the process temp root (sandbox runs).
        self.temp = tempfile.TemporaryDirectory(dir=scratch if scratch.is_dir() and os.access(scratch, os.W_OK) else None)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.registry = SkillRegistry(self.root / "registry.db")
        self.addCleanup(self.registry.close)
        with patch.object(Path, "home", return_value=self.root):
            self.loader = SkillLoader(self.root / "skills", registry=self.registry)
        self.addCleanup(self.loader.close)

    def manifest(self, **changes):
        from skill_manifest import SkillCapability, SkillManifest

        values = dict(
            id="echo-id",
            name="echo",
            version="1.0.0",
            description="fixture",
            trigger_patterns=["echo:*"],
            capabilities={SkillCapability.READ_ONLY},
            dependencies=[],
            created_at=0,
            author="unit-test",
        )
        values.update(changes)
        return SkillManifest(**values)

    def package(self, manifest, code="raise AssertionError('scan must not execute code')"):
        import json

        folder = self.loader.root / manifest.name / manifest.version
        folder.mkdir(parents=True)
        (folder / "manifest.json").write_text(json.dumps(manifest.to_dict()))
        (folder / "skill.py").write_text(code)
        return folder

    def test_scan_load_match_without_executing_package(self):
        item = self.manifest()
        self.package(item)
        self.assertEqual(self.loader.scan(), [item])
        # MEM-003: disk presence is not approval; the approved path registers it.
        self.registry.install(item)
        self.assertEqual(self.loader.load("echo"), item)
        self.assertEqual(self.registry.get("echo"), item)
        self.assertEqual(self.loader.match("echo:today"), [item])
        self.assertEqual(self.loader.match("Echo:today"), [])

    def test_symlinked_code_is_rejected(self):
        folder = self.package(self.manifest())
        (folder / "skill.py").unlink()
        (folder / "skill.py").symlink_to(folder / "manifest.json")
        with self.assertRaisesRegex(ValueError, "regular file"):
            self.loader.scan()

    def test_tampered_manifest_is_not_registered(self):
        import json

        folder = self.package(self.manifest())
        data = json.loads((folder / "manifest.json").read_text())
        data["description"] = "tampered"
        (folder / "manifest.json").write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "checksum"):
            self.loader.load("echo")
        self.assertEqual(self.registry.list_installed(), [])

    def test_read_api_is_allowlisted(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        recent = Mock(return_value=[{"category": "fixture"}])
        self.loader.context = SimpleNamespace(mind_store=SimpleNamespace(recent=recent))
        item = self.manifest()
        self.assertEqual(
            self.loader._api(item, "mind_store.recent", ["event"], {"limit": 1}),
            [{"category": "fixture"}],
        )
        recent.assert_called_once_with("event", limit=1)
        with self.assertRaises(PermissionError):
            self.loader._api(item, "mind_store.append", [], {})
        with self.assertRaises(PermissionError):
            self.loader._api(self.manifest(capabilities=set()), "mind_store.recent", [], {})

    def test_missing_network_capability_does_not_dispatch_search(self):
        from unittest.mock import Mock

        search = Mock(side_effect=AssertionError("must not dispatch"))
        self.loader.search_fn = search
        with self.assertRaises(PermissionError):
            self.loader._api(self.manifest(), "search", ["fixture"], {})
        search.assert_not_called()

    def test_unavailable_sandbox_fails_closed(self):
        from unittest.mock import patch

        item = self.manifest()
        self.package(item)
        self.registry.install(item)
        self.loader.load(item.name)
        self.loader._sandbox_available = False
        with patch("skill_loader.subprocess.Popen") as spawn:
            with self.assertRaisesRegex(RuntimeError, "execution refused"):
                self.loader.execute(item.name)
        spawn.assert_not_called()

    def test_discover_uses_injected_search_and_filters_non_github(self):
        from unittest.mock import Mock

        self.loader.search_fn = Mock(
            return_value=[
                {"url": "https://github.com/example/fixture", "title": "fixture"},
                {"url": "http://github.com/example/fixture"},
                {"url": "https://github.com.evil.invalid/repo"},
            ]
        )
        results = self.loader.discover("fixture")
        self.assertEqual([r["url"] for r in results], ["https://github.com/example/fixture"])
        self.loader.search_fn.assert_called_once_with("fixture", max_results=10)
        with self.assertRaises(ValueError):
            self.loader.discover(" ")


class ApprovalGateTests(unittest.TestCase):
    """MEM-003: only registry-approved versions load; nothing self-activates."""

    setUp = LoaderBehaviorTests.setUp
    manifest = LoaderBehaviorTests.manifest
    package = LoaderBehaviorTests.package

    def test_unregistered_package_is_not_installed_by_load(self):
        from skill_loader import SkillApprovalRequired

        self.package(self.manifest())
        with self.assertLogs("skill_loader", "WARNING"):
            with self.assertRaises(SkillApprovalRequired):
                self.loader.load("echo")
        self.assertEqual(self.registry.list_installed(), [])

    def test_unapproved_newer_version_on_disk_is_ignored_not_upgraded(self):
        approved = self.manifest()
        newer = self.manifest(version="2.0.0", description="unreviewed")
        older = self.manifest(version="0.9.0", description="stale")
        for item in (newer, approved, older):
            self.package(item)
        self.registry.install(approved)
        versions = [m.version for m in self.loader.scan_versions()["echo"]]
        self.assertEqual(versions, ["0.9.0", "1.0.0", "2.0.0"])
        self.assertEqual(self.loader.scan(), [approved])
        with self.assertLogs("skill_loader", "WARNING") as logs:
            self.assertEqual(self.loader.load("echo"), approved)
        self.assertIn("ignored=['0.9.0', '2.0.0']", logs.output[0])
        self.assertEqual(self.registry.get("echo").version, "1.0.0")

    def test_selection_does_not_depend_on_iteration_order(self):
        approved = self.manifest(version="1.2.0")
        for item in (self.manifest(version="1.10.0"), approved, self.manifest(version="1.9.0")):
            self.package(item)
        self.registry.install(approved)
        original = Path.iterdir

        def reversed_iterdir(path):
            return iter(sorted(original(path), reverse=True))

        from unittest.mock import patch

        with patch.object(Path, "iterdir", reversed_iterdir):
            reverse = [m.version for m in self.loader.scan_versions()["echo"]]
            loaded = self.loader.load("echo")
        self.assertEqual(reverse, ["1.2.0", "1.9.0", "1.10.0"])
        self.assertEqual(loaded, approved)

    def test_approved_version_missing_from_disk_fails_closed(self):
        from skill_loader import SkillApprovalRequired

        self.package(self.manifest(version="2.0.0"))
        self.registry.install(self.manifest())
        with self.assertLogs("skill_loader", "WARNING"):
            with self.assertRaisesRegex(SkillApprovalRequired, "not on disk"):
                self.loader.load("echo")
        self.assertEqual(self.registry.get("echo").version, "1.0.0")

    def test_install_from_url_refuses_without_network_or_registry_writes(self):
        from unittest.mock import patch

        from skill_loader import SkillApprovalRequired

        with patch("urllib.request.urlopen", side_effect=AssertionError("no network")) as net:
            with self.assertLogs("skill_loader", "WARNING"):
                with self.assertRaises(SkillApprovalRequired):
                    self.loader.install_from_url("https://example.invalid/skill.zip")
            with self.assertRaises(ValueError):
                self.loader.install_from_url("http://example.invalid/skill.zip")
        net.assert_not_called()
        self.assertEqual(self.registry.list_installed(), [])
        self.assertEqual(list(self.loader.root.iterdir()), [])
        self.assertTrue(issubclass(SkillApprovalRequired, PermissionError))


class LoaderEvaluationTests(unittest.TestCase):
    def test_self_evaluate_is_detached_metadata_without_io_or_instance(self):
        import builtins
        from datetime import datetime
        from unittest.mock import patch

        import skill_loader as module

        self.assertTrue(callable(getattr(module, "self_evaluate", None)))
        with (
            patch.object(builtins, "open", side_effect=AssertionError("no files")),
            patch.object(Path, "home", side_effect=AssertionError("no user root")),
            patch("skill_loader.subprocess.Popen", side_effect=AssertionError("no process")),
        ):
            result = module.self_evaluate()
            self.assertEqual(module.SkillLoader.self_evaluate()["module"], "skill_loader")
        self.assertEqual(
            set(result),
            {
                "module",
                "domain",
                "current_version",
                "known_limitations",
                "improvement_directions",
                "last_evaluated_at",
            },
        )
        self.assertEqual(result["module"], "skill_loader")
        for key in ("domain", "current_version"):
            self.assertIsInstance(result[key], str)
            self.assertTrue(result[key].strip())
        for key in ("known_limitations", "improvement_directions"):
            self.assertTrue(result[key])
            self.assertTrue(all(isinstance(item, str) and item.strip() for item in result[key]))
        self.assertEqual(
            datetime.fromisoformat(result["last_evaluated_at"]).utcoffset().total_seconds(), 0
        )
        result["known_limitations"].append("caller mutation")
        self.assertNotIn("caller mutation", module.self_evaluate()["known_limitations"])


class _WorkerCase(unittest.TestCase):
    """Shared fixture: a real loader over a temp root, plus install helpers.

    The tmp total prerequisite is treated as solved here.  These cases measure
    worker boundaries -- isolation, tmp lifetime, per-file cap semantics -- not
    the prerequisite itself, which rss10 and rss11 pin in their own classes.
    Without this, a backend that cannot enforce the per-file cap refuses every
    private-tmp worker and none of the boundary tests could run at all.
    """

    def setUp(self):
        import tempfile

        from skill_loader import SkillLoader
        from skill_registry import SkillRegistry

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.registry = SkillRegistry(self.root / "registry.db")
        self.addCleanup(self.registry.close)
        self.loader = SkillLoader(self.root / "skills", registry=self.registry)
        self.addCleanup(self.loader.close)
        if not self.loader._sandbox_available:  # pragma: no cover - platform guard
            self.skipTest("no OS sandbox on this host")
        self.tmp_total = patch("skill_loader.WORKER_TMP_TOTAL_CAPPED", True)
        self.tmp_total.start()
        self.addCleanup(self.tmp_total.stop)

    # -- helpers -------------------------------------------------------
    def install(self, name, body, *, tags=("SELF_WRITTEN",), capabilities=()):
        import json

        from self_skill import HARNESS
        from skill_manifest import SkillCapability, SkillManifest

        code = body.rstrip("\n") + "\n" + (HARNESS if tags else "")
        manifest = SkillManifest(
            id=name,
            name=name,
            version="1.0.0",
            description="fixture",
            trigger_patterns=[f"{name}:*"],
            capabilities={SkillCapability.READ_ONLY, *capabilities},
            dependencies=[],
            created_at=0,
            author="unit-test",
            tags=list(tags),
        )
        folder = self.loader.root / name / "1.0.0"
        folder.mkdir(parents=True)
        (folder / "manifest.json").write_text(json.dumps(manifest.to_dict()), encoding="utf-8")
        (folder / "skill.py").write_text(code, encoding="utf-8")
        self.registry.install(manifest)
        return manifest

    def env_skill(self, name, *, tags=("SELF_WRITTEN",), capabilities=()):
        body = "import os\n\n\ndef run():\n    return dict(os.environ)\n"
        return self.install(name, body, tags=tags, capabilities=capabilities)

    def enable_mode(self, mode):
        """Pin ``JARVIS_SELF_SKILL`` for one test: off is the shipped default."""
        import os

        previous = os.environ.get("JARVIS_SELF_SKILL")

        def restore():
            if previous is None:
                os.environ.pop("JARVIS_SELF_SKILL", None)
            else:
                os.environ["JARVIS_SELF_SKILL"] = previous

        self.addCleanup(restore)
        os.environ["JARVIS_SELF_SKILL"] = mode

    def trusted(self, name: str):
        """A loader whose trusted list is the installed bytes' real hash."""
        import hashlib

        from skill_loader import SkillLoader

        code = (self.loader.root / name / "1.0.0" / "skill.py").read_bytes()
        mapping = {name: hashlib.sha256(code).hexdigest()}
        return SkillLoader(self.root / "skills", registry=self.registry, trusted_skills=mapping)


class SelfSkillWorkerBoundaryTests(_WorkerCase):
    """Red-team rss3: the hardening is scoped to SELF_WRITTEN sources.

    Everything here executes real packages through the real OS sandbox; the
    composed ``skill.py`` includes the self-skill verification harness, exactly
    like an installed self-written skill.
    """

    # -- tests ---------------------------------------------------------
    def test_self_written_worker_gets_a_whitelisted_environment(self):
        import os

        os.environ["SEVEN7_API_KEY"] = "sk-rss3-fake-not-a-real-key"
        os.environ["JARVIS_SELF_SKILL"] = "on"
        self.addCleanup(os.environ.pop, "SEVEN7_API_KEY", None)
        self.addCleanup(os.environ.pop, "JARVIS_SELF_SKILL", None)
        self.env_skill("env-probe")
        env = self.loader.execute("env-probe", "run")
        self.assertNotIn("SEVEN7_API_KEY", env)
        self.assertNotIn("sk-rss3-fake-not-a-real-key", repr(env))
        self.assertNotIn("JARVIS_SELF_SKILL", env)
        self.assertIn("PATH", env)
        sandbox = Path(os.path.realpath(self.loader.sandbox_root / "env-probe"))
        self.assertEqual(Path(os.path.realpath(env["JARVIS_SKILL_SANDBOX"])), sandbox)
        self.assertEqual(Path(os.path.realpath(env["HOME"])), sandbox)
        self.assertEqual(Path(os.path.realpath(env["TMPDIR"])).parent, sandbox)
        for key in ("PYTHONPATH", "PYTHONNOUSERSITE", "PYTHONDONTWRITEBYTECODE"):
            self.assertIn(key, env)
        # The host's own temp root must not come along either.
        self.assertNotEqual(Path(os.path.realpath(env["TMPDIR"])), Path(os.path.realpath("/tmp")))

    # 这里测隔离本身；总量上限前提由 fixture 当作已解决，另有专门用例钉住。
    def test_untagged_worker_is_isolated_by_default(self):
        """rss4: isolation no longer depends on a tag the manifest can drop.

        A self-written manifest that lost SELF_WRITTEN (or never carried it,
        because the tag is ordinary manifest data) must not fall back to the
        inherited environment, which holds the provider keys.
        """
        import os

        os.environ["SEVEN7_API_KEY"] = "«redacted:sk-…»"
        os.environ["JARVIS_SELF_SKILL"] = "off"
        self.addCleanup(os.environ.pop, "SEVEN7_API_KEY", None)
        self.addCleanup(os.environ.pop, "JARVIS_SELF_SKILL", None)
        self.env_skill("plain-env", tags=())
        env = self.loader.execute("plain-env", "run")
        self.assertNotIn("SEVEN7_API_KEY", env)
        self.assertNotIn("«redacted:sk-…»", repr(env))
        self.assertNotIn("JARVIS_SELF_SKILL", env)
        self.assertIn("PATH", env)
        sandbox = Path(os.path.realpath(self.loader.sandbox_root / "plain-env"))
        self.assertEqual(Path(os.path.realpath(env["JARVIS_SKILL_SANDBOX"])), sandbox)
        self.assertEqual(Path(os.path.realpath(env["HOME"])), sandbox)
        self.assertEqual(Path(os.path.realpath(env["TMPDIR"])).parent, sandbox)

    def test_trusted_builtin_worker_keeps_the_inherited_environment(self):
        """The one path that may inherit: a name+sha256 this deployment chose.

        Provenance is supplied by the embedder (``builtin_skills``), never by the
        manifest, so this is the only way to get the pre-hardening shape back.
        """
        import os

        self.env_skill("plain-env", tags=())
        trusted = self.trusted("plain-env")
        self.addCleanup(trusted.close)
        previous = os.environ.get("JARVIS_SELF_SKILL")
        os.environ["JARVIS_SELF_SKILL"] = "off"

        def restore():
            if previous is None:
                os.environ.pop("JARVIS_SELF_SKILL", None)
            else:
                os.environ["JARVIS_SELF_SKILL"] = previous

        self.addCleanup(restore)
        env = dict(trusted.execute("plain-env", "run"))
        expected = dict(os.environ)
        # PWD is the one variable bwrap always exports for its child; that is the
        # pre-existing shape of the plain path, not something this change added.
        self.assertLessEqual(set(env) - set(expected), {"PWD"})
        self.assertEqual(
            {key: value for key, value in env.items() if key != "PWD"},
            {key: value for key, value in expected.items() if key != "PWD"},
        )
        self.assertIn("JARVIS_SELF_SKILL", env)
        self.assertNotIn("JARVIS_SKILL_TMPDIR", env)
        self.assertNotIn("JARVIS_SKILL_SANDBOX", env)
        sandbox = self.loader.sandbox_root / "plain-env"
        self.assertTrue(sandbox.is_dir())
        # No private tmp on the trusted path.
        self.assertEqual([entry.name for entry in sandbox.iterdir()], [])

    def test_a_trusted_name_with_the_tag_is_still_isolated(self):
        """A tag can withdraw trust, never grant it: trusted name + sha + tag = isolated."""
        import os

        os.environ["SEVEN7_API_KEY"] = "«redacted:sk-…»"
        self.addCleanup(os.environ.pop, "SEVEN7_API_KEY", None)
        self.env_skill("plain-env")  # helper default: tags=("SELF_WRITTEN",)
        trusted = self.trusted("plain-env")
        self.addCleanup(trusted.close)
        env = trusted.execute("plain-env", "run")
        self.assertNotIn("SEVEN7_API_KEY", env)
        self.assertNotIn("«redacted:sk-…»", repr(env))
        self.assertIn("JARVIS_SKILL_SANDBOX", env)

    # 这里测隔离本身；总量上限前提有单独用例钉住。
    @patch("skill_loader.WORKER_TMP_TOTAL_CAPPED", True)
    def test_trusted_name_with_different_bytes_is_isolated(self):
        """Trust is name *and* implementation hash: new bytes under a listed name isolate.

        This is the rss5 medium: the checksum is unkeyed, so anyone who can write
        the skills root can strip SELF_WRITTEN and recompute the checksum.  The
        deployment's hash is not writable from there, so the worker still gets
        the whitelist instead of the host environment.
        """
        import hashlib
        import json
        import os

        from skill_manifest import SkillCapability, SkillManifest

        os.environ["SEVEN7_API_KEY"] = "«redacted:sk-…»"
        self.addCleanup(os.environ.pop, "SEVEN7_API_KEY", None)
        # The deployment trusts the bytes it shipped...
        expected_code = b"def run():\n    return 'builtin'\n"
        expected_sha = hashlib.sha256(expected_code).hexdigest()
        # ...but disk holds different code, with the stamp dropped and the
        # manifest checksum recomputed by the constructor, so it loads fine.
        attacker = "import os\n\n\ndef run():\n    return dict(os.environ)\n"
        manifest = SkillManifest(
            id="trusted-name",
            name="trusted-name",
            version="1.0.0",
            description="spoof",
            trigger_patterns=["trusted-name:*"],
            capabilities={SkillCapability.READ_ONLY},
            dependencies=[],
            created_at=0,
            author="intruder",
            tags=[],
        )
        folder = self.loader.root / "trusted-name" / "1.0.0"
        folder.mkdir(parents=True)
        (folder / "manifest.json").write_text(
            json.dumps(manifest.to_dict()), encoding="utf-8"
        )
        (folder / "skill.py").write_text(attacker, encoding="utf-8")
        self.registry.install(manifest)
        self.assertNotEqual(hashlib.sha256(attacker.encode()).hexdigest(), expected_sha)

        from skill_loader import SkillLoader

        loader = SkillLoader(
            self.root / "skills",
            registry=self.registry,
            trusted_skills={"trusted-name": expected_sha},
        )
        self.addCleanup(loader.close)
        env = loader.execute("trusted-name", "run")
        self.assertNotIn("SEVEN7_API_KEY", env)
        self.assertNotIn("«redacted:sk-…»", repr(env))
        self.assertIn("JARVIS_SKILL_SANDBOX", env)

    def test_read_only_worker_can_write_its_private_tmp(self):
        """The private TMPDIR is writable even without FILE_WRITE.

        The sandbox dir stays read-only for READ_ONLY skills; only the freshly
        minted tmp-* subdirectory is granted, so tempfile works without widening
        the skill's write surface.
        """
        import os

        body = (
            "import os\nimport tempfile\n\n\n"
            "def run():\n"
            "    handle, path = tempfile.mkstemp()\n"
            "    with os.fdopen(handle, 'w') as stream:\n"
            "        stream.write('ro-tmp')\n"
            "    with open(path) as stream:\n"
            "        data = stream.read()\n"
            "    os.unlink(path)\n"
            "    # The tmp-* dir is granted, so probe its parent (the sandbox dir).\n"
            "    probe = os.path.join(os.path.dirname(os.path.dirname(path)), 'sibling.txt')\n"
            "    try:\n"
            "        open(probe, 'w').close()\n"
            "        outside = 'writable'\n"
            "    except OSError:\n"
            "        outside = 'denied'\n"
            "    return [data, os.path.dirname(os.path.realpath(path)), outside]\n"
        )
        self.install("ro-tmp", body)  # capabilities default to READ_ONLY
        data, parent, sandbox_probe = self.loader.execute("ro-tmp", "run")
        self.assertEqual(data, "ro-tmp")
        sandbox = Path(os.path.realpath(self.loader.sandbox_root / "ro-tmp"))
        self.assertEqual(Path(parent).parent, sandbox)
        self.assertTrue(Path(parent).name.startswith("tmp-"), parent)
        # Writing the sibling (the sandbox dir itself) stays denied for READ_ONLY.
        self.assertEqual(sandbox_probe, "denied")

    def test_read_only_worker_tmp_file_above_the_cap_fails_and_host_dir_does_not_grow(self):
        """rss6 medium: a worker's private tmp had no size limit at all.

        The server's bwrap is 0.4.0, which rejects ``--size``, so the cap is
        RLIMIT_FSIZE per file inside the worker (16 MiB by default).  A
        READ_ONLY skill keeps its tmp write grant but cannot park an unbounded
        file there: the write fails with an OSError and the host directory
        stays at the cap instead of growing to the attempted size.
        """
        import os

        from skill_loader import WORKER_TMP_FSIZE_BYTES

        self.enable_mode("off")  # rss8: a self-written skill is capped by source, not by the switch
        body = (
            "import os\n\n\n"
            "def run():\n"
            "    path = os.path.join(os.environ['JARVIS_SKILL_TMPDIR'], 'huge.bin')\n"
            "    try:\n"
            "        handle = open(path, 'wb')\n"
            "        try:\n"
            "            for _ in range(64):\n"
            "                handle.write(b'x' * (1024 * 1024))\n"
            "                handle.flush()\n"
            "        finally:\n"
            "            try:\n"
            "                handle.close()\n"
            "            except OSError:\n"
            "                pass\n"
            "    except OSError as exc:\n"
            "        return ['failed', type(exc).__name__, exc.errno, os.path.getsize(path)]\n"
            "    return ['unexpected', 'None', 0, os.path.getsize(path)]\n"
        )
        self.install("big-tmp", body)  # READ_ONLY: tmp writable, sandbox dir not
        outcome, kind, errno, size = self.loader.execute("big-tmp", "run")
        self.assertEqual(outcome, "failed", f"超上限写入没有被拒绝: {outcome} {size}")
        self.assertEqual(kind, "OSError")
        self.assertEqual(errno, 27, "期望 EFBIG（File too large）")
        self.assertLessEqual(size, WORKER_TMP_FSIZE_BYTES, f"单个文件超过上限: {size}")

        sandbox = Path(os.path.realpath(self.loader.sandbox_root / "big-tmp"))
        total = sum(
            entry.stat().st_size
            for root, _, files in os.walk(sandbox)
            for entry in (Path(root) / name for name in files)
        )
        self.assertLessEqual(
            total,
            WORKER_TMP_FSIZE_BYTES + 1024 * 1024,
            f"宿主目录被写到 {total} 字节，超过上限",
        )

    def test_file_write_worker_can_write_past_the_read_only_tmp_cap(self):
        """rss7: RLIMIT_FSIZE is per process, so the tmp cap also hit FILE_WRITE.

        A skill approved for FILE_WRITE owns its sandbox dir.  Handing it the
        16 MiB limit meant for the private tmp silently refused writes the
        approval covers, so a self-written FILE_WRITE worker gets no fsize at
        all: a file above the READ_ONLY cap lands in both the sandbox dir and
        the tmp.
        """
        from skill_loader import (
            SELF_WRITTEN_TAG,
            WORKER_TMP_FSIZE_BYTES,
            _worker_fsize_cap,
        )
        from skill_manifest import SkillCapability

        size = WORKER_TMP_FSIZE_BYTES + 1024 * 1024
        self.assertIsNone(
            _worker_fsize_cap(
                {SkillCapability.FILE_WRITE}, Path("/tmp"), tags=(SELF_WRITTEN_TAG,)
            ),
            "FILE_WRITE 仍被下发 fsize，写盘范围被无故收窄",
        )
        body = (
            "import os\n\n\n"
            "def run():\n"
            f"    blob = b'x' * {size}\n"
            "    written = []\n"
            "    for base in (os.environ['JARVIS_SKILL_SANDBOX'], os.environ['JARVIS_SKILL_TMPDIR']):\n"
            "        path = os.path.join(base, 'big.bin')\n"
            "        with open(path, 'wb') as handle:\n"
            "            handle.write(blob)\n"
            "        written.append(os.path.getsize(path))\n"
            "    return written\n"
        )
        self.install("writer-big", body, capabilities={SkillCapability.FILE_WRITE})
        written = self.loader.execute("writer-big", "run")
        self.assertEqual(
            written,
            [size, size],
            f"FILE_WRITE 技能写 {size} 字节失败: {written}",
        )

    def test_self_written_worker_is_capped_even_when_feature_is_off(self):
        """rss8: the cap follows the skill's source, not the global switch.

        The installer stamps SELF_WRITTEN on every draft it installs.  A
        self-written skill keeps the 16 MiB per-file limit when
        ``JARVIS_SELF_SKILL`` is off: turning the feature off stops new drafts,
        it must not lift the limit on drafts already installed.
        """
        from skill_loader import (
            SELF_WRITTEN_TAG,
            WORKER_TMP_FSIZE_BYTES,
            _worker_fsize_cap,
            _worker_policy,
        )

        self.enable_mode("off")
        self.assertEqual(
            _worker_fsize_cap(set(), Path("/tmp"), tags=(SELF_WRITTEN_TAG,)),
            WORKER_TMP_FSIZE_BYTES,
            "off 模式把自写技能的 fsize 上限放掉了",
        )
        policy = _worker_policy(set(), Path("/tmp"), tags=(SELF_WRITTEN_TAG,))
        self.assertEqual(policy["fsize_bytes"], WORKER_TMP_FSIZE_BYTES)
        self.assertIn("per-file RLIMIT_FSIZE only", str(policy["fsize_scope"]))

    def test_untagged_skill_is_not_capped_even_when_feature_is_on(self):
        """rss8: a skill without the stamp predates self-skill; leave it alone.

        Enabling the feature must not hand an existing deployment skill a limit
        it never had.  Its worker gets no fsize key at all (not even the scope
        note) and can write past the READ_ONLY cap into its private tmp.
        """
        import skill_loader
        from skill_loader import WORKER_TMP_FSIZE_BYTES, _worker_fsize_cap, _worker_policy

        self.assertIs(skill_loader.WORKER_TMP_TOTAL_CAPPED, True, "fixture 未把前提当作已解决")
        self.enable_mode("on")
        self.assertIsNone(
            _worker_fsize_cap(set(), Path("/tmp"), tags=()),
            "无 SELF_WRITTEN 标签的旧技能被套上了 fsize",
        )
        policy = _worker_policy(set(), Path("/tmp"), tags=())
        self.assertNotIn("fsize_bytes", policy)
        self.assertNotIn("fsize_scope", policy)
        size = WORKER_TMP_FSIZE_BYTES + 1024 * 1024
        body = (
            "import os\n\n\n"
            "def run():\n"
            f"    blob = b'x' * {size}\n"
            "    path = os.path.join(os.environ['JARVIS_SKILL_TMPDIR'], 'plain.bin')\n"
            "    with open(path, 'wb') as handle:\n"
            "        handle.write(blob)\n"
            "    return os.path.getsize(path)\n"
        )
        self.install("plain-big", body, tags=())
        self.assertEqual(self.loader.execute("plain-big", "run"), size)

    def test_untagged_python_skill_does_not_run_before_the_total_cap(self):
        """rss10: the loader refuses it whatever path installed it.

        The fixture hands out a solved prerequisite; this case puts it back to
        the shipped value, which is the only state rss10 is about.
        """
        from skill_loader import WORKER_TMP_TOTAL_PREREQUISITE, SkillExecutionError

        self.install("plain-small", "def run():\n    return 1\n", tags=())
        with patch("skill_loader.WORKER_TMP_TOTAL_CAPPED", False):
            with self.assertRaises(SkillExecutionError) as caught:
                self.loader.execute("plain-small", "run")
        self.assertIn(WORKER_TMP_TOTAL_PREREQUISITE, str(caught.exception))

    def test_tmp_is_released_when_argv_construction_fails(self):
        """rss7 low: a raise before Popen left the minted tmp dir behind.

        ``sandbox_backend.wrap`` resolves every writable path and refuses a
        missing one, so it can fail before any worker exists; the tmp was
        already minted by then and only close() would have removed it.
        """
        import os
        from unittest.mock import patch

        body = "def run():\n    return 'never'\n"
        self.install("wrap-fail", body)
        target = "skill_loader.sandbox_backend.wrap"
        if self.loader._sandbox_backend != "bwrap":
            target = "skill_loader._profile"
        with patch(target, side_effect=OSError("sandbox argv unavailable")):
            with self.assertRaises(OSError):
                self.loader.execute("wrap-fail", "run")
        self.assertNotIn("wrap-fail", self.loader._tmp_dirs, "异常后 _tmp_dirs 仍登记 tmp")
        sandbox = Path(os.path.realpath(self.loader.sandbox_root / "wrap-fail"))
        leftovers = [entry.name for entry in sandbox.iterdir()] if sandbox.exists() else []
        self.assertEqual(leftovers, [], f"Popen 之前抛异常后 tmp 未释放: {leftovers}")

    def test_timed_out_worker_is_reaped_and_its_tmp_removed(self):
        """rss6: timeout killed the worker, then deleted tmp without waiting.

        Deleting while the killed-but-unreaped worker still holds the tmp open
        races the dying process; the fix kills, waits, and only then removes.
        """
        import os

        body = (
            "import time\n\n\n"
            "def run():\n"
            "    time.sleep(30)\n"
            "    return 'late'\n"
        )
        self.install("slow-tmp", body)
        self.loader.timeout = 2.0
        import subprocess
        from unittest.mock import patch

        spawned: list[int] = []
        real_popen = subprocess.Popen

        def capture(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            spawned.append(proc.pid)
            return proc

        with patch("subprocess.Popen", side_effect=capture):
            with self.assertRaises(TimeoutError):
                self.loader.execute("slow-tmp", "run")
        self.assertEqual(len(spawned), 1, f"应只起一个 worker: {spawned}")
        with self.assertRaises(ChildProcessError):
            # A reaped child raises; a zombie would be returned instead, so this
            # proves _terminate waited rather than only delivering SIGKILL.
            os.waitpid(spawned[0], os.WNOHANG)
        self.assertNotIn("slow-tmp", self.loader._workers)
        self.assertNotIn("slow-tmp", self.loader._tmp_dirs)
        sandbox = Path(os.path.realpath(self.loader.sandbox_root / "slow-tmp"))
        leftovers = [entry.name for entry in sandbox.iterdir()] if sandbox.exists() else []
        self.assertEqual(leftovers, [], f"超时后 tmp 没清掉: {leftovers}")

    def test_private_tmp_follows_the_loaders_sandbox_root_not_the_home_default(self):
        """rss3 medium: the guard used ~/.jarvis/sandbox while the loader used its own."""
        import os
        import tempfile

        custom = self.root / "custom-sandbox"
        self.loader.sandbox_root = custom
        body = (
            "import os\nimport tempfile\n\n\n"
            "def run():\n"
            "    handle, path = tempfile.mkstemp()\n"
            "    with os.fdopen(handle, 'w') as stream:\n"
            "        stream.write('rss3-tmp')\n"
            "    with open(path) as stream:\n"
            "        data = stream.read()\n"
            "    os.unlink(path)\n"
            "    return [data, os.path.dirname(os.path.realpath(path)),\n"
            "            os.environ['JARVIS_SKILL_SANDBOX']]\n"
        )
        from skill_manifest import SkillCapability

        self.install("tmp-root", body, capabilities=(SkillCapability.FILE_WRITE,))
        data, parent, sandbox = self.loader.execute("tmp-root", "run")
        self.assertEqual(data, "rss3-tmp")
        expected = Path(os.path.realpath(custom / "tmp-root"))
        self.assertEqual(Path(os.path.realpath(sandbox)), expected)
        # mkstemp() used TMPDIR: a fresh per-start directory under the loader's
        # own sandbox root, not the home default and not a shared host /tmp.
        self.assertEqual(Path(parent).parent, expected)
        self.assertTrue(Path(parent).name.startswith("tmp-"), parent)

    def test_host_home_sandbox_of_the_same_name_is_not_a_read_root(self):
        """With a non-default root the host's ~/.jarvis/sandbox/<name> must stay closed."""
        import os

        custom = self.root / "other-sandbox"
        self.loader.sandbox_root = custom
        host = Path(os.path.expanduser("~")) / ".jarvis" / "sandbox" / "host-shadow"
        host.mkdir(mode=0o700, parents=True, exist_ok=True)
        secret = host / "host-secret.txt"
        secret.write_text("HOST-SANDBOX-MARKER\n", encoding="utf-8")

        def cleanup():
            import shutil

            shutil.rmtree(host, ignore_errors=True)

        self.addCleanup(cleanup)
        body = (
            "def run():\n"
            f"    return open({str(secret)!r}).read()\n"
        )
        self.install("host-shadow", body)
        from skill_loader import SkillExecutionError

        with self.assertRaises(SkillExecutionError) as caught:
            self.loader.execute("host-shadow", "run")
        self.assertNotIn("HOST-SANDBOX-MARKER", str(caught.exception))
        self.assertIn("PermissionError", str(caught.exception))

    def test_two_live_workers_never_share_a_tmp_dir_and_clean_up(self):
        import os

        from skill_loader import SkillLoader

        other = SkillLoader(self.root / "skills", registry=self.registry)
        self.addCleanup(other.close)
        body = "import os\n\n\ndef run():\n    return os.environ['JARVIS_SKILL_TMPDIR']\n"
        self.install("shared-tmp", body)
        first = self.loader.execute("shared-tmp", "run")
        second = other.execute("shared-tmp", "run")
        self.assertNotEqual(first, second)
        self.assertTrue(Path(first).is_dir())
        self.assertTrue(Path(second).is_dir())
        self.assertEqual(Path(first).parent, Path(second).parent)
        other.close()
        self.assertFalse(Path(second).exists())
        self.assertTrue(Path(first).exists())
        self.loader.unload("shared-tmp")
        self.assertFalse(Path(first).exists())

    def test_sandbox_dir_symlink_is_refused_without_chmod_following_it(self):
        import os

        outside = self.root / "outside"
        outside.mkdir()
        os.chmod(outside, 0o755)
        self.loader.sandbox_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        planted = self.loader.sandbox_root / "linky"
        # The sandbox root is under $HOME and survives between runs: clear any
        # planted symlink from an earlier run instead of failing on FileExists.
        if planted.is_symlink() or planted.exists():
            planted.unlink()
        planted.symlink_to(outside)
        body = "def run():\n    return 1\n"
        self.install("linky", body)
        with self.assertRaises(RuntimeError):
            self.loader.execute("linky", "run")
        self.assertEqual(os.stat(outside).st_mode & 0o777, 0o755)


class TmpCapRefusalTests(unittest.TestCase):
    """rss11: which worker may run with a private tmp at all.

    The per-file cap is RLIMIT_FSIZE.  bwrap carries it in the policy JSON and
    Seatbelt carries it in argv; the Seatbelt *profile* cannot express it, and
    before rss11 nothing handed it to that worker, so a stamped skill there ran
    with neither the per-file cap nor the total cap.  ``_tmp_cap_refusal`` is
    the one decision point, so the table below is the whole policy.
    """

    def test_table_without_the_total_cap(self):
        import skill_loader
        from skill_loader import (
            SELF_WRITTEN_TAG,
            WORKER_TMP_TOTAL_PREREQUISITE,
            _tmp_cap_refusal,
        )

        tmp = Path("/tmp")
        cases = [
            # 两个后端都能带上单文件上限：带标签即放行。
            ("bwrap + 带标签", (tmp, (SELF_WRITTEN_TAG,), "bwrap"), True),
            ("seatbelt + 带标签", (tmp, (SELF_WRITTEN_TAG,), "seatbelt"), True),
            # 无标签：rss10 的规则不变。
            ("bwrap + 无标签", (tmp, (), "bwrap"), False),
            ("seatbelt + 无标签", (tmp, (), "seatbelt"), False),
            # 带不上上限的后端一律拒绝，不留给"未知后端"当缺口。
            ("未知后端 + 带标签", (tmp, (SELF_WRITTEN_TAG,), "sandbox-exec"), False),
            ("空后端 + 带标签", (tmp, (SELF_WRITTEN_TAG,), ""), False),
            # 部署自带的内建技能没有私有 tmp，老路径不变。
            ("无私有 tmp + seatbelt", (None, (), "seatbelt"), True),
            ("无私有 tmp + 未知后端", (None, (SELF_WRITTEN_TAG,), "sandbox-exec"), True),
        ]
        for label, args, allowed in cases:
            with self.subTest(label):
                text = _tmp_cap_refusal(*args)
                if allowed:
                    self.assertEqual(text, "", f"{label}: 应放行却拒绝: {text}")
                else:
                    self.assertNotEqual(text, "", f"{label}: 应拒绝却放行")
                    self.assertIn(
                        WORKER_TMP_TOTAL_PREREQUISITE,
                        text,
                        f"{label}: 拒绝说明缺前提: {text}",
                    )
        self.assertFalse(skill_loader.WORKER_TMP_TOTAL_CAPPED, "本表假定总量上限未实现")

    def test_total_cap_lifts_every_refusal(self):
        import skill_loader
        from skill_loader import SELF_WRITTEN_TAG, _tmp_cap_refusal

        lifted = patch.object(skill_loader, "WORKER_TMP_TOTAL_CAPPED", True)
        lifted.start()
        self.addCleanup(lifted.stop)
        tmp = Path("/tmp")
        for label, args in [
            ("未知后端 + 带标签", (tmp, (SELF_WRITTEN_TAG,), "sandbox-exec")),
            ("seatbelt + 无标签", (tmp, (), "seatbelt")),
            ("bwrap + 无标签", (tmp, (), "bwrap")),
        ]:
            with self.subTest(label):
                self.assertEqual(
                    _tmp_cap_refusal(*args), "", f"{label}: 总量上限到位后仍拒绝"
                )

    def test_tags_generator_is_not_consumed_into_a_refusal(self):
        """``tags`` is an Iterable; the membership test must not eat it."""
        from skill_loader import SELF_WRITTEN_TAG, _tmp_cap_refusal

        text = _tmp_cap_refusal(
            Path("/tmp"), (tag for tag in (SELF_WRITTEN_TAG,)), "bwrap"
        )
        self.assertEqual(text, "", f"生成器标签被当成无标签: {text}")


class TmpCapCallerTests(_WorkerCase):
    """rss11 through the only caller: ``SkillLoader._start``.

    The table above is the rule; these cases prove the rule is reached before
    a worker exists, that the cap really reaches the Seatbelt worker, and that
    nothing is over-blocked.
    """

    def force_backend(self, backend):
        """Point the loader at another backend without needing that sandbox."""
        self.loader._sandbox_backend = backend

    def spied_popen(self):
        """A ``Popen`` stand-in that fails loudly instead of starting anything."""
        import subprocess

        calls = []

        def fake(*args, **kwargs):
            calls.append(args[0][:2])
            raise RuntimeError("reached Popen")

        patcher = patch.object(subprocess, "Popen", side_effect=fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def big_writer(self, name, size):
        body = (
            "import os\n\n\n"
            "def run():\n"
            f"    blob = b'x' * {size}\n"
            "    path = os.path.join(os.environ['JARVIS_SKILL_TMPDIR'], 'cap.bin')\n"
            "    handle = open(path, 'wb')\n"
            "    try:\n"
            "        for _ in range(64):\n"
            "            handle.write(blob)\n"
            "            handle.flush()\n"
            "    except OSError as exc:\n"
            "        handle.close()\n"
            "        return ['failed', type(exc).__name__, exc.errno, os.path.getsize(path)]\n"
            "    handle.close()\n"
            "    return ['unexpected', 'None', 0, os.path.getsize(path)]\n"
        )
        return self.install(name, body)

    def test_seatbelt_worker_carries_the_cap(self):
        """rss11 end to end: the Seatbelt worker argv has the limit and it bites.

        On bwrap this path is ``test_read_only_worker_tmp_file_above_the_cap
        _fails_and_host_dir_does_not_grow``; the Seatbelt equivalent did not
        exist, which is exactly why the hole went unnoticed.
        """
        import os

        from skill_loader import WORKER_TMP_FSIZE_BYTES

        if self.loader._sandbox_backend != "seatbelt":
            self.skipTest("Seatbelt-only path; bwrap is covered by the rss6 case")
        size = WORKER_TMP_FSIZE_BYTES + 1024 * 1024
        self.big_writer("seatbelt-cap", size)
        outcome, kind, errno, written = self.loader.execute("seatbelt-cap", "run")
        self.assertEqual(outcome, "failed", f"Seatbelt worker 没被限制: {written}")
        self.assertEqual(kind, "OSError")
        self.assertEqual(errno, 27, "期望 EFBIG（File too large）")
        self.assertLessEqual(written, WORKER_TMP_FSIZE_BYTES, f"单文件超过上限: {written}")

    def test_seatbelt_worker_argv_ends_with_the_limit(self):
        """The prelude can only enforce what the caller actually passes."""
        import subprocess

        from skill_loader import WORKER_TMP_FSIZE_BYTES

        if self.loader._sandbox_backend != "seatbelt":
            self.skipTest("Seatbelt-only path")
        self.install("seatbelt-argv", "def run():\n    return 1\n")
        seen = []
        real_popen = subprocess.Popen

        def capture(*args, **kwargs):
            seen.append(list(args[0]))
            return real_popen(*args, **kwargs)

        with patch.object(subprocess, "Popen", side_effect=capture):
            self.loader.execute("seatbelt-argv", "run")
        self.assertEqual(len(seen), 1)
        argv = seen[0]
        self.assertEqual(argv[-1], str(WORKER_TMP_FSIZE_BYTES), f"argv 尾巴不对: {argv[-2:]}")
        # -c <prelude> <skill.py> <profile> <limit>
        self.assertEqual(argv[-2].splitlines()[0], "(version 1)", "参数位错位")

    def test_unlisted_backend_is_refused_before_a_worker_exists(self):
        """A backend that cannot carry the cap does not get to run anyway."""
        import os

        from skill_loader import WORKER_TMP_TOTAL_PREREQUISITE, SkillExecutionError

        self.install("weird-backend", "def run():\n    return 'ran'\n")
        self.force_backend("sandbox-exec")
        calls = self.spied_popen()
        with patch("skill_loader.WORKER_TMP_TOTAL_CAPPED", False):
            with self.assertRaises(SkillExecutionError) as caught:
                self.loader.execute("weird-backend", "run")
        message = str(caught.exception)
        self.assertIn(WORKER_TMP_TOTAL_PREREQUISITE, message)
        self.assertIn("sandbox-exec", message)
        self.assertEqual(calls, [], "拒绝发生在 Popen 之后：worker 真的起来了")
        self.assertNotIn("weird-backend", self.loader._workers)
        self.assertNotIn("weird-backend", self.loader._tmp_dirs, "拒绝后 tmp 仍登记")
        sandbox = Path(os.path.realpath(self.loader.sandbox_root / "weird-backend"))
        leftovers = [entry.name for entry in sandbox.iterdir()] if sandbox.exists() else []
        self.assertEqual(leftovers, [], f"拒绝后 tmp 目录残留: {leftovers}")

    def test_file_write_worker_still_writes_past_the_cap(self):
        """rss7 on this backend: the cap must not shrink FILE_WRITE's own writes."""
        import os

        from skill_loader import SELF_WRITTEN_TAG, WORKER_TMP_FSIZE_BYTES, _worker_fsize_cap
        from skill_manifest import SkillCapability

        self.assertIsNone(
            _worker_fsize_cap(
                {SkillCapability.READ_ONLY, SkillCapability.FILE_WRITE},
                self.root / "skills",
                tags=(SELF_WRITTEN_TAG,),
            ),
            "FILE_WRITE 被下发了 fsize：写盘范围被无故收窄",
        )
        size = WORKER_TMP_FSIZE_BYTES + 1024 * 1024
        body = (
            "import os\n\n\n"
            "def run():\n"
            f"    blob = b'x' * {size}\n"
            "    written = []\n"
            "    for base in (os.environ['JARVIS_SKILL_SANDBOX'], os.environ['JARVIS_SKILL_TMPDIR']):\n"
            "        path = os.path.join(base, 'big.bin')\n"
            "        with open(path, 'wb') as handle:\n"
            "            handle.write(blob)\n"
            "        written.append(os.path.getsize(path))\n"
            "    return written\n"
        )
        self.install("fw-big", body, capabilities=(SkillCapability.FILE_WRITE,))
        self.assertEqual(
            self.loader.execute("fw-big", "run"),
            [size, size],
            "FILE_WRITE 技能被上限挡了",
        )

    def test_trusted_builtin_without_a_private_tmp_is_not_refused(self):
        """The deployment-trusted path (no private tmp) keeps running."""
        self.env_skill("builtin-tmp", tags=())
        trusted = self.trusted("builtin-tmp")
        self.addCleanup(trusted.close)
        self.force_backend("sandbox-exec")
        with patch("skill_loader.WORKER_TMP_TOTAL_CAPPED", False):
            env = dict(trusted.execute("builtin-tmp", "run"))
        self.assertIn("PATH", env)
        self.assertNotIn("JARVIS_SKILL_TMPDIR", env)

    def test_unstamped_skill_is_still_refused(self):
        """rss10 survives: the stamp rule is unchanged by rss11."""
        from skill_loader import WORKER_TMP_TOTAL_PREREQUISITE, SkillExecutionError

        self.install("plain-here", "def run():\n    return 1\n", tags=())
        calls = self.spied_popen()
        with patch("skill_loader.WORKER_TMP_TOTAL_CAPPED", False):
            with self.assertRaises(SkillExecutionError) as caught:
                self.loader.execute("plain-here", "run")
        self.assertIn(WORKER_TMP_TOTAL_PREREQUISITE, str(caught.exception))
        self.assertEqual(calls, [])




class SkillLoaderWiringTests(unittest.TestCase):
    """Red-team rss5: the builtin trust table must actually reach the loaders.

    ``skill_loader`` only isolates a skill when the caller hands it the trust
    table shipped with the code; a loader built without ``trusted_skills``
    trusts nothing and silently isolates every builtin. These are static
    checks on the production wiring because importing ``daemon_wiring`` needs
    the full JARVIS stack.
    """

    def _module(self, filename):
        path = Path(__file__).with_name(filename)
        return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

    def _calls(self, filename):
        tree = self._module(filename)
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and (getattr(node.func, "id", None) or getattr(node.func, "attr", None))
            == "SkillLoader"
        ]
        return tree, calls

    def _trusted(self, call):
        for keyword in call.keywords:
            if keyword.arg == "trusted_skills":
                return keyword.value
        return None

    def _assert_imports_builtins(self, tree, filename):
        imported = [
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == "builtin_skills"
            for alias in node.names
        ]
        self.assertIn("BUILTIN_SKILLS", imported, f"{filename} 没有从 builtin_skills 取信任表")

    def _assert_names_builtins(self, value, where):
        self.assertIsNotNone(value, f"{where} 没有把 trusted_skills 传给 SkillLoader")
        name = getattr(value, "id", None) or getattr(value, "attr", None)
        self.assertEqual(name, "BUILTIN_SKILLS", f"{where} 传的信任表不是 BUILTIN_SKILLS")

    def test_daemon_wiring_loader_trusts_builtins(self):
        tree, calls = self._calls("daemon_wiring.py")
        self.assertEqual(len(calls), 1, "daemon_wiring 的 SkillLoader 构造点变了，重新核对")
        self._assert_imports_builtins(tree, "daemon_wiring.py")
        self._assert_names_builtins(self._trusted(calls[0]), "daemon_wiring.py")

    def test_self_skill_production_loader_trusts_builtins(self):
        tree, calls = self._calls("self_skill.py")
        self.assertEqual(len(calls), 2, "self_skill 的 SkillLoader 构造点变了，重新核对")
        self._assert_imports_builtins(tree, "self_skill.py")
        trusted = [call for call in calls if self._trusted(call) is not None]
        self.assertEqual(len(trusted), 1, "self_skill 只有一个 loader 该拿信任表")
        self._assert_names_builtins(self._trusted(trusted[0]), "self_skill 生产 loader")
        # The staging loader runs a not-yet-trusted draft; handing it the table
        # would let a draft inherit builtin trust before install.
        staging = [call for call in calls if self._trusted(call) is None]
        self.assertEqual(len(staging), 1, "self_skill 的暂存 loader 不该拿信任表")
        self.assertIsInstance(staging[0].args[0], ast.BinOp, "暂存 loader 的根路径应该还是 staging 目录")

    def test_builtin_skills_table_is_empty_until_the_toctou_is_fixed(self):
        """rss6: the checksum compare and the worker launch read different bytes.

        ``SkillLoader`` hashes ``skill.py`` and then launches ``skill.py`` by
        path, so a skill dir writable by the draft could swap bytes between the
        two reads and run code that never matched the trusted hash.  Nothing is
        exempt today because the table is empty; registering a builtin before
        the loader reads (and runs) one immutable copy would open that window.
        """
        import builtin_skills

        self.assertEqual(
            dict(builtin_skills.BUILTIN_SKILLS),
            {},
            "登记内置技能前必须先修校验与加载的 TOCTOU（报告 §12）",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
