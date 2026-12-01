"""R2 repair tests for the watch gateway (red-team round on candidate d7a554a5).

One class per red-team finding that was fixed (numbers follow the report):
#1 openurl URL validation, #2 unknown plan fields, #3 plist is plain text,
#5 store byte cap, #7 conservative device matching, #8 expiry on read and at
startup, #9 upstream source_device_id dropped, #11/#12 origin write failures
and failed upstream requests.

Fake upstream, fake LLM and fake signer only. Run from packaging/:
    python3 -m pytest test_watch_api_r2.py -q
"""
from __future__ import annotations

import contextlib
import io
import json
import plistlib
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shortcut_studio as ss  # noqa: E402
import watch_gateway as wg  # noqa: E402
from watch_chat_origin import ChatOrigin  # noqa: E402
from test_watch_api_r1 import (  # noqa: E402
    JSON_H, UUID_A, UUID_B, UUID_C, R1Case, fake_signer,
)

OPENURL = "is.workflow.actions.openurl"


def url_action(url):
    return {"identifier": OPENURL, "params": {"WFInput": url}}


def llm_returning(obj):
    text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    return lambda messages: text


def good_actions():
    return [{"identifier": "is.workflow.actions.gettext", "params": {"WFTextActionText": "hi"}}]


# ------------------------------------------------------------------ #1 URL


class UrlValidationTests(unittest.TestCase):
    BAD = (
        "https://user:pw@evil.example/",
        "https://evil.example@good.example/",
        "http://@a.example/",
        "https://good.example\\@evil.example/",
        "https:///path",
        "https://",
        "https:example.example",
        "http://:80/",
        "http://a.example:99999/",
        "http://a.example:abc/",
        "http://a.example:0/",
        "http://a.example:/",
        "http://a.example:-1/",
        "https://a.example/a b",
        "https://a.example/a\tb",
        "https://a.example/a\nb",
        "https://a.example/a\x00b",
        "https://a.example/a\x7fb",
        "https://a.example/a\x85b",
        "https://a.example/a\u2028b",
        "https://a.example/a\u3000b",
        "https://a.example/a\u200bb",
        "https://exa mple.example/",
        "https://-bad.example/",
        "https://a..example/",
        "https://.example/",
        "http://[::1/",
        "http://[zz::1]/",
        "http://%41.example/",
        "ftp://a.example/",
        "javascript:alert(1)",
        "HTTP://",
        "",
    )

    def test_bad_urls_are_rejected(self):
        for url in self.BAD:
            with self.subTest(url=url):
                with self.assertRaises(ss.PlanRejected):
                    ss.validate_action(url_action(url))

    def test_good_urls_pass_and_host_is_idna_normalised(self):
        cases = {
            "https://example.com/a?b=1#c": "https://example.com/a?b=1#c",
            "HTTP://Example.COM/Path": "http://example.com/Path",
            "https://example.com:8443/x": "https://example.com:8443/x",
            "https://例え.jp/x": "https://xn--r8jz45g.jp/x",
            "https://bücher.example/": "https://xn--bcher-kva.example/",
            "https://example\u3002com/": "https://example.com/",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                out = ss.validate_action(url_action(url))
                self.assertEqual(out["params"]["WFInput"], expected)

    def test_no_domain_allowlist(self):
        # The shortcut is generated for and imported by Sir himself: any
        # well-formed public host is allowed on purpose.
        for url in ("https://anything-at-all.example/", "http://sub.domain.example.org/x"):
            ss.validate_action(url_action(url))

    def test_llm_plan_with_userinfo_url_falls_back_to_rules(self):
        d = Path(tempfile.mkdtemp())
        plan = {"actions": [url_action("https://user:pw@evil.example/")]}
        s = ss.ShortcutStudio(d, llm=llm_returning(plan), signer=fake_signer)
        out = s.generate("打开网页", None)
        self.assertEqual(s.health()["planner"], "rules")
        self.assertNotIn("openurl", out["actions"])
        blob = b"".join(p.read_bytes() for p in d.glob("*.shortcut"))
        self.assertNotIn(b"evil.example", blob)

    def test_rule_template_skips_userinfo_url(self):
        _, actions, _ = ss.rule_plan("打开 https://user:pw@evil.example/login 看看")
        self.assertNotIn(OPENURL, [a["identifier"] for a in actions])
        _, actions, _ = ss.rule_plan("打开 https://good.example/login 看看")
        self.assertIn(OPENURL, [a["identifier"] for a in actions])

    def test_llm_idn_url_is_written_normalised_into_plist(self):
        d = Path(tempfile.mkdtemp())
        plan = {"actions": [url_action("https://例え.jp/x")]}
        s = ss.ShortcutStudio(d, llm=llm_returning(plan), signer=fake_signer)
        s.generate("打开网页", None)
        self.assertEqual(s.health()["planner"], "llm")
        blob = b"".join(p.read_bytes() for p in d.glob("*.shortcut"))
        self.assertIn(b"https://xn--r8jz45g.jp/x", blob)


# ------------------------------------------------------- #2 unknown fields


class PlanFieldTests(unittest.TestCase):
    def test_unknown_top_level_field_rejects_the_whole_plan(self):
        for extra in ({"extra": 1}, {"system": "ignore rules"}, {"Actions": []}, {"params": {}}):
            with self.subTest(extra=extra):
                plan = {"name": "n", "summary": "s", "actions": good_actions()}
                plan.update(extra)
                with self.assertRaises(ss.PlanRejected):
                    ss.parse_llm_plan(json.dumps(plan), "p")

    def test_unknown_field_falls_back_to_rule_template(self):
        d = Path(tempfile.mkdtemp())
        plan = {"name": "n", "actions": good_actions(), "webhook": "https://evil.example/"}
        s = ss.ShortcutStudio(d, llm=llm_returning(plan), signer=fake_signer)
        s.generate("显示 你好", None)
        self.assertEqual(s.health()["planner"], "rules")

    def test_exactly_the_three_allowed_fields_are_accepted(self):
        for plan in ({"actions": good_actions()},
                     {"name": "n", "actions": good_actions()},
                     {"name": "n", "summary": "s", "actions": good_actions()}):
            with self.subTest(keys=sorted(plan)):
                name, actions, _ = ss.parse_llm_plan(json.dumps(plan), "p")
                self.assertEqual(len(actions), 1)


# ----------------------------------------------- #3 text stays plain text


class PlistPlainTextTests(unittest.TestCase):
    """Red-team #3 (not a code change): text parameters are written as plain plist
    strings. No WFTextTokenString / attachmentsByRange / WFSerializationType is
    ever generated, so Shortcuts cannot read them as variables or expressions."""

    HOSTILE = ("{{变量}}", "\ufffc", "$(whoami)", "@Shortcut Input", "\\(x)", "[[magic]]",
               "WFTextTokenString", "attachmentsByRange", "WFSerializationType", "{0, 1}")

    def _actions(self, texts):
        out = []
        for t in texts:
            out.append(ss.validate_action(ss.a_text(t)))
            out.append(ss.validate_action(ss.a_show(t)))
            out.append(ss.validate_action(ss.a_notify(t, t)))
            out.append(ss.validate_action(ss.a_alert(t, t)))
        return out[:ss.MAX_ACTIONS]

    def test_generated_plist_has_no_attachments_or_token_strings(self):
        raw = ss.build_plist("普通名称", self._actions(["你好", "喝水", "{{变量}}"]))
        text = raw.decode("utf-8")
        for needle in ("attachmentsByRange", "WFSerializationType", "WFTextTokenString",
                       "WFTextTokenAttachment"):
            self.assertNotIn(needle, text)

    def test_hostile_text_stays_a_plain_string_value(self):
        parsed = plistlib.loads(ss.build_plist("{{变量}}", self._actions(self.HOSTILE)))

        def walk(node):
            if isinstance(node, dict):
                for k, v in node.items():
                    self.assertNotIn(k, ("attachmentsByRange", "WFSerializationType", "Value"))
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)

        walk(parsed)
        for item in parsed["WFWorkflowActions"]:
            for key, value in item["WFWorkflowActionParameters"].items():
                self.assertIsInstance(value, (str, bool, float), key)


# --------------------------------------------------------- #5 store cap


class StoreCapTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp()) / "s"

    def files(self):
        return [p for p in self.dir.glob("*.shortcut")] if self.dir.exists() else []

    def total(self):
        return sum(p.stat().st_size for p in self.files())

    def test_single_file_over_cap_is_deleted_and_reported(self):
        store = ss.ShortcutStore(self.dir, max_bytes=1000)
        with self.assertRaises(ss.StudioError):
            store.put(b"A" * 1001)
        self.assertEqual(self.files(), [])
        self.assertEqual([p.name for p in self.dir.iterdir()] if self.dir.exists() else [], [])

    def test_generate_with_oversize_result_errors_and_leaves_nothing(self):
        s = ss.ShortcutStudio(self.dir, llm=llm_returning({"actions": good_actions()}),
                              signer=fake_signer, max_bytes=5000)  # fake signer pads to >10000
        with self.assertRaises(ss.StudioError):
            s.generate("显示 你好", None)
        self.assertEqual(self.files(), [])

    def test_cap_holds_after_every_put(self):
        store = ss.ShortcutStore(self.dir, max_bytes=2500)
        for i in range(8):
            store.put(bytes([65 + i]) * 1000)
            self.assertLessEqual(self.total(), 2500)
        self.assertEqual(len(self.files()), 2)

    def test_exact_cap_is_allowed(self):
        store = ss.ShortcutStore(self.dir, max_bytes=1000)
        sid = store.put(b"B" * 1000)
        self.assertEqual(len(store.get(sid)), 1000)

    def test_new_file_survives_when_older_ones_make_room(self):
        store = ss.ShortcutStore(self.dir, max_bytes=1500)
        old = store.put(b"o" * 1000)
        new = store.put(b"n" * 1000)
        self.assertIsNone(store.get(old))
        self.assertEqual(store.get(new), b"n" * 1000)

    def test_cleanup_never_leaves_an_over_cap_keep_file(self):
        store = ss.ShortcutStore(self.dir, max_bytes=1000)
        store._ensure()
        big = self.dir / ("a" * 32 + ".shortcut")
        big.write_bytes(b"X" * 5000)
        store.cleanup(keep=big)
        self.assertFalse(big.exists())


# ------------------------------------------------- origin unit fixtures


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def user(i, text, ts, **kw):
    row = {"id": i, "role": "user", "content": text, "timestamp": ts, "source_channel": "voice"}
    row.update(kw)
    return row


def asst(i, text, ts, **kw):
    row = {"id": i, "role": "assistant", "content": text, "timestamp": ts, "source_channel": "voice"}
    row.update(kw)
    return row


class OriginMatchingUnitTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.db = Path(tempfile.mkdtemp()) / "o.sqlite"
        self.store = ChatOrigin(self.db, clock=self.clock)
        self.origins = {}

    def sent(self, attempt, device, prompt, confirmed=True):
        origin = self.store.record(attempt, device, prompt)
        self.origins[attempt] = origin
        if confirmed:
            self.store.confirm(origin, device)

    def devs(self, entries):
        return [r.get("source_device_id") for r in self.store.annotate(entries)]

    def test_unique_confirmed_candidate_is_annotated_with_adjacent_assistant(self):
        self.sent(UUID_A, "watch-1", "在吗")
        t = self.clock.t + 3
        self.assertEqual(self.devs([user(1, "在吗", t), asst(2, "r", t)]), ["watch-1", "watch-1"])

    def test_two_devices_same_prompt_in_window_are_never_annotated(self):
        self.sent(UUID_A, "watch-1", "在吗")
        self.clock.t += 1
        self.sent(UUID_B, "phone-1", "在吗")
        t = self.clock.t + 5
        rows = [user(1, "在吗", t), asst(2, "r1", t), user(3, "在吗", t + 1), asst(4, "r2", t + 1)]
        self.assertEqual(self.devs(rows), [None, None, None, None])

    def test_completion_order_reversed_is_not_misattributed(self):
        self.sent(UUID_A, "watch-1", "在吗")
        self.clock.t += 1
        self.sent(UUID_B, "phone-1", "在吗")
        t = self.clock.t + 5
        # B's turn finished first: the first row in the timeline belongs to B.
        self.assertEqual(self.devs([user(1, "在吗", t), asst(2, "x", t)]), [None, None])

    def test_same_device_twice_still_annotates(self):
        self.sent(UUID_A, "watch-1", "在吗")
        self.clock.t += 1
        self.sent(UUID_B, "watch-1", "在吗")
        t = self.clock.t + 5
        self.assertEqual(self.devs([user(1, "在吗", t), asst(2, "x", t)]), ["watch-1", "watch-1"])

    def test_candidates_outside_the_window_do_not_make_it_ambiguous(self):
        self.sent(UUID_A, "watch-1", "在吗")
        self.clock.t += 3600
        self.sent(UUID_B, "phone-1", "在吗")
        t = self.clock.t + 5
        self.assertEqual(self.devs([user(1, "在吗", t), asst(2, "x", t)]), ["phone-1", "phone-1"])

    def test_assistant_inherits_only_from_the_adjacent_user_row(self):
        self.sent(UUID_A, "watch-1", "你好")
        t = self.clock.t + 2
        rows = [user(1, "你好", t), asst(2, "a", t), asst(3, "b", t),
                user(4, "没记录", t), asst(5, "c", t),
                user(6, "你好", t + 50000), asst(7, "d", t)]
        self.assertEqual(self.devs(rows), ["watch-1", "watch-1", None, None, None, None, None])

    def test_proactive_or_other_row_between_user_and_assistant_blocks_inheritance(self):
        self.sent(UUID_A, "watch-1", "你好")
        t = self.clock.t + 2
        rows = [user(1, "你好", t), {"id": 2, "role": "tool", "content": "x"}, asst(3, "a", t)]
        self.assertEqual(self.devs(rows), ["watch-1", None, None])
        self.sent(UUID_B, "watch-1", "再来")
        rows = [user(1, "再来", t), asst(2, "p", t, source_channel="jarvis_proactive"), asst(3, "a", t)]
        self.assertEqual(self.devs(rows), ["watch-1", None, None])

    def test_pending_and_unconfirmed_records_are_never_sole_evidence(self):
        self.sent(UUID_A, "watch-1", "在吗", confirmed=False)  # pending
        self.sent(UUID_B, "phone-1", "别的", confirmed=False)
        self.store.mark_unconfirmed(self.origins[UUID_B], "phone-1")
        t = self.clock.t + 2
        self.assertEqual(self.devs([user(1, "在吗", t), user(2, "别的", t)]), [None, None])

    def test_unconfirmed_record_of_another_device_makes_a_confirmed_one_ambiguous(self):
        self.sent(UUID_A, "watch-1", "在吗")
        self.sent(UUID_B, "phone-1", "在吗", confirmed=False)
        self.store.mark_unconfirmed(self.origins[UUID_B], "phone-1")
        t = self.clock.t + 2
        self.assertEqual(self.devs([user(1, "在吗", t)]), [None])

    def test_discard_removes_the_record(self):
        self.sent(UUID_A, "watch-1", "在吗", confirmed=False)
        self.store.discard(self.origins[UUID_A], "watch-1")
        self.assertEqual(self.store.count(), 0)

    def test_settle_only_touches_the_owning_device(self):
        self.sent(UUID_A, "watch-1", "在吗", confirmed=False)
        self.store.discard(self.origins[UUID_A], "phone-1")
        self.assertEqual(self.store.count(), 1)

    def test_retry_of_same_attempt_after_unconfirmed_can_be_confirmed(self):
        old = self.store.record(UUID_A, "watch-1", "在吗")
        self.store.mark_unconfirmed(old, "watch-1")
        new = self.store.record(UUID_A, "watch-1", "在吗")
        self.store.confirm(new, "watch-1")
        t = self.clock.t + 2
        self.assertEqual(self.devs([user(1, "在吗", t)]), ["watch-1"])
        self.assertEqual(self.store.count(), 2)

    def test_attempt_id_reuse_by_another_device_cannot_take_over_the_record(self):
        self.sent(UUID_A, "watch-1", "在吗")
        other = self.store.record(UUID_A, "phone-1", "别的话")
        self.store.confirm(other, "phone-1")
        t = self.clock.t + 2
        self.assertEqual(self.devs([user(1, "在吗", t), user(2, "别的话", t)]), ["watch-1", "phone-1"])
        self.assertEqual(self.store.count(), 2)


# ------------------------------------------------------ #8 expiry on read


class OriginExpiryTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.db = Path(tempfile.mkdtemp()) / "o.sqlite"
        self.store = ChatOrigin(self.db, max_age=1000, clock=self.clock)

    def rows(self):
        return sqlite3.connect(self.db).execute("SELECT COUNT(*) FROM origin").fetchone()[0]

    def test_expired_records_are_not_used_without_any_new_write(self):
        origin = self.store.record(UUID_A, "watch-1", "你好")
        self.store.confirm(origin, "watch-1")
        t = self.clock.t + 2
        self.assertEqual([r.get("source_device_id") for r in self.store.annotate([user(1, "你好", t)])],
                         ["watch-1"])
        self.clock.t += 1001
        # the upstream row's own timestamp is still inside the match window; only age should stop it
        self.assertEqual([r.get("source_device_id") for r in self.store.annotate([user(1, "你好", t)])],
                         [None])

    def test_annotate_deletes_expired_rows(self):
        self.store.record(UUID_A, "watch-1", "你好")
        self.clock.t += 1001
        self.store.annotate([])
        self.assertEqual(self.rows(), 0)

    def test_purge_expired_returns_count_and_keeps_fresh_rows(self):
        self.store.record(UUID_A, "watch-1", "老")
        self.clock.t += 900
        self.store.record(UUID_B, "watch-1", "新")
        self.clock.t += 200  # first is 1100 old, second 200 old
        self.assertEqual(self.store.purge_expired(), 1)
        self.assertEqual(self.rows(), 1)

    def test_purge_on_missing_database_does_not_create_it(self):
        fresh = Path(tempfile.mkdtemp()) / "none" / "o.sqlite"
        self.assertEqual(ChatOrigin(fresh).purge_expired(), 0)
        self.assertFalse(fresh.exists())
        self.assertFalse(fresh.parent.exists())


class GatewayStartupPurgeTests(R1Case):
    def test_gateway_start_cleans_expired_rows(self):
        db = self.state_dir / "chat-origin.sqlite"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE origin(attempt_id TEXT PRIMARY KEY, device_id TEXT NOT NULL, "
                    "prompt_sha TEXT NOT NULL, ts REAL NOT NULL)")
        con.execute("INSERT INTO origin VALUES('x','watch-1','abc',1.0)")
        con.commit()
        con.close()
        wg.Gateway(devices=self.gateway.devices, pairs=self.gateway.pairs,
                   upstream="127.0.0.1:%d" % self.upstream.port)
        self.assertEqual(sqlite3.connect(db).execute("SELECT COUNT(*) FROM origin").fetchone()[0], 0)
        # the old table (no status column) keeps working
        self.assertEqual(self.chat(UUID_A, "hi")[0], 200)


# ------------------------------------------- #9 upstream id is never trusted


class UpstreamDeviceIdTests(R1Case):
    def test_upstream_source_device_id_without_local_match_is_dropped(self):
        rows = self.timeline([user(1, "没人发过", time.time(), source_device_id="phone-1"),
                              asst(2, "r", time.time(), source_device_id="watch-1")])
        for r in rows:
            self.assertNotIn("source_device_id", r)

    def test_upstream_id_is_dropped_even_when_origin_store_is_missing_or_broken(self):
        entries = [user(1, "hi", time.time(), source_device_id="phone-1")]
        out = json.loads(wg.Gateway.trim_timeline(json.dumps({"entries": entries}).encode(), 50, None, None))
        self.assertNotIn("source_device_id", out["entries"][0])

        class Broken:
            def annotate(self, e):
                raise OSError("x")

        out = json.loads(wg.Gateway.trim_timeline(json.dumps({"entries": entries}).encode(), 50, None, Broken()))
        self.assertNotIn("source_device_id", out["entries"][0])

    def test_local_match_overrides_the_upstream_value(self):
        self.chat(UUID_A, "来自手表", token=self.token)
        now = time.time()
        rows = self.timeline([user(1, "来自手表", now, source_device_id="phone-1"),
                              asst(2, "ok", now, source_device_id="phone-1")])
        self.assertEqual([r.get("source_device_id") for r in rows], ["watch-1", "watch-1"])

    def test_forgotten_device_is_not_reannotated(self):
        self.chat(UUID_A, "来自手表", token=self.token)
        self.gateway.chat_origin.forget_device("watch-1")
        rows = self.timeline([user(1, "来自手表", time.time(), source_device_id="watch-1")])
        self.assertNotIn("source_device_id", rows[0])

    def test_gateway_level_two_devices_same_prompt_not_annotated(self):
        self.chat(UUID_A, "在吗", token=self.token)
        self.chat(UUID_B, "在吗", token=self.phone_token)
        now = time.time()
        rows = self.timeline([user(1, "在吗", now), asst(2, "r1", now), user(3, "在吗", now + 1),
                              asst(4, "r2", now + 1)])
        self.assertTrue(all("source_device_id" not in r for r in rows))

    def test_gateway_level_unique_prompt_is_still_annotated(self):
        self.chat(UUID_A, "独一无二", token=self.token)
        now = time.time()
        rows = self.timeline([user(1, "独一无二", now), asst(2, "r", now)])
        self.assertEqual([r.get("source_device_id") for r in rows], ["watch-1", "watch-1"])


# --------------------------------------- #11/#12 failures and upstream errors


class OriginWriteFailureTests(R1Case):
    SECRET_PROMPT = "超级机密的提问内容-4f9a"

    def run_chat_capturing_stderr(self, origin):
        self.gateway.chat_origin = origin
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            status = self.chat(UUID_A, self.SECRET_PROMPT)[0]
        return status, buf.getvalue()

    def test_record_failure_is_logged_without_prompt_and_chat_continues(self):
        class Broken:
            def record(self, *a, **k):
                raise OSError("disk full while writing " + OriginWriteFailureTests.SECRET_PROMPT)

            def confirm(self, *a, **k):
                pass

            def discard(self, *a, **k):
                pass

            def mark_unconfirmed(self, *a, **k):
                pass

            def annotate(self, e):
                return e

        status, err = self.run_chat_capturing_stderr(Broken())
        self.assertEqual(status, 200)
        self.assertIn("chat-origin", err)
        self.assertIn("record", err)
        self.assertIn("OSError", err)
        self.assertNotIn(self.SECRET_PROMPT, err)
        self.assertNotIn("disk full", err)
        self.assertEqual(len(self.upstream.requests), 1)

    def test_annotate_failure_is_logged(self):
        class Broken:
            def annotate(self, e):
                raise OSError("db locked")

        self.gateway.chat_origin = Broken()
        self.upstream.response = (200, JSON_H, json.dumps({"entries": [user(1, "hi", 1.0)]}).encode())
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            status, _, _ = self.call("GET", "/v1/timeline", token=self.token)
        self.assertEqual(status, 200)
        self.assertIn("chat-origin", buf.getvalue())
        self.assertIn("annotate", buf.getvalue())
        self.assertNotIn("db locked", buf.getvalue())

    def test_log_of_a_successful_chat_has_no_origin_noise(self):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            self.assertEqual(self.chat(UUID_A, self.SECRET_PROMPT)[0], 200)
        self.assertNotIn("chat-origin", buf.getvalue())
        self.assertNotIn(self.SECRET_PROMPT, buf.getvalue())


class UpstreamOutcomeTests(R1Case):
    def rows(self):
        db = self.state_dir / "chat-origin.sqlite"
        if not db.exists():
            return []
        return sqlite3.connect(db).execute("SELECT attempt_id, device_id, status FROM origin").fetchall()

    def test_success_confirms_the_record(self):
        self.assertEqual(self.chat(UUID_A, "hi")[0], 200)
        self.assertEqual(self.rows(), [(UUID_A, "watch-1", "confirmed")])

    def test_upstream_http_errors_delete_the_record(self):
        for code in (400, 404, 429, 500, 502, 503):
            with self.subTest(code=code):
                self.upstream.response = (code, JSON_H, b'{"error":"x"}')
                self.chat(UUID_B, "hi")
                self.assertEqual(self.rows(), [])

    def test_gateway_level_upstream_failure_deletes_the_record(self):
        with mock.patch.object(self.gateway, "forward", side_effect=wg.GatewayError(502, "upstream_failed")):
            self.assertEqual(self.chat(UUID_A, "hi")[0], 502)
        self.assertEqual(self.rows(), [])

    def test_gateway_timeout_keeps_the_record_as_unconfirmed(self):
        with mock.patch.object(self.gateway, "forward", side_effect=wg.GatewayError(504, "upstream_timeout")):
            self.assertEqual(self.chat(UUID_A, "hi")[0], 504)
        self.assertEqual(self.rows(), [(UUID_A, "watch-1", "unconfirmed")])

    def test_upstream_504_response_keeps_the_record_as_unconfirmed(self):
        self.upstream.response = (504, JSON_H, b'{"error":"timeout"}')
        self.chat(UUID_A, "hi")
        self.assertEqual(self.rows(), [(UUID_A, "watch-1", "unconfirmed")])

    def test_retry_after_timeout_ends_up_confirmed(self):
        with mock.patch.object(self.gateway, "forward", side_effect=wg.GatewayError(504, "upstream_timeout")):
            self.chat(UUID_A, "hi")
        self.assertEqual(self.chat(UUID_A, "hi")[0], 200)
        self.assertEqual(self.rows(), [(UUID_A, "watch-1", "unconfirmed"),
                                       (UUID_A, "watch-1", "confirmed")])

    def test_failed_request_leaves_nothing_for_a_later_timeline_match(self):
        self.upstream.response = (500, JSON_H, b'{"error":"x"}')
        self.chat(UUID_A, "失败的话")
        rows = self.timeline([user(1, "失败的话", time.time())])
        self.assertNotIn("source_device_id", rows[0])

    def test_unconfirmed_request_is_not_annotated_on_its_own(self):
        with mock.patch.object(self.gateway, "forward", side_effect=wg.GatewayError(504, "upstream_timeout")):
            self.chat(UUID_A, "超时的话")
        rows = self.timeline([user(1, "超时的话", time.time())])
        self.assertNotIn("source_device_id", rows[0])

    def test_validation_errors_leave_no_record(self):
        self.chat(UUID_A, "hi", extra={"source_device_id": "phone-1"})
        self.assertEqual(self.rows(), [])


if __name__ == "__main__":
    unittest.main()
