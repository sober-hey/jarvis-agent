"""company_policy：默认值 / 坏文件坏字段回退 / guardrail 回执门禁 / 审计 / 岗位回退。"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import stat
import sys
import tempfile
import types
import unittest
import unittest.mock
from pathlib import Path
from typing import Any

import company_policy as policy
import model_roster as roster
from evidence_support import private_scratch_base

NOW = dt.datetime(2026, 10, 29, 12, 0, tzinfo=dt.UTC)
GIB = 1024**3


def assigned_independence_policy() -> dict[str, Any]:
    """独立性场景明确登记模型，不依赖未分配岗位的空默认值。"""
    data = policy.default_policy(memory_bytes=8 * GIB)
    for role, model in (("worker", "deepseek-v4.1-flash"), ("thinker", "deepseek-v4-pro")):
        data["roles"][role]["model_id"] = model
    data["roles"]["redteam"].update(
        model_id="gpt-6.1-sol", fallback_model_id="qwen3.8-flash"
    )
    data["redteam"]["model_id"] = "gpt-6.1-sol"
    return data


def write_private(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    path.chmod(0o600)


def write_text_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)


def good_receipt(**extra: Any) -> dict[str, Any]:
    """形状合格的回执（真假由注入的校验器判；摘要由 bound_receipt 填）。"""
    receipt: dict[str, Any] = {
        "review_id": "rt-2026-10-29-1",
        "verdict": "pass",
        "accepted": True,
        "requires_human": False,
        "nonce": "0123456789abcdef0123456789abcdef",
        "ts_epoch": 1_793_275_200,
        "receipt_hmac": "deadbeef",
    }
    receipt.update(extra)
    return receipt


def bound_receipt(
    root: Path,
    patch: dict[str, Any],
    *,
    now: dt.datetime = NOW,
    loosened: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    """带 old/new 摘要的回执：红队评审的就是这个 patch。

    ``loosened=True`` 表示红队明确评审并批准了「放松底线」；放松任一 baseline
    guardrail 时 ``company_policy`` 要求它出现，否则拒绝。
    """
    digests = policy.change_digests(root, patch, now=now)
    receipt = good_receipt(
        old_sha256=digests["old_sha256"], new_sha256=digests["new_sha256"], **extra
    )
    if loosened:
        receipt["loosened"] = True
    return receipt


def recording_verifier(calls: list[dict[str, Any]], **result: Any):
    def verify(receipt: Any, *, consume: bool = True) -> dict[str, Any]:
        calls.append({"receipt": dict(receipt), "consume": consume})
        return {
            "valid": True,
            "signature_valid": True,  # ri6 medium：读路径只认这个，不从 replayed 反推
            "reason": "ok",
            "replayed": False,
            "review_id": str(receipt.get("review_id") or ""),
            **result,
        }

    return verify


def rejecting_verifier(reason: str = "bad_signature", **result: Any):
    def verify(receipt: Any, *, consume: bool = True) -> dict[str, Any]:
        return {
            "valid": False,
            "signature_valid": False,
            "reason": reason,
            "replayed": False,
            "review_id": "",
            **result,
        }

    return verify


def unavailable_verifier(exc: Exception | None = None):
    """校验器给不出结论：抛异常（缺密钥、导入失败等）。"""

    def verify(receipt: Any, *, consume: bool = True) -> dict[str, Any]:
        raise exc or RuntimeError("receipt key unavailable")

    return verify


def update(
    root: Path | str,
    patch: dict[str, Any],
    actor: str,
    reason: str,
    redteam_receipt: Any = None,
    *,
    now: Any = None,
) -> "policy.Policy":
    """测试包装：公开的 ``policy.update`` 没有 ``verifier=``（红队 r4 high）。

    这里也**不接受** ``verifier=``（红队 ri7 medium）：替身只能在调用期间挂到模块
    私有的 ``_verifier_state`` 上（``with gate(...)`` / ``patch.object``），出作用域
    自动还原。多一个看起来像生产 API 的注入参数，会让「生产 API 不暴露注入参数」
    这条说法和测试对不上。
    """
    return policy.update(root, patch, actor, reason, redteam_receipt, now=now)


def gate(verifier: Any = None):
    """装上模块私有的验签器替身，出作用域自动还原。

    放松底线之后**读路径也要复验回执**（ri5 high）：update 里注入的替身只在本次
    调用内有效，后续 ``policy.load`` 会走生产校验器、把没密钥的回执判成验不过并
    回退底线。多步流程（先放松、再读、再另起一次更新）必须在同一个替身作用域里跑，
    等价于「生产环境里密钥一直在」。
    """
    return unittest.mock.patch.object(
        policy, "_verifier_state", verifier or recording_verifier([])
    )


class Base(unittest.TestCase):
    def setUp(self) -> None:
        # CEO-assignment contracts apply in company-on mode. Frozen off-mode
        # equivalence is covered by test_company_r4_off_compat.py.
        assignment_contracts = {
            "test_default_roles_match_the_company_structure",
            "test_missing_file_uses_defaults_without_writing",
            "test_bad_fields_fall_back_individually_and_keep_good_ones",
            "test_invalid_json_falls_back_without_crashing",
            "test_update_creates_file_merges_and_audits",
            "test_roster_availability_drives_the_ceo_choice",
            "test_unassigned_roles_stay_empty_without_implicit_model_selection",
        }
        if self._testMethodName in assignment_contracts:
            mode = unittest.mock.patch.dict(os.environ, {"JARVIS_COMPANY_MODE": "on"})
            mode.start()
            self.addCleanup(mode.stop)
        self.scratch = private_scratch_base()
        self.temp = tempfile.TemporaryDirectory(dir=self.scratch)
        self.root = Path(self.temp.name) / "data"

    def tearDown(self) -> None:
        self.temp.cleanup()
        self.scratch.rmdir()

    def raw_audit_lines(self) -> list[dict[str, Any]]:
        path = policy.audit_path(self.root)
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def audit_lines(self) -> list[dict[str, Any]]:
        """已提交的审计记录（每次成功 update 一条）。"""
        return [line for line in self.raw_audit_lines() if line.get("phase") == "committed"]

    def allow_receipts(self) -> None:
        """本次测试全程装上验签替身（等价于生产环境里回执密钥一直在）。

        放松底线后读路径也要复验回执（ri5 high）；只在单次 update 里注入替身的话，
        后续 load / 下一次 update 会用生产校验器把回执判成验不过并回退底线。
        """
        patcher = gate()
        patcher.start()
        self.addCleanup(patcher.stop)

    def update_record(self) -> dict[str, Any]:
        """最近一次 update 的 pending 记录（带 actor/reason/patch/回执）。"""
        pending = [line for line in self.raw_audit_lines() if line.get("phase") == "pending"]
        self.assertTrue(pending, "no pending audit record")
        return pending[-1]


class DefaultPolicyTests(Base):
    def test_default_roles_match_the_company_structure(self) -> None:
        defaults = policy.default_policy(memory_bytes=8 * GIB)
        self.assertEqual(set(defaults["roles"]), set(policy.ROLES))
        ceo = defaults["roles"]["ceo"]
        # 2026-11-22 Sir 令：CEO 身份钉死 claude-fable-5-2、备用 gpt-6.2-astra，不可更换。
        self.assertEqual(ceo["model_id"], "claude-fable-5-2")
        self.assertEqual(ceo["reasoning_effort"], "high")
        self.assertEqual(ceo["fallback_model_id"], "gpt-6.2-astra")
        for role, entry in defaults["roles"].items():
            if role in {"ceo", "redteam"}:
                continue   # 这两个岗位由所有者钉死，不在"默认空岗位"的口径里
            self.assertEqual(entry["model_id"], "deepseek-flash" if role in ("secretary", "redteam") else "", role)
            self.assertIsNone(entry["fallback_model_id"], role)
            if role == "secretary":
                self.assertEqual(entry["reasoning_effort"], "low")
            if role == "moa_aggregator":
                # 综合模型默认跟随 ceo：留空是合法状态，不是缺字段。
                self.assertEqual(entry["model_id"], "")
                continue
            self.assertIn(entry["reasoning_effort"], policy.EFFORTS, role)
        self.assertEqual(defaults["redteam"]["model_id"], "deepseek-flash")
        self.assertEqual(defaults["redteam"]["max_rounds"], 5)
        self.assertIn(defaults["redteam"]["effort"], policy.EFFORTS)
        self.assertLessEqual(
            defaults["think"]["min_interval_s"], defaults["think"]["max_interval_s"]
        )
        self.assertGreaterEqual(defaults["think"]["min_interval_s"], policy.MIN_INTERVAL_S)
        self.assertTrue(defaults["think"]["agenda"])
        self.assertEqual(defaults["workers"]["max_parallel"], 4)
        for key in policy.BASELINE_GUARDRAILS:
            self.assertIs(defaults["guardrails"][key], True, key)
        # 预设是可选的快捷方式：默认策略里不写死任何厂商/模型。
        self.assertEqual(defaults["moa"], {})

    def test_explicit_company_mode_true_preserves_unassigned_roles_when_env_is_off(self) -> None:
        raw = policy._policy_for_mode(8 * GIB, True)
        defaults = policy.default_policy(memory_bytes=8 * GIB, company_mode=True)
        write_private(policy.policy_path(self.root), raw)

        with unittest.mock.patch.dict(os.environ, {"JARVIS_COMPANY_MODE": "off"}):
            normalized, issues = policy._normalize(
                raw, defaults, strict=True, company_mode=True
            )
            loaded = policy.load(self.root, company_mode=True)

        self.assertEqual(issues, [])
        self.assertEqual(loaded.fallbacks, ())
        self.assertEqual(loaded["roles"], normalized["roles"])
        for role in ("worker", "thinker", "research"):
            self.assertEqual(loaded["roles"][role]["model_id"], "", role)
            self.assertIsNone(loaded["roles"][role]["fallback_model_id"], role)
        # CEO 例外：身份与备用都来自所有者钉，不会因为"没指派"而留空。
        self.assertEqual(loaded["roles"]["ceo"]["model_id"], "claude-fable-5-2")
        self.assertEqual(loaded["roles"]["ceo"]["fallback_model_id"], "gpt-6.2-astra")

    def test_explicit_company_mode_false_keeps_off_defaults_when_env_is_on(self) -> None:
        raw = policy._policy_for_mode(8 * GIB, True)
        write_private(policy.policy_path(self.root), raw)

        with unittest.mock.patch.dict(os.environ, {"JARVIS_COMPANY_MODE": "on"}):
            loaded = policy.load(self.root, company_mode=False)

        self.assertNotIn("roles.ceo", loaded.fallbacks)   # CEO 身份来自钉，不来自回退
        self.assertEqual(loaded["roles"]["ceo"]["model_id"], "claude-fable-5-2")
        self.assertEqual(loaded["roles"]["worker"]["model_id"], "deepseek-v4.1-flash")
        self.assertEqual(loaded["roles"]["thinker"]["model_id"], "deepseek-v4-pro")
        self.assertEqual(loaded["roles"]["research"]["model_id"], "qwen3.8-max")

    def test_explicit_company_mode_rejects_non_boolean_values(self) -> None:
        for invalid in ("on", 1, 0):
            with self.subTest(invalid=invalid):
                with self.assertRaises(policy.PolicyError):
                    policy.default_policy(company_mode=invalid)
                with self.assertRaises(policy.PolicyError):
                    policy._normalize({}, {}, strict=True, company_mode=invalid)

    def test_company_mode_inheritance_rejects_missing_null_and_malformed_roles(self) -> None:
        defaults = policy.default_policy(memory_bytes=8 * GIB, company_mode=True)
        cases = (
            {"model_id": None, "reasoning_effort": "medium", "fallback_model_id": None},
            {"reasoning_effort": "medium", "fallback_model_id": None},
            {"model_id": "", "reasoning_effort": None, "fallback_model_id": None},
            {"model_id": "", "reasoning_effort": "unknown", "fallback_model_id": None},
            {"model_id": "", "reasoning_effort": "medium", "fallback_model_id": "x"},
            None,
        )
        for entry in cases:
            raw = policy._policy_for_mode(8 * GIB, True)
            raw["roles"]["ceo"] = entry
            with self.subTest(entry=entry):
                with self.assertRaises(policy.PolicyError):
                    policy._normalize(raw, defaults, strict=True, company_mode=True)

        raw = policy._policy_for_mode(8 * GIB, True)
        raw["roles"].pop("worker")
        with self.assertRaisesRegex(policy.PolicyError, "roles.worker"):
            policy._normalize(raw, defaults, strict=True, company_mode=True)


class ExplicitCompanyUpdateTests(Base):
    def test_explicit_mode_controls_change_digest_when_ambient_mode_disagrees(self) -> None:
        raw = policy._policy_for_mode(8 * GIB, True)
        write_private(policy.policy_path(self.root), raw)

        with unittest.mock.patch.dict(os.environ, {"JARVIS_COMPANY_MODE": "off"}):
            digest = policy.change_digests(
                self.root, {"workers": {"max_parallel": 1}},
                now=NOW, company_mode=True,
            )

        self.assertEqual(digest["before"]["roles"]["ceo"]["model_id"], "claude-fable-5-2")
        self.assertEqual(digest["after"]["roles"]["worker"]["model_id"], "")

    def test_explicit_mode_controls_update_when_ambient_mode_disagrees(self) -> None:
        raw = policy._policy_for_mode(8 * GIB, True)
        write_private(policy.policy_path(self.root), raw)
        before = policy.policy_path(self.root).read_bytes()

        with unittest.mock.patch.dict(os.environ, {"JARVIS_COMPANY_MODE": "off"}):
            updated = policy.update(
                self.root, {"workers": {"max_parallel": 1}}, "ceo", "显式公司模式",
                now=NOW, company_mode=True,
            )
        self.assertEqual(updated["roles"]["ceo"]["model_id"], "claude-fable-5-2")
        self.assertEqual(updated["roles"]["worker"]["model_id"], "")
        self.assertNotEqual(policy.policy_path(self.root).read_bytes(), before)

    def test_explicit_off_update_does_not_inherit_unassigned_roles(self) -> None:
        raw = policy._policy_for_mode(8 * GIB, True)
        write_private(policy.policy_path(self.root), raw)

        with unittest.mock.patch.dict(os.environ, {"JARVIS_COMPANY_MODE": "on"}):
            updated = policy.update(
                self.root, {"workers": {"max_parallel": 1}}, "ceo", "显式旧模式",
                now=NOW, company_mode=False,
            )
        self.assertEqual(updated["roles"]["ceo"]["model_id"], "claude-fable-5-2")
        self.assertEqual(updated["roles"]["worker"]["model_id"], "deepseek-v4.1-flash")

    def test_max_parallel_scales_with_memory_and_has_conservative_fallback(self) -> None:
        cases = {
            None: 2,
            0: 2,
            GIB: 1,
            4 * GIB: 2,
            8 * GIB: 4,
            16 * GIB: 8,
            128 * GIB: 8,
        }
        for memory, expected in cases.items():
            with self.subTest(memory=memory):
                self.assertEqual(policy.default_max_parallel(memory), expected)

    def test_missing_file_uses_defaults_without_writing(self) -> None:
        loaded = policy.load(self.root)
        self.assertEqual(loaded.fallbacks, ("missing",))
        self.assertEqual(loaded["roles"]["ceo"]["model_id"], "claude-fable-5-2")
        self.assertFalse(policy.policy_path(self.root).exists())
        self.assertEqual(
            loaded["workers"]["max_parallel"],
            policy.default_max_parallel(policy.server_memory_bytes()),
        )


class IntelPolicyTests(Base):
    def test_default_intel_block_covers_every_function_and_usage_dominates(self) -> None:
        defaults = policy.default_policy(memory_bytes=8 * GIB)
        block = defaults["intel"]
        self.assertEqual(set(block["weights"]), set(policy.INTEL_FUNCTIONS))
        self.assertEqual(block["min_sources"], 2)
        self.assertEqual(block["freshness_days"], 60)
        self.assertEqual(block["default_cadence_hours"], 168)
        self.assertEqual(
            (block["cadence_min_hours"], block["cadence_max_hours"]), (6, 720)
        )
        for function, weights in block["weights"].items():
            self.assertAlmostEqual(sum(weights.values()), 1.0, places=6, msg=function)
            self.assertEqual(
                max(weights, key=weights.get), "usage", f"{function} usage must dominate"
            )
        self.assertEqual(set(block["bindings"]), set())

    def test_update_preserves_and_deep_merges_intel(self) -> None:
        update(self.root, {"intel": {"freshness_days": 30}}, "ceo", "收紧新鲜度", now=NOW)
        loaded = policy.load(self.root)
        self.assertEqual(loaded["intel"]["freshness_days"], 30)
        self.assertEqual(loaded["intel"]["min_sources"], 2)
        self.assertEqual(
            loaded["intel"]["weights"]["secretary"], policy.DEFAULT_INTEL_WEIGHTS["secretary"]
        )
        update(
            self.root,
            {"intel": {"weights": {"worker": {"price": 0.4}}}},
            "ceo",
            "worker 更看重成本",
            now=NOW,
        )
        loaded = policy.load(self.root)
        self.assertEqual(loaded["intel"]["weights"]["worker"]["price"], 0.4)
        self.assertEqual(loaded["intel"]["weights"]["worker"]["capability"], 0.14)
        self.assertEqual(loaded["intel"]["freshness_days"], 30)
        self.assertEqual(loaded["intel"]["weights"]["ceo"], policy.DEFAULT_INTEL_WEIGHTS["ceo"])

    def test_invalid_intel_is_rejected_on_write_and_falls_back_on_read(self) -> None:
        for patch, path in (
            ({"intel": {"freshness_days": 0}}, "intel.freshness_days"),
            ({"intel": {"min_sources": 1.5}}, "intel.min_sources"),
            ({"intel": {"weights": {"worker": {"vibes": 0.2}}}}, "intel.weights.worker.vibes"),
            ({"intel": {"bindings": {"worker": "qwen3.8-max"}}}, "intel.bindings.worker"),
        ):
            with self.subTest(path=path):
                with self.assertRaises(policy.PolicyError):
                    update(self.root, patch, "ceo", "坏值", now=NOW)
        self.assertFalse(policy.policy_path(self.root).exists())

        data = policy.default_policy(memory_bytes=8 * GIB)
        data["intel"]["freshness_days"] = 999
        data["intel"]["weights"]["worker"] = {"price": 2.0}
        write_private(policy.policy_path(self.root), data)
        loaded = policy.load(self.root)
        self.assertEqual(loaded["intel"]["freshness_days"], 60)
        self.assertEqual(
            loaded["intel"]["weights"]["worker"], policy.DEFAULT_INTEL_WEIGHTS["worker"]
        )

    def test_bindings_accept_media_functions_only(self) -> None:
        update(
            self.root,
            {"intel": {"bindings": {"vision": "qwen3-vl-plus"}}},
            "ceo",
            "视觉绑定",
            now=NOW,
        )
        loaded = policy.load(self.root)
        self.assertEqual(loaded["intel"]["bindings"], {"vision": "qwen3-vl-plus"})
        with self.assertRaises(policy.PolicyError):
            update(
                self.root,
                {"intel": {"bindings": {"redteam": "gpt-6.1-sol"}}},
                "ceo",
                "岗位不能在这里绑定",
                now=NOW,
            )


class LoadFallbackTests(Base):
    def test_bad_fields_fall_back_individually_and_keep_good_ones(self) -> None:
        write_private(
            policy.policy_path(self.root),
            {
                "schema_version": 1,
                "version": 3,
                "roles": {
                    "worker": {"model_id": "deepseek-flash", "reasoning_effort": "low"},
                    "ceo": {"model_id": "", "reasoning_effort": "turbo"},
                },
                "moa": "bad",
                "redteam": {"model_id": "x", "effort": "turbo", "max_rounds": 0},
                "think": {"min_interval_s": 100, "max_interval_s": 50, "agenda": []},
                "workers": {"max_parallel": 0},
                "guardrails": {
                    "non_chat_requires_redteam": "yes",
                    "redteam_differs_from_executor": True,
                    "kernel_risk_requires_backup": True,
                },
            },
        )
        loaded = policy.load(self.root)
        self.assertEqual(loaded.version, 3)
        self.assertEqual(loaded["roles"]["worker"]["model_id"], "deepseek-flash")
        self.assertEqual(loaded["roles"]["worker"]["reasoning_effort"], "low")
        self.assertEqual(loaded["roles"]["ceo"]["model_id"], "claude-fable-5-2")
        for field in ("roles.ceo", "moa", "redteam", "think", "workers", "guardrails"):
            self.assertIn(field, loaded.fallbacks)
        for key in policy.BASELINE_GUARDRAILS:
            self.assertIs(loaded["guardrails"][key], True, key)
        self.assertEqual(loaded["redteam"]["max_rounds"], 5)

    def test_invalid_json_falls_back_without_crashing(self) -> None:
        write_text_private(policy.policy_path(self.root), '{"roles": ')
        loaded = policy.load(self.root)
        self.assertEqual(loaded.fallbacks, ("unreadable",))
        self.assertEqual(loaded["roles"]["ceo"]["model_id"], "claude-fable-5-2")
        self.assertEqual(
            policy.policy_path(self.root).read_text(encoding="utf-8"), '{"roles": '
        )

    def test_non_object_root_and_unsupported_schema_fall_back(self) -> None:
        write_private(policy.policy_path(self.root), ["not", "an", "object"])
        self.assertEqual(policy.load(self.root).fallbacks, ("invalid_root",))
        write_private(policy.policy_path(self.root), {"schema_version": 99, "roles": {}})
        self.assertEqual(policy.load(self.root).fallbacks, ("schema_version",))

    def test_group_readable_file_is_not_trusted(self) -> None:
        path = policy.policy_path(self.root)
        write_private(path, policy.default_policy())
        path.chmod(0o644)
        loaded = policy.load(self.root)
        self.assertEqual(loaded.fallbacks, ("unreadable",))


class UpdateTests(Base):
    def test_update_creates_file_merges_and_audits(self) -> None:
        # CEO 不可指派（所有者钉），这里用可写的思考岗位验证"建文件 + 合并 + 审计"。
        updated = update(
            self.root,
            {"roles": {"thinker": {"model_id": "deepseek-v4-pro"}}},
            "ceo",
            "思考岗位换到 pro",
            now=NOW,
        )
        self.assertEqual(updated["roles"]["thinker"]["model_id"], "deepseek-v4-pro")
        self.assertEqual(updated["roles"]["ceo"]["model_id"], "claude-fable-5-2")
        self.assertEqual(updated["roles"]["secretary"]["model_id"], "deepseek-flash")
        self.assertEqual(updated.version, 2)
        self.assertEqual(updated["updated_at"], "2026-10-29T12:00:00+00:00")

        path = policy.policy_path(self.root)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["version"], 2)

        lines = self.raw_audit_lines()
        self.assertEqual([line["phase"] for line in lines], ["pending", "committed"])
        pending = self.update_record()
        self.assertEqual(pending["action"], "policy.update")
        self.assertEqual(pending["actor"], "ceo")
        self.assertEqual(pending["reason"], "思考岗位换到 pro")
        self.assertEqual(pending["patch"], {"roles": {"thinker": {"model_id": "deepseek-v4-pro"}}})
        self.assertFalse(pending["guardrails_changed"])
        self.assertIsNone(pending["redteam_receipt"])
        self.assertEqual(lines[1]["txn_id"], pending["txn_id"])
        self.assertEqual(lines[1]["after_sha256"], pending["after_sha256"])

    def test_two_updates_form_a_hash_chain(self) -> None:
        update(self.root, {"workers": {"max_parallel": 3}}, "ceo", "a", now=NOW)
        update(self.root, {"think": {"min_interval_s": 1200}}, "ceo", "b", now=NOW)
        lines = self.audit_lines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[1]["before_sha256"], lines[0]["after_sha256"])
        self.assertNotEqual(lines[0]["before_sha256"], lines[0]["after_sha256"])

    def test_update_rejects_bad_field_and_leaves_file_untouched(self) -> None:
        update(self.root, {"workers": {"max_parallel": 3}}, "ceo", "基线", now=NOW)
        before = policy.policy_path(self.root).read_bytes()
        with self.assertRaises(policy.PolicyError):
            update(
                self.root,
                {"roles": {"ceo": {"reasoning_effort": "turbo"}}},
                "ceo",
                "坏强度",
                now=NOW,
            )
        self.assertEqual(policy.policy_path(self.root).read_bytes(), before)
        self.assertEqual(len(self.audit_lines()), 1)

    def test_update_requires_actor_reason_and_nonempty_patch(self) -> None:
        for patch, actor, reason in (
            ({}, "ceo", "x"),
            ({"workers": {"max_parallel": 2}}, "", "x"),
            ({"workers": {"max_parallel": 2}}, "ceo", "  "),
        ):
            with self.subTest(patch=patch, actor=actor, reason=reason):
                with self.assertRaises(policy.PolicyError):
                    update(self.root, patch, actor, reason, now=NOW)

    def test_atomic_write_leaves_no_temporary_files(self) -> None:
        update(self.root, {"workers": {"max_parallel": 2}}, "ceo", "x", now=NOW)
        leftovers = list((self.root / "company").glob(".policy.json.*"))
        self.assertEqual(leftovers, [])


class GuardrailTests(Base):
    def setUp(self) -> None:
        super().setUp()
        update(self.root, {"workers": {"max_parallel": 2}}, "ceo", "基线", now=NOW)

    def snapshot(self) -> tuple[bytes, int, int]:
        path = policy.policy_path(self.root)
        return path.read_bytes(), path.stat().st_mtime_ns, len(self.audit_lines())

    def test_guardrail_change_without_receipt_is_refused_untouched(self) -> None:
        before_bytes, before_mtime, before_audit = self.snapshot()
        with self.assertRaises(policy.GuardrailRefused):
            update(
                self.root,
                {"guardrails": {"redteam_differs_from_executor": False}},
                "ceo",
                "想放宽",
                now=NOW,
            )
        after_bytes, after_mtime, after_audit = self.snapshot()
        self.assertEqual(after_bytes, before_bytes)
        self.assertEqual(after_mtime, before_mtime)
        self.assertEqual(after_audit, before_audit)

    def test_guardrail_change_with_bad_receipt_is_refused(self) -> None:
        for receipt in (
            None,
            {"verdict": "fail", "id": "rt-1"},
            {"verdict": "pass"},
            {"verdict": "pass", "id": "   "},
            "pass",
        ):
            with self.subTest(receipt=receipt):
                with self.assertRaises(policy.GuardrailRefused):
                    update(
                        self.root,
                        {"guardrails": {"kernel_risk_requires_backup": False}},
                        "ceo",
                        "想放宽",
                        redteam_receipt=receipt,  # type: ignore[arg-type]
                        now=NOW,
                    )

    def test_guardrail_change_with_pass_receipt_is_accepted_and_sanitized(self) -> None:
        calls: list[dict[str, Any]] = []
        with gate(recording_verifier(calls)):
            updated = update(
                self.root,
                {"guardrails": {"redteam_differs_from_executor": False}},
                "ceo",
                "红队评审后放宽",
                redteam_receipt={
                    **bound_receipt(
                        self.root,
                        {"guardrails": {"redteam_differs_from_executor": False}},
                        loosened=True,
                    ),
                    "reviewer": "opus-5.5",
                    "body": "secret-body-text",
                },
                now=NOW,
            )
        self.assertIs(updated["guardrails"]["redteam_differs_from_executor"], False)
        self.assertIs(updated["guardrails"]["non_chat_requires_redteam"], True)
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0]["consume"], True)
        receipt = self.update_record()["redteam_receipt"]
        self.assertEqual(receipt["id"], "rt-2026-10-29-1")
        self.assertIs(receipt["accepted"], True)
        self.assertIs(receipt["requires_human"], False)
        self.assertTrue(receipt["verified"])
        self.assertEqual(receipt["reviewer"], "opus-5.5")
        self.assertNotIn("body", receipt)
        text = policy.audit_path(self.root).read_text(encoding="utf-8")
        self.assertIn("rt-2026-10-29-1", text)
        self.assertNotIn("secret-body-text", text)

    def test_receipt_is_not_required_for_other_sections(self) -> None:
        update(
            self.root,
            {"redteam": {"max_rounds": 7}},
            "ceo",
            "多一轮对抗",
            redteam_receipt=None,
            now=NOW,
        )
        self.assertEqual(policy.load(self.root)["redteam"]["max_rounds"], 7)

    def test_guardrails_cannot_be_replaced_by_non_booleans(self) -> None:
        with self.assertRaises(policy.PolicyError):
            update(
                self.root,
                {"guardrails": {"non_chat_requires_redteam": "true"}},
                "ceo",
                "类型错",
                redteam_receipt={"verdict": "pass", "id": "rt-2"},
                now=NOW,
            )


class RolePlanTests(Base):
    def test_unassigned_roles_stay_empty_without_implicit_model_selection(self) -> None:
        loaded = policy.load(self.root)
        for role in policy.ROLES:
            if role in {"secretary", "redteam", "ceo"}:
                continue   # 秘书/红队/CEO 都有所有者钉的身份
            for available in (None, (), ("claude-opus-5-5", "gpt-6.1-sol")):
                with self.subTest(role=role, available=available):
                    plan = policy.role_plan(loaded, role, available=available)
                    self.assertEqual(plan["model_id"], "")
                    self.assertEqual(plan["requested_model_id"], "")
                    self.assertIsNone(plan["fallback_model_id"])
                    self.assertFalse(plan["used_fallback"])

    def test_ceo_fallback_comes_from_the_owner_pin_not_from_policy(self) -> None:
        """CEO 的主选与备用都来自所有者钉：策略里改不了，也不看花名册可用性。"""
        with self.assertRaises(policy.PolicyError):
            update(
                self.root,
                {"roles": {"ceo": {"model_id": "claude-opus-5-5",
                                   "fallback_model_id": "deepseek-v4-pro"}}},
                "ceo", "试图改 CEO 主备", now=NOW,
            )
        loaded = policy.load(self.root)
        # 花名册一个可用都没有 → 落到钉死的备用模型（不是暗选，也不是空）
        plan = policy.role_plan(loaded, "ceo", available=())
        self.assertEqual(plan["requested_model_id"], "claude-fable-5-2")
        self.assertEqual(plan["model_id"], "gpt-6.2-astra")
        self.assertTrue(plan["used_fallback"])

        # 花名册能服务主选 → 就是钉死的主选
        plan = policy.role_plan(loaded, "ceo", available=("claude-fable-5-2",))
        self.assertEqual(plan["model_id"], "claude-fable-5-2")
        self.assertFalse(plan["used_fallback"])

    def test_roster_availability_no_longer_drives_the_ceo_choice(self) -> None:
        """CEO 身份已由所有者钉死：花名册有没有别的型号都不影响选它。"""
        roster.load(self.root)
        available = roster.available_model_ids(self.root)
        plan = policy.load_and_resolve(self.root, "ceo", available=available)
        # 身份永远是钉死的那一个；这个夹具的花名册服务不了它 → 用钉死的备用顶上。
        self.assertEqual(plan["requested_model_id"], "claude-fable-5-2")
        self.assertEqual(plan["fallback_model_id"], "gpt-6.2-astra")
        self.assertIn(plan["model_id"], {"claude-fable-5-2", "gpt-6.2-astra"})

        key = Path(self.temp.name) / "keys" / "relay2.key"
        key.parent.mkdir(parents=True, exist_ok=True)
        key.write_text("placeholder\n", encoding="utf-8")
        key.chmod(0o600)
        # 假中转站（relay2.example.invalid）不在生产绑定表里：显式给测试加一条
        # 「文件名 → 主机」绑定，并把密钥目录限定到测试目录。
        with unittest.mock.patch.dict(
            roster.KEY_FILE_HOSTS, {"relay2.key": "relay2.example.invalid"}
        ), unittest.mock.patch.object(
            roster, "KEY_DIRS", (*roster.KEY_DIRS, key.parent)
        ):
            roster.add_relay(
                self.root, "relay2", "https://relay2.example.invalid/v1", str(key)
            )
            roster.add_model(self.root, "claude-opus-5-5", "relay2", capabilities=("chat",))
            plan = policy.load_and_resolve(
                self.root, "ceo", available=roster.available_model_ids(self.root)
            )
        # CEO 身份来自所有者钉：花名册里再多型号也只是"能不能跑主选"的问题，
        # 不会把 CEO 变成"未指派"，也不会暗选别人。
        self.assertEqual(plan["requested_model_id"], "claude-fable-5-2")
        self.assertEqual(plan["fallback_model_id"], "gpt-6.2-astra")
        self.assertIn(plan["model_id"], {"claude-fable-5-2", "gpt-6.2-astra"})

    def test_unknown_role_is_an_error(self) -> None:
        with self.assertRaises(policy.PolicyError):
            policy.role_plan(policy.load(self.root), "cto")


class ReceiptAuthenticityTests(Base):
    """finding 1：回执不能自证——必须过校验器（签名 + 一次性消费），否则 fail closed。"""

    RELAX = {"guardrails": {"non_chat_requires_redteam": False}}

    def setUp(self) -> None:
        super().setUp()
        update(self.root, {"workers": {"max_parallel": 2}}, "ceo", "基线", now=NOW)

    def snapshot(self) -> tuple[bytes, int]:
        return (
            policy.policy_path(self.root).read_bytes(),
            len(self.raw_audit_lines()),
        )

    def assert_refused(self, verifier: Any = None, receipt: Any = None, **extra: Any) -> str:
        before_bytes, before_lines = self.snapshot()
        # ``policy.update`` 没有 ``verifier=``（红队 ri4 high）：替身只能在调用期间挂到
        # 模块私有的 ``_verifier_state`` 上，出作用域自动还原。
        scope = (
            unittest.mock.patch.object(policy, "_verifier_state", verifier)
            if verifier is not None
            else contextlib.nullcontext()
        )
        with self.assertRaises(policy.GuardrailRefused) as caught, scope:
            update(
                self.root,
                self.RELAX,
                "ceo",
                "想放宽",
                redteam_receipt=(
                    bound_receipt(self.root, self.RELAX, loosened=True)
                    if receipt is None
                    else receipt
                ),
                now=NOW,
            )
        self.assertEqual(policy.policy_path(self.root).read_bytes(), before_bytes)
        self.assertEqual(len(self.raw_audit_lines()), before_lines)
        return str(caught.exception)

    def test_forged_pass_receipt_is_refused(self) -> None:
        message = self.assert_refused(verifier=rejecting_verifier("bad_signature"))
        self.assertIn("bad_signature", message)

    def test_verifier_exception_fails_closed(self) -> None:
        def boom(receipt: Any, *, consume: bool = True) -> dict[str, Any]:
            raise RuntimeError("verifier down")

        message = self.assert_refused(verifier=boom)
        self.assertIn("verifier", message)

    def test_replayed_receipt_is_refused(self) -> None:
        message = self.assert_refused(
            verifier=rejecting_verifier("replayed", replayed=True)
        )
        self.assertIn("replayed", message)

    def test_default_verifier_fails_closed_without_redteam_gate(self) -> None:
        with unittest.mock.patch.dict(sys.modules, {"redteam_gate": None}):
            message = self.assert_refused()
        self.assertIn("verifier", message)

    def test_default_verifier_uses_gate_and_consumes_the_receipt(self) -> None:
        calls: list[dict[str, Any]] = []

        def verify_receipt(receipt: Any, *, consume: bool = False) -> dict[str, Any]:
            calls.append({"consume": consume, "review_id": receipt.get("review_id")})
            return {"valid": True, "reason": "ok", "replayed": False, "review_id": "rt-1"}

        module = types.SimpleNamespace(verify_receipt=verify_receipt)
        with unittest.mock.patch.dict(sys.modules, {"redteam_gate": module}):
            updated = update(
                self.root,
                {"guardrails": {"non_chat_requires_redteam": False}},
                "ceo",
                "红队已签",
                redteam_receipt=bound_receipt(self.root, self.RELAX, loosened=True),
                now=NOW,
            )
        self.assertIs(updated["guardrails"]["non_chat_requires_redteam"], False)
        self.assertEqual(calls, [{"consume": True, "review_id": "rt-2026-10-29-1"}])

    def test_default_verifier_gate_error_fails_closed(self) -> None:
        def verify_receipt(receipt: Any, *, consume: bool = False) -> dict[str, Any]:
            raise RuntimeError("hmac mismatch")

        module = types.SimpleNamespace(verify_receipt=verify_receipt)
        with unittest.mock.patch.dict(sys.modules, {"redteam_gate": module}):
            message = self.assert_refused()
        self.assertIn("verifier", message)

    def test_default_verifier_passes_unavailable_through(self) -> None:
        """ri7 medium：``verify_receipt`` 的 ``unavailable`` 必须原样透传。

        吞掉它就会把「密钥缺失/账本读不了」误判成「明确验不过」，读路径随后
        允许下一次无关写入把回退固化掉。
        """

        def verify_receipt(receipt: Any, *, consume: bool = False) -> dict[str, Any]:
            return {
                "valid": False,
                "signature_valid": False,
                "unavailable": True,
                "reason": "missing",
                "replayed": False,
                "review_id": "rt-1",
            }

        module = types.SimpleNamespace(verify_receipt=verify_receipt)
        with unittest.mock.patch.dict(sys.modules, {"redteam_gate": module}):
            result = policy._default_receipt_verifier({}, consume=False)
        self.assertIs(result["unavailable"], True)
        self.assertIs(result["signature_valid"], False)
        self.assertEqual(result["reason"], "missing")

    def test_verifier_without_consume_support_fails_closed(self) -> None:
        module = types.SimpleNamespace(
            verify_receipt=lambda receipt: {"valid": True, "reason": "ok", "replayed": False}
        )
        with unittest.mock.patch.dict(sys.modules, {"redteam_gate": module}):
            message = self.assert_refused()
        self.assertIn("signature_mismatch", message)

    def test_requires_human_relaxation_is_refused_before_verifier(self) -> None:
        calls: list[dict[str, Any]] = []
        message = self.assert_refused(
            verifier=recording_verifier(calls),
            receipt=bound_receipt(self.root, self.RELAX, requires_human=True, accepted=True),
        )
        self.assertIn("requires_human", message)
        self.assertEqual(calls, [])

    def test_missing_accepted_true_is_refused(self) -> None:
        calls: list[dict[str, Any]] = []
        receipt = bound_receipt(self.root, self.RELAX)
        receipt.pop("accepted")
        message = self.assert_refused(verifier=recording_verifier(calls), receipt=receipt)
        self.assertIn("accepted", message)
        self.assertEqual(calls, [])

    def test_bad_verdict_or_missing_id_is_refused_without_verifier(self) -> None:
        bound = bound_receipt(self.root, self.RELAX)
        for receipt in (
            {**bound, "verdict": "fail"},
            {key: value for key, value in bound.items() if key != "review_id"},
        ):
            with self.subTest(receipt=receipt):
                calls: list[dict[str, Any]] = []
                self.assert_refused(verifier=recording_verifier(calls), receipt=receipt)
                self.assertEqual(calls, [])

    def test_receipt_bound_to_another_change_is_refused(self) -> None:
        calls: list[dict[str, Any]] = []
        # 一张针对「收紧」变更的通过回执，不能拿来放宽另一条底线。
        elsewhere = bound_receipt(
            self.root, {"guardrails": {"non_chat_requires_redteam": True}}
        )
        message = self.assert_refused(verifier=recording_verifier(calls), receipt=elsewhere)
        self.assertIn("bound to a different change", message)
        self.assertEqual(calls, [])

    def test_receipt_without_change_digests_is_refused(self) -> None:
        calls: list[dict[str, Any]] = []
        message = self.assert_refused(
            verifier=recording_verifier(calls), receipt=good_receipt()
        )
        self.assertIn("not bound", message)
        self.assertEqual(calls, [])

    def test_receipt_digests_ignore_write_timestamps(self) -> None:
        # 评审与落盘可以隔一段时间：摘要里不含 updated_at/version。
        receipt = bound_receipt(self.root, self.RELAX, now=NOW, loosened=True)
        calls: list[dict[str, Any]] = []
        with gate(recording_verifier(calls)):
            updated = update(
                self.root,
                self.RELAX,
                "ceo",
                "隔几小时再落盘",
                redteam_receipt=receipt,
                now=NOW + dt.timedelta(hours=5),
            )
        self.assertIs(updated["guardrails"]["non_chat_requires_redteam"], False)
        self.assertEqual(len(calls), 1)

    def test_public_update_has_no_verifier_parameter(self) -> None:
        """r4 high 负控：不能用公开参数把 HMAC 验签换掉。"""
        import inspect

        self.assertNotIn("verifier", inspect.signature(policy.update).parameters)
        self.assertFalse(hasattr(policy, "set_receipt_verifier"))
        before = policy.policy_path(self.root).read_bytes()
        with self.assertRaises(TypeError):
            policy.update(  # type: ignore[call-arg]
                self.root,
                {"guardrails": {"non_chat_requires_redteam": False}},
                "ceo",
                "假装已验签",
                bound_receipt(self.root, self.RELAX, loosened=True),
                verifier=lambda receipt, consume=True: {"valid": True},
                now=NOW,
            )
        self.assertEqual(policy.policy_path(self.root).read_bytes(), before)
        self.assertIs(policy.load(self.root)["guardrails"]["non_chat_requires_redteam"], True)

    def test_test_only_verifier_installer_needs_the_env_flag(self) -> None:
        with unittest.mock.patch.dict(os.environ, {"JARVIS_POLICY_TEST_VERIFIER": ""}):
            with self.assertRaises(policy.PolicyError):
                policy._install_test_verifier(recording_verifier([]))
        self.assertIsNone(policy._verifier_state)

    def test_test_only_verifier_installer_needs_pytest(self) -> None:
        with unittest.mock.patch.object(policy, "_under_pytest", lambda: False):
            with unittest.mock.patch.dict(os.environ, {"JARVIS_POLICY_TEST_VERIFIER": "1"}):
                with self.assertRaises(policy.PolicyError):
                    policy._install_test_verifier(recording_verifier([]))
        self.assertIsNone(policy._verifier_state)

    def test_test_only_verifier_installer_works_under_pytest_with_the_flag(self) -> None:
        calls: list[dict[str, Any]] = []
        with unittest.mock.patch.object(policy, "_under_pytest", lambda: True):
            with unittest.mock.patch.dict(os.environ, {"JARVIS_POLICY_TEST_VERIFIER": "1"}):
                previous = policy._install_test_verifier(recording_verifier(calls))
                try:
                    updated = policy.update(
                        self.root,
                        {"guardrails": {"non_chat_requires_redteam": False}},
                        "ceo",
                        "模块级注入（仅测试）",
                        redteam_receipt=bound_receipt(self.root, self.RELAX, loosened=True),
                        now=NOW,
                    )
                finally:
                    policy._install_test_verifier(previous)
        self.assertIs(updated["guardrails"]["non_chat_requires_redteam"], False)
        self.assertEqual(len(calls), 1)
        self.assertIsNone(policy._verifier_state)


class RedteamIndependenceTests(Base):
    """Sir R2：共享执行模型合法；红队身份仍由所有者固定。"""

    def setUp(self) -> None:
        super().setUp()
        write_private(policy.policy_path(self.root), assigned_independence_policy())
        update(self.root, {"workers": {"max_parallel": 2}}, "ceo", "基线", now=NOW)

    def test_shared_models_and_families_have_no_policy_conflict(self) -> None:
        data = assigned_independence_policy()
        for model in ("gpt-6.1-sol", "77api:GPT-6.1-SOL", "gpt-6.1", "deepseek-flash"):
            with self.subTest(model=model):
                data["roles"]["worker"]["model_id"] = model
                self.assertEqual(policy.redteam_conflicts(data), {})
                self.assertEqual(policy.independence_conflicts(
                    data, active_models={"worker": model}, proposed={"ceo": model}
                ), {})
                self.assertEqual(policy.redteam_model_ids(data), ("deepseek-flash",))

    def test_update_allows_worker_sharing_the_redteam_model(self) -> None:
        patch = {"roles": {"worker": {"model_id": "gpt-6.1-sol"}}}
        before = len(self.audit_lines())
        updated = update(self.root, patch, "ceo", "Sir R2 允许共享", now=NOW)
        # 共享允许：写进去的就是 gpt-6.1-sol（红队是钉死的 deepseek，两者本来就不同型号）
        self.assertEqual(updated["roles"]["worker"]["model_id"], "gpt-6.1-sol")
        self.assertEqual(policy.load(self.root)["roles"]["worker"]["model_id"], "gpt-6.1-sol")
        self.assertEqual(len(self.audit_lines()), before + 1)
        self.assertEqual(self.update_record()["patch"], patch)
        self.assertIs(policy.role_plan(updated, "redteam")["redteam_independent"], True)

    def test_update_rejects_replacing_the_owner_pinned_redteam(self) -> None:
        with self.assertRaises(policy.PolicyError):
            update(
                self.root,
                {"redteam": {"model_id": "deepseek-v4-pro"}},
                "ceo",
                "红队改成思考模型",
                now=NOW,
            )
        self.assertEqual(policy.load(self.root)["redteam"]["model_id"], "deepseek-flash")

    def test_ceo_assignment_is_refused_because_the_owner_pinned_it(self) -> None:
        """2026-11-22 Sir 令：CEO 换成 claude-fable-5-2 且不可更换 —— 任何指派都必须被拒。"""
        with self.assertRaises(policy.PolicyError) as caught:
            update(
                self.root, {"roles": {"ceo": {"model_id": "gpt-6.1-sol"}}},
                "ceo", "试图换 CEO", now=NOW,
            )
        self.assertIn("owner-pinned", str(caught.exception))
        self.assertEqual(policy.load(self.root)["roles"]["ceo"]["model_id"], "claude-fable-5-2")

    def test_provider_prefix_and_case_do_not_reject_shared_executors(self) -> None:
        shared = update(
            self.root,
            {"roles": {"worker": {"model_id": "77api:GPT-6.1-SOL"}}},
            "ceo", "带前缀共享", now=NOW,
        )
        self.assertEqual(shared["roles"]["worker"]["model_id"], "77api:GPT-6.1-SOL")
        self.assertEqual(policy.redteam_conflicts(shared.data), {})
        self.assertIs(policy.role_plan(shared, "redteam")["redteam_independent"], True)
        updated = update(
            self.root,
            {"roles": {"worker": {"model_id": "dashscope:Qwen3_8-Flash"}}},
            "ceo",
            "带前缀但不撞车",
            now=NOW,
        )
        self.assertEqual(updated["roles"]["worker"]["model_id"], "dashscope:Qwen3_8-Flash")

class RedteamRelaxationTests(Base):
    """底线变更仍须回执；R2 共享执行模型本身不依赖放松。"""

    def setUp(self) -> None:
        super().setUp()
        write_private(policy.policy_path(self.root), assigned_independence_policy())
        update(self.root, {"workers": {"max_parallel": 2}}, "ceo", "基线", now=NOW)

    def snapshot(self) -> tuple[bytes, int]:
        path = policy.policy_path(self.root)
        return path.read_bytes(), len(self.raw_audit_lines())

    def test_receipted_guardrail_update_can_also_assign_a_shared_executor(self) -> None:
        # 共享不依赖放松；guardrail 变更本身仍须绑定回执。
        patch = {
            "guardrails": {"redteam_differs_from_executor": False},
            "roles": {"worker": {"model_id": "gpt-6.1-sol"}},
        }
        calls: list[dict[str, Any]] = []
        self.allow_receipts()
        before = len(self.audit_lines())
        with gate(recording_verifier(calls)):
            updated = update(
                self.root, patch, "ceo", "Sir R2 共享不依赖放松",
                redteam_receipt=bound_receipt(self.root, patch, loosened=True), now=NOW,
            )
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0]["consume"], True)
        self.assertEqual(updated["roles"]["worker"]["model_id"], "gpt-6.1-sol")
        self.assertIs(policy.load(self.root)["guardrails"]["redteam_differs_from_executor"], False)
        self.assertEqual(len(self.audit_lines()), before + 1)
        record = self.update_record()
        self.assertEqual(record["patch"], patch)
        self.assertEqual(record["relaxed_guardrails"], ["redteam_differs_from_executor"])
        self.assertIs(record["redteam_receipt"]["loosened"], True)
        self.assertIs(policy.role_plan(updated, "redteam")["redteam_independent"], True)

    def test_every_baseline_relaxation_needs_a_loosened_receipt(self) -> None:
        for index, key in enumerate(policy.BASELINE_GUARDRAILS):
            with self.subTest(guardrail=key):
                root = Path(self.temp.name) / f"root-{index}"
                update(root, {"workers": {"max_parallel": 2}}, "ceo", "基线", now=NOW)
                patch = {"guardrails": {key: False}}
                before, lines = policy.policy_path(root).read_bytes(), len(
                    [
                        line
                        for line in policy.audit_path(root).read_text(encoding="utf-8").splitlines()
                        if line.strip()
                    ]
                )
                with self.assertRaises(policy.GuardrailRefused) as caught:
                    with gate(recording_verifier([])):
                        update(
                            root,
                            patch,
                            "ceo",
                            "想放松",
                            redteam_receipt=bound_receipt(root, patch),  # 缺 loosened
                            now=NOW,
                        )
                self.assertIn("loosened", str(caught.exception))
                self.assertEqual(policy.policy_path(root).read_bytes(), before)
                self.assertEqual(
                    len(policy.audit_path(root).read_text(encoding="utf-8").splitlines()), lines
                )

    def test_loosened_must_be_boolean_true(self) -> None:
        patch = {"guardrails": {"non_chat_requires_redteam": False}}
        for value in ("true", 1, "yes", [True], {"v": True}):
            with self.subTest(value=value):
                receipt = bound_receipt(self.root, patch)
                receipt["loosened"] = value
                with self.assertRaises(policy.GuardrailRefused):
                    with gate(recording_verifier([])):
                        update(
                            self.root,
                            patch,
                            "ceo",
                            "字符串不算显式批准",
                            redteam_receipt=receipt,
                            now=NOW,
                        )

    def test_a_loosened_receipt_cannot_be_reused_for_another_relaxation(self) -> None:
        # 回执绑定 old/new 摘要：批准「放松 A」的回执不能拿来放松 B。
        relaxed_a = {"guardrails": {"non_chat_requires_redteam": False}}
        receipt = bound_receipt(self.root, relaxed_a, loosened=True)
        with self.assertRaises(policy.GuardrailRefused) as caught:
            with gate(recording_verifier([])):
                update(
                    self.root,
                    {"guardrails": {"kernel_risk_requires_backup": False}},
                    "ceo",
                    "挪用另一张回执",
                    redteam_receipt=receipt,
                    now=NOW,
                )
        self.assertIn("bound to a different change", str(caught.exception))

    def test_relaxing_first_then_using_it_in_a_second_update_is_allowed(self) -> None:
        # 保留分两次更新的回执/审计覆盖；R2 共享不再要求先放松。
        self.allow_receipts()
        relax_patch = {"guardrails": {"redteam_differs_from_executor": False}}
        calls: list[dict[str, Any]] = []
        with gate(recording_verifier(calls)):
            relaxed = update(
                self.root,
                relax_patch,
                "ceo",
                "红队评审后放松独立性底线",
                redteam_receipt=bound_receipt(self.root, relax_patch, loosened=True),
                now=NOW,
            )
        self.assertIs(relaxed["guardrails"]["redteam_differs_from_executor"], False)
        self.assertEqual(len(calls), 1)
        pending = self.update_record()
        self.assertEqual(pending["relaxed_guardrails"], ["redteam_differs_from_executor"])
        self.assertIs(pending["redteam_receipt"]["loosened"], True)
        self.assertEqual(
            pending["redteam_receipt"]["relaxed_guardrails"], ["redteam_differs_from_executor"]
        )
        # 第一次更新里没有动任何岗位模型。
        self.assertEqual(pending["patch"], relax_patch)

        shared = update(
            self.root,
            {"roles": {"worker": {"model_id": "gpt-6.1-sol"}}},
            "ceo",
            "底线已放松，另起一次更新",
            now=NOW,
        )
        self.assertEqual(shared["roles"]["worker"]["model_id"], "gpt-6.1-sol")
        plan = policy.role_plan(shared, "redteam")
        self.assertIs(plan["redteam_independent"], True)
        self.assertNotIn("guardrail_relaxed", plan)

    def test_tightening_still_needs_a_receipt_but_not_a_loosened_flag(self) -> None:
        self.allow_receipts()
        relax_patch = {"guardrails": {"non_chat_requires_redteam": False}}
        with gate(recording_verifier([])):
            update(
                self.root,
                relax_patch,
                "ceo",
                "先放松",
                redteam_receipt=bound_receipt(self.root, relax_patch, loosened=True),
                now=NOW,
            )
        tighten = {"guardrails": {"non_chat_requires_redteam": True}}
        with self.assertRaises(policy.GuardrailRefused):
            update(self.root, tighten, "ceo", "收紧也必须过红队", now=NOW)
        with gate(recording_verifier([])):
            updated = update(
                self.root,
                tighten,
                "ceo",
                "收紧也必须过红队",
                redteam_receipt=bound_receipt(self.root, tighten),
                now=NOW,
            )
        self.assertIs(updated["guardrails"]["non_chat_requires_redteam"], True)
        self.assertEqual(self.update_record()["relaxed_guardrails"], [])


class GuardrailDesignTests(Base):
    """r4 high #1 的裁决：底线 CEO 可以改，改动本身要先过红队——放松是设计，不是洞。

    需求原文（Sir 2026-10-29 定）：三条底线 CEO 可以改，但改动本身要先过红队。
    回执要显式 ``loosened=true``、审计留痕、``load()`` 每次都 WARNING。
    R2 后共享模型本来就合法，``role_plan`` 不再因此标冲突；回执门禁保持。
    """

    def setUp(self) -> None:
        super().setUp()
        update(self.root, {"workers": {"max_parallel": 2}}, "ceo", "基线", now=NOW)

    def test_relaxation_is_a_documented_design_choice_with_visible_warnings(self) -> None:
        data = assigned_independence_policy()
        # 红队身份由所有者钉死：把它写进 patch 必须被拒（这本身就是要守住的行为）。
        with self.assertRaises(policy.PolicyError) as caught:
            update(self.root, {"redteam": data["redteam"]},
                   "ceo", "试图登记红队模型", now=NOW)
        self.assertIn("owner-pinned", str(caught.exception))
        # 其余岗位照常可以显式登记。
        writable = {key: value for key, value in data["roles"].items()
                    if key not in {"ceo", "redteam"}}
        update(self.root, {"roles": writable}, "ceo", "显式登记可写岗位", now=NOW)
        self.allow_receipts()
        patch = {"guardrails": {"redteam_differs_from_executor": False}}
        with gate(recording_verifier([])):
            relaxed = update(
                self.root,
                patch,
                "ceo",
                "红队评审后放松独立性底线",
                redteam_receipt=bound_receipt(self.root, patch, loosened=True),
                now=NOW,
            )
        self.assertIs(relaxed["guardrails"]["redteam_differs_from_executor"], False)
        relaxed_record = self.update_record()

        # 设计允许的第二步：放松生效之后，另起一次更新让执行岗位用红队模型。
        update(
            self.root,
            {"roles": {"worker": {"model_id": "gpt-6.1-sol"}}},
            "ceo",
            "独立性已放松，执行岗位改用红队模型",
            now=NOW + dt.timedelta(minutes=5),
        )

        # 1) 设计写进自述，并点明是 Sir 10-29 定的规则。
        limitations = " ".join(policy.self_evaluate()["known_limitations"])
        self.assertIn("Sir 2026-10-29", limitations)
        self.assertIn("先过红队", limitations)
        self.assertIn("设计，不是洞", limitations)

        # 2) 放松之后每次 load 都要 WARNING，不静默生效。
        with self.assertLogs("company_policy", level="WARNING") as captured:
            loaded = policy.load(self.root)
        self.assertTrue(
            any("redteam_differs_from_executor=false" in line for line in captured.output),
            captured.output,
        )

        # 3) R2 共享不再被标为冲突；放松可见性仍由读告警与审计证明。
        plan = policy.role_plan(loaded, "redteam")
        self.assertNotIn("guardrail_relaxed", plan)
        self.assertNotIn("guardrail_conflict", plan)
        self.assertIs(plan["redteam_independent"], True)
        self.assertEqual(plan["model_id"], "deepseek-flash")

        # 4) 审计查得到：放松了哪条、哪张 loosened 回执批准的。
        self.assertEqual(relaxed_record["relaxed_guardrails"], ["redteam_differs_from_executor"])
        self.assertIs(relaxed_record["redteam_receipt"]["loosened"], True)
        self.assertEqual(relaxed_record["redteam_receipt"]["id"], "rt-2026-10-29-1")

    def test_relaxation_still_needs_the_red_team_receipt(self) -> None:
        # 设计里没有「CEO 一句话就关」：没有回执照样拒绝，文件不动。
        patch = {"guardrails": {"redteam_differs_from_executor": False}}
        before = policy.policy_path(self.root).read_bytes()
        with self.assertRaises(policy.GuardrailRefused):
            update(self.root, patch, "ceo", "想直接关掉", now=NOW)
        self.assertEqual(policy.policy_path(self.root).read_bytes(), before)

    def test_r5_accepted_risks_are_documented(self) -> None:
        # 两条 high 按 2026-10-30 裁决接受；自述必须点明清单编号，不能被后来者当成漏修。
        text = " ".join(policy.self_evaluate()["known_limitations"])
        self.assertIn("红队已接受残余风险》#1", text)
        self.assertIn("红队已接受残余风险》#2", text)


class GuardrailReadGateTests(Base):
    """ri5 high：写入门禁管不到「绕开 update 直接改 policy.json」，读路径必须再判一次。

    威胁面很具体：JARVIS 自己持有 root，把 ``kernel_risk_requires_backup`` 改成 false
    只需要 ``write``，不需要过 ``update`` 的回执门。原来的新测试甚至把「文件里写
    false、refusal 为空、值立即生效」当成合法路径钉在测试里。现在的规则：

    * 放松集合为空 → 默认路径，不验签、不读密钥；
    * 有放松且存档回执验签通过、``relaxed`` 与放松集合完全一致 → 保持放松 + 每次读
      WARNING（持续告警）；
    * 有放松但没有能作证的回执 → 逐条回退受保护值 + 逐条 WARNING + 字段级回退标记。
    """

    def hand_edited(self, **guardrails: Any) -> Path:
        data = policy.default_policy(memory_bytes=8 * GIB)
        data["guardrails"].update(guardrails)
        path = policy.policy_path(self.root)
        write_private(path, data)
        return path

    def test_a_hand_edited_baseline_switch_is_withdrawn_loudly(self) -> None:
        path = self.hand_edited(kernel_risk_requires_backup=False)
        with self.assertLogs("company_policy", level="WARNING") as captured:
            loaded = policy.load(self.root)
        self.assertIs(loaded["guardrails"]["kernel_risk_requires_backup"], True)
        self.assertIn("guardrails.kernel_risk_requires_backup", loaded.fallbacks)
        self.assertTrue(
            any("without a verifiable red-team receipt" in line for line in captured.output),
            captured.output,
        )
        # 读路径只回退**生效值**，不改 Sir 的文件（工具不该替人改文件）。
        self.assertIs(
            json.loads(path.read_text(encoding="utf-8"))["guardrails"][
                "kernel_risk_requires_backup"
            ],
            False,
        )

    def test_a_hand_edited_max_rounds_drop_is_withdrawn(self) -> None:
        self.hand_edited(max_rounds=1)
        with self.assertLogs("company_policy", level="WARNING"):
            loaded = policy.load(self.root)
        self.assertEqual(policy._effective_max_rounds(loaded.data), policy.MAX_ROUNDS_DEFAULT)
        self.assertIn("guardrails.max_rounds", loaded.fallbacks)

    def test_a_receipt_for_one_max_rounds_value_does_not_cover_a_lower_value(self) -> None:
        """ri7 medium 负控：回执只批「下调 1」，文件把取值压得更低时不认。

        只比放松键集合时，``bound_record({"max_rounds": 默认-1})`` 的真回执能给任何
        更低的取值作证：集合都是 ``['guardrails.max_rounds']``，``binding`` 的摘要
        也仍等于回执签过的 ``new_sha256``。修法是逐键比取值（
        :func:`policy._relaxations_match_binding`）。

        今天 ``MAX_ROUNDS_DEFAULT=2`` / ``MIN=1``，两者恰好重合，踩不到这个缺口；
        这条测试把默认值临时放宽到 4（同一段代码、只是取值范围变宽），让「回执批 3、
        文件写 1」成为可达状态。回执和文件都必须在同一个 patch 里构造：出作用域后
        ``_loosened_guardrails`` 会按默认 2 判，3 根本不算放松，用例就空过了。
        """

        with unittest.mock.patch.object(policy, "MAX_ROUNDS_DEFAULT", 4), gate():
            record = self.bound_record({"max_rounds": 3})
            self.assertEqual(record["relaxed"], ["guardrails.max_rounds"])
            data = policy.default_policy(memory_bytes=8 * GIB)
            data["guardrails"]["max_rounds"] = 1
            data["guardrail_attestations"] = [record]
            write_private(policy.policy_path(self.root), data)
            with self.assertLogs("company_policy", level="WARNING"):
                loaded = policy.load(self.root)
            # 回退受保护值（= 默认 4），不是放行没被评审过的 1。
            self.assertEqual(policy._effective_max_rounds(loaded.data), 4)
        self.assertIn("guardrails.max_rounds", loaded.fallbacks)

    def test_a_receipt_covers_exactly_the_max_rounds_value_it_approved(self) -> None:
        """正控：取值与回执一致时放松照常生效——不是把 max_rounds 放松一律拒掉。"""

        relaxed_value = policy.MAX_ROUNDS_DEFAULT - 1
        record = self.bound_record({"max_rounds": relaxed_value})
        data = policy.default_policy(memory_bytes=8 * GIB)
        data["guardrails"]["max_rounds"] = relaxed_value
        data["guardrail_attestations"] = [record]
        write_private(policy.policy_path(self.root), data)
        with gate():
            loaded = policy.load(self.root)
        self.assertEqual(policy._effective_max_rounds(loaded.data), relaxed_value)
        self.assertNotIn("guardrails.max_rounds", loaded.fallbacks)

    def test_a_tighter_max_rounds_needs_no_receipt(self) -> None:
        self.hand_edited(max_rounds=policy.MAX_ROUNDS_MAX)
        loaded = policy.load(self.root)
        self.assertEqual(loaded["guardrails"]["max_rounds"], policy.MAX_ROUNDS_MAX)
        self.assertNotIn("guardrails.max_rounds", loaded.fallbacks)

    def test_an_unverifiable_attestation_is_not_evidence(self) -> None:
        # 文件里塞一张「看起来像回执」的存档：签名是假的（deadbeef），生产校验器验不过。
        data = policy.default_policy(memory_bytes=8 * GIB)
        data["guardrails"]["kernel_risk_requires_backup"] = False
        data["guardrail_attestations"] = [
            {"relaxed": ["kernel_risk_requires_backup"], "receipt": good_receipt(loosened=True)}
        ]
        write_private(policy.policy_path(self.root), data)
        with self.assertLogs("company_policy", level="WARNING"):
            loaded = policy.load(self.root)
        self.assertIs(loaded["guardrails"]["kernel_risk_requires_backup"], True)

    def test_an_attestation_does_not_cover_a_second_loosening(self) -> None:
        # 一张只批了 A 的回执，不能连 B 一起放行（放松集合必须完全一致）。
        record = self.bound_record({"kernel_risk_requires_backup": False})
        data = policy.default_policy(memory_bytes=8 * GIB)
        data["guardrails"]["kernel_risk_requires_backup"] = False
        data["guardrails"]["non_chat_requires_redteam"] = False
        data["guardrail_attestations"] = [record]
        write_private(policy.policy_path(self.root), data)
        with gate():
            with self.assertLogs("company_policy", level="WARNING"):
                loaded = policy.load(self.root)
        self.assertIs(loaded["guardrails"]["kernel_risk_requires_backup"], True)
        self.assertIs(loaded["guardrails"]["non_chat_requires_redteam"], True)

    def bound_record(
        self, relax: dict[str, Any] | None = None, **receipt_extra: Any
    ) -> dict[str, Any]:
        """一条绑定正确的存档：``binding`` 的摘要 == 回执签过的 ``new_sha256``。"""
        defaults = policy.default_policy(memory_bytes=8 * GIB)
        data = policy.default_policy(memory_bytes=8 * GIB)
        data["guardrails"].update(relax if relax is not None else {"kernel_risk_requires_backup": False})
        data, _ = policy._normalize(data, defaults, strict=False)
        receipt = good_receipt(
            new_sha256=policy._review_digest(data), loosened=True, **receipt_extra
        )
        return {
            "relaxed": sorted(policy._loosened_guardrails(data)),
            "receipt": receipt,
            "binding": data,
        }

    def test_an_old_receipt_cannot_be_repointed_at_a_different_guardrail(self) -> None:
        """ri6 high 负控：真回执 + 改 relaxed，不能把「只批了 max_rounds」换成关底线。

        攻击路径：拿一张历史放松回执，手改 policy.json 关掉 ``kernel_risk_requires_backup``
        并把存档里的 ``relaxed`` 改成新目标。回执签名是真的，``relaxed`` 和当前放松集合
        也一致——只有 ``binding`` 推出来的集合对不上。修好之前这条路径会直接放行。
        """
        record = self.bound_record({"max_rounds": policy.MAX_ROUNDS_DEFAULT - 1})
        record["relaxed"] = ["kernel_risk_requires_backup"]
        data = policy.default_policy(memory_bytes=8 * GIB)
        data["guardrails"]["kernel_risk_requires_backup"] = False
        data["guardrail_attestations"] = [record]
        write_private(policy.policy_path(self.root), data)
        with gate():
            with self.assertLogs("company_policy", level="WARNING"):
                loaded = policy.load(self.root)
        self.assertIs(loaded["guardrails"]["kernel_risk_requires_backup"], True)
        self.assertIn("guardrails.kernel_risk_requires_backup", loaded.fallbacks)

    def test_a_binding_that_does_not_match_the_signed_digest_is_not_evidence(self) -> None:
        """绑定视图本身也被签名覆盖：改一个无关字段，摘要就对不上。"""
        record = self.bound_record()
        record["binding"]["workers"]["max_parallel"] = 9
        data = policy.default_policy(memory_bytes=8 * GIB)
        data["guardrails"]["kernel_risk_requires_backup"] = False
        data["guardrail_attestations"] = [record]
        write_private(policy.policy_path(self.root), data)
        with gate():
            with self.assertLogs("company_policy", level="WARNING"):
                loaded = policy.load(self.root)
        self.assertIs(loaded["guardrails"]["kernel_risk_requires_backup"], True)

    def test_a_replayed_result_does_not_prove_a_signature(self) -> None:
        """ri6 medium 负控：``replayed=True`` 不能单独当证据，必须有 ``signature_valid``。"""
        data = policy.default_policy(memory_bytes=8 * GIB)
        data["guardrails"]["kernel_risk_requires_backup"] = False
        data["guardrail_attestations"] = [self.bound_record()]
        write_private(policy.policy_path(self.root), data)
        verify = rejecting_verifier("replayed", replayed=True, signature_valid=False)
        with gate(verify):
            with self.assertLogs("company_policy", level="WARNING"):
                loaded = policy.load(self.root)
        self.assertIs(loaded["guardrails"]["kernel_risk_requires_backup"], True)
        self.assertIn("guardrails.kernel_risk_requires_backup", loaded.fallbacks)

    def test_an_expired_receipt_withdraws_the_relaxation(self) -> None:
        """过期是「证据失效」（签名对、结论明确），回退后可以被后续写入按新事实处理。"""
        data = policy.default_policy(memory_bytes=8 * GIB)
        data["guardrails"]["kernel_risk_requires_backup"] = False
        data["guardrail_attestations"] = [self.bound_record()]
        write_private(policy.policy_path(self.root), data)
        verify = recording_verifier([], valid=False, signature_valid=True, reason="stale")
        with gate(verify):
            with self.assertLogs("company_policy", level="WARNING"):
                loaded = policy.load(self.root)
        self.assertIs(loaded["guardrails"]["kernel_risk_requires_backup"], True)
        self.assertEqual(loaded.unverified_relaxations, ())

    def test_a_verifier_outage_does_not_persist_the_fallback(self) -> None:
        """ri6 medium 负控：校验器「给不出结论」时，无关 update 不许把回退固化。"""
        self.allow_receipts()
        patch = {"guardrails": {"kernel_risk_requires_backup": False}}
        update(
            self.root,
            patch,
            "ceo",
            "红队批准后关掉内核备份底线",
            redteam_receipt=bound_receipt(self.root, patch, loosened=True),
            now=NOW,
        )
        policy_path = policy.policy_path(self.root)
        before = policy_path.read_bytes()

        with unittest.mock.patch.object(
            policy, "_verifier_state", unavailable_verifier()
        ), self.assertLogs("company_policy", level="WARNING"):
            degraded = policy.load(self.root)
        # 这一读回退（读不到证据就不放行），并标明是「无结论」而不是「验不过」。
        self.assertIs(degraded["guardrails"]["kernel_risk_requires_backup"], True)
        self.assertEqual(
            degraded.unverified_relaxations, ("kernel_risk_requires_backup",)
        )

        # 无关变更会把这个回退连同存档一起写死 —— 必须拒绝，文件一字节不动。
        with self.assertRaises(policy.PolicyError) as caught:
            with gate(unavailable_verifier()):
                update(
                    self.root,
                    {"workers": {"max_parallel": 2}},
                    "ceo",
                    "无关变更",
                    now=NOW,
                )
        self.assertIn("unverifiable red-team receipt", str(caught.exception))
        self.assertEqual(policy_path.read_bytes(), before)

        # 校验器恢复后，存档和放松都还在。
        with self.assertLogs("company_policy", level="WARNING"):
            recovered = policy.load(self.root)
        self.assertIs(recovered["guardrails"]["kernel_risk_requires_backup"], False)
        self.assertEqual(recovered.unverified_relaxations, ())

    def test_a_missing_receipt_key_is_unavailable_and_blocks_persisting_the_fallback(
        self,
    ) -> None:
        """ri7 medium 真实路径：密钥被移走 → ``unavailable``，无关 update 不许固化回退。

        不注入任何替身：回执用真 HMAC 签，写入走 ``policy.update``，读路径走
        ``_default_receipt_verifier`` → ``redteam_gate.verify_receipt``。把密钥文件
        移走之后，``verify_receipt`` 必须给出 ``unavailable=True``（「这次没验成」），
        而不是 ``signature_valid=False``（「签名不对」）——后者会让下一次无关写入
        把红队批过的存档连同回退值一起永久写死。
        """
        import redteam_gate

        key_path = self.root / "receipt.key"
        env = {
            "JARVIS_REDTEAM_RECEIPT_KEY": str(key_path),
            "JARVIS_COMPANY_ROOT": str(self.root / "company"),
        }
        patch = {"guardrails": {"kernel_risk_requires_backup": False}}
        with unittest.mock.patch.dict(os.environ, env):
            receipt = redteam_gate.sign_receipt(
                bound_receipt(self.root, patch, loosened=True)
            )
            updated = policy.update(
                self.root, patch, "ceo", "红队批准后关掉内核备份底线", receipt, now=NOW
            )
            self.assertIs(updated["guardrails"]["kernel_risk_requires_backup"], False)
            policy_path = policy.policy_path(self.root)
            before = policy_path.read_bytes()

            # 密钥还在：真校验器验得过（回执已被 update 消费，replayed 属正常）。
            healthy = policy.load(self.root)
            self.assertIs(healthy["guardrails"]["kernel_risk_requires_backup"], False)
            self.assertEqual(healthy.unverified_relaxations, ())

            # 密钥被移走：这一读回退，且标明是「无结论」——文件一字节不动。
            key_path.unlink()
            with self.assertLogs("company_policy", level="WARNING"):
                degraded = policy.load(self.root)
            self.assertIs(degraded["guardrails"]["kernel_risk_requires_backup"], True)
            self.assertEqual(
                degraded.unverified_relaxations, ("kernel_risk_requires_backup",)
            )
            self.assertEqual(policy_path.read_bytes(), before)

            # 无关变更会把回退连同存档一起写死 —— 必须拒绝。
            with self.assertRaises(policy.PolicyError) as caught:
                policy.update(
                    self.root,
                    {"workers": {"max_parallel": 2}},
                    "ceo",
                    "无关变更",
                    now=NOW,
                )
            self.assertIn("unverifiable red-team receipt", str(caught.exception))
            self.assertEqual(policy_path.read_bytes(), before)

    def test_a_relaxation_with_a_real_hmac_receipt_survives_every_load(self) -> None:
        """正控（真 HMAC，无测试替身）：带有效 loosened 回执时放松生效、可复验、写审计。"""
        import redteam_gate

        key_path = self.root / "receipt.key"
        used_root = self.root / "company"
        env = {
            "JARVIS_REDTEAM_RECEIPT_KEY": str(key_path),
            "JARVIS_COMPANY_ROOT": str(used_root),
        }
        patch = {"guardrails": {"kernel_risk_requires_backup": False}}
        with unittest.mock.patch.dict(os.environ, env):
            receipt = redteam_gate.sign_receipt(
                bound_receipt(self.root, patch, loosened=True)
            )
            updated = policy.update(
                self.root, patch, "ceo", "红队批准后关掉内核备份底线", receipt, now=NOW
            )
            self.assertIs(updated["guardrails"]["kernel_risk_requires_backup"], False)

            # 审计：显式 loosened + 放松项逐个记下（ri5 high 要求的「写审计」）。
            record = self.update_record()
            self.assertEqual(record["relaxed_guardrails"], ["kernel_risk_requires_backup"])
            self.assertIs(record["redteam_receipt"]["loosened"], True)

            # 落盘存档了回执原文（含 HMAC），读路径靠它复验。
            stored = json.loads(policy.policy_path(self.root).read_text(encoding="utf-8"))
            record_out = stored["guardrail_attestations"][0]
            self.assertEqual(record_out["relaxed"], ["kernel_risk_requires_backup"])
            self.assertTrue(record_out["receipt"]["receipt_hmac"])
            # ri6 high：绑定视图必须落盘，且摘要就是回执签过的 new_sha256。
            self.assertEqual(
                policy._review_digest(record_out["binding"]),
                record_out["receipt"]["new_sha256"],
            )

            # 每次 load 都用生产校验器复验（回执已被 update 消费 → replayed 属正常）
            for _ in range(2):
                with self.assertLogs("company_policy", level="WARNING") as captured:
                    loaded = policy.load(self.root)
                self.assertIs(loaded["guardrails"]["kernel_risk_requires_backup"], False)
                self.assertNotIn("guardrails.kernel_risk_requires_backup", loaded.fallbacks)
                self.assertTrue(
                    any("(verified)" in line for line in captured.output), captured.output
                )

    def test_attestations_cannot_be_injected_through_update(self) -> None:
        with self.assertRaises(policy.PolicyError) as caught:
            update(
                self.root,
                {"guardrail_attestations": [{"relaxed": ["kernel_risk_requires_backup"],
                                             "receipt": good_receipt(loosened=True)}]},
                "ceo",
                "想直接塞存档",
                now=NOW,
            )
        self.assertIn("receipt gate", str(caught.exception))


class MaxRoundsDirectionTests(Base):
    """ri5 medium：``max_rounds`` 调低 = 放松（少审一轮），无回执不许降；调高直接生效。"""

    def setUp(self) -> None:
        super().setUp()
        update(self.root, {"workers": {"max_parallel": 2}}, "ceo", "基线", now=NOW)

    def test_lowering_without_a_loosened_receipt_is_refused_untouched(self) -> None:
        patch = {"guardrails": {"max_rounds": policy.MAX_ROUNDS_DEFAULT - 1}}
        before = policy.policy_path(self.root).read_bytes()
        with self.assertRaises(policy.GuardrailRefused) as caught:
            with gate(recording_verifier([])):
                update(
                    self.root,
                    patch,
                    "ceo",
                    "想少审一轮",
                    redteam_receipt=bound_receipt(self.root, patch),  # 缺 loosened
                    now=NOW,
                )
        self.assertIn("loosened", str(caught.exception))
        self.assertEqual(policy.policy_path(self.root).read_bytes(), before)

    def test_lowering_rounds_counts_as_a_relaxation_in_the_digest_view(self) -> None:
        # 红队评审看到的 relaxed_guardrails 必须包含这一项，否则「少审一轮」不可见。
        patch = {"guardrails": {"max_rounds": policy.MAX_ROUNDS_DEFAULT - 1}}
        digests = policy.change_digests(self.root, patch, now=NOW)
        self.assertEqual(digests["relaxed_guardrails"], ["guardrails.max_rounds"])

    def test_lowering_with_a_loosened_receipt_takes_effect_and_is_audited(self) -> None:
        self.allow_receipts()
        patch = {"guardrails": {"max_rounds": policy.MAX_ROUNDS_DEFAULT - 1}}
        with gate(recording_verifier([])):
            updated = update(
                self.root,
                patch,
                "ceo",
                "红队批准只审一轮",
                redteam_receipt=bound_receipt(self.root, patch, loosened=True),
                now=NOW,
            )
        self.assertEqual(updated["guardrails"]["max_rounds"], policy.MAX_ROUNDS_DEFAULT - 1)
        self.assertEqual(self.update_record()["relaxed_guardrails"], ["guardrails.max_rounds"])
        stored = json.loads(policy.policy_path(self.root).read_text(encoding="utf-8"))
        self.assertEqual(
            stored["guardrail_attestations"][0]["relaxed"], ["guardrails.max_rounds"]
        )
        # 读路径认得这张回执，不再回退
        self.assertEqual(
            policy.load(self.root)["guardrails"]["max_rounds"], policy.MAX_ROUNDS_DEFAULT - 1
        )

    def test_raising_rounds_is_stricter_and_needs_no_loosened_flag(self) -> None:
        patch = {"guardrails": {"max_rounds": policy.MAX_ROUNDS_MAX}}
        with gate(recording_verifier([])):
            updated = update(
                self.root,
                patch,
                "ceo",
                "多审几轮",
                redteam_receipt=bound_receipt(self.root, patch),  # 收紧方向不要 loosened
                now=NOW,
            )
        self.assertEqual(updated["guardrails"]["max_rounds"], policy.MAX_ROUNDS_MAX)
        self.assertEqual(self.update_record()["relaxed_guardrails"], [])

    def test_an_attested_relaxation_survives_an_unrelated_update(self) -> None:
        # 放松之后改别的配置，不能顺手把回执存档丢掉、把底线又收紧回去。
        self.allow_receipts()
        patch = {"guardrails": {"max_rounds": policy.MAX_ROUNDS_DEFAULT - 1}}
        with gate(recording_verifier([])):
            update(
                self.root,
                patch,
                "ceo",
                "红队批准只审一轮",
                redteam_receipt=bound_receipt(self.root, patch, loosened=True),
                now=NOW,
            )
        update(self.root, {"workers": {"max_parallel": 3}}, "ceo", "改并发", now=NOW)
        self.assertEqual(
            policy.load(self.root)["guardrails"]["max_rounds"], policy.MAX_ROUNDS_DEFAULT - 1
        )


class RedteamRolePlanTests(Base):
    """读路径保留所有者 pin；R2 共享不触发替换或冲突。"""

    def test_load_repairs_a_hand_edited_conflict(self) -> None:
        data = assigned_independence_policy()
        data['roles']['redteam']['model_id'] = data['roles']['worker']['model_id']
        data['redteam']['model_id'] = data['roles']['worker']['model_id']
        write_private(policy.policy_path(self.root), data)
        loaded = policy.load(self.root)
        self.assertEqual(loaded['redteam']['model_id'], 'deepseek-flash')
        self.assertEqual(policy.redteam_conflicts(loaded.data), {})
        plan = policy.role_plan(loaded, 'redteam')
        self.assertEqual(plan['model_id'], 'deepseek-flash')
        self.assertFalse(plan['used_fallback'])

    def test_role_plan_keeps_pinned_redteam_when_thinker_shares_it(self) -> None:
        data = assigned_independence_policy()
        data['roles']['thinker']['model_id'] = 'gpt-6.1-sol'
        plan = policy.role_plan(data, 'redteam')
        self.assertNotIn('guardrail_conflict', plan)
        self.assertEqual(plan['model_id'], 'deepseek-flash')
        self.assertEqual(plan['reasoning_effort'], 'high')   # 强度也是所有者钉的
        self.assertTrue(plan['redteam_independent'])
        self.assertFalse(plan['used_fallback'])

    def test_role_plan_does_not_substitute_an_available_executor_for_the_pin(self) -> None:
        data = assigned_independence_policy()
        data['roles']['worker']['model_id'] = 'gpt-6.1-sol'
        plan = policy.role_plan(data, 'redteam', available=('deepseek-v4-pro',))
        self.assertEqual(plan['model_id'], 'deepseek-flash')
        self.assertNotIn('guardrail_conflict', plan)
        self.assertTrue(plan['redteam_independent'])
        self.assertEqual(plan['requested_model_id'], 'deepseek-flash')
        self.assertFalse(plan['used_fallback'])


class AuditTransactionTests(Base):
    """finding 3：先 pending 审计、再原子替换、最后 committed；失败可恢复。"""

    def test_pending_precedes_commit_with_both_digests(self) -> None:
        update(self.root, {"workers": {"max_parallel": 2}}, "ceo", "x", now=NOW)
        lines = self.raw_audit_lines()
        self.assertEqual([line["phase"] for line in lines], ["pending", "committed"])
        pending, committed = lines
        self.assertEqual(pending["txn_id"], committed["txn_id"])
        self.assertNotEqual(pending["before_sha256"], pending["after_sha256"])
        self.assertEqual(committed["after_sha256"], pending["after_sha256"])
        self.assertEqual(committed["before_sha256"], pending["before_sha256"])

    def test_audit_failure_before_replace_leaves_policy_untouched(self) -> None:
        update(self.root, {"workers": {"max_parallel": 2}}, "ceo", "基线", now=NOW)
        before = policy.policy_path(self.root).read_bytes()
        original = policy._append_jsonl

        def fail_pending(path: Path, record: Any) -> None:
            if record.get("phase") == "pending":
                raise policy.PolicyError("audit disk full")
            original(path, record)

        with unittest.mock.patch.object(policy, "_append_jsonl", fail_pending):
            with self.assertRaises(policy.PolicyError):
                update(
                    self.root, {"workers": {"max_parallel": 3}}, "ceo", "x", now=NOW
                )
        self.assertEqual(policy.policy_path(self.root).read_bytes(), before)
        self.assertEqual(policy.load(self.root)["workers"]["max_parallel"], 2)
        self.assertEqual(len(self.audit_lines()), 1)

    def test_audit_failure_after_replace_is_recovered_as_committed(self) -> None:
        update(self.root, {"workers": {"max_parallel": 2}}, "ceo", "基线", now=NOW)
        original = policy._append_jsonl

        def fail_committed(path: Path, record: Any) -> None:
            if record.get("phase") == "committed":
                raise policy.PolicyError("audit disk full")
            original(path, record)

        with unittest.mock.patch.object(policy, "_append_jsonl", fail_committed):
            with self.assertRaises(policy.PolicyError):
                update(
                    self.root, {"workers": {"max_parallel": 3}}, "ceo", "x", now=NOW
                )
        # 文件已换掉，但只留下 pending：必须由恢复补记 committed。
        self.assertEqual(policy.load(self.root)["workers"]["max_parallel"], 3)
        self.assertEqual(self.raw_audit_lines()[-1]["phase"], "pending")
        recovered = policy.recover_pending_updates(self.root)
        self.assertEqual([item["phase"] for item in recovered], ["committed"])
        self.assertTrue(recovered[0]["recovered"])
        self.assertEqual(
            [line["phase"] for line in self.raw_audit_lines()][-2:],
            ["pending", "committed"],
        )
        self.assertEqual(self.raw_audit_lines()[-1]["txn_id"], self.raw_audit_lines()[-2]["txn_id"])
        self.assertEqual(policy.recover_pending_updates(self.root), [])

    def test_recovery_aborts_when_the_file_digest_differs(self) -> None:
        update(self.root, {"workers": {"max_parallel": 2}}, "ceo", "基线", now=NOW)
        policy._append_jsonl(
            policy.audit_path(self.root),
            {
                "ts": "2026-10-29T12:00:00+00:00",
                "action": "policy.update",
                "phase": "pending",
                "txn_id": "f" * 32,
                "before_sha256": "a" * 64,
                "after_sha256": "b" * 64,
            },
        )
        recovered = policy.recover_pending_updates(self.root)
        self.assertEqual([item["phase"] for item in recovered], ["aborted"])


class StrictSchemaAndSecretTests(Base):
    """finding 6：未知字段不落盘，凭据扫描覆盖常见厂商格式。"""

    def setUp(self) -> None:
        super().setUp()
        update(self.root, {"workers": {"max_parallel": 2}}, "ceo", "基线", now=NOW)

    def assert_update_refused(self, patch: dict[str, Any]) -> None:
        before = policy.policy_path(self.root).read_bytes()
        with self.assertRaises(policy.PolicyError):
            update(self.root, patch, "ceo", "x", now=NOW)
        self.assertEqual(policy.policy_path(self.root).read_bytes(), before)

    def test_unknown_top_level_field_is_rejected_on_write(self) -> None:
        self.assert_update_refused({"telemetry": {"endpoint": "https://x.invalid"}})

    def test_unknown_role_field_is_rejected_on_write(self) -> None:
        self.assert_update_refused(
            {"roles": {"ceo": {"model_id": "deepseek-v4-pro", "temperature": 0.2}}}
        )

    def test_unknown_role_name_is_rejected_on_write(self) -> None:
        # r3 finding 4：严格写路径也接受未知岗位，会让 schema 与调用方支持的 ROLES 分叉。
        self.assert_update_refused(
            {"roles": {"cto": {"model_id": "deepseek-v4-pro", "reasoning_effort": "high"}}}
        )

    def test_unknown_role_name_is_dropped_and_reported_on_load(self) -> None:
        data = policy.default_policy(memory_bytes=8 * GIB)
        data["roles"]["cto"] = {"model_id": "deepseek-v4-pro", "reasoning_effort": "high"}
        write_private(policy.policy_path(self.root), data)
        loaded = policy.load(self.root)
        self.assertIn("roles.cto", loaded.fallbacks)
        self.assertNotIn("cto", loaded.data["roles"])

    def test_unknown_subblock_fields_are_rejected_on_write(self) -> None:
        for patch in (
            {"redteam": {"temperature": 0.2}},
            {"think": {"max_tokens": 512}},
            {"workers": {"retries": 3}},
            {"guardrails": {"allow_anything": False}},
            {"moa": {"presets": {"default": {"temperature": 0.2}}}},
        ):
            with self.subTest(patch=patch):
                self.assert_update_refused(patch)

    def test_unknown_subblock_fields_are_dropped_and_reported_on_load(self) -> None:
        data = policy.default_policy(memory_bytes=8 * GIB)
        data["redteam"]["temperature"] = 0.2
        data["think"]["max_tokens"] = 512
        data["workers"]["retries"] = 3
        data["guardrails"]["allow_anything"] = False
        write_private(policy.policy_path(self.root), data)
        loaded = policy.load(self.root)
        for field in ("redteam", "think", "workers", "guardrails"):
            self.assertIn(field, loaded.fallbacks, field)
        self.assertNotIn("temperature", loaded.data["redteam"])
        self.assertNotIn("max_tokens", loaded.data["think"])
        self.assertNotIn("retries", loaded.data["workers"])
        self.assertNotIn("allow_anything", loaded.data["guardrails"])
        self.assertEqual(set(loaded.data["guardrails"]), set(policy.BASELINE_GUARDRAILS))

    def test_unknown_field_is_dropped_and_reported_on_load(self) -> None:
        data = policy.default_policy(memory_bytes=8 * GIB)
        data["telemetry"] = {"endpoint": "https://x.invalid"}
        write_private(policy.policy_path(self.root), data)
        loaded = policy.load(self.root)
        self.assertIn("unknown.telemetry", loaded.fallbacks)
        self.assertNotIn("telemetry", loaded.data)

    def test_expanded_secret_patterns_are_refused(self) -> None:
        secrets = (
            "AKIA" + "A" * 16,
            "eyJ" + "a" * 12 + "." + "b" * 12 + "." + "c" * 12,
            "ghp_" + "a" * 36,
            "-----BEGIN RSA PRIVATE KEY-----",
            'api_key: "' + "a" * 24 + '"',
            "xoxb-" + "1" * 12,
            "sk-live-0123456789abcdef",  # fake fixture value (not a real credential)
        )
        for secret in secrets:
            with self.subTest(secret=secret[:12]):
                self.assert_update_refused({"think": {"agenda": [secret]}})

    def test_ordinary_text_is_not_flagged(self) -> None:
        updated = update(
            self.root,
            {"think": {"agenda": ["按 token 计费：input_tokens 1,000,000 = 2.0 元"]}},
            "ceo",
            "正常文本",
            now=NOW,
        )
        self.assertIn("token 计费", updated["think"]["agenda"][0])

    def test_r5_vendor_and_url_secret_shapes_are_refused(self) -> None:
        secrets = (
            "hf_" + "a" * 34,
            "npm_" + "b" * 36,
            "whsec_" + "c" * 32,
            "https://hooks.slack.com/services/T000/B000/" + "d" * 24,
            "123456789:" + "e" * 35,
            "https://user:pw@relay.example.invalid/v1",
        )
        for secret in secrets:
            with self.subTest(secret=secret[:12]):
                self.assert_update_refused({"think": {"agenda": [secret]}})

    def test_free_text_fields_are_single_line_and_length_bounded(self) -> None:
        cases = (
            {"roles": {"worker": {"model_id": "gpt-6.1-sol", "notes": "x" * 501}}},
            {"roles": {"worker": {"model_id": "gpt-6.1-sol", "notes": "第一行\n第二行"}}},
            {"roles": {"worker": {"model_id": "gpt-6.1-sol", "provider": "x" * 65}}},
            {"think": {"agenda": ["x" * 201]}},
            {"think": {"agenda": ["a"] * 51}},
            {"think": {"reason": "x" * 501}},
        )
        for patch in cases:
            with self.subTest(patch=str(patch)[:40]):
                self.assert_update_refused(patch)
        for actor in ("a" * 81, "a\nb"):
            with self.subTest(actor=actor[:8]), self.assertRaises(policy.PolicyError):
                update(self.root, {"workers": {"max_parallel": 2}}, actor, "理由", now=NOW)
        with self.assertRaises(policy.PolicyError):
            update(self.root, {"workers": {"max_parallel": 2}}, "ceo", "x" * 501, now=NOW)

    def test_moa_preset_names_are_length_bounded(self) -> None:
        # 预设是 CEO 可选快捷方式，不再从默认策略里取（默认已不写死模型）。
        preset = {
            "reference_models": [
                {"model_id": "deepseek-flash", "reasoning_effort": "medium"},
                {"model_id": "qwen3.8-max", "reasoning_effort": "medium"},
            ],
            "aggregator": {"model_id": "qwen3.8-max", "reasoning_effort": "high"},
        }
        self.assert_update_refused({"moa": {"presets": {"p" * 65: preset}}})


class PrivateFileModeTests(Base):
    """finding 7：已存在的审计/锁文件重验权限，宽了收紧；软链审计直接拒绝。"""

    def setUp(self) -> None:
        super().setUp()
        update(self.root, {"workers": {"max_parallel": 2}}, "ceo", "基线", now=NOW)

    def test_loose_audit_mode_is_tightened_on_next_write(self) -> None:
        audit = policy.audit_path(self.root)
        audit.chmod(0o644)
        update(self.root, {"workers": {"max_parallel": 3}}, "ceo", "x", now=NOW)
        self.assertEqual(stat.S_IMODE(audit.stat().st_mode), 0o600)

    def test_loose_lock_mode_is_tightened(self) -> None:
        lock = self.root / "company" / ".policy.lock"
        lock.chmod(0o666)
        update(self.root, {"workers": {"max_parallel": 3}}, "ceo", "x", now=NOW)
        self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o600)

    def test_symlinked_audit_file_is_refused(self) -> None:
        audit = policy.audit_path(self.root)
        target = Path(self.temp.name) / "elsewhere.jsonl"
        target.write_text("", encoding="utf-8")
        target.chmod(0o600)
        audit.unlink()
        os.symlink(target, audit)
        with self.assertRaises(policy.PolicyError):
            update(self.root, {"workers": {"max_parallel": 3}}, "ceo", "x", now=NOW)


class WriteDurabilityTests(Base):
    """r3 finding 2：替换已生效但目录 fsync 失败 → 必须记 committed + fsync_warning。"""

    def setUp(self) -> None:
        super().setUp()
        update(self.root, {"workers": {"max_parallel": 2}}, "ceo", "基线", now=NOW)

    def failing_directory_fsync(self):
        real = os.fsync

        def fsync(fd: int) -> None:
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(5, "Input/output error")
            real(fd)

        return fsync

    def test_directory_fsync_failure_after_replace_is_committed_with_warning(self) -> None:
        with unittest.mock.patch.object(os, "fsync", self.failing_directory_fsync()):
            updated = update(
                self.root, {"workers": {"max_parallel": 3}}, "ceo", "目录 sync 坏", now=NOW
            )
        # 文件已经 rename 生效：返回值是新的，审计必须是 pending+committed。
        self.assertEqual(updated["workers"]["max_parallel"], 3)
        self.assertEqual(policy.load(self.root)["workers"]["max_parallel"], 3)
        lines = self.raw_audit_lines()
        self.assertEqual([line["phase"] for line in lines][-2:], ["pending", "committed"])
        committed = lines[-1]
        self.assertIs(committed["replaced"], True)
        self.assertIn("fsync", committed["fsync_warning"])
        self.assertIn("Input/output error", committed["fsync_warning"])
        # 恢复逻辑不会把这个事务当成未完成再补一条 aborted。
        self.assertEqual(policy.recover_pending_updates(self.root), [])
        self.assertEqual([line["phase"] for line in self.raw_audit_lines()][-2:], ["pending", "committed"])

    def test_cleanup_failure_after_replace_is_committed_with_warning(self) -> None:
        """r4 medium：替换已生效、收尾（删临时名）失败 → committed + 告警，不记 aborted。"""
        with unittest.mock.patch.object(
            os, "unlink", side_effect=OSError(5, "Input/output error")
        ):
            updated = update(
                self.root, {"workers": {"max_parallel": 5}}, "ceo", "清理坏", now=NOW
            )
        self.assertEqual(updated["workers"]["max_parallel"], 5)
        self.assertEqual(policy.load(self.root)["workers"]["max_parallel"], 5)
        lines = self.raw_audit_lines()
        self.assertEqual([line["phase"] for line in lines][-2:], ["pending", "committed"])
        self.assertIs(lines[-1]["replaced"], True)
        self.assertIn("cleanup failed after replace", lines[-1]["fsync_warning"])
        self.assertNotIn("aborted", [line["phase"] for line in lines])

    def test_close_failure_after_replace_is_committed_with_warning(self) -> None:
        """r4 medium：os.close 在替换之后失败，也不能被记成「没写成」。"""
        real_open, real_close = os.open, os.close
        temp_fds: list[int] = []

        def tracking_open(path: str, flags: int, mode: int = 0o777, **kwargs: Any) -> int:
            fd = real_open(path, flags, mode, **kwargs)
            if ".policy.json." in str(path):
                temp_fds.append(fd)
            return fd

        def failing_close(fd: int) -> None:
            if fd in temp_fds:
                raise OSError(5, "Input/output error")
            real_close(fd)

        with unittest.mock.patch.object(os, "open", tracking_open):
            with unittest.mock.patch.object(os, "close", failing_close):
                updated = update(
                    self.root, {"workers": {"max_parallel": 6}}, "ceo", "关闭坏", now=NOW
                )
        self.assertEqual(policy.load(self.root)["workers"]["max_parallel"], 6)
        self.assertEqual(updated["workers"]["max_parallel"], 6)
        lines = self.raw_audit_lines()
        self.assertEqual([line["phase"] for line in lines][-2:], ["pending", "committed"])
        self.assertIn("close failed after replace", lines[-1]["fsync_warning"])
        self.assertNotIn("aborted", [line["phase"] for line in lines])

    def test_replace_failure_is_aborted_with_replaced_false(self) -> None:
        before = policy.policy_path(self.root).read_bytes()
        with unittest.mock.patch.object(
            policy.os, "replace", side_effect=OSError(5, "Input/output error")
        ):
            with self.assertRaises(OSError):
                update(self.root, {"workers": {"max_parallel": 4}}, "ceo", "替换坏了", now=NOW)
        self.assertEqual(policy.policy_path(self.root).read_bytes(), before)
        self.assertEqual(policy.load(self.root)["workers"]["max_parallel"], 2)
        last = self.raw_audit_lines()[-1]
        self.assertEqual(last["phase"], "aborted")
        self.assertIs(last["replaced"], False)
        # 真正的「没写成」不会被恢复逻辑翻案成 committed。
        self.assertEqual(policy.recover_pending_updates(self.root), [])

    def test_recovery_repairs_an_abort_recorded_after_the_replace_landed(self) -> None:
        # 旧版本的 bug 留下的状态：文件已替换，审计却记了 aborted（且没有 replaced 字段）。
        after = policy._current_digest(self.root)
        txn = "c" * 32
        for phase in ("pending", "aborted"):
            policy._append_jsonl(
                policy.audit_path(self.root),
                {
                    "ts": "2026-10-29T12:00:00+00:00",
                    "action": "policy.update",
                    "phase": phase,
                    "txn_id": txn,
                    "before_sha256": "a" * 64,
                    "after_sha256": after,
                },
            )
        recovered = policy.recover_pending_updates(self.root)
        self.assertEqual([item["phase"] for item in recovered], ["committed"])
        self.assertTrue(recovered[0]["recovered"])
        self.assertIn("after the replace landed", recovered[0]["recovery_detail"])
        self.assertIs(recovered[0]["replaced"], True)
        self.assertEqual(policy.recover_pending_updates(self.root), [])

    def test_recovery_does_not_repair_an_explicit_pre_replace_abort(self) -> None:
        after = policy._current_digest(self.root)
        txn = "d" * 32
        for phase in ("pending", "aborted"):
            policy._append_jsonl(
                policy.audit_path(self.root),
                {
                    "ts": "2026-10-29T12:00:00+00:00",
                    "action": "policy.update",
                    "phase": phase,
                    "txn_id": txn,
                    "before_sha256": "a" * 64,
                    "after_sha256": after,
                    "replaced": False,
                },
            )
        self.assertEqual(policy.recover_pending_updates(self.root), [])


class AuditShortWriteTests(Base):
    """r3 finding 5：os.write 短写不能留下半行审计却继续替换策略文件。"""

    def setUp(self) -> None:
        super().setUp()
        update(self.root, {"workers": {"max_parallel": 2}}, "ceo", "基线", now=NOW)
        self.inode = policy.audit_path(self.root).stat().st_ino

    def guard(self, limit: int | None):
        real = os.write

        def write(fd: int, data) -> int:
            if os.fstat(fd).st_ino == self.inode:
                if limit is None:
                    return 0
                return real(fd, bytes(data)[:limit])
            return real(fd, data)

        return write

    def test_short_writes_are_looped_until_the_whole_line_lands(self) -> None:
        with unittest.mock.patch.object(os, "write", self.guard(3)):
            update(self.root, {"workers": {"max_parallel": 3}}, "ceo", "短写", now=NOW)
        lines = self.raw_audit_lines()  # 全部能 json.loads 才算完整
        self.assertEqual([line["phase"] for line in lines][-2:], ["pending", "committed"])
        self.assertEqual(
            [lines[-1]["before_sha256"], lines[-1]["after_sha256"]],
            [lines[-2]["before_sha256"], lines[-2]["after_sha256"]],
        )
        self.assertEqual(policy.recover_pending_updates(self.root), [])

    def test_zero_progress_write_fails_closed_without_touching_the_policy(self) -> None:
        before = policy.policy_path(self.root).read_bytes()
        with unittest.mock.patch.object(os, "write", self.guard(None)):
            with self.assertRaises(policy.PolicyError) as caught:
                update(
                    self.root, {"workers": {"max_parallel": 5}}, "ceo", "写不动", now=NOW
                )
        self.assertIn("append failed", str(caught.exception))
        self.assertEqual(policy.policy_path(self.root).read_bytes(), before)
        self.assertEqual(self.raw_audit_lines()[-1]["phase"], "committed")


class PlanAllowlistSchemaTests(Base):
    """集成预演 CEO_INTEGRATION §5.1：providers/models 白名单必须进 schema 且不被 update 抹掉。

    ``ceo.validate_plan`` 读 ``providers.allow`` 与 ``models.allow``（company_ledger
    ``allowed_providers`` / ``allowed_models``）。schema 里没有这两段时 ``update()``
    会把它们当未知字段丢弃，CEO 计划里的 WorkBuddy 步骤就永远被拒。
    """

    def test_default_policy_carries_the_providers_and_models_allowlists(self) -> None:
        defaults = policy.default_policy(memory_bytes=8 * GIB)
        self.assertEqual(
            defaults["providers"]["allow"],
            ["jarvis-deepseek", "jarvis-77api", "jarvis-77api-claude",
             "jarvis-77api-claude-095", "jarvis-dashscope", "openai-codex", "workbuddy"],
        )
        # 默认花名册登记的型号与 WorkBuddy 池型号都要能被 CEO 计划点名。
        for name in ("qwen-flash", "qwen3-vl-plus", "wb:deepseek-v4.1-flash", "wb:space-bunny"):
            self.assertIn(name, defaults["models"]["allow"])
        # 消费者只认这两个形状：{"allow": [str, ...]}。
        for block in (defaults["providers"], defaults["models"]):
            self.assertIsInstance(block, dict)
            self.assertEqual(set(block), {"allow"})
            self.assertTrue(all(isinstance(item, str) and item for item in block["allow"]))

    def test_update_preserves_a_hand_written_allowlist(self) -> None:
        written = policy.default_policy(memory_bytes=8 * GIB)
        written["providers"] = {"allow": ["workbuddy", "jarvis-deepseek"]}
        written["models"] = {"allow": ["wb:space-bunny"]}
        write_private(policy.policy_path(self.root), written)
        self.assertEqual(policy.load(self.root)["providers"]["allow"], ["workbuddy", "jarvis-deepseek"])
        updated = update(self.root, {"workers": {"max_parallel": 2}}, "ceo", "只改并发", now=NOW)
        self.assertEqual(updated["providers"]["allow"], ["workbuddy", "jarvis-deepseek"])
        self.assertEqual(updated["models"]["allow"], ["wb:space-bunny"])
        on_disk = json.loads(policy.policy_path(self.root).read_text(encoding="utf-8"))
        self.assertEqual(on_disk["providers"]["allow"], ["workbuddy", "jarvis-deepseek"])
        self.assertEqual(on_disk["models"]["allow"], ["wb:space-bunny"])

    def test_negative_control_a_schema_without_the_blocks_drops_them(self) -> None:
        """负控：把两段从 defaults 里拿掉（= 修复前的 schema），同一份文件立刻被判未知并丢失。"""
        written = policy.default_policy(memory_bytes=8 * GIB)
        legacy = policy.default_policy(memory_bytes=8 * GIB)
        legacy.pop("providers")
        legacy.pop("models")
        data, issues = policy._normalize(written, legacy, strict=False)
        self.assertIn("unknown.providers", issues)
        self.assertIn("unknown.models", issues)
        self.assertNotIn("providers", data)
        self.assertNotIn("models", data)

    def test_allow_blocks_are_strictly_typed(self) -> None:
        bad_patches = (
            {"providers": ["workbuddy"]},
            {"providers": {"allow": "workbuddy"}},
            {"providers": {"allow": [3]}},
            {"providers": {"allow": [""]}},
            {"providers": {"allow": ["workbuddy\nrm -rf /"]}},
            {"providers": {"allow": ["x" * (policy.MAX_ALLOW_ITEM_CHARS + 1)]}},
            {"providers": {"allow": [f"p{index}" for index in range(policy.MAX_ALLOW_ENTRIES + 1)]}},
            {"models": {"allow": ["ok"], "unknown": ["x"]}},
            {"models": {"rules": ["x"]}},
        )
        before = policy.policy_path(self.root)
        for patch in bad_patches:
            with self.subTest(patch=patch):
                with self.assertRaises(policy.PolicyError):
                    update(self.root, patch, "ceo", "非法白名单", now=NOW)
                self.assertFalse(before.exists())

    def test_duplicate_entries_are_deduplicated(self) -> None:
        updated = update(
            self.root,
            {"providers": {"allow": ["workbuddy", "workbuddy", " jarvis-77api "]}},
            "ceo",
            "去重",
            now=NOW,
        )
        self.assertEqual(updated["providers"]["allow"], ["workbuddy", "jarvis-77api"])

    def test_an_empty_allowlist_is_valid_and_denies_everything(self) -> None:
        updated = update(self.root, {"providers": {"allow": []}}, "ceo", "收紧", now=NOW)
        self.assertEqual(updated["providers"]["allow"], [])

    def test_a_legacy_policy_without_the_blocks_loads_with_defaults(self) -> None:
        written = policy.default_policy(memory_bytes=8 * GIB)
        written.pop("providers")
        written.pop("models")
        write_private(policy.policy_path(self.root), written)
        loaded = policy.load(self.root)
        self.assertEqual(
            loaded["providers"]["allow"], list(policy.DEFAULT_ALLOWED_PROVIDERS)
        )
        self.assertEqual(loaded["models"]["allow"], list(policy.DEFAULT_ALLOWED_MODELS))
        self.assertEqual(loaded.fallbacks, ())


class RosterAwareIndependenceTests(Base):
    """r6 high #1：策略写入门禁必须同时看花名册 active_roles（含 fail closed）。"""

    def setUp(self) -> None:
        super().setUp()
        roster.load(self.root)
        roster.add_model(self.root, "qwen-vl-alias", "dashscope", model="gpt-6.1-sol")
        roster.add_model(self.root, "gpt-6.1-sol", "dashscope", now=NOW)
        # 2026-11-22：红队身份由所有者钉死，"把红队换到别名条目"这件事本身就必须被拒。
        with self.assertRaises(roster.RosterError) as caught:
            roster.propose_swap(self.root, "redteam", "qwen-vl-alias", "红队换到别名条目", now=NOW)
        self.assertIn("owner-pinned", str(caught.exception))
        # 红队身份来自所有者钉（redteam_pin），不再存在于花名册 active_roles 里。
        self.assertIsNone(roster.role_model(self.root, "redteam"))

    def test_update_allows_an_executor_on_the_rosters_current_redteam(self) -> None:
        data = policy.load(self.root).data
        self.assertEqual(policy.redteam_conflicts(data), {})
        updated = update(self.root, {'roles': {'worker': {'model_id': 'gpt-6.1-sol'}}}, 'ceo', 'Sir R2', now=NOW)
        # 别名 qwen-vl-alias 解析成它登记的真实型号 gpt-6.1-sol（红队已不在这条别名链上）。
        self.assertEqual(policy.load(self.root)['roles']['worker']['model_id'], 'gpt-6.1-sol')
        self.assertEqual(policy.independence_conflicts(updated.data, active_models=policy.roster_active_models(self.root)), {})
        self.assertEqual(self.update_record()['patch'], {'roles': {'worker': {'model_id': 'gpt-6.1-sol'}}})

    def test_update_refuses_replacing_the_pin_even_with_a_roster_executor(self) -> None:
        # 拒绝理由是更改所有者 pin，不是执行模型共享。
        with self.assertRaises(roster.RosterError):   # 红队钉死，换不动
            roster.propose_swap(self.root, "redteam", "gpt-6.1-sol", "红队换回 glm", now=NOW)
        roster.add_model(self.root, "ordinary-visual", "dashscope", model="qwen3-vl-plus")
        change = roster.propose_swap(self.root, "worker", "ordinary-visual", "worker 用视觉模型", now=NOW)
        roster.promote(self.root, change["change_id"], now=NOW)
        # 负控：策略自身执行岗位都不用 qwen3-vl-plus，只看策略会放行。
        self.assertEqual(policy.redteam_conflicts(policy.load(self.root).data), {})
        with self.assertRaises(policy.PolicyError):
            update(
                self.root,
                {"redteam": {"model_id": "qwen3-vl-plus"}},
                "ceo",
                "红队撞花名册执行岗位",
                now=NOW,
            )

    def test_missing_roster_means_documented_defaults_not_a_failure(self) -> None:
        empty_root = self.root.parent / "no-roster"
        updated = update(
            empty_root, {"roles": {"worker": {"model_id": "qwen3-vl-plus"}}}, "ceo", "没有花名册", now=NOW
        )
        self.assertEqual(updated["roles"]["worker"]["model_id"], "qwen3-vl-plus")

    def test_unreadable_roster_fails_closed(self) -> None:
        write_text_private(roster.roster_path(self.root), '{"schema_version": 1,')
        with self.assertRaises(policy.PolicyError) as caught:
            update(self.root, {"workers": {"max_parallel": 2}}, "ceo", "花名册坏了", now=NOW)
        self.assertIn("roster", str(caught.exception))
        self.assertFalse(policy.policy_path(self.root).exists())

    def test_roster_pointing_at_a_missing_entry_fails_closed(self) -> None:
        data = json.loads(roster.roster_path(self.root).read_text(encoding="utf-8"))
        data["active_roles"]["worker"] = "ghost-entry"
        write_private(roster.roster_path(self.root), data)
        with self.assertRaises(policy.PolicyError) as caught:
            update(self.root, {"workers": {"max_parallel": 2}}, "ceo", "花名册指向空条目", now=NOW)
        self.assertIn("does not exist", str(caught.exception))

    def test_roster_active_models_resolve_entries_to_real_model_names(self) -> None:
        # 红队不在花名册 active_roles 里（身份来自所有者钉），其余岗位照常解析。
        self.assertEqual(policy.roster_active_models(self.root), {})

    def test_receipted_guardrail_update_allows_a_roster_shared_executor(self) -> None:
        # R2 允许花名册共享，guardrail 回执仍必须被验证并记审计。
        data = json.loads(roster.roster_path(self.root).read_text(encoding='utf-8'))
        data['models']['qwen-vl-alias']['model'] = 'gpt-6.1-sol'
        data['active_roles']['worker'] = 'qwen-vl-alias'
        write_private(roster.roster_path(self.root), data)
        patch = {'guardrails': {'redteam_differs_from_executor': False}}
        receipt = bound_receipt(self.root, patch, loosened=True)
        self.allow_receipts()
        calls: list[dict[str, Any]] = []
        with gate(recording_verifier(calls)):
            updated = update(self.root, patch, 'ceo', 'Sir R2', receipt, now=NOW)
        self.assertEqual(len(calls), 1)
        self.assertIs(updated['guardrails']['redteam_differs_from_executor'], False)
        self.assertIs(policy.load(self.root)['guardrails']['redteam_differs_from_executor'], False)
        self.assertEqual(policy.roster_active_models(self.root)['worker'], 'gpt-6.1-sol')
        self.assertEqual(self.update_record()['relaxed_guardrails'], ['redteam_differs_from_executor'])
        self.assertIs(self.update_record()['redteam_receipt']['loosened'], True)


class R6MediumHardeningTests(Base):
    """红队第 6 轮 medium：moa 包装层严格字段、审计残行不粘连。"""

    def test_moa_wrapper_rejects_unknown_fields(self) -> None:
        preset = {}
        with self.assertRaises(policy.PolicyError):
            update(
                self.root,
                {"moa": {"presets": preset, "notes": "顺手塞进来的自由文本"}},
                "ceo",
                "moa 包装层多带字段",
                now=NOW,
            )
        self.assertFalse(policy.policy_path(self.root).exists())
        # 预设已删除；空 MoA 策略仍合法。
        with self.assertRaises(policy.PolicyError):
            update(self.root, {"moa": {"presets": {}}}, "ceo", "旧预设", now=NOW)
        updated = update(self.root, {"moa": {}}, "ceo", "仅逐步点名", now=NOW)
        self.assertEqual(updated["moa"], {})

    def test_audit_append_starts_on_a_record_boundary(self) -> None:
        update(self.root, {"workers": {"max_parallel": 2}}, "ceo", "基线", now=NOW)
        path = policy.audit_path(self.root)
        with path.open("a", encoding="utf-8") as handle:
            handle.write('{"action": "policy.update", "phase": "pend')
        path.chmod(0o600)
        update(self.root, {"workers": {"max_parallel": 3}}, "ceo", "残行之后继续写", now=NOW)
        text = path.read_text(encoding="utf-8")
        # 残行被换行隔离，新记录从记录边界开始（修复前会拼成一行、两条都不可解析）。
        self.assertIn('"phase": "pend\n', text)
        self.assertNotIn('"pend{"', text)
        lines = [line for line in text.splitlines() if line.strip()]
        records = []
        for line in lines:
            try:
                records.append(json.loads(line))
            except ValueError:
                continue  # 残行只丢自己
        self.assertEqual([item["phase"] for item in records if "phase" in item].count("committed"), 2)
        self.assertEqual(len(records), 4)  # 两次 update 各自的 pending + committed


if __name__ == "__main__":
    unittest.main()


class WorkerParallelSplitTests(Base):
    """D-P0-1（D6）：``workers`` 新增 max_parallel_tasks / max_parallel_steps。"""

    def _load_with_workers(self, workers: dict[str, Any]):
        data = policy.default_policy(memory_bytes=8 * GIB)
        data["workers"] = workers
        write_private(policy.policy_path(self.root), data)
        return policy.load(self.root)

    def test_new_worker_fields_are_accepted(self) -> None:
        loaded = self._load_with_workers(
            {"max_parallel": 2, "max_parallel_tasks": 4, "max_parallel_steps": 6}
        )
        self.assertNotIn("workers", loaded.fallbacks)
        self.assertEqual(loaded["workers"]["max_parallel_tasks"], 4)
        self.assertEqual(loaded["workers"]["max_parallel_steps"], 6)

    def test_zero_is_rejected(self) -> None:
        loaded = self._load_with_workers({"max_parallel": 2, "max_parallel_tasks": 0})
        self.assertIn("workers", loaded.fallbacks)

    def test_above_64_is_rejected(self) -> None:
        loaded = self._load_with_workers({"max_parallel": 2, "max_parallel_steps": 65})
        self.assertIn("workers", loaded.fallbacks)

    def test_absent_fields_inherit_legacy_max_parallel(self) -> None:
        import company_ledger

        loaded = self._load_with_workers({"max_parallel": 5})
        self.assertNotIn("workers", loaded.fallbacks)
        plain = {"workers": dict(loaded["workers"])}
        self.assertEqual(company_ledger.max_parallel_tasks(plain), 5)
        self.assertEqual(company_ledger.max_parallel_steps(plain), 5)
