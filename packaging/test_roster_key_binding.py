"""红队 high #2：花名册的 ``key_file`` 不能把任意文件当密钥发往任意主机。

生产「密钥文件 → 主机」绑定表与密钥目录是**代码常量**（``KEY_FILE_HOSTS`` /
``KEY_DIRS``），花名册、策略和调用方都扩展不了它们。本文件的用例使用未打补丁
的生产表；测试自己建临时密钥目录，再通过同一个进程内的 ``KEY_DIRS`` 追加，
断言的是表内容本身与读取闸（realpath、符号链接、属主、权限、单行密钥）。

每个拒绝用例都额外断言：异常文本里不出现密钥内容（错误只带原因码）。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import model_roster as roster
from evidence_support import private_scratch_base

SECRET = "sk-live-" + "z" * 28


class KeyBindingBase(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = private_scratch_base()
        self.tmp = tempfile.TemporaryDirectory(dir=self.scratch)
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.keys = self.base / "keys"
        self.keys.mkdir()
        self.root = self.base / "data"
        patcher = unittest.mock.patch.object(
            roster, "KEY_DIRS", (*roster.KEY_DIRS, self.keys)
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_key(self, name: str, text: str = SECRET, mode: int = 0o600) -> Path:
        path = self.keys / name
        path.write_text(text, encoding="utf-8")
        path.chmod(mode)
        return path

    def assert_no_secret(self, exc: BaseException) -> None:
        text = str(exc)
        self.assertNotIn(SECRET, text)
        self.assertNotIn(SECRET[:16], text)


class RegistrationBindingTests(KeyBindingBase):
    """注册阶段：任意文件 × 任意主机的组合一律拒绝，而且不读文件。"""

    def test_api_key_cannot_be_paired_with_an_unrelated_host(self) -> None:
        key = self.write_key("api.key")
        reads: list[str] = []
        real_read = Path.read_text

        def spy(path_self, *args, **kwargs):
            reads.append(str(path_self))
            return real_read(path_self, *args, **kwargs)

        with unittest.mock.patch.object(Path, "read_text", spy):
            with self.assertRaises(roster.RosterError) as caught:
                roster.add_relay(
                    self.root, "evil", "https://evil.example", str(key)
                )
        self.assertIn("bound to 77api.top", str(caught.exception))
        self.assert_no_secret(caught.exception)
        # 拒绝发生在校验阶段：该 key 文件一次都没被读过，花名册也没落盘。
        self.assertNotIn(str(key), reads)
        self.assertFalse(roster.roster_path(self.root).exists())

    def test_model_entry_cannot_override_the_host_of_a_relay_key(self) -> None:
        """即使中转本身合法，条目级 base_url 也不能把同一个 key 带到别的站。"""
        with self.assertRaises(roster.RosterError) as caught:
            roster.add_relay(
                self.root,
                "77api-claude",
                "https://77api.top",
                str(self.write_key("77api-claude.key")),
                api_mode="anthropic_messages",
                models=[
                    {
                        "id": "claude-opus-5-5",
                        "base_url": "https://evil.example",
                    }
                ],
            )
        self.assertIn("bound to 77api.top", str(caught.exception))
        self.assertFalse(roster.roster_path(self.root).exists())

    def test_key_names_outside_the_table_are_refused(self) -> None:
        for name in ("thought.key", "backup.key", "api.key.bak"):
            with self.subTest(name=name), self.assertRaises(roster.RosterError) as caught:
                roster.add_relay(
                    self.root, "x", "https://77api.top", str(self.write_key(name))
                )
            self.assertIn("binding table", str(caught.exception))

    def test_key_file_must_be_https(self) -> None:
        with self.assertRaises(roster.RosterError) as caught:
            roster.add_relay(
                self.root, "x", "http://77api.top", str(self.write_key("api.key"))
            )
        self.assertIn("https", str(caught.exception))

    def test_key_file_must_live_directly_in_a_key_dir(self) -> None:
        nested = self.keys / "nested"
        nested.mkdir()
        path = nested / "api.key"
        path.write_text(SECRET, encoding="utf-8")
        path.chmod(0o600)
        with self.assertRaises(roster.RosterError) as caught:
            roster.add_relay(self.root, "x", "https://77api.top", str(path))
        self.assertIn("directly in", str(caught.exception))


class ResolveBindingTests(KeyBindingBase):
    """解析/读取阶段：手改花名册绕不过固定绑定，读取还要过文件安全闸。"""

    def _tampered_roster(self, *, base_url: str, key_file: str) -> None:
        data = roster.default_roster().to_dict()
        data["relays"]["evil"] = {
            "base_url": base_url,
            "key_file": key_file,
            "api_mode": "anthropic_messages",
        }
        data["models"]["evil-model"] = {
            "relay": "evil",
            "base_url": base_url,
            "api_mode": "anthropic_messages",
            "key_file": key_file,
            "model": "claude-opus-5-5",
            "capabilities": ["chat"],
            "price_cny_per_mtok": None,
            "context_length": None,
            "notes": "",
            "source": "",
            "added_at": "",
        }
        path = roster.roster_path(self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        path.chmod(0o600)

    def test_tampered_roster_is_rejected_at_load(self) -> None:
        key = self.write_key("api.key")
        self._tampered_roster(base_url="https://evil.example", key_file=str(key))
        with self.assertRaises(roster.RosterError) as caught:
            roster.load(self.root)
        self.assertIn("bound to 77api.top", str(caught.exception))
        self.assert_no_secret(caught.exception)

    def test_read_route_key_refuses_a_mismatched_pair(self) -> None:
        key = self.write_key("api.key")
        with self.assertRaises(roster.RosterError) as caught:
            roster.read_route_key({"key_file": str(key), "base_url": "https://evil.example"})
        self.assert_no_secret(caught.exception)
        self.assertNotIn(SECRET, str(caught.exception))

    def test_symlinked_key_is_refused(self) -> None:
        outside = self.base / "outside.key"
        outside.write_text(SECRET, encoding="utf-8")
        outside.chmod(0o600)
        link = self.keys / "77api-claude.key"
        link.symlink_to(outside)
        self.assertEqual(roster.key_file_problem(link, "https://77api.top"), "symlink")
        with self.assertRaises(roster.RosterError) as caught:
            roster.read_key_file(link, "https://77api.top")
        self.assertIn("symlink", str(caught.exception))
        self.assert_no_secret(caught.exception)

    def test_broad_permissions_are_refused(self) -> None:
        key = self.write_key("77api-claude.key", mode=0o644)
        self.assertEqual(
            roster.key_file_problem(key, "https://77api.top"), "permissions_too_broad"
        )
        with self.assertRaises(roster.RosterError) as caught:
            roster.read_key_file(key, "https://77api.top")
        self.assert_no_secret(caught.exception)

    def test_owner_mismatch_is_refused(self) -> None:
        key = self.write_key("77api-claude.key")
        with unittest.mock.patch.object(roster.os, "geteuid", return_value=os.geteuid() + 1):
            self.assertEqual(roster.key_file_problem(key, "https://77api.top"), "bad_owner")

    def test_multiline_key_is_refused(self) -> None:
        key = self.write_key("77api-claude.key", text="line-one\n" + SECRET)
        with self.assertRaises(roster.RosterError) as caught:
            roster.read_key_file(key, "https://77api.top")
        self.assertIn("not_a_single_token", str(caught.exception))
        self.assert_no_secret(caught.exception)

    def test_missing_key_is_refused_without_creating_it(self) -> None:
        key = self.keys / "77api-claude.key"
        with self.assertRaises(roster.RosterError):
            roster.read_key_file(key, "https://77api.top")
        self.assertFalse(key.exists())

    def test_binding_positive_control(self) -> None:
        """负控的反面：生产表里合法的一对仍然能读，且只读到去空白的单 token。"""
        key = self.write_key("77api-claude.key", text=f"  {SECRET}\n")
        self.assertEqual(roster.key_file_problem(key, "https://77api.top"), "")
        self.assertEqual(roster.read_key_file(key, "https://77api.top"), SECRET)

    def test_each_production_line_only_reaches_its_own_host(self) -> None:
        cases = [
            ("api.key", "https://77api.top", True),
            ("api.key", "https://api.deepseek.com", False),
            ("77api-gemini.key", "https://77api.top", True),
            ("dashscope.key", "https://dashscope.aliyuncs.com", True),
            ("dashscope.key", "https://77api.top", False),
            ("deepseek-official.key", "https://api.deepseek.com", True),
            ("deepseek-official.key", "https://77api.top", False),
        ]
        for name, url, ok in cases:
            key = self.write_key(name)
            with self.subTest(name=name, url=url):
                if ok:
                    self.assertEqual(roster.read_key_file(key, url), SECRET)
                else:
                    with self.assertRaises(roster.RosterError):
                        roster.read_key_file(key, url)


class InjectionLineConsistencyTests(KeyBindingBase):
    """low #9：0.95 判定统一取「条目与中转的最大值」，两处登记绕过不了。"""

    def test_entry_injection_on_a_clean_relay_is_still_redteam_unsafe(self) -> None:
        key = self.write_key("77api-claude.key")
        roster.add_relay(
            self.root,
            "77api-claude",
            "https://77api.top",
            str(key),
            api_mode="anthropic_messages",
            models=[
                {
                    "id": "claude-opus-5-5",
                    "injection_tokens": 570,
                    "capabilities": ("chat",),
                }
            ],
        )
        available = roster.available_model_ids(self.root, redteam_safe=True)
        self.assertNotIn("claude-opus-5-5", available)
        route = roster.model_route(self.root, "claude-opus-5-5")
        self.assertEqual(route["injection_tokens"], 570)

    def test_relay_injection_covers_an_entry_that_says_zero(self) -> None:
        key = self.write_key("77api-claude-095.key")
        roster.add_relay(
            self.root,
            "77api-claude-095",
            "https://77api.top",
            str(key),
            api_mode="anthropic_messages",
            injection_tokens=570,
            models=[
                {"id": "claude-opus-5-5-095", "injection_tokens": 0, "capabilities": ("chat",)}
            ],
        )
        self.assertEqual(
            roster.available_model_ids(self.root, redteam_safe=True), ()
        )
        self.assertEqual(roster.relay_injection_tokens(self.root, "jarvis-77api-claude-095"), 570)


class LegacyRosterMigrationTests(KeyBindingBase):
    """red team rc2 medium：旧花名册的 key_file 不在绑定表时，整份不许 load 失败。"""

    def _legacy_roster(self) -> dict:
        data = roster.default_roster().to_dict()
        data["relays"]["legacy-relay"] = {
            "base_url": "https://legacy.example",
            "key_file": "/etc/jarvis/legacy-mystery.key",
            "api_mode": "chat_completions",
        }
        data["models"]["legacy-model"] = {
            "relay": "legacy-relay",
            "base_url": "https://legacy.example",
            "api_mode": "chat_completions",
            "key_file": "/etc/jarvis/legacy-mystery.key",
            "model": "legacy-model",
            "capabilities": ["chat"],
            "price_cny_per_mtok": None,
            "context_length": None,
            "notes": "",
            "source": "",
            "added_at": "",
        }
        path = roster.roster_path(self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        path.chmod(0o600)
        return data

    def test_legacy_roster_loads_with_entry_disabled_not_whole_roster(self) -> None:
        self._legacy_roster()
        loaded = roster.load(self.root)
        self.assertEqual(loaded.disabled.get("relay:legacy-relay"), "key_file_not_in_binding_table")
        self.assertEqual(
            loaded.disabled.get("model:legacy-model"), "key_file_not_in_binding_table"
        )
        # 合法线路照常可用；表外线路不可路由。
        self.assertIsNotNone(roster.model_route(self.root, "claude-opus-5-5"))
        self.assertIsNone(roster.model_route(self.root, "legacy-model"))
        self.assertEqual(roster.model_routes(self.root, "legacy-model"), [])
        self.assertIsNone(roster.relay_injection_tokens(self.root, "legacy-relay"))

        # 告警进审计（不是只打日志）。
        records = [
            json.loads(line)
            for line in roster.audit_path(self.root).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        disabled_records = [
            item for item in records if item.get("action") == "roster.entry_disabled"
        ]
        self.assertTrue(disabled_records)
        self.assertIn("relay:legacy-relay", disabled_records[-1]["entries"])

        # 负控：严格解析（注册/写入路径）仍然拒绝表外 key_file。
        path = roster.roster_path(self.root)
        with self.assertRaises(roster.RosterError):
            roster.Roster.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def test_drop_disabled_migrates_the_roster_and_keeps_valid_entries(self) -> None:
        self._legacy_roster()
        dropped = roster.drop_disabled(self.root, reason="migration test")
        self.assertEqual(dropped["relays"], ["legacy-relay"])
        self.assertEqual(dropped["models"], ["legacy-model"])
        after = roster.load(self.root)
        self.assertEqual(after.disabled, {})
        self.assertNotIn("legacy-relay", after.relays)
        self.assertIsNotNone(roster.model_route(self.root, "claude-opus-5-5"))

    def test_new_relay_can_still_be_added_to_a_legacy_roster(self) -> None:
        """迁移前不能因为旧表外条目把写路径也堵死。"""
        self._legacy_roster()
        key = self.write_key("77api-claude.key")
        roster.add_relay(
            self.root,
            "77api-claude",
            "https://77api.top",
            str(key),
            api_mode="anthropic_messages",
            models=[{"id": "claude-opus-5-5", "capabilities": ("chat",)}],
        )
        after = roster.load(self.root)
        self.assertIsNotNone(roster.model_route(self.root, "claude-opus-5-5"))
        self.assertIn("relay:legacy-relay", after.disabled)  # 旧条目仍被跳过、不阻断

    def test_migration_script_drops_disabled_entries(self) -> None:
        import importlib.util
        import sys

        self._legacy_roster()
        script = Path(__file__).resolve().parents[1] / "scripts" / "migrate_roster_key_files.py"
        spec = importlib.util.spec_from_file_location(
            "migrate_roster_key_files_under_test", script
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        self.assertEqual(module.main(["--root", str(self.root), "--drop-disabled", "--json"]), 0)
        after = roster.load(self.root)
        self.assertEqual(after.disabled, {})
        self.assertNotIn("legacy-relay", after.relays)
        self.assertIsNotNone(roster.model_route(self.root, "claude-opus-5-5"))


class DisabledEntryAuditBoundTests(unittest.TestCase):
    """红队 rc3 low：读路径的停用告警不能无限增长；只读调用方可以不写盘。"""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name) / "data"

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _roster_with_disabled_entry(self, n: int) -> None:
        """写一份带 n 个「表外 key_file」条目的花名册，再读回来触发停用检测。

        条目以默认花名册里的真实条目为模板（relay/base_url/api_mode 齐全），只把
        ``key_file`` 换成绑定表之外的名字 —— 停用原因是
        ``key_file_not_in_binding_table``，而不是整份解析失败（旧夹具用了不存在的
        线路名且缺 base_url，测到的是解析报错，不是去重集合的界）。
        """
        roster.load(self.root)
        raw = json.loads(roster.roster_path(self.root).read_text(encoding="utf-8"))
        template = dict(raw["models"]["deepseek-flash"])
        for index in range(n):
            entry = dict(template)
            entry["key_file"] = f"/tmp/legacy-{index}-{n}.key"     # 表外名字 → 停用
            raw["models"][f"legacy-{index}"] = entry
        roster.roster_path(self.root).write_text(json.dumps(raw), encoding="utf-8")

    def test_dedupe_stores_are_bounded_per_roster(self) -> None:
        """两张去重表都按花名册有界（rc3 low 的界不能因为 rc4 拆表而失效）。"""
        roster._DISABLED_AUDITED.clear()
        roster._DISABLED_LOGGED.clear()
        for n in range(1, 6):
            self._roster_with_disabled_entry(n)
            roster.load_existing(self.root)      # 只读入口：每次内容不同 → 一个新日志摘要
            roster.load(self.root)               # 审计入口：一个审计摘要
        key = str(roster.roster_path(self.root))
        self.assertLessEqual(len(roster._DISABLED_LOGGED.get(key, ())), roster._DISABLED_KEEP)
        self.assertLessEqual(len(roster._DISABLED_AUDITED.get(key, ())), roster._DISABLED_KEEP)
        self.assertTrue(roster._DISABLED_LOGGED.get(key))    # 只读入口确实记了日志位
        self.assertTrue(roster._DISABLED_AUDITED.get(key))   # 审计入口确实记了审计位

    def test_readonly_load_does_not_swallow_the_later_audited_load(self) -> None:
        """先只读查询、再初始化加载：审计不能被只读入口的去重位吃掉（rc4 medium）。

        旧实现两张表合一、去重判断在 audit 分支之前：``model_route`` /
        ``key_line_digests`` 这类只读调用先读一次，随后初始化或提交路径用
        ``audit=True`` 加载同一份花名册直接 return，``roster.entry_disabled`` 审计
        永远不会写。
        """
        self._roster_with_disabled_entry(1)
        audit_path = roster.audit_path(self.root)
        if audit_path.exists():
            audit_path.unlink()
        roster._DISABLED_AUDITED.clear()
        roster._DISABLED_LOGGED.clear()

        # 只读查询（也是 CEO 的 key_line_digests 走的那条）
        listed = roster.key_line_digests(self.root)
        self.assertIsNotNone(listed)
        loaded = roster.load_existing(self.root)
        assert loaded is not None
        self.assertTrue(loaded.disabled)
        self.assertFalse(audit_path.exists())        # 只读入口没有写副作用

        # 初始化/提交路径：同一份花名册，审计必须真的写下来
        roster.load(self.root)
        self.assertTrue(audit_path.exists())
        records = [
            json.loads(line)
            for line in audit_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        disabled_records = [
            item for item in records if item.get("action") == "roster.entry_disabled"
        ]
        self.assertTrue(disabled_records)
        self.assertIn("model:legacy-0", disabled_records[-1]["entries"])

    def test_audit_false_only_logs(self) -> None:
        """audit=False：只打日志，不写审计文件（只读进程不该产生写副作用）。"""
        self._roster_with_disabled_entry(1)
        audit_path = roster.audit_path(self.root)
        if audit_path.exists():
            audit_path.unlink()
        roster._DISABLED_AUDITED.clear()
        loaded = roster.load_existing(self.root)              # 只读入口：只打日志
        assert loaded is not None
        self.assertTrue(loaded.disabled)                      # 确实存在被停用的条目
        self.assertFalse(audit_path.exists())                 # 读路径没有写副作用
        roster._DISABLED_AUDITED.clear()
        roster._note_disabled(self.root, loaded, audit=False)
        self.assertFalse(audit_path.exists())
        # 负控：默认口径仍然写审计（既有行为不变）
        roster._DISABLED_AUDITED.clear()
        roster._note_disabled(self.root, loaded)
        self.assertTrue(audit_path.exists())
