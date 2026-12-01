"""approval_reason_v1 contract tests: reject reasons + decision history.

Contract source: docs/contracts/SPEND_APPROVAL_CONTRACT.md §1 as narrowed by
the client-confirmed rules (reason on reject only, NFC digest, receipt echo,
per-item history with opaque cursor pagination, capability kill switch).

Every assertion goes through the HTTP surface of watch_gateway against a real
MobileApprovalBridge over a real SQLite file; only the bridge's view/apply
sources are patched, exactly like test_mobile_approval_bridge_http.py.  This
file never imports approval_reason, so it runs (and must fail with plain
assertion errors, not import errors) against a baseline tree that has neither
the reason field nor the history route.

Run from packaging/: python3 -m pytest test_approval_reason.py -q
"""
from __future__ import annotations

import contextlib
import base64
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import unicodedata
import urllib.parse
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import watch_gateway as wg  # noqa: E402
from mobile_approval_bridge import MobileApprovalBridge  # noqa: E402

RECEIPT_KEYS = {"request_id", "decision", "kind", "id", "revision", "digest",
                "accepted_at", "completed_at", "status", "effect", "error_code",
                "reason", "reason_sha256"}
ITEM_ID = "apr-" + "a" * 32
OTHER_ITEM_ID = "apr-" + "b" * 32
VIEW_DIGEST = "sha256:" + "c" * 64

# The pre-approval_reason_v1 schema, copied so the migration test can build a
# database exactly as the baseline bridge would have left it.
OLD_DDL = """
CREATE TABLE IF NOT EXISTS mobile_approval_requests (
 request_id TEXT PRIMARY KEY,
 kind TEXT NOT NULL,
 item_id TEXT NOT NULL,
 payload_digest TEXT NOT NULL,
 decision TEXT NOT NULL,
 status TEXT NOT NULL,
 receipt_json TEXT NOT NULL,
 device_id TEXT NOT NULL,
 created_at REAL NOT NULL,
 updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS mobile_approval_requests_item ON mobile_approval_requests(kind,item_id);
CREATE TABLE IF NOT EXISTS mobile_approval_item_claims (
 kind TEXT NOT NULL,
 item_id TEXT NOT NULL,
 revision INTEGER NOT NULL,
 digest TEXT NOT NULL,
 request_id TEXT NOT NULL,
 decision TEXT NOT NULL,
 payload_digest TEXT NOT NULL,
 device_id TEXT NOT NULL,
 created_at REAL NOT NULL,
 PRIMARY KEY (kind, item_id, revision)
);
"""


def nfc_sha256(text: str) -> str:
    normalized = unicodedata.normalize("NFC", text.strip())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def forge_cursor(anchor_json: str, anchor_id: str = "req-anchor") -> str:
    """Hand-build a cursor token whose ``a`` member is arbitrary raw JSON.

    ``json.loads`` accepts the non-standard NaN/Infinity literals, so a forged
    token can smuggle a non-finite anchor past a type-only check.
    """
    raw = ('{"a": %s, "r": "%s"}' % (anchor_json, anchor_id)).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def make_view(item_id: str = ITEM_ID, revision: int = 1) -> dict:
    return {
        "kind": "execution_approval", "id": item_id, "revision": revision,
        "digest": VIEW_DIGEST, "summary": "safe test approval",
        "details": {"handoff_required": False}, "status": "pending",
        "expires_at": None, "allowed_actions": ["approve", "reject"],
        "requires_strong_auth": False, "receipt": None,
    }


REJECT_APPLY = {"status": "rejected", "effect": "none"}
APPROVE_APPLY = {"status": "executed", "effect": "existing_tool_router"}


class ApprovalReasonCase(unittest.TestCase):
    """Own base class so the existing gateway tests are not re-collected."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wg-approval-reason-"))
        self.state_dir = self.tmp / "state"
        self.state_dir.mkdir(mode=0o700)
        self.capabilities_path = self.tmp / "capabilities.json"
        self.data_root = self.tmp / "data"
        self.devices_path = self.tmp / "watch-devices.json"
        self.token = "watch-token-" + os.urandom(8).hex()
        sha = lambda t: hashlib.sha256(t.encode()).hexdigest()  # noqa: E731
        self.devices_path.write_text(json.dumps({"devices": [{
            "device_id": "watch-1", "name": "watch", "kind": "watch",
            "sha256": sha(self.token), "created_at": 0, "revoked_at": None}]}),
            encoding="utf-8")
        os.chmod(self.devices_path, 0o600)

        self._saved_env = {name: os.environ.get(name) for name in
                           ("JARVIS_WATCH_CAPABILITIES_FILE", "JARVIS_DATA_ROOT")}
        os.environ["JARVIS_WATCH_CAPABILITIES_FILE"] = str(self.capabilities_path)
        os.environ["JARVIS_DATA_ROOT"] = str(self.data_root)
        # Default fixture: approval_reason_v1 fully on for every device.
        self.write_capabilities({"schema_version": 1,
                                 "capabilities": {"approval_reason_v1": {"state": "on"}}})

        self.bridge = MobileApprovalBridge(self.data_root, policy_root=self.data_root,
                                           device_lookup=None)
        self.gateway = wg.Gateway(
            devices=wg.DeviceStore(str(self.devices_path)),
            pairs=wg.PairCodes(str(self.state_dir)),
            upstream="127.0.0.1:1", mobile_approvals=self.bridge)
        self.server = wg.make_server(self.gateway, "127.0.0.1:0")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        for name, value in self._saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    # -- helpers ---------------------------------------------------------

    def write_capabilities(self, payload) -> None:
        self.capabilities_path.write_text(json.dumps(payload), encoding="utf-8")

    def call(self, method, path, body=None, token=None):
        headers = {}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        data = json.dumps(body).encode("utf-8") if body is not None else None
        if data is not None:
            headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.base + path, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def decide(self, request_id, decision, revision=1, reason="__unset__",
               item_id=ITEM_ID, digest=VIEW_DIGEST, token=None):
        payload = {"request_id": request_id, "decision": decision,
                   "revision": revision, "digest": digest}
        if reason != "__unset__":
            payload["reason"] = reason
        return self.call("POST", "/v1/mobile-approvals/%s/decision" % item_id,
                         payload, token=token or self.token)

    def history(self, item_id=ITEM_ID, query="", token=None):
        return self.call("GET", "/v1/mobile-approvals/%s/decisions%s" % (item_id, query),
                         token=token or self.token)

    def item_patch(self, view, apply_result=REJECT_APPLY):
        return contextlib.ExitStack()

    def _patched(self, stack, view, apply_result=REJECT_APPLY):
        stack.enter_context(patch.object(self.bridge, "detail", return_value=view))
        stack.enter_context(patch.object(self.bridge, "_apply", return_value=apply_result))
        return stack

    # -- switch off ------------------------------------------------------

    def test_switch_off_refuses_reason_and_disables_history(self):
        self.write_capabilities({"schema_version": 1, "capabilities": {}})
        view = make_view()
        with self._patched(contextlib.ExitStack(), view):
            status, body = self.decide("req-off", "reject", reason="太贵了")
            self.assertEqual((status, body["error"]), (400, "reason_not_allowed"))
            self.assertEqual(body["code"], "reason_not_allowed")
            # Old four-field clients keep working, byte-stable receipt modulo
            # the two allowed null keys.
            status, receipt = self.decide("req-off-old", "reject")
            self.assertEqual(status, 200)
            self.assertEqual(set(receipt), RECEIPT_KEYS)
            self.assertIsNone(receipt["reason"])
            self.assertIsNone(receipt["reason_sha256"])
            self.assertEqual(receipt["status"], "rejected")
            status, again = self.call("GET", "/v1/mobile-approval-decisions/req-off-old",
                                      token=self.token)
            self.assertEqual((status, again), (200, receipt))
        status, body = self.history()
        self.assertEqual((status, body["error"], body["code"]),
                         (404, "capability_disabled", "capability_disabled"))

    def test_switch_off_history_never_touches_storage(self):
        self.write_capabilities({"schema_version": 1, "capabilities": {}})
        fresh_root = self.tmp / "fresh-data"
        os.environ["JARVIS_DATA_ROOT"] = str(fresh_root)
        self.gateway.mobile_approvals = None
        status, body = self.history()
        self.assertEqual((status, body["error"]), (404, "capability_disabled"))
        self.assertIsNone(self.gateway.mobile_approvals)
        self.assertFalse((fresh_root / "mobile-approvals.db").exists())

    def test_switch_off_allows_reasonless_reject_and_switch_on_again(self):
        """The same old-style request works in both switch states."""
        for state in ("off", "on"):
            self.write_capabilities({"schema_version": 1,
                                     "capabilities": {"approval_reason_v1": {"state": state}}})
            item = "apr-" + ("e" if state == "off" else "f") * 32
            with self._patched(contextlib.ExitStack(), make_view(item)):
                status, receipt = self.decide("req-%s" % state, "reject", item_id=item)
                self.assertEqual(status, 200)
                self.assertEqual(set(receipt), RECEIPT_KEYS)
                self.assertIsNone(receipt["reason"])
                self.assertIsNone(receipt["reason_sha256"])

    # -- reason validation -----------------------------------------------

    def test_approve_with_reason_is_refused(self):
        view = make_view()
        with self._patched(contextlib.ExitStack(), view, APPROVE_APPLY):
            status, body = self.decide("req-ap", "approve", reason="算了")
            self.assertEqual((status, body["error"]), (400, "reason_not_allowed"))
            # An approve without reason is still fine, with null reason keys.
            status, receipt = self.decide("req-ap2", "approve")
            self.assertEqual((status, receipt["status"]), (200, "executed"))
            self.assertIsNone(receipt["reason"])

    def test_invalid_reasons_are_refused_with_invalid_reason(self):
        view = make_view()
        good_views = [make_view(revision=1), make_view(revision=2), make_view(revision=3)]
        with self._patched(contextlib.ExitStack(), view):
            for bad in ("", "   \n\t  ", "bad\x00null", "carriage\rreturn",
                        "x" * 501, 123, "\ud800"):
                status, body = self.decide("req-bad", "reject", reason=bad)
                self.assertEqual((status, body["error"]), (400, "invalid_reason"), bad)
        # Valid: 500 codepoints, embedded newline, whitespace padding. Each on
        # its own item revision, since a revision is decided once.
        with contextlib.ExitStack() as stack:
            for index, good in enumerate(("字" * 500, "太贵了\n下个月再说", "  太贵了  ")):
                stack.enter_context(patch.object(self.bridge, "detail",
                                                 return_value=good_views[index]))
                status, body = self.decide("req-good-%d" % index, "reject",
                                           revision=index + 1, reason=good)
                self.assertEqual(status, 200, good)
                self.assertEqual(body["reason"], good)
                self.assertEqual(body["reason_sha256"], nfc_sha256(good))

    def test_reason_receipt_echoes_original_and_nfc_digest(self):
        view = make_view()
        decomposed = "e\u0301xpensive"
        with self._patched(contextlib.ExitStack(), view):
            status, receipt = self.decide("req-nfc", "reject", reason=decomposed)
            self.assertEqual(status, 200)
            # The receipt echoes the text as submitted; the sha is over the
            # trimmed NFC form.
            self.assertEqual(receipt["reason"], decomposed)
            self.assertEqual(receipt["reason_sha256"], nfc_sha256(decomposed))
            self.assertEqual(receipt["reason_sha256"],
                             hashlib.sha256("éxpensive".encode("utf-8")).hexdigest())

    def test_reason_conflicts_and_idempotent_replay(self):
        view = make_view()
        captured = io.StringIO()
        with self._patched(contextlib.ExitStack(), view):
            with contextlib.redirect_stderr(captured):
                payload = {"request_id": "req-1", "decision": "reject",
                           "revision": 1, "digest": VIEW_DIGEST, "reason": "太贵了"}
                status, first = self.call("POST", "/v1/mobile-approvals/%s/decision" % ITEM_ID,
                                          payload, token=self.token)
                self.assertEqual(status, 200)
                status, replay = self.call("POST", "/v1/mobile-approvals/%s/decision" % ITEM_ID,
                                           payload, token=self.token)
                self.assertEqual((status, replay), (200, first))
                # Same request_id, different reason: payload conflict.
                status, body = self.decide("req-1", "reject", reason="不需要")
                self.assertEqual((status, body["error"]), (409, "request_id_payload_conflict"))
                # Same request_id, reason dropped (old client replay): conflict.
                status, body = self.decide("req-1", "reject")
                self.assertEqual((status, body["error"]), (409, "request_id_payload_conflict"))
        stderr = captured.getvalue()
        for secret in ("太贵了", "不需要", "e\u0301xpensive"):
            self.assertNotIn(secret, stderr)
        self.assertIn("route=mobile_approvals", stderr)

    # -- decision history --------------------------------------------------

    def test_history_ordering_fields_and_pagination(self):
        reasons = {"req-r1": "第一次：太贵", "req-r2": "第二次：再想想", "req-r3": "第三次：不需要"}
        views = [make_view(revision=1), make_view(revision=2), make_view(revision=3)]
        receipts = {}
        with contextlib.ExitStack() as stack:
            self._patched(stack, views[0])
            for index, request_id in enumerate(("req-r1", "req-r2", "req-r3")):
                if index:
                    stack.enter_context(patch.object(self.bridge, "detail", return_value=views[index]))
                status, receipts[request_id] = self.decide(request_id, "reject",
                                                           revision=index + 1,
                                                           reason=reasons[request_id])
                self.assertEqual(status, 200)
                time.sleep(0.002)
        status, page = self.history()
        self.assertEqual(status, 200)
        self.assertEqual([item["request_id"] for item in page["items"]],
                         ["req-r3", "req-r2", "req-r1"])
        self.assertIsNone(page["next_cursor"])
        for item in page["items"]:
            self.assertEqual(item, receipts[item["request_id"]])
            self.assertEqual(item["reason"], reasons[item["request_id"]])
        # limit + opaque cursor walk
        status, page = self.history(query="?limit=2")
        self.assertEqual(status, 200)
        self.assertEqual([item["request_id"] for item in page["items"]], ["req-r3", "req-r2"])
        self.assertTrue(page["next_cursor"])
        status, page2 = self.history(query="?cursor=" + urllib.request.quote(page["next_cursor"]))
        self.assertEqual((status, [i["request_id"] for i in page2["items"]]), (200, ["req-r1"]))
        self.assertIsNone(page2["next_cursor"])

    def test_history_parameter_validation(self):
        for query in ("?limit=0", "?limit=51", "?limit=abc", "?limit=", "?foo=1",
                      "?cursor=not-a-cursor", "?limit=1&limit=2"):
            status, body = self.history(query=query)
            self.assertEqual((status, body["error"]), (400, "invalid_request"), query)
        status, body = self.history(query="?limit=50")
        self.assertEqual((status, body["items"]), (200, []))
        self.assertIsNone(body["next_cursor"])
        # An item without decisions has an empty history, not a 404.
        status, body = self.history(item_id=OTHER_ITEM_ID)
        self.assertEqual((status, body), (200, {"items": [], "next_cursor": None}))

    def test_history_cursor_rejects_surrogate_anchor_ids(self):
        """A lone surrogate decodes as a str and then breaks the SQLite bind."""
        raw = '{"a": 1790000000, "r": "\\ud800"}'.encode("ascii")
        token = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        status, body = self.history(query="?cursor=" + urllib.parse.quote(token))
        self.assertEqual((status, body["error"]), (400, "invalid_request"))

    def test_history_cursor_rejects_non_finite_anchors(self):
        """json.loads accepts NaN/Infinity literals; the cursor must not.

        A forged token with a non-finite ``a`` member is an invalid request,
        never a value handed to SQLite pagination comparisons.
        """
        for anchor_json in ("NaN", "Infinity", "-Infinity", "1e999", "-1e999"):
            token = forge_cursor(anchor_json)
            status, body = self.history(query="?cursor=" + urllib.request.quote(token))
            self.assertEqual((status, body["error"]), (400, "invalid_request"),
                             anchor_json)
        # Sanity: a well-formed finite cursor token is still accepted (it
        # simply pages past every row here).
        good = forge_cursor("1790000000.5")
        status, body = self.history(query="?cursor=" + urllib.request.quote(good))
        self.assertEqual((status, body["items"]), (200, []))
        self.assertIsNone(body["next_cursor"])

    def test_history_cursor_rejects_huge_integer_anchors(self):
        """R3: a forged token inside the 512-char bound can carry a
        310-digit JSON integer; it passes the type check but overflows the
        float conversion behind math.isfinite.  Every forged cursor is a
        400 invalid_request, never an unhandled OverflowError (which the
        gateway would turn into a dropped connection)."""
        for digits in (310, 1000):
            token = forge_cursor("9" * digits)
            status, body = self.history(query="?cursor=" + urllib.request.quote(token))
            self.assertEqual((status, body["error"]), (400, "invalid_request"),
                             "digits=%d len=%d" % (digits, len(token)))
        # Sanity: an integer anchor inside double range still pages (it
        # simply pages past every row here).
        good = forge_cursor("1790000000")
        status, body = self.history(query="?cursor=" + urllib.request.quote(good))
        self.assertEqual((status, body["items"]), (200, []))
        self.assertIsNone(body["next_cursor"])

    def test_history_limit_accepts_ascii_digits_only(self):
        """R3: str.isdigit() admits Unicode digits that int() refuses (the
        superscript two) or reads as a different value (Arabic-Indic nine),
        and an overlong digit string hits the interpreter's integer string
        conversion limit; all of them are 400 invalid_request, and the
        limit whitelist is ASCII decimal digits only."""
        for value in ("\u00b2", "\u0669", "9" * 5000):
            status, body = self.history(
                query="?limit=" + urllib.request.quote(value))
            self.assertEqual((status, body["error"]), (400, "invalid_request"),
                             value[:8])
        # Sanity: plain ASCII digits inside 1..50 still work.
        status, body = self.history(query="?limit=2")
        self.assertEqual(status, 200)

    def test_history_is_capability_gated_per_device(self):
        self.write_capabilities({"schema_version": 1, "capabilities": {
            "approval_reason_v1": {"state": "rollout", "devices": ["watch-1"]}}})
        status, _ = self.history()
        self.assertEqual(status, 200)
        self.write_capabilities({"schema_version": 1, "capabilities": {
            "approval_reason_v1": {"state": "rollout", "devices": ["someone-else"]}}})
        status, body = self.history()
        self.assertEqual((status, body["error"]), (404, "capability_disabled"))

    def test_history_shares_the_mobile_approvals_rate_bucket(self):
        # The history route reuses the mobile_approvals bucket, which is not
        # listed in RATE_LIMITS and therefore gets the 60/min default.
        budget = wg.RATE_LIMITS.get("mobile_approvals", 60)
        statuses = [self.history()[0] for _ in range(budget)]
        self.assertEqual(set(statuses), {200})
        status, body = self.history()
        self.assertEqual((status, body["error"]), (429, "rate_limited"))

    # -- payload strictness ------------------------------------------------

    def test_decision_payload_stays_strict_with_reason_enabled(self):
        view = make_view()
        with self._patched(contextlib.ExitStack(), view):
            for payload in (
                {"request_id": "x", "decision": "reject", "revision": 1, "reason": "r"},
                {"request_id": "x", "decision": "reject", "revision": 1,
                 "digest": VIEW_DIGEST, "reason": "r", "extra": 1},
                ["not", "a", "dict"],
            ):
                status, body = self.call("POST", "/v1/mobile-approvals/%s/decision" % ITEM_ID,
                                         payload, token=self.token)
                self.assertEqual((status, body["error"]), (400, "invalid_request"), payload)
            # JSON null reason counts as absent.
            status, receipt = self.decide("req-null", "reject", reason=None)
            self.assertEqual((status, receipt["reason"]), (200, None))
            # A garbage decision with a reason is an invalid decision.
            status, body = self.decide("req-foo", "banana", reason="r")
            self.assertEqual((status, body["error"]), (400, "invalid_decision"))

    # -- storage migration ---------------------------------------------------

    def test_migration_adds_columns_and_old_rows_stay_null(self):
        # Build a database exactly as the baseline bridge left it, under a
        # root the setUp fixture has not touched yet.
        old_root = self.tmp / "old-data"
        old_root.mkdir()
        db_path = old_root / "mobile-approvals.db"
        old_receipt = {"request_id": "req-old", "decision": "reject",
                       "kind": "execution_approval", "id": ITEM_ID, "revision": 1,
                       "digest": VIEW_DIGEST, "accepted_at": "2026-11-01T00:00:00Z",
                       "completed_at": "2026-11-01T00:00:01Z", "status": "rejected",
                       "effect": "none", "error_code": None}
        with sqlite3.connect(db_path) as db:
            db.executescript(OLD_DDL)
            db.execute("INSERT INTO mobile_approval_requests VALUES(?,?,?,?,?,?,?,?,?,?)",
                       ("req-old", "execution_approval", ITEM_ID, "sha256:" + "d" * 64,
                        "reject", "rejected", json.dumps(old_receipt), "watch-1",
                        1790000000.0, 1790000001.0))
        # Opening the bridge migrates both tables.
        self.bridge = MobileApprovalBridge(old_root, policy_root=old_root,
                                           device_lookup=None)
        self.gateway.mobile_approvals = self.bridge
        with sqlite3.connect(db_path) as db:
            for table in ("mobile_approval_requests", "mobile_approval_item_claims"):
                columns = {row[1] for row in db.execute('PRAGMA table_info("%s")' % table)}
                self.assertIn("reason", columns, table)
                self.assertIn("reason_sha256", columns, table)
            row = db.execute("SELECT reason, reason_sha256 FROM mobile_approval_requests"
                             " WHERE request_id='req-old'").fetchone()
            self.assertEqual(row, (None, None))
        # The pre-migration decision replays idempotently. The early replay
        # path returns the stored receipt_json byte-for-byte, so a row written
        # before the feature legitimately carries no new keys ("不含新键" is
        # the allowed alternative to "新键为 null").
        with self._patched(contextlib.ExitStack(), make_view()):
            status, receipt = self.decide("req-old", "reject")
        self.assertEqual(status, 200)
        self.assertEqual(receipt, old_receipt)
        # A new decision on a later revision stores the reason and shows up in
        # the history next to the old one.
        with self._patched(contextlib.ExitStack(), make_view(revision=2)):
            status, new_receipt = self.decide("req-new", "reject", revision=2, reason="重新看过，还是太贵")
            self.assertEqual(status, 200)
        status, page = self.history()
        self.assertEqual(status, 200)
        self.assertEqual([item["request_id"] for item in page["items"]], ["req-new", "req-old"])
        self.assertEqual(page["items"][0]["reason"], "重新看过，还是太贵")
        self.assertIsNone(page["items"][1]["reason"])


if __name__ == "__main__":
    unittest.main()


class PlainWordsOnTheCard(unittest.TestCase):
    """Sir 2026-11-14:发给他的卡片不许出现术语,必须写清五件事。

    是什么 / 为什么问我 / 同意会怎样 / 拒绝会怎样 / 我的建议。
    "需要强认证"这类话不许再出现,按钮也不许因为"状态不明"就全灰掉。
    """

    def _view(self, **over):
        import mobile_approval_bridge as mab
        bridge = mab.MobileApprovalBridge.__new__(mab.MobileApprovalBridge)
        task = {"task_id": "t-0fe7d70aaedc", "revision": 1,
                "state": "waiting_sir", "error": "unknown",
                "title": mab._AGENT_BOILERPLATE + "，只完成 CEO 计划的这一步。",
                "state_seq": 7}
        task.update(over)
        return bridge._task_view(task)

    def test_the_agent_work_order_is_not_the_title(self):
        view = self._view()
        self.assertNotIn("执行岗位", view["summary"])
        self.assertNotIn("CEO 计划", view["summary"])

    def test_the_card_says_what_why_each_outcome_and_advice(self):
        human = self._view()["human"]
        for key in ("what", "why", "if_approve", "if_reject", "advice"):
            self.assertTrue(str(human[key]).strip(), key)
        self.assertIn("确定", human["why"])  # 说人话:拿不到确定的结果

    def test_both_choices_are_offered_even_when_the_state_is_unclear(self):
        view = self._view()
        self.assertEqual(view["allowed_actions"], ["approve", "reject"])
        self.assertFalse(view["requires_strong_auth"], "登录即权限,不该再要强认证")

    def test_the_what_comes_from_the_brief_when_the_title_is_agent_boilerplate(self):
        view = self._view(brief=(
            "你是 JARVIS 公司里的执行岗位，只完成 CEO 计划的这一步。\n"
            "当前日期时间（Asia/Shanghai，主机注入）：2026-11-14 13:08 CST\n"
            "总任务（Sir 的原话，是指令）：把这周的拼多多订单整理成表\n"
            "第 2 步（executor）：抓取订单列表并核对金额"))
        self.assertIn("抓取订单列表", view["summary"])
        self.assertLessEqual(len(view["summary"]), 60)
        self.assertIn("拼多多订单", view["human"]["context"])
        self.assertNotIn("执行岗位", view["summary"])

    def test_a_rejected_review_gets_its_own_advice(self):
        human = self._view(error="redteam_rejected")["human"]
        self.assertIn("评审", human["advice"])
        self.assertIn("改一版", human["if_reject"])

    def test_no_jargon_on_the_visible_fields(self):
        view = self._view()
        visible = " ".join([view["summary"], view["human"]["why"]])
        for jargon in ("强认证", "handoff", "digest", "revision", "state_seq"):
            self.assertNotIn(jargon, visible)
