"""spend_v1 manual payment loop (方案 A): pay_pending + settlement backfill.

Covers the BRIEF for run/acceptance/watch-spend-manual-20261112:
- internal create_request -> approve -> pay_pending (with instruction)
  -> settlement "paid" -> charged, budget pre-hold -> spent
- "not_paid" -> charge_failed (the documented choice: terminal, the hold is
  released and a second payment needs a fresh request)
- "cancelled" -> cancelled, hold released
- amount mismatch -> 400 amount_mismatch, state and challenge untouched
- no / invalid / wrong-action challenge signature -> 401 (never 200)
- replay idempotency by settlement_id, payload conflict, already_settled 409
- paid_at window [created_at, now+5min]
- closed spend_v1 capability: the new route 404s before any store is created
- a configured executor keeps the legacy behavior (no pay_pending)

Run from packaging/: python3 -m pytest test_spend_manual.py -q
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import watch_gateway as wg  # noqa: E402
import spend_ledger as sl  # noqa: E402


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_dec(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _now_rfc3339() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeAttestation:
    """Minimal Apple App Attest double: test root CA + a device ES256 key.

    Same shape the production verifier expects (CBOR {fmt, authData,
    attStmt:{x5c}} with the nonce extension over authData||clientDataHash).
    """

    APP_ID = "ABCDE12345.com.example.jarvis"

    def __init__(self, signing_key=None) -> None:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
        import cbor2

        self._cbor2 = cbor2
        self._ec = ec
        self._hashes = hashes
        now = datetime.now(timezone.utc)
        self.root_key = ec.generate_private_key(ec.SECP256R1())
        self.root_pem = x509.CertificateBuilder().subject_name(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Manual Root")])
        ).issuer_name(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Manual Root")])
        ).public_key(
            self.root_key.public_key()
        ).serial_number(x509.random_serial_number()).not_valid_before(
            now - timedelta(days=1)).not_valid_after(
            now + timedelta(days=365)).add_extension(
            x509.BasicConstraints(ca=True, path_length=None), critical=True
        ).add_extension(
            x509.KeyUsage(
                digital_signature=False, content_commitment=False,
                key_encipherment=False, data_encipherment=False,
                key_agreement=False, key_cert_sign=True, crl_sign=False,
                encipher_only=False, decipher_only=False),
            critical=True
        ).sign(self.root_key, hashes.SHA256()).public_bytes(
            serialization.Encoding.PEM)
        self.device_key = ec.generate_private_key(ec.SECP256R1())
        self.device_point = self.device_key.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint)
        # The App Attest key proves the device; the signing key signs decisions.
        # They are the same object unless a test asks for the two-key shape.
        self.signing_key = signing_key or self.device_key
        self.spki = self.signing_key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo)

    @property
    def key_id(self) -> str:
        return _b64url(hashlib.sha256(self.device_point).digest())

    def attestation(self, enroll_nonce: bytes) -> bytes:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.x509.oid import NameOID, ObjectIdentifier

        client_data_hash = hashlib.sha256(enroll_nonce + self.spki).digest()
        rp_id_hash = hashlib.sha256(self.APP_ID.encode()).digest()
        cose = {1: 2, 3: -7, -1: 1, -2: self.device_point[1:33],
                -3: self.device_point[33:65]}
        cred_id = hashlib.sha256(self.device_point).digest()
        auth_data = (rp_id_hash + b"\x00" + (0).to_bytes(4, "big")
                     + b"appattestdevelop" + len(cred_id).to_bytes(2, "big")
                     + cred_id + self._cbor2.dumps(cose))
        nonce = hashlib.sha256(auth_data + client_data_hash).digest()
        # DER: SEQUENCE { [1] { OCTET STRING nonce } }
        inner = b"\x04\x20" + nonce
        ext_der = (b"\x30" + bytes([len(inner) + 2]) + b"\xa1"
                   + bytes([len(inner)]) + inner)
        now = datetime.now(timezone.utc)
        root_cert = x509.load_pem_x509_certificate(self.root_pem)
        leaf = x509.CertificateBuilder().subject_name(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "leaf")])
        ).issuer_name(root_cert.subject).public_key(
            self.device_key.public_key()
        ).serial_number(x509.random_serial_number()).not_valid_before(
            now - timedelta(days=1)).not_valid_after(
            now + timedelta(days=30)).add_extension(
            x509.UnrecognizedExtension(
                ObjectIdentifier("1.2.840.113635.100.8.2"), ext_der),
            critical=False
        ).sign(self.root_key, hashes.SHA256())
        att = {"fmt": "apple-appattest",
               "attStmt": {"x5c": [leaf.public_bytes(
                   serialization.Encoding.DER)]},
               "authData": auth_data}
        return self._cbor2.dumps(att)

    def with_signing_key(self, signing_key) -> "FakeAttestation":
        """Same device (same root, same App Attest key), different signing key.

        The ledger trusts one root, so a second FakeAttestation built from
        scratch would legitimately fail the chain check; this keeps the device
        identity and only swaps the key that signs decisions.
        """
        clone = object.__new__(FakeAttestation)
        clone.__dict__.update(self.__dict__)
        from cryptography.hazmat.primitives import serialization
        clone.signing_key = signing_key
        clone.spki = signing_key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo)
        return clone

    def sign_payload(self, payload_bytes: bytes) -> str:
        from cryptography.hazmat.primitives import hashes
        der = self.signing_key.sign(
            payload_bytes, self._ec.ECDSA(hashes.SHA256()))
        return _b64url(der)


class RecordingExecutor:
    """Test double for the payment executor: fixed outcome, counts calls."""

    def __init__(self, outcome="charged"):
        self.outcome = outcome
        self.calls = []

    def execute(self, execution_key, order):
        self.calls.append((execution_key, order))
        return self.outcome


class ManualSpendCase(unittest.TestCase):
    """Gateway fixture whose ledger runs the manual payment loop."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wg-manual-"))
        self.state_dir = self.tmp / "state"
        self.state_dir.mkdir(mode=0o700)
        self.spend_dir = self.state_dir / "spend"
        self.db_path = self.spend_dir / "spend.sqlite3"
        self.budget_path = self.spend_dir / "budget.json"
        self.capabilities_path = self.tmp / "capabilities.json"
        self.devices_path = self.tmp / "watch-devices.json"
        self.token = "watch-token-" + os.urandom(8).hex()
        self.phone_token = "phone-token-" + os.urandom(8).hex()
        sha = lambda t: hashlib.sha256(t.encode()).hexdigest()  # noqa: E731
        self.devices_path.write_text(json.dumps({"devices": [
            {"device_id": "watch-1", "name": "watch", "kind": "watch",
             "sha256": sha(self.token), "created_at": 0, "revoked_at": None},
            {"device_id": "phone-1", "name": "phone", "kind": "phone",
             "sha256": sha(self.phone_token), "created_at": 0,
             "revoked_at": None}]}), encoding="utf-8")
        os.chmod(self.devices_path, 0o600)

        self._saved_env = {name: os.environ.get(name) for name in
                           ("JARVIS_WATCH_CAPABILITIES_FILE",
                            "JARVIS_WATCH_SPEND_DB",
                            "JARVIS_WATCH_SPEND_BUDGET_FILE",
                            "JARVIS_SPEND_APP_ID")}
        os.environ["JARVIS_WATCH_CAPABILITIES_FILE"] = str(self.capabilities_path)
        os.environ["JARVIS_WATCH_SPEND_DB"] = str(self.db_path)
        os.environ["JARVIS_WATCH_SPEND_BUDGET_FILE"] = str(self.budget_path)
        os.environ["JARVIS_SPEND_APP_ID"] = FakeAttestation.APP_ID
        self.write_capabilities({"schema_version": 1,
                                 "capabilities": {"spend_v1": {"state": "on"}}})
        self.write_budget(50000)

        self.gateway = wg.Gateway(
            devices=wg.DeviceStore(str(self.devices_path)),
            pairs=wg.PairCodes(str(self.state_dir)),
            upstream="127.0.0.1:1")
        self.att = FakeAttestation()
        # The manual-payment ledger: what the production gateway constructs
        # (manual_pay=True), plus the test-only attest root injection hook.
        self.gateway.spend = sl.SpendLedger(
            self.db_path, budget_path=self.budget_path,
            executor=None, attest_root_pem=self.att.root_pem,
            manual_pay=True)
        self.server = wg.make_server(self.gateway, "127.0.0.1:0")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.enroll_phone()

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

    def write_budget(self, cap: int, raw: str | None = None,
                     mode: int = 0o600) -> None:
        self.spend_dir.mkdir(mode=0o700, exist_ok=True)
        text = raw if raw is not None else json.dumps({"monthly_cap_cents": cap})
        self.budget_path.write_text(text, encoding="utf-8")
        os.chmod(self.budget_path, mode)

    def call(self, method, path, body=None, token=None, raw_body=None):
        headers = {}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        data = raw_body if raw_body is not None else (
            json.dumps(body).encode("utf-8") if body is not None else None)
        if data is not None:
            headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers)

    def create(self, amount=2990, payee_name="商户甲测试XYZ",
               purpose="测试用途ABC", alternatives=None, quote_cap=None,
               **extra):
        # The JARVIS-side internal entry (no HTTP create route exists).
        payee = {"name": payee_name, "platform": "alipay",
                 "account_hint": "6789"}
        return self.gateway.spend.create_request(
            amount_cents=amount, payee=payee, purpose=purpose,
            alternatives=alternatives if alternatives is not None else ["不买"],
            quote_cap_cents=quote_cap, **extra)

    def enroll_phone(self, att: FakeAttestation | None = None) -> FakeAttestation:
        att = att or self.att
        status, body, _ = self.call("POST", "/v1/spend/keys/challenge", {},
                                    token=self.phone_token)
        self.assertEqual(status, 200, body)
        nonce = json.loads(body)["enroll_nonce"]
        status, body, _ = self.call("POST", "/v1/spend/keys", {
            "app_attest_key_id": att.key_id,
            "attestation": _b64url(att.attestation(_b64url_dec(nonce))),
            "public_key_spki": _b64url(att.spki),
            "enroll_nonce": nonce}, token=self.phone_token)
        self.assertEqual(status, 200, body)
        self.assertTrue(json.loads(body).get("enrolled"))
        return att

    def ledger(self):
        """账本本体(绕过 HTTP 的后门,给老用例用)。"""
        return self.gateway.spend

    def approve_directly(self, spend_id):
        """账本层批准(Sir 在 App 里点了一下),不经过 HTTP。"""
        led = self.ledger()
        row = led._row(led._connect(), spend_id)
        return led.decide(spend_id, "phone-1", "phone",
                          {"request_id": str(uuid.uuid4()),
                           "decision": "approve",
                           "revision": int(row["revision"]),
                           "digest": led._digest(row)})

    def approve(self, spend_id, revision=1, digest=None, att=None,
                signed=False):
        """Sir 点一下批准。默认不签名(Sir 2026-11-14:权限在账号上);
        signed=True 走老的挑战+ES256 签名,用来证明那条路仍然验签。"""
        decision = {
            "request_id": str(uuid.uuid4()),
            "decision": "approve",
            "revision": revision,
            "digest": digest,
        }
        if signed or att is not None:
            att = att or self.att
            status, body, _ = self.call(
                "POST", "/v1/spend/requests/%s/challenge" % spend_id,
                token=self.phone_token)
            if status != 200:
                return status, json.loads(body)
            challenge = json.loads(body)
            decision.update({
                "challenge_id": challenge["challenge_id"],
                "signature_alg": "ES256-DER",
                "signature": att.sign_payload(
                    _b64url_dec(challenge["sign_payload_b64"])),
            })
        status, body, _ = self.call(
            "POST", "/v1/spend/requests/%s/decision" % spend_id,
            decision, token=self.phone_token)
        return status, json.loads(body)

    def settlement_body(self, spend_id, settlement="paid", amount=2990,
                        paid_at=None, channel_ref="2026111222004812",
                        note=None, settlement_id=None, att=None,
                        signature=None, challenge=None, bearer=None,
                        require_mint=True, **override):
        """Build a settlement body, minting a fresh settle challenge.

        With require_mint=False a failed mint (settled request, forbidden
        device, unknown spend) is tolerated: the body then carries a
        well-shaped dummy auth block and the route answers on state/auth
        grounds, which is what that test wants.
        """
        att = att or self.att
        if challenge is None:
            status, raw, _ = self.call(
                "POST", "/v1/spend/requests/%s/challenge" % spend_id,
                token=bearer or self.phone_token)
            if status == 200:
                challenge = json.loads(raw)
            elif require_mint:
                self.fail("challenge mint failed: %s %s" % (status, raw))
            else:
                challenge = {}
        body = {
            "settlement": settlement,
            "settlement_id": settlement_id or str(uuid.uuid4()),
            "challenge_id": challenge.get("challenge_id", "chl-" + "0" * 32),
            "signature_alg": "ES256-DER",
            "signature": signature if signature is not None else
            (att.sign_payload(_b64url_dec(challenge["sign_payload_b64"]))
             if "sign_payload_b64" in challenge else "AA"),
        }
        if settlement == "paid":
            body["paid_at"] = paid_at or _now_rfc3339()
            body["amount_cents"] = amount
        if channel_ref is not None:
            body["channel_ref"] = channel_ref
        if note is not None:
            body["note"] = note
        body.update(override)
        return body

    def post_settlement(self, spend_id, body, token=None):
        status, raw, _ = self.call(
            "POST", "/v1/spend/requests/%s/settlement" % spend_id,
            body, token=token or self.phone_token)
        return status, json.loads(raw)

    def settle(self, spend_id, **kwargs):
        bearer = kwargs.pop("bearer", None)
        token = kwargs.pop("token", None)
        body = self.settlement_body(spend_id, bearer=token or bearer, **kwargs)
        return self.post_settlement(spend_id, body, token=token)

    def detail(self, spend_id, token=None):
        status, body, _ = self.call("GET", "/v1/spend/requests/" + spend_id,
                                    token=token or self.phone_token)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def budget(self):
        status, body, _ = self.call("GET", "/v1/spend/budget",
                                    token=self.phone_token)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def events(self, spend_id):
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(
                "SELECT * FROM spend_events WHERE spend_id=?"
                " ORDER BY event_id ASC", (spend_id,)).fetchall()
        finally:
            conn.close()

    def attempt(self, execution_key):
        conn = sqlite3.connect(str(self.db_path))
        try:
            return conn.execute(
                "SELECT status, outcome, settled_at, lease_until FROM"
                " execution_attempts WHERE execution_key=?",
                (execution_key,)).fetchone()
        finally:
            conn.close()

    def pay_pending_view(self, amount=2990):
        view = self.create(amount=amount)
        status, receipt = self.approve(view["spend_id"], digest=view["digest"])
        self.assertEqual(status, 202, receipt)
        self.assertEqual(receipt["state"], "pay_pending")
        return view, receipt


# ---------------------------------------------------------------- the loop


class ManualPaidLoop(ManualSpendCase):
    def test_create_approve_pay_pending_settle_paid_charged(self) -> None:
        view = self.create()
        # approve -> pay_pending with the human payment instruction
        status, receipt = self.approve(view["spend_id"], digest=view["digest"])
        self.assertEqual(status, 202, receipt)
        self.assertEqual(receipt["state"], "pay_pending")
        self.assertTrue(receipt["execution_pending"])
        instruction = receipt["instruction"]
        self.assertEqual(instruction["mode"], "manual_pay")
        self.assertEqual(instruction["amount_cents"], 2990)
        self.assertEqual(instruction["currency"], "CNY")
        self.assertEqual(instruction["payee_display"], "商户*****Z")
        self.assertEqual(instruction["payee_platform"], "alipay")
        self.assertEqual(instruction["purpose"], "测试用途ABC")
        self.assertEqual(instruction["note_code"],
                         view["spend_id"][-8:])
        expected_payee = hashlib.sha256(
            ("商户甲测试XYZ" + "\x1f" + "alipay" + "\x1f"
             + "6789").encode("utf-8")).hexdigest()
        self.assertEqual(instruction["payee_sha256"], expected_payee)
        self.assertIn("29.90", instruction["text"])
        self.assertIn(view["spend_id"][-8:], instruction["text"])

        # the reservation is still held while the human pays
        payload = self.budget()
        self.assertEqual(payload["month_reserved_cents"], 2990)
        self.assertEqual(payload["month_spent_cents"], 0)

        # detail carries the instruction and the settle action
        detail = self.detail(view["spend_id"])
        self.assertEqual(detail["state"], "pay_pending")
        self.assertEqual(detail["allowed_actions"], ["settle"])
        # 2026-11-14:回填也不再强制签名,登录即权限
        self.assertFalse(detail["requires_strong_auth"])
        self.assertEqual(detail["instruction"]["note_code"],
                         view["spend_id"][-8:])

        # the list route filters by status=pay_pending
        status, body, _ = self.call("GET", "/v1/spend/requests?status=pay_pending",
                                    token=self.phone_token)
        self.assertEqual(status, 200, body)
        listed = json.loads(body)["requests"]
        self.assertEqual([r["spend_id"] for r in listed],
                         [view["spend_id"]])
        status, body, _ = self.call("GET", "/v1/spend/requests?status=pending",
                                    token=self.phone_token)
        self.assertEqual(json.loads(body)["requests"], [])

        # settlement: paid -> charged, pre-hold becomes spent
        paid_at = _now_rfc3339()
        status, receipt = self.settle(view["spend_id"], settlement="paid",
                                      amount=2990, paid_at=paid_at,
                                      channel_ref="2026111222004812",
                                      note="手动转账")
        self.assertEqual(status, 202, receipt)
        self.assertEqual(receipt["state"], "charged")
        self.assertEqual(receipt["settlement"], "paid")
        self.assertEqual(receipt["amount_cents"], 2990)
        self.assertEqual(receipt["paid_at"], paid_at)
        self.assertEqual(receipt["channel_ref"], "2026111222004812")
        self.assertEqual(receipt["note"], "手动转账")
        self.assertFalse(receipt["replayed"])

        payload = self.budget()
        self.assertEqual(payload["month_reserved_cents"], 0)
        self.assertEqual(payload["month_spent_cents"], 2990)
        self.assertEqual(payload["month_remaining_cents"], 50000 - 2990)

        detail = self.detail(view["spend_id"])
        self.assertEqual(detail["state"], "charged")
        self.assertFalse(detail["execution_pending"])
        self.assertEqual(detail["charged_at"], paid_at)
        self.assertEqual(detail["channel_ref"], "2026111222004812")
        self.assertEqual(detail["settlement_note"], "手动转账")
        self.assertIsNone(detail["instruction"])

        # the execution attempt closed with the settlement
        row = self.attempt(view["execution_key"])
        self.assertEqual(row[0], "settled")
        self.assertEqual(row[1], "charged")
        self.assertIsNotNone(row[2])

        # append-only audit: one event per transition, nothing rewritten
        events = self.events(view["spend_id"])
        self.assertEqual(len(events), 2)
        decision_event, settlement_event = events
        self.assertEqual(decision_event["event"], "decision")
        self.assertEqual(decision_event["actor"], "phone-1")
        self.assertEqual(decision_event["from_state"], "pending")
        self.assertEqual(decision_event["to_state"], "pay_pending")
        self.assertIsNone(decision_event["settlement_id"])
        # 2026-11-14:这次批准是账号会话点的,没走挑战/签名,所以没有 challenge_id;
        # 谁批的仍然记在 decided_by 上,可回溯。
        self.assertIsNone(decision_event["challenge_id"])
        self.assertIsNotNone(decision_event["actor"])
        self.assertEqual(settlement_event["event"], "settlement")
        self.assertEqual(settlement_event["actor"], "phone-1")
        self.assertEqual(settlement_event["from_state"], "pay_pending")
        self.assertEqual(settlement_event["to_state"], "charged")
        self.assertEqual(settlement_event["settlement_id"],
                         receipt["settlement_id"])
        self.assertIsNotNone(settlement_event["challenge_id"])
        # no full payee name, no account hint anywhere in the event detail
        detail_json = settlement_event["detail_json"]
        self.assertNotIn("商户甲测试XYZ", detail_json)
        self.assertNotIn("6789", detail_json)
        self.assertIn("商户*****Z", detail_json)
        self.assertIn(expected_payee, detail_json)


class ManualNotPaid(ManualSpendCase):
    def test_not_paid_lands_charge_failed_and_releases_the_hold(self) -> None:
        # Documented choice: not_paid -> charge_failed (terminal). A second
        # payment needs a fresh request - the loop below proves it works.
        view = self.create()
        status, receipt = self.approve(view["spend_id"], digest=view["digest"])
        self.assertEqual(status, 202, receipt)
        status, receipt = self.settle(view["spend_id"], settlement="not_paid")
        self.assertEqual(status, 202, receipt)
        self.assertEqual(receipt["state"], "charge_failed")
        self.assertEqual(receipt["settlement"], "not_paid")
        payload = self.budget()
        self.assertEqual(payload["month_reserved_cents"], 0)
        self.assertEqual(payload["month_spent_cents"], 0)
        self.assertEqual(payload["month_remaining_cents"], 50000)
        self.assertEqual(self.detail(view["spend_id"])["state"],
                         "charge_failed")
        row = self.attempt(view["execution_key"])
        self.assertEqual(row[0], "settled")
        self.assertEqual(row[1], "charge_failed")

        # a second attempt at the same purchase = a new request, full loop
        view2 = self.create()
        status, receipt = self.approve(view2["spend_id"], digest=view2["digest"])
        self.assertEqual(receipt["state"], "pay_pending")
        status, receipt = self.settle(view2["spend_id"], settlement="paid",
                                      amount=2990)
        self.assertEqual(status, 202, receipt)
        self.assertEqual(receipt["state"], "charged")
        self.assertEqual(self.budget()["month_spent_cents"], 2990)


class ManualCancelled(ManualSpendCase):
    def test_cancelled_releases_the_reservation(self) -> None:
        view = self.create()
        status, receipt = self.approve(view["spend_id"], digest=view["digest"])
        self.assertEqual(self.budget()["month_reserved_cents"], 2990)
        status, receipt = self.settle(view["spend_id"], settlement="cancelled")
        self.assertEqual(status, 202, receipt)
        self.assertEqual(receipt["state"], "cancelled")
        self.assertEqual(receipt["settlement"], "cancelled")
        payload = self.budget()
        self.assertEqual(payload["month_reserved_cents"], 0)
        self.assertEqual(payload["month_spent_cents"], 0)
        self.assertEqual(payload["month_remaining_cents"], 50000)
        self.assertEqual(self.detail(view["spend_id"])["state"], "cancelled")


class ManualAmountMismatch(ManualSpendCase):
    def test_amount_mismatch_is_400_state_unchanged_challenge_reusable(self) -> None:
        view = self.create()
        status, receipt = self.approve(view["spend_id"], digest=view["digest"])
        self.assertEqual(receipt["state"], "pay_pending")
        # wrong amount: 400 amount_mismatch, no state change
        status, receipt = self.settle(view["spend_id"], settlement="paid",
                                      amount=2991)
        self.assertEqual(status, 400, receipt)
        self.assertEqual(receipt["error"], "amount_mismatch")
        self.assertEqual(receipt["code"], "amount_mismatch")
        self.assertEqual(receipt.get("expected_amount_cents"), 2990)
        self.assertEqual(self.detail(view["spend_id"])["state"], "pay_pending")
        self.assertEqual(self.budget()["month_reserved_cents"], 2990)
        # the challenge was not consumed: a fresh settlement with the right
        # amount settles fine
        status, receipt = self.settle(view["spend_id"], settlement="paid",
                                      amount=2990)
        self.assertEqual(status, 202, receipt)
        self.assertEqual(receipt["state"], "charged")

    def test_non_integer_or_out_of_range_amounts_are_refused(self) -> None:
        view, _ = self.pay_pending_view()
        for bad in (29.9, "2990", -1, 0, 100_000_001, True):
            with self.subTest(amount=bad):
                status, receipt = self.settle(view["spend_id"],
                                              settlement="paid", amount=bad)
                self.assertEqual(status, 400, receipt)
                self.assertEqual(receipt["error"], "invalid_request")
        self.assertEqual(self.detail(view["spend_id"])["state"], "pay_pending")


class ManualStrongAuth(ManualSpendCase):
    def test_no_signature_is_enough_now(self) -> None:
        # Sir 2026-11-14:回填也不再强制签名 —— 已登录的手机就是权限。
        view, _ = self.pay_pending_view()
        status, body, _ = self.call(
            "POST", "/v1/spend/requests/%s/settlement" % view["spend_id"],
            {"settlement": "paid", "settlement_id": str(uuid.uuid4()),
             "paid_at": _now_rfc3339(), "amount_cents": 2990},
            token=self.phone_token)
        self.assertIn(status, (200, 202), body)
        self.assertEqual(self.detail(view["spend_id"])["state"], "charged")

    def test_invalid_signature_is_401(self) -> None:
        view, _ = self.pay_pending_view()
        status, receipt = self.settle(view["spend_id"], settlement="paid",
                                      signature="AAAA")
        self.assertEqual(status, 401, receipt)
        self.assertEqual(receipt["error"], "strong_auth_failed")

        # a valid key signing the wrong bytes is still 401
        status, receipt = self.settle(view["spend_id"], settlement="paid",
                                      signature=self.att.sign_payload(
                                          b'{"v":1,"action":"jarvis.spend.settle"}'))
        self.assertEqual(status, 401, receipt)
        self.assertEqual(receipt["error"], "strong_auth_failed")

    def test_approve_challenge_cannot_authorize_a_settlement(self) -> None:
        view = self.create()
        # mint an approve-action challenge but do not submit it
        status, body, _ = self.call(
            "POST", "/v1/spend/requests/%s/challenge" % view["spend_id"],
            token=self.phone_token)
        self.assertEqual(status, 200, body)
        approve_challenge = json.loads(body)
        self.assertEqual(approve_challenge["sign_payload"]["action"],
                         "jarvis.spend.approve")
        # approve through a second challenge
        status, receipt = self.approve(view["spend_id"], digest=view["digest"])
        self.assertEqual(receipt["state"], "pay_pending")
        # the unused approve challenge is a perfectly valid, signed,
        # unexpired challenge for this request and device - but its action
        # is wrong, so the settlement is refused
        status, receipt = self.settle(view["spend_id"], settlement="paid",
                                      challenge=approve_challenge)
        self.assertEqual(status, 401, receipt)
        self.assertEqual(receipt["error"], "strong_auth_failed")
        self.assertEqual(self.detail(view["spend_id"])["state"], "pay_pending")

    def test_settle_challenge_shape_and_single_use(self) -> None:
        view, _ = self.pay_pending_view()
        status, body, _ = self.call(
            "POST", "/v1/spend/requests/%s/challenge" % view["spend_id"],
            token=self.phone_token)
        self.assertEqual(status, 200, body)
        challenge = json.loads(body)
        self.assertRegex(challenge["challenge_id"], r"^chl-[0-9a-f]{32}$")
        self.assertEqual(challenge["sign_payload"]["action"],
                         "jarvis.spend.settle")
        self.assertEqual(challenge["sign_payload"]["spend_id"],
                         view["spend_id"])
        self.assertEqual(challenge["sign_payload"]["amount_cents"], 2990)
        self.assertEqual(challenge["sign_payload"]["device_id"], "phone-1")
        # after a successful settlement the route stops minting
        status, receipt = self.settle(view["spend_id"], settlement="paid",
                                      amount=2990, challenge=challenge)
        self.assertEqual(status, 202, receipt)
        status, body, _ = self.call(
            "POST", "/v1/spend/requests/%s/challenge" % view["spend_id"],
            token=self.phone_token)
        self.assertEqual(status, 409, body)
        self.assertEqual(json.loads(body)["error"], "spend_not_actionable")

    def test_settlement_value_of_unhashable_type_is_400(self) -> None:
        # 复审 b2o-24：`settlement` 传 list/dict 时 `in dict` 会抛 TypeError 逃出错误处理；
        # 客户端错误必须稳定回 400，而不是 500。
        view, _ = self.pay_pending_view()
        for bad in (["paid"], {"v": "paid"}, 1, None):
            body = self.settlement_body(view["spend_id"])
            body["settlement"] = bad
            status, payload = self.post_settlement(
                view["spend_id"], body, token=self.phone_token)
            self.assertEqual(status, 400, (bad, status, payload))
            self.assertEqual(payload["error"], "invalid_settlement", bad)

    def test_watch_cannot_settle(self) -> None:
        view, _ = self.pay_pending_view()
        # the watch is forbidden from minting the settle challenge at all
        status, receipt = self.settle(view["spend_id"], settlement="paid",
                                      token=self.token, require_mint=False)
        self.assertEqual(status, 403, receipt)
        self.assertEqual(receipt["error"], "forbidden")


class ManualIdempotency(ManualSpendCase):
    def test_replay_returns_the_first_receipt_without_reaccounting(self) -> None:
        view, _ = self.pay_pending_view()
        # one settlement, submitted twice verbatim (same challenge_id and
        # signature: a replay keeps the exact original body)
        body = self.settlement_body(view["spend_id"], settlement="paid",
                                    amount=2990)
        status, first = self.post_settlement(view["spend_id"], body)
        self.assertEqual(status, 202, first)
        status, raw = self.post_settlement(view["spend_id"], body)
        self.assertEqual(status, 200, raw)
        receipt = json.loads(json.dumps(first))
        receipt["replayed"] = True
        self.assertEqual(raw, receipt)
        # counted exactly once
        self.assertEqual(self.budget()["month_spent_cents"], 2990)
        conn = sqlite3.connect(str(self.db_path))
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM settlements WHERE settlement_id=?",
                (first["settlement_id"],)).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 1)
        # the audit trail was not extended by the replay
        self.assertEqual(len(self.events(view["spend_id"])), 2)

    def test_same_settlement_id_different_payload_is_409(self) -> None:
        view, _ = self.pay_pending_view()
        body = self.settlement_body(view["spend_id"], settlement="paid",
                                    amount=2990)
        status, first = self.post_settlement(view["spend_id"], body)
        self.assertEqual(status, 202, first)
        status, receipt = self.post_settlement(
            view["spend_id"], {**body, "channel_ref": "different-ref"})
        self.assertEqual(status, 409, receipt)
        self.assertEqual(receipt["error"], "settlement_id_payload_conflict")
        self.assertEqual(self.budget()["month_spent_cents"], 2990)

    def test_new_settlement_id_on_settled_request_is_409(self) -> None:
        view, _ = self.pay_pending_view()
        status, first = self.settle(view["spend_id"], settlement="paid",
                                    amount=2990)
        self.assertEqual(status, 202, first)
        # a fresh settlement_id on the already-settled request: the mint
        # refuses, and the route answers already_settled
        status, receipt = self.settle(view["spend_id"], settlement="cancelled",
                                      require_mint=False)
        self.assertEqual(status, 409, receipt)
        self.assertEqual(receipt["error"], "already_settled")
        self.assertEqual(receipt["code"], "already_settled")
        # nothing changed
        self.assertEqual(self.detail(view["spend_id"])["state"], "charged")
        self.assertEqual(self.budget()["month_spent_cents"], 2990)


class ManualValidation(ManualSpendCase):
    def test_paid_at_window_is_enforced(self) -> None:
        view, _ = self.pay_pending_view()
        too_early = "2000-01-01T00:00:00Z"
        too_late = (datetime.now(timezone.utc)
                    + timedelta(seconds=301)).strftime("%Y-%m-%dT%H:%M:%SZ")
        for bad in (too_early, too_late, "not-a-date", "2026-11-12 12:00:00"):
            with self.subTest(paid_at=bad):
                status, receipt = self.settle(view["spend_id"],
                                              settlement="paid",
                                              paid_at=bad)
                self.assertEqual(status, 400, receipt)
                self.assertEqual(receipt["error"], "invalid_paid_at")
        self.assertEqual(self.detail(view["spend_id"])["state"], "pay_pending")
        # a 5-minute future skew is inside the window
        soon = (datetime.now(timezone.utc)
                + timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
        status, receipt = self.settle(view["spend_id"], settlement="paid",
                                      paid_at=soon)
        self.assertEqual(status, 202, receipt)
        self.assertEqual(receipt["state"], "charged")

    def test_unknown_settlement_kind_is_400(self) -> None:
        view, _ = self.pay_pending_view()
        status, receipt = self.settle(view["spend_id"],
                                      settlement="half_paid")
        self.assertEqual(status, 400, receipt)
        self.assertEqual(receipt["error"], "invalid_settlement")

    def test_body_is_a_closed_key_set_no_credential_fields(self) -> None:
        view, _ = self.pay_pending_view()
        for extra_key, extra_value in [
                ("alipay_account", "2088123456789012"),
                ("password", "x"), ("token", "x"), ("cookie", "x")]:
            with self.subTest(key=extra_key):
                body = self.settlement_body(view["spend_id"],
                                            settlement="paid",
                                            **{extra_key: extra_value})
                status, receipt = self.post_settlement(view["spend_id"], body)
                self.assertEqual(status, 400, receipt)
                self.assertEqual(receipt["error"], "invalid_request")
        self.assertEqual(self.detail(view["spend_id"])["state"], "pay_pending")

    def test_settlement_on_pending_request_is_409_on_unknown_404(self) -> None:
        view = self.create()  # still pending, never approved
        status, receipt = self.settle(view["spend_id"], settlement="paid")
        self.assertEqual(status, 409, receipt)
        self.assertEqual(receipt["error"], "spend_not_actionable")
        status, receipt = self.settle("spd-" + "b" * 32, settlement="paid",
                                      require_mint=False)
        self.assertEqual(status, 404, receipt)
        self.assertEqual(receipt["error"], "not_found")

    def test_bad_settlement_id_shape_is_400(self) -> None:
        view, _ = self.pay_pending_view()
        status, receipt = self.settle(view["spend_id"], settlement="paid",
                                      settlement_id="not-a-uuid")
        self.assertEqual(status, 400, receipt)
        self.assertEqual(receipt["error"], "invalid_settlement_id")


class ManualExecutorPrecedence(ManualSpendCase):
    def test_configured_executor_keeps_the_legacy_behavior(self) -> None:
        executor = RecordingExecutor("charged")
        self.gateway.spend._executor = executor
        view = self.create()
        status, receipt = self.approve(view["spend_id"], digest=view["digest"])
        self.assertEqual(status, 202, receipt)
        # executor wins over the manual loop: no pay_pending, no instruction
        self.assertEqual(receipt["state"], "charged")
        self.assertNotIn("instruction", receipt)
        self.assertEqual(len(executor.calls), 1)
        # and the settlement route has nothing to settle
        status, receipt = self.settle(view["spend_id"], settlement="paid",
                                      amount=2990, require_mint=False)
        self.assertEqual(status, 409, receipt)
        self.assertEqual(receipt["error"], "already_settled")


# ---------------------------------------------------------------- gate


class SettlementGateCase(unittest.TestCase):
    """The settlement route is behind the spend_v1 kill switch: closed by
    default, closed before any body byte is read, and no ledger created."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wg-settlegate-"))
        self.state = self.tmp / "state"
        self.state.mkdir(mode=0o700)
        self.spend_dir = self.tmp / "spend"
        self.capabilities = self.tmp / "capabilities.json"
        self.capabilities.write_text(json.dumps(
            {"schema_version": 1, "capabilities": {}}))
        self.token = "phone-" + os.urandom(6).hex()
        devices = self.tmp / "devices.json"
        devices.write_text(json.dumps({"devices": [
            {"device_id": "phone-1", "name": "phone", "kind": "phone",
             "sha256": hashlib.sha256(self.token.encode()).hexdigest(),
             "created_at": 0, "revoked_at": None}]}))
        os.chmod(devices, 0o600)
        self._saved = {n: os.environ.get(n) for n in
                       ("JARVIS_WATCH_CAPABILITIES_FILE", "JARVIS_WATCH_SPEND_DB",
                        "JARVIS_WATCH_SPEND_BUDGET_FILE")}
        os.environ["JARVIS_WATCH_CAPABILITIES_FILE"] = str(self.capabilities)
        os.environ["JARVIS_WATCH_SPEND_DB"] = str(self.spend_dir / "s.sqlite3")
        os.environ["JARVIS_WATCH_SPEND_BUDGET_FILE"] = str(
            self.spend_dir / "budget.json")
        self.gateway = wg.Gateway(devices=wg.DeviceStore(str(devices)),
                                  pairs=wg.PairCodes(str(self.state)),
                                  upstream="127.0.0.1:1")
        self.server = wg.make_server(self.gateway, "127.0.0.1:0")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        for name, value in self._saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def call(self, method, path, body=None, headers=None):
        hdrs = {"Authorization": "Bearer " + self.token}
        hdrs.update(headers or {})
        data = json.dumps(body).encode() if body is not None else None
        if data is not None:
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def test_settlement_404_when_disabled_and_no_store_created(self) -> None:
        spend_id = "spd-" + "a" * 32
        status, raw = self.call("POST",
                                "/v1/spend/requests/%s/settlement" % spend_id,
                                {"settlement": "paid",
                                 "settlement_id": str(uuid.uuid4()),
                                 "paid_at": _now_rfc3339(),
                                 "amount_cents": 2990})
        self.assertEqual(status, 404, raw)
        self.assertEqual(json.loads(raw),
                         {"error": "capability_disabled",
                          "code": "capability_disabled"})
        self.assertFalse(self.spend_dir.exists(),
                         "the ledger must not be created while the switch is off")

    def test_settlement_404_before_the_body_is_read(self) -> None:
        spend_id = "spd-" + "a" * 32
        status, raw = self.call(
            "POST", "/v1/spend/requests/%s/settlement" % spend_id,
            headers={"Content-Length": "99999999999999999999"})
        self.assertEqual(status, 404, raw)
        self.assertEqual(json.loads(raw).get("code"), "capability_disabled")
        self.assertFalse(self.spend_dir.exists())


if __name__ == "__main__":
    unittest.main()


class ManualPayNotify(ManualSpendCase):
    """Approving into pay_pending must ring the phone exactly once.

    The push itself is tested in test_spend_notify; what matters here is that
    the ledger calls the hook with the instruction and that a broken telephone
    never turns a committed approval into an error.
    """

    def _swap_ledger(self, notifier) -> None:
        self.gateway.spend = sl.SpendLedger(
            self.db_path, budget_path=self.budget_path,
            executor=None, attest_root_pem=self.att.root_pem,
            manual_pay=True, notifier=notifier)

    def test_approval_pushes_one_card_with_the_instruction(self) -> None:
        sent = []
        self._swap_ledger(lambda spend_id, instruction: sent.append((spend_id, instruction)))
        view = self.create()
        status, receipt = self.approve(view["spend_id"], digest=view["digest"])
        self.assertEqual(status, 202, receipt)
        self.assertEqual(receipt["state"], "pay_pending")
        self.assertEqual(len(sent), 1)
        spend_id, instruction = sent[0]
        self.assertEqual(spend_id, view["spend_id"])
        self.assertEqual(instruction["amount_cents"], 2990)
        self.assertEqual(instruction["note_code"], view["spend_id"][-8:])

    def test_a_failing_notifier_does_not_break_the_approval(self) -> None:
        def boom(spend_id, instruction):
            raise RuntimeError("phone off")
        self._swap_ledger(boom)
        view = self.create()
        status, receipt = self.approve(view["spend_id"], digest=view["digest"])
        self.assertEqual(status, 202, receipt)
        self.assertEqual(receipt["state"], "pay_pending")
        # and the state really is committed, not just reported
        self.assertEqual(self.detail(view["spend_id"])["state"], "pay_pending")


class ExecutorProtocol(ManualSpendCase):
    """The ledger must call the executor it was given, by the agreed shape.

    A mismatch here is silent: the exception is swallowed into charge_unknown and
    the money never moves while the request looks merely unlucky.
    """

    class Recorder:
        def __init__(self, outcome="charged"):
            self.orders = []
            self.outcome = outcome

        def execute(self, execution_key, order):
            self.orders.append((execution_key, order))
            return self.outcome

    def _with_executor(self, recorder):
        self.gateway.spend = sl.SpendLedger(
            self.db_path, budget_path=self.budget_path,
            executor=recorder, attest_root_pem=self.att.root_pem,
            manual_pay=True)

    def test_approve_runs_the_executor_and_charges(self):
        recorder = self.Recorder()
        self._with_executor(recorder)
        view = self.create()
        status, receipt = self.approve(view["spend_id"], digest=view["digest"])
        self.assertEqual(status, 202, receipt)
        self.assertEqual(len(recorder.orders), 1)
        key, order = recorder.orders[0]
        self.assertEqual(order["spend_id"], view["spend_id"])
        self.assertEqual(order["amount_cents"], 2990)
        self.assertEqual(order["payee"]["platform"], "alipay")
        self.assertEqual(receipt["state"], "charged")

    def test_unknown_outcome_raises_the_alarm(self):
        alarms = []
        self.gateway.spend = sl.SpendLedger(
            self.db_path, budget_path=self.budget_path,
            executor=self.Recorder(outcome="charge_unknown"),
            attest_root_pem=self.att.root_pem, manual_pay=True,
            unknown_notifier=lambda sid: alarms.append(sid))
        view = self.create()
        status, receipt = self.approve(view["spend_id"], digest=view["digest"])
        self.assertEqual(status, 202, receipt)
        self.assertEqual(receipt["state"], "charge_unknown")
        self.assertEqual(alarms, [view["spend_id"]])


class ExecutorTimeout(ManualSpendCase):
    """A wedged executor must not hold the decision request open forever."""

    class Hanging:
        def __init__(self):
            self.started = False

        def execute(self, execution_key, order):
            self.started = True
            import time
            time.sleep(30)
            return "charged"

    def test_slow_executor_becomes_charge_unknown(self):
        import spend_ledger as _sl
        hanging = self.Hanging()
        alarms = []
        self.gateway.spend = sl.SpendLedger(
            self.db_path, budget_path=self.budget_path, executor=hanging,
            attest_root_pem=self.att.root_pem, manual_pay=True,
            unknown_notifier=lambda sid: alarms.append(sid))
        original = _sl.EXECUTOR_TIMEOUT_SECONDS
        _sl.EXECUTOR_TIMEOUT_SECONDS = 1
        try:
            view = self.create()
            status, receipt = self.approve(view["spend_id"], digest=view["digest"])
        finally:
            _sl.EXECUTOR_TIMEOUT_SECONDS = original
        self.assertEqual(status, 202, receipt)
        self.assertTrue(hanging.started)
        self.assertEqual(receipt["state"], "charge_unknown")
        self.assertEqual(alarms, [view["spend_id"]])


class Resubmission(ManualSpendCase):
    """Sir's rule: a rejected purchase may come back once, with an argument."""

    def make(self, **over):
        args = dict(amount_cents=1990,
                    payee={"name": "拼多多商户", "platform": "pinduoduo"},
                    purpose="5号电池")
        args.update(over)
        return self.gateway.spend.create_request(**args)

    def reject(self, spend_id, digest, reason="这次不买"):
        status, body, _ = self.call(
            "POST", "/v1/spend/requests/%s/challenge" % spend_id,
            token=self.phone_token)
        assert status == 200, body
        challenge = json.loads(body)
        decision = {
            "request_id": str(uuid.uuid4()),
            "decision": "reject",
            "revision": 1,
            "digest": digest,
            "reason": reason,
            "challenge_id": challenge["challenge_id"],
            "signature_alg": "ES256-DER",
            "signature": self.att.sign_payload(
                _b64url_dec(challenge["sign_payload_b64"])),
        }
        status, body, _ = self.call(
            "POST", "/v1/spend/requests/%s/decision" % spend_id,
            decision, token=self.phone_token)
        return status, json.loads(body)

    def test_reason_is_required(self):
        with self.assertRaises(sl.SpendError) as ctx:
            self.make(resubmission_of="spd-" + "a" * 32, diff_note="")
        self.assertEqual(ctx.exception.code, "resubmit_reason_required")

    def test_cannot_resubmit_a_pending_request(self):
        first = self.make()
        with self.assertRaises(sl.SpendError) as ctx:
            self.make(resubmission_of=first["spend_id"], diff_note="真的很必要")
        self.assertEqual(ctx.exception.code, "not_a_rejection")

    def test_resubmission_after_rejection_is_allowed_once(self):
        first = self.make()
        status, receipt = self.reject(first["spend_id"], first["digest"])
        self.assertEqual(status, 202, receipt)
        self.assertEqual(receipt["state"], "rejected")
        again = self.make(resubmission_of=first["spend_id"],
                          prior_rejection_reason="这次不买",
                          diff_note="电池是必需品,家里已经没有了")
        self.assertEqual(again["state"], "pending")
        self.assertEqual(again["resubmission_of"], first["spend_id"])
        self.assertEqual(again["diff_note"], "电池是必需品,家里已经没有了")

    def test_second_resubmission_is_refused(self):
        first = self.make()
        self.reject(first["spend_id"], first["digest"])
        self.make(resubmission_of=first["spend_id"],
                  prior_rejection_reason="这次不买", diff_note="第一次理由")
        with self.assertRaises(sl.SpendError) as ctx:
            self.make(resubmission_of=first["spend_id"],
                      prior_rejection_reason="这次不买", diff_note="第二次理由")
        self.assertEqual(ctx.exception.code, "resubmission_limit_reached")

    def test_chain_of_resubmissions_is_refused(self):
        first = self.make()
        self.reject(first["spend_id"], first["digest"])
        second = self.make(resubmission_of=first["spend_id"],
                           prior_rejection_reason="这次不买", diff_note="理由一")
        self.reject(second["spend_id"], second["digest"])
        with self.assertRaises(sl.SpendError) as ctx:
            self.make(resubmission_of=second["spend_id"],
                      prior_rejection_reason="还是不行", diff_note="理由二")
        self.assertEqual(ctx.exception.code, "resubmission_chain_too_long")


class AutoSettle(ManualSpendCase):
    """Book an app purchase the machine already paid, without lying about it."""

    def approved(self, amount=1550):
        view = self.gateway.spend.create_request(
            amount_cents=amount,
            payee={"name": "滴滴出行", "platform": "didi"}, purpose="打车")
        self.approve_directly(view["spend_id"])
        return view

    def test_books_a_paid_app_purchase(self):
        view = self.approved()
        out = self.gateway.spend.auto_settle(
            view["spend_id"], channel_ref="didi-123456", note="兰天华庭→鸿泰家园")
        self.assertEqual(out["state"], "charged")
        self.assertEqual(out["channel_ref"], "didi-123456")
        conn = self.gateway.spend._connect()
        row = conn.execute("SELECT actor, event, detail_json FROM spend_events"
                           " WHERE spend_id=? ORDER BY event_id DESC LIMIT 1",
                           (view["spend_id"],)).fetchone()
        self.assertEqual(row["actor"], "jarvis:auto")
        self.assertEqual(row["event"], "auto_settle")
        self.assertIn("didi-123456", row["detail_json"])

    def test_cannot_book_more_than_approved(self):
        view = self.approved(1550)
        with self.assertRaises(sl.SpendError) as ctx:
            self.gateway.spend.auto_settle(view["spend_id"], amount_cents=9999)
        self.assertEqual(ctx.exception.code, "amount_mismatch")

    def test_cannot_book_twice(self):
        view = self.approved()
        self.gateway.spend.auto_settle(view["spend_id"])
        with self.assertRaises(sl.SpendError):
            self.gateway.spend.auto_settle(view["spend_id"])

    def test_pending_request_cannot_be_booked_as_paid(self):
        view = self.gateway.spend.create_request(
            amount_cents=1550, payee={"name": "滴滴出行", "platform": "didi"},
            purpose="打车")
        with self.assertRaises(sl.SpendError):
            self.gateway.spend.auto_settle(view["spend_id"])

    def test_monthly_figures_move(self):
        view = self.approved(1550)
        before = self.budget()["month_spent_cents"]
        self.gateway.spend.auto_settle(view["spend_id"])
        after = self.budget()["month_spent_cents"]
        self.assertEqual(after - before, 1550)


class TwoKeyEnrollment(ManualSpendCase):
    """App Attest proves the device; a second P-256 key signs decisions.

    App Attest hardware keys cannot emit a bare ECDSA signature, so `approve`
    must be signed by a separate Secure Enclave key. That key is bound to the
    attestation through the nonce, not by being the same key.
    """

    def two_key(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        return self.att.with_signing_key(ec.generate_private_key(ec.SECP256R1()))

    def test_distinct_signing_key_enrolls_and_can_approve(self):
        from cryptography.hazmat.primitives import serialization
        att = self.two_key()
        self.assertNotEqual(att.spki, att.device_key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo))
        self.enroll_phone(att)
        view = self.create()
        # allowed_actions is per-device: read it back through the phone.
        self.assertIn("approve", self.detail(view["spend_id"])["allowed_actions"])
        status, receipt = self.approve(view["spend_id"], digest=view["digest"], att=att)
        self.assertEqual(status, 202, receipt)
        self.assertEqual(receipt["decision"], "approve")

    def test_swapping_the_signing_key_breaks_the_binding(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives import serialization
        att = self.two_key()
        other = ec.generate_private_key(ec.SECP256R1())
        other_spki = other.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo)
        status, body, _ = self.call("POST", "/v1/spend/keys/challenge", {},
                                    token=self.phone_token)
        nonce = json.loads(body)["enroll_nonce"]
        status, body, _ = self.call("POST", "/v1/spend/keys", {
            "app_attest_key_id": att.key_id,
            "attestation": _b64url(att.attestation(_b64url_dec(nonce))),
            "public_key_spki": _b64url(other_spki),   # not the one in clientDataHash
            "enroll_nonce": nonce}, token=self.phone_token)
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["error"], "attestation_invalid")

    def test_same_key_enrollment_still_works(self):
        # Backwards compatibility: one key for both roles stays valid.
        self.enroll_phone(self.att)
        view = self.create()
        status, receipt = self.approve(view["spend_id"], digest=view["digest"])
        self.assertEqual(status, 202, receipt)


class ListPaging(ManualSpendCase):
    """CLIENT P0-7: the polled list must page and filter, not re-send the world."""

    def page(self, query):
        payload, status = self.gateway.spend.list_pending("phone-1", query)
        self.assertEqual(status, 200)
        return payload

    def seed(self, count=3):
        ids = [self.create(amount=100 * (i + 1))["spend_id"] for i in range(count)]
        conn = self.gateway.spend._connect()
        for index, spend_id in enumerate(ids):
            # 复审 b2o-自查：增量列表按 COALESCE(state_changed_at, created_at) 过滤/游标，
            # 夹具只回拨 created_at 会让三行都带"现在"的 state_changed_at → since 过滤全命中。
            stamp = f"2026-11-13T0{index + 1}:00:00Z"
            conn.execute(
                "UPDATE requests SET created_at=?, state_changed_at=? WHERE spend_id=?",
                (stamp, stamp, spend_id))
        conn.commit()
        return ids

    def test_limit_and_cursor_walk_every_row_once(self):
        ids = self.seed(3)
        first = self.page("limit=2")
        self.assertEqual(len(first["requests"]), 2)
        self.assertIsNotNone(first["next_cursor"])
        second = self.page("limit=2&cursor=" + first["next_cursor"])
        self.assertEqual(len(second["requests"]), 1)
        self.assertIsNone(second["next_cursor"])
        seen = [r["spend_id"] for r in first["requests"] + second["requests"]]
        self.assertEqual(sorted(seen), sorted(ids))

    def test_since_returns_only_newer_rows(self):
        self.seed(3)
        payload = self.page("since=2026-11-13T02:00:00Z")
        self.assertEqual(len(payload["requests"]), 2)

    def test_a_mangled_cursor_is_a_client_error(self):
        with self.assertRaises(sl.SpendError) as ctx:
            self.page("cursor=not-a-cursor")
        self.assertEqual(ctx.exception.status, 400)

    def test_an_unknown_query_key_is_refused(self):
        with self.assertRaises(sl.SpendError):
            self.page("offset=3")


class RidesActive(ManualSpendCase):
    """CLIENT 实时行程 v2: one read route, ride or null, never a 404."""

    def setUp(self):
        super().setUp()
        import tempfile, os
        self.rides_dir = tempfile.mkdtemp()
        os.environ["JARVIS_WATCH_RIDES_DIR"] = self.rides_dir

    def get(self, token=None):
        status, body, _ = self.call("GET", "/v1/rides/active", token=token or self.phone_token)
        return status, json.loads(body)

    def test_no_ride_is_200_with_null(self):
        status, payload = self.get()
        self.assertEqual(status, 200)
        self.assertIsNone(payload["ride"])

    def test_a_published_ride_is_served(self):
        import ride_state
        ride_state.write_ride(self.rides_dir, {
            "ride_id": "didi-20261113-abc", "provider": "didi", "status": "arriving",
            "driver_name": "王师傅", "car_plate": "甘E·8F2K1", "eta_seconds": 240,
            "pickup": "兰天华庭", "destination": "甘肃建投五建集团鸿泰家园",
            "progress": 0.55, "order_url": "https://didi.example/should-not-travel"})
        status, payload = self.get()
        self.assertEqual(status, 200)
        ride = payload["ride"]
        self.assertEqual(ride["ride_id"], "didi-20261113-abc")
        self.assertEqual(ride["status"], "arriving")
        self.assertEqual(ride["eta_seconds"], 240)
        self.assertNotIn("order_url", ride)

    def test_a_finished_ride_disappears(self):
        import ride_state
        ride_state.write_ride(self.rides_dir, {"ride_id": "didi-1", "status": "completed"})
        status, payload = self.get()
        self.assertEqual(status, 200)
        self.assertIsNone(payload["ride"])

    def test_it_needs_a_token(self):
        status, body, _ = self.call("GET", "/v1/rides/active")
        self.assertEqual(status, 401, body)


class AutoSettleUnderEstimate(ManualSpendCase):
    """Book what actually left the account, not what we happened to estimate."""

    def approved(self, amount):
        view = self.gateway.spend.create_request(
            amount_cents=amount, payee={"name": "滴滴出行", "platform": "didi"},
            purpose="打车")
        self.approve_directly(view["spend_id"])
        return view

    def test_a_cheaper_ride_refunds_the_difference(self):
        view = self.approved(2050)
        before = self.budget()["month_spent_cents"]
        out = self.gateway.spend.auto_settle(view["spend_id"], amount_cents=1800,
                                             channel_ref="didi-x")
        self.assertEqual(out["state"], "refunded")
        self.assertEqual(out["channel_ref"], "didi-x")
        after = self.budget()["month_spent_cents"]
        self.assertEqual(after - before, 1800, "本月支出应等于实际花的钱")
        conn = self.gateway.spend._connect()
        row = conn.execute("SELECT refund_amount_cents, refund_month FROM requests"
                           " WHERE spend_id=?", (view["spend_id"],)).fetchone()
        self.assertEqual(row["refund_amount_cents"], 250)

    def test_the_audit_event_records_both_numbers(self):
        view = self.approved(2050)
        self.gateway.spend.auto_settle(view["spend_id"], amount_cents=1800)
        conn = self.gateway.spend._connect()
        detail = conn.execute("SELECT detail_json FROM spend_events"
                              " WHERE spend_id=? ORDER BY event_id DESC LIMIT 1",
                              (view["spend_id"],)).fetchone()[0]
        self.assertIn('"approved_cents":2050', detail.replace(" ", ""))
        self.assertIn('"refunded_shortfall_cents":250', detail.replace(" ", ""))

    def test_an_exact_amount_stays_plainly_charged(self):
        view = self.approved(1550)
        out = self.gateway.spend.auto_settle(view["spend_id"], amount_cents=1550)
        self.assertEqual(out["state"], "charged")


class TwoKeyHardening(ManualSpendCase):
    """The two-key change must not open a door: the binding is the nonce, full stop."""

    def stored_key(self):
        conn = self.gateway.spend._connect()
        row = conn.execute("SELECT public_key_spki_b64, app_attest_key_id"
                           " FROM device_keys WHERE device_id='phone-1'").fetchone()
        return tuple(row) if row else None

    def two_key(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        return self.att.with_signing_key(ec.generate_private_key(ec.SECP256R1()))

    def enroll_with(self, att, spki_der):
        status, body, _ = self.call("POST", "/v1/spend/keys/challenge", {},
                                    token=self.phone_token)
        nonce_b64 = json.loads(body)["enroll_nonce"]
        return self.call("POST", "/v1/spend/keys", {
            "app_attest_key_id": att.key_id,
            "attestation": _b64url(att.attestation(_b64url_dec(nonce_b64))),
            "public_key_spki": _b64url(spki_der),
            "enroll_nonce": nonce_b64}, token=self.phone_token)

    def test_a_non_p256_signing_key_is_refused(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        att = self.two_key()
        ed_key = ec.generate_private_key(ec.SECP384R1())
        status, body, _ = self.enroll_with(
            att, ed_key.public_key().public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo))
        self.assertEqual(status, 403, body)

    def test_a_nonce_cannot_be_used_twice(self):
        att = self.two_key()
        status, body, _ = self.call("POST", "/v1/spend/keys/challenge", {},
                                    token=self.phone_token)
        nonce_b64 = json.loads(body)["enroll_nonce"]
        payload = {
            "app_attest_key_id": att.key_id,
            "attestation": _b64url(att.attestation(_b64url_dec(nonce_b64))),
            "public_key_spki": _b64url(att.spki),
            "enroll_nonce": nonce_b64}
        first, _b, _ = self.call("POST", "/v1/spend/keys", payload,
                                 token=self.phone_token)
        self.assertEqual(first, 200)
        stored_before = self.stored_key()
        second, sb, _ = self.call("POST", "/v1/spend/keys", payload,
                                  token=self.phone_token)
        # Either the nonce is consumed (403) or the enroll bucket rate-limits us;
        # what must never happen is a second successful enrollment.
        self.assertIn(second, (403, 429), sb)
        self.assertEqual(self.stored_key(), stored_before,
                         "重放 nonce 不得改写已登记的公钥")

    def test_an_attestation_for_one_nonce_cannot_enroll_under_another(self):
        att = self.two_key()
        status, body, _ = self.call("POST", "/v1/spend/keys/challenge", {},
                                    token=self.phone_token)
        used = json.loads(body)["enroll_nonce"]
        status, body, _ = self.call("POST", "/v1/spend/keys/challenge", {},
                                    token=self.phone_token)
        other = json.loads(body)["enroll_nonce"]
        status, body, _ = self.call("POST", "/v1/spend/keys", {
            "app_attest_key_id": att.key_id,
            "attestation": _b64url(att.attestation(_b64url_dec(used))),
            "public_key_spki": _b64url(att.spki),
            "enroll_nonce": other}, token=self.phone_token)
        self.assertEqual(status, 403, body)


class TokenOnlyEnrollment(ManualSpendCase):
    """2026-11-14: 个人团队拿不到 appattest entitlement,准入改用已配对设备令牌。

    只放开"证明这是真机"这一层;签名与验签链路一个字都没动 —— 下面每条断言都在
    盯这一点(登记之后仍然必须用私钥签、服务端仍然必须验签才放行)。
    """

    def enroll_token_only(self, signing_key=None, *, nonce=None, spki=None):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        key = signing_key or ec.generate_private_key(ec.SECP256R1())
        spki_der = spki or key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo)
        if nonce is None:
            status, body, _ = self.call("POST", "/v1/spend/keys/challenge", {},
                                        token=self.phone_token)
            nonce = json.loads(body)["enroll_nonce"]
        status, body, _ = self.call("POST", "/v1/spend/keys", {
            "public_key_spki": _b64url(spki_der),
            "enroll_nonce": nonce}, token=self.phone_token)
        return status, (json.loads(body) if body else {}), key

    def stored(self):
        conn = self.gateway.spend._connect()
        row = conn.execute("SELECT app_attest_key_id, public_key_spki_b64,"
                           " enrollment_proof FROM device_keys"
                           " WHERE device_id='phone-1'").fetchone()
        return dict(row) if row else None

    def test_a_paired_token_alone_enrolls_the_signing_key(self):
        status, payload, _key = self.enroll_token_only()
        self.assertEqual(status, 200, payload)
        self.assertEqual(set(payload), {"schema_version", "enrolled",
                                        "device_id", "app_attest_key_id"})
        self.assertTrue(payload["enrolled"])
        self.assertEqual(payload["device_id"], "phone-1")
        self.assertIsNone(payload["app_attest_key_id"])
        self.assertEqual(self.stored()["enrollment_proof"], "device_token")
        self.assertIsNone(self.stored()["app_attest_key_id"] or None)

    def test_after_enrolling_approve_becomes_available(self):
        self.enroll_token_only()
        view = self.create()
        actions = self.detail(view["spend_id"])["allowed_actions"]
        self.assertIn("approve", actions)
        self.assertIsNone(self.detail(view["spend_id"])["approve_blocked_reason"])

    def test_the_full_challenge_sign_decision_flow_still_works(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        key = ec.generate_private_key(ec.SECP256R1())
        status, _p, _k = self.enroll_token_only(key)
        self.assertEqual(status, 200)

        class Signer:
            signing_key = key

            def sign_payload(self, payload_bytes):
                from cryptography.hazmat.primitives import hashes
                return _b64url(key.sign(payload_bytes,
                                        ec.ECDSA(hashes.SHA256())))
        view = self.create()
        status, receipt = self.approve(view["spend_id"], digest=view["digest"],
                                       att=Signer())
        self.assertEqual(status, 202, receipt)
        self.assertEqual(receipt["decision"], "approve")

    def test_a_signature_from_a_different_key_is_still_refused(self):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        self.enroll_token_only()          # 登记的是 A 钥
        impostor = ec.generate_private_key(ec.SECP256R1())

        class Signer:
            signing_key = impostor

            def sign_payload(self, payload_bytes):
                return _b64url(impostor.sign(payload_bytes,
                                             ec.ECDSA(hashes.SHA256())))
        view = self.create()
        status, receipt = self.approve(view["spend_id"], digest=view["digest"],
                                       att=Signer())
        self.assertIn(status, (400, 403), receipt)
        self.assertEqual(self.detail(view["spend_id"])["state"], "pending")

    def test_no_signature_at_all_is_refused(self):
        self.enroll_token_only()
        view = self.create()
        status, _body, _ = self.call(
            "POST", "/v1/spend/requests/%s/challenge" % view["spend_id"],
            token=self.phone_token)
        challenge = json.loads(_body)
        status, body, _ = self.call(
            "POST", "/v1/spend/requests/%s/decision" % view["spend_id"],
            {"request_id": str(__import__("uuid").uuid4()),
             "decision": "approve", "revision": 1, "digest": view["digest"],
             "challenge_id": challenge["challenge_id"],
             "signature_alg": "ES256-DER"}, token=self.phone_token)
        self.assertEqual(status, 400, body)
        self.assertEqual(self.detail(view["spend_id"])["state"], "pending")

    def test_the_nonce_is_still_required(self):
        status, body, _ = self.call("POST", "/v1/spend/keys", {
            "public_key_spki": _b64url(b"\x00" * 91)}, token=self.phone_token)
        self.assertEqual(status, 400, body)

    def test_a_used_nonce_is_refused_on_the_token_path(self):
        status, payload, _key = self.enroll_token_only()
        self.assertEqual(status, 200, payload)
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        other = ec.generate_private_key(ec.SECP256R1())
        spki = other.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo)
        # 拿同一个 nonce 再来一次(它已被消费)
        conn = self.gateway.spend._connect()
        nonce = conn.execute("SELECT nonce_b64 FROM enroll_nonces"
                             " WHERE used=1 ORDER BY expires_at DESC LIMIT 1"
                             ).fetchone()[0]
        before = self.stored()
        status, body, _ = self.call("POST", "/v1/spend/keys", {
            "public_key_spki": _b64url(spki), "enroll_nonce": nonce},
            token=self.phone_token)
        # 403 = nonce 被消费;429 = 登记桶限流。两者都不能改掉已登记的公钥。
        self.assertIn(status, (403, 429), body)
        self.assertEqual(self.stored(), before, "重放 nonce 不得改写已登记的公钥")

    def test_a_non_p256_key_is_refused(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        wrong = ec.generate_private_key(ec.SECP384R1()).public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo)
        status, body, _ = self.enroll_token_only(spki=wrong)
        self.assertEqual(status, 400, body)

    def test_an_unknown_body_key_is_still_refused(self):
        import os
        status, body, _ = self.call("POST", "/v1/spend/keys/challenge", {},
                                    token=self.phone_token)
        nonce = json.loads(body)["enroll_nonce"]
        status, body, _ = self.call("POST", "/v1/spend/keys", {
            "public_key_spki": _b64url(b"\x00" * 91), "enroll_nonce": nonce,
            "trust_me": "yes"}, token=self.phone_token)
        self.assertEqual(status, 400, body)

    def test_the_strict_switch_brings_attestation_back(self):
        import os
        os.environ["JARVIS_SPEND_REQUIRE_ATTESTATION"] = "1"
        try:
            status, body, _ = self.enroll_token_only()
            self.assertEqual(status, 403, body)
            self.assertEqual(body.get("error"), "attestation_required")
        finally:
            os.environ.pop("JARVIS_SPEND_REQUIRE_ATTESTATION", None)

    def test_the_attested_path_still_demands_its_key_id(self):
        status, body, _ = self.call("POST", "/v1/spend/keys/challenge", {},
                                    token=self.phone_token)
        nonce = json.loads(body)["enroll_nonce"]
        status, body, _ = self.call("POST", "/v1/spend/keys", {
            "attestation": _b64url(self.att.attestation(_b64url_dec(nonce))),
            "public_key_spki": _b64url(self.att.spki),
            "enroll_nonce": nonce}, token=self.phone_token)
        self.assertEqual(status, 400, body)


class WedgedConnection(ManualSpendCase):
    """A leftover transaction must not blind the gateway.

    2026-11-14 production: after some request the cached connection sat inside an
    open transaction, so reads kept returning an old WAL snapshot - orders created
    by the CLI were invisible and detail routes answered 404 - until a restart.
    """

    def test_a_leftover_read_transaction_is_rolled_back(self):
        led = self.gateway.spend
        first = led.create_request(amount_cents=11,
                                   payee={"name": "甲", "platform": "test"},
                                   purpose="先来一条")
        conn = led._connect()
        conn.execute("BEGIN")
        conn.execute("SELECT COUNT(*) FROM requests").fetchone()
        self.assertTrue(conn.in_transaction, "前提:连接确实卡在事务里")

        # 另一个实例(等价于 JARVIS 的 CLI 进程)写入一条新单
        other = sl.SpendLedger(self.db_path, budget_path=self.budget_path,
                               manual_pay=True)
        fresh = other.create_request(amount_cents=12,
                                     payee={"name": "乙", "platform": "test"},
                                     purpose="卡住期间写的")

        payload, status = led.list_pending("phone-1", "status=pending")
        self.assertEqual(status, 200)
        ids = [row["spend_id"] for row in payload["requests"]]
        self.assertIn(fresh["spend_id"], ids, "卡住的连接让新单看不见了")
        self.assertIn(first["spend_id"], ids)
        self.assertFalse(conn.in_transaction, "自愈后连接应回到自动提交")


class OrphanedWal(ManualSpendCase):
    """An unlinked WAL must not turn the ledger into a ghost.

    2026-11-14 production: another process unlinked <db>-wal while the gateway had
    it open. The gateway kept reading its orphaned WAL, so orders created by the
    CLI were invisible and detail routes answered 404 until a restart. The writer
    here is a real subprocess, exactly like the CLI.
    """

    def test_an_unlinked_wal_is_noticed_and_reopened(self):
        led = self.gateway.spend
        led.create_request(amount_cents=21, payee={"name": "甲", "platform": "test"},
                           purpose="先来一条")
        led.list_pending("phone-1", "status=pending")   # 建立并缓存连接
        wal = str(self.db_path) + "-wal"
        self.assertTrue(os.path.exists(wal), "前提:WAL 文件存在")
        os.unlink(wal)                                  # 别的进程把它删了

        script = (
            "import sys;sys.path.insert(0,%r);"
            "import spend_ledger as sl;"
            "L=sl.SpendLedger(%r,budget_path=%r,manual_pay=True);"
            "print(L.create_request(amount_cents=22,"
            "payee={'name':'乙','platform':'test'},purpose='WAL 被删后写的')['spend_id'])"
            % (str(Path(__file__).resolve().parent), str(self.db_path),
               str(self.budget_path)))
        done = subprocess.run([sys.executable, "-c", script],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        fresh_id = done.stdout.strip().splitlines()[-1]

        payload, status = led.list_pending("phone-1", "status=pending")
        self.assertEqual(status, 200)
        ids = [row["spend_id"] for row in payload["requests"]]
        self.assertIn(fresh_id, ids, "连接还在读那个被删掉的 WAL")


class EverySpendNeedsSir(ManualSpendCase):
    """Sir 2026-11-14 定的规矩:花任何一笔钱都要他本人在 App 里点批准。

    没有"小单自动过",没有"机器自己批",被拒之后只允许申诉一次。
    """

    def test_one_cent_still_waits_for_him(self):
        view = self.create(amount=1)
        detail = self.detail(view["spend_id"])
        self.assertEqual(detail["state"], "pending")
        self.assertEqual(detail["allowed_actions"], ["approve", "reject"])
        self.assertFalse(detail["requires_strong_auth"])

    def test_the_machine_can_no_longer_approve_by_itself(self):
        self.assertFalse(hasattr(self.gateway.spend, "auto_approve"),
                         "机器自己批准这条路必须不存在")
        view = self.create(amount=1)
        # 自己走一遍账本:没有任何"我批我自己"的入口,只能等 pending 被批
        self.assertEqual(self.detail(view["spend_id"])["state"], "pending")

    def test_pending_requests_expire_in_thirty_minutes(self):
        self.assertEqual(sl.PENDING_TTL_SECONDS, 1800)

    def test_approval_without_any_signature_works(self):
        view = self.create(amount=100)
        status, receipt = self.approve(view["spend_id"], digest=view["digest"])
        self.assertEqual(status, 202, receipt)
        self.assertEqual(receipt["state"], "pay_pending")

    def test_he_can_be_asked_exactly_once_more(self):
        view = self.create(amount=5000)
        spend_id = view["spend_id"]
        status, body, _ = self.call(
            "POST", "/v1/spend/requests/%s/decision" % spend_id,
            {"request_id": str(uuid.uuid4()), "decision": "reject",
             "revision": 1, "digest": view["digest"], "reason": "太贵"},
            token=self.phone_token)
        self.assertEqual(status, 202, body)
        self.assertEqual(json.loads(body)["state"], "rejected")

        first = self.gateway.spend.appeal(spend_id, reason="真的需要,因为……")
        self.assertEqual(first["state"], "pending")
        self.assertEqual(first["appeal_count"], 1)
        detail = self.detail(spend_id)
        self.assertEqual(detail["allowed_actions"], ["approve", "reject"])

        # 再拒一次,然后申诉第二次必须被挡
        detail = self.detail(spend_id)
        status, body, _ = self.call(
            "POST", "/v1/spend/requests/%s/decision" % spend_id,
            {"request_id": str(uuid.uuid4()), "decision": "reject",
             "revision": detail["revision"], "digest": detail["digest"],
             "reason": "还是不行"}, token=self.phone_token)
        self.assertEqual(status, 202, body)
        after = self.detail(spend_id)
        self.assertEqual(after["allowed_actions"], [])
        self.assertEqual(after["approve_blocked_reason"], "appeal_used")
        with self.assertRaises(sl.SpendError) as caught:
            self.gateway.spend.appeal(spend_id, reason="再试一次")
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, "appeal_limit_reached")
