"""WorkBuddy 账号池：假 codebuddy 可执行文件覆盖成功/换号/错误形状/冷却/脱敏/并发。"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest
import sandbox_backend
import task_workers as tw
import wb_pool as wb

FAKE_SOURCE = '''#!{python}
import json, os, sys, time

CONTROL_PATH = {control_path!r}
LOG_PATH = {log_path!r}
TIMELINE_PATH = {timeline_path!r}
control = json.load(open(CONTROL_PATH, encoding="utf-8"))
raw = os.environ.get("CODEBUDDY_AUTH_TOKEN") or ""
token = raw[len("Bearer "):] if raw.startswith("Bearer ") else raw
mode = control.get(token, control.get("default", "ok"))
argv = sys.argv[1:]
requested = argv[argv.index("--model") + 1] if "--model" in argv else ""
fmt = argv[argv.index("--output-format") + 1] if "--output-format" in argv else "text"
if "--help" in argv:
    sys.stdout.write(
        "Usage: codebuddy [-p] [prompt]\\n"
        "  --model <model>  Model (default-model, fast-model, deepseek-v4.1-flash, space-bunny, glm-5.3, kimi-k2.6)\\n"
        "  Currently supported: (default-model, fast-model, deepseek-v4.1-flash, space-bunny, glm-5.3, kimi-k2.6)\\n"
    )
    sys.exit(0)
try:
    stdin_text = sys.stdin.read()
except Exception:
    stdin_text = ""


def payload(text, *, is_error=False):
    """按 --output-format 造产物：json 时模拟 2.161.4 的消息数组。"""
    if fmt != "json" or control.get("raw_output"):
        return text
    reported = control.get("report_model", requested)
    messages = []
    if reported == "__none__":
        messages.append({{"type": "message", "role": "assistant",
                         "content": [{{"type": "output_text", "text": text}}]}})
    else:
        names = control.get("report_models") or [reported]
        for name in names:
            messages.append({{"type": "message", "role": "assistant",
                             "providerData": {{"model": name, "requestModelId": requested}},
                             "content": [{{"type": "output_text", "text": ""}}]}})
    messages.append({{"type": "result", "subtype": "success" if not is_error else "error_during_execution",
                     "is_error": is_error, "result": text}})
    return json.dumps(messages, ensure_ascii=False) + "\\n"


def mark(event):
    with open(TIMELINE_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"event": event, "token": token, "t": time.time(), "pid": os.getpid()}}) + "\\n")


mark("start")
out = ""
err = ""
rc = 0
if mode == "ok":
    out = payload("好\\n")
elif mode == "slow_ok":
    time.sleep(1.2)
    out = payload("好\\n")
elif mode == "echo_stdout":
    # 把 control 里的「泄漏文本」原样吐到标准输出（模拟模型回显令牌）
    out = payload(str(control.get("leak_text", "")) + "\\n")
elif mode == "json_error":
    # CLI 用 is_error 表示失败，rc 仍是 0（坏令牌/上游错误常见形状）
    out = payload(str(control.get("error_text", "upstream failed")), is_error=True)
elif mode == "leak_stderr":
    err = str(control.get("leak_text", "")) + " Authorization: Bearer " + token + "\\n"
elif mode == "quota_flat":
    out = '{{"code":14018}}\\n'
    rc = 1
elif mode == "quota_nested":
    err = '{{"error":{{"code":"14018"}}}}\\n'
    rc = 1
elif mode == "quota_deep":
    out = '{{"error":{{"data":{{"code":14018}}}}}}\\n'
    rc = 1
elif mode == "rate_code":
    err = '{{"code":"14003"}}\\n'
    rc = 1
elif mode == "rate_http":
    err = "HTTP 429 Too Many Requests\\n"
    rc = 1
elif mode == "auth":
    err = "401 Unauthorized (Bearer " + token + ")\\n"
elif mode == "empty":
    err = "Authorization: *** " + token + "\\n"
elif mode == "answer429":
    out = payload("答案是 429\\n")
elif mode == "sleep":
    time.sleep(30)
else:
    err = "unknown mode\\n"
    rc = 2
if out:
    sys.stdout.write(out)
if err:
    sys.stderr.write(err)
with open(LOG_PATH, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{
        "token": token,
        "argv": sys.argv[1:],
        "config": os.environ.get("CODEBUDDY_CONFIG_DIR"),
        "home": os.environ.get("HOME"),
        "api_key": os.environ.get("CODEBUDDY_API_KEY"),
        "leak": os.environ.get("JARVIS_TEST_SECRET"),
        "proxy": {{key: os.environ.get(key) for key in (
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
            "http_proxy", "https_proxy", "all_proxy", "no_proxy")}},
        "ca": {{key: os.environ.get(key) for key in (
            "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS")}},
        "workdir": os.getcwd(),
        "stdin": stdin_text,
        "stdout_text": out,
        "stderr_text": err,
        "mode": mode,
    }}) + "\\n")
mark("end")
sys.exit(rc)
'''


class Env:
    def __init__(self, tmp_path: Path, count: int = 4):
        self.root = tmp_path
        # 工作目录必须落在任务根之下（红队 r5）——夹具按真实布局造：<data_root>/tasks/<job>
        self.task_root = tmp_path / "tasks"
        self.task_root.mkdir()
        self.workdir = self.task_root / "work"
        self.workdir.mkdir()
        self.accounts_path = tmp_path / "accounts.json"
        self.state_path = tmp_path / "wb-pool-state.json"
        self.log_path = tmp_path / "calls.jsonl"
        self.timeline_path = tmp_path / "timeline.jsonl"
        self.control_path = tmp_path / "control.json"
        self.bin_path = tmp_path / "codebuddy"
        self.bin_path.write_text(
            FAKE_SOURCE.format(
                python=sys.executable,
                control_path=str(self.control_path),
                log_path=str(self.log_path),
                timeline_path=str(self.timeline_path),
            ),
            encoding="utf-8",
        )
        self.bin_path.chmod(0o755)
        self.accounts = [
            {
                "id": "acct-%d" % index,
                "nickname": "nick-%d" % index,
                "domain": "www.codebuddy.cn",
                "uid": "uid-%d" % index,
                "access_token": "tok-%d" % index,
                "refresh_token": "refresh-%d" % index,
                "expiresAt": 4_000_000_000_000,
                "refreshExpiresAt": 4_000_000_000_000,
            }
            for index in range(count)
        ]
        self.write_accounts(self.accounts)
        self.set_control({})

    def write_accounts(self, accounts):
        self.accounts_path.write_text(json.dumps(accounts), encoding="utf-8")

    def set_control(self, control):
        self.control_path.write_text(json.dumps(control), encoding="utf-8")

    def calls(self):
        if not self.log_path.is_file():
            return []
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines() if line]

    def marks(self):
        if not self.timeline_path.is_file():
            return []
        return [
            json.loads(line)
            for line in self.timeline_path.read_text(encoding="utf-8").splitlines()
            if line
        ]

    def token_spans(self):
        """每个令牌的 [start, end] 区间 —— 用来看同号有没有并发重叠。"""
        spans = {}
        for mark in self.marks():
            spans.setdefault(mark["token"], {})[mark["event"]] = mark["t"]
        return {token: (pair.get("start"), pair.get("end")) for token, pair in spans.items()}

    def run(self, task="只回一个字：好", **kwargs):
        kwargs.setdefault("model", "deepseek-v4.1-flash")
        kwargs.setdefault("workdir", str(self.workdir))
        kwargs.setdefault("task_root", str(self.task_root))
        kwargs.setdefault("timeout", 20)
        kwargs.setdefault("gap_seconds", 0)
        # 这套假 CLI 把调用日志写回夹具目录（宿主绝对路径），沙箱里那是只读/不存在
        # 的路径 —— 默认关沙箱保持老测试的口径；沙箱路径由 SandboxEnv 显式打开。
        kwargs.setdefault("sandbox", False)
        self.workdir.mkdir(exist_ok=True)
        return wb.run(
            task,
            accounts_path=kwargs.pop("accounts_path", self.accounts_path),
            state_path=kwargs.pop("state_path", self.state_path),
            bin_path=kwargs.pop("bin_path", str(self.bin_path)),
            node_bin_dir="",
            **kwargs,
        )


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def _epoch(iso_text: str) -> float:
    from datetime import datetime

    return datetime.fromisoformat(iso_text).timestamp()


def test_success_returns_output_and_records_cursor(env):
    env.set_control({"tok-0": "ok"})
    result = env.run()
    assert result["ok"] is True
    assert result["account_index"] == 0
    assert result["model"] == "deepseek-v4.1-flash"
    assert result["model_source"] == "reported"
    assert result["model_requested"] == "deepseek-v4.1-flash"
    assert result["model_mismatch"] is False
    assert result["rc"] == 0
    assert result["output"] == "好"
    assert result["error_class"] == "ok"
    assert result["elapsed"] >= 0
    state = json.loads(env.state_path.read_text(encoding="utf-8"))
    assert state["cursor"] == 1
    entry = next(iter(state["accounts"].values()))
    assert entry["last_error_class"] == "ok"
    assert "last_ok_at" in entry


def test_the_model_reported_by_the_service_wins_over_the_requested_name(env):
    """CLI 会把请求别名解析成另一个具体模型（实测 fast-model → glm-5.3-flash）。

    ``providerData.model`` 才是服务端确认的实际模型；与请求不一致时按实际记账，
    并把请求值留作审计，绝不反过来把请求值当实际值。
    """
    env.set_control({"default": "ok", "report_model": "glm-5.3-flash"})
    result = env.run(model="fast-model")
    assert result["ok"] is True
    assert result["model"] == "glm-5.3-flash"
    assert result["model_source"] == "reported"
    assert result["model_requested"] == "fast-model"
    assert result["model_mismatch"] is True
    assert result["models_seen"] == ["glm-5.3-flash"]


def test_multiple_reported_models_are_marked_ambiguous(env):
    """同一调用里回报多个不同模型：单个 model_id 盖不住执行者集合，按模糊处理。"""
    env.set_control({"default": "ok", "report_models": ["glm-5.3-flash", "kimi-k2.6"]})
    result = env.run(model="space-bunny")
    assert result["ok"] is True
    assert result["model_source"] == "reported_ambiguous"
    assert result["models_seen"] == ["glm-5.3-flash", "kimi-k2.6"]


def test_a_missing_model_field_falls_back_to_requested_trusted(env):
    """CLI 不回报模型字段时，显式 --model + rc=0 + 名字在支持列表内才可按请求采信。"""
    env.set_control({"default": "ok", "report_model": "__none__"})
    result = env.run(model="space-bunny")
    assert result["ok"] is True
    assert result["output"] == "好"
    assert result["model"] == "space-bunny"
    assert result["model_source"] == "requested_trusted"
    assert result["model_requested"] == "space-bunny"


def test_a_missing_model_field_for_an_unknown_name_is_not_trusted(env):
    """请求名不在 CLI 自报的支持列表里：不许按「请求即实际」采信。"""
    env.set_control({"default": "ok", "report_model": "__none__"})
    result = env.run(model="totally-made-up-1")
    assert result["ok"] is True
    assert result["model_source"] == "unknown"
    assert result["model"] == "totally-made-up-1"


@pytest.mark.parametrize("alias", ["default-model", "fast-model"])
def test_an_alias_is_never_trusted_even_when_it_is_listed_by_help(env, alias):
    """别名出现在 ``--help`` 支持列表里也不能按「请求即实际」采信（ri3 medium）。

    CLI 会静默把别名解析成具体模型（实测 fast-model → glm-5.3-flash），
    ``default-model`` 甚至没有实测映射、可能解析成与红队同族的模型。预检把它们记
    unknown、逐步判定又按 requested_trusted 当成已核验，两道检查互相依赖 = 谁都没拦。
    只有具体型号名才允许 requested_trusted。

    ri5 low：这条以前可能空过——``supported_models`` 返回空集时一切名字都是
    ``unknown``，断言照样绿。所以先钉住「别名真的在自报支持列表里」，再用同一环境下
    一个具体型号做正控（必须 ``requested_trusted``）。
    """
    env.set_control({"default": "ok", "report_model": "__none__"})
    supported = wb.supported_models(
        str(env.bin_path), "", sandbox=False,
        workdir=str(env.workdir), task_root=str(env.task_root),
    )
    assert alias in supported, "负控不能空过：别名必须真的出现在 CLI 自报的支持列表里"
    result = env.run(model=alias)
    assert result["ok"] is True
    assert result["model_source"] == "unknown"
    assert result["model"] == alias
    # 正控：同一环境下具体型号仍按 requested_trusted 采信，证明「不支持」不是因为列表为空。
    trusted = env.run(model="space-bunny")
    assert trusted["model_source"] == "requested_trusted"
    assert trusted["model"] == "space-bunny"


def test_supported_models_runs_help_inside_the_sandbox(monkeypatch, tmp_path):
    """``--help`` 也必须在 bwrap 牢笼里执行，不能单把它放回宿主（ri3 low）。"""
    bin_path = tmp_path / "codebuddy"
    bin_path.write_text("x", encoding="utf-8")
    seen: dict = {}

    def fake_wrap(argv, *, workdir, read_only=(), task_root=None):
        seen["argv"] = list(argv)
        seen["workdir"] = str(workdir)
        seen["task_root"] = str(task_root)
        return [sys.executable, "-c",
                "print('Currently supported: (space-bunny, glm-5.3)')"]

    monkeypatch.setattr(wb.wb_sandbox, "probe", lambda refresh=False: (True, ""))
    monkeypatch.setattr(wb.wb_sandbox, "wrap", fake_wrap)
    wb._SUPPORTED_CACHE.clear()

    models = wb.supported_models(str(bin_path), "", sandbox=True,
                                 workdir=str(tmp_path), task_root=str(tmp_path))

    assert models == frozenset({"space-bunny", "glm-5.3"})
    assert seen["argv"] == [str(bin_path), "--help"]
    assert seen["workdir"] == str(tmp_path)
    assert seen["task_root"] == str(tmp_path)


def test_a_failed_help_probe_is_cached_briefly(monkeypatch, tmp_path):
    """失败结果短期缓存：不能每次没有 providerData 的成功调用都重拉 CLI 进程（ri3 low）。"""
    bin_path = tmp_path / "codebuddy"
    bin_path.write_text("x", encoding="utf-8")
    calls: list[int] = []

    def fake_wrap(argv, **kwargs):
        calls.append(1)
        raise OSError("bwrap gone")

    monkeypatch.setattr(wb.wb_sandbox, "probe", lambda refresh=False: (True, ""))
    monkeypatch.setattr(wb.wb_sandbox, "wrap", fake_wrap)
    wb._SUPPORTED_CACHE.clear()

    for _ in range(2):
        assert wb.supported_models(str(bin_path), "", sandbox=True,
                                   workdir=str(tmp_path),
                                   task_root=str(tmp_path)) == frozenset()
    assert calls == [1], "第二次必须命中失败缓存，不能再拉起进程"


def test_plain_text_output_when_json_was_requested_fails_closed(env):
    """期望 JSON 却拿到纯文本：正文格式不可信，宁可失败，也不把原文当答案交付。"""
    env.write_accounts([env.accounts[0]])
    env.set_control({"default": "ok", "raw_output": True})
    result = env.run(model="space-bunny")
    assert result["ok"] is False
    assert result["error_class"] == "bad_output_format"
    assert "model_source" not in result
    assert result["output"] == ""


def test_a_json_error_is_a_failure_even_when_rc_is_zero(env):
    """``--output-format json`` 用 is_error 表示失败，rc 仍是 0 —— 不能当成功。"""
    env.write_accounts([env.accounts[0]])
    env.set_control({"tok-0": "json_error"})
    result = env.run()
    assert result["ok"] is False
    assert result["error_class"] == "child_error"
    assert "model_source" not in result
    assert result["output"] == ""


def test_quota_inside_a_json_error_still_switches_accounts(env):
    env.set_control({"tok-0": "json_error", "error_text": "额度已用尽", "default": "ok"})
    result = env.run()
    assert result["ok"] is True
    assert result["account_index"] == 1
    assert result["attempts"][0]["error_class"] == "quota_exhausted"


def test_quota_14018_switches_to_next_account(env):
    env.set_control({"tok-0": "quota_flat", "default": "ok"})
    result = env.run()
    assert result["ok"] is True
    assert result["account_index"] == 1
    assert [item["account_index"] for item in result["attempts"]] == [0, 1]
    assert result["attempts"][0]["error_class"] == "quota_exhausted"
    state = json.loads(env.state_path.read_text(encoding="utf-8"))
    first = state["accounts"][wb.account_key(env.accounts[0], 0)]
    assert first["cooldown_reason"] == "quota_exhausted"
    assert _epoch(first["cooldown_until"]) > time.time() + 5 * 3600


@pytest.mark.parametrize("mode", ["quota_flat", "quota_nested", "quota_deep"])
def test_three_error_shapes_normalise(env, mode):
    env.write_accounts([env.accounts[0]])
    env.set_control({"tok-0": mode})
    result = env.run()
    assert result["ok"] is False
    assert result["error_class"] == "quota_exhausted"
    assert result["account_index"] is None
    assert len(result["attempts"]) == 1


def test_business_code_normaliser_handles_nesting():
    for text in (
        '{"code":14018}',
        '{"error":{"code":"14018"}}',
        '{"error":{"data":{"code":14018}}}',
        'prefix {"error":{"data":{"code":"14018"}}} suffix',
    ):
        assert 14018 in wb.business_codes(text)


def test_http_429_is_rate_limit_not_exhaustion(env):
    env.write_accounts([env.accounts[0]])
    env.set_control({"tok-0": "rate_http"})
    result = env.run()
    assert result["ok"] is False
    assert result["error_class"] == "rate_limited"
    state = json.loads(env.state_path.read_text(encoding="utf-8"))
    entry = state["accounts"][wb.account_key(env.accounts[0], 0)]
    assert entry["cooldown_reason"] == "rate_limited"  # 不是 quota_exhausted
    deadline = _epoch(entry["cooldown_until"]) - time.time()
    assert deadline < 120  # 30 秒级短避让，不是 6 小时


def test_business_code_14003_is_rate_limit(env):
    env.write_accounts([env.accounts[0]])
    env.set_control({"tok-0": "rate_code"})
    assert env.run()["error_class"] == "rate_limited"


def test_all_accounts_exhausted_then_fast_fails(env):
    env.set_control({"default": "quota_flat"})
    result = env.run()
    assert result["ok"] is False
    assert result["error_class"] == "quota_exhausted"
    assert len(result["attempts"]) == 4
    assert len(env.calls()) == 4
    state = json.loads(env.state_path.read_text(encoding="utf-8"))
    assert len(state["accounts"]) == 4
    second = env.run()
    assert second["ok"] is False
    assert second["error_class"] == "all_cooling"
    assert second["attempts"] == []
    assert len(env.calls()) == 4  # 没有再去撞墙


def test_empty_output_is_failure_and_token_is_redacted(env, monkeypatch):
    env.write_accounts([env.accounts[0]])
    env.set_control({"tok-0": "empty"})
    log_path = env.root / "wb-pool.log"
    monkeypatch.setenv("JARVIS_WB_LOG", str(log_path))
    result = env.run()
    assert result["ok"] is False
    assert result["error_class"] == "empty_output"
    dumped = json.dumps(result, ensure_ascii=False)
    assert "tok-0" not in dumped
    assert "tok-0" not in env.state_path.read_text(encoding="utf-8")
    assert log_path.is_file()
    assert "tok-0" not in log_path.read_text(encoding="utf-8")


def test_401_is_auth_class(env):
    env.write_accounts([env.accounts[0]])
    env.set_control({"tok-0": "auth"})
    result = env.run()
    assert result["ok"] is False
    assert result["error_class"] == "auth"


def test_successful_answer_containing_429_is_not_misclassified(env):
    env.write_accounts([env.accounts[0]])
    env.set_control({"tok-0": "answer429"})
    result = env.run()
    assert result["ok"] is True
    assert result["error_class"] == "ok"
    assert "429" in result["output"]


def test_per_attempt_config_and_home_are_isolated(env, monkeypatch):
    monkeypatch.setenv("JARVIS_TEST_SECRET", "s3cr3t-value")
    env.set_control({"default": "ok"})
    env.run()
    env.run()
    calls = env.calls()
    assert len(calls) == 2
    assert calls[0]["config"] != calls[1]["config"]
    assert calls[0]["home"] != calls[1]["home"]
    assert calls[0]["api_key"] is None  # 绝不带 CODEBUDDY_API_KEY
    assert calls[0]["leak"] is None  # 别的 JARVIS 密钥不外泄给第三方 CLI


def test_allow_write_controls_dash_y(env):
    env.set_control({"default": "ok"})
    env.run(allow_write=False)
    env.run(allow_write=True)
    first, second = env.calls()
    assert "-y" not in first["argv"]
    assert "-y" in second["argv"]
    assert "--output-format" in first["argv"]
    assert first["argv"][first["argv"].index("--output-format") + 1] == "json"
    assert "--effort" not in first["argv"]  # 空 effort 不传


def test_effort_and_model_prefix(env):
    env.set_control({"default": "ok"})
    env.run(model="wb:space-bunny", effort="high")
    call = env.calls()[0]
    assert call["argv"][call["argv"].index("--model") + 1] == "space-bunny"
    assert call["argv"][call["argv"].index("--effort") + 1] == "high"


def test_timeout_kills_child(env):
    env.write_accounts([env.accounts[0]])
    env.set_control({"tok-0": "sleep"})
    started = time.monotonic()
    result = env.run(timeout=1)
    assert result["ok"] is False
    assert result["error_class"] == "timeout"
    assert time.monotonic() - started < 15


def test_concurrent_state_updates_stay_valid(env):
    def worker(index):
        wb.update_state(env.state_path, lambda data: data["accounts"].__setitem__("k%d" % index, {"index": index}))

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    state = json.loads(env.state_path.read_text(encoding="utf-8"))
    assert sorted(state["accounts"]) == sorted("k%d" % index for index in range(8))


def test_status_never_exposes_tokens(env):
    env.set_control({"default": "ok"})
    env.run()
    rows = wb.status(env.accounts_path, env.state_path)
    assert len(rows["accounts"]) == 4
    dumped = json.dumps(rows)
    for account in env.accounts:
        assert account["access_token"] not in dumped
        assert account["nickname"] not in dumped


def test_missing_accounts_file_raises(tmp_path):
    with pytest.raises(wb.AccountPoolError):
        wb.load_accounts(tmp_path / "nope.json")


# ── 接进 task_workers 的分支 ────────────────────────────────────────────────


def test_workbuddy_step_predicate():
    assert tw.is_workbuddy_step({"provider": "workbuddy"}) is True
    assert tw.is_workbuddy_step({"provider": "WorkBuddy"}) is True
    assert tw.is_workbuddy_step({"model_id": "wb:space-bunny"}) is True
    assert tw.is_workbuddy_step({"provider": "moa", "model_id": "deepseek-v4-pro"}) is False
    assert tw.is_workbuddy_step({}) is False
    assert tw.is_workbuddy_step(None) is False
    assert tw.workbuddy_model({"model_id": "wb:deepseek-v4.1-flash"}) == "deepseek-v4.1-flash"
    assert tw.workbuddy_model({"provider": "workbuddy"}) == ""


def test_run_workbuddy_step_uses_pool(tmp_path):
    calls = {}

    def runner(task, **kwargs):
        calls["task"] = task
        calls.update(kwargs)
        return {"ok": True, "output": "成品", "error_class": "ok"}

    step = {"provider": "workbuddy", "model_id": "wb:space-bunny", "effort": "high",
            "allow_write": True}
    result = tw.run_workbuddy_step(None, "写一份简报", tmp_path, step, timeout=42, runner=runner)
    assert result["text"] == "成品"
    # 池子没标注「这是账号实际模型」时只能按未知处理：回报的 model 是下发的 --model，
    # 不是账号真跑的那个（集成本轮 medium）。
    assert result["model_id"] == "unknown:wb"
    assert result["model_unverified"] is True
    assert calls["model"] == "space-bunny"
    assert calls["effort"] == "high"
    assert calls["allow_write"] is True
    assert calls["timeout"] == 42
    assert calls["workdir"] == tmp_path
    assert calls["task_root"] == str(tw.data_root() / "tasks"), "必须把任务根一起传下去（workdir 边界校验用）"


def test_run_workbuddy_step_fails_closed(tmp_path):
    def runner(task, **kwargs):
        return {"ok": False, "output": "", "error_class": "all_cooling"}

    with pytest.raises(Exception) as excinfo:
        tw.run_workbuddy_step(None, "任务", tmp_path, {"provider": "workbuddy"}, timeout=5, runner=runner)
    assert "workbuddy_all_cooling" in str(excinfo.value)


def test_run_workbuddy_step_rejects_moa(tmp_path):
    def runner(task, **kwargs):  # pragma: no cover - 不该被调用
        raise AssertionError("moa 步骤不该进池子")

    with pytest.raises(Exception) as excinfo:
        tw.run_workbuddy_step(
            None, "任务", tmp_path, {"provider": "workbuddy", "moa": True}, timeout=5, runner=runner
        )
    assert "moa_workbuddy" in str(excinfo.value)


def test_company_step_persists_allow_write(tmp_path):
    ledger = tw.open_ledger(tmp_path)
    tid = tw.submit_company_step(
        ledger, "sir", "写文件", task_id="t1", index=1, round_=1,
        step={"role": "执行部", "model_id": "wb:space-bunny", "allow_write": True},
        origin_channel="email",
    )
    step = tw.company_step_meta(ledger.get(tid))
    assert step["allow_write"] is True
    assert step["provider"] == ""
    tw.validate_company_step(step)
    with pytest.raises(ValueError):
        tw.validate_company_step({"allow_write": "false"})
    with pytest.raises(ValueError):
        tw.submit_company_step(
            ledger, "sir", "写文件", task_id="t2", index=2, round_=1,
            step={"role": "执行部", "model_id": "wb:space-bunny", "allow_write": "false"},
        )


# ── 红队 r1 修复：提示词走 stdin（argv 同机可见） ─────────────────────────────


def test_prompt_travels_on_stdin_not_argv(env):
    env.set_control({"default": "ok"})
    task = "机密任务：把 3 号机上的报表重跑一遍"
    result = env.run(task=task)
    assert result["ok"] is True
    call = env.calls()[0]
    assert call["stdin"] == task
    assert not any(task in arg for arg in call["argv"]), f"任务正文不许进 argv：{call['argv']!r}"


def test_prompt_via_argv_is_refused_and_prompt_stays_on_stdin(env):
    """红队 r5 medium：``JARVIS_WB_PROMPT_VIA=argv`` 这类开关就是可配置的泄露旁路。

    生产入口 ``run()`` 只认 stdin；传 argv 会被拒绝并告警，正文照样走 stdin。
    """
    env.set_control({"default": "ok"})
    task = "机密任务：把 3 号机上的报表重跑一遍"
    result = env.run(task=task, prompt_via="argv")
    assert result["ok"] is True
    call = env.calls()[0]
    assert not any(task in arg for arg in call["argv"]), f"任务正文不许进 argv：{call['argv']!r}"
    assert call["stdin"] == task


def test_negative_control_attempt_argv_channel_really_leaks(env):
    """负控：拿只留给测试的 ``_attempt(prompt_via="argv")`` 跑同一条探针，必须看得见泄漏。

    看不见就说明上一条「argv 里没有正文」不是拒绝生效，而是探针失灵。
    """
    env.set_control({"default": "ok"})
    task = "机密任务：把 3 号机上的报表重跑一遍"
    wb._attempt(
        env.accounts[0],
        task=task,
        model="deepseek-v4.1-flash",
        effort="",
        workdir=env.workdir,
        timeout=20,
        allow_write=False,
        bin_path=str(env.bin_path),
        node_bin_dir="",
        config_root=None,
        prompt_via="argv",
    )
    call = env.calls()[0]
    assert task in call["argv"]
    assert call["stdin"] == ""


# ── 红队 r1 修复：令牌脱敏要覆盖全池 + 通用规则 ───────────────────────────────


def _all_pool_tokens(accounts):
    tokens = []
    for account in accounts:
        tokens.append(account["access_token"])
        tokens.append(account["refresh_token"])
    return tokens


def test_output_echoing_any_pool_token_is_redacted(env):
    env.set_control({"default": "ok"})
    leak = (
        f"轮值表：{env.accounts[3]['access_token']} / "
        f"{env.accounts[1]['refresh_token']} / Bearer {env.accounts[2]['access_token']}"
    )
    env.set_control({"default": "echo_stdout", "leak_text": leak})
    result = env.run()
    assert result["ok"] is True
    dumped = json.dumps(result, ensure_ascii=False)
    # 负控：子进程真的把令牌吐到了 stdout
    assert env.accounts[3]["access_token"] in env.calls()[0]["stdout_text"]
    for token in _all_pool_tokens(env.accounts):
        assert token not in dumped, f"池中令牌 {token!r} 漏进返回值"
    assert "[REDACTED]" in result["output"]


def test_stderr_and_module_log_never_carry_pool_tokens(env, monkeypatch):
    env.write_accounts([env.accounts[0]])
    log_path = env.root / "wb-pool.log"
    monkeypatch.setenv("JARVIS_WB_LOG", str(log_path))
    leak = f"审计：{env.accounts[0]['refresh_token']}"
    env.set_control({"tok-0": "leak_stderr", "leak_text": leak})
    result = env.run()
    assert result["ok"] is False and result["error_class"] == "empty_output"
    # 负控：子进程的 stderr 里确实有令牌（含当前号的 Bearer 形态）
    assert "tok-0" in env.calls()[0]["stderr_text"]
    assert "tok-0" not in json.dumps(result, ensure_ascii=False)
    assert "tok-0" not in log_path.read_text(encoding="utf-8")
    assert "refresh-0" not in log_path.read_text(encoding="utf-8")
    # stderr 本身的脱敏：直接看 _attempt 交出来的文本（run 会把失败时的 stderr 丢掉，
    # 但 _attempt 的返回值是另一个对外面，必须自己干净）
    detail = wb._attempt(
        env.accounts[0],
        task="只回一个字：好",
        model="deepseek-v4.1-flash",
        effort="",
        workdir=env.root,
        timeout=20,
        allow_write=False,
        bin_path=str(env.bin_path),
        node_bin_dir="",
        config_root=None,
        secret_pool=["tok-0", "refresh-0"],
    )
    assert "tok-0" in env.calls()[-1]["stderr_text"], "负控：这次 stderr 里确实带了令牌"
    assert "tok-0" not in detail["stderr"] and "refresh-0" not in detail["stderr"]


def test_redact_covers_pool_literals_and_generic_shapes():
    raw = (
        "a tok-0 b refresh-1 c Bearer abcdefghijklmnopqrstuvwxyz "
        "d Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0Lz9Xc8Vb7Nm6 "
        "e 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b"
    )
    out = wb.redact(raw, ["tok-0", "refresh-1"])
    assert "tok-0" not in out and "refresh-1" not in out
    assert "abcdefghijklmnopqrstuvwxyz" not in out          # Bearer 形态
    assert "Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0Lz9Xc8Vb7Nm6" not in out  # 长随机串
    assert "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b" in out  # 小写 hex 不是令牌，别误伤
    assert out.count("[REDACTED]") >= 4
    # 负控：不给池子，字面量原样保留 —— 说明上面是被 redact 抹掉的，不是本来就没有
    assert "tok-0" in wb.redact("a tok-0", [])


# ── 红队 r1 修复：同号并发互斥（每号一把 flock） ──────────────────────────────


def test_same_account_is_not_used_concurrently(env):
    env.set_control({"default": "slow_ok"})  # 每个 CLI 进程占 1.2 秒
    barrier = threading.Barrier(3)
    results = []
    guard = threading.Lock()

    def worker():
        barrier.wait()
        result = env.run(timeout=30)
        with guard:
            results.append(result)

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results) == 3 and all(item["ok"] for item in results)
    assert len(set(item["account_index"] for item in results)) >= 2, "号被占用时必须换号"
    assert len(env.calls()) == 3
    open_spans = {}
    for mark in sorted(env.marks(), key=lambda item: (item["t"], item["event"] != "start")):
        step = 1 if mark["event"] == "start" else -1
        open_spans[mark["token"]] = open_spans.get(mark["token"], 0) + step
        assert open_spans[mark["token"]] <= 1, f"同号出现并发 CLI：{mark['token']}"


def test_busy_account_switches_to_next_without_cooldown(env):
    env.set_control({"default": "ok"})
    key = wb.account_key(env.accounts[0], 0)
    handle = wb.acquire_account_lock(wb.account_lock_path(env.state_path, key))
    assert handle is not None
    try:
        result = env.run(busy_wait=0)
    finally:
        wb.release_account_lock(handle)
    assert result["ok"] is True
    assert result["account_index"] == 1
    assert [call["token"] for call in env.calls()] == ["tok-1"]
    state = wb.read_state(env.state_path)
    assert key not in state.get("accounts", {}), "占用不是耗尽，不该写冷却"


def test_all_busy_returns_busy_not_exhausted(env):
    env.write_accounts([env.accounts[0]])
    env.set_control({"default": "ok"})
    handle = wb.acquire_account_lock(
        wb.account_lock_path(env.state_path, wb.account_key(env.accounts[0], 0))
    )
    try:
        result = env.run(busy_wait=0)
    finally:
        wb.release_account_lock(handle)
    assert result["ok"] is False
    assert result["error_class"] == "busy"
    assert result["attempts"] == []
    assert env.calls() == []
    assert wb.read_state(env.state_path).get("accounts", {}) == {}


def test_busy_wait_queues_then_runs_on_that_account(env):
    env.write_accounts([env.accounts[0]])
    env.set_control({"default": "ok"})
    handle = wb.acquire_account_lock(
        wb.account_lock_path(env.state_path, wb.account_key(env.accounts[0], 0))
    )

    def later():
        time.sleep(0.6)
        wb.release_account_lock(handle)

    thread = threading.Thread(target=later)
    thread.start()
    try:
        result = env.run(busy_wait=5, busy_poll=0.05)
    finally:
        thread.join()
    assert result["ok"] is True
    assert result["account_index"] == 0
    assert len(env.calls()) == 1


def test_account_lock_is_exclusive():
    """锁原语本身：同一个号第二次非阻塞加锁必须失败（否则并发互斥就是空话）。"""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        path = wb.account_lock_path(Path(tmp) / "state.json", "acct-key")
        first = wb.acquire_account_lock(path)
        assert first is not None
        try:
            assert wb.acquire_account_lock(path) is None, "同号第二把锁必须拿不到"
        finally:
            wb.release_account_lock(first)
        second = wb.acquire_account_lock(path)
        assert second is not None
        wb.release_account_lock(second)


def test_negative_control_without_lock_two_cli_overlap_on_same_account(env, monkeypatch):
    """负控：把锁摘掉后，同号并发必须被时间线抓到 —— 证明上一条断言不是白写的。"""
    env.write_accounts([env.accounts[0]])
    env.set_control({"default": "slow_ok"})
    monkeypatch.setattr(wb, "acquire_account_lock", lambda path: object())
    monkeypatch.setattr(wb, "release_account_lock", lambda handle: None)
    barrier = threading.Barrier(2)
    results = []
    guard = threading.Lock()

    def worker():
        barrier.wait()
        result = env.run(timeout=30)
        with guard:
            results.append(result)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results) == 2 and all(item["ok"] for item in results)
    assert [item["account_index"] for item in results] == [0, 0]
    marks = env.marks()
    assert len(marks) == 4  # 两个 CLI，各一对 start/end
    starts = sorted(mark["t"] for mark in marks if mark["event"] == "start")
    ends = sorted(mark["t"] for mark in marks if mark["event"] == "end")
    assert starts[1] < ends[0], "摘掉锁之后应当看到重叠；看不到说明探针失灵"
# ── 红队 r2 high：CLI 必须进 bwrap（空根 + 白名单），不许在宿主机裸跑 ─────────
#
# 这套夹具把假 CLI 放在 <root>/opt 下（沙箱只绑这一棵子树），账号库与诱饵文件
# 留在外面：探针把「看得见什么、写得进什么」按 key=value 打出来由 wb_pool 回传，
# 所以测试不需要访问夹具目录里的日志文件。

SANDBOX_PROBE = r"""#!/bin/sh
line() { printf '%s=%s\n' "$1" "$2"; }
printf 'call\n' >> ./probe-call.log 2>/dev/null
if [ -e /etc/jarvis ]; then line etc_jarvis yes; else line etc_jarvis no; fi
if [ -r __ACCOUNTS__ ]; then line accounts yes; else line accounts no; fi
if [ -r __CANARY__ ]; then line canary yes; else line canary no; fi
if [ -r /etc/hosts ]; then line hosts yes; else line hosts no; fi
if [ -e /opt/jarvis ]; then line opt_jarvis yes; else line opt_jarvis no; fi
if [ -e /var/lib/jarvis ]; then line var_jarvis yes; else line var_jarvis no; fi
if [ -e /root ]; then line root yes; else line root no; fi
if [ -e /home ]; then line home yes; else line home no; fi
msg=$(/bin/sh -c 'echo x > ./probe-write.txt' 2>&1) && line write_workdir yes || line write_workdir no
line write_workdir_error "$(printf '%s' "$msg" | tr '\n' ' ' | cut -c1-80)"
msg=$(/bin/sh -c 'echo x > "$HOME/.probe"' 2>&1) && line write_home yes || line write_home no
if [ "$CODEBUDDY_AUTH_TOKEN" = "Bearer __TOKEN__" ]; then line token yes; else line token no; fi
line procs "$(ls /proc | grep -c '^[0-9]')"
line cwd "$(pwd)"
"""


def parse_report(text):
    report = {}
    for line in text.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            report[key] = value
    return report


class SandboxEnv(Env):
    def __init__(self, tmp_path: Path, count: int = 1):
        super().__init__(tmp_path, count=count)
        self.opt = tmp_path / "opt"
        self.opt.mkdir()
        self.canary = tmp_path / "outside" / "secret.txt"
        self.canary.parent.mkdir()
        self.canary.write_text("canary-secret", encoding="utf-8")
        self.sandbox_bin = self.opt / "codebuddy"
        self.sandbox_bin.write_text(
            SANDBOX_PROBE.replace("__ACCOUNTS__", str(self.accounts_path))
            .replace("__CANARY__", str(self.canary))
            .replace("__TOKEN__", self.accounts[0]["access_token"]),
            encoding="utf-8",
        )
        self.sandbox_bin.chmod(0o755)
        self.sleeper = self.opt / "slowbuddy"
        self.sleeper.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
        self.sleeper.chmod(0o755)

    def run(self, **kwargs):
        kwargs.setdefault("sandbox", True)
        kwargs.setdefault("bin_path", str(self.sandbox_bin))
        # 这套探针是 shell 脚本，按 key=value 文本回报「看得见什么」。它验的是牢笼，
        # 不是模型归属，所以显式用 text 输出（JSON 解析只影响产物提取）。
        original = wb.OUTPUT_FORMAT
        wb.OUTPUT_FORMAT = "text"
        try:
            return super().run(**kwargs)
        finally:
            wb.OUTPUT_FORMAT = original

    def probe_report(self, **kwargs):
        result = self.run(**kwargs)
        assert result["ok"] is True, f"探针没跑成：{result}"
        return parse_report(result["output"]), result


needs_bwrap = pytest.mark.skipif(
    not wb.wb_sandbox.available(), reason="本机没有可用的 bwrap，沙箱用例跳过（生产必须 fail closed）"
)


def test_install_roots_is_the_cli_install_tree():
    roots = [str(path) for path in wb.wb_sandbox.install_roots(
        "/opt/jarvis-cbc/bin/codebuddy", "/opt/jarvis-cbc/node/bin")]
    assert roots == ["/opt/jarvis-cbc"]


def _profile_of(argv):
    return "\n".join(argv)


def _write_rules(argv):
    return [
        line for line in _profile_of(argv).splitlines()
        if "file-write*" in line and line.strip().startswith("(allow")
    ]


def test_wrap_builds_a_seatbelt_jail(tmp_path):
    """macOS 是唯一部署平台：牢笼由 seatbelt profile 表达，不是 bwrap 的挂载表。

    语义差异（已写进残余风险）：bwrap 版是「空根，除白名单外整机不可见」；
    seatbelt 版是「整机可读，但家目录/其他账号/外接盘禁读，只有白名单可写」——
    弱一档，但凭据（~/.jarvis/api.key）确实读不到。
    """
    root = tmp_path / "tasks"
    work = root / "work"
    work.mkdir(parents=True)
    argv = wb.wb_sandbox.wrap(["/bin/true"], workdir=work, writable=[work], task_root=root)
    profile = _profile_of(argv)
    assert sandbox_backend.is_wrapped(argv)
    assert "(deny network*)" not in profile  # 等价 bwrap 的 --share-net
    assert f'(deny file-read* file-write* (subpath "{Path.home().resolve()}"))' in profile
    assert str(work.resolve()) in profile
    write_rules = _write_rules(argv)
    assert any(str(work.resolve()) in line for line in write_rules)
    for forbidden in ("/etc/jarvis", "/var/lib/jarvis", "/opt/jarvis", "/root", "/home"):
        assert not any(forbidden in line for line in write_rules), forbidden


@needs_bwrap
def test_sandbox_hides_host_credentials_and_account_store(tmp_path):
    env = SandboxEnv(tmp_path)
    report, _ = env.probe_report(sandbox=True)
    assert report["etc_jarvis"] == "no", "账号库目录在沙箱里必须不存在"
    assert report["accounts"] == "no", "账号库文件在沙箱里必须读不到"
    assert report["canary"] == "no", "白名单外的文件必须读不到"
    assert report["opt_jarvis"] == "no" and report["var_jarvis"] == "no"
    assert report["root"] == "no" and report["home"] == "no"
    assert report["hosts"] == "yes", "白名单里的必需文件要在（否则是笼子建坏了）"
    assert report["token"] == "yes", "令牌仍要经环境变量送达"
    # 负控：同一条探针不套沙箱时看得到账号库与诱饵 —— 否则分不清是沙箱还是探针失灵
    plain, _ = env.probe_report(sandbox=False)
    assert plain["accounts"] == "yes"
    assert plain["canary"] == "yes"
    assert plain["opt_jarvis"] == "yes"


@needs_bwrap
def test_sandbox_read_only_task_dir_blocks_writes(tmp_path):
    env = SandboxEnv(tmp_path)
    read_only, _ = env.probe_report(sandbox=True, allow_write=False)
    assert read_only["write_workdir"] == "no"
    assert "Read-only file system" in read_only["write_workdir_error"]
    writable, _ = env.probe_report(sandbox=True, allow_write=True)
    # 负控：同一探针在 allow_write=True 下写得进去，说明上面不是探针失灵
    assert writable["write_workdir"] == "yes"
    assert writable["write_home"] == "yes", "私有 HOME 必须可写（CLI 要写配置/缓存）"


@needs_bwrap
def test_sandbox_isolates_the_process_table(tmp_path):
    env = SandboxEnv(tmp_path)
    inside, _ = env.probe_report(sandbox=True)
    outside, _ = env.probe_report(sandbox=False)
    assert int(inside["procs"]) <= 6, f"PID 命名空间里不该看到宿主进程：{inside['procs']}"
    assert int(outside["procs"]) > int(inside["procs"])
    assert inside["cwd"] == str(env.workdir.resolve()), "工作目录就是校验过的任务目录"


@needs_bwrap
def test_sandbox_timeout_kills_the_cli(tmp_path):
    env = SandboxEnv(tmp_path)
    started = time.monotonic()
    result = env.run(sandbox=True, bin_path=str(env.sleeper), timeout=1)
    assert result["ok"] is False and result["error_class"] == "timeout"
    assert time.monotonic() - started < 20, "沙箱里的子进程组必须能被掐掉"


def test_sandbox_unavailable_fails_closed(tmp_path, monkeypatch):
    env = SandboxEnv(tmp_path)
    ok = env.run(sandbox=False)
    assert ok["ok"] is True, "负控：夹具本身能跑"
    marker = env.workdir / "probe-call.log"
    assert marker.exists(), "负控：探针确实会在任务目录里留调用标记"
    marker.unlink()
    before = wb.read_state(env.state_path)
    monkeypatch.setattr(wb.wb_sandbox, "probe", lambda refresh=False: (False, "bwrap 不可用"))
    blocked = env.run(sandbox=True)
    assert blocked["ok"] is False
    assert blocked["error_class"] == "sandbox_unavailable"
    assert blocked["attempts"] == []
    assert not marker.exists(), "沙箱不可用时一次 CLI 都不许跑（不许退回宿主机）"
    assert wb.read_state(env.state_path) == before, "也不许动冷却状态"


def test_workbuddy_step_surfaces_sandbox_unavailable(tmp_path):
    def runner(task, **kwargs):  # pragma: no cover - 只验证错误口径
        return {"ok": False, "output": "", "error_class": "sandbox_unavailable"}

    with pytest.raises(Exception) as excinfo:
        tw.run_workbuddy_step(
            None, "任务", tmp_path, {"provider": "workbuddy"}, timeout=5, runner=runner
        )
    assert "workbuddy_sandbox_unavailable" in str(excinfo.value)


# ── 红队 r2 medium：截断令牌片段 ──────────────────────────────────────────────


def test_redact_covers_a_truncated_token_prefix():
    token = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
    text = "token=" + token[:40] + " 其余无关内容"
    out = wb.redact(text, [token])
    assert token[:40] not in out
    assert not any(token[i:i + 12] in out for i in range(len(token) - 11))
    # 负控：不给这个令牌时同一段小写 hex 原样留着（不是通用规则顺手抹的）
    assert token[:40] in wb.redact(text, [])


def test_redact_covers_any_long_fragment_of_a_pool_token():
    token = "abcdef0123456789abcdef0123456789"
    for fragment in (token[:12], token[:13], token[:20], token[:31], token[6:24], token[8:30]):
        out = wb.redact("x " + fragment + " y", [token])
        assert not any(token[i:i + 12] in out for i in range(len(token) - 11)), fragment
        assert out.startswith("x ") and out.endswith(" y")
    # 负控：别的串的同长度片段不受影响（别误伤正文）
    assert "abcdef012345" in wb.redact("x abcdef012345 y", ["zzzz" * 20])


# ── 红队 r2 medium：冷却必须在账号锁内落盘 ───────────────────────────────────


def test_cooldown_is_recorded_while_the_account_lock_is_held(env, monkeypatch):
    env.write_accounts([env.accounts[0]])
    env.set_control({"tok-0": "quota_flat"})
    seen = {}
    real_release = wb.release_account_lock

    def spy(handle):
        seen["at_release"] = wb.read_state(env.state_path).get("accounts", {})
        real_release(handle)

    monkeypatch.setattr(wb, "release_account_lock", spy)
    result = env.run()
    assert result["error_class"] == "quota_exhausted"
    key = wb.account_key(env.accounts[0], 0)
    assert key in seen["at_release"], "放锁时冷却还没落盘 —— 下一个 worker 会拿旧状态重撞这个号"


def test_negative_control_release_before_record_loses_the_cooldown(env, monkeypatch):
    """负控：把落盘摘掉，同一个探针必须看不到冷却 —— 否则上一条测不出时序。"""
    env.write_accounts([env.accounts[0]])
    env.set_control({"tok-0": "quota_flat"})
    seen = {}
    real_release = wb.release_account_lock

    def spy(handle):
        seen["at_release"] = wb.read_state(env.state_path).get("accounts", {})
        real_release(handle)

    monkeypatch.setattr(wb, "release_account_lock", spy)
    monkeypatch.setattr(wb, "_record_attempt", lambda *args, **kwargs: None)
    result = env.run()
    assert result["error_class"] == "quota_exhausted"
    assert wb.account_key(env.accounts[0], 0) not in seen["at_release"]


def test_second_worker_cannot_reuse_an_account_that_just_exhausted(env, monkeypatch):
    env.write_accounts([env.accounts[0]])
    env.set_control({"tok-0": "quota_flat"})
    real_attempt = wb._attempt

    def slow(*args, **kwargs):
        time.sleep(0.25)
        return real_attempt(*args, **kwargs)

    monkeypatch.setattr(wb, "_attempt", slow)
    barrier = threading.Barrier(2)
    results = []
    guard = threading.Lock()

    def worker():
        barrier.wait()
        outcome = env.run(busy_wait=5, busy_poll=0.02)
        with guard:
            results.append(outcome)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results) == 2 and not any(item["ok"] for item in results)
    assert len(env.calls()) == 1, "第二个 worker 在冷却写盘前抢到锁，又撞了一次已经耗尽的号"


def test_provider_workbuddy_keeps_unprefixed_model(tmp_path):
    calls = {}

    def runner(task, **kwargs):
        calls.update(kwargs)
        return {"ok": True, "output": "成品", "error_class": "ok"}

    step = {"provider": "workbuddy", "model_id": "space-bunny"}
    result = tw.run_workbuddy_step(None, "任务", tmp_path, step, timeout=5, runner=runner)
    assert result["text"] == "成品"
    # 模型是否可信另说（池子没标注来源 → 未知）；这里只验下发的名字没被换成默认模型。
    assert result["model_unverified"] is True
    assert calls["model"] == "space-bunny"
    # 负控：真没写 model_id 时才落到默认模型
    calls.clear()
    tw.run_workbuddy_step(None, "任务", tmp_path, {"provider": "workbuddy"}, timeout=5, runner=runner)
    assert calls["model"] == wb.DEFAULT_MODEL


# ── 红队 r5 high：workdir 是调用方可控参数，必须过边界校验 ────────────────────
#
# 事故形态：``wrap()`` 只把 workdir 原样挂进空根。调用方（或某个把 workdir 算错的
# 步骤）传 ``/etc/jarvis``，账号库就原样进了笼子；``allow_write=True`` 时还是可写
# 挂载。所以边界必须在 wb_pool.run() 与 wb_sandbox.wrap() 两层都成立。


def test_workdir_outside_task_root_is_refused(env, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    result = env.run(workdir=str(outside))
    assert result["ok"] is False
    assert result["error_class"] == "workdir_refused"
    assert result["refusal"] == "outside_task_root"
    assert result["attempts"] == []
    assert env.calls() == [], "被拒绝的工作目录一次 CLI 都不许跑"


def test_negative_control_same_dir_runs_when_it_is_under_the_task_root(env):
    """负控：同一个目录、同一条探针，只要在任务根下就必须跑起来。

    跑不起来就说明上一条不是被边界挡的，而是探针坏了。
    """
    env.set_control({"default": "ok"})
    result = env.run(workdir=str(env.workdir))
    assert result["ok"] is True
    assert len(env.calls()) == 1


@pytest.mark.parametrize("path", ["/etc", "/root", "/home", "/var/lib/jarvis", "/opt"])
def test_sensitive_dirs_are_refused_as_workdir(env, path):
    result = env.run(workdir=path)
    assert result["error_class"] == "workdir_refused"
    assert result["refusal"] in {"outside_task_root", "missing_workdir"}
    assert env.calls() == []


@pytest.mark.parametrize("path", ["/etc", "/root", "/home", "/var/lib/jarvis", "/opt"])
def test_task_root_itself_cannot_be_sensitive(path):
    """把任务根指到 /etc 也不行 —— 否则「在任务根之下」就成了绕过条件。"""
    with pytest.raises(wb.wb_sandbox.WorkdirRefused) as excinfo:
        wb.wb_sandbox.check_workdir(path, path, euid=0)
    # macOS exposes /etc and /var as symlinks; the stricter symlink refusal is
    # equivalent for this security boundary and must not be weakened.
    assert excinfo.value.reason in {
        "task_root_sensitive",
        "task_root_too_broad",
        "task_root_is_symlink",
    }


def test_symlinked_workdir_is_refused(env):
    link = env.task_root / "escape"
    link.symlink_to("/etc")
    result = env.run(workdir=str(link))
    assert result["error_class"] == "workdir_refused"
    assert result["refusal"] == "symlink_in_workdir"
    assert env.calls() == []
    # 指向任务根内部的软链也拒绝：校验通过之后再替换目标就是经典 TOCTOU
    inner = env.task_root / "inner"
    inner.mkdir()
    inner_link = env.task_root / "inner-link"
    inner_link.symlink_to(inner)
    with pytest.raises(wb.wb_sandbox.WorkdirRefused) as excinfo:
        wb.wb_sandbox.check_workdir(inner_link, env.task_root)
    assert excinfo.value.reason == "symlink_in_workdir"


def test_workdir_owner_must_be_the_run_user(env):
    with pytest.raises(wb.wb_sandbox.WorkdirRefused) as excinfo:
        wb.wb_sandbox.check_workdir(env.workdir, env.task_root, euid=os.geteuid() + 1)
    assert excinfo.value.reason.endswith("owner_mismatch")


@pytest.mark.skipif(os.geteuid() != 0, reason="需要 root 才能把目录 chown 给别人")
def test_workdir_owned_by_another_user_is_refused(env):
    os.chown(env.workdir, 1, 1)
    with pytest.raises(wb.wb_sandbox.WorkdirRefused) as excinfo:
        wb.wb_sandbox.check_workdir(env.workdir, env.task_root)
    assert excinfo.value.reason == "workdir_owner_mismatch"


def test_missing_workdir_is_refused_not_created(env):
    missing = env.task_root / "not-created"
    result = env.run(workdir=str(missing))
    assert result["error_class"] == "workdir_refused"
    assert result["refusal"] == "missing_workdir"
    assert not missing.exists(), "不许偷偷替调用方建目录"


def test_wrap_refuses_workdir_outside_task_root(tmp_path):
    root = tmp_path / "tasks"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(wb.wb_sandbox.WorkdirRefused) as excinfo:
        wb.wb_sandbox.wrap(["/bin/true"], workdir=outside, task_root=root)
    assert excinfo.value.reason == "outside_task_root"
    # 负控：同一对参数，workdir 放进任务根就能构造出命令行
    inside = root / "job"
    inside.mkdir()
    assert str(inside.resolve()) in _profile_of(wb.wb_sandbox.wrap(["/bin/true"], workdir=inside, task_root=root))


def test_writable_mounts_are_bounded(tmp_path):
    root = tmp_path / "tasks"
    work = root / "job"
    work.mkdir(parents=True)
    for bad in ("/etc", "/usr"):
        with pytest.raises(wb.wb_sandbox.WorkdirRefused) as excinfo:
            wb.wb_sandbox.wrap(["/bin/true"], workdir=work, writable=[bad], task_root=root)
        assert excinfo.value.reason == "writable_outside_task_or_scratch"
    # 负控：任务目录本身可写是允许的（allow_write 的正当用法）
    argv = wb.wb_sandbox.wrap(["/bin/true"], workdir=work, writable=[work], task_root=root)
    assert any(str(work.resolve()) in line for line in _write_rules(argv))


def test_attempt_private_scratch_dir_may_be_writable(tmp_path):
    """本次尝试的 HOME/配置目录在 scratch 下，必须仍能挂可写（否则 CLI 起不来）。"""
    root = tmp_path / "tasks"
    work = root / "job"
    work.mkdir(parents=True)
    private = Path(tempfile.mkdtemp(prefix="wb-run-"))
    try:
        argv = wb.wb_sandbox.wrap(["/bin/true"], workdir=work, writable=[private], task_root=root)
        assert any(str(private.resolve()) in line for line in _write_rules(argv))
    finally:
        shutil.rmtree(private, ignore_errors=True)
    # 负控：系统临时目录本身不能被整个挂成可写（那等于把 /tmp 全递进去）
    with pytest.raises(wb.wb_sandbox.WorkdirRefused) as excinfo:
        wb.wb_sandbox.wrap(
            ["/bin/true"], workdir=work, writable=[wb.wb_sandbox.scratch_root()], task_root=root
        )
    assert excinfo.value.reason == "writable_outside_task_or_scratch"


def test_read_only_mounts_cannot_expose_host_secrets(tmp_path):
    root = tmp_path / "tasks"
    work = root / "job"
    work.mkdir(parents=True)
    for bad in ("/etc", "/root", "/home"):
        with pytest.raises(wb.wb_sandbox.WorkdirRefused) as excinfo:
            wb.wb_sandbox.wrap(["/bin/true"], workdir=work, read_only=[bad], task_root=root)
        assert excinfo.value.reason == "sensitive_read_only"
    # 负控：CLI 安装根本身（测试替身的 <tmp>/opt）是允许的只读挂载
    argv = wb.wb_sandbox.wrap(["/bin/true"], workdir=work, read_only=[str(root)], task_root=root)
    assert f'(allow file-read* (subpath "{Path(root).resolve()}"))' in _profile_of(argv)


def test_workbuddy_step_surfaces_workdir_refused(tmp_path):
    def runner(task, **kwargs):  # pragma: no cover - 只验证错误口径
        return {"ok": False, "output": "", "error_class": "workdir_refused", "refusal": "outside_task_root"}

    with pytest.raises(Exception) as excinfo:
        tw.run_workbuddy_step(
            None, "任务", tmp_path, {"provider": "workbuddy"}, timeout=5, runner=runner
        )
    assert "workbuddy_workdir_refused" in str(excinfo.value)


# ── 红队 r5 medium：代理/CA 环境值可能带别家凭据，默认全部剔除 ────────────────


def test_inherited_proxy_values_are_not_passed(env, monkeypatch):
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "ALL_PROXY"):
        monkeypatch.setenv(key, "http://user:pass@proxy.internal:3128")
    monkeypatch.setenv("NO_PROXY", "localhost")
    env.set_control({"default": "ok"})
    env.run()
    proxy = env.calls()[0]["proxy"]
    assert proxy == {key: None for key in proxy}, f"代理变量不该传给第三方 CLI：{proxy}"


def test_explicit_proxy_without_credentials_is_passed(env, monkeypatch):
    monkeypatch.setenv("JARVIS_WB_PROXY", "http://proxy.internal:3128")
    env.set_control({"default": "ok"})
    env.run()
    proxy = env.calls()[0]["proxy"]
    assert proxy["http_proxy"] == "http://proxy.internal:3128"
    assert proxy["HTTPS_PROXY"] == "http://proxy.internal:3128"


def test_explicit_proxy_with_credentials_is_refused(env, monkeypatch):
    monkeypatch.setenv("JARVIS_WB_PROXY", "http://user:pass@proxy.internal:3128")
    env.set_control({"default": "ok"})
    env.run()
    proxy = env.calls()[0]["proxy"]
    assert proxy == {key: None for key in proxy}
    assert env.calls()[0]["stdin"]  # 任务照跑，只是不带代理


def test_ca_path_pointing_at_a_private_key_is_not_passed(env, monkeypatch, tmp_path):
    key = tmp_path / "server.key"
    key.write_text("-----BEGIN PRIVATE KEY-----\nMIIB\n-----END PRIVATE KEY-----\n", encoding="utf-8")
    cert = tmp_path / "ca.pem"
    cert.write_text("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n", encoding="utf-8")
    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", str(key))
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    env.set_control({"default": "ok"})
    env.run()
    ca = env.calls()[0]["ca"]
    assert ca["NODE_EXTRA_CA_CERTS"] is None, "私钥路径不许递给第三方 CLI"
    assert ca["SSL_CERT_FILE"] == str(cert)
