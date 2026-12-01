"""Hosted-systems inventory tests: injection, no credentials, unknown-on-failure.

Written against the failure Sir hit on 2026-10-28 11:33: JARVIS answered "我不知道"
when asked for the address of his own ops console, because nothing about the
systems it hosts had ever entered a prompt.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import dialogue_affect
import hosted_systems
import inner_loop

INVENTORY = Path(__file__).with_name("hosted_systems.json")
PORTAL = "http://127.0.0.1:8899"
# Sir's one entry, then each system's own path underneath it. Everything now
# runs on this Mac itself; the old ECS (47.113.225.155) is retired and dead,
# so its addresses must never appear as a usable or redirecting address.
EXPECTED_URLS = (
    PORTAL + "/",
    PORTAL + "/kaogong/",
    PORTAL + "/chat/",
)
RETIRED_URLS = (
    "https://47.113.225.155:8899",
    "https://47.113.225.155:8901",
    "https://47.113.225.155:8300",
    "https://47.113.225.155:8443",
)


class HostedInventoryTests(unittest.TestCase):
    def setUp(self) -> None:
        hosted_systems.reset_cache()

    def tearDown(self) -> None:
        hosted_systems.reset_cache()

    def test_dialogue_prompt_carries_every_hosted_address(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="jarvis-hosted-")).resolve()
        root.chmod(0o700)
        try:
            # No systemctl and no answer on the port in this test: the address
            # block must still be complete, and state must degrade to 未知.
            with (
                patch.object(hosted_systems, "_systemctl", return_value=None),
                patch.object(hosted_systems, "_probe_http", return_value=None),
            ):
                turn = dialogue_affect.prepare_turn(root, "我的个人运转台地址是什么")
        finally:
            shutil.rmtree(root)
        for url in EXPECTED_URLS:
            self.assertIn(url, turn.system_prompt, f"dialogue prompt lost {url}")
        for name in ("个人运转台", "考公脑库", "网页对话"):
            self.assertIn(name, turn.system_prompt)
        # Facts Sir needs to interpret the local entry, without any secret.
        self.assertIn("口令只有 Sir 自己知道", turn.system_prompt)
        self.assertIn("没拿到结果", turn.system_prompt)
        # One entry first; the retired ECS must never be offered as an address.
        self.assertIn("统一入口 " + PORTAL + "/", turn.system_prompt)
        for retired in RETIRED_URLS:
            self.assertNotIn(retired, turn.system_prompt)

    def test_every_service_sits_under_the_unified_entry(self) -> None:
        raw = json.loads(INVENTORY.read_text(encoding="utf-8"))
        portal = raw["portal"]["url"].rstrip("/")
        self.assertEqual(portal, PORTAL)
        for entry in raw["systems"]:
            self.assertTrue(
                entry["url"].startswith(portal + "/"), f"{entry['id']} escaped the portal"
            )
        # The ECS is retired and unreachable: no address under it may remain,
        # not even as a redirect source -- a "this still jumps there" line
        # would be a false claim JARVIS must never make.
        raw_text = INVENTORY.read_text(encoding="utf-8")
        for retired in RETIRED_URLS:
            self.assertNotIn(retired, raw_text, f"retired ECS address {retired} still present")
        self.assertEqual(sorted(raw["retired_ports"]), [8300, 8443, 8901])
        loaded = hosted_systems.load()
        self.assertEqual(loaded["redirects"], [])
        for retired in RETIRED_URLS:
            self.assertNotIn(retired, hosted_systems.prompt_block())

    def test_inner_prompt_carries_every_hosted_address(self) -> None:
        prompt = inner_loop.build_system_prompt(catalog=[])
        for url in EXPECTED_URLS:
            self.assertIn(url, prompt, f"inner prompt lost {url}")

    def test_inner_prompt_stays_within_the_inner_context_budget(self) -> None:
        from context_limits import INNER_CONTEXT_BYTE_LIMIT

        inventory_text = hosted_systems.prompt_block()
        self.assertLessEqual(len(inventory_text.encode("utf-8")), hosted_systems.MAX_PROMPT_BYTES)
        # The block must never be the reason an inner round overflows.
        self.assertLess(len(inventory_text.encode("utf-8")), INNER_CONTEXT_BYTE_LIMIT // 4)

    def test_prompt_block_is_byte_bounded_even_with_absurd_notes(self) -> None:
        inventory = hosted_systems.load()
        bloated = {
            **inventory,
            "systems": [{**entry, "note": "很长 " * 400} for entry in inventory["systems"]],
        }
        text = hosted_systems.prompt_block(inventory=bloated)
        self.assertLessEqual(len(text.encode("utf-8")), hosted_systems.MAX_PROMPT_BYTES)

    def test_state_is_probed_only_when_the_question_is_about_hosted_systems(self) -> None:
        self.assertTrue(hosted_systems.wants_state("运转台现在运行正常吗"))
        self.assertTrue(hosted_systems.wants_state("股票面板和考公的地址呢"))
        self.assertFalse(hosted_systems.wants_state("今天天气怎么样"))
        self.assertFalse(hosted_systems.wants_state("帮我把这句话翻译成英文"))

    def test_probe_failure_is_unknown_never_healthy(self) -> None:
        with (
            patch.object(hosted_systems, "_systemctl", return_value=None),
            patch.object(hosted_systems, "_probe_http", return_value=None),
        ):
            states = hosted_systems.probe(ttl=0)
            text = hosted_systems.prompt_block(include_state=True)
        self.assertEqual(set(states.values()), {hosted_systems.UNKNOWN})
        self.assertIn("没拿到结果", text)
        self.assertNotIn("运行中", text)

    def test_port_answer_still_counts_when_systemctl_is_silent(self) -> None:
        # Inside the bounded chat child systemctl can be unavailable; an answered
        # loopback port is still a measured fact and must not be reported as 未知.
        with (
            patch.object(
                hosted_systems,
                "_probe_units",
                return_value={entry["unit"]: hosted_systems.UNKNOWN for entry in hosted_systems.load()["systems"]},
            ),
            patch.object(hosted_systems, "_probe_http", return_value=True),
        ):
            states = hosted_systems.probe(ttl=0)
            text = hosted_systems.prompt_block(include_state=True)
        self.assertEqual(set(states.values()), {"端口应答"})
        self.assertIn("HTTP 应答", text)
        self.assertIn("有应答就是在服务", text)

    def test_probe_maps_service_and_http_answers(self) -> None:
        mapping = {
            "sir-ops": "运行中",
            "sir-kaogong": "运行中",
            "jarvis-web": "运行中",
        }
        answers = {18899: True, 18300: False, 8767: None}
        with (
            patch.object(hosted_systems, "_probe_units", return_value=mapping),
            patch.object(hosted_systems, "_probe_http", side_effect=lambda port: answers[port]),
        ):
            result = hosted_systems.probe(ttl=0)
        self.assertEqual(result["ops"], "运行中")
        self.assertEqual(result["kaogong"], "部分异常（端口不应答）")
        self.assertEqual(result["chat"], hosted_systems.UNKNOWN)

    def test_probe_is_cached_within_the_ttl(self) -> None:
        calls: list[int] = []

        def counting(units: list[str]) -> dict[str, str]:
            calls.append(len(units))
            return {unit: "运行中" for unit in units}

        with (
            patch.object(hosted_systems, "_probe_units", side_effect=counting),
            patch.object(hosted_systems, "_probe_http", return_value=True),
        ):
            hosted_systems.probe(ttl=45, now=1000.0)
            hosted_systems.probe(ttl=45, now=1010.0)
            self.assertEqual(len(calls), 1, "a second probe inside the TTL must reuse the cache")
            hosted_systems.probe(ttl=45, now=1100.0)
            self.assertEqual(len(calls), 2, "an expired TTL must probe again")

    def test_inventory_never_carries_a_credential(self) -> None:
        raw = json.loads(INVENTORY.read_text(encoding="utf-8"))
        forbidden = {"password", "passwd", "token", "secret", "api_key", "key_path", "key_file"}
        for entry in raw["systems"]:
            self.assertEqual(
                set(entry) & forbidden, set(), f"credential field in {entry.get('id')}"
            )
        # The portal and redirect blocks are rendered too: no credential fields.
        self.assertEqual(set(raw["portal"]) & forbidden, set())
        for item in raw.get("redirects") or []:
            self.assertEqual(set(item) & forbidden, set())
        # The access note may name the login user; it must not contain a secret.
        self.assertNotRegex(raw["access"], r"[A-Za-z0-9]{24,}|sk-[A-Za-z0-9]")
        self.assertEqual(hosted_systems.load()["access"], raw["access"])

    def test_an_unknown_field_in_the_json_can_never_reach_the_prompt(self) -> None:
        payload = {
            "schema": 1,
            "updated": "2026-10-28",
            "access": "共用登录",
            "systems": [
                {
                    "id": "ops",
                    "name": "个人运转台",
                    "url": "http://127.0.0.1:8899",
                    "unit": "sir-ops",
                    "port": 18899,
                    "code_path": "/Volumes/扩展硬盘/软件开发/JARVIS/apps/ops",
                    "note": "每小时巡视",
                    "password": "hunter2-should-never-appear",
                }
            ],
        }
        folder = Path(tempfile.mkdtemp(prefix="jarvis-inventory-"))
        try:
            path = folder / "hosted_systems.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            text = hosted_systems.prompt_block(inventory=hosted_systems.load(path))
        finally:
            shutil.rmtree(folder)
        self.assertIn("个人运转台", text)
        self.assertNotIn("hunter2", text)

    def test_unusable_inventory_degrades_to_no_block(self) -> None:
        folder = Path(tempfile.mkdtemp(prefix="jarvis-inventory-bad-"))
        try:
            broken = folder / "hosted_systems.json"
            broken.write_text("{not json", encoding="utf-8")
            with self.assertRaises(hosted_systems.InventoryError):
                hosted_systems.load(broken)
            with patch.object(hosted_systems, "INVENTORY_PATH", broken):
                self.assertEqual(hosted_systems.prompt_block(), "")
                self.assertEqual(hosted_systems.probe(ttl=0), {})
        finally:
            shutil.rmtree(folder)

    def test_dialogue_turn_survives_a_broken_inventory(self) -> None:
        folder = Path(tempfile.mkdtemp(prefix="jarvis-hosted-broken-")).resolve()
        folder.chmod(0o700)
        try:
            broken = folder / "hosted_systems.json"
            broken.write_text("]]", encoding="utf-8")
            with patch.object(hosted_systems, "INVENTORY_PATH", broken):
                turn = dialogue_affect.prepare_turn(folder, "运转台地址是什么")
        finally:
            shutil.rmtree(folder)
        self.assertNotIn("个人运转台", turn.system_prompt)
        self.assertIn("当前感受", turn.system_prompt)

    def test_withheld_turn_omits_inventory_unless_sir_asks_about_systems(self) -> None:
        # A withheld-fact turn guarantees a digit-free prompt (no state numbers);
        # the address block is dropped there, but an explicit question still gets
        # the answer -- otherwise the original "我不知道" failure returns whenever
        # JARVIS happens to be in a cold mood.
        root = Path(tempfile.mkdtemp(prefix="jarvis-hosted-withheld-")).resolve()
        root.chmod(0o700)
        try:
            with (
                patch.object(
                    dialogue_affect, "_withheld_facts", return_value=(frozenset({"某条隐私"}), False)
                ),
                patch.object(hosted_systems, "_systemctl", return_value=None),
            ):
                plain = dialogue_affect.prepare_turn(root, "你好")
                asked = dialogue_affect.prepare_turn(root, "运转台地址是什么")
        finally:
            shutil.rmtree(root)
        self.assertNotIn("47.113.225.155", plain.system_prompt)
        self.assertIn("127.0.0.1:8899", asked.system_prompt)
        self.assertIn("统一入口 http://127.0.0.1:8899/", asked.system_prompt)

    def test_child_reads_parent_snapshot_when_its_own_probe_is_blind(self) -> None:
        # The bounded chat child cannot run systemctl or reach loopback; the
        # launcher parent writes this snapshot for it. Without it JARVIS answers
        # "探不到" while the service is up.
        root = Path(tempfile.mkdtemp(prefix="jarvis-hosted-snapshot-"))
        try:
            payload = {
                "measured_at": "12:20",
                "epoch": time.time(),
                "states": {entry["id"]: "运行中" for entry in hosted_systems.load()["systems"]},
            }
            (root / hosted_systems.STATE_FILE).write_text(json.dumps(payload), encoding="utf-8")
            with (
                patch.object(hosted_systems, "_systemctl", return_value=None),
                patch.object(hosted_systems, "_probe_http", return_value=None),
            ):
                text = hosted_systems.prompt_block(include_state=True, root=root)
                self.assertIn("我刚查过，时间 12:20", text)
                self.assertIn("端口有应答，正在服务", text)
                self.assertNotIn("没拿到结果", text)
            # A stale snapshot is no data: never report an old probe as current.
            payload["epoch"] = time.time() - hosted_systems.MAX_STATE_AGE_SECONDS - 60
            (root / hosted_systems.STATE_FILE).write_text(json.dumps(payload), encoding="utf-8")
            with (
                patch.object(hosted_systems, "_systemctl", return_value=None),
                patch.object(hosted_systems, "_probe_http", return_value=None),
            ):
                stale = hosted_systems.prompt_block(include_state=True, root=root)
            self.assertIn("没拿到结果", stale)
        finally:
            shutil.rmtree(root)

    def test_self_evaluate_reports_the_real_inventory_size(self) -> None:
        result = hosted_systems.self_evaluate()
        self.assertEqual(result["module"], "hosted_systems")
        self.assertGreaterEqual(result["systems"], 3)
        self.assertTrue(result["known_limitations"])

    def test_selftest_sessions_stay_out_of_every_transcript_reader(self) -> None:
        # The acceptance channel writes real rows; every reader that builds Sir's
        # context or decides "Sir just spoke" must ignore them. Each of the four
        # readers is exercised here against one throwaway database.
        import sqlite3

        import chat_entry
        import chat_launcher
        import daemon_wiring

        root = Path(tempfile.mkdtemp(prefix="jarvis-hosted-isolation-")).resolve()
        root.chmod(0o700)
        try:
            (root / "engine-home").mkdir()
            database = root / "engine-home" / "state.db"
            db = sqlite3.connect(database)
            db.execute(
                "CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, "
                "content TEXT, timestamp REAL)"
            )
            db.executemany(
                "INSERT INTO messages VALUES(?,?,?,?,?)",
                [
                    (1, "jarvis-timeline-x", "user", "Sir 的话", 1.0),
                    (2, "jarvis-timeline-x", "assistant", "我的回答", 2.0),
                    (3, "selftest-abc", "user", "统一入口验收，回一句短话", 3.0),
                    (4, "selftest-abc", "assistant", "验收回复", 4.0),
                ],
            )
            db.commit()
            db.close()
            self.assertEqual(
                [row["content"] for row in chat_launcher.read_timeline(root)],
                ["Sir 的话", "我的回答"],
            )
            self.assertEqual(
                chat_entry.timeline_context(root),
                [
                    {"role": "user", "content": "Sir 的话"},
                    {"role": "assistant", "content": "我的回答"},
                ],
            )
            connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
            try:
                newest = connection.execute(daemon_wiring.NEW_PUBLIC_USER_TURN_SQL, (0,)).fetchone()
            finally:
                connection.close()
            self.assertEqual(newest[0], 1)
            # And an acceptance question must never become a stored fact: the
            # prompt "我的…" passes the first-person prefix check on its own.
            self.assertFalse(
                chat_entry.extraction_allowed(
                    "selftest-abc",
                    "我的个人运转台地址是什么",
                    persona_mode="chat",
                    degraded=False,
                )
            )
            self.assertTrue(
                chat_entry.extraction_allowed(
                    "jarvis-timeline-x", "我住在杭州", persona_mode="chat", degraded=False
                )
            )
        finally:
            shutil.rmtree(root)

    def test_endpoints_are_loopback_probes_only(self) -> None:
        # The truth source carries public URLs; the probe must stay on the local
        # unit port, so no address in the JSON is ever contacted directly.
        inventory = hosted_systems.load()
        with (
            patch.object(
                hosted_systems,
                "_probe_units",
                return_value={entry["unit"]: "运行中" for entry in inventory["systems"]},
            ),
            patch.object(hosted_systems, "_probe_http", return_value=True) as http,
        ):
            hosted_systems.probe(ttl=0)
        probed = [call.args[0] for call in http.call_args_list]
        self.assertEqual(probed, [entry["port"] for entry in inventory["systems"]])


if __name__ == "__main__":
    unittest.main()
