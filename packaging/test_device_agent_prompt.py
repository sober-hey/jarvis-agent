"""Device-relay prompt gate: on/off must be byte-exact, and the skill must import.

Nothing here touches a live K0 root: every case builds its own temporary
``JARVIS_K0_ROOT`` and the gate is exercised through the same code path the
runtime uses.
"""

from __future__ import annotations

import contextlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import capabilities  # noqa: E402
from inner_loop import DEVICE_K0_INSTRUCTIONS, build_system_prompt, device_kinds_enabled, k0_live_kinds  # noqa: E402
from inner_runtime import InnerLoop  # noqa: E402
from skill_markdown import MarkdownSkillRegistry  # noqa: E402

CURIOSITY = "刚看完一段对话，想继续想下去。"
MD_SKILLS = [
    {"name": "device-agent-dispatch", "description": "用 device.agent 把重活派给已登记的 Mac 设备。"},
    {"name": "anatomy", "description": "Build crafted isometric SVG figures"},
]


@contextlib.contextmanager
def k0_env(root: Path | None):
    """Point the gate at ``root`` (or remove the variable entirely when None)."""

    env = dict(os.environ)
    env.pop("JARVIS_K0_LIVE_FILE", None)
    if root is None:
        env.pop("JARVIS_K0_ROOT", None)
    else:
        env["JARVIS_K0_ROOT"] = str(root)
    with patch.dict(os.environ, env, clear=True):
        yield


def live_root(tmp: str, *kinds: str) -> Path:
    root = Path(tmp) / "k0"
    root.mkdir(parents=True, exist_ok=True)
    (root / "LIVE").write_text("\n".join(kinds) + "\n", encoding="utf-8")
    return root


def runtime(k0_service, *, think_plan_enabled: bool = False):
    """A minimally-built loop with the optional CEO plan prompt disabled."""

    loop = InnerLoop.__new__(InnerLoop)
    loop.k0_service = k0_service
    loop.think_plan_enabled = think_plan_enabled
    return loop


def md_prompt() -> str:
    return build_system_prompt(catalog=capabilities.fixture_catalog(), skill_loader=None, markdown_skills=MD_SKILLS)


class DeviceGateTest(unittest.TestCase):
    def test_missing_live_file_leaves_prompt_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with k0_env(None):
                baseline = runtime(object())._instructions(CURIOSITY)
                baseline_prompt = md_prompt()
            with k0_env(Path(tmp)):
                self.assertFalse(device_kinds_enabled())
                self.assertEqual(baseline, runtime(object())._instructions(CURIOSITY))
                self.assertEqual(baseline_prompt, md_prompt())
            self.assertNotIn("device.agent", baseline)
            self.assertNotIn("skill.read", baseline)
            self.assertNotIn("skill.read", baseline_prompt)

    def test_single_kind_leaves_prompt_untouched(self) -> None:
        for kind in ("skill.read", "device.agent"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = live_root(tmp, kind)
                with k0_env(None):
                    baseline = runtime(object())._instructions(CURIOSITY)
                    baseline_prompt = md_prompt()
                with k0_env(root):
                    self.assertFalse(device_kinds_enabled())
                    self.assertEqual(baseline, runtime(object())._instructions(CURIOSITY))
                    self.assertEqual(baseline_prompt, md_prompt())
                self.assertNotIn("k0_requests 的 skill.read", baseline_prompt)

    def test_both_kinds_add_the_device_paragraph(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = live_root(tmp, "skill.read", "device.agent", "# comment")
            with k0_env(root):
                self.assertTrue(device_kinds_enabled(), f"root={root} kinds={sorted(k0_live_kinds())} live={ (root / 'LIVE').read_text()!r }")
                text = runtime(object())._instructions(CURIOSITY)
                prompt = md_prompt()
            self.assertTrue(text.endswith(DEVICE_K0_INSTRUCTIONS))
            for needle in ("kind=skill.read", "kind=device.agent", "device_id", "action", "job_id", "workdir"):
                self.assertIn(needle, text)
            self.assertIn("k0_requests 的 skill.read", prompt)

    def test_k0_service_off_never_grows_even_when_live(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = live_root(tmp, "skill.read", "device.agent")
            with k0_env(None):
                baseline = runtime(None)._instructions(CURIOSITY)
            with k0_env(root):
                self.assertTrue(device_kinds_enabled(), f"root={root} kinds={sorted(k0_live_kinds())} live={ (root / 'LIVE').read_text()!r }")
                self.assertEqual(baseline, runtime(None)._instructions(CURIOSITY))


class DispatchSkillTest(unittest.TestCase):
    def test_skill_imports_approves_and_reads_back(self) -> None:
        source = Path(__file__).resolve().parent / "md_skills" / "device-agent-dispatch"
        with tempfile.TemporaryDirectory() as tmp:
            registry = MarkdownSkillRegistry(Path(tmp) / "skills_md")
            record = registry.import_skill(source)
            self.assertEqual(record.name, "device-agent-dispatch")
            self.assertEqual(registry.index(), [], "import must stay pending")
            registry.approve("device-agent-dispatch")
            self.assertEqual([e["name"] for e in registry.index()], ["device-agent-dispatch"])
            body = registry.get_skill_body("device-agent-dispatch")
        for needle in ("device.agent", "action=run", "job_id", "device_id", "大象学长", "商用"):
            self.assertIn(needle, body)
        self.assertIn("ai-video-packaging", body)


if __name__ == "__main__":
    unittest.main()
