"""model_roster：默认三站、只存 key 路径、7 天统计汇总、canary/promote/rollback 与审计。

统计用例的数字全部手算对拍（元）：
  deepseek-flash 输入 2.0 元/M、输出 8.0 元/M（deploy/model-prices.yaml）
  mystery-model  未在价格表 -> cost_ledger 保守默认 2.0 / 8.0 元/M，并标 price_unknown
"""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import stat
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path
from typing import Any

import company_policy as policy
import model_roster as roster
import redteam_pin
from site_paths import site_path
from evidence_support import private_scratch_base

NOW = dt.datetime(2026, 10, 29, 12, 0, tzinfo=dt.UTC)


def iso(delta: dt.timedelta) -> str:
    return (NOW - delta).isoformat(timespec="seconds")


def write_private(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    path.chmod(0o600)


def write_text_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)


def policy_with_guardrail(root: Path, *, redteam_model: str | None = None) -> dict[str, Any]:
    """写一份可读的策略文件（换模型门禁的事实来源）。

    故意**没有** ``relaxed=`` 参数：放松底线只能走
    :func:`relax_the_independence_guardrail`（带回执的 update）。手写一个 ``false``
    现在不算放松——读侧门禁会把它回退成 true（ri5 high），留着这个参数只会写出
    一份「看起来放松、实际没放松」的假文件。
    """
    data = policy.default_policy(memory_bytes=8 * 1024**3)
    # 测试策略明确登记执行/评审岗位，不能靠生产默认偷偷带型号。
    data["roles"]["worker"]["model_id"] = "deepseek-v4.1-flash"
    data["roles"]["thinker"]["model_id"] = "deepseek-v4-pro"
    data["roles"]["redteam"].update(model_id="glm-5.3", fallback_model_id="qwen3.8-flash")
    data["redteam"]["model_id"] = "glm-5.3"
    if redteam_model is not None:
        data["roles"]["redteam"]["model_id"] = redteam_model
        data["redteam"]["model_id"] = redteam_model
    write_private(policy.policy_path(root), data)
    return data


def always_valid_receipt(receipt: Any, *, consume: bool = True) -> dict[str, Any]:
    """验签器替身：回执形状合格就算验过（真假由 company_policy 的测试覆盖）。"""
    return {
        "valid": True,
        # 读路径只认签名结论，不从 replayed 反推（ri6 medium）。
        "signature_valid": True,
        "reason": "ok",
        "replayed": False,
        "review_id": str(receipt.get("review_id") or ""),
    }


def relax_the_independence_guardrail(root: Path) -> None:
    """按**授权路径**放松 ``redteam_differs_from_executor``，回执存档进策略文件。

    直接在手写文件里放一个 ``false`` 已经不算放松了（ri5 high：读侧门禁会把没有回执
    作证的放松回退成 true），所以这里走一次 ``company_policy.update`` + loosened 回执。
    调用方要在同一个 ``_verifier_state`` 替身作用域里读策略，等价于生产里密钥一直在。
    """
    patch = {"guardrails": {"redteam_differs_from_executor": False}}
    digests = policy.change_digests(root, patch, now=NOW)
    receipt = {
        "review_id": "rt-2026-10-29-relax",
        "verdict": "pass",
        "accepted": True,
        "requires_human": False,
        "loosened": True,
        "old_sha256": digests["old_sha256"],
        "new_sha256": digests["new_sha256"],
        "nonce": "0123456789abcdef0123456789abcdef",
        "ts_epoch": 1_793_275_200,
        "receipt_hmac": "deadbeef",
    }
    policy.update(root, patch, "ceo", "红队评审后放松独立性底线", receipt, now=NOW)


def write_traces(
    root: Path, current: list[dict[str, Any]], rotated: list[dict[str, Any]] | None = None
) -> None:
    folder = root / "turn-traces"
    folder.mkdir(parents=True, exist_ok=True)
    if rotated:
        with (folder / "trace-0001.jsonl").open("w", encoding="utf-8") as handle:
            for record in rotated:
                handle.write(json.dumps(record) + "\n")
    with (folder / "current.jsonl").open("w", encoding="utf-8") as handle:
        for record in current:
            handle.write(json.dumps(record) + "\n")


def trace_record(
    model: str | None,
    *,
    ts: str,
    state: str | None = "response_received",
    elapsed: int | None = 100,
    usage: dict[str, int] | None = None,
    phase: str = "inner",
    **extra: Any,
) -> dict[str, Any]:
    record: dict[str, Any] = {"ts": ts, "phase": phase, "elapsed_ms": elapsed}
    if model is not None:
        record["model"] = model
    if state is not None:
        record["result_state"] = state
    if usage is not None:
        record["usage"] = usage
    record.update(extra)
    return record


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = private_scratch_base()
        self.temp = tempfile.TemporaryDirectory(dir=self.scratch)
        self.root = Path(self.temp.name) / "data"
        # 测试用的假中转站（example.invalid）不在生产「文件名 → 主机」绑定表里：
        # 这里显式加几条测试专用绑定。生产表本身是代码常量，花名册扩展不了它；
        # 安全用例在 test_roster_key_binding.py 里用未打补丁的生产表跑。
        patcher = unittest.mock.patch.dict(
            roster.KEY_FILE_HOSTS,
            {
                "relay2.key": "relay2.example.invalid",
                "relay2b.key": "relay2.example.invalid",
                "race.key": "race.example.invalid",
                "x.key": "x.example.invalid",
                "leaky.key": "leaky.example.invalid",
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        self.temp.cleanup()
        self.scratch.rmdir()

    def audit_records(self) -> list[dict[str, Any]]:
        path = roster.audit_path(self.root)
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def audit_commits(self) -> list[dict[str, Any]]:
        return [item for item in self.audit_records() if item.get("phase") == "committed"]

    def audit_actions(self) -> list[str]:
        return [item["action"] for item in self.audit_commits()]


class DefaultRosterTests(Base):
    def test_first_load_creates_three_relays_with_key_paths_only(self) -> None:
        loaded = roster.load(self.root)
        # 候选 13：不再钉死线路全集（花名册会随上线模型增减线路），只要求原有五条仍在。
        self.assertLessEqual(
            {"deepseek", "77api", "77api-claude", "77api-claude-095", "dashscope"},
            set(loaded.relays),
        )
        self.assertEqual(loaded.relays["deepseek"].base_url, "https://api.deepseek.com")
        self.assertEqual(loaded.relays["77api"].base_url, "https://77api.top/v1")
        self.assertEqual(
            loaded.relays["dashscope"].base_url,
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
        )
        for relay in loaded.relays.values():
            self.assertTrue(relay.key_file.startswith(site_path("/etc/jarvis/")))
            self.assertFalse(relay.key_file.lower().startswith("sk-"))

        path = roster.roster_path(self.root)
        self.assertTrue(path.is_file())
        mode = stat.S_IMODE(path.stat().st_mode)
        self.assertEqual(mode, 0o600)
        folder_mode = stat.S_IMODE(path.parent.stat().st_mode)
        self.assertEqual(folder_mode, 0o700)
        text = path.read_text(encoding="utf-8")
        self.assertNotIn("sk-", text)

        raw = json.loads(text)
        for entry in raw["models"].values():
            self.assertIn("key_file", entry)
            self.assertNotIn("api_key", entry)
            self.assertNotIn("key", entry)

        expected = {
            "deepseek-flash",
            "deepseek-v4.1-flash",
            "qwen-flash",
            "qwen3.8-max",
            "qwen3.8-flash",
            "qwen3-vl-plus",
            "glm-5.3",
            "deepseek-v4-pro",
            "qwen-image-3.0",
            "wan2.7-t2v",
            "text-embedding-v4",
            "claude-opus-5-5",
            "claude-sonnet-5-5",
            "claude-opus-5-5-095",
            "claude-sonnet-5-5-095",
        }
        # 候选 13：上线花名册会增加模型，这里只要求原有条目仍在（新增清单见 test_golive_r13.py）。
        self.assertLessEqual(expected, set(loaded.models))
        flash = loaded.models["deepseek-flash"]
        self.assertEqual(flash.capabilities, ("chat", "reasoning", "code"))
        self.assertEqual(flash.price, {"input_cny_per_mtok": 2.0, "output_cny_per_mtok": 8.0})
        self.assertEqual(flash.context_length, 65536)
        self.assertTrue(flash.source.startswith("https://"))
        self.assertEqual(loaded.models["qwen-image-3.0"].capabilities, ("image",))
        self.assertIsNone(loaded.models["qwen-image-3.0"].price)

    def test_second_load_round_trips(self) -> None:
        first = roster.load(self.root)
        second = roster.load(self.root)
        self.assertEqual(first.to_dict(), second.to_dict())

    def test_corrupt_file_raises_and_is_not_overwritten(self) -> None:
        path = roster.roster_path(self.root)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_text('{"schema_version": 1,', encoding="utf-8")
        path.chmod(0o600)
        before = path.read_bytes()
        with self.assertRaises(roster.RosterError):
            roster.load(self.root)
        self.assertEqual(path.read_bytes(), before)

    def test_unknown_schema_version_rejected(self) -> None:
        path = roster.roster_path(self.root)
        write_private(path, {"schema_version": 99, "relays": {}, "models": {}})
        with self.assertRaises(roster.RosterError):
            roster.load(self.root)


class AddRelayTests(Base):
    def test_add_relay_with_models_never_persists_key_material(self) -> None:
        loaded = roster.add_relay(
            self.root,
            "relay2",
            "https://relay2.example.invalid/v1",
            site_path("/etc/jarvis/relay2.key"),
            models=[
                {
                    "id": "claude-opus-5-5",
                    "capabilities": ("chat", "reasoning"),
                    "price": {"input_cny_per_mtok": 30.0, "output_cny_per_mtok": 120.0},
                    "context_length": 200000,
                    "notes": "Sir 之后给 key",
                    "source": "https://example.invalid/evals",
                }
            ],
            actor="ceo",
            reason="新增中转站",
            now=NOW,
        )
        entry = loaded.models["claude-opus-5-5"]
        self.assertEqual(entry.relay, "relay2")
        self.assertEqual(entry.base_url, "https://relay2.example.invalid/v1")
        self.assertEqual(entry.api_mode, "chat_completions")
        self.assertEqual(entry.key_file, site_path("/etc/jarvis/relay2.key"))
        self.assertEqual(entry.capabilities, ("chat", "reasoning"))
        self.assertEqual(entry.price, {"input_cny_per_mtok": 30.0, "output_cny_per_mtok": 120.0})

        raw = json.loads(roster.roster_path(self.root).read_text(encoding="utf-8"))
        relay = raw["relays"]["relay2"]
        self.assertEqual(set(relay), {"base_url", "key_file", "api_mode"})
        self.assertEqual(relay["key_file"], site_path("/etc/jarvis/relay2.key"))
        self.assertNotIn("api_key", json.dumps(raw))

        with roster.roster_path(self.root).open(encoding="utf-8") as handle:
            self.assertNotIn("sk-", handle.read())

    def test_relay_rejects_key_material_in_key_file(self) -> None:
        fake_key = "sk-" + "live" + "-" + "0" * 16
        with self.assertRaises(roster.RosterError) as caught:
            roster.add_relay(
                self.root,
                "leaky",
                "https://leaky.example.invalid/v1",
                fake_key,
            )
        self.assertIn("never key material", str(caught.exception))
        loaded = roster.load(self.root)
        self.assertNotIn("leaky", loaded.relays)
        self.assertFalse(roster.audit_path(self.root).exists())

    def test_relay_rejects_relative_key_path_and_bad_url(self) -> None:
        with self.assertRaises(roster.RosterError):
            roster.add_relay(self.root, "x", "https://x.example.invalid", "keys/x.key")
        with self.assertRaises(roster.RosterError):
            roster.add_relay(
                self.root, "x", "ftp://x.example.invalid", site_path("/etc/jarvis/x.key")
            )

    def test_adding_same_relay_updates_and_audits_both_actions(self) -> None:
        roster.add_relay(
            self.root,
            "relay2",
            "https://relay2.example.invalid/v1",
            site_path("/etc/jarvis/relay2.key"),
            models=[{"id": "relay2-model", "capabilities": ("chat",)}],
        )
        updated = roster.add_relay(
            self.root,
            "relay2",
            "https://relay2.example.invalid/v2",
            site_path("/etc/jarvis/relay2b.key"),
        )
        self.assertEqual(
            updated.models["relay2-model"].base_url, "https://relay2.example.invalid/v2"
        )
        self.assertEqual(
            updated.models["relay2-model"].key_file, site_path("/etc/jarvis/relay2b.key")
        )
        self.assertEqual(self.audit_actions(), ["relay.add", "relay.update"])

    def test_add_model_requires_known_relay_and_valid_fields(self) -> None:
        roster.load(self.root)
        with self.assertRaises(roster.RosterError):
            roster.add_model(self.root, "m1", "nope")
        with self.assertRaises(roster.RosterError):
            roster.add_model(self.root, "m1", "deepseek", capabilities=("telepathy",))
        with self.assertRaises(roster.RosterError):
            roster.add_model(
                self.root,
                "m1",
                "deepseek",
                price={"input_cny_per_mtok": -1.0, "output_cny_per_mtok": 1.0},
            )
        with self.assertRaises(roster.RosterError):
            roster.add_model(
                self.root,
                "m1",
                "deepseek",
                price={"input_cny_per_mtok": 1.0, "output_cny_per_mtok": 1.0},
                context_length=0,
            )

    def test_add_model_on_existing_relay_inherits_endpoint(self) -> None:
        roster.load(self.root)
        loaded = roster.add_model(
            self.root,
            "qwen3.8-turbo",
            "dashscope",
            capabilities=("chat", "code"),
            price={"input": 0.5, "output": 2.0},
            now=NOW,
        )
        entry = loaded.models["qwen3.8-turbo"]
        self.assertEqual(entry.base_url, "https://dashscope.aliyuncs.com/compatible-mode/v1")
        self.assertEqual(entry.key_file, site_path("/etc/jarvis/dashscope.key"))
        self.assertEqual(entry.price, {"input_cny_per_mtok": 0.5, "output_cny_per_mtok": 2.0})
        self.assertEqual(self.audit_actions(), ["model.add"])

    def test_available_model_ids_requires_existing_key_file(self) -> None:
        folder = Path(self.temp.name) / "keys"
        folder.mkdir()
        key_file = folder / "relay2.key"
        key_file.write_text("placeholder\n", encoding="utf-8")
        key_file.chmod(0o600)
        with unittest.mock.patch.object(roster, "KEY_DIRS", (*roster.KEY_DIRS, folder)):
            roster.add_relay(
                self.root, "relay2", "https://relay2.example.invalid/v1", str(key_file)
            )
            roster.add_model(self.root, "relay2-model", "relay2")
            available = roster.available_model_ids(self.root)
        self.assertIn("relay2-model", available)
        self.assertNotIn("deepseek-flash", available)

    def test_clean_roster_has_no_available_models_without_keys(self) -> None:
        roster.load(self.root)
        self.assertEqual(roster.available_model_ids(self.root), ())


class StatsTests(Base):
    def setUp(self) -> None:
        super().setUp()
        write_traces(
            self.root,
            current=[
                trace_record(
                    "deepseek-flash",
                    ts=iso(dt.timedelta(hours=1)),
                    elapsed=100,
                    usage={"prompt_tokens": 1000000},
                ),
                trace_record(
                    "deepseek-flash",
                    ts=iso(dt.timedelta(hours=2)),
                    elapsed=300,
                    usage={"completion_tokens": 1000000},
                ),
                trace_record(
                    "deepseek-v4.1-flash",
                    ts=iso(dt.timedelta(hours=3)),
                    state="child_failed",
                    elapsed=400,
                ),
                trace_record(
                    "mystery-model",
                    ts=iso(dt.timedelta(hours=5)),
                    elapsed=50,
                    usage={"prompt_tokens": 1000000, "completion_tokens": 1000000},
                ),
                # 窗口外：调用与花费都不应计入
                trace_record(
                    "deepseek-flash",
                    ts=iso(dt.timedelta(days=10)),
                    elapsed=500,
                    usage={"prompt_tokens": 2000000},
                ),
                # 迟到的评审回填不是一次模型调用
                trace_record(
                    "deepseek-flash",
                    ts=iso(dt.timedelta(minutes=1)),
                    record_kind="judge_backfill",
                    phase="judge",
                ),
                # 没有 model 的行同样不计入按模型统计
                trace_record(None, ts=iso(dt.timedelta(hours=4)), elapsed=10),
            ],
            rotated=[
                trace_record(
                    "deepseek-flash",
                    ts=iso(dt.timedelta(days=2)),
                    elapsed=200,
                )
            ],
        )

    def test_stats_window_success_elapsed_and_cost(self) -> None:
        result = roster.stats(self.root, days=7, now=NOW)
        models = result["models"]
        self.assertEqual(set(models), {"deepseek-flash", "deepseek-v4.1-flash", "mystery-model"})
        flash = models["deepseek-flash"]
        self.assertEqual(flash["calls"], 3)
        self.assertEqual(flash["successes"], 3)
        self.assertEqual(flash["success_rate"], 1.0)
        self.assertEqual(flash["avg_elapsed_ms"], 200.0)
        self.assertEqual(flash["input_tokens"], 1000000)
        self.assertEqual(flash["output_tokens"], 1000000)
        self.assertEqual(flash["cost_cny"], 10.0)
        self.assertFalse(flash["price_unknown"])

        failed = models["deepseek-v4.1-flash"]
        self.assertEqual(failed["calls"], 1)
        self.assertEqual(failed["success_rate"], 0.0)
        self.assertEqual(failed["avg_elapsed_ms"], 400.0)
        self.assertEqual(failed["cost_cny"], 0.0)

        mystery = models["mystery-model"]
        self.assertEqual(mystery["calls"], 1)
        self.assertEqual(mystery["cost_cny"], 10.0)
        self.assertTrue(mystery["price_unknown"])

        self.assertEqual(result["totals"]["calls"], 5)
        self.assertEqual(result["totals"]["successes"], 4)
        self.assertEqual(result["totals"]["cost_cny"], 20.0)
        self.assertEqual(
            result["totals"]["price_unknown_models"],
            ["deepseek-v4.1-flash", "mystery-model"],
        )
        self.assertEqual(result["days"], 7)
        self.assertEqual(result["since"], "2026-10-22T12:00:00+00:00")

    def test_stats_without_traces_is_empty_not_invented(self) -> None:
        empty = Path(self.temp.name) / "empty"
        result = roster.stats(empty, days=7, now=NOW)
        self.assertEqual(result["models"], {})
        self.assertEqual(result["totals"]["calls"], 0)
        self.assertEqual(result["totals"]["cost_cny"], 0.0)

    def test_stats_rejects_bad_window(self) -> None:
        for value in (0, -1, "7", 7.0):
            with self.subTest(value=value), self.assertRaises(roster.RosterError):
                roster.stats(self.root, days=value, now=NOW)  # type: ignore[arg-type]

    # ---- 红队 r9 high #2：显式窗口 + 模型过滤 ---------------------------------
    def test_stats_accepts_an_explicit_window_and_model_filter(self) -> None:
        since = NOW - dt.timedelta(hours=6)
        result = roster.stats(self.root, now=NOW, since=since, until=NOW)
        self.assertEqual(
            set(result["models"]),
            {"deepseek-flash", "deepseek-v4.1-flash", "mystery-model"},
        )
        self.assertEqual(result["models"]["deepseek-flash"]["calls"], 2)
        self.assertEqual(result["since"], since.isoformat(timespec="seconds"))
        self.assertEqual(result["until"], NOW.isoformat(timespec="seconds"))
        self.assertIsNone(result["models_filter"])

        filtered = roster.stats(self.root, now=NOW, since=since, models=["DeepSeek-Flash"])
        self.assertEqual(set(filtered["models"]), {"deepseek-flash"})
        self.assertEqual(filtered["models_filter"], ["deepseek-flash"])
        self.assertEqual(filtered["models"]["deepseek-flash"]["calls"], 2)

    def test_stats_window_start_is_honoured_even_inside_the_default_days(self) -> None:
        """窗口起点早于 days 推算的 cutoff 时，since 说了算（灰度可能跑很久）。"""
        since = NOW - dt.timedelta(days=10)
        result = roster.stats(self.root, days=1, now=NOW, since=since)
        self.assertIn("deepseek-flash", result["models"])
        self.assertGreaterEqual(result["models"]["deepseek-flash"]["calls"], 3)
        self.assertEqual(result["since"], since.isoformat(timespec="seconds"))

    def test_stats_rejects_an_inverted_window(self) -> None:
        with self.assertRaises(roster.RosterError):
            roster.stats(self.root, now=NOW, since=NOW, until=NOW - dt.timedelta(hours=1))
        with self.assertRaises(roster.RosterError):
            roster.stats(self.root, now=NOW, since="not-a-time")


class SwapTests(Base):
    def setUp(self) -> None:
        super().setUp()
        roster.load(self.root)

    def actions(self) -> list[str]:
        return self.audit_actions()

    def test_canary_promote_then_rollback_restores_previous_model(self) -> None:
        change = roster.propose_swap(
            self.root, "worker", "deepseek-flash", "快模型先试 10%", traffic_pct=10, now=NOW
        )
        self.assertEqual(change["status"], "canary")
        self.assertEqual(change["traffic_pct"], 10)
        self.assertIsNone(change["from_model_id"])
        self.assertIsNone(roster.role_model(self.root, "worker"))
        self.assertEqual(
            roster.active_canary(self.root, "worker")["change_id"], change["change_id"]
        )

        promoted = roster.promote(self.root, change["change_id"], reason="canary 通过", now=NOW)
        self.assertEqual(promoted["status"], "promoted")
        self.assertEqual(roster.role_model(self.root, "worker"), "deepseek-flash")
        self.assertIsNone(roster.active_canary(self.root, "worker"))
        with self.assertRaises(roster.RosterError):
            roster.promote(self.root, change["change_id"], now=NOW)

        second = roster.propose_swap(
            self.root, "worker", "deepseek-v4-pro", "再试强模型", traffic_pct=20, now=NOW
        )
        self.assertEqual(second["from_model_id"], "deepseek-flash")
        roster.promote(self.root, second["change_id"], now=NOW)
        self.assertEqual(roster.role_model(self.root, "worker"), "deepseek-v4-pro")

        rolled = roster.rollback(self.root, second["change_id"], reason="回滚", now=NOW)
        self.assertEqual(rolled["status"], "rolled_back")
        self.assertEqual(roster.role_model(self.root, "worker"), "deepseek-flash")
        with self.assertRaises(roster.RosterError):
            roster.rollback(self.root, second["change_id"], now=NOW)
        self.assertEqual(
            self.actions(),
            ["swap.propose", "swap.promote", "swap.propose", "swap.promote", "swap.rollback"],
        )

    def test_canary_rollback_does_not_touch_active_roles(self) -> None:
        first = roster.propose_swap(self.root, "ceo", "deepseek-v4-pro", "ceo 试用", now=NOW)
        roster.promote(self.root, first["change_id"], now=NOW)
        self.assertEqual(roster.role_model(self.root, "ceo"), "deepseek-v4-pro")

        second = roster.propose_swap(self.root, "ceo", "qwen3.8-max", "再试一个", now=NOW)
        roster.rollback(self.root, second["change_id"], reason="失败", now=NOW)
        self.assertEqual(roster.role_model(self.root, "ceo"), "deepseek-v4-pro")

    def test_new_canary_supersedes_open_one(self) -> None:
        first = roster.propose_swap(self.root, "thinker", "deepseek-v4-pro", "a", now=NOW)
        second = roster.propose_swap(self.root, "thinker", "qwen3.8-max", "b", now=NOW)
        self.assertNotEqual(first["change_id"], second["change_id"])
        statuses = {item["change_id"]: item["status"] for item in roster.changes(self.root)}
        self.assertEqual(statuses[first["change_id"]], "superseded")
        self.assertEqual(statuses[second["change_id"]], "canary")
        self.assertEqual(
            roster.active_canary(self.root, "thinker")["change_id"], second["change_id"]
        )

    def test_swap_rejects_unknown_role_model_and_bad_share(self) -> None:
        with self.assertRaises(roster.RosterError):
            roster.propose_swap(self.root, "cto", "deepseek-flash", "x", now=NOW)
        with self.assertRaises(roster.RosterError):
            roster.propose_swap(self.root, "worker", "not-a-model", "x", now=NOW)
        for share in (0, 51, 10.0):
            with self.subTest(share=share), self.assertRaises(roster.RosterError):
                roster.propose_swap(
                    self.root, "worker", "deepseek-flash", "x", traffic_pct=share, now=NOW
                )
        with self.assertRaises(roster.RosterError):
            roster.propose_swap(self.root, "worker", "deepseek-flash", "   ", now=NOW)

    def test_audit_log_is_append_only_and_has_no_key_material(self) -> None:
        change = roster.propose_swap(self.root, "worker", "deepseek-flash", "试", now=NOW)
        roster.promote(self.root, change["change_id"], now=NOW)
        text = roster.audit_path(self.root).read_text(encoding="utf-8")
        phases = [(item["action"], item["phase"]) for item in self.audit_records()]
        self.assertEqual(
            phases,
            [
                ("swap.propose", "pending"),
                ("swap.propose", "committed"),
                ("swap.promote", "pending"),
                ("swap.promote", "committed"),
            ],
        )
        commits = self.audit_commits()
        pending = [item for item in self.audit_records() if item.get("phase") == "pending"]
        self.assertEqual(pending[0]["actor"], "ceo")
        self.assertEqual(pending[0]["traffic_pct"], 10)
        self.assertEqual(pending[1]["model_id"], "deepseek-flash")
        self.assertEqual(commits[1]["txn_id"], pending[1]["txn_id"])
        self.assertNotIn("sk-", text)


class CliTests(Base):
    def test_list_prints_paths_never_keys(self) -> None:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = roster.main(["list", "--root", str(self.root)])
        self.assertEqual(code, 0)
        output = buffer.getvalue()
        self.assertIn("dashscope", output)
        self.assertIn("key_file", output)
        self.assertIn(site_path("/etc/jarvis/dashscope.key"), output)
        self.assertNotIn("sk-", output)


class StatsWindowBoundaryTests(Base):
    """finding 5：成本与调用必须用同一个精确时间窗口，不按北京「天」整日计入。"""

    def test_record_before_cutoff_on_the_same_beijing_day_is_excluded_from_cost(self) -> None:
        # cutoff = 2026-10-22T12:00Z == 北京 2026-10-22 20:00
        # 北京 19:00（cutoff 前 1 小时）的 1M 输入：旧实现会把它的 2.0 元算进成本。
        write_traces(
            self.root,
            current=[
                trace_record(
                    "deepseek-flash",
                    ts=iso(dt.timedelta(hours=1)),
                    usage={"prompt_tokens": 1_000_000},
                ),
                trace_record(
                    "deepseek-flash",
                    ts="2026-10-22T11:00:00+00:00",
                    usage={"prompt_tokens": 1_000_000},
                ),
            ],
        )
        flash = roster.stats(self.root, days=7, now=NOW)["models"]["deepseek-flash"]
        self.assertEqual(flash["calls"], 1)
        self.assertEqual(flash["cost_cny"], 2.0)

    def test_record_exactly_at_cutoff_is_counted(self) -> None:
        write_traces(
            self.root,
            current=[
                trace_record(
                    "deepseek-flash",
                    ts="2026-10-22T12:00:00+00:00",
                    usage={"prompt_tokens": 1_000_000},
                )
            ],
        )
        flash = roster.stats(self.root, days=7, now=NOW)["models"]["deepseek-flash"]
        self.assertEqual(flash["calls"], 1)
        self.assertEqual(flash["cost_cny"], 2.0)


class AuditTransactionTests(Base):
    """finding 4：花名册先 pending 审计、再替换、最后 committed；失败可恢复。"""

    def setUp(self) -> None:
        super().setUp()
        roster.load(self.root)

    def test_pending_then_committed_with_hashes(self) -> None:
        roster.add_model(self.root, "m1", "deepseek", now=NOW)
        records = self.audit_records()
        self.assertEqual([item["phase"] for item in records], ["pending", "committed"])
        self.assertEqual(records[0]["txn_id"], records[1]["txn_id"])
        self.assertNotEqual(records[0]["before_sha256"], records[0]["after_sha256"])
        self.assertEqual(records[0]["after_sha256"], records[1]["after_sha256"])

    def test_pending_audit_failure_leaves_roster_untouched(self) -> None:
        roster.add_model(self.root, "m1", "deepseek", now=NOW)
        before = roster.roster_path(self.root).read_bytes()
        original = roster._append_jsonl

        def fail_pending(path: Path, record: Any) -> None:
            if record.get("phase") == "pending":
                raise roster.RosterError("audit disk full")
            original(path, record)

        with unittest.mock.patch.object(roster, "_append_jsonl", fail_pending):
            with self.assertRaises(roster.RosterError):
                roster.add_model(self.root, "m2", "deepseek", now=NOW)
        self.assertEqual(roster.roster_path(self.root).read_bytes(), before)
        self.assertNotIn("m2", roster.load(self.root).models)
        self.assertEqual(len(self.audit_commits()), 1)

    def test_committed_audit_failure_is_recovered(self) -> None:
        roster.add_model(self.root, "m1", "deepseek", now=NOW)
        original = roster._append_jsonl

        def fail_committed(path: Path, record: Any) -> None:
            if record.get("phase") == "committed":
                raise roster.RosterError("audit disk full")
            original(path, record)

        with unittest.mock.patch.object(roster, "_append_jsonl", fail_committed):
            with self.assertRaises(roster.RosterError):
                roster.add_model(self.root, "m2", "deepseek", now=NOW)
        self.assertIn("m2", roster.load(self.root).models)
        self.assertEqual(self.audit_records()[-1]["phase"], "pending")
        recovered = roster.recover_pending_updates(self.root)
        self.assertEqual([item["phase"] for item in recovered], ["committed"])
        self.assertTrue(recovered[0]["recovered"])
        self.assertEqual(roster.recover_pending_updates(self.root), [])

    def test_recovery_aborts_when_roster_digest_differs(self) -> None:
        roster._append_jsonl(
            roster.audit_path(self.root),
            {
                "ts": "2026-10-29T12:00:00+00:00",
                "action": "model.add",
                "phase": "pending",
                "txn_id": "e" * 32,
                "before_sha256": "a" * 64,
                "after_sha256": "b" * 64,
            },
        )
        recovered = roster.recover_pending_updates(self.root)
        self.assertEqual([item["phase"] for item in recovered], ["aborted"])


class RosterWriteDurabilityTests(Base):
    """r3 finding 3：替换已生效但目录 fsync 失败 → 记 committed + fsync_warning。"""

    def setUp(self) -> None:
        super().setUp()
        roster.load(self.root)
        roster.add_model(self.root, "m0", "deepseek", now=NOW)

    def failing_directory_fsync(self):
        real = os.fsync

        def fsync(fd: int) -> None:
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(5, "Input/output error")
            real(fd)

        return fsync

    def test_directory_fsync_failure_after_replace_is_committed_with_warning(self) -> None:
        with unittest.mock.patch.object(os, "fsync", self.failing_directory_fsync()):
            updated = roster.add_model(self.root, "m1", "deepseek", now=NOW)
        self.assertIn("m1", updated.models)
        self.assertIn("m1", roster.load(self.root).models)
        records = self.audit_records()
        self.assertEqual([item["phase"] for item in records][-2:], ["pending", "committed"])
        committed = records[-1]
        self.assertIs(committed["replaced"], True)
        self.assertIn("fsync", committed["fsync_warning"])
        self.assertIn("Input/output error", committed["fsync_warning"])
        self.assertEqual(roster.recover_pending_updates(self.root), [])
        self.assertEqual(
            [item["phase"] for item in self.audit_records()][-2:], ["pending", "committed"]
        )

    def test_replace_failure_is_aborted_with_replaced_false(self) -> None:
        before = roster.roster_path(self.root).read_bytes()
        with unittest.mock.patch.object(
            roster.os, "replace", side_effect=OSError(5, "Input/output error")
        ):
            with self.assertRaises(OSError):
                roster.add_model(self.root, "m9", "deepseek", now=NOW)
        self.assertEqual(roster.roster_path(self.root).read_bytes(), before)
        self.assertNotIn("m9", roster.load(self.root).models)
        last = self.audit_records()[-1]
        self.assertEqual(last["phase"], "aborted")
        self.assertIs(last["replaced"], False)
        self.assertEqual(roster.recover_pending_updates(self.root), [])

    def test_close_failure_after_replace_is_committed_with_warning(self) -> None:
        """r4 medium：收尾阶段（os.close）失败不能记成 aborted。"""
        real_open, real_close = os.open, os.close
        temp_fds: list[int] = []

        def tracking_open(path: str, flags: int, mode: int = 0o777, **kwargs: Any) -> int:
            fd = real_open(path, flags, mode, **kwargs)
            if ".roster.json." in str(path):
                temp_fds.append(fd)
            return fd

        def failing_close(fd: int) -> None:
            if fd in temp_fds:
                raise OSError(5, "Input/output error")
            real_close(fd)

        with unittest.mock.patch.object(os, "open", tracking_open):
            with unittest.mock.patch.object(os, "close", failing_close):
                updated = roster.add_model(self.root, "m5", "deepseek", now=NOW)
        self.assertIn("m5", updated.models)
        self.assertIn("m5", roster.load(self.root).models)
        records = self.audit_records()
        self.assertEqual([item["phase"] for item in records][-2:], ["pending", "committed"])
        self.assertIn("close failed after replace", records[-1]["fsync_warning"])
        self.assertNotIn("aborted", [item["phase"] for item in records])

    def test_recovery_repairs_an_abort_recorded_after_the_replace_landed(self) -> None:
        after = roster._current_roster_digest(self.root)
        txn = "f" * 32
        for phase in ("pending", "aborted"):
            roster._append_jsonl(
                roster.audit_path(self.root),
                {
                    "ts": "2026-10-29T12:00:00+00:00",
                    "action": "model.add",
                    "phase": phase,
                    "txn_id": txn,
                    "before_sha256": "a" * 64,
                    "after_sha256": after,
                },
            )
        recovered = roster.recover_pending_updates(self.root)
        self.assertEqual([item["phase"] for item in recovered], ["committed"])
        self.assertIn("after the replace landed", recovered[0]["recovery_detail"])
        self.assertIs(recovered[0]["replaced"], True)
        self.assertEqual(roster.recover_pending_updates(self.root), [])

    def test_recovery_does_not_repair_an_explicit_pre_replace_abort(self) -> None:
        after = roster._current_roster_digest(self.root)
        txn = "g" * 32
        for phase in ("pending", "aborted"):
            roster._append_jsonl(
                roster.audit_path(self.root),
                {
                    "ts": "2026-10-29T12:00:00+00:00",
                    "action": "model.add",
                    "phase": phase,
                    "txn_id": txn,
                    "before_sha256": "a" * 64,
                    "after_sha256": after,
                    "replaced": False,
                },
            )
        self.assertEqual(roster.recover_pending_updates(self.root), [])


class RosterAuditShortWriteTests(Base):
    """r3 finding 6：os.write 短写要写完整行，写不动就拒绝提交。"""

    def setUp(self) -> None:
        super().setUp()
        roster.load(self.root)
        roster.add_model(self.root, "m0", "deepseek", now=NOW)
        self.inode = roster.audit_path(self.root).stat().st_ino

    def guard(self, limit: int | None):
        real = os.write

        def write(fd: int, data: Any) -> int:
            if os.fstat(fd).st_ino == self.inode:
                if limit is None:
                    return 0
                return real(fd, bytes(data)[:limit])
            return real(fd, data)

        return write

    def test_short_writes_are_looped_until_the_whole_line_lands(self) -> None:
        with unittest.mock.patch.object(os, "write", self.guard(2)):
            roster.add_model(self.root, "m1", "deepseek", now=NOW)
        records = self.audit_records()  # 每行都能 json.loads 才算完整
        self.assertEqual([item["phase"] for item in records][-2:], ["pending", "committed"])
        self.assertEqual(
            [records[-1]["before_sha256"], records[-1]["after_sha256"]],
            [records[-2]["before_sha256"], records[-2]["after_sha256"]],
        )
        self.assertEqual(roster.recover_pending_updates(self.root), [])

    def test_zero_progress_write_fails_closed_without_touching_the_roster(self) -> None:
        before = roster.roster_path(self.root).read_bytes()
        with unittest.mock.patch.object(os, "write", self.guard(None)):
            with self.assertRaises(roster.RosterError) as caught:
                roster.add_model(self.root, "m7", "deepseek", now=NOW)
        self.assertIn("append failed", str(caught.exception))
        self.assertEqual(roster.roster_path(self.root).read_bytes(), before)
        self.assertNotIn("m7", roster.load(self.root).models)
        self.assertEqual(self.audit_records()[-1]["phase"], "committed")


class PrivateFileAndTraceSafetyTests(Base):
    """finding 7/8：已存在文件重验权限；软链 trace 不被统计。"""

    def setUp(self) -> None:
        super().setUp()
        roster.load(self.root)

    def test_loose_audit_mode_is_tightened_on_next_write(self) -> None:
        roster.add_model(self.root, "m1", "deepseek", now=NOW)
        audit = roster.audit_path(self.root)
        audit.chmod(0o644)
        roster.add_model(self.root, "m2", "deepseek", now=NOW)
        self.assertEqual(stat.S_IMODE(audit.stat().st_mode), 0o600)

    def test_symlinked_audit_file_is_refused(self) -> None:
        audit = roster.audit_path(self.root)
        target = Path(self.temp.name) / "elsewhere.jsonl"
        target.write_text("", encoding="utf-8")
        target.chmod(0o600)
        if audit.exists():
            audit.unlink()
        audit.symlink_to(target)
        with self.assertRaises(roster.RosterError):
            roster.add_model(self.root, "m1", "deepseek", now=NOW)

    def test_symlinked_trace_file_is_not_counted(self) -> None:
        outside = Path(self.temp.name) / "outside.jsonl"
        outside.write_text(
            json.dumps(trace_record("deepseek-flash", ts=iso(dt.timedelta(hours=1)))) + "\n",
            encoding="utf-8",
        )
        outside.chmod(0o600)
        folder = self.root / "turn-traces"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "current.jsonl").symlink_to(outside)
        result = roster.stats(self.root, days=7, now=NOW)
        self.assertEqual(result["totals"]["calls"], 0)
        self.assertEqual(result["totals"]["cost_cny"], 0.0)


class SecretPatternTests(Base):
    def setUp(self) -> None:
        super().setUp()
        roster.load(self.root)

    def test_more_vendor_secret_shapes_are_refused(self) -> None:
        for secret in (
            "AKIA" + "B" * 16,
            "eyJ" + "x" * 12 + "." + "y" * 12 + "." + "z" * 12,
            "ghp_" + "b" * 36,
            "-----BEGIN OPENSSH PRIVATE KEY-----",
        ):
            with self.subTest(secret=secret[:12]), self.assertRaises(roster.RosterError):
                roster.add_model(self.root, "m1", "deepseek", notes=secret, now=NOW)

    def test_url_embedded_credentials_are_refused(self) -> None:
        """r4 medium：endpoint 里塞 user:password@ 不能落盘（只存 key 路径的承诺）。"""
        for url in (
            "https://user:secret@relay.example.invalid/v1",
            "http://user:hunter2@relay.example.invalid",
            "https://relay.example.invalid/v1#access_token=abc",
            "https://relay.example.invalid/v1?api_key=abcdef",
        ):
            with self.subTest(url=url), self.assertRaises(roster.RosterError):
                roster.add_relay(
                    self.root, "relay2", url, site_path("/etc/jarvis/relay2.key"), now=NOW
                )
        text = roster.roster_path(self.root).read_text(encoding="utf-8")
        self.assertNotIn("hunter2", text)
        self.assertNotIn("user:secret@", text)
        self.assertNotIn("relay2", roster.load(self.root).relays)

    def test_notes_with_url_credentials_never_reach_disk(self) -> None:
        with self.assertRaises(roster.RosterError):
            roster.add_model(
                self.root, "m1", "deepseek", notes="见 https://user:pw@host/v1", now=NOW
            )
        self.assertNotIn("user:pw@", roster.roster_path(self.root).read_text(encoding="utf-8"))
        self.assertNotIn("m1", roster.load(self.root).models)

    def test_r5_vendor_shapes_are_refused(self) -> None:
        for secret in (
            "hf_" + "a" * 34,
            "npm_" + "b" * 36,
            "whsec_" + "c" * 32,
            "https://hooks.slack.com/services/T000/B000/" + "d" * 24,
            "123456789:" + "e" * 35,
        ):
            with self.subTest(secret=secret[:12]), self.assertRaises(roster.RosterError):
                roster.add_model(self.root, "m1", "deepseek", source=secret, now=NOW)

    def test_free_text_fields_are_bounded_to_a_single_line(self) -> None:
        for notes, reason in (
            ("x" * (roster.MAX_NOTES_CHARS + 1), ""),
            ("第一行\n第二行", ""),
            ("", "多行\n理由"),
        ):
            with (
                self.subTest(notes=notes[:12], reason=reason[:12]),
                self.assertRaises(roster.RosterError),
            ):
                roster.add_model(self.root, "m1", "deepseek", notes=notes, reason=reason, now=NOW)
        self.assertNotIn("m1", roster.load(self.root).models)


class RosterWriteApiTests(Base):
    """r4 high #4：没有公开的无审计写入口，初始化写也不能覆盖已有花名册。"""

    def test_module_exposes_no_public_save(self) -> None:
        self.assertNotIn("save", roster.__all__)
        self.assertFalse(hasattr(roster, "save"))

    def test_private_save_refuses_to_overwrite_an_existing_roster(self) -> None:
        roster.load(self.root)
        path = roster.roster_path(self.root)
        before = path.read_bytes()
        stub = roster.default_roster()
        stub.updated_at = "1999-01-01T00:00:00+00:00"
        with self.assertRaises(roster.RosterError) as caught:
            roster._save(self.root, stub)
        self.assertIn("audited commit", str(caught.exception))
        self.assertEqual(path.read_bytes(), before)

    def test_every_mutation_writes_pending_then_committed(self) -> None:
        roster.load(self.root)
        roster.add_model(self.root, "m1", "deepseek", now=NOW)
        self.assertEqual([item["phase"] for item in self.audit_records()], ["pending", "committed"])

    def test_r5_init_and_accepted_risk_are_documented(self) -> None:
        evaluation = roster.self_evaluate()
        self.assertIn("os.link", evaluation["current_version"])
        self.assertIn("红队已接受残余风险》#2", " ".join(evaluation["known_limitations"]))


class SwapRedteamGuardTests(Base):
    """Sir R2：可共享执行模型；策略不可读及红队偏离 pin 仍拒绝。"""

    def setUp(self) -> None:
        super().setUp()
        roster.load(self.root)
        # 一个只差大小写/provider 前缀的同一模型写法，用来验证归一化比较。
        roster.add_model(self.root, "dashscope:GPT-6.1-SOL", "dashscope", now=NOW)
        roster.add_model(self.root, "gpt-6.1-sol", "dashscope", now=NOW)
        policy_with_guardrail(self.root)

    def test_propose_allows_an_executor_on_the_redteam_model(self) -> None:
        change = roster.propose_swap(self.root, "worker", "gpt-6.1-sol", "Sir R2", now=NOW)
        self.assertEqual(change["status"], "canary")
        self.assertEqual(roster.changes(self.root)[-1]["change_id"], change["change_id"])
        self.assertIn("swap.propose", self.audit_actions())
        roster.promote(self.root, change["change_id"], now=NOW)
        self.assertEqual(roster.role_model(self.root, "worker"), "gpt-6.1-sol")
        self.assertIn("swap.promote", self.audit_actions())

    def test_propose_allows_provider_prefixed_and_case_variant_executors(self) -> None:
        model = "dashscope:GPT-6.1-SOL"
        change = roster.propose_swap(self.root, "worker", model, "同模型换个写法", now=NOW)
        self.assertEqual(change["status"], "canary")
        roster.promote(self.root, change["change_id"], now=NOW)
        self.assertEqual(roster.role_model(self.root, "worker"), model)
        self.assertEqual(roster.load(self.root).models[model].model, model)

    def test_propose_allows_a_legacy_reviewer_fallback_as_executor(self) -> None:
        # 旧策略候补不占用执行模型名额，也不能取代所有者 pin。
        change = roster.propose_swap(
            self.root, "worker", "qwen3.8-flash", "no reviewer fallback", now=NOW
        )
        self.assertEqual(change["status"], "canary")
        self.assertEqual(
            policy.redteam_model_ids(policy.load(self.root).data), (redteam_pin.MODEL,)
        )

    def test_propose_refuses_replacing_the_owner_pinned_redteam(self) -> None:
        with self.assertRaises(roster.RosterError) as caught:
            roster.propose_swap(
                self.root, "redteam", "deepseek-v4-pro", "红队借用执行模型", now=NOW
            )
        self.assertIn("owner-pinned", str(caught.exception))

    def test_missing_policy_means_documented_defaults_not_a_failure(self) -> None:
        # 还没写过策略 = 用默认值（默认把独立性开着），不是「读失败」。
        policy.policy_path(self.root).unlink()
        self.assertFalse(policy.policy_path(self.root).exists())
        change = roster.propose_swap(self.root, "worker", "deepseek-flash", "还没写过策略", now=NOW)
        self.assertEqual(change["status"], "canary")

    def test_promote_allows_a_canary_retargeted_to_the_shared_model(self) -> None:
        change = roster.propose_swap(
            self.root, "worker", "qwen-flash", "canary", traffic_pct=10, now=NOW
        )
        # 重新读到 canary 的真实型号为 pin 时，R2 仍允许执行岗位转正。
        data = json.loads(roster.roster_path(self.root).read_text(encoding="utf-8"))
        data["models"]["qwen-flash"]["model"] = "gpt-6.1-sol"
        write_private(roster.roster_path(self.root), data)
        promoted = roster.promote(self.root, change["change_id"], now=NOW)
        self.assertEqual(promoted["status"], "promoted")
        self.assertEqual(roster.role_model(self.root, "worker"), "qwen-flash")
        self.assertEqual(roster.load(self.root).models["qwen-flash"].model, "gpt-6.1-sol")
        self.assertIn("swap.promote", self.audit_actions())

    def test_unreadable_policy_fails_closed(self) -> None:
        cases = {
            "bad-json": lambda path: write_text_private(path, '{"schema_version": 1,'),
            "invalid-root": lambda path: write_private(path, [1, 2, 3]),
            "loose-mode": lambda path: (
                write_private(path, policy.default_policy(memory_bytes=8 * 1024**3)),
                path.chmod(0o644),
            ),
        }
        for label, write in cases.items():
            with self.subTest(label=label):
                path = policy.policy_path(self.root)
                if path.exists():
                    path.unlink()
                write(path)
                with self.assertRaises(roster.RosterError) as caught:
                    roster.propose_swap(
                        self.root, "worker", "deepseek-flash", "策略读不出来", now=NOW
                    )
                self.assertIn("fail closed", str(caught.exception))
        self.assertEqual(roster.changes(self.root), [])

    def test_explicitly_relaxed_guardrail_allows_the_shared_model(self) -> None:
        # Sir 10-29：底线 CEO 可改、改动过红队；放松后换模型不再拦，可见性归 policy。
        # 放松必须走「带回执的 update」（ri5 high：手写 false 会被读侧门禁回退），
        # 所以整条用例在验签替身作用域里跑，等价于生产里回执密钥一直在。
        patcher = unittest.mock.patch.object(policy, "_verifier_state", always_valid_receipt)
        patcher.start()
        self.addCleanup(patcher.stop)
        relax_the_independence_guardrail(self.root)
        change = roster.propose_swap(self.root, "worker", "glm-5.3", "底线已放松", now=NOW)
        roster.promote(self.root, change["change_id"], now=NOW)
        self.assertEqual(roster.role_model(self.root, "worker"), "glm-5.3")
        self.assertIs(policy.load(self.root)["guardrails"]["redteam_differs_from_executor"], False)


class InitializationRaceTests(Base):
    """r5 medium：首次初始化必须「持同一把锁 + 仅当不存在才创建」。

    负控：把 ``Path.exists`` 对花名册路径伪装成 False，精确复现「检查完文件就出现」
    的 TOCTOU 窗口。旧实现（``load()`` 无条件 ``_save()`` + ``os.replace``）会把并发
    写好的花名册覆盖成默认值；新实现锁内先重读，读不到才用 O_EXCL 临时文件 +
    ``os.link`` 发布，目标已存在就返回 False 并重读。
    """

    def setUp(self) -> None:
        super().setUp()
        self.path = roster.roster_path(self.root)
        competitor = roster.default_roster()
        competitor.relays["race"] = roster.Relay(
            name="race",
            base_url="https://race.example.invalid/v1",
            key_file=site_path("/etc/jarvis/race.key"),
        )
        write_private(self.path, competitor.to_dict())
        self.before = self.path.read_bytes()
        self.assertIn("race", roster.load(self.root).relays)

    def hide_exists(self):
        real_exists = Path.exists

        def fake_exists(candidate: Path) -> bool:
            if candidate == self.path:
                return False
            return real_exists(candidate)

        return fake_exists

    def test_load_rechecks_inside_the_lock_instead_of_overwriting(self) -> None:
        with unittest.mock.patch.object(Path, "exists", self.hide_exists()):
            loaded = roster.load(self.root)
        self.assertIn("race", loaded.relays)  # 并发赢家写的花名册被原样读回，没被默认值覆盖
        self.assertEqual(set(loaded.relays) - {"race"}, set(roster.default_roster().relays))
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertEqual(list(self.path.parent.glob(".roster.json.*")), [])

    def test_exclusive_create_rereads_when_the_target_appears_mid_check(self) -> None:
        real_read = roster._read_json
        calls = {"read": 0}

        def read_once_missing(path: Path):
            if calls["read"] == 0:
                calls["read"] = 1
                raise FileNotFoundError(path)
            return real_read(path)

        with (
            unittest.mock.patch.object(Path, "exists", self.hide_exists()),
            unittest.mock.patch.object(roster, "_read_json", read_once_missing),
        ):
            loaded = roster.load(self.root)
        # 第一次读确认「不存在」→ O_EXCL/link 撞上已存在的目标 → 重读真实内容。
        self.assertEqual(calls["read"], 1)
        self.assertIn("race", loaded.relays)
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertEqual(list(self.path.parent.glob(".roster.json.*")), [])

    def test_simultaneous_first_loads_serialize_and_leave_one_file(self) -> None:
        fresh = Path(self.temp.name) / "fresh"
        barrier = threading.Barrier(6)
        errors: list[str] = []
        results: list[list[str]] = []

        def worker() -> None:
            barrier.wait()
            try:
                results.append(sorted(roster.load(fresh).relays))
            except BaseException as exc:  # pragma: no cover - 失败时给出可读证据
                errors.append(f"{type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertFalse([thread for thread in threads if thread.is_alive()], "load deadlocked")
        self.assertEqual(errors, [])
        self.assertEqual(results, [sorted(roster.default_roster().relays)] * 6)
        self.assertEqual(stat.S_IMODE(roster.roster_path(fresh).stat().st_mode), 0o600)


class R6CrossSourceIndependenceTests(Base):
    """Sir R2：别名、重定向、回滚可共享；红队 pin 与悬空引用门禁保留。"""

    def setUp(self) -> None:
        super().setUp()
        roster.load(self.root)
        # 条目 ID 故意与任何策略模型名都不同，但 model 字段就是红队模型（#2 的入口）。
        roster.add_model(self.root, "glm-alias", "dashscope", model=redteam_pin.MODEL)
        # 与策略声明的红队无关的型号：用来构造「花名册红队 != 策略红队」（#1 的入口）。
        roster.add_model(self.root, "qwen-vl-alias", "dashscope", model="qwen3-vl-plus")
        policy_with_guardrail(self.root)

    def promote_redteam_to(self, model_id: str) -> dict[str, Any]:
        change = roster.propose_swap(self.root, "redteam", model_id, "红队换到别名条目", now=NOW)
        roster.promote(self.root, change["change_id"], now=NOW)
        return change

    def test_r6_reviewer_pin_rejection_does_not_block_a_shared_executor(self) -> None:
        with self.assertRaises(roster.RosterError):
            self.promote_redteam_to("qwen-vl-alias")
        self.assertIsNone(roster.role_model(self.root, "redteam"))
        self.promote_redteam_to("glm-alias")
        change = roster.propose_swap(self.root, "worker", "glm-alias", "underlying pin", now=NOW)
        roster.promote(self.root, change["change_id"], now=NOW)
        self.assertEqual(roster.role_model(self.root, "worker"), "glm-alias")
        self.assertEqual(roster.role_model(self.root, "redteam"), "glm-alias")
        self.assertEqual(
            policy.roster_active_models(self.root),
            {"worker": redteam_pin.MODEL, "redteam": redteam_pin.MODEL},
        )

    def test_r6_entry_alias_with_the_redteam_model_is_allowed(self) -> None:
        self.assertNotEqual(policy._model_key("glm-alias"), policy._model_key(redteam_pin.MODEL))
        change = roster.propose_swap(
            self.root, "worker", "glm-alias", "别名条目其实是红队模型", now=NOW
        )
        self.assertEqual(change["status"], "canary")
        roster.promote(self.root, change["change_id"], now=NOW)
        self.assertEqual(policy.roster_active_models(self.root)["worker"], redteam_pin.MODEL)
        self.assertIn("swap.promote", self.audit_actions())

    def test_r6_redteam_replacement_remains_owner_pinned(self) -> None:
        change = roster.propose_swap(self.root, "worker", "qwen-vl-alias", "execute", now=NOW)
        roster.promote(self.root, change["change_id"], now=NOW)
        with self.assertRaises(roster.RosterError) as caught:
            self.promote_redteam_to("qwen-vl-alias")
        self.assertIn("owner-pinned", str(caught.exception))
        self.assertIsNone(roster.role_model(self.root, "redteam"))

    def test_r6_unresolvable_active_entry_is_treated_as_a_conflict(self) -> None:
        loaded = policy.load(self.root)
        target = roster.load(self.root)
        target.active_roles["worker"] = "ghost-entry"
        with self.assertRaises(roster.RosterError) as caught:
            roster._refuse_independence(target, loaded)
        self.assertIn("unknown model entry", str(caught.exception))

    def test_r6_retargeting_a_referenced_executor_to_the_pin_is_allowed(self) -> None:
        change = roster.propose_swap(self.root, "worker", "deepseek-flash", "先给 worker", now=NOW)
        roster.promote(self.root, change["change_id"], now=NOW)
        before = len(self.audit_commits())
        roster.add_model(self.root, "deepseek-flash", "deepseek", model=redteam_pin.MODEL, now=NOW)
        self.assertEqual(roster.load(self.root).models["deepseek-flash"].model, redteam_pin.MODEL)
        self.assertEqual(policy.roster_active_models(self.root)["worker"], redteam_pin.MODEL)
        self.assertEqual(len(self.audit_commits()), before + 1)
        # 只改备注时继续保留共享型号。
        roster.add_model(
            self.root,
            "deepseek-flash",
            "deepseek",
            model=redteam_pin.MODEL,
            notes="只改备注",
            now=NOW,
        )
        self.assertEqual(roster.load(self.root).models["deepseek-flash"].notes, "只改备注")

    def test_r6_rollback_restores_a_previous_executor_that_now_shares_the_pin(self) -> None:
        # worker: (无) -> qwen3-vl-plus -> deepseek-flash，回滚第二笔会恢复 qwen3-vl-plus。
        first = roster.propose_swap(self.root, "worker", "qwen-vl-alias", "first", now=NOW)
        roster.promote(self.root, first["change_id"], now=NOW)
        second = roster.propose_swap(self.root, "worker", "deepseek-flash", "second", now=NOW)
        roster.promote(self.root, second["change_id"], now=NOW)
        data = json.loads(roster.roster_path(self.root).read_text(encoding="utf-8"))
        data["models"]["qwen-vl-alias"]["model"] = redteam_pin.MODEL
        write_private(roster.roster_path(self.root), data)
        commits_before = len(self.audit_commits())
        rolled_back = roster.rollback(self.root, second["change_id"], reason="rollback", now=NOW)
        self.assertEqual(rolled_back["status"], "rolled_back")
        self.assertEqual(roster.role_model(self.root, "worker"), "qwen-vl-alias")
        self.assertEqual(policy.roster_active_models(self.root)["worker"], redteam_pin.MODEL)
        self.assertEqual(len(self.audit_commits()), commits_before + 1)
        self.assertEqual(self.audit_actions()[-1], "swap.rollback")

    def test_r6_rollback_to_the_policy_default_is_allowed_when_independent(self) -> None:
        change = roster.propose_swap(self.root, "worker", "deepseek-flash", "试", now=NOW)
        roster.promote(self.root, change["change_id"], now=NOW)
        # Immutable pin remains independent of the worker policy default.
        roster.rollback(self.root, change["change_id"], reason="回滚", now=NOW)
        # 删掉覆盖项后落回策略声明值（deepseek-v4.1-flash），与花名册红队独立。
        self.assertIsNone(roster.role_model(self.root, "worker"))


class R6MediumHardeningTests(Base):
    """红队第 6 轮 medium：统计窗口上界、审计残行边界。"""

    def test_stats_excludes_records_after_the_window_upper_bound(self) -> None:
        write_traces(
            self.root,
            current=[
                # 窗口内：调用 1 次，花费 1e6 输入 + 1e6 输出 = 2 + 8 = 10 元
                trace_record(
                    "deepseek-flash",
                    ts=iso(dt.timedelta(hours=1)),
                    usage={"prompt_tokens": 1000000, "completion_tokens": 1000000},
                ),
                # 窗口外（在 now 之后）：调用与花费都不许混进「近 7 天」
                trace_record(
                    "deepseek-flash",
                    ts=iso(dt.timedelta(hours=-2)),
                    usage={"prompt_tokens": 1000000, "completion_tokens": 1000000},
                ),
            ],
        )
        result = roster.stats(self.root, days=7, now=NOW)
        flash = result["models"]["deepseek-flash"]
        self.assertEqual(flash["calls"], 1)
        self.assertEqual(flash["cost_cny"], 10.0)
        self.assertEqual(result["totals"]["calls"], 1)
        self.assertEqual(result["totals"]["cost_cny"], 10.0)

    def test_audit_append_starts_on_a_record_boundary(self) -> None:
        roster.load(self.root)
        path = roster.audit_path(self.root)
        # 模拟上次追加被中断留下的半行（进程被杀/磁盘满）。
        with path.open("a", encoding="utf-8") as handle:
            handle.write('{"action": "model.add", "phase": "pend')
        path.chmod(0o600)
        roster.add_model(self.root, "glm-alias", "dashscope", model="gpt-6.1-sol", now=NOW)
        text = path.read_text(encoding="utf-8")
        # 残行独占一行，新记录从记录边界开始（负控：修复前会拼成一行、两条都不可解析）。
        self.assertIn('"phase": "pend\n', text)
        self.assertNotIn('"pend{"', text)
        lines = [line for line in text.splitlines() if line.strip()]
        self.assertTrue(lines[0].startswith('{"action": "model.add", "phase": "pend'))
        tail = json.loads(lines[-1])
        self.assertEqual(tail["action"], "model.add")
        self.assertEqual(tail["phase"], "committed")


if __name__ == "__main__":
    unittest.main()
