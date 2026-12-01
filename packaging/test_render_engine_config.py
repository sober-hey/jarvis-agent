"""Tests for scripts/render_engine_config.py (delegation-aux)."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "render_engine_config.py"
TEMPLATE = REPO_ROOT / "deploy" / "engine-config.template.yaml"
UPSTREAM = REPO_ROOT / "components" / "agent_engine" / "upstream"

_spec = importlib.util.spec_from_file_location("render_engine_config", SCRIPT)
assert _spec and _spec.loader
rec = importlib.util.module_from_spec(_spec)
sys.modules["render_engine_config"] = rec
_spec.loader.exec_module(rec)

SENTINEL = "SENTINEL-do-not-leak-9f2b7c"


def _engine_python() -> str:
    """Interpreter able to import the engine's third-party deps (ruamel.yaml).

    The documented harness (engine-venv python) has them; a bare venv such as
    /opt/jarvis/.venv (pytest) does not, so fall back to the repo-local runtime
    venv instead of failing on a missing module.
    """

    def ok(exe: str) -> bool:
        try:
            # 探针要 import 引擎的工具链（会拉 psutil 等引擎运行依赖），只认装全了引擎依赖的解释器；
            # 测试用 venv 只有 ruamel 没有 psutil，拿它跑会假失败。
            proc = subprocess.run([exe, "-c", "import ruamel.yaml, psutil"], capture_output=True)
        except OSError:
            return False
        return proc.returncode == 0

    if ok(sys.executable):
        return sys.executable
    candidates = (
        REPO_ROOT / "packaging" / "runtime" / "engine-venv" / "bin" / "python3",
        Path("/opt/jarvis/packaging/runtime/engine-venv/bin/python3"),
    )
    for cand in candidates:
        if cand.exists() and ok(str(cand)):
            return str(cand)
    raise AssertionError("no interpreter can import ruamel.yaml; engine deps missing")


def _keys(tmp: Path) -> dict[str, str]:
    """Create 0600 fake key files and return the env override mapping."""
    env = {}
    for idx, name in enumerate(rec.KEY_FILES):
        path = tmp / f"k{idx}.key"
        path.write_text(SENTINEL, encoding="utf-8")
        os.chmod(path, 0o600)
        env[rec.KEY_FILES[name][0]] = str(path)
        env[name] = SENTINEL  # key_env 真值：让引擎 probe 能解析出 key（不是模板内容）
    return env


class RenderEngineConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_template_carries_sir_mac_settings(self) -> None:
        doc = rec.load_template(TEMPLATE)
        deleg = doc["delegation"]
        self.assertEqual(deleg["provider"], "jarvis-deepseek")
        self.assertEqual(deleg["model"], "deepseek-flash")
        self.assertEqual(deleg["reasoning_effort"], "max")
        self.assertEqual(deleg["max_spawn_depth"], 2)
        self.assertEqual(deleg["child_timeout_seconds"], 1800)
        self.assertEqual(deleg["max_iterations"], 250)
        self.assertEqual(
            deleg["fallback_providers"],
            [
                {"provider": "jarvis-77api", "model": "deepseek-v4.1-flash"},
                {"provider": "jarvis-dashscope", "model": "qwen-flash"},
            ],
        )
        aux = doc["auxiliary"]
        self.assertEqual(aux["vision"]["model"], "qwen3.8-flash")
        self.assertEqual(aux["vision"]["fallback_chain"][0]["model"], "qwen3-vl-plus")
        self.assertEqual(aux["compression"]["model"], "deepseek-v4-pro")
        self.assertEqual(aux["title_generation"]["language"], "中文")
        self.assertEqual(aux["background_review"]["provider"], "jarvis-deepseek")
        # Slots documented as "leftover/ignored" by upstream (web_extract, session_search) take no
        # config, so they must NOT appear in auxiliary; anything present must be a real slot.
        self.assertEqual(
            set(aux),
            {"vision", "compression", "title_generation", "tts_audio_tags", "background_review"},
        )

    def test_dry_run_ready_and_writes_nothing(self) -> None:
        env = _keys(self.tmp)
        out = self.tmp / "engine-home" / "config.yaml"
        with mock.patch.dict(os.environ, env, clear=False):
            doc, report = rec.render(TEMPLATE)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["not_ready"], [])
        self.assertIn("delegation", doc)
        self.assertFalse(out.exists())

    def test_apply_writes_0600_and_keeps_base_model(self) -> None:
        env = _keys(self.tmp)
        base = self.tmp / "base.yaml"
        base.write_text(
            "model:\n  provider: existing\n  name: deepseek-v4.1-flash\ncompression:\n  enabled: false\n",
            encoding="utf-8",
        )
        out = self.tmp / "engine-home" / "config.yaml"
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertEqual(rec.main(["--base", str(base), "--apply", "--out", str(out)]), 0)
        self.assertTrue(out.exists())
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
        written = rec._load_yaml(out.read_text(encoding="utf-8"))
        # chat path untouched
        self.assertEqual(written["model"]["name"], "deepseek-v4.1-flash")
        self.assertEqual(written["compression"]["enabled"], False)
        # delegation landed
        self.assertEqual(written["delegation"]["max_iterations"], 250)
        self.assertEqual(written["auxiliary"]["vision"]["model"], "qwen3.8-flash")

    def test_secret_value_never_rendered(self) -> None:
        env = _keys(self.tmp)
        out = self.tmp / "config.yaml"
        with mock.patch.dict(os.environ, env, clear=False):
            doc, report = rec.render(TEMPLATE)
            rec.write_config(doc, out)
        blob = out.read_text(encoding="utf-8") + json.dumps(report, ensure_ascii=False)
        self.assertNotIn(SENTINEL, blob)
        # only env var names may appear
        self.assertIn("JARVIS_DEEPSEEK_KEY", out.read_text(encoding="utf-8"))

    def test_apply_refuses_missing_keyfile(self) -> None:
        out = self.tmp / "config.yaml"
        env = {
            override: str(self.tmp / "does-not-exist.key")
            for override, _default in rec.KEY_FILES.values()
        }
        with mock.patch.dict(os.environ, env, clear=False):
            code = rec.main(["--apply", "--out", str(out)])
        self.assertEqual(code, 3)
        self.assertFalse(out.exists())

    def test_insecure_keyfile_mode_rejected(self) -> None:
        env = _keys(self.tmp)
        loose = self.tmp / "loose.key"
        loose.write_text(SENTINEL, encoding="utf-8")
        os.chmod(loose, 0o644)
        env["JARVIS_KEYFILE_77API"] = str(loose)
        with mock.patch.dict(os.environ, env, clear=False):
            _, report = rec.render(TEMPLATE)
        self.assertFalse(report["ok"])
        status = {s["key_env"]: s["status"] for s in report["key_env"]}
        self.assertEqual(status["JARVIS_77API_KEY"], "insecure-mode")

    def test_inline_credential_in_template_rejected(self) -> None:
        bad = self.tmp / "bad.yaml"
        bad.write_text(
            "providers:\n  x:\n    api: https://example.invalid\n    api_key: sk-abcdefgh12345678\n",
            encoding="utf-8",
        )
        with self.assertRaises(rec.TemplateError):
            rec.audit_template(rec.load_template(bad))

    def test_missing_claude_keys_are_optional_and_providers_are_pruned(self) -> None:
        """红队 rc2 low：缺 Claude key 不能让整份 config 的 --apply 失败。"""
        env = _keys(self.tmp)
        for name in rec.OPTIONAL_KEY_ENVS:
            override, _default = rec.KEY_FILES[name]
            env[override] = str(self.tmp / "absent.key")
        out = self.tmp / "engine-home" / "config.yaml"
        with mock.patch.dict(os.environ, env, clear=False):
            doc, report = rec.render(TEMPLATE)
            self.assertTrue(report["ok"], report)
            self.assertEqual(rec.main(["--apply", "--out", str(out)]), 0)
        self.assertIn("jarvis-deepseek", doc["providers"])
        self.assertNotIn("jarvis-77api-claude", doc["providers"])
        self.assertNotIn("jarvis-77api-claude-095", doc["providers"])
        self.assertEqual(
            sorted(report["disabled_providers"]),
            ["jarvis-77api-claude", "jarvis-77api-claude-095"],
        )
        self.assertEqual(report["not_ready"], [])
        written = rec._load_yaml(out.read_text(encoding="utf-8"))
        self.assertNotIn("jarvis-77api-claude", written["providers"])
        # 必需的 key 缺失时仍然拒绝（负控）。
        with mock.patch.dict(
            os.environ, {"JARVIS_KEYFILE_DEEPSEEK": str(self.tmp / "absent.key")}, clear=False
        ):
            _, bad = rec.render(TEMPLATE)
        self.assertFalse(bad["ok"])
        self.assertIn("JARVIS_DEEPSEEK_KEY", bad["not_ready"])

    def test_upstream_accepts_rendered_config(self) -> None:
        """The rendered config must be understood by the engine: providers resolve (base_url,
        api_mode, key from key_env), delegation knobs land, aux slots + fallback parse."""
        env = _keys(self.tmp)
        out = self.tmp / "engine-home" / "config.yaml"
        with mock.patch.dict(os.environ, env, clear=False):
            self.assertEqual(rec.main(["--apply", "--out", str(out)]), 0)
        home = self.tmp / "home"
        home.mkdir()
        (home / "config.yaml").write_bytes(out.read_bytes())
        probe = (
            "import json,os\n"
            "from hermes_cli.runtime_provider import resolve_runtime_provider\n"
            "from hermes_cli.config_providers import get_custom_provider_extra_headers\n"
            "from agent.auxiliary_task_config import _get_auxiliary_task_config\n"
            "from tools.delegate_tool_config import _get_max_spawn_depth,_get_child_timeout,"
            "_get_max_concurrent_children\n"
            "o={'rt':{},'knobs':{'depth':_get_max_spawn_depth(),'timeout':_get_child_timeout(),"
            "'conc':_get_max_concurrent_children()}}\n"
            "for n in ('jarvis-deepseek','jarvis-77api','jarvis-dashscope',"
            "'jarvis-77api-claude','jarvis-77api-claude-095'):\n"
            "    r=resolve_runtime_provider(requested=n)\n"
            "    o['rt'][n]={'base_url':r.get('base_url'),'api_mode':r.get('api_mode'),"
            "'key':bool(r.get('api_key')),"
            "'headers':get_custom_provider_extra_headers(r.get('base_url'))}\n"
            "o['vision']=_get_auxiliary_task_config('vision')\n"
            "print('PROBE='+json.dumps(o))\n"
        )
        run_env = dict(os.environ)
        run_env["PYTHONPATH"] = str(UPSTREAM)
        run_env["HERMES_HOME"] = str(home)
        for key_env in ("JARVIS_77API_CLAUDE_KEY", "JARVIS_77API_CLAUDE_095_KEY"):
            run_env[key_env] = SENTINEL
        run_env.pop("HERMES_IGNORE_USER_CONFIG", None)
        proc = subprocess.run(
            [_engine_python(), "-c", probe],
            capture_output=True,
            text=True,
            env=run_env,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
        line = [line for line in proc.stdout.splitlines() if line.startswith("PROBE=")][-1]
        got = json.loads(line[len("PROBE=") :])
        self.assertEqual(got["rt"]["jarvis-deepseek"]["base_url"], "https://api.deepseek.com")
        self.assertEqual(got["rt"]["jarvis-77api"]["base_url"], "https://77api.top/v1")
        self.assertEqual(got["rt"]["jarvis-77api-claude"]["base_url"], "https://77api.top")
        self.assertEqual(got["rt"]["jarvis-77api-claude"]["api_mode"], "anthropic_messages")
        self.assertEqual(got["rt"]["jarvis-77api-claude-095"]["api_mode"], "anthropic_messages")
        # 红队 rc2 low：缺这两个头上游会 502；probe 必须验到 extra_headers 真被引擎读到。
        for name in ("jarvis-77api-claude", "jarvis-77api-claude-095"):
            headers = got["rt"][name]["headers"]
            self.assertEqual(headers.get("user-agent"), "claude-cli/2.1.0 (external, cli)", headers)
            self.assertEqual(headers.get("x-app"), "cli", headers)
        self.assertTrue(all(v["key"] for v in got["rt"].values()), got["rt"])
        self.assertEqual(got["knobs"], {"depth": 2, "timeout": 1800.0, "conc": 3})
        self.assertEqual(got["vision"]["provider"], "jarvis-dashscope")
        self.assertEqual(got["vision"]["model"], "qwen3.8-flash")
        self.assertEqual(got["vision"]["fallback_chain"][0]["model"], "qwen3-vl-plus")
        # secrets must not leak into the probe output either
        self.assertNotIn(SENTINEL, proc.stdout + proc.stderr)

    def test_template_carries_media_backends(self) -> None:
        doc = rec.load_template(TEMPLATE)
        self.assertEqual(doc["image_gen"]["provider"], "dashscope")
        self.assertEqual(doc["image_gen"]["model"], "qwen-image-3.0")
        self.assertEqual(doc["image_gen"]["dashscope"]["key_env"], "JARVIS_DASHSCOPE_KEY")
        self.assertEqual(doc["video_gen"]["provider"], "dashscope")
        self.assertEqual(doc["video_gen"]["model"], "wan2.7-t2v")
        self.assertEqual(doc["video_gen"]["dashscope"]["key_env"], "JARVIS_DASHSCOPE_KEY")
        self.assertEqual(
            doc["plugins"]["enabled"],
            [
                "image_gen/dashscope",
                "image_gen/token01",
                "video_gen/dashscope",
                "video_gen/token01",
            ],
        )

    def test_plan_engine_plugins_lists_bundled_media_plugins(self) -> None:
        names = [f"{kind}/{p.name}" for kind, p in rec.plan_engine_plugins()]
        self.assertIn("image_gen/dashscope", names)
        self.assertIn("video_gen/dashscope", names)
        for _kind, plugin_dir in rec.plan_engine_plugins():
            self.assertTrue((plugin_dir / "__init__.py").is_file(), plugin_dir)
            self.assertTrue((plugin_dir / "plugin.yaml").is_file(), plugin_dir)

    def test_deploy_engine_plugins_copies_into_home(self) -> None:
        home = self.tmp / "engine-home" / "plugins"
        result = rec.deploy_engine_plugins(home)
        planned = [f"{kind}/{p.name}" for kind, p in rec.plan_engine_plugins()]
        # 部署数 = 计划数（PLUGIN_KINDS 加了 web/guard 之后不再是固定 2）。
        self.assertEqual(result["count"], len(planned))
        self.assertEqual(sorted(result["deployed"]), sorted(planned))
        for required in (
            "image_gen/dashscope",
            "video_gen/dashscope",
            "web/deepseek",
            "guard/readonly",
        ):
            self.assertIn(required, result["deployed"])
        for name in result["deployed"]:
            kind, plugin = name.split("/")
            self.assertTrue((home / kind / plugin / "__init__.py").is_file(), name)
            self.assertTrue((home / kind / plugin / "plugin.yaml").is_file(), name)
        for kind in ("image_gen", "video_gen"):
            dest = home / kind / "dashscope"
            self.assertTrue((dest / "__init__.py").is_file(), dest)
            self.assertTrue((dest / "plugin.yaml").is_file(), dest)
        self.assertEqual(list(home.rglob("__pycache__")), [])

    def test_plan_engine_plugins_skips_plugin_without_init(self) -> None:
        src = self.tmp / "src"
        (src / "image_gen" / "good").mkdir(parents=True)
        (src / "image_gen" / "good" / "__init__.py").write_text("", encoding="utf-8")
        (src / "image_gen" / "nosource").mkdir()
        self.assertEqual(
            [f"{kind}/{p.name}" for kind, p in rec.plan_engine_plugins(src)], ["image_gen/good"]
        )


if __name__ == "__main__":
    unittest.main()


class PruneOnlyMissingTests(unittest.TestCase):
    """红队 rc3 low：只有「文件不存在」才剪枝，其它异常要拦住 --apply。"""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_insecure_optional_key_is_not_pruned_and_blocks_apply(self) -> None:
        env = _keys(self.tmp)
        names = sorted(rec.OPTIONAL_KEY_ENVS)
        missing = "JARVIS_77API_CLAUDE_095_KEY"
        insecure = "JARVIS_77API_CLAUDE_KEY"
        for name in names:
            env[rec.KEY_FILES[name][0]] = str(self.tmp / "absent.key")
        bad = self.tmp / "bad.key"
        bad.write_text(SENTINEL, encoding="utf-8")
        os.chmod(bad, 0o644)  # 权限过宽 = 篡改迹象
        env[rec.KEY_FILES[insecure][0]] = str(bad)
        with mock.patch.dict(os.environ, env, clear=False):
            doc, report = rec.render(TEMPLATE)
            self.assertFalse(report["ok"], report)
            self.assertIn(insecure, report["not_ready"])
            self.assertNotIn(missing, report["not_ready"])  # 真缺文件仍然剪枝
            out = self.tmp / "engine-home" / "config.yaml"
            self.assertNotEqual(rec.main(["--apply", "--out", str(out)]), 0)
            self.assertFalse(out.exists())  # 拒绝写出
        # 权限异常的那条 provider 必须还在（没被静默剪掉）
        self.assertNotIn(missing, report["disabled_providers"])

    def test_pruned_provider_references_are_dropped_everywhere(self) -> None:
        """剪枝后整份 doc 不能留着对它的引用（auxiliary 槽、model.provider）。"""
        env = _keys(self.tmp)
        names = sorted(rec.OPTIONAL_KEY_ENVS)
        for name in names:
            env[rec.KEY_FILES[name][0]] = str(self.tmp / "absent.key")
        base = self.tmp / "base.yaml"
        base.write_text(
            "model:\n"
            "  provider: jarvis-77api-claude\n"
            "  default: deepseek-flash\n"
            "auxiliary:\n"
            "  text:\n"
            "    provider: jarvis-77api-claude-095\n"
            "    model: claude-opus-5-5\n",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, env, clear=False):
            doc, report = rec.render(TEMPLATE, base)
        self.assertTrue(report["ok"], report)
        self.assertEqual(
            sorted(report["disabled_providers"]), ["jarvis-77api-claude", "jarvis-77api-claude-095"]
        )
        # 引用清干净：不留悬空的 provider 名
        self.assertNotIn("provider", doc.get("model", {}))
        self.assertNotIn("provider", doc["auxiliary"]["text"])
        self.assertTrue(any("auxiliary.text" in item for item in report["pruned_references"]))
        # 负控：base 里引用的是没被剪的 provider 时不动它
        self.assertEqual(doc["auxiliary"]["vision"]["provider"], "jarvis-dashscope")


# --- 金字塔分层：守门插件随渲染部署 ---


def test_guard_plugin_is_deployed_by_render():
    spec = importlib.util.spec_from_file_location(
        "rec", Path(__file__).resolve().parent.parent / "scripts" / "render_engine_config.py"
    )
    rec = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rec)
    planned = [f"{kind}/{p.name}" for kind, p in rec.plan_engine_plugins()]
    assert "guard/readonly" in planned
