"""红队评审通道的 provider 线：``77api-gpt`` → ``jarvis-77api-gpt``。

翻 ``JARVIS_REDTEAM_VIA_ENGINE=on`` 的前提：``redteam_pin`` 的候选 provider（``77api-gpt``）
必须在引擎配置里有对应条目，否则车道一律 ``ReviewUnavailable(lane_provider_unmapped)``——
开关看着是开的，评审永远失败。这三条钉子把「代码侧映射」「模板侧 provider」「key 表」一起钉住。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

B = Path('/Volumes/扩展硬盘/软件开发/JARVIS')
PRODUCT = B / 'work' / 'mac-local'


def test_key_files_include_gpt_line():
    import delegation_lane as lane

    path = lane.KEY_FILES["JARVIS_77API_GPT_KEY"]
    assert path.endswith("etc/jarvis/77api-gpt.key"), path


def test_template_renders_gpt_provider(tmp_path):
    """模板必须真能渲出 jarvis-77api-gpt（不只是代码里认这个名字）。"""
    out = tmp_path / "config.yaml"
    env = dict(os.environ)
    env["JARVIS_BASE"] = str(B)
    # 用产品自己的 key 目录（$JARVIS_BASE/etc/jarvis）：渲染要求必需 key 就位，
    # 伪造的 1 字节 key 过不了 readiness 检查。本机开发布局就是 JARVIS_BASE 映射的那套。
    # 必须用**本工作树**的渲染脚本（不是生产树那版）：这条钉子要验的就是本次改动。
    script = Path(__file__).resolve().parents[1] / 'scripts' / 'render_engine_config.py'
    result = subprocess.run([sys.executable, str(script), '--apply', '--out', str(out)],
                            capture_output=True, text=True, env=env, timeout=120)
    assert result.returncode == 0, result.stderr[-800:]
    text = out.read_text(encoding="utf-8")
    assert "jarvis-77api-gpt:" in text
    assert "JARVIS_77API_GPT_KEY" in text
    assert "gpt-6.1-sol" in text


def test_provider_maps_when_config_has_it(tmp_path, monkeypatch):
    """配置里有 jarvis-77api-gpt 时，77api-gpt 必须映射成功（不是 ReviewUnavailable）。"""
    import redteam_gate as rg

    config = tmp_path / "config.yaml"
    config.write_text(
        "providers:\n"
        "  jarvis-77api-gpt:\n"
        "    api: https://77api.top/v1\n"
        "    key_env: JARVIS_77API_GPT_KEY\n"
        "    default_model: gpt-6.1-sol\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(rg.LANE_ENGINE_CONFIG_ENV, str(config))
    assert rg.lane_provider("77api-gpt", {"JARVIS_TASK_ENGINE_CONFIG": str(config)}) == "jarvis-77api-gpt"


def test_builtin_whitelist_covers_gpt_line(monkeypatch):
    """读不到配置时的**兜底白名单**也要认这条线。

    否则 daemon 一旦没有 ``JARVIS_TASK_ENGINE_CONFIG``（或路径不可读），
    ``lane_provider("77api-gpt")`` 会退到内置白名单并失败——开关打开也是静默失效。
    """
    import redteam_gate as rg

    monkeypatch.delenv(rg.LANE_ENGINE_CONFIG_ENV, raising=False)
    assert "jarvis-77api-gpt" in rg.BUILTIN_LANE_PROVIDERS
    assert rg.lane_provider("77api-gpt", {}) == "jarvis-77api-gpt"
