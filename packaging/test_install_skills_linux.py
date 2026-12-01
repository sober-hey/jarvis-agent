"""scripts/install_skills_linux.py 的测试（全部在临时目录内，无需网络）。

覆盖：
* 四个技能都能装成 active，且能通过 MarkdownSkillRegistry 的 index/正文/引用读到；
* 重复执行幂等（sha256 不变、无 active.previous、无 pending 残留）；
* 缺源码时失败即停，且一个技能都不激活（全有或全无）；
* approve 会拒绝「导入后再改文件」（解释为什么安装器必须先打补丁再 import）；
* 安装器不修改 humanities 的 search.py；
* PolyBrain 的说明书里写明 hermes 限制；humanities 的说明书里写明依赖与人工检索回退；
* gitsec 的 SKILL.md 指向 venv 入口并只写环境变量名，不含任何 token；
* gitsec wrapper 在 venv 缺失时返回 127；
* 源树里的点文件（.env.example 等）不会被装进技能目录；
* 输出里不出现任何形似凭据的串，也不回显环境里的 token；
* 负控：旧的 Mac 版 shell 脚本在 Linux 上会失败（root 错位 + approve 名称不匹配）。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
INSTALLER = REPO / "scripts" / "install_skills_linux.py"
POLYBRAIN_UPSTREAM = REPO / "packaging" / "polybrain_patch" / "upstream" / "orchestrate.py"

# 让测试能直接用 registry 做断言/负控
sys.path.insert(0, str(REPO / "packaging"))
from skill_markdown import MarkdownSkillRegistry  # noqa: E402


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_sources(root: Path) -> Path:
    """在临时目录里造一套最小可用的四技能源码树。"""
    src = root / "src"

    h = src / "humanities-thesis-skill"
    _write(
        h / "SKILL.md",
        "---\nname: humanities-thesis\ndescription: fake humanities thesis skill\n---\n\n"
        "# 人文社科论文\n\nHUMANITIES_BODY 写作方法论\n",
    )
    _write(h / "scripts/search.py", "#!/usr/bin/env python3\nprint('SEARCH_ORIGINAL')\n")
    _write(h / "references/guide.md", "# guide\n")
    _write(h / ".env.example", "CNKI_COOKIE=\nSERPAPI_KEY=\n")  # 点文件，不应被装进去

    p = src / "PolyBrain"
    _write(
        p / "SKILL.md",
        "---\nname: polybrain\ndescription: fake polybrain orchestrator\n---\n\n"
        "# PolyBrain\n\nPOLYBRAIN_BODY 分解路由并行综合校验\n",
    )
    _write(p / "references/orchestration.md", "# orchestration\n")
    # 安装器会在暂存树上套用 packaging/polybrain_patch 的补丁：源码里必须有
    # 与 PATCHES.json 期望 sha256 一致的上游 orchestrate.py，否则补丁会失败即停。
    _write(p / "scripts/orchestrate.py", POLYBRAIN_UPSTREAM.read_text(encoding="utf-8"))

    a = src / "anatomy-1.1.0"
    _write(
        a / "SKILL.md",
        "---\nname: anatomy\ndescription: fake anatomy figures\n---\n\n"
        "# Anatomy\n\nANATOMY_BODY 等轴测机械图\n",
    )
    _write(a / "references/webgl.md", "# webgl ref\nWEBGL_MARKER\n")

    g = src / "gitsec"
    _write(g / "pyproject.toml", "[project]\nname = 'gitsec'\nversion = '1.1.0'\n")
    _write(g / "gitsec/__init__.py", "")
    _write(g / "gitsec/version.py", '__version__ = "1.1.0"\n')
    return src


class InstallerCase(unittest.TestCase):
    def setUp(self) -> None:
        base = tempfile.mkdtemp(prefix="installer-test-", dir=os.environ.get("TMPDIR"))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        self.tmp = Path(base)
        self.home = self.tmp / "home"
        self.src = _make_sources(self.tmp)

    # -- helpers ---------------------------------------------------------
    def _run(self, *extra: str, only: str | None = None, env: dict[str, str] | None = None,
             drop_polybrain_skill: bool = False):
        if drop_polybrain_skill:
            (self.src / "PolyBrain" / "SKILL.md").unlink()
        cmd = [
            sys.executable, str(INSTALLER),
            "--home", str(self.home),
            "--repo", str(REPO),
            "--source", f"humanities={self.src / 'humanities-thesis-skill'}",
            "--source", f"polybrain={self.src / 'PolyBrain'}",
            "--source", f"anatomy={self.src / 'anatomy-1.1.0'}",
            "--source", f"gitsec={self.src / 'gitsec'}",
            "--python", sys.executable,
            "--skip-gitsec-venv",
        ]
        if only:
            cmd += ["--only", only]
        cmd += list(extra)
        run_env = dict(os.environ)
        run_env.pop("PYTHONPATH", None)
        if env:
            run_env.update(env)
        return subprocess.run(cmd, capture_output=True, text=True, env=run_env)

    def _registry(self) -> MarkdownSkillRegistry:
        return MarkdownSkillRegistry(self.home / "skills_md")

    def _active_shas(self) -> dict[str, str]:
        return {r.name: r.sha256 for r in self._registry().list_skills() if r.status == "active"}

    def _active_text(self, name: str, relpath: str) -> str:
        return (self.home / "skills_md" / name / "active" / relpath).read_text(encoding="utf-8")

    # -- tests -----------------------------------------------------------
    def test_installs_all_four_and_activates(self) -> None:
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        shas = self._active_shas()
        self.assertEqual(
            set(shas),
            {"humanities-thesis", "polybrain", "anatomy", "gitsec"},
        )
        for name in shas:
            self.assertTrue(self._active_text(name, "SKILL.md").strip())
        self.assertIn("gitsec", result.stdout)
        # 没有半成品
        self.assertFalse(list((self.home / "skills_md").rglob("pending")))

    def test_rerun_is_idempotent(self) -> None:
        first = self._run()
        self.assertEqual(first.returncode, 0, first.stderr)
        shas_first = self._active_shas()
        ledger_first = json.loads((self.home / "skills_md" / "registry.json").read_text("utf-8"))

        second = self._run()
        self.assertEqual(second.returncode, 0, second.stderr)
        shas_second = self._active_shas()

        self.assertEqual(shas_first, shas_second, "重复执行 sha 变了，不幂等")
        records = self._registry().list_skills()
        self.assertEqual(len(records), 4, "重复执行出现 pending/active 双记录")
        self.assertTrue(all(r.status == "active" for r in records))
        self.assertFalse(list((self.home / "skills_md").rglob("active.previous")))
        # imported_at 会变，但内容 sha 必须一致
        ledger_second = json.loads((self.home / "skills_md" / "registry.json").read_text("utf-8"))
        for name in ledger_first:
            self.assertEqual(
                ledger_first[name]["active"]["sha256"],
                ledger_second[name]["active"]["sha256"],
            )

    def test_missing_source_fails_fast_and_activates_nothing(self) -> None:
        result = self._run(drop_polybrain_skill=True)
        self.assertNotEqual(result.returncode, 0)
        combined = result.stdout + result.stderr
        self.assertIn("polybrain", combined)
        self.assertIn("SKILL.md", combined)
        # 全有或全无：一个都没被激活
        self.assertFalse((self.home / "skills_md" / "registry.json").exists())
        self.assertFalse(list((self.home / "skills_md").rglob("active")))

    def test_approve_rejects_post_import_modification(self) -> None:
        reg = self._registry()
        reg.import_skill(self.src / "PolyBrain")
        pending_md = self.home / "skills_md" / "polybrain" / "pending" / "SKILL.md"
        pending_md.write_text(pending_md.read_text("utf-8") + "\n偷偷加一行\n", encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            reg.approve("polybrain")
        self.assertIn("changed since import", str(ctx.exception))

    def test_installer_does_not_modify_search_py(self) -> None:
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        original = (self.src / "humanities-thesis-skill" / "scripts" / "search.py").read_bytes()
        installed = (self.home / "skills_md" / "humanities-thesis" / "active" / "scripts" / "search.py").read_bytes()
        self.assertEqual(original, installed)
        self.assertNotIn(b"argparse", installed)

    def test_polybrain_patch_is_applied_at_install_time(self) -> None:
        """安装期补丁：active 树里的 orchestrate.py 必须是 JARVIS fork，不是上游原版。"""
        proc = self._run(only="polybrain")
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertIn("patch polybrain", proc.stdout)
        active = self.home / "skills_md" / "polybrain" / "active"
        orchestrator = (active / "scripts" / "orchestrate.py").read_text(encoding="utf-8")
        self.assertIn("JARVIS-maintained", orchestrator)
        self.assertIn("--query-file", orchestrator)
        self.assertIn("INCOMPLETE", orchestrator)  # 超时保留部分输出并标记
        self.assertTrue((active / "scripts" / "polybrain_evidence.py").is_file())
        # 上游原版不应出现在 active 树里（那是负控基线，不是产物）
        self.assertNotEqual(orchestrator, POLYBRAIN_UPSTREAM.read_text(encoding="utf-8"))

        manifest = json.loads((REPO / "packaging" / "polybrain_patch" / "PATCHES.json").read_text(encoding="utf-8"))
        import hashlib
        for item in manifest["files"]:
            disk = (active / item["path"]).read_bytes()
            self.assertEqual(hashlib.sha256(disk).hexdigest(), item["patched_sha256"], item["path"])

    def test_polybrain_patch_fails_closed_on_upstream_drift(self) -> None:
        """负控：源码里的 orchestrate.py 与上游期望 sha256 不符时，安装必须失败且不激活。"""
        target = self.src / "PolyBrain" / "scripts" / "orchestrate.py"
        target.write_text(target.read_text(encoding="utf-8") + "\n# local edit\n", encoding="utf-8")
        proc = self._run(only="polybrain")
        self.assertNotEqual(proc.returncode, 0)
        combined = proc.stdout + proc.stderr
        self.assertIn("PolyBrain 补丁失败", combined)
        self.assertNotIn("approve polybrain", combined)
        active = self.home / "skills_md" / "polybrain" / "active"
        self.assertFalse(active.exists())

    def test_polybrain_note_points_to_server_hermes(self) -> None:
        self.assertEqual(self._run().returncode, 0)
        text = self._active_text("polybrain", "SKILL.md")
        self.assertIn("/usr/local/bin/hermes", text)
        self.assertIn("scripts/orchestrate.py", text)
        self.assertNotIn("没有 `hermes` 命令", text)

    def test_humanities_note_declares_deps_and_manual_fallback(self) -> None:
        self.assertEqual(self._run().returncode, 0)
        text = self._active_text("humanities-thesis", "SKILL.md")
        self.assertIn("人工检索", text)
        self.assertIn("beautifulsoup4", text)
        self.assertIn(".env", text)

    def test_gitsec_skill_documents_wrapper_and_token_env(self) -> None:
        self.assertEqual(self._run().returncode, 0)
        text = self._active_text("gitsec", "SKILL.md")
        self.assertIn("external-tools/gitsec/run.sh", text)
        self.assertIn("GITHUB_TOKEN", text)
        self.assertIn(str(self.home), text)  # 说明里写的是绝对路径
        self.assertNotIn("ghp_", text)
        # 说明书必须写真实子命令（gitsec 1.1.0 没有 scan 这个命令）
        for sub in ("audit-all", "scan-secrets", "scan-dependencies",
                    "security-checks", "validate-config", "--local-repo"):
            self.assertIn(sub, text)
        self.assertNotIn("run.sh scan --help", text)

    def test_gitsec_wrapper_exits_127_without_venv(self) -> None:
        self.assertEqual(self._run().returncode, 0)
        wrapper = self.home / "external-tools" / "gitsec" / "run.sh"
        self.assertTrue(os.access(wrapper, os.X_OK))
        proc = subprocess.run([str(wrapper), "--help"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 127)
        self.assertIn("venv 未安装", proc.stderr)

    def test_skills_are_readable_via_registry_api(self) -> None:
        self.assertEqual(self._run().returncode, 0)
        reg = self._registry()
        names = [entry["name"] for entry in reg.index()]
        self.assertEqual(set(names), {"humanities-thesis", "polybrain", "anatomy", "gitsec"})
        self.assertIn("ANATOMY_BODY", reg.get_skill_body("anatomy"))
        self.assertIn("WEBGL_MARKER", reg.read_reference("anatomy", "references/webgl.md"))
        self.assertIn("HUMANITIES_BODY", reg.get_skill_body("humanities-thesis"))

    def test_dotfiles_not_installed(self) -> None:
        self.assertEqual(self._run().returncode, 0)
        active = self.home / "skills_md" / "humanities-thesis" / "active"
        self.assertFalse((active / ".env.example").exists())

    def test_output_contains_no_secrets(self) -> None:
        sentinel = "ghp_SENTINEL_should_never_print"
        result = self._run(env={"GITHUB_TOKEN": sentinel, "CNKI_COOKIE": "cookie-sentinel-xyz"})
        self.assertEqual(result.returncode, 0, result.stderr)
        combined = result.stdout + result.stderr
        for needle in (sentinel, "cookie-sentinel-xyz", "ghp_", "sk-", "AKIA", "xoxb-"):
            self.assertNotIn(needle, combined)

    def test_old_shell_script_is_broken_on_linux(self) -> None:
        """负控：旧 Mac 脚本在 Linux/正确仓库结构下依然失败。

        失败原因（真实存在的两个 bug）：
          1. TARGET 写成 data/skills_md/，而 import 实际写 ~/.jarvis/skills_md/，
             补丁打到不存在的路径；
          2. approve 用的是目录名 humanities-thesis-skill，而 front matter 的
             name 是 humanities-thesis，名称不匹配 → 找不到 pending。
        """
        old = REPO / "scripts" / "install_skill_humanities_thesis.sh"
        self.assertTrue(old.is_file(), "找不到旧脚本，负控无法进行")

        work = self.tmp / "oldrepo"
        (work / "scripts").mkdir(parents=True)
        shutil.copy2(old, work / "scripts" / old.name)
        legacy_src = work / "优秀项目借鉴" / "humanities-thesis-skill"
        _write(
            legacy_src / "SKILL.md",
            "---\nname: humanities-thesis\ndescription: fake\n---\n\n# H\n\nbody\n",
        )
        _write(legacy_src / "scripts/search.py", "print(1)\n")
        # 提供 .venv/bin/python3 与 packaging，让 import 真的能跑，
        # 这样失败才暴露在「approve 名称/路径」上，而不是「找不到解释器」。
        # 用 shell wrapper 而不是 symlink：venv 型解释器经 symlink 调用会丢 sys.prefix。
        # 优先用“当前跑测试的解释器”：负控要测的是旧脚本的 approve 名称/路径 bug，
        # 不是机器上 python3 恰好是 3.9（缺 datetime.UTC）导致的导入失败。
        real_python = sys.executable or shutil.which("python3.11") or shutil.which("python3")
        (work / ".venv" / "bin").mkdir(parents=True)
        shim = work / ".venv" / "bin" / "python3"
        shim.write_text(f'#!/bin/sh\nexec "{real_python}" "$@"\n', encoding="utf-8")
        shim.chmod(0o755)
        os.symlink(REPO / "packaging", work / "packaging")
        fake_home = work / "home"
        fake_home.mkdir()

        proc = subprocess.run(
            ["sh", str(work / "scripts" / old.name)],
            cwd=str(work),
            env=dict(os.environ, HOME=str(fake_home), PYTHONPATH=""),
            capture_output=True,
            text=True,
        )
        combined = proc.stdout + proc.stderr
        self.assertNotEqual(proc.returncode, 0, f"旧脚本不该成功：{combined}")
        self.assertIn("no pending SKILL.md skill named", combined)
        # 旧脚本想打补丁的目录根本不存在
        self.assertFalse((work / "data" / "skills_md").exists())
        # 它留下的只是一个 pending，没有任何 active
        self.assertFalse(list((fake_home / ".jarvis" / "skills_md").rglob("active")))


if __name__ == "__main__":
    unittest.main()
