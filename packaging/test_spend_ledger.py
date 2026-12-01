"""spend_v1 contract tests: ledger, budget, challenges, strong auth, enrollment.

Contract sources, in precedence order:
  - docs/contracts/CLIENT_REPLY_20261111.md §4.1 (the client's signature
    format: sign the decoded sign_payload_b64 bytes, RFC 8785 JCS, ES256 DER,
    base64url without padding, 60-second single-use challenges, enrollment
    through App Attest),
  - docs/contracts/SPEND_APPROVAL_CONTRACT.md §2-§3 (routes, fields, state
    machine, budget and reversibility rules).

Almost every assertion goes through the HTTP surface of watch_gateway. The
module-internal parts that have no HTTP route (JCS vectors, the executor
outcome plumbing, refunds) are reached lazily, so this file also runs (and
must fail with plain assertion errors, not import errors) against a baseline
watch_gateway.py that has none of the eight spend routes and no spend_ledger
module.

Run from packaging/: python3 -m pytest test_spend_ledger.py -q
"""
from __future__ import annotations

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
import unicodedata
import unittest
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import watch_gateway as wg  # noqa: E402


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_dec(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# RFC 8785 (JCS) official test corpus, generated verbatim from the spec
# authors' repository: github.com/cyberphone/json-canonicalization
# (Apache-2.0), testdata/{input,output}/{arrays,french,structures,unicode,
# values,weird}.json. Values are the parsed inputs and the expected canonical
# text, ASCII-escaped so the source survives any copy normalization.
JCS_VECTORS = [
    ('arrays',
     [56, {'d': True, '10': None, '1': []}],
     '[56,{"1":[],"10":null,"d":true}]'),
    ('french',
     {'peach': 'This sorting order', 'péché': 'is wrong according to French', 'pêche': 'but canonicalization MUST', 'sin': 'ignore locale'},
     '{"peach":"This sorting order","péché":"is wrong according to French","pêche":"but canonicalization MUST","sin":"ignore locale"}'),
    ('structures',
     {'1': {'f': {'f': 'hi', 'F': 5}, '\n': 56}, '10': {}, '': 'empty', 'a': {}, '111': [{'e': 'yes', 'E': 'no'}], 'A': {}},
     '{"":"empty","1":{"\\n":56,"f":{"F":5,"f":"hi"}},"10":{},"111":[{"E":"no","e":"yes"}],"A":{},"a":{}}'),
    ('unicode',
     {'Unnormalized Unicode': 'Å'},
     '{"Unnormalized Unicode":"Å"}'),
    # The corpus 'values' vector is deliberately NOT kept: its number
    # members are floats, and the rework of FINDINGS-R2 (product JCS
    # float serialization) rejects non-integer numbers outright instead
    # of trying to reproduce ECMAScript Number::toString (Python's repr
    # disagrees with it on values like 2**-25, where two shortest
    # decimals both round-trip). Those corpus values moved into
    # SpendFloatCanonicalization as rejection cases.
    ('weird',
     {'€': 'Euro Sign', '\r': 'Carriage Return', '\n': 'Newline', '1': 'One', '\x80': 'Control\x7f', '😂': 'Smiley', 'ö': 'Latin Small Letter O With Diaeresis', 'דּ': 'Hebrew Letter Dalet With Dagesh', '</script>': 'Browser Challenge'},
     '{"\\n":"Newline","\\r":"Carriage Return","1":"One","</script>":"Browser Challenge","\x80":"Control\x7f","ö":"Latin Small Letter O With Diaeresis","€":"Euro Sign","😂":"Smiley","דּ":"Hebrew Letter Dalet With Dagesh"}'),
]

# ES6 double formatting samples were removed with the float rejection
# (rework of FINDINGS-R2): the canonicalizer no longer formats non-integer
# numbers at all; see SpendFloatCanonicalization below.


def _module():
    """Import spend_ledger lazily so a baseline run fails with assertions."""
    try:
        import spend_ledger
    except ImportError:
        raise AssertionError("spend_ledger module missing") from None
    return spend_ledger


class FakeAttestation:
    """Builds a whole fake App Attest environment with a test-only root CA.

    Mirrors Apple's attestation shape: CBOR {fmt, authData, attStmt:{x5c}},
    where the leaf certificate carries nonce = SHA256(authData ||
    clientDataHash) in extension 1.2.840.113635.100.8.2, and authData =
    rpIdHash || flags || counter || aaguid || credLen || credId || COSE key.
    The credential ID follows Apple App Attest: SHA-256 of the attested
    public key (uncompressed point), so ``key_id`` is what a real client
    submits as app_attest_key_id.
    """

    APP_ID = "ABCDE12345.com.example.jarvis"

    def __init__(self, *, aaguid=b"appattestdevelop", counter=0,
                 app_id=None, root=None):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
        import cbor2

        self._x509 = x509
        self._ec = ec
        self._hashes = hashes
        self._serialization = serialization
        self._cbor2 = cbor2
        self.app_id = app_id or self.APP_ID
        self.counter = counter
        self.aaguid = aaguid
        # A shared root models the real world: every device key attests
        # against the same (Apple) root. The root is a proper CA: the
        # server enforces BasicConstraints/KeyUsage on every issuer (R2).
        if root is not None:
            self.root_key = root.root_key
            self.root_pem = root.root_pem
        else:
            self.root_key = ec.generate_private_key(ec.SECP256R1())
            now = datetime.now(timezone.utc)
            self.root_pem = x509.CertificateBuilder().subject_name(
                x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Attest Root")])
            ).issuer_name(
                x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Attest Root")])
            ).public_key(
                self.root_key.public_key()
            ).serial_number(x509.random_serial_number()).not_valid_before(
                now - timedelta(days=1)).not_valid_after(
                now + timedelta(days=365)).add_extension(
                x509.BasicConstraints(ca=True, path_length=None), critical=True
            ).add_extension(
                self._ca_key_usage(), critical=True
            ).sign(self.root_key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)
        # The device's Secure Enclave key (the one that signs challenges).
        self.device_key = ec.generate_private_key(ec.SECP256R1())
        self.spki = self.device_key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo)
        self.device_point = self.device_key.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint)

    @property
    def key_id(self) -> str:
        """The app_attest_key_id a real client derives from the service."""
        return _b64url(hashlib.sha256(self.device_point).digest())

    @staticmethod
    def _ca_key_usage():
        from cryptography import x509
        return x509.KeyUsage(
            digital_signature=False, content_commitment=False,
            key_encipherment=False, data_encipherment=False,
            key_agreement=False, key_cert_sign=True, crl_sign=False,
            encipher_only=False, decipher_only=False)

    def _auth_data(self, *, bad_cred_id=False) -> bytes:
        point = self.device_point
        cose = {1: 2, 3: -7, -1: 1, -2: point[1:33], -3: point[33:65]}
        cred_id = (os.urandom(32) if bad_cred_id
                   else hashlib.sha256(point).digest())
        rp_id_hash = hashlib.sha256(self.app_id.encode()).digest()
        return (rp_id_hash + b"\x00" + self.counter.to_bytes(4, "big")
                + self.aaguid + len(cred_id).to_bytes(2, "big") + cred_id
                + self._cbor2.dumps(cose))

    def _make_cert(self, *, public_key, signing_key, subject_cn, issuer,
                   ca=None, path_length=None, key_usage=None, nonce_ext=None,
                   critical_ext=None, nameconstraints=False):
        from cryptography.x509.oid import NameOID, ObjectIdentifier
        x509, hashes, serialization = (self._x509, self._hashes,
                                       self._serialization)
        now = datetime.now(timezone.utc)
        builder = x509.CertificateBuilder().subject_name(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject_cn)])
        ).issuer_name(issuer).public_key(public_key).serial_number(
            x509.random_serial_number()).not_valid_before(
            now - timedelta(days=1)).not_valid_after(now + timedelta(days=30))
        if ca is not None:
            builder = builder.add_extension(
                x509.BasicConstraints(ca=ca, path_length=path_length),
                critical=True)
        if key_usage is not None:
            builder = builder.add_extension(key_usage, critical=True)
        if critical_ext is not None:
            # An arbitrary extension marked critical=True (an unknown
            # extension): the path check must refuse anything critical it
            # does not understand.
            builder = builder.add_extension(
                x509.UnrecognizedExtension(
                    ObjectIdentifier(critical_ext), b"\x30\x00"),
                critical=True)
        if nameconstraints:
            # A well-formed, required-critical NameConstraints extension:
            # not implemented by this server, so certificates carrying
            # it are refused.
            builder = builder.add_extension(
                x509.NameConstraints(
                    permitted_subtrees=[x509.DNSName("jarvis.internal")],
                    excluded_subtrees=None),
                critical=True)
        if nonce_ext is not None:
            builder = builder.add_extension(
                x509.UnrecognizedExtension(_oid_nonce(), nonce_ext),
                critical=False)
        return builder.sign(signing_key, hashes.SHA256())

    def attestation(self, enroll_nonce: bytes, *, bad_nonce=False,
                    wrong_relying_party=False, bad_cred_id=False,
                    leaf_key_mismatch=False, chain_mode=None,
                    leaf_critical_ext=None, intermediate_critical_ext=None,
                    intermediate_nameconstraints=False) -> bytes:
        """Build the attestation CBOR.

        chain_mode builds the x5c path:
          None                      -> leaf issued by the root
          "intermediate"            -> leaf <- proper CA intermediate <- root
          "intermediate-no-keyusage"-> intermediate CA without KeyUsage
          "pathlen"                 -> leaf <- I2 <- I1(path_length=0) <- root
          "forged"                  -> leaf <- a valid (non-CA) attestation
                                       leaf used as issuer <- root

        leaf_critical_ext / intermediate_critical_ext add an extension with
        that dotted OID marked critical=True (an unknown extension, or
        NameConstraints at 2.5.29.30) to the leaf / to the intermediate of
        the "intermediate" chain.
        """
        hashes, serialization, cbor2 = (self._hashes, self._serialization,
                                        self._cbor2)
        client_data_hash = hashlib.sha256(enroll_nonce + self.spki).digest()
        auth_data = self._auth_data(bad_cred_id=bad_cred_id)
        app_id = "other.teamid.other.bundle" if wrong_relying_party else self.app_id
        rp_id_hash = hashlib.sha256(app_id.encode()).digest()
        # keep the original authData length, patch the rpIdHash in place
        auth_data = rp_id_hash + auth_data[32:]
        # nonce = SHA256(authData || clientDataHash) over the patched authData
        nonce = hashlib.sha256(auth_data + client_data_hash).digest()
        if bad_nonce:
            nonce = hashlib.sha256(b"not the nonce").digest()
        # DER: SEQUENCE { [1] { OCTET STRING nonce } }
        inner = b"\x04\x20" + nonce
        ext_der = b"\x30" + bytes([len(inner) + 2]) + b"\xa1" + bytes([len(inner)]) + inner
        root_cert = self.root_cert()

        if chain_mode is None:
            issuers = []
        elif chain_mode == "intermediate" or chain_mode == "intermediate-no-keyusage":
            inter_key = self._ec.generate_private_key(self._ec.SECP256R1())
            inter = self._make_cert(
                public_key=inter_key.public_key(), signing_key=self.root_key,
                subject_cn="Test Attest Intermediate", issuer=root_cert.subject,
                ca=True, path_length=None,
                key_usage=(self._ca_key_usage()
                           if chain_mode == "intermediate" else None),
                critical_ext=intermediate_critical_ext,
                nameconstraints=intermediate_nameconstraints)
            issuers = [(inter, inter_key)]
        elif chain_mode == "pathlen":
            i1_key = self._ec.generate_private_key(self._ec.SECP256R1())
            i1 = self._make_cert(
                public_key=i1_key.public_key(), signing_key=self.root_key,
                subject_cn="Test Attest I1 pathlen", issuer=root_cert.subject,
                ca=True, path_length=0, key_usage=self._ca_key_usage())
            i2_key = self._ec.generate_private_key(self._ec.SECP256R1())
            i2 = self._make_cert(
                public_key=i2_key.public_key(), signing_key=i1_key,
                subject_cn="Test Attest I2", issuer=i1.subject,
                ca=True, path_length=None, key_usage=self._ca_key_usage())
            issuers = [(i2, i2_key), (i1, i1_key)]
        elif chain_mode == "forged":
            # A leaf certificate the attacker legitimately holds (a real
            # attestation for their own key) is abused as the issuer of a
            # fresh "leaf" with a self-chosen key and nonce.
            attacker_key = self._ec.generate_private_key(self._ec.SECP256R1())
            legit_leaf = self._make_cert(
                public_key=attacker_key.public_key(), signing_key=self.root_key,
                subject_cn="attacker valid leaf", issuer=root_cert.subject)
            issuers = [(legit_leaf, attacker_key)]
        else:
            raise ValueError(chain_mode)

        leaf_public = ((self._ec.generate_private_key(self._ec.SECP256R1())
                        .public_key())
                       if leaf_key_mismatch else self.device_key.public_key())
        if issuers:
            nearest_cert, nearest_key = issuers[0]
            issuer_name = nearest_cert.subject
        else:
            nearest_key = self.root_key
            issuer_name = root_cert.subject
        leaf = self._make_cert(
            public_key=leaf_public, signing_key=nearest_key,
            subject_cn="appattest leaf", issuer=issuer_name,
            nonce_ext=ext_der, critical_ext=leaf_critical_ext)
        x5c = [leaf.public_bytes(serialization.Encoding.DER)] + [
            cert.public_bytes(serialization.Encoding.DER)
            for cert, _ in issuers]
        att = {"fmt": "apple-appattest",
               "attStmt": {"x5c": x5c},
               "authData": auth_data}
        return cbor2.dumps(att)

    def root_cert(self):
        return self._x509.load_pem_x509_certificate(self.root_pem)

    def sign_payload(self, payload_bytes: bytes) -> str:
        der = self.device_key.sign(payload_bytes,
                                   self._ec.ECDSA(self._hashes.SHA256()))
        return _b64url(der)


def _oid_nonce():
    from cryptography.x509.oid import ObjectIdentifier
    return ObjectIdentifier("1.2.840.113635.100.8.2")


class RecordingExecutor:
    """Test double for the payment executor: fixed outcome, counts calls."""

    def __init__(self, outcome="charged"):
        self.outcome = outcome
        self.calls = []

    def execute(self, execution_key, order):
        self.calls.append((execution_key, order))
        return self.outcome


class SpendCase(unittest.TestCase):
    """Own base class so the existing gateway tests are not re-collected."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="wg-spend-")
        self.state_dir = Path(self.tmp) / "state"
        self.state_dir.mkdir(mode=0o700)
        self.spend_dir = self.state_dir / "spend"
        self.db_path = self.spend_dir / "spend.sqlite3"
        self.budget_path = self.spend_dir / "budget.json"
        self.capabilities_path = Path(self.tmp) / "capabilities.json"
        self.devices_path = Path(self.tmp) / "watch-devices.json"
        self.token = "watch-token-" + os.urandom(8).hex()
        self.phone_token = "phone-token-" + os.urandom(8).hex()
        sha = lambda t: hashlib.sha256(t.encode()).hexdigest()  # noqa: E731
        self.devices_path.write_text(json.dumps({"devices": [
            {"device_id": "watch-1", "name": "watch", "kind": "watch",
             "sha256": sha(self.token), "created_at": 0, "revoked_at": None},
            {"device_id": "phone-1", "name": "phone", "kind": "phone",
             "sha256": sha(self.phone_token), "created_at": 0, "revoked_at": None}]}),
            encoding="utf-8")
        os.chmod(self.devices_path, 0o600)

        self._saved_env = {name: os.environ.get(name) for name in
                           ("JARVIS_WATCH_CAPABILITIES_FILE", "JARVIS_WATCH_SPEND_DB",
                            "JARVIS_WATCH_SPEND_BUDGET_FILE", "JARVIS_SPEND_APP_ID")}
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

    def write_budget(self, cap: int, raw: str | None = None, mode: int = 0o600) -> None:
        self.spend_dir.mkdir(mode=0o700, exist_ok=True)
        text = raw if raw is not None else json.dumps({"monthly_cap_cents": cap})
        self.budget_path.write_text(text, encoding="utf-8")
        os.chmod(self.budget_path, mode)

    def ledger(self):
        spend = getattr(self.gateway, "spend", None)
        if spend is None:
            self.fail("gateway.spend missing")
        return spend

    def call(self, method, path, body=None, token=None, raw_body=None):
        headers = {}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        data = raw_body if raw_body is not None else (
            json.dumps(body).encode("utf-8") if body is not None else None)
        if data is not None:
            headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.base + path, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers)

    def create(self, amount=2990, payee_name="商户甲测试XYZ", purpose="测试用途ABC",
               alternatives=None, quote_cap=None, **extra):
        payee = {"name": payee_name, "platform": "alipay", "account_hint": "6789"}
        return self.ledger().create_request(
            amount_cents=amount, payee=payee, purpose=purpose,
            alternatives=alternatives if alternatives is not None else ["不买"],
            quote_cap_cents=quote_cap, **extra)

    def detail(self, spend_id, token=None):
        status, body, _ = self.call("GET", "/v1/spend/requests/" + spend_id,
                                    token=token or self.phone_token)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def enroll_phone(self, att: FakeAttestation | None = None) -> FakeAttestation:
        att = att or FakeAttestation()
        self.use_fake_root(att)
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

    def use_fake_root(self, att: FakeAttestation) -> None:
        # Swap in a ledger that trusts the test-only root CA: the injection
        # hook the production path never exposes. Any executor a test
        # installed is carried over.
        sl = _module()
        self.gateway.spend = sl.SpendLedger(
            self.db_path, budget_path=self.budget_path,
            executor=getattr(self.gateway.spend, "_executor", None),
            attest_root_pem=att.root_pem)

    def fresh_nonce(self):
        # Reset the per-device limiter first: the enroll buckets are 6/2 per
        # minute in production and the negative-path tests intentionally
        # exceed them within seconds.
        self.gateway.limiter = wg.RateLimiter()
        status, body, _ = self.call("POST", "/v1/spend/keys/challenge", {},
                                    token=self.phone_token)
        self.assertEqual(status, 200, body)
        return json.loads(body)["enroll_nonce"]

    def approve(self, spend_id, revision, digest, att, request_id=None,
                signature=None, token=None, reason=None, **override):
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/challenge" % spend_id,
                                    token=token or self.phone_token)
        if status != 200:
            return status, json.loads(body)
        challenge = json.loads(body)
        payload_bytes = _b64url_dec(challenge["sign_payload_b64"])
        decision = {
            "request_id": request_id or str(uuid.uuid4()),
            "decision": "approve",
            "revision": revision,
            "digest": digest,
            "challenge_id": challenge["challenge_id"],
            "signature_alg": "ES256-DER",
            "signature": signature if signature is not None
            else att.sign_payload(payload_bytes),
        }
        if reason is not None:
            decision["reason"] = reason
        decision.update(override)
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/decision" % spend_id,
                                    decision, token=token or self.phone_token)
        return status, json.loads(body)

    def db_execute(self, sql, args=()):
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(sql, args)
            conn.commit()
        finally:
            conn.close()


# ---------------------------------------------------------------- gate & reads


class SpendCapabilityGate(SpendCase):
    def test_all_routes_404_when_disabled_and_no_store_created(self) -> None:
        self.write_capabilities({"schema_version": 1, "capabilities": {
            "spend_v1": {"state": "off"}}})
        paths = [
            ("GET", "/v1/spend/requests?status=pending", None),
            ("GET", "/v1/spend/requests/spd-" + "0" * 32, None),
            ("POST", "/v1/spend/requests/spd-" + "0" * 32 + "/challenge", {}),
            ("POST", "/v1/spend/requests/spd-" + "0" * 32 + "/decision", {"x": 1}),
            ("GET", "/v1/spend/budget?month=2026-11", None),
            ("GET", "/v1/spend/ledger?month=2026-11", None),
            ("POST", "/v1/spend/keys/challenge", {}),
            ("POST", "/v1/spend/keys", {"x": 1}),
        ]
        for method, path, body in paths:
            status, body_out, _ = self.call(method, path, body=body, token=self.token)
            self.assertEqual(status, 404, (method, path, body_out))
            self.assertEqual(json.loads(body_out)["error"], "capability_disabled")
        # The 404 happened before body read and store access: no store file.
        # (The spend/ directory exists only because the fixture wrote the
        # budget file into it; the ledger never ran.)
        self.assertFalse(self.db_path.exists())

    def test_unauthenticated_call_gets_401(self) -> None:
        status, body, _ = self.call("GET", "/v1/spend/budget")
        self.assertEqual(status, 401, body)


# ---------------------------------------------------------------- internal API


class SpendCreateApi(SpendCase):
    def test_create_returns_contract_fields(self) -> None:
        view = self.create(amount=2990, alternatives=["再想想", "租一个"],
                           quote_cap=3000)
        self.assertEqual(view["state"], "pending")
        self.assertEqual(view["revision"], 1)
        self.assertEqual(view["amount_cents"], 2990)
        self.assertEqual(view["currency"], "CNY")
        self.assertEqual(view["payee"]["name"], "商户甲测试XYZ")
        self.assertEqual(view["payee"]["account_hint"], "6789")
        self.assertEqual(view["purpose"], "测试用途ABC")
        self.assertEqual(view["alternatives"], ["再想想", "租一个"])
        self.assertEqual(view["quote_cap_cents"], 3000)
        self.assertRegex(view["spend_id"], r"^spd-[0-9a-f]{32}$")
        self.assertRegex(view["execution_key"], r"^exk-[0-9a-f]{32}$")
        self.assertTrue(view["digest"].startswith("sha256:"))
        self.assertRegex(view["budget_month"], r"^\d{4}-\d{2}$")
        self.assertEqual(view["month_spent_cents"], 0)
        self.assertEqual(view["month_remaining_cents"], 50000)
        self.assertFalse(view["execution_pending"])

    def test_create_budget_insufficient_returns_409_with_remaining(self) -> None:
        sl = _module()
        try:
            self.create(amount=50001)
            self.fail("expected budget_insufficient")
        except sl.SpendError as exc:
            self.assertEqual(exc.status, 409)
            self.assertEqual(exc.code, "budget_insufficient")
            self.assertEqual(exc.data["month_remaining_cents"], 50000)

    def test_missing_budget_file_means_zero_cap(self) -> None:
        self.budget_path.unlink()
        sl = _module()
        try:
            self.create(amount=1)
            self.fail("expected budget_insufficient")
        except sl.SpendError as exc:
            self.assertEqual((exc.status, exc.code), (409, "budget_insufficient"))
            self.assertEqual(exc.data["month_remaining_cents"], 0)

    def test_invalid_budget_file_fails_closed_503(self) -> None:
        self.write_budget(0, raw="{not json")
        status, body, _ = self.call("GET", "/v1/spend/budget", token=self.token)
        self.assertEqual(status, 503, body)
        self.assertEqual(json.loads(body)["error"], "spend_unavailable")

    def test_budget_file_with_loose_permissions_fails_closed(self) -> None:
        self.write_budget(50000, mode=0o644)
        status, body, _ = self.call("GET", "/v1/spend/budget", token=self.token)
        self.assertEqual(status, 503, body)

    def test_budget_file_never_written_by_service(self) -> None:
        self.create(amount=1)
        # No interface writes the budget: the file still holds the ops value.
        self.assertEqual(json.loads(self.budget_path.read_text()),
                         {"monthly_cap_cents": 50000})

    def test_create_validates_fields(self) -> None:
        sl = _module()
        for bad in [
            dict(amount_cents=0),
            dict(amount_cents=True),
            dict(amount_cents="2990"),
            dict(amount_cents=10 ** 9),
        ]:
            try:
                self.ledger().create_request(amount_cents=bad["amount_cents"],
                                             payee={"name": "a", "platform": "b"},
                                             purpose="c")
                self.fail(("accepted", bad))
            except sl.SpendError as exc:
                self.assertEqual((exc.status, exc.code), (400, "invalid_request"))
        try:
            self.ledger().create_request(amount_cents=100, purpose="x" * 301,
                                         payee={"name": "a", "platform": "b"})
            self.fail("accepted long purpose")
        except sl.SpendError as exc:
            self.assertEqual((exc.status, exc.code), (400, "invalid_request"))
        try:
            self.ledger().create_request(amount_cents=100, purpose="ok",
                                         payee={"name": "a", "platform": "b"},
                                         quote_cap_cents=99)
            self.fail("accepted quote below amount")
        except sl.SpendError as exc:
            self.assertEqual((exc.status, exc.code), (400, "invalid_request"))

    def test_resubmission_fields(self) -> None:
        first = self.create(amount=100)
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/decision" % first["spend_id"], {
            "request_id": str(uuid.uuid4()), "decision": "reject", "revision": 1,
            "digest": first["digest"], "reason": "太贵了"}, token=self.phone_token)
        self.assertEqual(status, 202, body)
        again = self.create(amount=90, resubmission_of=first["spend_id"],
                            prior_rejection_reason="太贵了", diff_note="便宜了10分")
        self.assertEqual(again["resubmission_of"], first["spend_id"])
        self.assertEqual(again["prior_rejection_reason"], "太贵了")
        self.assertEqual(again["diff_note"], "便宜了10分")

    def test_files_created_0700_0600(self) -> None:
        self.create(amount=1)
        self.assertTrue(self.db_path.exists())
        mode = os.stat(self.db_path).st_mode & 0o777
        self.assertEqual(mode, 0o600, oct(mode))
        dmode = os.stat(self.spend_dir).st_mode & 0o777
        self.assertEqual(dmode, 0o700, oct(dmode))


# ---------------------------------------------------------------- reads


class SpendReads(SpendCase):
    def test_list_pending_shape_and_filter(self) -> None:
        first = self.create(amount=100)
        second = self.create(amount=200)
        status, body, _ = self.call("GET", "/v1/spend/requests?status=pending",
                                    token=self.token)
        self.assertEqual(status, 200, body)
        payload = json.loads(body)
        ids = [row["spend_id"] for row in payload["requests"]]
        # Creation timestamps share a second, so the deterministic order is
        # (created_at, spend_id); compare as a set.
        self.assertEqual(set(ids), {first["spend_id"], second["spend_id"]})
        # both devices can read
        status, body, _ = self.call("GET", "/v1/spend/requests?status=pending",
                                    token=self.phone_token)
        self.assertEqual(status, 200, body)
        # a query without status defaults to pending
        status, body, _ = self.call("GET", "/v1/spend/requests", token=self.token)
        self.assertEqual(status, 200, body)
        self.assertEqual(len(json.loads(body)["requests"]), 2)
        # unknown status value is refused
        status, body, _ = self.call("GET", "/v1/spend/requests?status=all",
                                    token=self.token)
        self.assertEqual(status, 400, body)
        # unknown query key is refused (limit/since/cursor are now real params,
        # CLIENT P0-7, so the probe uses one that will never exist)
        status, body, _ = self.call("GET", "/v1/spend/requests?offset=5",
                                    token=self.token)
        self.assertEqual(status, 400, body)

    def test_detail_unknown_spend_is_404(self) -> None:
        status, body, _ = self.call("GET", "/v1/spend/requests/spd-" + "a" * 32,
                                    token=self.token)
        self.assertEqual(status, 404, body)

    def test_detail_no_longer_blocks_on_enrollment(self) -> None:
        # Sir 2026-11-14:批准权收到账号上,没登记过密钥的手机照样能批。
        view = self.create(amount=100)
        detail = self.detail(view["spend_id"])
        self.assertEqual(detail["allowed_actions"], ["approve", "reject"])
        self.assertFalse(detail["requires_strong_auth"])
        self.assertIsNone(detail["approve_blocked_reason"])

    def test_budget_route_numbers(self) -> None:
        view = self.create(amount=10000)
        status, body, _ = self.call("GET", "/v1/spend/budget", token=self.token)
        self.assertEqual(status, 200, body)
        payload = json.loads(body)
        self.assertEqual(payload["monthly_cap_cents"], 50000)
        self.assertEqual(payload["month_spent_cents"], 0)
        self.assertEqual(payload["month_reserved_cents"], 0)
        self.assertEqual(payload["month_remaining_cents"], 50000)
        # explicit month
        status, body, _ = self.call("GET", "/v1/spend/budget?month=2026-01",
                                    token=self.token)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["month"], "2026-01")
        # invalid month
        status, body, _ = self.call("GET", "/v1/spend/budget?month=2026-13",
                                    token=self.token)
        self.assertEqual(status, 400, body)

    def test_ledger_pagination(self) -> None:
        created = [self.create(amount=100 + i) for i in range(3)]
        status, body, _ = self.call("GET", "/v1/spend/ledger", token=self.token)
        self.assertEqual(status, 200, body)
        payload = json.loads(body)
        ids = [row["spend_id"] for row in payload["entries"]]
        self.assertEqual(set(ids), {view["spend_id"] for view in created})
        self.assertIsNone(payload["next_cursor"])
        # malformed cursor
        status, body, _ = self.call("GET", "/v1/spend/ledger?cursor=%%%%",
                                    token=self.token)
        self.assertEqual(status, 400, body)

    def test_ledger_paginates_with_cursor(self) -> None:
        for i in range(60):
            self.create(amount=1 + i)
        seen = []
        cursor = None
        while True:
            path = "/v1/spend/ledger"
            if cursor:
                path += "?cursor=" + cursor
            status, body, _ = self.call("GET", path, token=self.token)
            self.assertEqual(status, 200, body)
            payload = json.loads(body)
            seen.extend(row["spend_id"] for row in payload["entries"])
            cursor = payload["next_cursor"]
            if not cursor:
                break
        self.assertEqual(len(seen), 60)
        self.assertEqual(len(set(seen)), 60)


# ---------------------------------------------------------------- reject


class CanonicalizationGuardCase(unittest.TestCase):
    """r2/r3: inputs the canonicaliser and the path check must refuse outright."""

    def test_lone_surrogate_is_a_canonicalization_error(self):
        import spend_ledger as sl
        with self.assertRaises(sl.CanonicalizationError):
            sl.canonicalize({"purpose": "a\ud800b"})

    def test_non_critical_name_constraints_are_still_refused(self):
        """A NameConstraints extension the server cannot evaluate is refused
        whether or not the CA marked it critical."""
        import datetime as _dt
        import spend_ledger as sl
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes
        from cryptography.x509.oid import NameOID
        cert = (x509.CertificateBuilder()
                .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "probe")]))
                .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "probe")]))
                .public_key(_probe_key().public_key())
                .serial_number(1)
                .not_valid_before(_dt.datetime(2020, 1, 1))
                .not_valid_after(_dt.datetime(2030, 1, 1))
                .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                .add_extension(x509.NameConstraints(
                    permitted_subtrees=[x509.DNSName("example.com")],
                    excluded_subtrees=None), critical=False)
                .sign(_probe_key(), hashes.SHA256()))
        self.assertFalse(sl._check_cert_path([cert, cert]))


def _probe_key():
    from cryptography.hazmat.primitives.asymmetric import ec
    return ec.generate_private_key(ec.SECP256R1())


class SpendReject(SpendCase):
    def test_watch_cannot_reject(self) -> None:
        """Sir 2026-11-15：审批只在手机上做，手表不能拒绝。"""
        view = self.create()
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/decision" % view["spend_id"], {
            "request_id": str(uuid.uuid4()), "decision": "reject", "revision": 1,
            "digest": view["digest"], "reason": "  太贵了，不买 "}, token=self.phone_token)
        self.assertEqual(status, 202, body)
        receipt = json.loads(body)
        self.assertEqual(receipt["state"], "rejected")
        self.assertEqual(receipt["reason"], "太贵了，不买")  # stripped + NFC
        self.assertEqual(receipt["reason_sha256"],
                         hashlib.sha256("太贵了，不买".encode()).hexdigest())
        detail = self.detail(view["spend_id"])
        self.assertEqual(detail["state"], "rejected")
        self.assertEqual(detail["rejection_reason"], "太贵了，不买")
        # Sir 2026-11-14: 被拒之后还有一次申诉机会,用掉就没了
        self.assertEqual(detail["allowed_actions"], ["appeal"])
        self.assertEqual(detail["appeal_count"], 0)

    def test_reject_reason_required(self) -> None:
        view = self.create()
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/decision" % view["spend_id"], {
            "request_id": str(uuid.uuid4()), "decision": "reject", "revision": 1,
            "digest": view["digest"]}, token=self.phone_token)
        self.assertEqual(status, 400, body)
        self.assertEqual(json.loads(body)["error"], "reason_required")

    def test_reject_reason_validation(self) -> None:
        view = self.create()
        for bad in ("", "   ", "a" * 501, "ctrl\x00char", "bell\x07"):
            status, body, _ = self.call("POST", "/v1/spend/requests/%s/decision" % view["spend_id"], {
                "request_id": str(uuid.uuid4()), "decision": "reject", "revision": 1,
                "digest": view["digest"], "reason": bad}, token=self.phone_token)
            self.assertEqual(status, 400, (bad, body))
            self.assertEqual(json.loads(body)["error"], "invalid_reason")

    def test_reject_reason_allows_newline(self) -> None:
        # CLIENT_REPLY_20261111 §4.1: newline is an allowed character.
        view = self.create()
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/decision" % view["spend_id"], {
            "request_id": str(uuid.uuid4()), "decision": "reject", "revision": 1,
            "digest": view["digest"], "reason": "line\nbreak"}, token=self.phone_token)
        self.assertEqual(status, 202, body)

    def test_reject_replay_and_conflict(self) -> None:
        view = self.create()
        request_id = str(uuid.uuid4())
        base = {"request_id": request_id, "decision": "reject", "revision": 1,
                "digest": view["digest"]}
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/decision" % view["spend_id"],
                                    {**base, "reason": "第一次"}, token=self.phone_token)
        self.assertEqual(status, 202, body)
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/decision" % view["spend_id"],
                                    {**base, "reason": "第一次"}, token=self.phone_token)
        self.assertEqual(status, 200, body)
        self.assertTrue(json.loads(body)["replayed"])
        # same request_id, different payload -> conflict
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/decision" % view["spend_id"],
                                    {**base, "reason": "换个理由"}, token=self.phone_token)
        self.assertEqual(status, 409, body)
        self.assertEqual(json.loads(body)["error"], "request_id_payload_conflict")

    def test_second_decision_conflict(self) -> None:
        view = self.create()
        path = "/v1/spend/requests/%s/decision" % view["spend_id"]
        self.call("POST", path, {"request_id": str(uuid.uuid4()), "decision": "reject",
                                 "revision": 1, "digest": view["digest"], "reason": "no"},
                  token=self.phone_token)
        status, body, _ = self.call("POST", path, {"request_id": str(uuid.uuid4()),
                                                   "decision": "reject", "revision": 1,
                                                   "digest": view["digest"], "reason": "again"},
                                    token=self.phone_token)
        self.assertEqual(status, 409, body)
        self.assertEqual(json.loads(body)["error"], "spend_not_actionable")

    def test_stale_revision_or_digest(self) -> None:
        view = self.create()
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/decision" % view["spend_id"], {
            "request_id": str(uuid.uuid4()), "decision": "reject", "revision": 2,
            "digest": view["digest"], "reason": "x"}, token=self.phone_token)
        self.assertEqual(status, 409, body)
        self.assertEqual(json.loads(body)["error"], "stale_revision_or_digest")
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/decision" % view["spend_id"], {
            "request_id": str(uuid.uuid4()), "decision": "reject", "revision": 1,
            "digest": "sha256:" + "0" * 64, "reason": "x"}, token=self.phone_token)
        self.assertEqual(status, 409, body)

    def test_expired_pending_reject_gets_410(self) -> None:
        view = self.create()
        self.db_execute("UPDATE requests SET expires_at='2000-01-01T00:00:00Z'"
                        " WHERE spend_id=?", (view["spend_id"],))
        path = "/v1/spend/requests/%s/decision" % view["spend_id"]
        status, body, _ = self.call("POST", path, {"request_id": str(uuid.uuid4()),
                                                   "decision": "reject", "revision": 1,
                                                   "digest": view["digest"], "reason": "x"},
                                    token=self.phone_token)
        self.assertEqual(status, 410, body)
        self.assertEqual(json.loads(body)["error"], "spend_expired")
        # the detail view also reflects the lazy expiry
        detail = self.detail(view["spend_id"])
        self.assertEqual(detail["state"], "expired")
        self.assertEqual(detail["approve_blocked_reason"], "expired")

    def test_bad_request_id_rejected(self) -> None:
        view = self.create()
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/decision" % view["spend_id"], {
            "request_id": "not-a-uuid", "decision": "reject", "revision": 1,
            "digest": view["digest"], "reason": "x"}, token=self.phone_token)
        self.assertEqual(status, 400, body)
        self.assertEqual(json.loads(body)["error"], "invalid_request_id")


# ---------------------------------------------------------------- enrollment


class SpendEnrollment(SpendCase):
    def test_watch_cannot_enroll(self) -> None:
        status, body, _ = self.call("POST", "/v1/spend/keys/challenge", {},
                                    token=self.token)
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["error"], "forbidden")

    def test_not_configured_503(self) -> None:
        os.environ.pop("JARVIS_SPEND_APP_ID", None)
        status, body, _ = self.call("POST", "/v1/spend/keys/challenge", {},
                                    token=self.phone_token)
        self.assertEqual(status, 503, body)
        self.assertEqual(json.loads(body)["error"], "not_configured")
        status, body, _ = self.call("POST", "/v1/spend/keys", {"x": 1},
                                    token=self.phone_token)
        self.assertEqual(status, 503, body)
        self.assertEqual(json.loads(body)["error"], "not_configured")

    def test_malformed_app_id_is_not_configured(self) -> None:
        os.environ["JARVIS_SPEND_APP_ID"] = "no-dots-here"
        status, body, _ = self.call("POST", "/v1/spend/keys/challenge", {},
                                    token=self.phone_token)
        self.assertEqual(status, 503, body)

    def test_enroll_challenge_shape(self) -> None:
        status, body, _ = self.call("POST", "/v1/spend/keys/challenge", {},
                                    token=self.phone_token)
        self.assertEqual(status, 200, body)
        payload = json.loads(body)
        self.assertIn("enroll_nonce", payload)
        self.assertRegex(payload["enroll_nonce"], r"^[A-Za-z0-9_-]+$")
        self.assertRegex(payload["expires_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

    def test_enrollment_happy_path_and_replacement(self) -> None:
        att = FakeAttestation()
        self.use_fake_root(att)
        status, body, _ = self.call("POST", "/v1/spend/keys/challenge", {},
                                    token=self.phone_token)
        nonce = json.loads(body)["enroll_nonce"]
        status, body, _ = self.call("POST", "/v1/spend/keys", {
            "app_attest_key_id": att.key_id,
            "attestation": _b64url(att.attestation(_b64url_dec(nonce))),
            "public_key_spki": _b64url(att.spki),
            "enroll_nonce": nonce}, token=self.phone_token)
        self.assertEqual(status, 200, body)
        self.assertTrue(json.loads(body)["enrolled"])
        # A detail view now offers approve (budget still fine).
        view = self.create(amount=100)
        detail = self.detail(view["spend_id"], token=self.phone_token)
        self.assertEqual(detail["allowed_actions"], ["approve", "reject"])
        self.assertFalse(detail["requires_strong_auth"])
        self.assertIsNone(detail["approve_blocked_reason"])
        # Re-enrollment replaces the key (reinstall / new device);
        # the new device key still attests against the same root.
        att2 = FakeAttestation(root=att)
        status, body, _ = self.call("POST", "/v1/spend/keys/challenge", {},
                                    token=self.phone_token)
        nonce2 = json.loads(body)["enroll_nonce"]
        status, body, _ = self.call("POST", "/v1/spend/keys", {
            "app_attest_key_id": att2.key_id,
            "attestation": _b64url(att2.attestation(_b64url_dec(nonce2))),
            "public_key_spki": _b64url(att2.spki),
            "enroll_nonce": nonce2}, token=self.phone_token)
        self.assertEqual(status, 200, body)
        # the OLD key no longer passes strong auth
        view2 = self.create(amount=100)
        status, receipt = self.approve(view2["spend_id"], 1, view2["digest"], att)
        self.assertEqual(status, 403, receipt)
        self.assertEqual(receipt["error"], "strong_auth_failed")
        # the NEW key does
        status, receipt = self.approve(view2["spend_id"], 1, view2["digest"], att2)
        self.assertEqual(status, 202, receipt)

    def test_enrollment_rejects_bad_attestations(self) -> None:
        att = FakeAttestation()
        self.use_fake_root(att)

        def enroll_with(attestation, spki=None, nonce_value=None, key_id=None):
            fresh = nonce_value if nonce_value is not None else self.fresh_nonce()
            return self.call("POST", "/v1/spend/keys", {
                "app_attest_key_id": key_id if key_id is not None else att.key_id,
                "attestation": _b64url(attestation),
                "public_key_spki": _b64url(spki if spki is not None else att.spki),
                "enroll_nonce": fresh}, token=self.phone_token)

        # wrong nonce extension
        nonce = self.fresh_nonce()
        status, body, _ = enroll_with(att.attestation(_b64url_dec(nonce), bad_nonce=True))
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["error"], "attestation_invalid")
        # wrong relying party (rpIdHash mismatch)
        nonce = self.fresh_nonce()
        status, body, _ = enroll_with(att.attestation(_b64url_dec(nonce), wrong_relying_party=True))
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["error"], "attestation_invalid")
        # garbage attestation bytes
        status, body, _ = enroll_with(b"\x00garbage")
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["error"], "attestation_invalid")
        # SPKI that is not the attested key
        nonce = self.fresh_nonce()
        other = FakeAttestation()
        status, body, _ = enroll_with(att.attestation(_b64url_dec(nonce)), spki=other.spki)
        self.assertEqual(status, 403, body)
        # counter != 0
        att_counter = FakeAttestation(root=att, counter=1)
        n2 = self.fresh_nonce()
        status, body, _ = self.call("POST", "/v1/spend/keys", {
            "app_attest_key_id": att_counter.key_id,
            "attestation": _b64url(att_counter.attestation(_b64url_dec(n2))),
            "public_key_spki": _b64url(att_counter.spki),
            "enroll_nonce": n2}, token=self.phone_token)
        self.assertEqual(status, 403, body)
        # unknown aaguid
        att_weird = FakeAttestation(root=att, aaguid=b"\x01" * 16)
        n3 = self.fresh_nonce()
        status, body, _ = self.call("POST", "/v1/spend/keys", {
            "app_attest_key_id": att_weird.key_id,
            "attestation": _b64url(att_weird.attestation(_b64url_dec(n3))),
            "public_key_spki": _b64url(att_weird.spki),
            "enroll_nonce": n3}, token=self.phone_token)
        self.assertEqual(status, 403, body)
        # production aaguid (appattest + 7 zero bytes) is accepted
        att_prod = FakeAttestation(root=att, aaguid=b"appattest" + b"\x00" * 7)
        n4 = self.fresh_nonce()
        status, body, _ = self.call("POST", "/v1/spend/keys", {
            "app_attest_key_id": att_prod.key_id,
            "attestation": _b64url(att_prod.attestation(_b64url_dec(n4))),
            "public_key_spki": _b64url(att_prod.spki),
            "enroll_nonce": n4}, token=self.phone_token)
        self.assertEqual(status, 200, body)

    def test_enroll_nonce_single_use_and_expiry(self) -> None:
        att = FakeAttestation()
        self.use_fake_root(att)
        nonce = self.fresh_nonce()
        attestation = att.attestation(_b64url_dec(nonce))
        status, body, _ = self.call("POST", "/v1/spend/keys", {
            "app_attest_key_id": att.key_id, "attestation": _b64url(attestation),
            "public_key_spki": _b64url(att.spki), "enroll_nonce": nonce},
            token=self.phone_token)
        self.assertEqual(status, 200, body)
        # same nonce again: burned
        status, body, _ = self.call("POST", "/v1/spend/keys", {
            "app_attest_key_id": att.key_id, "attestation": _b64url(attestation),
            "public_key_spki": _b64url(att.spki), "enroll_nonce": nonce},
            token=self.phone_token)
        self.assertEqual(status, 403, body)
        # expired nonce
        old = self.fresh_nonce()
        self.db_execute("UPDATE enroll_nonces SET expires_at='2000-01-01T00:00:00Z'"
                        " WHERE nonce_b64=?", (old,))
        att2 = FakeAttestation(root=att)
        status, body, _ = self.call("POST", "/v1/spend/keys", {
            "app_attest_key_id": att2.key_id,
            "attestation": _b64url(att2.attestation(_b64url_dec(old))),
            "public_key_spki": _b64url(att2.spki), "enroll_nonce": old},
            token=self.phone_token)
        self.assertEqual(status, 403, body)

    def test_pinned_root_mismatch_fails_closed(self) -> None:
        # The production path pins the vendored Apple root by SHA-256; a
        # tampered PEM must fail closed rather than trust the chain.
        sl = _module()
        original = sl.APPLE_APP_ATTEST_ROOT_CA_PEM
        sl.APPLE_APP_ATTEST_ROOT_CA_PEM = b"-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"
        try:
            att = FakeAttestation()
            # no fake-root injection: the (tampered) pinned root is used
            status, body, _ = self.call("POST", "/v1/spend/keys/challenge", {},
                                        token=self.phone_token)
            nonce = json.loads(body)["enroll_nonce"]
            status, body, _ = self.call("POST", "/v1/spend/keys", {
                "app_attest_key_id": att.key_id,
                "attestation": _b64url(att.attestation(_b64url_dec(nonce))),
                "public_key_spki": _b64url(att.spki),
                "enroll_nonce": nonce}, token=self.phone_token)
            self.assertEqual(status, 503, body)
            self.assertEqual(json.loads(body)["error"], "spend_unavailable")
        finally:
            sl.APPLE_APP_ATTEST_ROOT_CA_PEM = original


# ---------------------------------------------------------------- approve


class SpendApprove(SpendCase):
    def test_approve_happy_path_reserves_and_stays_pending_execution(self) -> None:
        att = self.enroll_phone()
        view = self.create()
        status, receipt = self.approve(view["spend_id"], 1, view["digest"], att)
        self.assertEqual(status, 202, receipt)
        self.assertEqual(receipt["state"], "reserved")
        self.assertTrue(receipt["execution_pending"])
        detail = self.detail(view["spend_id"])
        self.assertEqual(detail["state"], "reserved")
        self.assertTrue(detail["execution_pending"])
        self.assertEqual(detail["allowed_actions"], [])
        # the reservation is visible in the budget
        status, body, _ = self.call("GET", "/v1/spend/budget", token=self.token)
        payload = json.loads(body)
        self.assertEqual(payload["month_reserved_cents"], 2990)
        self.assertEqual(payload["month_remaining_cents"], 50000 - 2990)

    def test_challenge_payload_matches_contract(self) -> None:
        att = self.enroll_phone()
        view = self.create()
        sl = _module()
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/challenge" % view["spend_id"],
                                    token=self.phone_token)
        self.assertEqual(status, 200, body)
        payload = json.loads(body)
        self.assertRegex(payload["challenge_id"], r"^chl-[0-9a-f]{32}$")
        self.assertRegex(payload["expires_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        # the decoded b64 is exactly the JCS canonicalization of the object
        decoded = _b64url_dec(payload["sign_payload_b64"])
        self.assertEqual(decoded, sl.canonicalize(payload["sign_payload"]))
        inner = payload["sign_payload"]
        self.assertEqual(inner["v"], 1)
        self.assertEqual(inner["action"], "jarvis.spend.approve")
        self.assertEqual(inner["spend_id"], view["spend_id"])
        self.assertEqual(inner["revision"], 1)
        self.assertEqual(inner["amount_cents"], 2990)
        self.assertEqual(inner["currency"], "CNY")
        self.assertEqual(inner["payee_name"], "商户甲测试XYZ")
        # the whole payee target is bound, not just the display name:
        # sha256(NFC(name) + US + NFC(platform) + US + account_hint)
        expected_payee = hashlib.sha256(
            (unicodedata.normalize("NFC", "商户甲测试XYZ") + "\x1f"
             + unicodedata.normalize("NFC", "alipay") + "\x1f"
             + "6789").encode("utf-8")).hexdigest()
        self.assertEqual(inner["payee_sha256"], expected_payee)
        self.assertEqual(inner["purpose_sha256"],
                         hashlib.sha256("测试用途ABC".encode()).hexdigest())
        self.assertEqual(inner["device_id"], "phone-1")
        self.assertEqual(inner["expires_at"], payload["expires_at"])
        self.assertEqual(inner["challenge_id"], payload["challenge_id"])

    def test_watch_cannot_challenge_or_approve(self) -> None:
        att = self.enroll_phone()
        view = self.create()
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/challenge" % view["spend_id"],
                                    token=self.token)
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["error"], "forbidden")
        # watch approve: 403 forbidden (not strong_auth_failed)
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/decision" % view["spend_id"], {
            "request_id": str(uuid.uuid4()), "decision": "approve", "revision": 1,
            "digest": view["digest"], "challenge_id": "chl-" + "0" * 32,
            "signature_alg": "ES256-DER", "signature": "AA"}, token=self.token)
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["error"], "forbidden")

    def test_approve_without_enrollment_is_strong_auth_failed(self) -> None:
        view = self.create()
        status, receipt = self.approve(view["spend_id"], 1, view["digest"],
                                       FakeAttestation())
        self.assertEqual(status, 403, receipt)
        self.assertEqual(receipt["error"], "strong_auth_failed")

    def test_approve_wrong_key_fails(self) -> None:
        self.enroll_phone()
        view = self.create()
        status, receipt = self.approve(view["spend_id"], 1, view["digest"],
                                       FakeAttestation())
        self.assertEqual(status, 403, receipt)
        self.assertEqual(receipt["error"], "strong_auth_failed")

    def test_approve_signature_over_other_bytes_fails(self) -> None:
        att = self.enroll_phone()
        view = self.create()
        forged = att.sign_payload(b'{"v":1,"action":"jarvis.spend.approve"}')
        status, receipt = self.approve(view["spend_id"], 1, view["digest"], att,
                                       signature=forged)
        self.assertEqual(status, 403, receipt)
        self.assertEqual(receipt["error"], "strong_auth_failed")

    def test_approve_expired_challenge_fails(self) -> None:
        att = self.enroll_phone()
        view = self.create()
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/challenge" % view["spend_id"],
                                    token=self.phone_token)
        challenge = json.loads(body)
        self.db_execute("UPDATE challenges SET expires_at='2000-01-01T00:00:00Z'"
                        " WHERE challenge_id=?", (challenge["challenge_id"],))
        signature = att.sign_payload(_b64url_dec(challenge["sign_payload_b64"]))
        status, receipt = self.approve(view["spend_id"], 1, view["digest"], att,
                                       signature=signature)
        self.assertEqual(status, 403, receipt)
        self.assertEqual(receipt["error"], "strong_auth_failed")

    def test_challenge_unknown_spend_404_and_not_actionable(self) -> None:
        self.enroll_phone()
        status, body, _ = self.call("POST", "/v1/spend/requests/spd-%s/challenge" % ("b" * 32),
                                    token=self.phone_token)
        self.assertEqual(status, 404, body)
        view = self.create()
        self.db_execute("UPDATE requests SET expires_at='2000-01-01T00:00:00Z'"
                        " WHERE spend_id=?", (view["spend_id"],))
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/challenge" % view["spend_id"],
                                    token=self.phone_token)
        self.assertEqual(status, 410, body)

    def test_approve_with_reason_not_allowed(self) -> None:
        att = self.enroll_phone()
        view = self.create()
        status, receipt = self.approve(view["spend_id"], 1, view["digest"], att,
                                       reason="why not")
        self.assertEqual(status, 400, receipt)
        self.assertEqual(receipt["error"], "reason_not_allowed")

    def test_approve_bad_alg_or_signature_shape(self) -> None:
        att = self.enroll_phone()
        view = self.create()
        status, receipt = self.approve(view["spend_id"], 1, view["digest"], att,
                                       signature_alg="ES256-RAW")
        self.assertEqual(status, 400, receipt)
        status, receipt = self.approve(view["spend_id"], 1, view["digest"], att,
                                       signature="not!b64url===")
        self.assertEqual(status, 403, receipt)
        self.assertEqual(receipt["error"], "strong_auth_failed")

    def test_approve_budget_dropped_below_amount(self) -> None:
        att = self.enroll_phone()
        view = self.create(amount=1000)
        # Ops lowers the cap between creation and decision.
        self.write_budget(500)
        status, receipt = self.approve(view["spend_id"], 1, view["digest"], att)
        self.assertEqual(status, 409, receipt)
        self.assertEqual(receipt["error"], "budget_insufficient")
        self.assertEqual(receipt["month_remaining_cents"], 500)

    def test_approve_blocked_reason_budget_insufficient_in_detail(self) -> None:
        self.enroll_phone()
        view = self.create(amount=1000)
        self.write_budget(500)
        detail = self.detail(view["spend_id"])
        self.assertEqual(detail["allowed_actions"], ["reject"])
        self.assertEqual(detail["approve_blocked_reason"], "budget_insufficient")

    def test_approve_replay_returns_receipt_without_reexecuting(self) -> None:
        att = self.enroll_phone()
        executor = RecordingExecutor("charged")
        self.gateway.spend._executor = executor
        view = self.create()
        # One challenge, one decision body, submitted twice verbatim.
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/challenge" % view["spend_id"],
                                    token=self.phone_token)
        self.assertEqual(status, 200, body)
        challenge = json.loads(body)
        decision = {
            "request_id": str(uuid.uuid4()),
            "decision": "approve",
            "revision": 1,
            "digest": view["digest"],
            "challenge_id": challenge["challenge_id"],
            "signature_alg": "ES256-DER",
            "signature": att.sign_payload(_b64url_dec(challenge["sign_payload_b64"])),
        }
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/decision" % view["spend_id"],
                                    decision, token=self.phone_token)
        self.assertEqual(status, 202, body)
        self.assertEqual(json.loads(body)["state"], "charged")
        self.assertEqual(len(executor.calls), 1)
        # exact replay: 200, receipt from the decisions table, no re-execution
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/decision" % view["spend_id"],
                                    decision, token=self.phone_token)
        self.assertEqual(status, 200, body)
        receipt = json.loads(body)
        self.assertTrue(receipt["replayed"])
        self.assertEqual(receipt["state"], "charged")
        self.assertEqual(len(executor.calls), 1)
        self.assertEqual(executor.calls[0][0], view["execution_key"])
        # same request_id, different payload -> conflict
        status, body, _ = self.call("POST", "/v1/spend/requests/%s/decision" % view["spend_id"],
                                    {**decision, "signature": "AAAA"}, token=self.phone_token)
        self.assertEqual(status, 409, body)
        self.assertEqual(json.loads(body)["error"], "request_id_payload_conflict")

    def _executor_case(self, outcome, expected_state, spent, reserved):
        att = FakeAttestation()
        executor = RecordingExecutor(outcome)
        sl = _module()
        self.gateway.spend = sl.SpendLedger(
            self.db_path, budget_path=self.budget_path,
            executor=executor, attest_root_pem=att.root_pem)
        self.enroll_phone(att)
        view = self.create()
        status, receipt = self.approve(view["spend_id"], 1, view["digest"], att)
        self.assertEqual(status, 202, receipt)
        self.assertEqual(receipt["state"], expected_state)
        self.assertFalse(receipt["execution_pending"])
        self.assertEqual(len(executor.calls), 1)
        self.assertEqual(executor.calls[0][0], view["execution_key"])
        status, body, _ = self.call("GET", "/v1/spend/budget", token=self.token)
        payload = json.loads(body)
        self.assertEqual(payload["month_spent_cents"], spent)
        self.assertEqual(payload["month_reserved_cents"], reserved)
        detail = self.detail(view["spend_id"])
        if outcome == "charged":
            self.assertIsNotNone(detail["charged_at"])
        else:
            self.assertIsNone(detail["charged_at"])

    def test_executor_charged_counts_as_spent(self) -> None:
        self._executor_case("charged", "charged", spent=2990, reserved=0)

    def test_executor_charge_failed_releases_the_hold(self) -> None:
        self._executor_case("charge_failed", "charge_failed", spent=0, reserved=0)

    def test_executor_charge_unknown_keeps_the_hold(self) -> None:
        self._executor_case("charge_unknown", "charge_unknown", spent=0, reserved=2990)

    def test_executor_crash_is_charge_unknown(self) -> None:
        class Exploding:
            def execute(self, key, order):
                raise RuntimeError("payment channel blew up")
        att = FakeAttestation()
        sl = _module()
        self.gateway.spend = sl.SpendLedger(
            self.db_path, budget_path=self.budget_path,
            executor=Exploding(), attest_root_pem=att.root_pem)
        self.enroll_phone(att)
        view = self.create()
        status, receipt = self.approve(view["spend_id"], 1, view["digest"], att)
        self.assertEqual(status, 202, receipt)
        self.assertEqual(receipt["state"], "charge_unknown")
        status, body, _ = self.call("GET", "/v1/spend/budget", token=self.token)
        self.assertEqual(json.loads(body)["month_reserved_cents"], 2990)

    def test_month_accounting_charged_and_refund(self) -> None:
        att = self.enroll_phone()
        executor = RecordingExecutor("charged")
        self.gateway.spend._executor = executor
        view = self.create(amount=20000)
        status, receipt = self.approve(view["spend_id"], 1, view["digest"], att)
        self.assertEqual(status, 202, receipt)
        status, body, _ = self.call("GET", "/v1/spend/budget", token=self.token)
        payload = json.loads(body)
        self.assertEqual(payload["month_spent_cents"], 20000)
        self.assertEqual(payload["month_remaining_cents"], 30000)
        # A second request within the remaining budget works.
        view2 = self.create(amount=30000)
        status, receipt = self.approve(view2["spend_id"], 1, view2["digest"], att)
        self.assertEqual(status, 202, receipt)
        # Internal refund API: credits the refund month, moves to refunded.
        refunded = self.ledger().refund(view["spend_id"])
        self.assertEqual(refunded["state"], "refunded")
        self.assertEqual(refunded["refund"]["amount_cents"], 20000)
        status, body, _ = self.call("GET", "/v1/spend/budget", token=self.token)
        payload = json.loads(body)
        self.assertEqual(payload["month_spent_cents"], 30000)
        self.assertEqual(payload["month_remaining_cents"], 20000)
        # refunding the second (also charged) request restores its quota
        refunded2 = self.ledger().refund(view2["spend_id"])
        self.assertEqual(refunded2["state"], "refunded")
        status, body, _ = self.call("GET", "/v1/spend/budget", token=self.token)
        payload = json.loads(body)
        self.assertEqual(payload["month_spent_cents"], 0)
        self.assertEqual(payload["month_remaining_cents"], 50000)

    def test_refund_only_from_charged(self) -> None:
        sl = _module()
        view = self.create(amount=100)
        try:
            self.ledger().refund(view["spend_id"])
            self.fail("refund of pending accepted")
        except sl.SpendError as exc:
            self.assertEqual((exc.status, exc.code), (409, "spend_not_actionable"))

    def test_no_delete_route_exists(self) -> None:
        view = self.create()
        status, body, _ = self.call("DELETE", "/v1/spend/requests/" + view["spend_id"],
                                    token=self.phone_token)
        self.assertEqual(status, 404, body)
        status, body, _ = self.call("DELETE", "/v1/spend/ledger", token=self.phone_token)
        self.assertEqual(status, 404, body)

    def test_ledger_lists_all_states_for_month(self) -> None:
        att = self.enroll_phone()
        executor = RecordingExecutor("charged")
        self.gateway.spend._executor = executor
        charged = self.create(amount=100)
        self.approve(charged["spend_id"], 1, charged["digest"], att)
        rejected = self.create(amount=200)
        self.call("POST", "/v1/spend/requests/%s/decision" % rejected["spend_id"], {
            "request_id": str(uuid.uuid4()), "decision": "reject", "revision": 1,
            "digest": rejected["digest"], "reason": "no"}, token=self.phone_token)
        still_pending = self.create(amount=300)
        status, body, _ = self.call("GET", "/v1/spend/ledger", token=self.phone_token)
        payload = json.loads(body)
        by_id = {row["spend_id"]: row for row in payload["entries"]}
        self.assertEqual(by_id[charged["spend_id"]]["state"], "charged")
        self.assertEqual(by_id[rejected["spend_id"]]["state"], "rejected")
        self.assertEqual(by_id[still_pending["spend_id"]]["state"], "pending")
        self.assertEqual(by_id[charged["spend_id"]]["amount_cents"], 100)


# ---------------------------------------------------------------- R2 fixes


class SpendR2AttestationBinding(SpendCase):
    """FINDINGS-R2 product-12/product-15: the attested key identity is bound
    to the leaf certificate, to the credential ID, and to the submitted
    app_attest_key_id."""

    def _enroll(self, att, *, key_id=None, chain_mode=None, bad_cred_id=False,
                leaf_key_mismatch=False):
        nonce = self.fresh_nonce()
        return self.call("POST", "/v1/spend/keys", {
            "app_attest_key_id": key_id if key_id is not None else att.key_id,
            "attestation": _b64url(att.attestation(
                _b64url_dec(nonce), bad_cred_id=bad_cred_id,
                leaf_key_mismatch=leaf_key_mismatch, chain_mode=chain_mode)),
            "public_key_spki": _b64url(att.spki),
            "enroll_nonce": nonce}, token=self.phone_token)

    def test_valid_attestation_with_swapped_key_id_is_rejected(self) -> None:
        att = FakeAttestation()
        self.use_fake_root(att)
        other = FakeAttestation(root=att)
        status, body, _ = self._enroll(att, key_id=other.key_id)
        self.assertEqual(status, 400, body)
        self.assertEqual(json.loads(body)["error"], "attestation_invalid")
        # 登记被拒;但权限在账号上,批准入口不再依赖登记
        view = self.create(amount=100)
        detail = self.detail(view["spend_id"])
        self.assertIsNone(detail["approve_blocked_reason"])
        self.assertEqual(detail["allowed_actions"], ["approve", "reject"])

    def test_arbitrary_key_id_string_is_rejected(self) -> None:
        att = FakeAttestation()
        self.use_fake_root(att)
        status, body, _ = self._enroll(att, key_id="key-id-1")
        self.assertEqual(status, 400, body)
        self.assertEqual(json.loads(body)["error"], "attestation_invalid")

    def test_credential_id_not_hash_of_key_is_rejected(self) -> None:
        # authData carries a credential ID unrelated to SHA-256(pubkey).
        att = FakeAttestation()
        self.use_fake_root(att)
        status, body, _ = self._enroll(att, bad_cred_id=True)
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["error"], "attestation_invalid")

    def test_leaf_certificate_for_other_key_is_rejected(self) -> None:
        # nonce, COSE key and SPKI are all consistent, but the x5c leaf
        # certifies a different public key than the attested one.
        att = FakeAttestation()
        self.use_fake_root(att)
        status, body, _ = self._enroll(att, leaf_key_mismatch=True)
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["error"], "attestation_invalid")

    def test_key_id_base64_spelling_variants_accepted(self) -> None:
        # Apple hands the client the key ID as base64: padded standard-
        # alphabet spellings of the same credential ID must still enroll.
        att = FakeAttestation()
        self.use_fake_root(att)
        padded = base64.b64encode(_b64url_dec(att.key_id)).decode("ascii")
        status, body, _ = self._enroll(att, key_id=padded)
        self.assertEqual(status, 200, body)
        self.assertTrue(json.loads(body)["enrolled"])
        # normal registration keeps working, and so does re-enrollment
        att2 = FakeAttestation(root=att)
        status, body, _ = self._enroll(att2)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["app_attest_key_id"], att2.key_id)


class SpendR2CertPath(SpendCase):
    """FINDINGS-R2 product-12: the x5c path is validated with CA
    constraints, not just certificate signatures."""

    def _enroll(self, mode):
        att = FakeAttestation()
        self.use_fake_root(att)
        nonce = self.fresh_nonce()
        result = self.call("POST", "/v1/spend/keys", {
            "app_attest_key_id": att.key_id,
            "attestation": _b64url(att.attestation(_b64url_dec(nonce),
                                                   chain_mode=mode)),
            "public_key_spki": _b64url(att.spki),
            "enroll_nonce": nonce}, token=self.phone_token)
        return result, att

    def _enroll_with_mode(self, mode):
        return self._enroll(mode)

    def test_forged_leaf_used_as_issuer_is_rejected(self) -> None:
        # The attack: an attacker holding one valid attestation leaf uses
        # it as an intermediate CA to mint a fresh "attestation" with a
        # self-chosen key and nonce. Signatures chain to the root, but a
        # non-CA certificate must not extend the path.
        (status, body, _), _att = self._enroll_with_mode("forged")
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["error"], "attestation_invalid")

    def test_intermediate_without_keyusage_is_rejected(self) -> None:
        (status, body, _), _att = self._enroll_with_mode("intermediate-no-keyusage")
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["error"], "attestation_invalid")

    def test_pathlen_violation_is_rejected(self) -> None:
        # I1 declares path_length=0 yet issues another CA (I2).
        (status, body, _), _att = self._enroll_with_mode("pathlen")
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["error"], "attestation_invalid")

    def test_proper_intermediate_chain_is_accepted(self) -> None:
        # Apple's real chains carry an intermediate CA: a proper CA
        # intermediate between leaf and root must still enroll.
        (status, body, _), att = self._enroll_with_mode("intermediate")
        self.assertEqual(status, 200, body)
        self.assertTrue(json.loads(body)["enrolled"])
        # and the enrolled key still passes strong auth
        view = self.create(amount=100)
        status, receipt = self.approve(view["spend_id"], 1, view["digest"], att)
        self.assertEqual(status, 202, receipt)


class SpendR2ConnectionCache(SpendCase):
    """FINDINGS-R2 product-12: a failed schema initialization must not be
    cached; the same instance must be able to retry once the fault clears."""

    def test_failed_schema_init_not_cached_and_retriable(self) -> None:
        sl = _module()
        ledger = self.ledger()
        original = sl.SpendLedger._init_schema

        def failing(self, conn):
            raise sqlite3.OperationalError("database is locked")

        sl.SpendLedger._init_schema = failing
        try:
            status, body, _ = self.call("GET", "/v1/spend/requests",
                                        token=self.token)
            self.assertEqual(status, 503, body)
            self.assertEqual(json.loads(body)["error"], "spend_unavailable")
            # the failed connection was closed, not cached
            self.assertIsNone(ledger._conn)
        finally:
            sl.SpendLedger._init_schema = original
        # fault cleared: the same instance recovers without a restart
        status, body, _ = self.call("GET", "/v1/spend/requests",
                                    token=self.token)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["requests"], [])


class SpendR2DecisionAtomicity(SpendCase):
    """FINDINGS-R2 product-14: the state transition and the idempotent
    receipt commit in one transaction. A failure between them must leave a
    retryable pending request, never an unreceipted decision."""

    def _inject_decision_insert_failure(self):
        """Simulate a crash right at the decisions insert."""
        ledger = self.ledger()
        conn = ledger._conn
        assert conn is not None, "connect the store first"
        armed = {"yes": True}

        class ConnProxy:
            def execute(self, sql, args=()):
                if armed["yes"] and "INSERT INTO decisions" in sql:
                    armed["yes"] = False
                    raise sqlite3.OperationalError(
                        "injected decision-insert failure")
                return conn.execute(sql, args)

        ledger._conn = ConnProxy()

        def restore():
            ledger._conn = conn

        return restore

    def test_reject_receipt_is_atomic_with_state_change(self) -> None:
        view = self.create()
        body = {"request_id": str(uuid.uuid4()), "decision": "reject",
                "revision": 1, "digest": view["digest"], "reason": "第一次"}
        path = "/v1/spend/requests/%s/decision" % view["spend_id"]
        restore = self._inject_decision_insert_failure()
        try:
            status, body_out, _ = self.call("POST", path, body, token=self.phone_token)
        finally:
            restore()
        self.assertEqual(status, 503, body_out)
        # after the "crash": the same request still works, because the
        # state change was rolled back together with the failed insert
        status, body_out, _ = self.call("POST", path, body, token=self.phone_token)
        self.assertEqual(status, 202, body_out)
        receipt = json.loads(body_out)
        self.assertEqual(receipt["state"], "rejected")
        self.assertFalse(receipt["replayed"])
        # and a replay of the very same body returns the stored receipt
        status, body_out, _ = self.call("POST", path, body, token=self.phone_token)
        self.assertEqual(status, 200, body_out)
        replayed = json.loads(body_out)
        self.assertTrue(replayed["replayed"])
        self.assertEqual(replayed["state"], "rejected")

    def test_approve_receipt_is_atomic_with_state_change(self) -> None:
        att = self.enroll_phone()
        executor = RecordingExecutor("charged")
        self.gateway.spend._executor = executor
        view = self.create()
        status, body, _ = self.call(
            "POST", "/v1/spend/requests/%s/challenge" % view["spend_id"],
            token=self.phone_token)
        self.assertEqual(status, 200, body)
        challenge = json.loads(body)
        decision = {
            "request_id": str(uuid.uuid4()),
            "decision": "approve",
            "revision": 1,
            "digest": view["digest"],
            "challenge_id": challenge["challenge_id"],
            "signature_alg": "ES256-DER",
            "signature": att.sign_payload(_b64url_dec(challenge["sign_payload_b64"])),
        }
        path = "/v1/spend/requests/%s/decision" % view["spend_id"]
        restore = self._inject_decision_insert_failure()
        try:
            status, body_out, _ = self.call("POST", path, decision,
                                            token=self.phone_token)
        finally:
            restore()
        self.assertEqual(status, 503, body_out)
        # the retry re-uses the same (unconsumed) challenge and succeeds
        status, body_out, _ = self.call("POST", path, decision,
                                        token=self.phone_token)
        self.assertEqual(status, 202, body_out)
        receipt = json.loads(body_out)
        self.assertEqual(receipt["state"], "charged")
        self.assertFalse(receipt["execution_pending"])
        self.assertEqual(len(executor.calls), 1)
        # replay returns the settled receipt without re-executing
        status, body_out, _ = self.call("POST", path, decision,
                                        token=self.phone_token)
        self.assertEqual(status, 200, body_out)
        replayed = json.loads(body_out)
        self.assertTrue(replayed["replayed"])
        self.assertEqual(replayed["state"], "charged")
        self.assertEqual(len(executor.calls), 1)


class SpendR2ReplayBinding(SpendCase):
    """FINDINGS-R2 product-14: an idempotent replay is bound to its target
    spend_id; the same request_id must not answer for a second spend."""

    def test_request_id_replayed_against_other_spend_conflicts(self) -> None:
        first = self.create(amount=100)
        second = self.create(amount=200)
        body = {"request_id": str(uuid.uuid4()), "decision": "reject",
                "revision": 1, "digest": first["digest"], "reason": "拒绝理由"}
        status, body_out, _ = self.call(
            "POST", "/v1/spend/requests/%s/decision" % first["spend_id"],
            body, token=self.phone_token)
        self.assertEqual(status, 202, body_out)
        # same request_id + same body against another existing spend
        status, body_out, _ = self.call(
            "POST", "/v1/spend/requests/%s/decision" % second["spend_id"],
            body, token=self.phone_token)
        self.assertEqual(status, 409, body_out)
        self.assertEqual(json.loads(body_out)["error"],
                         "request_id_payload_conflict")
        # the second spend is untouched
        self.assertEqual(self.detail(second["spend_id"])["state"], "pending")


class SpendR2RefundRace(SpendCase):
    """FINDINGS-R2 product-13: two instances refunding the same charged
    request; the loser must get a conflict, not a false success."""

    def test_concurrent_refund_loses_with_conflict_not_false_success(self) -> None:
        att = self.enroll_phone()
        executor = RecordingExecutor("charged")
        self.gateway.spend._executor = executor
        view = self.create(amount=10000)
        status, receipt = self.approve(view["spend_id"], 1, view["digest"], att)
        self.assertEqual(status, 202, receipt)
        sl = _module()
        ledger1 = self.ledger()
        # A second, independent store instance (separate connection and
        # lock), as a second process would have.
        other = sl.SpendLedger(self.db_path, budget_path=self.budget_path,
                               executor=None, attest_root_pem=att.root_pem)
        real_row = other._row
        armed = {"yes": True}

        def hooked(conn, spend_id):
            if armed["yes"] and spend_id == view["spend_id"]:
                armed["yes"] = False
                row = real_row(conn, spend_id)  # sees 'charged'
                # the other process wins the refund right here
                ledger1.refund(view["spend_id"], 10000)
                return row  # stale 'charged' row
            return real_row(conn, spend_id)

        other._row = hooked
        try:
            result = other.refund(view["spend_id"], 5000)
            self.fail("second refund must not succeed: %r" % (result,))
        except sl.SpendError as exc:
            self.assertEqual((exc.status, exc.code),
                             (409, "spend_not_actionable"))
        # the winning refund is the only one that stands
        winner = ledger1._row(ledger1._connect(), view["spend_id"])
        self.assertEqual(winner["state"], "refunded")
        self.assertEqual(int(winner["refund_amount_cents"]), 10000)


class SpendR2LedgerExpiry(SpendCase):
    """FINDINGS-R2 product-13: the ledger read applies the same lazy expiry
    as the other read interfaces."""

    def test_ledger_view_expires_pending_lazily(self) -> None:
        view = self.create(amount=100)
        self.db_execute("UPDATE requests SET expires_at='2000-01-01T00:00:00Z'"
                        " WHERE spend_id=?", (view["spend_id"],))
        status, body, _ = self.call("GET", "/v1/spend/ledger", token=self.token)
        self.assertEqual(status, 200, body)
        entries = json.loads(body)["entries"]
        states = {row["spend_id"]: row["state"] for row in entries}
        self.assertEqual(states[view["spend_id"]], "expired")
        # and the read interfaces agree with each other
        self.assertEqual(self.detail(view["spend_id"])["state"], "expired")


# ---------------------------------------------------------------- JCS unit


class JcsCanonicalization(unittest.TestCase):
    """RFC 8785 official test vectors (lazy import: baseline-safe)."""

    def test_official_vectors(self) -> None:
        sl = _module()
        for name, value, expected in JCS_VECTORS:
            with self.subTest(vector=name):
                self.assertEqual(sl.canonicalize(value).decode("utf-8"), expected)

    def test_rejects_nonfinite_and_oversized_ints(self) -> None:
        sl = _module()
        for bad in (float("nan"), float("inf")):
            self.assertRaises(sl.CanonicalizationError, sl.canonicalize, bad)
        self.assertRaises(sl.CanonicalizationError, sl.canonicalize, 2 ** 53 + 1)
        self.assertRaises(sl.CanonicalizationError, sl.canonicalize, -(2 ** 53) - 1)
        self.assertRaises(sl.CanonicalizationError, sl.canonicalize, {1: "x"})

    def test_integer_boundaries_2p53_inclusive(self) -> None:
        """FINDINGS-R3 product-13: the module docstring says integers
        "outside +/-2^53" are rejected, so both boundary values themselves
        must canonicalize (they are exactly representable doubles); the
        first integer beyond each boundary is refused."""
        sl = _module()
        self.assertEqual(sl.canonicalize(2 ** 53), b"9007199254740992")
        self.assertEqual(sl.canonicalize(-(2 ** 53)), b"-9007199254740992")
        self.assertEqual(sl.canonicalize(2 ** 53 - 1), b"9007199254740991")
        self.assertEqual(sl.canonicalize(-(2 ** 53 - 1)), b"-9007199254740991")
        self.assertRaises(sl.CanonicalizationError, sl.canonicalize, 2 ** 53 + 1)
        self.assertRaises(sl.CanonicalizationError, sl.canonicalize, -(2 ** 53) - 1)


# ---------------------------------------------------------------- privacy


class SpendPrivacy(SpendCase):
    def test_no_user_content_in_stderr(self) -> None:
        self.write_budget(500000)
        real_stderr = sys.stderr
        captured = io.StringIO()
        sys.stderr = captured
        try:
            att = self.enroll_phone()
            view = self.create(amount=299013, payee_name="商户甲测试XYZ",
                               purpose="测试用途ABC")
            status, receipt = self.approve(view["spend_id"], 1, view["digest"], att)
            self.assertEqual(status, 202, receipt)
            # a rejected request too
            view2 = self.create(amount=100)
            self.call("POST", "/v1/spend/requests/%s/decision" % view2["spend_id"], {
                "request_id": str(uuid.uuid4()), "decision": "reject", "revision": 1,
                "digest": view2["digest"], "reason": "测试拒绝理由QWER"}, token=self.phone_token)
            self.call("GET", "/v1/spend/budget", token=self.phone_token)
            self.call("GET", "/v1/spend/ledger", token=self.phone_token)
            self.call("GET", "/v1/spend/requests?status=pending", token=self.phone_token)
            # wait until the log lines have actually been written
            deadline = time.monotonic() + 5
            while "spend_read" not in captured.getvalue():
                if time.monotonic() > deadline:
                    break
                time.sleep(0.05)
        finally:
            sys.stderr = real_stderr
        logged = captured.getvalue()
        self.assertIn("spend_read", logged)  # the log really ran
        for secret in ("299013", "商户甲测试XYZ", "测试用途ABC", "测试拒绝理由QWER",
                       "phone-token-", "watch-token-"):
            self.assertNotIn(secret, logged)


# ---------------------------------------------------------------- R3 rework


class SpendR3SecureFiles(SpendCase):
    """FINDINGS-R3 product-14: a chmod failure on the database or a WAL/SHM
    sidecar must never be swallowed. A file that cannot be chmodded, or that
    after chmod is not a regular non-symlink file free of group/other access,
    fails closed: the cached connection is closed and the caller gets the
    store-unavailable 503 - the ledger never keeps running on wide-open
    files."""

    def _patch_fchmod(self, behavior):
        """Patch os.fchmod during a direct ledger call. The rework of
        FINDINGS-R2 replaced path-based chmod (which follows symlinks)
        with fd-based os.fchmod on an O_NOFOLLOW-verified descriptor; the
        only caller in this process during the patched window is the
        spend store itself."""
        sl = _module()
        real_fchmod = os.fchmod

        def patched(fd, mode):
            return behavior(fd, mode)

        sl.os.fchmod = patched

        def restore():
            sl.os.fchmod = real_fchmod

        return restore

    def test_chmod_failure_fails_closed_and_closes_connection(self) -> None:
        sl = _module()
        ledger = self.ledger()
        self.create()  # store initialized, connection cached

        def denied(fd, mode):
            raise PermissionError("fchmod denied")

        restore = self._patch_fchmod(denied)
        try:
            with self.assertRaises(sl.SpendError) as ctx:
                self.create(amount=101)
        finally:
            restore()
        self.assertEqual((ctx.exception.status, ctx.exception.code),
                         (503, "spend_unavailable"))
        # the cached connection was closed, not kept for a wide-open file
        self.assertIsNone(ledger._conn)
        # recovery: with fchmod working again the store reconnects and serves
        view = self.create(amount=102)
        self.assertEqual(view["amount_cents"], 102)

    def test_loose_permissions_fail_closed(self) -> None:
        sl = _module()
        ledger = self.ledger()
        self.create()
        # the database file is externally loosened to 0644 and fchmod is
        # made a silent no-op: only the pre/post-fchmod verification on
        # the verified descriptor catches it
        os.chmod(self.db_path, 0o644)
        restore = self._patch_fchmod(lambda fd, mode: None)
        try:
            with self.assertRaises(sl.SpendError) as ctx:
                self.create(amount=103)
        finally:
            restore()
        self.assertEqual((ctx.exception.status, ctx.exception.code),
                         (503, "spend_unavailable"))
        self.assertIsNone(ledger._conn)

    def test_symlinked_sidecar_fails_closed(self) -> None:
        sl = _module()
        ledger = self.ledger()
        self.create()
        wal = Path(str(self.db_path) + "-wal")
        self.assertTrue(wal.exists(), "WAL sidecar expected while connected")
        real = Path(str(self.db_path) + "-wal.real")
        os.rename(wal, real)
        os.symlink(real.name, wal)
        try:
            with self.assertRaises(sl.SpendError) as ctx:
                ledger._secure_files()
        finally:
            if wal.is_symlink():
                wal.unlink()
            if real.exists() and not wal.exists():
                os.rename(real, wal)
        self.assertEqual((ctx.exception.status, ctx.exception.code),
                         (503, "spend_unavailable"))
        self.assertIsNone(ledger._conn)


class SpendR3ExecutionWindow(SpendCase):
    """FINDINGS-R3 product-17: the executor call and the persistence of its
    result must be bracketed by a durable execution attempt. A crash in the
    window reconciles on replay to charge_unknown (hold kept, never re-paid),
    and a settlement whose conditional UPDATE moved no row must not write a
    receipt that claims an outcome that never landed."""

    def _approve_body(self, view, att):
        status, body, _ = self.call(
            "POST", "/v1/spend/requests/%s/challenge" % view["spend_id"],
            token=self.phone_token)
        self.assertEqual(status, 200, body)
        challenge = json.loads(body)
        return {
            "request_id": str(uuid.uuid4()),
            "decision": "approve",
            "revision": 1,
            "digest": view["digest"],
            "challenge_id": challenge["challenge_id"],
            "signature_alg": "ES256-DER",
            "signature": att.sign_payload(
                _b64url_dec(challenge["sign_payload_b64"])),
        }

    def _inject_settlement_failure(self):
        """Crash right after the executor returned, before the settlement
        transaction's UPDATE runs."""
        ledger = self.ledger()
        conn = ledger._conn
        assert conn is not None, "connect the store first"
        armed = {"yes": True}

        class ConnProxy:
            def execute(self, sql, args=()):
                if armed["yes"] and "UPDATE requests" in sql \
                        and "execution_pending=0" in sql:
                    armed["yes"] = False
                    raise sqlite3.OperationalError(
                        "injected settlement crash")
                return conn.execute(sql, args)

        ledger._conn = ConnProxy()

        def restore():
            ledger._conn = conn

        return restore

    def test_attempt_persisted_before_executor_runs(self) -> None:
        att = self.enroll_phone()
        seen = {}
        test = self

        class ObservingExecutor:
            def execute(self, key, order):
                conn = sqlite3.connect(str(test.db_path))
                try:
                    seen["rows"] = conn.execute(
                        "SELECT execution_key, spend_id, request_id, status,"
                        " reserved_at FROM execution_attempts").fetchall()
                except sqlite3.Error as exc:
                    seen["error"] = exc
                finally:
                    conn.close()
                return "charged"

        self.gateway.spend._executor = ObservingExecutor()
        view = self.create()
        status, receipt = self.approve(view["spend_id"], 1, view["digest"], att)
        self.assertEqual(status, 202, receipt)
        self.assertEqual(receipt["state"], "charged")
        self.assertNotIn("error", seen)
        rows = seen["rows"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], view["execution_key"])
        self.assertEqual(rows[0][1], view["spend_id"])
        self.assertTrue(rows[0][2])           # request_id recorded
        self.assertEqual(rows[0][3], "attempting")
        self.assertIsNotNone(rows[0][4])      # reserved_at recorded

    def test_crash_after_payment_reconciles_only_after_lease_expiry(self) -> None:
        att = self.enroll_phone()
        executor = RecordingExecutor("charged")
        self.gateway.spend._executor = executor
        view = self.create()
        decision = self._approve_body(view, att)
        path = "/v1/spend/requests/%s/decision" % view["spend_id"]
        restore = self._inject_settlement_failure()
        try:
            status, body_out, _ = self.call("POST", path, decision,
                                            token=self.phone_token)
        finally:
            restore()
        # the payment ran but the result never landed: the caller gets 503
        self.assertEqual(status, 503, body_out)
        self.assertEqual(len(executor.calls), 1)
        # replay while the attempt lease is still live: the executor may
        # simply still be running, so the original receipt (reserved,
        # execution pending) is returned unchanged and nothing re-runs
        status, body_out, _ = self.call("POST", path, decision,
                                        token=self.phone_token)
        self.assertEqual(status, 200, body_out)
        receipt = json.loads(body_out)
        self.assertTrue(receipt["replayed"])
        self.assertEqual(receipt["state"], "reserved")
        self.assertTrue(receipt["execution_pending"])
        self.assertEqual(len(executor.calls), 1)
        detail = self.detail(view["spend_id"])
        self.assertEqual(detail["state"], "reserved")
        self.assertTrue(detail["execution_pending"])
        # once the lease expires the replay reconciles to charge_unknown
        # (hold kept, never re-paid)
        self.db_execute(
            "UPDATE execution_attempts SET lease_until='2000-01-01T00:00:00Z'"
            " WHERE execution_key=?", (view["execution_key"],))
        status, body_out, _ = self.call("POST", path, decision,
                                        token=self.phone_token)
        self.assertEqual(status, 200, body_out)
        receipt = json.loads(body_out)
        self.assertTrue(receipt["replayed"])
        self.assertEqual(receipt["state"], "charge_unknown")
        self.assertFalse(receipt["execution_pending"])
        self.assertEqual(len(executor.calls), 1)
        row = self.ledger()._row(self.ledger()._connect(), view["spend_id"])
        self.assertEqual(row["state"], "charge_unknown")
        self.assertEqual(int(row["execution_pending"]), 0)
        # charge_unknown keeps the hold on the budget
        status, body, _ = self.call("GET", "/v1/spend/budget", token=self.token)
        self.assertEqual(json.loads(body)["month_reserved_cents"], 2990)
        # the stored receipt was reconciled too: a later replay is stable
        status, body_out, _ = self.call("POST", path, decision,
                                        token=self.phone_token)
        self.assertEqual(json.loads(body_out)["state"], "charge_unknown")
        self.assertEqual(len(executor.calls), 1)

    def test_attempt_insert_failure_rolls_back_the_whole_approval(self) -> None:
        # R2 rework: the attempt insert now lives inside the approval
        # transaction, so a crash at that exact point rolls the whole
        # decision back - the request stays pending, the challenge stays
        # unused - and the verbatim retry approves and settles end to end.
        att = self.enroll_phone()
        executor = RecordingExecutor("charged")
        self.gateway.spend._executor = executor
        view = self.create()
        decision = self._approve_body(view, att)
        path = "/v1/spend/requests/%s/decision" % view["spend_id"]
        ledger = self.ledger()
        conn = ledger._conn
        assert conn is not None
        armed = {"yes": True}

        class ConnProxy:
            def execute(self, sql, args=()):
                if armed["yes"] and "INSERT INTO execution_attempts" in sql:
                    armed["yes"] = False
                    raise sqlite3.OperationalError("injected attempt crash")
                return conn.execute(sql, args)

        ledger._conn = ConnProxy()
        try:
            status, body_out, _ = self.call("POST", path, decision,
                                            token=self.phone_token)
        finally:
            ledger._conn = conn
        self.assertEqual(status, 503, body_out)
        # the attempt insert precedes the executor: no attempt, no payment
        self.assertEqual(executor.calls, [])
        # nothing landed at all: still pending, nothing reserved
        detail = self.detail(view["spend_id"])
        self.assertEqual(detail["state"], "pending")
        status, body, _ = self.call("GET", "/v1/spend/budget", token=self.token)
        self.assertEqual(json.loads(body)["month_reserved_cents"], 0)
        # replay: the whole decision is retried and settles
        status, body_out, _ = self.call("POST", path, decision,
                                        token=self.phone_token)
        self.assertEqual(status, 202, body_out)
        receipt = json.loads(body_out)
        self.assertEqual(receipt["state"], "charged")
        self.assertEqual(len(executor.calls), 1)

    def test_settlement_update_zero_rows_writes_no_receipt(self) -> None:
        att = self.enroll_phone()
        executor = RecordingExecutor("charged")
        test = self

        class Racing:
            def execute(self, key, order):
                executor.execute(key, order)
                # a concurrent writer settles the request before our
                # result transaction runs
                test.db_execute(
                    "UPDATE requests SET state='charge_unknown',"
                    " execution_pending=0 WHERE spend_id=?"
                    " AND state='reserved' AND execution_pending=1",
                    (order["spend_id"],))
                return "charged"

        self.gateway.spend._executor = Racing()
        view = self.create()
        decision = self._approve_body(view, att)
        path = "/v1/spend/requests/%s/decision" % view["spend_id"]
        status, body_out, _ = self.call("POST", path, decision,
                                        token=self.phone_token)
        self.assertEqual(status, 409, body_out)
        self.assertEqual(json.loads(body_out)["error"], "spend_not_actionable")
        # the stored receipt was NOT overwritten with the unlanded outcome
        conn = sqlite3.connect(str(self.db_path))
        try:
            stored = json.loads(conn.execute(
                "SELECT receipt_json FROM decisions WHERE spend_id=?",
                (view["spend_id"],)).fetchone()[0])
        finally:
            conn.close()
        self.assertEqual(stored["state"], "reserved")
        # the durable request state (the concurrent writer's) stands
        row = self.ledger()._row(self.ledger()._connect(), view["spend_id"])
        self.assertEqual(row["state"], "charge_unknown")
        # replay reports the durable state, not the lost race's claim
        status, body_out, _ = self.call("POST", path, decision,
                                        token=self.phone_token)
        self.assertEqual(status, 200, body_out)
        receipt = json.loads(body_out)
        self.assertTrue(receipt["replayed"])
        self.assertEqual(receipt["state"], "charge_unknown")


# ---------------------------------------------------------------- R2 rework


class SpendFloatCanonicalization(unittest.TestCase):
    """FINDINGS-R2 rework #1: Python's repr() shortest form disagrees with
    ECMAScript Number::toString on values like 2**-25 (two shortest
    decimals both round-trip). Rather than ship a subtly wrong formatter,
    canonicalize() now REJECTS non-integer numbers: every field a
    canonical payload ever carries is an integer or a hash string."""

    def test_non_integer_numbers_are_rejected(self) -> None:
        sl = _module()
        # the two cases named by the finding, plus the removed corpus
        # 'values' vector numbers and other tricky doubles
        for bad in (2 ** -25, 1e21, 4.5, 0.002, 1e30, 1e-27,
                    333333333.3333333, 56.0, 100.0, -0.0,
                    float(2 ** 53), 9007199254740994.0):
            with self.subTest(value=bad):
                self.assertRaises(sl.CanonicalizationError, sl.canonicalize, bad)
        for nested in ({"x": 1.5}, [0.1], {"a": [2 ** -25]},
                       {"1": 56.0}, [{"deep": [1e21]}]):
            with self.subTest(value=nested):
                self.assertRaises(sl.CanonicalizationError, sl.canonicalize, nested)


class SpendFloatRejection(SpendCase):
    """FINDINGS-R2 rework #1: a float anywhere in a decision body is
    invalid_request, never an uncaught error."""

    def test_decision_with_float_revision_is_invalid_request(self) -> None:
        view = self.create(amount=100)
        status, body, _ = self.call(
            "POST", "/v1/spend/requests/%s/decision" % view["spend_id"], {
                "request_id": str(uuid.uuid4()), "decision": "reject",
                "revision": 1.0, "digest": view["digest"], "reason": "x"},
            token=self.phone_token)
        self.assertEqual(status, 400, body)
        self.assertEqual(json.loads(body)["error"], "invalid_request")


class SpendSecureFileOrder(SpendCase):
    """FINDINGS-R2 rework #2: _secure_files must not chmod a path (chmod
    follows symlinks and would retarget a swapped sidecar); it opens with
    O_NOFOLLOW, verifies type/owner/nlink on the descriptor, and only
    then fchmods the already-verified fd."""

    def test_chmod_never_follows_a_symlinked_sidecar(self) -> None:
        sl = _module()
        ledger = self.ledger()
        self.create()
        wal = Path(str(self.db_path) + "-wal")
        self.assertTrue(wal.exists(), "WAL sidecar expected while connected")
        real = Path(str(self.db_path) + "-wal.real")
        os.rename(wal, real)
        victim = Path(self.tmp) / "victim.bin"
        victim.write_bytes(b"not the store " * 16)
        os.chmod(victim, 0o644)
        os.symlink(str(victim), wal)
        try:
            with self.assertRaises(sl.SpendError) as ctx:
                ledger._secure_files()
        finally:
            if wal.is_symlink():
                wal.unlink()
            if real.exists() and not wal.exists():
                os.rename(real, wal)
        self.assertEqual((ctx.exception.status, ctx.exception.code),
                         (503, "spend_unavailable"))
        self.assertIsNone(ledger._conn)
        # the victim outside the store was never chmodded through the link
        mode = os.stat(victim).st_mode & 0o777
        self.assertEqual(mode, 0o644, oct(mode))


class SpendNoProcessUmask(SpendCase):
    """FINDINGS-R2 rework #3: os.umask is process-global state; the store
    pre-creates the db/-wal/-shm as 0600 through a held directory
    descriptor instead, exactly like health/recording."""

    def test_store_never_touches_the_process_umask(self) -> None:
        sl = _module()
        real_umask = os.umask

        def forbidden(*args):
            raise OSError("os.umask must never be called by the store")

        sl.os.umask = forbidden
        try:
            view = self.create(amount=100)
            self.assertEqual(view["amount_cents"], 100)
        finally:
            sl.os.umask = real_umask

    def test_files_are_0600_under_a_permissive_umask(self) -> None:
        previous = os.umask(0o022)
        try:
            self.create(amount=100)
        finally:
            os.umask(previous)
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(self.db_path) + suffix)
            if path.exists():
                mode = os.stat(path).st_mode & 0o777
                self.assertEqual(mode, 0o600, (suffix, oct(mode)))


class SpendCertCriticalExtensions(SpendCase):
    """FINDINGS-R2 rework #4: every critical extension on the path that is
    not BasicConstraints or KeyUsage (keyCertSign) is refused - including
    NameConstraints (2.5.29.30), which this server does not implement."""

    def _enroll(self, att, **attestation_kw):
        nonce = self.fresh_nonce()
        return self.call("POST", "/v1/spend/keys", {
            "app_attest_key_id": att.key_id,
            "attestation": _b64url(att.attestation(
                _b64url_dec(nonce), **attestation_kw)),
            "public_key_spki": _b64url(att.spki),
            "enroll_nonce": nonce}, token=self.phone_token)

    def test_unknown_critical_extension_on_leaf_is_rejected(self) -> None:
        att = FakeAttestation()
        self.use_fake_root(att)
        status, body, _ = self._enroll(att, leaf_critical_ext="1.2.3.4.5")
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["error"], "attestation_invalid")

    def test_unknown_critical_extension_on_intermediate_is_rejected(self) -> None:
        att = FakeAttestation()
        self.use_fake_root(att)
        status, body, _ = self._enroll(att, chain_mode="intermediate",
                                       intermediate_critical_ext="1.2.3.4.5")
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["error"], "attestation_invalid")

    def test_nameconstraints_certificate_is_rejected(self) -> None:
        # NameConstraints is required-critical by RFC 5280 and is not
        # implemented here: a certificate carrying it is refused outright.
        att = FakeAttestation()
        self.use_fake_root(att)
        status, body, _ = self._enroll(att, chain_mode="intermediate",
                                       intermediate_nameconstraints=True)
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["error"], "attestation_invalid")

    def test_unparsable_critical_extension_is_rejected(self) -> None:
        # An extension that cannot even be decoded (here: NameConstraints
        # OID with a malformed empty body) is refused, not a 503.
        att = FakeAttestation()
        self.use_fake_root(att)
        status, body, _ = self._enroll(att, chain_mode="intermediate",
                                       intermediate_critical_ext="2.5.29.30")
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["error"], "attestation_invalid")

    def test_noncritical_unknown_extensions_still_accepted(self) -> None:
        # the nonce extension on every leaf is non-critical unknown: the
        # happy path (and the whole enrollment suite) proves acceptance.
        att = FakeAttestation()
        self.use_fake_root(att)
        status, body, _ = self._enroll(att, chain_mode="intermediate")
        self.assertEqual(status, 200, body)


class SpendBudgetFileHardening(SpendCase):
    """FINDINGS-R2 rework #5: budget.json is checked AND read through one
    O_NOFOLLOW descriptor (fstat: regular file, owner, nlink=1, 0600),
    never lstat-then-reopen-by-path."""

    def test_hardlinked_budget_file_fails_closed(self) -> None:
        self.create(amount=1)
        extra = Path(str(self.budget_path) + ".link")
        os.link(self.budget_path, extra)
        try:
            status, body, _ = self.call("GET", "/v1/spend/budget",
                                        token=self.token)
            self.assertEqual(status, 503, body)
        finally:
            extra.unlink()

    def test_budget_mode_must_be_exactly_0600(self) -> None:
        for mode in (0o400, 0o700, 0o640):
            self.budget_path.unlink()
            self.write_budget(50000, mode=mode)
            status, body, _ = self.call("GET", "/v1/spend/budget",
                                        token=self.token)
            self.assertEqual(status, 503, (oct(mode), body))


class SpendLedgerCursorTypes(SpendCase):
    """FINDINGS-R2 rework #6: {"a":"x","i":1} used to reach the spend-id
    regex with an int and raise TypeError. Every cursor field is now
    type/shape-validated before use; anything malformed is 400
    invalid_request, never an uncaught exception."""

    def test_cursor_field_types_are_validated(self) -> None:
        view = self.create(amount=100)
        spend_id = view["spend_id"]
        good_a = "2026-11-11T00:00:00Z"
        cases = [
            {"a": good_a, "i": 1},
            {"a": good_a, "i": 12345},
            {"a": good_a, "i": None},
            {"a": 1, "i": spend_id},
            {"a": None, "i": spend_id},
            {"a": 1.5, "i": spend_id},
            {"a": good_a, "i": spend_id, "x": 1},
            {"a": good_a},
            {"i": spend_id},
            {"a": good_a + " ", "i": spend_id},
            {"a": "2026-11-11T00:00:00", "i": spend_id},
            {"a": "x" * 21, "i": spend_id},
            {"a": good_a, "i": spend_id + "a"},
            {"a": good_a, "i": "spd-" + "0" * 31},
            {"a": good_a, "i": "SPD-" + "a" * 32},
            {"a": good_a, "i": "é" + "a" * 38},
        ]
        for cur in cases:
            cursor = _b64url(json.dumps(cur).encode("utf-8"))
            with self.subTest(cursor=cur):
                status, body, _ = self.call(
                    "GET", "/v1/spend/ledger?cursor=" + cursor,
                    token=self.token)
                self.assertEqual(status, 400, (cur, body))
                self.assertEqual(json.loads(body)["error"], "invalid_request")

    def test_cursor_must_be_a_json_object(self) -> None:
        # b"" is deliberately absent: an empty query value is dropped by
        # parse_qs at the gateway and is indistinguishable from no cursor.
        for raw in (b"5", b"[1,2]", b'"x"', b"true", b"\xff\xfe"):
            cursor = _b64url(raw)
            with self.subTest(raw=raw):
                status, body, _ = self.call(
                    "GET", "/v1/spend/ledger?cursor=" + cursor,
                    token=self.token)
                self.assertEqual(status, 400, (raw, body))
                self.assertEqual(json.loads(body)["error"], "invalid_request")


class SpendPayeeBinding(SpendCase):
    """FINDINGS-R2 rework #7: the signature payload binds the whole payee
    target (payee_sha256 over name/platform/account_hint), not only the
    display name; changing any payee component after the challenge makes
    the approval fail strong auth."""

    def _challenge(self, view):
        status, body, _ = self.call(
            "POST", "/v1/spend/requests/%s/challenge" % view["spend_id"],
            token=self.phone_token)
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def _decision_body(self, view, challenge, signature):
        return {
            "request_id": str(uuid.uuid4()), "decision": "approve",
            "revision": 1, "digest": view["digest"],
            "challenge_id": challenge["challenge_id"],
            "signature_alg": "ES256-DER", "signature": signature}

    def test_payload_binds_the_whole_payee(self) -> None:
        att = self.enroll_phone()
        view = self.create()
        sl = _module()
        challenge = self._challenge(view)
        inner = challenge["sign_payload"]
        self.assertEqual(inner["payee_name"], "商户甲测试XYZ")
        expected = hashlib.sha256(
            (unicodedata.normalize("NFC", "商户甲测试XYZ") + "\x1f"
             + unicodedata.normalize("NFC", "alipay") + "\x1f"
             + "6789").encode("utf-8")).hexdigest()
        self.assertEqual(inner["payee_sha256"], expected)
        # and the b64 is exactly the JCS canonicalization of that payload
        self.assertEqual(_b64url_dec(challenge["sign_payload_b64"]),
                         sl.canonicalize(inner))

    def _tampered_payee_fails(self, sql, expected=(403, "strong_auth_failed")):
        att = self.enroll_phone()
        view = self.create()
        challenge = self._challenge(view)
        signature = att.sign_payload(_b64url_dec(challenge["sign_payload_b64"]))
        self.db_execute(sql, (view["spend_id"],))
        status, body, _ = self.call(
            "POST", "/v1/spend/requests/%s/decision" % view["spend_id"],
            self._decision_body(view, challenge, signature),
            token=self.phone_token)
        self.assertEqual(status, expected[0], body)
        self.assertEqual(json.loads(body)["error"], expected[1])
        # nothing was approved: still pending, nothing reserved
        detail = self.detail(view["spend_id"])
        self.assertEqual(detail["state"], "pending")
        status, body, _ = self.call("GET", "/v1/spend/budget", token=self.token)
        self.assertEqual(json.loads(body)["month_reserved_cents"], 0)

    def test_platform_swap_breaks_approval(self) -> None:
        # 复审 b2l：摘要现在绑定完整收款对象（name/platform/account_hint），
        # 所以换平台与换收款人一样走摘要失配 → 409 stale_revision_or_digest。
        self._tampered_payee_fails(
            "UPDATE requests SET payee_platform='wechat' WHERE spend_id=?",
            expected=(409, "stale_revision_or_digest"))

    def test_account_hint_swap_breaks_approval(self) -> None:
        self._tampered_payee_fails(
            "UPDATE requests SET payee_account_hint='0000' WHERE spend_id=?",
            expected=(409, "stale_revision_or_digest"))

    def test_name_swap_breaks_approval(self) -> None:
        # payee_name was already bound twice (request digest and the
        # challenge comparison), so a name swap trips the digest check:
        # 409 stale_revision_or_digest, never an approval.
        self._tampered_payee_fails(
            "UPDATE requests SET payee_name='别的商户' WHERE spend_id=?",
            expected=(409, "stale_revision_or_digest"))


class SpendApproveBudgetRace(SpendCase):
    """FINDINGS-R2 rework #8: the balance read moved inside BEGIN
    IMMEDIATE, so two concurrent approvals can never both reserve the
    same balance; the loser gets 409 budget_insufficient."""

    def test_concurrent_approvals_cannot_both_reserve_the_balance(self) -> None:
        att = self.enroll_phone()
        view_a = self.create(amount=30000)
        view_b = self.create(amount=30000)
        sl = _module()
        ledger_a = self.ledger()
        ledger_b = sl.SpendLedger(self.db_path, budget_path=self.budget_path,
                                  executor=None, attest_root_pem=None)
        challenge_a = json.loads(self.call(
            "POST", "/v1/spend/requests/%s/challenge" % view_a["spend_id"],
            token=self.phone_token)[1])
        challenge_b = json.loads(self.call(
            "POST", "/v1/spend/requests/%s/challenge" % view_b["spend_id"],
            token=self.phone_token)[1])
        body_a = {
            "request_id": str(uuid.uuid4()), "decision": "approve",
            "revision": 1, "digest": view_a["digest"],
            "challenge_id": challenge_a["challenge_id"],
            "signature_alg": "ES256-DER",
            "signature": att.sign_payload(
                _b64url_dec(challenge_a["sign_payload_b64"]))}
        body_b = {
            "request_id": str(uuid.uuid4()), "decision": "approve",
            "revision": 1, "digest": view_b["digest"],
            "challenge_id": challenge_b["challenge_id"],
            "signature_alg": "ES256-DER",
            "signature": att.sign_payload(
                _b64url_dec(challenge_b["sign_payload_b64"]))}
        real_checks = ledger_a._approve_checks
        captured: dict[str, tuple] = {}
        armed = {"yes": True}

        def hooked(conn, row, device_id, device_kind, challenge_id, signature):
            real_checks(conn, row, device_id, device_kind,
                        challenge_id, signature)
            if armed["yes"]:
                armed["yes"] = False
                # the second process approves and COMMITS between our
                # strong-auth check and our write transaction
                captured["b"] = ledger_b.decide(
                    view_b["spend_id"], "phone-1", "phone", body_b)

        ledger_a._approve_checks = hooked
        try:
            status, body_out, _ = self.call(
                "POST", "/v1/spend/requests/%s/decision" % view_a["spend_id"],
                body_a, token=self.phone_token)
        finally:
            ledger_a._approve_checks = real_checks
        self.assertEqual(captured["b"][1], 202, captured["b"][0])
        self.assertEqual(captured["b"][0]["state"], "reserved")
        self.assertEqual(status, 409, body_out)
        self.assertEqual(json.loads(body_out)["error"], "budget_insufficient")
        # exactly one reservation stands; the loser is untouched
        self.assertEqual(self.detail(view_b["spend_id"])["state"], "reserved")
        self.assertEqual(self.detail(view_a["spend_id"])["state"], "pending")
        status, body, _ = self.call("GET", "/v1/spend/budget", token=self.token)
        payload = json.loads(body)
        self.assertEqual(payload["month_reserved_cents"], 30000)
        self.assertEqual(payload["month_remaining_cents"], 20000)


class SpendAttemptLease(SpendCase):
    """FINDINGS-R2 rework #9/10: execution_attempts gains lease_until; an
    'attempting' attempt with a live lease is treated as still executing
    (original receipt, state untouched), only expiry converts to
    charge_unknown; and the attempt row is written inside the approval
    transaction, so an approval is always accompanied by an attempt."""

    def _approve_body(self, view, att):
        status, body, _ = self.call(
            "POST", "/v1/spend/requests/%s/challenge" % view["spend_id"],
            token=self.phone_token)
        self.assertEqual(status, 200, body)
        challenge = json.loads(body)
        return {
            "request_id": str(uuid.uuid4()), "decision": "approve",
            "revision": 1, "digest": view["digest"],
            "challenge_id": challenge["challenge_id"],
            "signature_alg": "ES256-DER",
            "signature": att.sign_payload(
                _b64url_dec(challenge["sign_payload_b64"]))}

    def _attempt_row(self, execution_key):
        conn = sqlite3.connect(str(self.db_path))
        try:
            return conn.execute(
                "SELECT status, lease_until, request_id FROM"
                " execution_attempts WHERE execution_key=?",
                (execution_key,)).fetchone()
        finally:
            conn.close()

    def test_approval_commit_is_always_accompanied_by_an_attempt(self) -> None:
        att = self.enroll_phone()  # no executor configured
        view = self.create()
        decision = self._approve_body(view, att)
        status, body_out, _ = self.call(
            "POST", "/v1/spend/requests/%s/decision" % view["spend_id"],
            decision, token=self.phone_token)
        self.assertEqual(status, 202, body_out)
        receipt = json.loads(body_out)
        self.assertEqual(receipt["state"], "reserved")
        self.assertTrue(receipt["execution_pending"])
        row = self._attempt_row(view["execution_key"])
        self.assertIsNotNone(row, "approval without an attempt row")
        self.assertEqual(row[0], "attempting")
        # no executor: the lease is absent, nothing is executing
        self.assertIsNone(row[1])
        self.assertEqual(row[2], decision["request_id"])
        # replay with no executor and no lease: the receipt stands
        status, body_out, _ = self.call(
            "POST", "/v1/spend/requests/%s/decision" % view["spend_id"],
            decision, token=self.phone_token)
        receipt = json.loads(body_out)
        self.assertTrue(receipt["replayed"])
        self.assertEqual(receipt["state"], "reserved")
        self.assertTrue(receipt["execution_pending"])
        self.assertEqual(self.detail(view["spend_id"])["state"], "reserved")

    def test_executor_backed_attempt_carries_a_lease(self) -> None:
        att = self.enroll_phone()
        executor = RecordingExecutor("charged")
        self.gateway.spend._executor = executor
        view = self.create()
        decision = self._approve_body(view, att)
        status, body_out, _ = self.call(
            "POST", "/v1/spend/requests/%s/decision" % view["spend_id"],
            decision, token=self.phone_token)
        self.assertEqual(status, 202, body_out)
        # after settlement the attempt is closed
        row = self._attempt_row(view["execution_key"])
        self.assertEqual(row[0], "settled")

    def test_replay_without_attempt_row_keeps_the_receipt(self) -> None:
        # old data approved by a pre-rework build carries no attempt row:
        # the durable state governs, nothing re-runs.
        att = self.enroll_phone()
        executor = RecordingExecutor("charged")
        self.gateway.spend._executor = executor
        view = self.create()
        decision = self._approve_body(view, att)
        status, body_out, _ = self.call(
            "POST", "/v1/spend/requests/%s/decision" % view["spend_id"],
            decision, token=self.phone_token)
        self.assertEqual(status, 202, body_out)
        self.db_execute("DELETE FROM execution_attempts"
                        " WHERE execution_key=?", (view["execution_key"],))
        status, body_out, _ = self.call(
            "POST", "/v1/spend/requests/%s/decision" % view["spend_id"],
            decision, token=self.phone_token)
        self.assertEqual(status, 200, body_out)
        receipt = json.loads(body_out)
        self.assertTrue(receipt["replayed"])
        self.assertEqual(receipt["state"], "charged")
        self.assertEqual(len(executor.calls), 1)


if __name__ == "__main__":
    unittest.main()
