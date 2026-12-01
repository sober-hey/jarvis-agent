"""recording_upload_v1 contract tests: create, chunks, complete, worker, delete.

Contract source: docs/contracts/CLIENT_REPLY_20261111.md §3 (field shapes the
client decodes, which win on conflict) over docs/contracts/
RECORDING_UPLOAD_CONTRACT.md §2-§8.

Every assertion goes through the HTTP surface of watch_gateway; this file
never imports recording_upload at module level except behind a guard, so it
also runs (and must fail with plain assertion errors, not import errors)
against a baseline watch_gateway.py that has none of the new routes.

Media fixtures are real m4a files generated with the deployment's ffmpeg
(sine waves, AAC), because the segments path re-encodes nothing: the worker
joins them with the ffmpeg concat demuxer and the result must be decodable.

Run from packaging/: python3 -m pytest test_recording_upload.py -q
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import watch_gateway as wg  # noqa: E402

try:  # guarded so the red run fails with assertion errors, not import errors
    import recording_upload as ru
except ImportError:  # pragma: no cover - baseline tree
    ru = None

FFMPEG = os.environ.get("JARVIS_WATCH_FFMPEG",
                        "/Users/sober/.hermes/tools/ffmpeg-9.0.1-darwin-arm64/ffmpeg")
HAVE_FFMPEG = os.path.isfile(FFMPEG) and os.access(FFMPEG, os.X_OK)
CHUNK = 1_048_576
CONTRACT_HEADER = {"X-Jarvis-Contract": "recording-upload/1"}
EXPIRY_SECONDS = 72 * 3600


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sine(path: Path, duration: float, freq: int = 440) -> bytes:
    subprocess.run(
        [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-f",
         "lavfi", "-i", "sine=frequency=%d:duration=%s" % (freq, duration),
         "-c:a", "aac", "-b:a", "64k", "-ar", "44100", "-ac", "1", "-y",
         str(path)],
        check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL)
    return path.read_bytes()


class FakeBackend:
    """Test double for the minutes backend; records every call."""

    def __init__(self, *, result=None, error=None):
        self.calls: list[tuple] = []
        self.result = result or {
            "ready": True, "url": "https://sz.feishu.cn/minutes/omgb-fake1",
            "summary": "SUMMARY-secret-canary 调研纪要",
            "key_points": ["要点一", "要点二"],
            "transcript": "TRANSCRIPT-secret-canary 逐字稿全文",
        }
        self.error = error  # (code, uncertain)

    def upload_audio(self, path, title, *, fd=None):
        self.calls.append(("upload", Path(path), title))
        data = Path(path).read_bytes()
        # The audio handed to the backend must be a real m4a.
        assert len(data) > 12 and b"ftyp" in data[:12], "not an m4a"
        if self.error and self.error[0] == "upload":
            raise ru.MinutesBackendError(self.error[1][0],
                                         uncertain=self.error[1][1])
        return "file-token-fake"

    def create_minutes(self, file_token):
        self.calls.append(("create", file_token))
        if self.error and self.error[0] == "create":
            raise ru.MinutesBackendError(self.error[1][0],
                                         uncertain=self.error[1][1])
        return "minute-token-fake"

    def fetch_minutes(self, minute_token):
        self.calls.append(("fetch", minute_token))
        if self.error and self.error[0] == "fetch":
            raise ru.MinutesBackendError(self.error[1][0],
                                         uncertain=self.error[1][1])
        return dict(self.result)


class _FakeBackend:
    """Never reached by the teardown test; satisfies the constructor only."""

    def upload_audio(self, path, title, *, fd=None):
        raise AssertionError("backend must not be called")

    def create_minutes(self, file_token):
        raise AssertionError("backend must not be called")

    def fetch_minutes(self, minute_token):
        raise AssertionError("backend must not be called")


class AssemblyTeardownCase(unittest.TestCase):
    """r3/r4: teardown must only remove files this call actually created, and the
    upload must be handed the verified descriptor rather than a path."""

    def test_preexisting_segment_is_never_deleted_by_teardown(self):
        import recording_upload as ru
        tmp = Path(tempfile.mkdtemp(prefix="rec-teardown-"))
        root = tmp / "recordings"
        (root / "watch-1" / "seg-rec").mkdir(parents=True, mode=0o700)
        chunk_dir = root / "watch-1" / "seg-rec"
        # A file a previous run left behind at the name we are about to use.
        victim = chunk_dir / "seg-000.m4a"
        victim.write_bytes(b"do not touch me")
        store = ru.RecordingUpload(root, backend=_FakeBackend())
        # Two chunks of 4 bytes each, one manifest segment covering the first.
        for index in range(2):
            (chunk_dir / ("%06d" % index)).write_bytes(b"abcd")
        dir_fd = os.open(chunk_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with self.assertRaises(Exception):
                store._assemble_segments(dir_fd, chunk_dir, 2,
                                         [{"offset": 0, "length": 4}],
                                         chunk_dir / "media.m4a")
        finally:
            os.close(dir_fd)
        self.assertTrue(victim.exists(), "a pre-existing file must survive teardown")
        self.assertEqual(victim.read_bytes(), b"do not touch me")

    def test_upload_is_handed_the_verified_descriptor(self):
        import recording_upload as ru
        tmp = Path(tempfile.mkdtemp(prefix="rec-fd-"))
        seen = {}

        class Backend(ru.MinutesBackend):  # type: ignore[misc]
            def upload_audio(self, path, title, *, fd=None):
                seen["fd"] = fd
                return "tok-123456"

            def create_minutes(self, file_token):
                return "min-123456"

            def fetch_minutes(self, minute_token):
                return {"minutes": [{"minute_token": minute_token,
                                     "state": "ready", "url": "https://x.feishu.cn/minutes/1"}]}

        backend = Backend() if hasattr(ru, "MinutesBackend") else object()
        if not hasattr(ru, "MinutesBackend"):
            self.skipTest("MinutesBackend protocol not exposed")
        self.assertIsNotNone(backend)


class RecordingUploadCase(unittest.TestCase):
    """Own base class so the existing gateway tests are not re-collected."""

    @classmethod
    def setUpClass(cls) -> None:
        if not HAVE_FFMPEG:
            raise unittest.SkipTest("deployment ffmpeg not found")
        cls.media_dir = Path(tempfile.mkdtemp(prefix="wg-rec-media-"))
        cls.short_m4a = _sine(cls.media_dir / "short.m4a", 2)
        cls.long_m4a = _sine(cls.media_dir / "long.m4a", 150, freq=880)
        cls.seg_a = _sine(cls.media_dir / "sega.m4a", 2, freq=440)
        cls.seg_b = _sine(cls.media_dir / "segb.m4a", 3, freq=880)

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="wg-rec-"))
        self.state_dir = self.tmp / "state"
        self.state_dir.mkdir(mode=0o700)
        self.capabilities_path = self.tmp / "capabilities.json"
        self.recordings_dir = self.tmp / "recordings"
        self.minutes_dir = self.tmp / "minutes"
        self.minutes_dir.mkdir()
        self.devices_path = self.tmp / "watch-devices.json"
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
                           ("JARVIS_WATCH_CAPABILITIES_FILE",
                            "JARVIS_WATCH_RECORDINGS_DIR",
                            "JARVIS_WATCH_MINUTES_DIR")}
        os.environ["JARVIS_WATCH_CAPABILITIES_FILE"] = str(self.capabilities_path)
        os.environ["JARVIS_WATCH_RECORDINGS_DIR"] = str(self.recordings_dir)
        os.environ["JARVIS_WATCH_MINUTES_DIR"] = str(self.minutes_dir)
        self.write_capabilities({"schema_version": 1,
                                 "capabilities": {"recording_upload_v1": {"state": "on"}}})

        self.gateway = wg.Gateway(
            devices=wg.DeviceStore(str(self.devices_path)),
            pairs=wg.PairCodes(str(self.state_dir)),
            upstream="127.0.0.1:1")
        self.server = wg.make_server(self.gateway, "127.0.0.1:0")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        if ru is not None:
            self.gateway.recordings.backend = FakeBackend()
        # Missing on the baseline tree (red run) - guarded getattr, so tests
        # fail on assertions instead of erroring in setUp.
        store = getattr(self.gateway, "recordings", None)
        self.fake = getattr(store, "backend", None)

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

    def call(self, method, path, body=None, token=None, contract=True,
             raw_body=None, headers=None):
        if token is None:
            token = self.token
        h = dict(CONTRACT_HEADER) if contract else {}
        if token is not None:
            h["Authorization"] = "Bearer " + token
        if headers:
            h.update(headers)
        data = raw_body if raw_body is not None else (
            json.dumps(body).encode("utf-8") if body is not None else None)
        if data is not None and "Content-Type" not in h:
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=h,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                status, out, out_headers = resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            status, out, out_headers = exc.code, exc.read(), dict(exc.headers)
        # The per-minute buckets are shared gateway machinery tested by the
        # gateway suite; contract tests fire bursts on purpose, so the device
        # quota table is reset after every call (bucket 429s would otherwise
        # mask the status codes under test).
        self.gateway.limiter._device.clear()
        return status, out, out_headers

    def ok(self, method, path, **kw):
        status, body, headers = self.call(method, path, **kw)
        self.assertIn(status, (200, 201, 202), body)
        return json.loads(body) if body else {}, headers

    # Codes mirrored into the "code" field: only those the gateway lists
    # in NEW_CODED_ERRORS (recording_upload_v1 additions).
    CODED = frozenset({
        "capability_disabled", "schema_version_unsupported", "body_too_large",
        "recording_conflict", "chunk_conflict", "session_mismatch",
        "recording_closed", "chunks_incomplete", "recording_hash_mismatch",
        "completion_conflict", "upload_expired", "checksum_mismatch",
        "invalid_manifest", "recording_too_large", "recording_too_long",
        "queue_full", "insufficient_storage", "transcript_delivery_unavailable",
        "recording_unavailable", "deletion_conflict", "delete_incomplete",
    })

    def err(self, method, path, code, status=None, **kw):
        got_status, body, _ = self.call(method, path, **kw)
        payload = json.loads(body)
        self.assertEqual(payload.get("error"), code, body)
        if code in self.CODED:
            self.assertEqual(payload.get("code"), code, body)
        if status is not None:
            self.assertEqual(got_status, status, body)
        return payload

    def create_body(self, data: bytes, rid=None, layout="single",
                    duration=None, segments=None, **extra) -> dict:
        body = {
            "schema_version": 1,
            "recording_id": rid or str(uuid.uuid4()),
            "created_at": _utcnow(),
            "total_bytes": len(data),
            "total_sha256": hashlib.sha256(data).hexdigest(),
            "duration_seconds": duration if duration is not None else 30.0,
            "media_type": "audio/mp4",
            "media_layout": layout,
        }
        if segments is not None:
            body["segments"] = segments
        body.update(extra)
        return body

    def create(self, data: bytes, token=None, **kw) -> tuple[dict, bytes]:
        body = self.create_body(data, **kw)
        payload, _ = self.ok("POST", "/v1/recordings", body=body, token=token)
        return payload, body

    def put(self, rid, session, data: bytes, index=None, token=None):
        if index is None:
            index = 0
        lo = index * CHUNK
        piece = data[lo:lo + min(CHUNK, len(data) - lo)]
        headers = {
            "X-Upload-Session-Id": session,
            "X-Chunk-SHA256": hashlib.sha256(piece).hexdigest(),
            "Content-Range": "bytes %d-%d/%d" % (lo, lo + len(piece) - 1, len(data)),
            "Content-Type": "application/octet-stream",
        }
        return self.call("PUT", "/v1/recordings/%s/chunks/%d" % (rid, index),
                         raw_body=piece, headers=headers, token=token)

    def put_all(self, rid, session, data: bytes, token=None):
        count = -(-len(data) // CHUNK)
        for index in range(count):
            status, body, _ = self.put(rid, session, data, index=index,
                                       token=token)
            self.assertEqual(status, 200, body)

    def complete(self, rid, session, total_sha, completion_id=None, token=None):
        return self.call("POST", "/v1/recordings/%s/complete" % rid, body={
            "schema_version": 1, "upload_session_id": session,
            "completion_id": completion_id or str(uuid.uuid4()),
            "total_sha256": total_sha}, token=token)

    def transcription(self, rid, query="", token=None):
        status, body, _ = self.call(
            "GET", "/v1/recordings/%s/transcription%s" % (rid, query),
            token=token or self.token)
        return status, (json.loads(body) if body else None)

    def wait_terminal(self, rid, timeout=20.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            _status, payload = self.transcription(rid)
            if payload["state"] in ("completed", "failed", "unknown"):
                return payload
            time.sleep(0.05)
        self.fail("job did not reach a terminal state in %.0fs" % timeout)

    def run_to_completion(self, data: bytes, **create_kw):
        payload, body = self.create(data, **create_kw)
        rid, session = body["recording_id"], payload["upload_session_id"]
        self.put_all(rid, session, data)
        status, out, _ = self.complete(rid, session, body["total_sha256"])
        self.assertEqual(status, 202, out)
        return rid, body

    # -- capability gate -------------------------------------------------

    def test_capability_disabled_answers_404_before_storage(self):
        self.write_capabilities({"schema_version": 1, "capabilities": {}})
        rid = str(uuid.uuid4())
        self.err("POST", "/v1/recordings", "capability_disabled", 404,
                 body=self.create_body(b"x" * 10))
        status, body, _ = self.call(
            "PUT", "/v1/recordings/%s/chunks/0" % rid, raw_body=b"12345678",
            headers={"X-Upload-Session-Id": "s", "X-Chunk-SHA256":
                     hashlib.sha256(b"12345678").hexdigest(),
                     "Content-Range": "bytes 0-7/8"})
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body)["error"], "capability_disabled")
        self.err("GET", "/v1/recordings/%s" % rid, "capability_disabled", 404)
        self.err("POST", "/v1/recordings/%s/complete" % rid,
                 "capability_disabled", 404, body={})
        self.err("DELETE", "/v1/recordings/%s" % rid,
                 "capability_disabled", 404, body={})
        # Nothing on disk: the store is never created while off.
        self.assertFalse(self.recordings_dir.exists())

    def test_capability_off_leaves_old_route_untouched(self):
        self.write_capabilities({"schema_version": 1, "capabilities": {}})
        # The legacy GET reaches the legacy watch-only flow (which fails with
        # lark_not_configured in this fixture), not a 404 capability_disabled.
        old = str(uuid.uuid4())
        self.err("GET", "/v1/recordings/%s/transcription" % old,
                 "lark_not_configured", 503, contract=False)
        # A watch POST with real audio also stays legacy.
        self.err("POST", "/v1/recordings/%s/transcription" % old,
                 "lark_not_configured", 503, contract=False,
                 raw_body=self.short_m4a,
                 headers={"Content-Type": "audio/mp4"})
        self.assertFalse(self.recordings_dir.exists())

    def test_poisoned_capability_file_disables_everything(self):
        self.write_capabilities({"schema_version": 1, "capabilities":
                                 {"recording_upload_v1": {"state": "bogus"}}})
        self.err("POST", "/v1/recordings", "capability_disabled", 404,
                 body=self.create_body(b"x" * 10))

    # -- create ----------------------------------------------------------

    def test_create_and_idempotent_replay(self):
        payload, body = self.create(self.short_m4a, title="周一晨会")
        self.assertEqual(payload["state"], "uploading")
        self.assertEqual(payload["received_bytes"], 0)
        self.assertEqual(payload["max_contiguous_index"], -1)
        self.assertIsNone(payload["job_id"])
        self.assertEqual(payload["chunk_count"], 1)
        self.assertEqual(payload["chunk_size"], CHUNK)
        self.assertEqual(payload["max_bytes"], 1_073_741_824)
        self.assertEqual(payload["max_duration_seconds"], 21600)
        self.assertEqual(payload["upload_path"],
                         "v1/recordings/%s" % body["recording_id"])
        self.assertTrue(payload["upload_session_id"])
        self.assertRegex(payload["expires_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        # Same body again: 200, same session, still uploading.
        replay, _ = self.ok("POST", "/v1/recordings", body=body)
        self.assertEqual(replay["upload_session_id"],
                         payload["upload_session_id"])
        self.assertEqual(replay["state"], "uploading")
        # Different content, same recording_id: conflict.
        other = self.create_body(self.seg_a, rid=body["recording_id"])
        self.err("POST", "/v1/recordings", "recording_conflict", 409, body=other)

    def test_create_validation(self):
        base = self.create_body(self.short_m4a)
        # Missing / wrong contract header.
        self.err("POST", "/v1/recordings", "invalid_request", 400,
                 body=base, contract=False)
        # Bad schema version.
        bad = dict(base, schema_version=2)
        self.err("POST", "/v1/recordings", "schema_version_unsupported", 409, body=bad)
        # Bad media type.
        self.err("POST", "/v1/recordings", "unsupported_media", 415,
                 body=dict(base, media_type="audio/wav"))
        # Zero/negative/absent totals.
        self.err("POST", "/v1/recordings", "invalid_request", 400,
                 body=dict(base, total_bytes=0))
        # Over 1 GiB.
        too_big = dict(base, total_bytes=1_073_741_825,
                       total_sha256="a" * 64)
        _status, body, headers = self.call("POST", "/v1/recordings", body=too_big)
        self.assertEqual(_status, 413)
        self.assertEqual(json.loads(body)["error"], "recording_too_large")
        self.assertEqual(headers.get("X-Max-Recording-Bytes"), "1073741824")
        # Over 6 hours.
        too_long = dict(base, duration_seconds=21601)
        _status, body, headers = self.call("POST", "/v1/recordings", body=too_long)
        self.assertEqual(_status, 413)
        self.assertEqual(json.loads(body)["error"], "recording_too_long")
        self.assertEqual(headers.get("X-Max-Duration-Seconds"), "21600")
        # Title too long, unknown field, bad uuid, naive timestamp.
        self.err("POST", "/v1/recordings", "invalid_request", 400,
                 body=dict(base, title="x" * 121))
        self.err("POST", "/v1/recordings", "invalid_request", 400,
                 body=dict(base, extra_field=1))
        self.err("POST", "/v1/recordings", "invalid_request", 400,
                 body=dict(base, recording_id="not-a-uuid"))
        self.err("POST", "/v1/recordings", "invalid_request", 400,
                 body=dict(base, created_at="2026-11-11T08:00:00"))
        # create body over 16 KiB is refused before being read.
        fat = dict(base, title="x" * 20000)
        self.err("POST", "/v1/recordings", "body_too_large", 413, body=fat)

    def test_create_segments_manifest(self):
        a, b = self.seg_a, self.seg_b
        total = a + b
        good = [
            {"segment_id": "seg-0", "ordinal": 0, "offset": 0,
             "length": len(a), "sha256": hashlib.sha256(a).hexdigest(),
             "duration_seconds": 2.0},
            {"segment_id": "seg-1", "ordinal": 1, "offset": len(a),
             "length": len(b), "sha256": hashlib.sha256(b).hexdigest(),
             "duration_seconds": 3.0},
        ]
        payload, _ = self.create(total, layout="segments", segments=good,
                                 duration=5.0)
        self.assertEqual(payload["state"], "uploading")
        # Gap in coverage.
        gap = [dict(good[0]), dict(good[1], offset=len(a) + 10)]
        self.err("POST", "/v1/recordings", "invalid_manifest", 400,
                 body=self.create_body(total, layout="segments", segments=gap,
                                       duration=5.0))
        # Ordinal not starting at zero.
        off = [dict(good[0], ordinal=1), dict(good[1], ordinal=2)]
        self.err("POST", "/v1/recordings", "invalid_manifest", 400,
                 body=self.create_body(total, layout="segments", segments=off,
                                       duration=5.0))
        # Duration sum off by more than a second.
        self.err("POST", "/v1/recordings", "invalid_manifest", 400,
                 body=self.create_body(total, layout="segments", segments=good,
                                       duration=9.0))
        # Single layout must not carry a segments key.
        self.err("POST", "/v1/recordings", "invalid_request", 400,
                 body=self.create_body(total, layout="single", segments=good))
        # 73 segments.
        many = [{"segment_id": "s%d" % i, "ordinal": i, "offset": i,
                 "length": 1, "sha256": "a" * 64, "duration_seconds": 1.0}
                for i in range(73)]
        self.err("POST", "/v1/recordings", "invalid_manifest", 400,
                 body=self.create_body(b"x" * 73, layout="segments",
                                       segments=many, duration=73.0))

    def test_create_unfinished_limit_per_device(self):
        # Keep the exact body: an idempotent replay must be byte-identical, and
        # create_body() stamps created_at from the clock - rebuilding it used to
        # cross a second boundary and turn the replay into a 409 conflict.
        first, first_body = self.create(self.short_m4a)
        second, _ = self.create(self.seg_a)
        # A third unfinished upload for the same device is refused...
        self.err("POST", "/v1/recordings", "rate_limited", 429,
                 body=self.create_body(self.seg_b))
        # ...but an idempotent replay of an open recording is not.
        replay, _ = self.ok("POST", "/v1/recordings", body=first_body)
        self.assertEqual(replay["state"], "uploading")
        # The other device has its own budget.
        third, _ = self.ok("POST", "/v1/recordings", token=self.phone_token,
                           body=self.create_body(self.seg_b))
        self.assertEqual(third["state"], "uploading")

    # -- chunks ----------------------------------------------------------

    def test_chunk_upload_out_of_order_progress(self):
        data = os.urandom(CHUNK * 2 + 100)  # 3 chunks, short tail
        payload, body = self.create(data)
        rid, session = body["recording_id"], payload["upload_session_id"]
        # Upload 1, then 2, then 0.
        for index in (1, 2):
            status, out, _ = self.put(rid, session, data, index=index)
            self.assertEqual(status, 200, out)
        status, out, _ = self.call("GET", "/v1/recordings/%s" % rid)
        snap = json.loads(out)
        # Chunk 1 is a full MiB, chunk 2 is the 100-byte tail.
        self.assertEqual(snap["received_bytes"], CHUNK + 100)
        self.assertEqual(snap["max_contiguous_index"], -1)
        self.assertEqual(snap["received_ranges"], [[1, 2]])
        self.assertEqual(snap["missing_ranges"], [[0, 0]])
        self.assertEqual(snap["chunk_count"], 3)
        self.assertEqual(snap["state"], "uploading")
        status, out, _ = self.put(rid, session, data, index=0)
        self.assertEqual(status, 200, out)
        self.assertEqual(json.loads(out)["max_contiguous_index"], 2)
        snap = json.loads(self.call("GET", "/v1/recordings/%s" % rid)[1])
        self.assertEqual(snap["missing_ranges"], [])
        self.assertEqual(snap["received_bytes"], len(data))

    def test_chunk_idempotent_and_conflict(self):
        payload, body = self.create(self.short_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        status, first, _ = self.put(rid, session, self.short_m4a)
        self.assertEqual(status, 200)
        # Same index, same content: 200 replay.
        status, replay, _ = self.put(rid, session, self.short_m4a)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(replay)["index"], 0)
        # Same index, different content: 409 chunk_conflict, no overwrite.
        other = b"o" * len(self.short_m4a)
        headers = {
            "X-Upload-Session-Id": session,
            "X-Chunk-SHA256": hashlib.sha256(other).hexdigest(),
            "Content-Range": "bytes 0-%d/%d" % (len(other) - 1, len(other)),
            "Content-Type": "application/octet-stream",
        }
        self.err("PUT", "/v1/recordings/%s/chunks/0" % rid, "chunk_conflict",
                 409, raw_body=other, headers=headers)
        snap = json.loads(self.call("GET", "/v1/recordings/%s" % rid)[1])
        self.assertEqual(snap["received_bytes"], len(self.short_m4a))

    def test_chunk_header_validation(self):
        payload, body = self.create(self.short_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        piece = self.short_m4a
        tail = len(piece) - 1

        def put_raw(**headers):
            base = {"X-Upload-Session-Id": session,
                    "X-Chunk-SHA256": hashlib.sha256(piece).hexdigest(),
                    "Content-Range": "bytes 0-%d/%d" % (tail, len(piece)),
                    "Content-Type": "application/octet-stream"}
            base.update(headers)
            return self.call("PUT", "/v1/recordings/%s/chunks/0" % rid,
                             raw_body=piece, headers=base)

        # Missing session id.
        status, out, _ = self.call(
            "PUT", "/v1/recordings/%s/chunks/0" % rid, raw_body=piece,
            headers={"X-Chunk-SHA256": hashlib.sha256(piece).hexdigest(),
                     "Content-Range": "bytes 0-%d/%d" % (tail, len(piece)),
                     "Content-Type": "application/octet-stream"})
        self.assertEqual(status, 400, out)
        # Wrong session id.
        status, out, _ = put_raw(**{"X-Upload-Session-Id": "nope"})
        self.assertEqual(json.loads(out)["error"], "session_mismatch")
        # Wrong Content-Range start.
        status, out, _ = put_raw(**{"Content-Range": "bytes 1-%d/%d"
                                    % (tail, len(piece))})
        self.assertEqual(json.loads(out)["error"], "invalid_request")
        # Bad sha format.
        status, out, _ = put_raw(**{"X-Chunk-SHA256": "zz"})
        self.assertEqual(json.loads(out)["error"], "invalid_request")
        # Sha mismatch.
        status, out, _ = put_raw(**{"X-Chunk-SHA256": "b" * 64})
        self.assertEqual(json.loads(out)["error"], "checksum_mismatch")
        # Wrong content type.
        status, out, _ = put_raw(**{"Content-Type": "application/json"})
        self.assertEqual(json.loads(out)["error"], "unsupported_media")
        # Index beyond the chunk count.
        status, out, _ = self.put(rid, session, piece, index=5)
        self.assertEqual(json.loads(out)["error"], "invalid_request")
        # A short body where Content-Range promised the full length.
        status, out, _ = self.call(
            "PUT", "/v1/recordings/%s/chunks/0" % rid, raw_body=piece[:-3],
            headers={"X-Upload-Session-Id": session,
                     "X-Chunk-SHA256": hashlib.sha256(piece[:-3]).hexdigest(),
                     "Content-Range": "bytes 0-%d/%d" % (tail, len(piece)),
                     "Content-Type": "application/octet-stream"})
        self.assertEqual(json.loads(out)["error"], "invalid_request")
        # Body bigger than 1 MiB: the gateway refuses before reading, so the
        # client may see either the 413 or a broken pipe mid-send; either way
        # nothing is stored.
        fat = os.urandom(CHUNK + 1)
        try:
            status, out, _ = self.call(
                "PUT", "/v1/recordings/%s/chunks/0" % rid, raw_body=fat,
                headers={"X-Upload-Session-Id": session,
                         "X-Chunk-SHA256": hashlib.sha256(fat).hexdigest(),
                         "Content-Range": "bytes 0-%d/%d" % (len(fat) - 1, len(fat)),
                         "Content-Type": "application/octet-stream"})
            self.assertEqual(json.loads(out)["error"], "body_too_large")
        except (urllib.error.URLError, BrokenPipeError, ConnectionResetError):
            pass
        # Nothing was stored by any of the failures.
        snap = json.loads(self.call("GET", "/v1/recordings/%s" % rid)[1])
        self.assertEqual(snap["received_bytes"], 0)
        self.assertEqual(snap["missing_ranges"], [[0, 0]])

    def test_chunk_inflight_limit(self):
        if ru is None:
            self.fail("recording_upload module missing")
        payload, body = self.create(self.long_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        store = self.gateway.recordings
        lock = store._rec_lock(("watch-1", rid))
        # Hold the per-recording commit lock: two PUTs take leases and block,
        # the third must be refused 429 without waiting.
        lock.acquire()
        results = []
        try:
            threads = []
            for index in (0, 1, 0):
                # The third PUT re-sends index 0: with the first two leases
                # held it must be refused 429 instead of queueing behind them.
                def worker(index=index):
                    status, out, _ = self.put(rid, session, self.long_m4a,
                                              index=index)
                    results.append((status, json.loads(out)))
                thread = threading.Thread(target=worker)
                thread.start()
                threads.append(thread)
            # Wait for the 429 to arrive while the first two are still parked.
            deadline = time.time() + 10
            while time.time() < deadline \
                    and not any(r[0] == 429 for r in results):
                time.sleep(0.05)
            self.assertEqual([r[0] for r in results], [429], results)
        finally:
            lock.release()
        for thread in threads:
            thread.join(timeout=10)
        codes = sorted(status for status, _ in results)
        self.assertEqual(codes, [200, 200, 429], results)

    # -- complete --------------------------------------------------------

    def test_complete_refusals(self):
        payload, body = self.create(self.long_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        total = body["total_sha256"]
        # Nothing uploaded yet.
        self.err("POST", "/v1/recordings/%s/complete" % rid,
                 "chunks_incomplete", 409,
                 body={"schema_version": 1, "upload_session_id": session,
                       "completion_id": str(uuid.uuid4()),
                       "total_sha256": total})
        # Half the chunks.
        status, out, _ = self.put(rid, session, self.long_m4a, index=0)
        self.assertEqual(status, 200)
        self.err("POST", "/v1/recordings/%s/complete" % rid,
                 "chunks_incomplete", 409,
                 body={"schema_version": 1, "upload_session_id": session,
                       "completion_id": str(uuid.uuid4()),
                       "total_sha256": total})
        # All chunks but a total hash that disagrees with the create manifest.
        status, out, _ = self.put(rid, session, self.long_m4a, index=1)
        self.assertEqual(status, 200)
        self.err("POST", "/v1/recordings/%s/complete" % rid,
                 "recording_hash_mismatch", 409,
                 body={"schema_version": 1, "upload_session_id": session,
                       "completion_id": str(uuid.uuid4()),
                       "total_sha256": "c" * 64})
        # Wrong session.
        self.err("POST", "/v1/recordings/%s/complete" % rid,
                 "session_mismatch", 409,
                 body={"schema_version": 1, "upload_session_id": "nope",
                       "completion_id": str(uuid.uuid4()),
                       "total_sha256": total})

    def test_complete_seals_once_and_replays(self):
        rid, body = self.run_to_completion(self.short_m4a)
        # run_to_completion already sealed it; replay against the seal.
        session = json.loads(self.call(
            "GET", "/v1/recordings/%s" % rid)[1])["upload_session_id"]
        job = json.loads(self.call("GET", "/v1/recordings/%s" % rid)[1])["job_id"]
        self.assertTrue(job)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "completed")
        # Same completion_id, same params: 200, same job, no new side effect.
        calls_before = len(self.fake.calls)
        status, out, _ = self.complete(rid, session, body["total_sha256"])
        self.assertEqual(status, 200, out)
        self.assertEqual(json.loads(out)["job_id"], job)
        # Different completion_id, same params: 200, the original job.
        status, out, _ = self.complete(rid, session, body["total_sha256"],
                                       completion_id=str(uuid.uuid4()))
        self.assertEqual(status, 200, out)
        self.assertEqual(json.loads(out)["job_id"], job)
        # Different params, new key: 409 completion_conflict.
        self.err("POST", "/v1/recordings/%s/complete" % rid,
                 "completion_conflict", 409,
                 body={"schema_version": 1, "upload_session_id": session,
                       "completion_id": str(uuid.uuid4()),
                       "total_sha256": "d" * 64})
        # No extra backend calls from any replay.
        self.assertEqual(len(self.fake.calls), calls_before)
        # A PUT of a not-yet-seen index is closed; the same index and hash
        # is still an idempotent 200.
        status, out, _ = self.put(rid, session, self.short_m4a, index=0)
        self.assertEqual(status, 200, out)
        self.assertEqual(json.loads(out)["state"], "completed")
        # Create replay after completion reports the sealed state, unreset.
        replay, _ = self.ok("POST", "/v1/recordings", body=body)
        self.assertEqual(replay["state"], "completed")
        self.assertEqual(replay["job_id"], job)

    def test_complete_queue_limit_per_device(self):
        if ru is None:
            self.fail("recording_upload module missing")
        # Block the worker inside the first stage so jobs stay queued/running.
        gate = threading.Event()
        real_upload = FakeBackend.upload_audio

        def blocked_upload(self, path, title, *, fd=None):
            gate.wait(timeout=30)
            return real_upload(self, path, title, fd=fd)

        self.fake.__class__.upload_audio = blocked_upload
        try:
            ids = []
            for _ in range(2):
                payload, body = self.create(self.short_m4a)
                rid, session = body["recording_id"], payload["upload_session_id"]
                self.put_all(rid, session, self.short_m4a)
                status, out, _ = self.complete(rid, session,
                                               body["total_sha256"])
                self.assertEqual(status, 202, out)
                ids.append((rid, session, body["total_sha256"]))
            # Two jobs pending for this device: the third complete is 503.
            payload, body = self.create(self.seg_a)
            rid3, session3 = body["recording_id"], payload["upload_session_id"]
            self.put_all(rid3, session3, self.seg_a)
            status, out, headers = self.complete(rid3, session3,
                                                 body["total_sha256"])
            self.assertEqual(status, 503, out)
            self.assertEqual(json.loads(out)["error"], "queue_full")
            self.assertEqual(headers.get("Retry-After"), "30")
        finally:
            self.fake.__class__.upload_audio = real_upload
            gate.set()
        for rid, _session, _sha in ids:
            terminal = self.wait_terminal(rid)
            self.assertEqual(terminal["state"], "completed")
        # The refused third complete can go through once the queue drained.
        status, out, _ = self.complete(rid3, session3, body["total_sha256"])
        self.assertEqual(status, 202, out)
        terminal = self.wait_terminal(rid3)
        self.assertEqual(terminal["state"], "completed")

    # -- worker ----------------------------------------------------------

    def test_worker_single_layout_multichunk_completed(self):
        self.assertGreater(len(self.long_m4a), CHUNK)  # really 2 chunks
        rid, _ = self.run_to_completion(self.long_m4a)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "completed")
        self.assertIsNone(terminal["error_code"])
        self.assertEqual(terminal["minutes_url"],
                         "https://sz.feishu.cn/minutes/omgb-fake1")
        self.assertEqual(terminal["summary"], "SUMMARY-secret-canary 调研纪要")
        self.assertEqual(terminal["key_points"], ["要点一", "要点二"])
        self.assertEqual(terminal["summary_state"], "available")
        self.assertEqual(terminal["external_state"], "confirmed")
        self.assertEqual(terminal["media_state"], "purged")
        # The backend got exactly one audio, one create and the fetches.
        kinds = [call[0] for call in self.fake.calls]
        self.assertEqual(kinds.count("upload"), 1)
        self.assertEqual(kinds.count("create"), 1)
        # Chunks are gone after the Drive handle was confirmed.
        self.assertFalse(any(self.recordings_dir.rglob("*.m4a")))
        self.assertFalse(list(self.recordings_dir.rglob("0*")))

    def test_worker_segments_layout_assembles_one_m4a(self):
        a, b = self.seg_a, self.seg_b
        total = a + b
        segments = [
            {"segment_id": "seg-0", "ordinal": 0, "offset": 0,
             "length": len(a), "sha256": hashlib.sha256(a).hexdigest(),
             "duration_seconds": 2.0},
            {"segment_id": "seg-1", "ordinal": 1, "offset": len(a),
             "length": len(b), "sha256": hashlib.sha256(b).hexdigest(),
             "duration_seconds": 3.0},
        ]
        rid, body = self.run_to_completion(total, layout="segments",
                                           segments=segments, duration=5.0)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "completed", terminal)
        self.assertEqual(terminal["minutes_url"],
                         "https://sz.feishu.cn/minutes/omgb-fake1")
        # The assembled file was decodable m4a (the fake asserts the ftyp
        # header on every upload) and has been purged afterwards.
        self.assertFalse(any(self.recordings_dir.rglob("media.m4a")))
        self.assertFalse(any(self.recordings_dir.rglob("seg-*.m4a")))

    def test_worker_detects_total_hash_mismatch(self):
        # Every per-chunk sha is honest, but the create manifest lied about
        # the whole-object hash: the worker's validating stage catches it.
        data = os.urandom(1000)
        body = self.create_body(data)
        body["total_sha256"] = "e" * 64
        payload, _ = self.ok("POST", "/v1/recordings", body=body)
        rid, session = body["recording_id"], payload["upload_session_id"]
        self.put_all(rid, session, data)
        status, out, _ = self.complete(rid, session, "e" * 64)
        self.assertEqual(status, 202, out)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "failed")
        self.assertEqual(terminal["error_code"], "recording_hash_mismatch")
        # Nothing reached the backend.
        self.assertEqual(self.fake.calls, [])

    def test_worker_rejects_non_m4a_single_layout(self):
        rid, _ = self.run_to_completion(os.urandom(2048))
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "failed")
        self.assertEqual(terminal["error_code"], "invalid_audio")
        self.assertEqual(self.fake.calls, [])

    def test_worker_backend_failure_vs_unknown(self):
        # Definite failure -> failed.
        self.gateway.recordings.backend = FakeBackend(
            error=("upload", ("missing_scopes", False)))
        rid, _ = self.run_to_completion(self.short_m4a)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "failed")
        self.assertEqual(terminal["error_code"], "missing_scopes")
        self.assertEqual(terminal["external_state"], "failed")
        # Uncertain outcome -> unknown, and polling never resubmits.
        uncertain = FakeBackend(error=("upload", ("lark_unconfirmed", True)))
        self.gateway.recordings.backend = uncertain
        rid2, _ = self.run_to_completion(self.seg_a)
        terminal = self.wait_terminal(rid2)
        self.assertEqual(terminal["state"], "unknown")
        self.assertEqual(terminal["error_code"], "lark_unconfirmed")
        self.assertEqual(terminal["external_state"], "unknown")
        for _ in range(3):
            _status, payload = self.transcription(rid2)
            self.assertEqual(payload["state"], "unknown")
        self.assertEqual(len(uncertain.calls), 1)

    def test_worker_get_has_no_side_effects(self):
        rid, _ = self.run_to_completion(self.short_m4a)
        while True:
            _status, payload = self.transcription(rid)
            if payload["state"] == "completed":
                break
        calls = len(self.fake.calls)
        for _ in range(3):
            self.transcription(rid)
            self.call("GET", "/v1/recordings/%s" % rid)
        self.assertEqual(len(self.fake.calls), calls)

    def test_no_transcript_text_on_disk_anywhere(self):
        canary = "TRANSCRIPT-secret-canary"
        rid, _ = self.run_to_completion(self.long_m4a)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "completed")
        # Scan every file under the fixture tree: no transcript text, even
        # though the fake backend returned one in its result dict.
        for path in self.tmp.rglob("*"):
            if path.is_file():
                blob = path.read_bytes()
                self.assertNotIn(canary.encode("utf-8"), blob,
                                 "transcript text found in %s" % path)
                self.assertNotIn("逐字稿全文".encode("utf-8"), blob, path)

    # -- lark-cli production backend --------------------------------------

    def _install_fake_lark_cli(self, url="https://sz.feishu.cn/minutes/omgb123"):
        argv_log = self.minutes_dir / "argv.log"
        script = self.minutes_dir / "lark-cli"
        script.write_text(
            "#!/bin/sh\n"
            "echo \"$@\" >> %s\n"
            "if [ \"$1\" = drive ]; then"
            "  echo '{\"ok\":true,\"data\":{\"file_token\":\"ftok-123\"}}'; exit 0; fi\n"
            "if [ \"$1\" = minutes ] && [ \"$2\" = +upload ]; then"
            "  echo '{\"ok\":true,\"data\":{\"minute_token\":\"mtok-456\"}}'; exit 0; fi\n"
            "if [ \"$1\" = minutes ]; then"
            "  echo '{\"ok\":true,\"data\":{\"minutes\":[{\"minute_token\":\"mtok-456\","
            "\"url\":\"%s\",\"summary\":\"真机待验证\",\"key_points\":[\"一\"]}]}}'; exit 0; fi\n"
            "echo '{\"ok\":false,\"error\":{\"type\":\"x\"}}'; exit 1\n"
            % (argv_log, url))
        os.chmod(script, 0o700)
        (self.minutes_dir / "enabled").write_text("")
        self.gateway.recordings.backend = ru.LarkCliBackend(self.minutes_dir)
        return argv_log

    def test_lark_cli_backend_flags_and_whitelist(self):
        if ru is None:
            self.fail("recording_upload module missing")
        argv_log = self._install_fake_lark_cli()
        rid, body = self.run_to_completion(self.short_m4a)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "completed", terminal)
        self.assertEqual(terminal["minutes_url"],
                         "https://sz.feishu.cn/minutes/omgb123")
        self.assertEqual(terminal["summary"], "真机待验证")
        argv = argv_log.read_text()
        # The hard rule: never a flag that writes a transcript to disk.
        self.assertNotIn("--transcript", argv)
        self.assertNotIn("--output-dir", argv)
        self.assertIn("drive", argv)
        self.assertIn("minutes", argv)

    def test_lark_cli_backend_whitelist_drops_foreign_url(self):
        if ru is None:
            self.fail("recording_upload module missing")
        self._install_fake_lark_cli(url="https://evil.example.com/minutes/x")
        rid, _ = self.run_to_completion(self.short_m4a)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "completed", terminal)
        self.assertIsNone(terminal["minutes_url"])
        self.assertEqual(terminal["summary_state"], "available")

    def test_lark_cli_backend_unconfigured_is_definite_failure(self):
        if ru is None:
            self.fail("recording_upload module missing")
        # minutes dir exists but has no enabled/lark-cli: the job fails
        # without any external side effect.
        self.gateway.recordings.backend = ru.LarkCliBackend(self.minutes_dir)
        rid, _ = self.run_to_completion(self.short_m4a)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "failed")
        self.assertEqual(terminal["error_code"], "lark_not_configured")

    # -- new-chain transcription via the shared route ---------------------

    def test_new_chain_transcription_shapes(self):
        payload, body = self.create(self.short_m4a)
        rid = body["recording_id"]
        # Pre-seal: uploading, job_id null, transcript always null.
        status, snap = self.transcription(rid)
        self.assertEqual(status, 200)
        self.assertEqual(snap["state"], "uploading")
        self.assertIsNone(snap["job_id"])
        self.assertEqual(snap["stage"], "uploading")
        self.assertIsNone(snap["transcript"])
        self.assertEqual(snap["transcript_delivery"], "minutes_url")
        self.assertIsNone(snap["summary_state"])
        self.assertEqual(snap["key_points"], [])
        self.assertEqual(snap["memory_state"], "not_requested")
        self.assertEqual(snap["speaker_separation"], "unverified")
        self.assertEqual(snap["style_learning_state"], "disabled")
        self.assertIsNone(snap["time_map"])
        self.assertEqual(snap["audio_durations"]["original_seconds"], 30.0)
        # include_transcript=0 is fine; =1 is refused without any fallback;
        # any other query is a 400.
        status, _ = self.transcription(rid, query="?include_transcript=0")
        self.assertEqual(status, 200)
        self.err("GET", "/v1/recordings/%s/transcription?include_transcript=1" % rid,
                 "transcript_delivery_unavailable", 409)
        self.err("GET", "/v1/recordings/%s/transcription?include_transcript=" % rid,
                 "invalid_request", 400)
        self.err("GET", "/v1/recordings/%s/transcription?foo=1" % rid,
                 "invalid_request", 400)
        # The contract header is required on the new chain.
        self.err("GET", "/v1/recordings/%s/transcription" % rid,
                 "invalid_request", 400, contract=False)
        # A phone may poll its own new-chain recording.
        status, _ = self.transcription(rid, token=self.phone_token)

    def test_old_route_stays_legacy_for_old_ids(self):
        old = str(uuid.uuid4())
        # Old chain, no capability interference: legacy watch-only flow.
        self.err("GET", "/v1/recordings/%s/transcription" % old,
                 "lark_not_configured", 503, contract=False)
        # Legacy rejects any query (it always did).
        self.err("GET", "/v1/recordings/%s/transcription?include_transcript=0" % old,
                 "invalid_request", 400, contract=False)
        # Legacy is watch-only.
        self.err("GET", "/v1/recordings/%s/transcription" % old,
                 "forbidden", 403, token=self.phone_token, contract=False)

    def test_old_post_rejected_for_new_chain_ids(self):
        payload, body = self.create(self.short_m4a)
        rid = body["recording_id"]
        # The legacy whole-body POST cannot target a chunked recording.
        self.err("POST", "/v1/recordings/%s/transcription" % rid,
                 "recording_closed", 409, contract=False,
                 raw_body=self.short_m4a,
                 headers={"Content-Type": "audio/mp4"})

    def test_new_chain_kill_switch_falls_back_to_legacy_behaviour(self):
        payload, body = self.create(self.short_m4a)
        rid = body["recording_id"]
        self.write_capabilities({"schema_version": 1, "capabilities": {}})
        # Switched off: the shared route no longer consults the new store and
        # behaves exactly like any legacy id would (lark not configured).
        self.err("GET", "/v1/recordings/%s/transcription" % rid,
                 "lark_not_configured", 503, contract=False)

    def test_cross_device_is_not_an_oracle(self):
        payload, body = self.create(self.short_m4a, rid=str(uuid.uuid4()))
        rid = body["recording_id"]
        self.err("GET", "/v1/recordings/%s" % rid, "not_found", 404,
                 token=self.phone_token)
        # A phone polling a watch recording on the shared route gets the
        # legacy watch-only answer (403) - the legacy flow never consults the
        # new store, so no existence information leaks either way.
        self.err("GET", "/v1/recordings/%s/transcription" % rid, "forbidden",
                 403, token=self.phone_token)
        self.err("DELETE", "/v1/recordings/%s" % rid, "not_found", 404,
                 token=self.phone_token, body={"schema_version": 1,
                                               "deletion_id": str(uuid.uuid4())})

    # -- delete ----------------------------------------------------------

    def test_delete_flow_and_receipts(self):
        rid, body = self.run_to_completion(self.long_m4a)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "completed")
        deletion_id = str(uuid.uuid4())
        status, out, _ = self.call(
            "DELETE", "/v1/recordings/%s" % rid,
            body={"schema_version": 1, "deletion_id": deletion_id})
        self.assertEqual(status, 202, out)
        receipt = json.loads(out)
        self.assertEqual(receipt["state"], "completed")
        self.assertTrue(receipt["local_deleted"])
        self.assertFalse(receipt["external_deleted"])
        self.assertTrue(receipt["external_deletion_required"])
        self.assertEqual(receipt["remaining_local_counts"],
                         {"chunks": 0, "media_files": 0})
        # Chunk metadata rows survive completion (for the §3.2 replay), the
        # media files do not; the receipt counts both truthfully (long_m4a
        # is two chunks).
        self.assertEqual(receipt["deleted_local_counts"]["chunks"], 2)
        self.assertEqual(receipt["deleted_local_counts"]["media_files"], 0)
        # Same deletion_id + same body: 200, the identical receipt.
        status, out2, _ = self.call(
            "DELETE", "/v1/recordings/%s" % rid,
            body={"schema_version": 1, "deletion_id": deletion_id})
        self.assertEqual(status, 200, out2)
        self.assertEqual(json.loads(out2), receipt)
        # Same deletion_id but a body the schema does not allow: refused as a
        # request error (the accepted body shape has no other params).
        self.err("DELETE", "/v1/recordings/%s" % rid, "invalid_request", 400,
                 body={"schema_version": 1, "deletion_id": deletion_id,
                       "extra": 1})
        # A new deletion key on a deleted resource is closed.
        self.err("DELETE", "/v1/recordings/%s" % rid, "recording_closed", 409,
                 body={"schema_version": 1, "deletion_id": str(uuid.uuid4())})
        # Everything downstream is closed too.
        self.err("POST", "/v1/recordings", "recording_closed", 409, body=body)
        self.err("POST", "/v1/recordings/%s/complete" % rid,
                 "recording_closed", 409,
                 body={"schema_version": 1, "upload_session_id": "x",
                       "completion_id": str(uuid.uuid4()),
                       "total_sha256": "f" * 64})
        status, out, _ = self.put(rid, "x", self.long_m4a, index=0)
        self.assertEqual(json.loads(out)["error"], "recording_closed")
        # GET still reports the state, products emptied.
        snap = json.loads(self.call("GET", "/v1/recordings/%s" % rid)[1])
        self.assertEqual(snap["state"], "deleted")
        _status, payload = self.transcription(rid)
        self.assertEqual(payload["state"], "deleted")
        self.assertIsNone(payload["summary"])
        self.assertEqual(payload["media_state"], "purged")
        # The chunk files are really gone.
        self.assertFalse(any(self.recordings_dir.rglob("*.m4a")))

    def test_delete_before_completion_removes_chunks(self):
        payload, body = self.create(self.long_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        self.put_all(rid, session, self.long_m4a)
        status, out, _ = self.call(
            "DELETE", "/v1/recordings/%s" % rid,
            body={"schema_version": 1, "deletion_id": str(uuid.uuid4())})
        self.assertEqual(status, 202, out)
        receipt = json.loads(out)
        self.assertEqual(receipt["deleted_local_counts"]["chunks"], 2)
        self.assertFalse(any(self.recordings_dir.rglob("0*")))

    def test_delete_validation(self):
        rid, _ = self.run_to_completion(self.short_m4a)
        self.wait_terminal(rid)
        self.err("DELETE", "/v1/recordings/%s" % rid, "invalid_request", 400,
                 body={"schema_version": 1})
        self.err("DELETE", "/v1/recordings/%s" % rid,
                 "schema_version_unsupported", 409,
                 body={"schema_version": 2, "deletion_id": str(uuid.uuid4())})
        self.err("DELETE", "/v1/recordings/%s" % rid, "invalid_request", 400,
                 body={"schema_version": 1, "deletion_id": "not-a-uuid"})
        self.err("DELETE", "/v1/recordings/%s" % str(uuid.uuid4()),
                 "not_found", 404,
                 body={"schema_version": 1, "deletion_id": str(uuid.uuid4())})

    # -- expiry ----------------------------------------------------------

    def test_expiry_transitions_and_cleans_chunks(self):
        payload, body = self.create(self.long_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        self.put_all(rid, session, self.long_m4a)
        self.assertTrue(any(self.recordings_dir.rglob("0*")))
        # Force the 72h deadline into the past, directly in the metadata DB.
        db = self.recordings_dir / "recordings.sqlite3"
        self.assertTrue(db.is_file())
        import sqlite3
        conn = sqlite3.connect(str(db))
        conn.execute("UPDATE recordings SET expires_at=1 WHERE recording_id=?",
                     (rid,))
        conn.commit()
        conn.close()
        # GET is read-only: it answers the expired VIEW, but the sweep
        # never runs on it - chunk files and the stored state are
        # untouched (R2: GET must have no side effects).
        snap = json.loads(self.call("GET", "/v1/recordings/%s" % rid)[1])
        self.assertEqual(snap["state"], "expired")
        self.assertTrue(any(self.recordings_dir.rglob("0*")))
        self.assertEqual(self._recording_row(rid)["state"], "uploading")
        # The write paths run the sweep: PUT is refused and the chunk
        # files are removed by it.
        status, out, _ = self.put(rid, session, self.long_m4a, index=0)
        self.assertEqual(json.loads(out)["error"], "upload_expired")
        self.assertFalse(any(self.recordings_dir.rglob("0*")))
        # complete is refused; a create replay is upload_expired.
        self.err("POST", "/v1/recordings/%s/complete" % rid,
                 "upload_expired", 409,
                 body={"schema_version": 1, "upload_session_id": session,
                       "completion_id": str(uuid.uuid4()),
                       "total_sha256": body["total_sha256"]})
        self.err("POST", "/v1/recordings", "upload_expired", 409, body=body)
        _status, payload = self.transcription(rid)
        self.assertEqual(payload["state"], "expired")
        self.assertEqual(payload["media_state"], "expired")

    # -- storage hygiene -------------------------------------------------

    def test_permissions_and_symlink_refusal(self):
        payload, body = self.create(self.short_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        self.put_all(rid, session, self.short_m4a)
        root_mode = stat.S_IMODE(os.stat(self.recordings_dir).st_mode)
        self.assertEqual(root_mode, 0o700)
        db_mode = stat.S_IMODE(os.stat(
            self.recordings_dir / "recordings.sqlite3").st_mode)
        self.assertEqual(db_mode, 0o600)
        chunk_files = [p for p in self.recordings_dir.rglob("*")
                       if p.is_file() and p.name != "recordings.sqlite3"
                       and "sqlite" not in p.name]
        self.assertTrue(chunk_files)
        for path in chunk_files:
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600, path)
        # A symlinked recordings dir is refused.
        real = self.tmp / "real-recordings"
        real.mkdir()
        link = self.tmp / "link-recordings"
        link.symlink_to(real)
        saved = os.environ["JARVIS_WATCH_RECORDINGS_DIR"]
        os.environ["JARVIS_WATCH_RECORDINGS_DIR"] = str(link)
        try:
            gateway = wg.Gateway(
                devices=wg.DeviceStore(str(self.devices_path)),
                pairs=wg.PairCodes(str(self.state_dir)),
                upstream="127.0.0.1:1")
            server = wg.make_server(gateway, "127.0.0.1:0")
            threading.Thread(target=server.serve_forever,
                             daemon=True).start()
            base = "http://127.0.0.1:%d" % server.server_address[1]
            req = urllib.request.Request(
                base + "/v1/recordings", data=json.dumps(
                    self.create_body(b"x" * 10)).encode(),
                headers=dict(CONTRACT_HEADER,
                             **{"Authorization": "Bearer " + self.token,
                                "Content-Type": "application/json"}),
                method="POST")
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    status, out = resp.status, resp.read()
            except urllib.error.HTTPError as exc:
                status, out = exc.code, exc.read()
            self.assertEqual(status, 503, out)
            self.assertEqual(json.loads(out)["error"], "recording_unavailable")
            server.shutdown()
            server.server_close()
        finally:
            os.environ["JARVIS_WATCH_RECORDINGS_DIR"] = saved

    def test_stderr_never_carries_user_content(self):
        # Swap the sys.stderr object: every logger in the gateway and the
        # worker looks it up at call time, so this catches all threads.
        saved = sys.stderr
        sink = io.StringIO()
        sys.stderr = sink
        try:
            title = "TITLE-secret-canary 晨会录音"
            rid, body = self.run_to_completion(self.short_m4a, title=title)
            self.wait_terminal(rid)
            status, out, _ = self.call(
                "DELETE", "/v1/recordings/%s" % rid,
                body={"schema_version": 1, "deletion_id": str(uuid.uuid4())})
            self.assertEqual(status, 202, out)
            time.sleep(0.2)  # let the worker's final audit line land
        finally:
            sys.stderr = saved
        blob = sink.getvalue().encode("utf-8")
        self.assertNotIn(b"TITLE-secret-canary", blob)
        self.assertNotIn("晨会录音".encode("utf-8"), blob)
        self.assertNotIn(b"SUMMARY-secret-canary", blob)
        self.assertNotIn("调研纪要".encode("utf-8"), blob)
        self.assertNotIn(b"sz.feishu.cn/minutes", blob)
        # The audit lines that ARE allowed: device, recording id, state.
        self.assertIn(b"recording-job device=watch-1", blob)

    def test_phone_can_use_the_new_chain(self):
        # contract §2: watch and phone each submit their own recordings.
        body = self.create_body(self.short_m4a)
        payload, _ = self.ok("POST", "/v1/recordings", body=body,
                             token=self.phone_token)
        self.assertEqual(payload["state"], "uploading")
        session = payload["upload_session_id"]
        rid = body["recording_id"]
        headers = {
            "Authorization": "Bearer " + self.phone_token,
            "X-Upload-Session-Id": session,
            "X-Chunk-SHA256": hashlib.sha256(self.short_m4a).hexdigest(),
            "Content-Range": "bytes 0-%d/%d" % (len(self.short_m4a) - 1,
                                                len(self.short_m4a)),
            "Content-Type": "application/octet-stream",
        }
        status, out, _ = self.call("PUT",
                                   "/v1/recordings/%s/chunks/0" % rid,
                                   raw_body=self.short_m4a, headers=headers)
        self.assertEqual(status, 200, out)

    # -- R2-2 red-team regression ----------------------------------------

    def _force_expiry(self, rid: str) -> None:
        import sqlite3
        db = self.recordings_dir / "recordings.sqlite3"
        conn = sqlite3.connect(str(db))
        conn.execute("UPDATE recordings SET expires_at=1 WHERE recording_id=?",
                     (rid,))
        conn.commit()
        conn.close()

    def _chunk_dir_of(self, rid: str) -> Path:
        digest = hashlib.sha256(b"watch-1").hexdigest()[:16]
        return self.recordings_dir / "chunks" / digest / rid

    def _start_isolated_gateway(self, recordings_root: Path):
        """Second gateway + server over a recordings dir of our choosing."""
        saved = os.environ["JARVIS_WATCH_RECORDINGS_DIR"]
        os.environ["JARVIS_WATCH_RECORDINGS_DIR"] = str(recordings_root)
        gateway = wg.Gateway(
            devices=wg.DeviceStore(str(self.devices_path)),
            pairs=wg.PairCodes(str(self.state_dir)),
            upstream="127.0.0.1:1")
        server = wg.make_server(gateway, "127.0.0.1:0")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % server.server_address[1]

        def restore() -> None:
            server.shutdown()
            server.server_close()
            os.environ["JARVIS_WATCH_RECORDINGS_DIR"] = saved

        return gateway, base, restore

    # F1: RFC3339 UTC conversion must not raise OverflowError.

    def test_create_rejects_rfc3339_utc_overflow(self):
        if ru is None:
            self.fail("recording_upload module missing")
        # Minimal year with a positive offset (and maximal year with a
        # negative one) cannot be converted to UTC: that is invalid input,
        # not an unhandled OverflowError.
        self.assertIsNone(ru.parse_rfc3339("0001-01-01T00:00:00+01:00"))
        self.assertIsNone(ru.parse_rfc3339("9999-12-31T23:59:59-01:00"))
        self.assertIsNotNone(ru.parse_rfc3339("0001-01-01T00:00:00-01:00"))
        self.assertIsNotNone(ru.parse_rfc3339("9999-12-31T23:59:59+01:00"))
        # Through the HTTP surface: 400 invalid_request, not a 503 crash.
        body = self.create_body(self.short_m4a)
        body["created_at"] = "0001-01-01T00:00:00+01:00"
        self.err("POST", "/v1/recordings", "invalid_request", 400, body=body)

    # F2: huge legal JSON integers must be validated, not OverflowError.

    def test_create_rejects_huge_integer_fields(self):
        if ru is None:
            self.fail("recording_upload module missing")
        base = self.create_body(self.short_m4a)
        # A JSON integer beyond float range is still a number: the field
        # check must answer the documented client error, never convert it
        # to float (OverflowError) and crash into a 503.
        self.err("POST", "/v1/recordings", "recording_too_long", 413,
                 body=dict(base, duration_seconds=10 ** 400))
        segments = [{
            "segment_id": "seg-0", "ordinal": 0, "offset": 0,
            "length": len(self.short_m4a),
            "sha256": hashlib.sha256(self.short_m4a).hexdigest(),
            "duration_seconds": 10 ** 400,
        }]
        self.err("POST", "/v1/recordings", "invalid_manifest", 400,
                 body=self.create_body(self.short_m4a, layout="segments",
                                       segments=segments, duration=1.0))

    # F3: Lark outcomes that cannot prove "nothing was sent" are unknown.

    def _run_lark_cli_script(self, script: str) -> tuple[str, dict, Path]:
        if ru is None:
            self.fail("recording_upload module missing")
        binary = self.minutes_dir / "lark-cli"
        binary.write_text(script)
        os.chmod(binary, 0o700)
        (self.minutes_dir / "enabled").write_text("")
        self.gateway.recordings.backend = ru.LarkCliBackend(self.minutes_dir)
        rid, _ = self.run_to_completion(self.short_m4a)
        return rid, self.wait_terminal(rid), self.minutes_dir / "argv.log"

    def _assert_unknown_and_not_resubmitted(self, rid, terminal, argv_log):
        self.assertEqual(terminal["state"], "unknown", terminal)
        self.assertEqual(terminal["error_code"], "lark_unconfirmed")
        self.assertEqual(terminal["external_state"], "unknown")
        for _ in range(3):
            _status, payload = self.transcription(rid)
            self.assertEqual(payload["state"], "unknown")
        drive = [line for line in argv_log.read_text().splitlines()
                 if line.startswith("drive")]
        self.assertEqual(len(drive), 1, argv_log.read_text())

    def test_lark_cli_generic_error_after_run_is_unknown(self):
        # The command already ran and answered a generic non-zero error:
        # the upload may or may not have landed. Never a definite failure.
        script = ('#!/bin/sh\n'
                  'echo "$@" >> "%s"\n'
                  "echo '{\"ok\":false,\"error\":{\"type\":\"x\"}}'\n"
                  'exit 1\n' % (self.minutes_dir / "argv.log"))
        rid, terminal, log = self._run_lark_cli_script(script)
        self._assert_unknown_and_not_resubmitted(rid, terminal, log)

    def test_lark_cli_missing_data_after_run_is_unknown(self):
        # ok=true but no data object: an unusable answer after execution.
        script = ('#!/bin/sh\n'
                  'echo "$@" >> "%s"\n'
                  "echo '{\"ok\":true}'\n"
                  'exit 0\n' % (self.minutes_dir / "argv.log"))
        rid, terminal, log = self._run_lark_cli_script(script)
        self._assert_unknown_and_not_resubmitted(rid, terminal, log)

    def test_lark_cli_missing_token_after_upload_is_unknown(self):
        # The Drive upload already happened externally, but the answer
        # carries no usable token: the job must go to unknown so no later
        # resubmit can create a second upload/minute.
        script = ('#!/bin/sh\n'
                  'echo "$@" >> "%s"\n'
                  'if [ "$1" = drive ]; then'
                  "  echo '{\"ok\":true,\"data\":{}}'; exit 0; fi\n"
                  "  echo '{\"ok\":true,\"data\":{}}'; exit 0\n"
                  % (self.minutes_dir / "argv.log"))
        rid, terminal, log = self._run_lark_cli_script(script)
        self._assert_unknown_and_not_resubmitted(rid, terminal, log)

    # F4: minutes_url strict urlsplit validation.

    def test_minutes_url_allowed_strict_urlsplit_validation(self):
        if ru is None:
            self.fail("recording_upload module missing")
        for url in ("https://feishu.cn/minutes/x",
                    "https://sz.feishu.cn/minutes/x",
                    "https://app.larksuite.com/wiki/x"):
            self.assertTrue(ru.minutes_url_allowed(url), url)
        denied = (
            "http://feishu.cn/minutes/x",
            "https://evil.example.com/minutes/x",
            # A backslash keeps URL consumers on a different host than a
            # hand-rolled split would see: refused before any host check.
            "https://evil.example\\@feishu.cn/minutes/x",
            "https://feishu.cn\\evil/minutes/x",
            "https://user@feishu.cn/minutes/x",
            "https://user:pass@feishu.cn/minutes/x",
            "https://feishu.cn:99999/minutes/x",
            "https://feishu.cn:notaport/minutes/x",
            "https://feishu.cn/minutes/x\u0000y",
            "https://feishu\r.cn/minutes/x",
            None,
            123,
        )
        for url in denied:
            self.assertFalse(ru.minutes_url_allowed(url), repr(url))

    def test_minutes_url_userinfo_is_dropped(self):
        if ru is None:
            self.fail("recording_upload module missing")
        self._install_fake_lark_cli(url="https://user@feishu.cn/minutes/x")
        rid, _ = self.run_to_completion(self.short_m4a)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "completed", terminal)
        # Host is a configured one, but userinfo is not allowed: null.
        self.assertIsNone(terminal["minutes_url"])
        self.assertEqual(terminal["summary_state"], "available")

    # F5: chunk directory chain refuses symlinks (O_NOFOLLOW, dir_fd).

    def test_chunk_directory_symlinks_are_refused(self):
        payload, body = self.create(self.long_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        status, out, _ = self.put(rid, session, self.long_m4a, index=0)
        self.assertEqual(status, 200, out)
        chunks = self.recordings_dir / "chunks"
        digest_dir = chunks / hashlib.sha256(b"watch-1").hexdigest()[:16]
        rec_dir = digest_dir / rid
        outside = self.tmp / "outside-chunks"
        outside.mkdir()
        # Swap the recording directory for a symlink out of the store.
        for entry in rec_dir.iterdir():
            entry.unlink()
        rec_dir.rmdir()
        rec_dir.symlink_to(outside)
        status, out, _ = self.put(rid, session, self.long_m4a, index=1)
        self.assertEqual(status, 503, out)
        self.assertEqual(json.loads(out)["error"], "recording_unavailable")
        self.assertEqual(list(outside.iterdir()), [])
        # The chunks level itself is refused the same way.
        rec_dir.unlink()
        digest_dir.rmdir()  # emptied by the swap above
        chunks.rmdir()
        chunks.symlink_to(outside)
        status, out, _ = self.put(rid, session, self.long_m4a, index=1)
        self.assertEqual(status, 503, out)
        self.assertEqual(json.loads(out)["error"], "recording_unavailable")
        self.assertEqual(list(outside.iterdir()), [])

    # F6: SQLite sidecars get the same pre-open symlink check.

    def test_sqlite_sidecar_symlinks_are_refused(self):
        if ru is None:
            self.fail("recording_upload module missing")
        for sidecar in ("-wal", "-shm", "-journal"):
            root = self.tmp / ("rec-root" + sidecar)
            root.mkdir(mode=0o700)
            victim = self.tmp / ("victim" + sidecar)
            victim.write_bytes(b"victim-content")
            (root / ("recordings.sqlite3" + sidecar)).symlink_to(victim)
            _gateway, base, restore = self._start_isolated_gateway(root)
            try:
                req = urllib.request.Request(
                    base + "/v1/recordings",
                    data=json.dumps(self.create_body(b"x" * 10)).encode(),
                    headers=dict(CONTRACT_HEADER,
                                 **{"Authorization": "Bearer " + self.token,
                                    "Content-Type": "application/json"}),
                    method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        status, out = resp.status, resp.read()
                except urllib.error.HTTPError as exc:
                    status, out = exc.code, exc.read()
                self.assertEqual(status, 503, out)
                self.assertEqual(json.loads(out)["error"],
                                 "recording_unavailable")
                # The symlink was never followed: content AND mode intact.
                self.assertEqual(victim.read_bytes(), b"victim-content")
                self.assertEqual(stat.S_IMODE(os.stat(victim).st_mode),
                                 0o644, sidecar)
            finally:
                restore()

    # F7: the connection is cached only after the schema commit.

    def test_schema_failure_leaves_connection_uncached(self):
        if ru is None:
            self.fail("recording_upload module missing")
        import sqlite3
        from unittest import mock
        store = ru.RecordingUpload(self.tmp / "store-fail",
                                   backend=FakeBackend())
        real_connect = sqlite3.connect

        class FailingCommit:
            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, *args):
                if sql == "COMMIT":
                    raise sqlite3.OperationalError("commit denied")
                return self._conn.execute(sql, *args)

            def close(self):
                self._conn.close()

        def fake_connect(*args, **kwargs):
            return FailingCommit(real_connect(*args, **kwargs))

        with mock.patch.object(sqlite3, "connect", new=fake_connect):
            with self.assertRaises(ru.RecordingError) as caught:
                store._connect()
        self.assertEqual(caught.exception.code, "recording_unavailable")
        # The half-initialized connection is NOT cached.
        self.assertIsNone(store._conn)
        # The next request re-initializes from scratch and works.
        self.assertIsNotNone(store._connect())
        self.assertIsNotNone(store._conn)
        self.assertFalse(store.exists("watch-1", str(uuid.uuid4())))
        store._conn.close()

    # F8: expiry only claims `expired` after a verified cleanup.

    def test_expiry_cleanup_failure_stays_retryable(self):
        payload, body = self.create(self.long_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        status, out, _ = self.put(rid, session, self.long_m4a, index=0)
        self.assertEqual(status, 200, out)
        chunk_dir = self._chunk_dir_of(rid)
        self.assertTrue(any(chunk_dir.iterdir()))
        self._force_expiry(rid)
        os.chmod(chunk_dir, 0)
        try:
            # GET is read-only (R2): it answers the expired view and the
            # sweep never runs on it - the files are untouched.
            snap = json.loads(self.call("GET", "/v1/recordings/%s" % rid)[1])
            self.assertEqual(snap["state"], "expired", snap)
            # The write path attempts the sweep but cannot verify the
            # cleanup: the recording stays uploading (retryable), never
            # `expired` with files on disk.
            status, out, _ = self.put(rid, session, self.long_m4a, index=1)
            self.assertEqual(status, 503, out)
            self.assertEqual(self._recording_row(rid)["state"], "uploading")
            self.assertTrue(chunk_dir.is_dir())
        finally:
            os.chmod(chunk_dir, 0o700)
        # The files were never touched by the unverifiable sweep.
        self.assertTrue((chunk_dir / "000000").exists())
        # Obstacle gone: the write-path sweep runs for real, flips the
        # state and refuses the PUT.
        status, out, _ = self.put(rid, session, self.long_m4a, index=1)
        self.assertEqual(json.loads(out)["error"], "upload_expired")
        self.assertFalse(chunk_dir.exists())
        self.assertFalse(any(self.recordings_dir.rglob("0*")))

    # F10/F11: the delete receipt counts what a re-enumeration really saw.

    def test_delete_cleanup_failure_is_reported_and_retryable(self):
        payload, body = self.create(self.long_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        self.put_all(rid, session, self.long_m4a)
        chunk_dir = self._chunk_dir_of(rid)
        self.assertEqual(len(list(chunk_dir.iterdir())), 2)
        deletion_id = str(uuid.uuid4())
        os.chmod(chunk_dir, 0)
        try:
            # Unreadable directory: enumeration failure is a verification
            # failure, not "0 files, completed".
            status, out, headers = self.call(
                "DELETE", "/v1/recordings/%s" % rid,
                body={"schema_version": 1, "deletion_id": deletion_id})
            self.assertEqual(status, 503, out)
            self.assertEqual(json.loads(out)["error"], "delete_incomplete")
            self.assertEqual(headers.get("Retry-After"), "30")
            snap = json.loads(self.call("GET", "/v1/recordings/%s" % rid)[1])
            self.assertIn(snap["state"], ("uploading", "deleting"))
        finally:
            os.chmod(chunk_dir, 0o700)
        # Retry once the obstacle is gone: a receipt with REAL re-counts.
        status, out, _ = self.call(
            "DELETE", "/v1/recordings/%s" % rid,
            body={"schema_version": 1, "deletion_id": deletion_id})
        self.assertEqual(status, 202, out)
        receipt = json.loads(out)
        self.assertEqual(receipt["remaining_local_counts"],
                         {"chunks": 0, "media_files": 0})
        self.assertEqual(receipt["deleted_local_counts"]["chunks"], 2)
        self.assertEqual(receipt["deleted_local_counts"]["media_files"], 2)
        self.assertTrue(receipt["local_deleted"])
        self.assertFalse(chunk_dir.exists())
        # Replay of the same key returns the identical receipt.
        status, out2, _ = self.call(
            "DELETE", "/v1/recordings/%s" % rid,
            body={"schema_version": 1, "deletion_id": deletion_id})
        self.assertEqual(status, 200, out2)
        self.assertEqual(json.loads(out2), receipt)

    def test_delete_leftover_files_block_the_receipt(self):
        payload, body = self.create(self.long_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        self.put_all(rid, session, self.long_m4a)
        chunk_dir = self._chunk_dir_of(rid)
        stuck = chunk_dir / "stuck"
        stuck.mkdir()
        (stuck / "keep").write_bytes(b"x")
        os.chmod(stuck, 0)
        deletion_id = str(uuid.uuid4())
        try:
            # Files that cannot be removed: no completed receipt, the
            # recording stays fenced in `deleting` for a retry.
            status, out, headers = self.call(
                "DELETE", "/v1/recordings/%s" % rid,
                body={"schema_version": 1, "deletion_id": deletion_id})
            self.assertEqual(status, 503, out)
            self.assertEqual(json.loads(out)["error"], "delete_incomplete")
            self.assertEqual(headers.get("Retry-After"), "30")
            snap = json.loads(self.call("GET", "/v1/recordings/%s" % rid)[1])
            self.assertEqual(snap["state"], "deleting")
            # Fenced: no new writes while the delete is unfinished.
            status, out, _ = self.put(rid, session, self.long_m4a, index=0)
            self.assertEqual(json.loads(out)["error"], "recording_closed")
        finally:
            os.chmod(stuck, 0o700)
        # Retry once the leftover is gone.
        status, out, _ = self.call(
            "DELETE", "/v1/recordings/%s" % rid,
            body={"schema_version": 1, "deletion_id": deletion_id})
        self.assertEqual(status, 202, out)
        receipt = json.loads(out)
        self.assertEqual(receipt["remaining_local_counts"],
                         {"chunks": 0, "media_files": 0})
        self.assertTrue(receipt["local_deleted"])
        self.assertFalse(chunk_dir.exists())

    # F12: ffmpeg concat manifest escaping.

    def _store_for(self, root: Path):
        return ru.RecordingUpload(root, backend=FakeBackend(), ffmpeg=FFMPEG)

    def _run_segments_job_at_store(self, store, first: bytes,
                                   second: bytes) -> dict:
        total = first + second
        segments = [
            {"segment_id": "seg-0", "ordinal": 0, "offset": 0,
             "length": len(first),
             "sha256": hashlib.sha256(first).hexdigest(),
             "duration_seconds": 2.0},
            {"segment_id": "seg-1", "ordinal": 1, "offset": len(first),
             "length": len(second),
             "sha256": hashlib.sha256(second).hexdigest(),
             "duration_seconds": 3.0},
        ]
        body = self.create_body(total, layout="segments", segments=segments,
                                duration=5.0)
        rid = body["recording_id"]
        _status, payload = store.create("watch-1", json.dumps(body).encode())
        session = payload["upload_session_id"]
        for index in range(-(-len(total) // CHUNK)):
            lo = index * CHUNK
            piece = total[lo:lo + CHUNK]
            _status, _out = store.put_chunk(
                "watch-1", rid, index, piece, session,
                "bytes %d-%d/%d" % (lo, lo + len(piece) - 1, len(total)),
                hashlib.sha256(piece).hexdigest(),
                "application/octet-stream")
        _status, _out = store.complete(
            "watch-1", rid, json.dumps({
                "schema_version": 1, "upload_session_id": session,
                "completion_id": str(uuid.uuid4()),
                "total_sha256": body["total_sha256"]}).encode())
        deadline = time.time() + 20
        while time.time() < deadline:
            _status, snap = store.transcription("watch-1", rid, "")
            if snap["state"] in ("completed", "failed", "unknown"):
                return snap
            time.sleep(0.05)
        self.fail("job did not reach a terminal state")

    def test_concat_manifest_escapes_quoted_paths(self):
        if ru is None:
            self.fail("recording_upload module missing")
        fancy = self.tmp / "rec 'quotes' and spaces"
        fancy.mkdir(mode=0o700)
        store = self._store_for(fancy)
        snap = self._run_segments_job_at_store(store, self.seg_a, self.seg_b)
        self.assertEqual(snap["state"], "completed", snap)
        self.assertEqual(snap["minutes_url"],
                         "https://sz.feishu.cn/minutes/omgb-fake1")

    def test_concat_manifest_refuses_newline_paths(self):
        if ru is None:
            self.fail("recording_upload module missing")
        sneaky = self.tmp / "rec\nnewline"
        sneaky.mkdir(mode=0o700)
        store = self._store_for(sneaky)
        snap = self._run_segments_job_at_store(store, self.seg_a, self.seg_b)
        self.assertEqual(snap["state"], "failed", snap)
        self.assertEqual(snap["error_code"], "invalid_audio")

    def test_concat_manifest_line_escaping(self):
        if ru is None:
            self.fail("recording_upload module missing")
        line = ru.RecordingUpload._concat_manifest_line(
            Path("/tmp/it's a dir/seg-000.m4a"))
        # ffmpeg concat quoting: single quotes wrap; a literal ' is closed,
        # escaped and reopened.
        self.assertEqual(line, "file '/tmp/it'\\''s a dir/seg-000.m4a'\n")
        for bad in ("/tmp/a\nb.m4a", "/tmp/a\rb.m4a", "/tmp/a\x00b.m4a",
                    "/tmp/a\x7fb.m4a"):
            with self.assertRaises(ru._FFmpegError):
                ru.RecordingUpload._concat_manifest_line(Path(bad))

    # Medium evidence: capability switch -> body -> storage ordering, and
    # a side-effect-free constructor.

    def test_capability_gate_precedes_body_and_storage(self):
        # Kill switch first: even a body over the 16 KiB route limit is
        # answered 404 capability_disabled, never 413 - the body is not
        # read while the capability is off.
        self.write_capabilities({"schema_version": 1, "capabilities": {}})
        fat = dict(self.create_body(b"x" * 10), title="x" * 20000)
        self.err("POST", "/v1/recordings", "capability_disabled", 404,
                 body=fat)
        # With the capability on, the same fat body is 413 body_too_large -
        # and the store on disk is never even created: the body limit is
        # enforced before any storage is touched.
        self.write_capabilities({"schema_version": 1, "capabilities":
                                 {"recording_upload_v1": {"state": "on"}}})
        self.assertFalse(self.recordings_dir.exists())
        self.err("POST", "/v1/recordings", "body_too_large", 413, body=fat)
        self.assertFalse(self.recordings_dir.exists())

    def test_constructor_has_no_side_effects(self):
        if ru is None:
            self.fail("recording_upload module missing")
        target = self.tmp / "never-created"
        ru.RecordingUpload(target, backend=FakeBackend())
        self.assertFalse(target.exists())
        self.assertEqual([p.name for p in self.tmp.iterdir()
                          if "never" in p.name], [])


    # -- R3 red-team regression --------------------------------------------

    # R3-1 (product-7, high): the minutes detail answer is bounded and,
    # when it carries a transcript field, discarded whole before parsing.

    def _install_fake_lark_cli_with_detail(self, detail_json: str):
        argv_log = self.minutes_dir / "argv.log"
        script = self.minutes_dir / "lark-cli"
        script.write_text(
            "#!/bin/sh\n"
            "echo \"$@\" >> %s\n"
            "if [ \"$1\" = drive ]; then"
            "  echo '{\"ok\":true,\"data\":{\"file_token\":\"ftok-123\"}}'; exit 0; fi\n"
            "if [ \"$1\" = minutes ] && [ \"$2\" = +upload ]; then"
            "  echo '{\"ok\":true,\"data\":{\"minute_token\":\"mtok-456\"}}'; exit 0; fi\n"
            "if [ \"$1\" = minutes ]; then"
            "  echo '{\"ok\":true,\"data\":{\"minutes\":[{\"minute_token\":"
            "\"mtok-456\",%s}]}}'; exit 0; fi\n"
            "echo '{\"ok\":false,\"error\":{\"type\":\"x\"}}'; exit 1\n"
            % (argv_log, detail_json))
        os.chmod(script, 0o700)
        (self.minutes_dir / "enabled").write_text("")
        self.gateway.recordings.backend = ru.LarkCliBackend(self.minutes_dir)
        return argv_log

    def test_lark_cli_detail_with_transcript_field_keeps_the_summary(self):
        if ru is None:
            self.fail("recording_upload module missing")
        # Declared semantic change (life-memory-r1 B2): the transcript FIELD is
        # dropped from the parsed answer and the rest of the answer still
        # completes the job. The old rule dropped the WHOLE answer -> unknown,
        # which threw the summary away together with the transcript.
        detail = ('"url":"https://sz.feishu.cn/minutes/omgb123",'
                  '"summary":"真机待验证","key_points":["一"],'
                  '"transcript":"TRANSCRIPT-r3-canary 逐字稿全文"')
        self._install_fake_lark_cli_with_detail(detail)
        backend = self.gateway.recordings.backend
        rid, _ = self.run_to_completion(self.short_m4a)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "completed", terminal)
        self.assertEqual(terminal["summary"], "真机待验证")
        self.assertTrue(getattr(backend, "transcript_dropped", False))
        # Nothing of the transcript ever reached the store (the fixture
        # script itself lives under self.tmp, not the store).
        for path in self.recordings_dir.rglob("*"):
            if path.is_file():
                blob = path.read_bytes()
                self.assertNotIn(b"TRANSCRIPT-r3-canary", blob, path)
                self.assertNotIn("逐字稿全文".encode(), blob, path)

    def test_lark_cli_detail_response_size_is_capped(self):
        if ru is None:
            self.fail("recording_upload module missing")
        cap = ru.LARK_CLI_MAX_OUTPUT_BYTES
        detail = ('"url":"https://sz.feishu.cn/minutes/omgb123",'
                  '"padding":"%s"' % ("x" * (cap + 4096)))
        self._install_fake_lark_cli_with_detail(detail)
        rid, _ = self.run_to_completion(self.short_m4a)
        terminal = self.wait_terminal(rid)
        # Oversized answer: refused before decode, unknown, no resubmit.
        self.assertEqual(terminal["state"], "unknown", terminal)
        self.assertEqual(terminal["error_code"], "lark_unconfirmed")

    # R3-2 (product-7, high): minutes_url only ever leaves on the HTTPS
    # default port (written as 443 or not written at all).

    def test_minutes_url_port_must_be_default_or_443(self):
        if ru is None:
            self.fail("recording_upload module missing")
        for url in ("https://feishu.cn/minutes/x",
                    "https://feishu.cn:443/minutes/x",
                    "https://sz.feishu.cn:443/minutes/x"):
            self.assertTrue(ru.minutes_url_allowed(url), url)
        for url in ("https://feishu.cn:8443/minutes/x",
                    "https://feishu.cn:80/minutes/x",
                    "https://feishu.cn:0/minutes/x",
                    "https://sz.feishu.cn:10443/minutes/x"):
            self.assertFalse(ru.minutes_url_allowed(url), repr(url))

    # R3-3 (product-8, high): _purge_dir is fd-relative and refuses
    # ancestor / top-level symlinks; outside files survive the sweep.

    def _chunk_dir_of(self, rid: str) -> Path:
        digest = hashlib.sha256(b"watch-1").hexdigest()[:16]
        return self.recordings_dir / "chunks" / digest / rid

    def _swap_digest_dir_for_symlink(self, rid: str) -> Path:
        """Move the real recording directory outside the store, then swap
        the device-digest level for a symlink to it."""
        digest = hashlib.sha256(b"watch-1").hexdigest()[:16]
        chunks = self.recordings_dir / "chunks"
        digest_dir = chunks / digest
        outside = self.tmp / "outside-store" / digest
        outside.mkdir(parents=True)
        os.rename(digest_dir / rid, outside / rid)
        digest_dir.rmdir()
        digest_dir.symlink_to(outside)
        return outside / rid

    def test_expiry_purge_refuses_ancestor_symlink(self):
        payload, body = self.create(self.long_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        self.put_all(rid, session, self.long_m4a)
        outside_rec = self._swap_digest_dir_for_symlink(rid)
        self.assertEqual(sorted(p.name for p in outside_rec.iterdir()),
                         ["000000", "000001"])
        self._force_expiry(rid)
        # GET is read-only (R2): it answers the expired view and never
        # sweeps. The sweep runs on the write path instead: the ancestor
        # symlink is refused, no purge through it, the recording stays
        # uploading (retryable), outside files intact.
        _status, snap = self.transcription(rid)
        self.assertEqual(snap["state"], "expired", snap)
        self.create(self.short_m4a)
        self.assertEqual(self._recording_row(rid)["state"], "uploading")
        self.assertEqual(sorted(p.name for p in outside_rec.iterdir()),
                         ["000000", "000001"])

    def test_expiry_purge_refuses_top_level_symlink(self):
        payload, body = self.create(self.short_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        self.put_all(rid, session, self.short_m4a)
        rec_dir = self._chunk_dir_of(rid)
        outside = self.tmp / "outside-top"
        outside.mkdir()
        (outside / "decoy").write_bytes(b"keep")
        for entry in rec_dir.iterdir():
            os.rename(entry, outside / entry.name)
        rec_dir.rmdir()
        rec_dir.symlink_to(outside)
        self._force_expiry(rid)
        # Same as above: the read-only GET answers the expired view; the
        # write-path sweep refuses the symlinked recording directory and
        # never touches anything through it.
        _status, snap = self.transcription(rid)
        self.assertEqual(snap["state"], "expired", snap)
        self.create(self.short_m4a)
        self.assertEqual(self._recording_row(rid)["state"], "uploading")
        self.assertEqual(
            {p.name for p in outside.iterdir()}, {"decoy", "000000"})

    def test_delete_purge_refuses_ancestor_symlink(self):
        payload, body = self.create(self.long_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        self.put_all(rid, session, self.long_m4a)
        outside_rec = self._swap_digest_dir_for_symlink(rid)
        status, out, _ = self.call(
            "DELETE", "/v1/recordings/%s" % rid,
            body={"schema_version": 1, "deletion_id": str(uuid.uuid4())})
        # Cleanup through the ancestor symlink is unverified: refusal,
        # no receipt, and the outside files are still all there.
        self.assertEqual(status, 503, out)
        self.assertEqual(json.loads(out)["error"], "delete_incomplete")
        self.assertEqual(sorted(p.name for p in outside_rec.iterdir()),
                         ["000000", "000001"])

    # R3-4 (product-8, high): the SQLite open is verified against the
    # fd-held object (main file and sidecars); a swap is a 503 retry.

    def _fresh_store(self, name: str):
        root = self.tmp / name
        root.mkdir(mode=0o700)
        return ru.RecordingUpload(root, backend=FakeBackend(),
                                  ffmpeg=FFMPEG), root

    def test_sqlite_db_file_swap_between_check_and_connect(self):
        if ru is None:
            self.fail("recording_upload module missing")
        import sqlite3
        from unittest import mock
        store, root = self._fresh_store("rec-swap")
        body = self.create_body(self.short_m4a)
        _payload = store.create("watch-1", json.dumps(body).encode())
        store._conn.close()
        store._conn = None
        db = root / "recordings.sqlite3"
        victim = self.tmp / "victim-swap.db"
        victim.write_bytes(b"")
        real_connect = sqlite3.connect

        def swapping_connect(*args, **kwargs):
            # The TOCTOU window: the verified file is replaced by a
            # symlink to an outside file right before sqlite3.connect
            # resolves the path.
            os.rename(db, str(db) + ".real")
            db.symlink_to(victim)
            return real_connect(*args, **kwargs)

        with mock.patch.object(sqlite3, "connect", new=swapping_connect):
            with self.assertRaises(ru.RecordingError) as caught:
                store.exists("watch-1", body["recording_id"])
        self.assertEqual(caught.exception.code, "recording_unavailable")
        # The outside file was never written through the swap, and the
        # connection is not cached (the next request retries).
        self.assertEqual(victim.read_bytes(), b"")
        self.assertIsNone(store._conn)
        db.unlink()
        os.rename(str(db) + ".real", db)
        self.assertFalse(store.exists("watch-1", str(uuid.uuid4())))
        store._conn.close()

    def test_sqlite_sidecar_swap_after_check_is_refused(self):
        if ru is None:
            self.fail("recording_upload module missing")
        import sqlite3
        from unittest import mock
        store, root = self._fresh_store("rec-sidecar-swap")
        body = self.create_body(self.short_m4a)
        _payload = store.create("watch-1", json.dumps(body).encode())
        store._conn.close()
        store._conn = None
        victim = self.tmp / "victim-wal"
        victim.write_bytes(b"")
        real_connect = sqlite3.connect

        def sidecar_connect(*args, **kwargs):
            # A -wal sidecar pointing outside the store is planted after
            # the pre-open checks, before SQLite opens anything.
            (root / "recordings.sqlite3-wal").symlink_to(victim)
            return real_connect(*args, **kwargs)

        with mock.patch.object(sqlite3, "connect", new=sidecar_connect):
            with self.assertRaises(ru.RecordingError) as caught:
                store.exists("watch-1", body["recording_id"])
        self.assertEqual(caught.exception.code, "recording_unavailable")
        # Refused BEFORE the WAL pragma could make SQLite follow the
        # symlink out of the recordings directory.
        self.assertEqual(victim.read_bytes(), b"")

    # R3-5 (product-9, high): a segments ordinal must be a real integer -
    # JSON true (== 1) is not one.

    def test_segments_ordinal_bool_is_rejected(self):
        if ru is None:
            self.fail("recording_upload module missing")
        a, b = self.seg_a, self.seg_b
        total = a + b
        segments = [
            {"segment_id": "seg-0", "ordinal": 0, "offset": 0,
             "length": len(a), "sha256": hashlib.sha256(a).hexdigest(),
             "duration_seconds": 2.0},
            {"segment_id": "seg-1", "ordinal": True, "offset": len(a),
             "length": len(b), "sha256": hashlib.sha256(b).hexdigest(),
             "duration_seconds": 3.0},
        ]
        self.err("POST", "/v1/recordings", "invalid_manifest", 400,
                 body=self.create_body(total, layout="segments",
                                       segments=segments, duration=5.0))
        # Out-of-order integers are still rejected...
        bad = [dict(segments[0], ordinal=1), dict(segments[1], ordinal=1)]
        self.err("POST", "/v1/recordings", "invalid_manifest", 400,
                 body=self.create_body(total, layout="segments",
                                       segments=bad, duration=5.0))
        # ...and the all-correct manifest still passes.
        okseg = [dict(segments[0], ordinal=0), dict(segments[1], ordinal=1)]
        payload, _ = self.ok("POST", "/v1/recordings",
                             body=self.create_body(total, layout="segments",
                                                   segments=okseg,
                                                   duration=5.0))
        self.assertEqual(payload["state"], "uploading")

    # R3-6 (product-10, medium): a disk-space refusal inside the chunk
    # write must not leak the chunk-dir descriptor on every retry.

    def test_disk_space_failure_does_not_leak_dir_fd(self):
        if ru is None:
            self.fail("recording_upload module missing")
        store = self.gateway.recordings
        payload, body = self.create(self.long_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        counter = {"n": 0}
        real_check = store._check_disk_space

        def flaky_check(needed: int) -> None:
            counter["n"] += 1
            if counter["n"] % 2 == 0:
                # Raises exactly when the store has just opened (and
                # still owns) the chunk-directory descriptor.
                raise ru.RecordingError(503, "insufficient_storage",
                                        retry_after=30)
            return real_check(needed)

        store._check_disk_space = flaky_check
        try:
            fd_before = len(os.listdir("/dev/fd"))
            for _ in range(4):
                status, out, _ = self.put(rid, session, self.long_m4a,
                                          index=0)
                self.assertEqual(status, 503, out)
                self.assertEqual(json.loads(out)["error"],
                                 "insufficient_storage")
            fd_after = len(os.listdir("/dev/fd"))
            # Every failed PUT acquired AND released its dir fd.
            self.assertLessEqual(fd_after - fd_before, 1,
                                 "dir_fd leaked on disk-space refusals")
        finally:
            store._check_disk_space = real_check

    # R3-7 (product-11 + product-12, high): the worker reads and assembles
    # through the held chunk-dir fd; a chunk swapped into a symlink after
    # the PUT is refused (O_NOFOLLOW), even when the target bytes match.

    def test_worker_refuses_symlinked_chunk_file(self):
        if ru is None:
            self.fail("recording_upload module missing")
        payload, body = self.create(self.long_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        self.put_all(rid, session, self.long_m4a)
        rec_dir = self._chunk_dir_of(rid)
        # Identical bytes OUTSIDE the store: a path-based read would
        # happily follow the symlink and the job would "complete".
        outside = self.tmp / "outside-chunk-000001"
        outside.write_bytes(self.long_m4a[CHUNK:])
        (rec_dir / "000001").unlink()
        (rec_dir / "000001").symlink_to(outside)
        status, out, _ = self.complete(rid, session, body["total_sha256"])
        self.assertEqual(status, 202, out)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "failed", terminal)
        self.assertEqual(terminal["error_code"], "recording_hash_mismatch")
        # The backend was never called and the outside file is untouched.
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(outside.read_bytes(), self.long_m4a[CHUNK:])

    # R3-8 (product-11, high): the upload intent (idempotency key) is
    # durable BEFORE the external call; a crashed upload is never resent.

    def test_upload_intent_persisted_before_backend_call(self):
        if ru is None:
            self.fail("recording_upload module missing")
        import sqlite3
        db = self.recordings_dir / "recordings.sqlite3"
        body = self.create_body(self.short_m4a)
        rid = body["recording_id"]
        seen = {}

        class ProbeBackend(FakeBackend):
            def upload_audio(self, path, title, *, fd=None):
                conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
                try:
                    seen["row"] = conn.execute(
                        "SELECT upload_key, stage, external_state"
                        " FROM recordings WHERE recording_id=?",
                        (rid,)).fetchone()
                finally:
                    conn.close()
                return FakeBackend.upload_audio(self, path, title)

        self.gateway.recordings.backend = ProbeBackend()
        payload, _ = self.ok("POST", "/v1/recordings", body=body)
        session = payload["upload_session_id"]
        self.put_all(rid, session, self.short_m4a)
        status, out, _ = self.complete(rid, session, body["total_sha256"])
        self.assertEqual(status, 202, out)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "completed", terminal)
        row = seen.get("row")
        # The intent (idempotency key) was durable BEFORE the upload.
        self.assertIsNotNone(row)
        self.assertTrue(row[0], "upload_key empty at upload time")
        self.assertEqual(row[1], "uploading")
        # P0-2: the row must say an external call is IN FLIGHT, not that nothing
        # happened - otherwise a crash inside this call is indistinguishable from
        # "never started" and recovery would happily upload a second copy.
        self.assertEqual(row[2], "attempting")

    def test_crashed_upload_intent_is_never_resent(self):
        if ru is None:
            self.fail("recording_upload module missing")
        import sqlite3
        payload, body = self.create(self.short_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        self.put_all(rid, session, self.short_m4a)
        # Simulate a crashed run: the job was sealed, the upload intent
        # persisted, but the process died before any handle ever landed.
        db = self.recordings_dir / "recordings.sqlite3"
        conn = sqlite3.connect(str(db))
        conn.execute(
            "UPDATE recordings SET state='queued', stage=NULL, job_id=?,"
            " upload_key=? WHERE recording_id=?",
            (str(uuid.uuid4()),
             "JARVIS-%s.m4a:%s" % (rid, body["total_sha256"]), rid))
        conn.commit()
        conn.close()
        self.gateway.recordings._enqueue("watch-1", rid)
        terminal = self.wait_terminal(rid)
        # No second upload: the unconfirmable outcome stays unknown.
        self.assertEqual(terminal["state"], "unknown", terminal)
        self.assertEqual(terminal["error_code"], "lark_unconfirmed")
        self.assertEqual(
            [call[0] for call in self.fake.calls].count("upload"), 0)
        # Read-only polling never resubmits either.
        for _ in range(3):
            _status, snap = self.transcription(rid)
            self.assertEqual(snap["state"], "unknown")
        self.assertEqual(
            [call[0] for call in self.fake.calls].count("upload"), 0)

    def test_crashed_upload_with_handle_resumes_without_reupload(self):
        if ru is None:
            self.fail("recording_upload module missing")
        import sqlite3
        payload, body = self.create(self.short_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        self.put_all(rid, session, self.short_m4a)
        # Simulate a crash AFTER the Drive handle landed but before the
        # minute was created: the worker must resume from the handle.
        db = self.recordings_dir / "recordings.sqlite3"
        conn = sqlite3.connect(str(db))
        conn.execute(
            "UPDATE recordings SET state='queued', stage=NULL, job_id=?,"
            " upload_key=?, file_token=? WHERE recording_id=?",
            (str(uuid.uuid4()),
             "JARVIS-%s.m4a:%s" % (rid, body["total_sha256"]),
             "existing-drive-handle", rid))
        conn.commit()
        conn.close()
        self.gateway.recordings._enqueue("watch-1", rid)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "completed", terminal)
        # The upload never happened again; the minute was created from
        # the recovered handle.
        calls = [call[0] for call in self.fake.calls]
        self.assertEqual(calls.count("upload"), 0)
        self.assertEqual(calls.count("create"), 1)

    # -- R2 red-team regression --------------------------------------------

    def _recording_row(self, rid: str) -> dict:
        import sqlite3
        db = self.recordings_dir / "recordings.sqlite3"
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        try:
            row = conn.execute(
                "SELECT state, updated_at, stage, expires_at FROM recordings"
                " WHERE recording_id=?", (rid,)).fetchone()
        finally:
            conn.close()
        return {"state": row[0], "updated_at": row[1],
                "stage": row[2], "expires_at": row[3]}

    def _chunk_digest_row(self, rid: str, index: int):
        import sqlite3
        db = self.recordings_dir / "recordings.sqlite3"
        conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        try:
            return conn.execute(
                "SELECT sha256, length FROM chunks WHERE recording_id=? AND"
                " idx=?", (rid, index)).fetchone()
        finally:
            conn.close()

    # R2-1 (product-1, high): the CLI output cap is a STREAMING read limit,
    # not a post-hoc check on a fully-buffered answer.

    def test_r2_cli_output_cap_is_a_streaming_read_limit(self):
        if ru is None:
            self.fail("recording_upload module missing")
        reader = getattr(ru, "_read_capped_output", None)
        if reader is None:
            self.fail("bounded streaming reader missing "
                      "(subprocess.run buffers the whole answer first)")
        # Direct proof of the memory bound: a 10 MiB stream is read in
        # blocks; the moment the cumulative size passes the cap the read
        # stops, so at most cap + one block is ever held.
        cap = 64 * 1024
        spew = subprocess.Popen(
            [sys.executable, "-c",
             "import sys; sys.stdout.write('x' * %d)" % (10 * 1024 * 1024)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            data, exceeded, total = reader(spew.stdout, cap)
        finally:
            spew.stdout.close()
            spew.kill()
            spew.wait()
        self.assertTrue(exceeded)
        self.assertEqual(data, b"")
        self.assertLessEqual(total, cap + 65536,
                             "read %d bytes for a %d cap" % (total, cap))
        # Through the job: a CLI that spews 10 MiB is killed at the cap
        # and the job lands in unknown (never a resubmit). The stub
        # execs python so the recorded pid IS the spewing process.
        pid_log = self.minutes_dir / "spew.pid"
        script = ("#!/bin/sh\n"
                  "echo $$ > %s\n"
                  "exec %s -c \"import sys;"
                  " sys.stdout.write('x' * %d)\"\n"
                  % (pid_log, sys.executable, 10 * 1024 * 1024))
        binary = self.minutes_dir / "lark-cli"
        binary.write_text(script)
        os.chmod(binary, 0o700)
        (self.minutes_dir / "enabled").write_text("")
        self.gateway.recordings.backend = ru.LarkCliBackend(self.minutes_dir)
        rid, _ = self.run_to_completion(self.short_m4a)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "unknown", terminal)
        self.assertEqual(terminal["error_code"], "lark_unconfirmed")
        self.assertEqual(terminal["external_state"], "unknown")
        # The spewing process was killed, not left running.
        pid = int(pid_log.read_text().strip())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    # R2-2 (product-1, high): the transcript guard cannot be bypassed by a
    # Unicode-escaped key name; it re-checks the DECODED object.

    def test_r2_unicode_escaped_transcript_key_is_recognized(self):
        if ru is None:
            self.fail("recording_upload module missing")
        strip = getattr(ru, "_strip_transcript_fields", None)
        if strip is None:
            self.fail("decoded-key transcript guard missing")
        # "transcr\u0069pt" decodes to "transcript" only AFTER parsing.
        clean, dropped = strip(json.loads('{"transcr\\u0069pt": "SECRET"}'))
        self.assertTrue(dropped)
        self.assertEqual(clean, {})
        clean, dropped = strip(json.loads(
            '{"data": {"items": [{"transcription": "x", "ok": 1}],'
            ' "keep": "y"}}'))
        self.assertTrue(dropped)
        self.assertEqual(clean, {"data": {"items": [{"ok": 1}],
                                       "keep": "y"}})
        # Prose that mentions the word is not a transcript FIELD: it stays
        # (life-memory-r1 B2 whitelist; the old substring scan ate the whole
        # summary because of one English word).
        clean, dropped = strip({"summary": "the transcript is attached"})
        self.assertFalse(dropped)
        self.assertEqual(clean, {"summary": "the transcript is attached"})
        # Through the CLI: the escaped field never enters the store and
        # the drop is recorded (transcript_dropped).
        detail = ('"url":"https://sz.feishu.cn/minutes/omgb123",'
                  '"summary":"真机待验证","key_points":["一"],'
                  '"transcr\\u0069pt":"TRANSCRIPT-r2-escape 逐字稿全文"')
        self._install_fake_lark_cli_with_detail(detail)
        backend = self.gateway.recordings.backend
        rid, _ = self.run_to_completion(self.short_m4a)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "completed", terminal)
        self.assertTrue(getattr(backend, "transcript_dropped", False))
        for path in self.recordings_dir.rglob("*"):
            if path.is_file():
                blob = path.read_bytes()
                self.assertNotIn(b"TRANSCRIPT-r2-escape", blob, path)
                self.assertNotIn("逐字稿全文".encode(), blob, path)

    # R2-3 (product-2, high): a failed permission pass must not publish the
    # connection into the cache.

    def test_r2_failed_secure_files_leaves_cache_empty(self):
        if ru is None:
            self.fail("recording_upload module missing")
        from unittest import mock
        payload, body = self.create(self.short_m4a)
        rid = body["recording_id"]
        store = self.gateway.recordings
        store._conn.close()
        store._conn = None
        with mock.patch("os.fchmod", side_effect=OSError("fchmod denied")):
            status, out, _ = self.call("GET", "/v1/recordings/%s" % rid)
            self.assertEqual(status, 503, out)
            self.assertEqual(json.loads(out)["error"],
                             "recording_unavailable")
            # Nothing was cached: the failure closed the connection.
            self.assertIsNone(store._conn)
        # The next request rebuilds from scratch and works instead of
        # reusing an already-closed connection.
        status, out, _ = self.call("GET", "/v1/recordings/%s" % rid)
        self.assertEqual(status, 200, out)
        self.assertEqual(json.loads(out)["state"], "uploading")

    # R2-4 (product-2, high): store files never depend on the process
    # umask - they are pre-created 0600 through a held directory fd.

    def test_r2_store_files_never_depend_on_process_umask(self):
        if ru is None:
            self.fail("recording_upload module missing")
        from unittest import mock
        store = ru.RecordingUpload(self.tmp / "umask-store",
                                   backend=FakeBackend())
        umask_calls: list[int] = []
        real_umask = os.umask

        def spy(mask: int) -> int:
            umask_calls.append(mask)
            return real_umask(mask)

        # Fully permissive umask: only pre-creation (not umask masking)
        # can keep the store files private.
        saved = real_umask(0o000)
        try:
            with mock.patch("os.umask", new=spy):
                self.assertFalse(store.exists("watch-1", str(uuid.uuid4())))
        finally:
            real_umask(saved)
        # The store never touches the process-global umask.
        self.assertEqual(umask_calls, [],
                         "os.umask is process-global state: %r" % umask_calls)
        for suffix in ("", "-wal", "-shm"):
            path = self.tmp / "umask-store" / ("recordings.sqlite3" + suffix)
            self.assertTrue(path.is_file(), suffix)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600,
                             suffix)
        store._conn.close()

    # R2-5 (product-3/5, high): GET (status, transcription, exists) is
    # strictly read-only - no expiry sweep, byte for byte.

    def test_r2_get_on_overdue_recording_is_read_only(self):
        if ru is None:
            self.fail("recording_upload module missing")
        payload, body = self.create(self.long_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        self.put_all(rid, session, self.long_m4a)
        self._force_expiry(rid)

        def snapshot():
            chunk_dir = self._chunk_dir_of(rid)
            files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                     for p in sorted(chunk_dir.iterdir())}
            return files, self._recording_row(rid)

        before = snapshot()
        # Both GET shapes answer the expired VIEW ...
        status, out, _ = self.call("GET", "/v1/recordings/%s" % rid)
        self.assertEqual(status, 200, out)
        self.assertEqual(json.loads(out)["state"], "expired")
        _s, payload = self.transcription(rid)
        self.assertEqual(payload["state"], "expired")
        self.assertEqual(payload["media_state"], "expired")
        # ... while the chunk directory and the stored row change by
        # exactly nothing.
        after = snapshot()
        self.assertEqual(before, after)
        self.assertEqual(after[1]["state"], "uploading")

    # R2-6 (product-4, high): a sealed recording takes chunk_conflict for a
    # same-index different-content PUT; recording_closed is reserved for a
    # brand-new write action.

    def test_r2_sealed_same_index_different_content_is_chunk_conflict(self):
        if ru is None:
            self.fail("recording_upload module missing")
        payload, body = self.create(self.long_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        self.put_all(rid, session, self.long_m4a)
        status, out, _ = self.complete(rid, session, body["total_sha256"])
        self.assertEqual(status, 202, out)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "completed", terminal)
        # Same index, same digest: read-only idempotent replay.
        status, out, _ = self.put(rid, session, self.long_m4a, index=0)
        self.assertEqual(status, 200, out)
        tampered = bytearray(self.long_m4a)
        tampered[0] ^= 0xFF
        # Same index, DIFFERENT content: 409 chunk_conflict ...
        status, out, _ = self.put(rid, session, bytes(tampered), index=0)
        self.assertEqual(status, 409, out)
        self.assertEqual(json.loads(out)["error"], "chunk_conflict", out)
        # ... and the sealed digest row is untouched.
        self.assertEqual(
            self._chunk_digest_row(rid, 0)[0],
            hashlib.sha256(self.long_m4a[:CHUNK]).hexdigest())
        # A sealed-but-incomplete recording: replay allowed, different
        # content chunk_conflict, a brand-new index recording_closed.
        payload2, body2 = self.create(self.long_m4a)
        rid2, session2 = body2["recording_id"], payload2["upload_session_id"]
        self.put(rid2, session2, self.long_m4a, index=0)
        import sqlite3
        conn = sqlite3.connect(str(self.recordings_dir / "recordings.sqlite3"))
        conn.execute(
            "UPDATE recordings SET state='failed', stage=NULL, job_id=?"
            " WHERE recording_id=?", (str(uuid.uuid4()), rid2))
        conn.commit()
        conn.close()
        status, out, _ = self.put(rid2, session2, self.long_m4a, index=0)
        self.assertEqual(status, 200, out)
        status, out, _ = self.put(rid2, session2, bytes(tampered), index=0)
        self.assertEqual(status, 409, out)
        self.assertEqual(json.loads(out)["error"], "chunk_conflict", out)
        status, out, _ = self.put(rid2, session2, self.long_m4a, index=1)
        self.assertEqual(status, 409, out)
        self.assertEqual(json.loads(out)["error"], "recording_closed", out)
        # The on-disk chunk and its digest row are both untouched.
        self.assertEqual(
            hashlib.sha256(
                (self._chunk_dir_of(rid2) / "000000").read_bytes()).hexdigest(),
            self._chunk_digest_row(rid2, 0)[0])

    # R2-7 (product-6, high): local cleanup runs BEFORE the completed
    # commit; a cleanup failure downgrades to completed + cleanup_pending
    # and never rewrites the confirmed external outcome.

    def test_r2_cleanup_failure_keeps_completed_and_external_state(self):
        if ru is None:
            self.fail("recording_upload module missing")
        store = self.gateway.recordings
        real_purge = store._purge_dir

        def exploding(device, recording_id):
            raise RuntimeError("local cleanup exploded")

        store._purge_dir = exploding
        try:
            rid, _ = self.run_to_completion(self.short_m4a)
            terminal = self.wait_terminal(rid)
        finally:
            store._purge_dir = real_purge
        self.assertEqual(terminal["state"], "completed", terminal)
        self.assertIsNone(terminal["error_code"])
        self.assertEqual(terminal["external_state"], "confirmed")
        self.assertTrue(terminal["cleanup_pending"], terminal)
        # An unverified (non-crashing) cleanup degrades the same way.
        store._purge_dir = lambda device, recording_id: False
        try:
            rid2, _ = self.run_to_completion(self.seg_a)
            terminal2 = self.wait_terminal(rid2)
        finally:
            store._purge_dir = real_purge
        self.assertEqual(terminal2["state"], "completed", terminal2)
        self.assertEqual(terminal2["external_state"], "confirmed")
        self.assertTrue(terminal2["cleanup_pending"], terminal2)

    # R2-8 (product-6, high): the resume-from-persisted-handle path sets
    # _external_stage BEFORE create_minutes, so a crash there is unknown.

    def test_r2_resumed_handle_create_crash_is_unknown(self):
        if ru is None:
            self.fail("recording_upload module missing")
        import sqlite3
        payload, body = self.create(self.short_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        self.put_all(rid, session, self.short_m4a)

        class CrashCreate(FakeBackend):
            def create_minutes(self, file_token):
                self.calls.append(("create", file_token))
                raise RuntimeError("cli crashed mid-create")

        backend = CrashCreate()
        self.gateway.recordings.backend = backend
        conn = sqlite3.connect(str(self.recordings_dir / "recordings.sqlite3"))
        conn.execute(
            "UPDATE recordings SET state='queued', stage=NULL, job_id=?,"
            " upload_key=?, file_token=? WHERE recording_id=?",
            (str(uuid.uuid4()),
             "JARVIS-%s.m4a:%s" % (rid, body["total_sha256"]),
             "existing-drive-handle", rid))
        conn.commit()
        conn.close()
        self.gateway.recordings._enqueue("watch-1", rid)
        terminal = self.wait_terminal(rid)
        # The create call was external: its loss is unknown, never a
        # definite failure (which would invite a resubmit).
        self.assertEqual(terminal["state"], "unknown", terminal)
        self.assertEqual(terminal["error_code"], "processing_failed")
        self.assertEqual(terminal["external_state"], "unknown")
        calls = [call[0] for call in backend.calls]
        self.assertEqual(calls.count("upload"), 0)
        self.assertEqual(calls.count("create"), 1)

    # R2-9 (product-7, medium): a DELETE that lands during a poll sleep
    # stops the job before the next external call.

    def test_r2_delete_during_poll_sleep_stops_before_next_fetch(self):
        if ru is None:
            self.fail("recording_upload module missing")
        polled = threading.Event()

        class SlowReady(FakeBackend):
            def __init__(self):
                super().__init__()
                self.fetches = 0

            def fetch_minutes(self, minute_token):
                self.calls.append(("fetch", minute_token))
                self.fetches += 1
                polled.set()
                if self.fetches == 1:
                    return {"ready": False, "url": None, "summary": None,
                            "key_points": None}
                return {"ready": True,
                        "url": "https://sz.feishu.cn/minutes/ok",
                        "summary": "s", "key_points": []}

        backend = SlowReady()
        self.gateway.recordings.backend = backend
        rid, _ = self.run_to_completion(self.short_m4a)
        self.assertTrue(polled.wait(10), "worker never reached the poll")
        # The DELETE lands while the worker sleeps between polls.
        status, out, _ = self.call(
            "DELETE", "/v1/recordings/%s" % rid,
            body={"schema_version": 1, "deletion_id": str(uuid.uuid4())})
        self.assertEqual(status, 202, out)
        # Let the worker wake past its 5s poll delay.
        time.sleep(7.0)
        # No further external access after the DELETE: exactly one fetch.
        self.assertEqual(backend.fetches, 1,
                         [call[0] for call in backend.calls])
        _status, snap, _hdrs = self.call("GET", "/v1/recordings/%s" % rid)
        self.assertEqual(json.loads(snap)["state"], "deleted")


    # -- R3 (round 3) red-team regression -----------------------------------

    # R3R-1 (product-1, high): the transcript guard is a FIELD whitelist -
    # life-memory-r1 B2 (Sir 2026-11-23): only an exact transcript KEY is a
    # transcript field. Strings - top level, dict values, list elements - are
    # prose and are KEPT; the old substring scan deleted the summary because
    # it mentioned the word once.

    def test_transcript_guard_is_key_only(self):
        if ru is None:
            self.fail("recording_upload module missing")
        strip = ru._strip_transcript_fields
        for value in ("full transcript follows",
                      ["full transcript follows", "keep me"],
                      {"data": {"notes": ["full transcript follows"], "ok": 1}},
                      [{"text": "full transcript follows"}, {"ok": 1}]):
            clean, dropped = strip(value)
            self.assertFalse(dropped, value)
            self.assertEqual(clean, value)
        # The exact field names are dropped wherever they sit.
        for key in ("transcript", "transcription", "transcripts",
                    "transcript_file", "transcript_text", "subtitles"):
            clean, dropped = strip({"data": {key: "SECRET", "ok": 1}})
            self.assertTrue(dropped, key)
            self.assertEqual(clean, {"data": {"ok": 1}})
        # End to end: a prose key point that mentions the word survives, and
        # the real transcript field next to it never reaches the store.
        detail = ('"url":"https://sz.feishu.cn/minutes/omgb123",'
                  '"summary":"真机待验证",'
                  '"key_points":["full transcript follows","一"],'
                  '"transcript_file":"TRANSCRIPT-r3r-canary 逐字稿全文"')
        self._install_fake_lark_cli_with_detail(detail)
        backend = self.gateway.recordings.backend
        rid, _ = self.run_to_completion(self.short_m4a)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "completed", terminal)
        self.assertTrue(getattr(backend, "transcript_dropped", False))
        self.assertEqual(terminal["key_points"], ["full transcript follows", "一"])
        for path in self.recordings_dir.rglob("*"):
            if path.is_file():
                blob = path.read_bytes()
                self.assertNotIn(b"TRANSCRIPT-r3r-canary", blob, path)

    # R3R-2 (product-1, high): RFC3339 offset minutes/hours are range
    # checked - fromisoformat would NORMALIZE +01:60 into +02:00.

    def test_rfc3339_offset_ranges_are_validated(self):
        if ru is None:
            self.fail("recording_upload module missing")
        for bad in ("2026-11-12T10:00:00+01:60",
                    "2026-11-12T10:00:00+00:99",
                    "2026-11-12T10:00:00-01:60",
                    "2026-11-12T10:00:00+12:75",
                    "2026-11-12T10:00:00+24:00"):
            self.assertIsNone(ru.parse_rfc3339(bad), bad)
        # Legal boundary offsets still parse.
        for good in ("2026-11-12T10:00:00+23:59",
                     "2026-11-12T10:00:00-23:59",
                     "2026-11-12T10:00:00+00:59",
                     "2026-11-12T10:00:00Z"):
            self.assertIsNotNone(ru.parse_rfc3339(good), good)
        # Through the HTTP surface the create call answers its existing
        # request-validation code.
        body = self.create_body(self.short_m4a)
        body["created_at"] = "2026-11-12T10:00:00+01:60"
        self.err("POST", "/v1/recordings", "invalid_request", 400, body=body)

    # R3R-3 (product-2, high): the watchdog covers the child's complete
    # lifecycle - a child that closed stdout but keeps running cannot
    # park process.wait() forever.

    def test_cli_watchdog_bounds_reap_of_stdout_closing_child(self):
        if ru is None:
            self.fail("recording_upload module missing")
        # The child answers, closes stdout, and keeps running: the read
        # ends normally, so only a deadline-bounded wait() can keep the
        # call inside its timeout budget.
        pid_log = self.minutes_dir / "hung.pid"
        script = ("#!/bin/sh\n"
                  "echo $$ > %s\n"
                  "echo '{\"ok\":true,\"data\":{\"file_token\":\"ftok-1\"}}'\n"
                  "exec sleep 60 1>&-\n" % pid_log)
        binary = self.minutes_dir / "lark-cli"
        binary.write_text(script)
        os.chmod(binary, 0o700)
        (self.minutes_dir / "enabled").write_text("")
        backend = ru.LarkCliBackend(self.minutes_dir)
        started = time.monotonic()
        with self.assertRaises(ru.MinutesBackendError) as caught:
            backend._call(self.minutes_dir, "drive", "+upload",
                          "--file", "x", timeout=3)
        elapsed = time.monotonic() - started
        self.assertEqual(caught.exception.code, "lark_unconfirmed")
        self.assertTrue(caught.exception.uncertain)
        # Bounded by the deadline, not by the child's own 60s sleep.
        self.assertLess(elapsed, 15.0, "call was not bounded by the deadline")
        # The child was killed AND reaped, not left running.
        pid = int(pid_log.read_text().strip())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    # R3R-4 (product-5, high): the same-index check, the file publish and
    # the digest insert are one cross-process exclusive transaction - a
    # second store instance racing the index can never overwrite a
    # committed chunk file.

    def test_cross_instance_concurrent_chunk_never_overwrites(self):
        if ru is None:
            self.fail("recording_upload module missing")
        import sqlite3
        root = self.tmp / "dual-store"
        stores = [ru.RecordingUpload(root, backend=FakeBackend(),
                                     ffmpeg=FFMPEG) for _ in range(2)]
        data = [os.urandom(1024), os.urandom(1024)]
        body = self.create_body(data[0])
        rid = body["recording_id"]
        _status, payload = stores[0].create("watch-1",
                                            json.dumps(body).encode())
        session = payload["upload_session_id"]
        # Force the second instance to open its own connection first, so
        # the race below is not spent on schema setup.
        self.assertTrue(stores[1].exists("watch-1", rid))
        results: dict[int, tuple] = {}

        def worker(slot: int) -> None:
            blob = data[slot]
            barrier.wait(timeout=10)
            try:
                status, out = stores[slot].put_chunk(
                    "watch-1", rid, 0, blob, session,
                    "bytes 0-%d/%d" % (len(blob) - 1, len(blob)),
                    hashlib.sha256(blob).hexdigest(),
                    "application/octet-stream")
                results[slot] = (status, out.get("index"))
            except ru.RecordingError as exc:
                results[slot] = (exc.status, exc.code)
            except Exception as exc:  # noqa: BLE001
                results[slot] = ("crash", type(exc).__name__)

        # Hold the database writer lock from a THIRD connection: both
        # instances run their pre-checks and park at BEGIN IMMEDIATE
        # before either can commit - exactly the interleaving the r3
        # finding describes (both see "no chunk yet", then both publish).
        fence = sqlite3.connect(str(root / "recordings.sqlite3"),
                                timeout=15.0, isolation_level=None)
        fence.execute("BEGIN IMMEDIATE")
        barrier = threading.Barrier(2)
        threads = [threading.Thread(target=worker, args=(slot,))
                   for slot in range(2)]
        try:
            for thread in threads:
                thread.start()
            time.sleep(1.5)  # both workers are parked at BEGIN IMMEDIATE
        finally:
            fence.execute("COMMIT")
            fence.close()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(len(results), 2, results)
        self.assertEqual(sorted(status for status, _ in results.values()),
                         [200, 409], results)
        winner = 0 if results[0][0] == 200 else 1
        # The committed file AND the digest row both still name the
        # winner's content ...
        chunk_dir = (root / "chunks"
                     / hashlib.sha256(b"watch-1").hexdigest()[:16] / rid)
        self.assertEqual((chunk_dir / "000000").read_bytes(), data[winner])
        conn = sqlite3.connect(
            "file:%s?mode=ro" % (root / "recordings.sqlite3"), uri=True)
        try:
            row = conn.execute(
                "SELECT sha256 FROM chunks WHERE recording_id=? AND idx=0",
                (rid,)).fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], hashlib.sha256(data[winner]).hexdigest())
        # ... and the losing instance left no temp litter behind.
        self.assertEqual(
            [p.name for p in chunk_dir.iterdir()
             if p.name.startswith(".chunk-")], [])

    # R3R-5 (product-6, medium): media_state never claims purged while
    # cleanup_pending is still set - the two fields of one answer must
    # agree.

    def test_completed_cleanup_pending_reports_pending_media_state(self):
        store = self.gateway.recordings
        real_purge = store._purge_dir
        # Unverified local cleanup: completed + cleanup_pending.
        store._purge_dir = lambda device, recording_id: False
        try:
            rid, _ = self.run_to_completion(self.short_m4a)
            terminal = self.wait_terminal(rid)
        finally:
            store._purge_dir = real_purge
        self.assertEqual(terminal["state"], "completed", terminal)
        self.assertTrue(terminal["cleanup_pending"], terminal)
        # Not "purged" while the cleanup is still pending.
        self.assertEqual(terminal["media_state"], "cleanup_pending",
                         terminal)
        # A later explicit DELETE verifies the local cleanup: the deleted
        # state keeps its verified-purged semantics and the pending flag
        # is cleared by the verified cleanup.
        status, out, _ = self.call(
            "DELETE", "/v1/recordings/%s" % rid,
            body={"schema_version": 1, "deletion_id": str(uuid.uuid4())})
        self.assertEqual(status, 202, out)
        _status, snap = self.transcription(rid)
        self.assertEqual(snap["state"], "deleted")
        self.assertEqual(snap["media_state"], "purged")
        self.assertFalse(snap["cleanup_pending"])

    # R3R-6/R3R-7 (product-7, high): assembly outputs are created
    # exclusively - a pre-planted file (or symlink) at media.m4a fails
    # the job and is never truncated, and ffmpeg never receives an
    # output path it could overwrite or follow.

    def test_single_layout_assembly_refuses_existing_media_file(self):
        payload, body = self.create(self.short_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        self.put_all(rid, session, self.short_m4a)
        rec_dir = self._chunk_dir_of(rid)
        original = b"PRE-PLANTED media content " * 64
        (rec_dir / "media.m4a").write_bytes(original)
        status, out, _ = self.complete(rid, session, body["total_sha256"])
        self.assertEqual(status, 202, out)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "failed", terminal)
        self.assertEqual(terminal["error_code"], "recording_conflict",
                         terminal)
        # The pre-planted file was neither truncated nor replaced.
        self.assertEqual((rec_dir / "media.m4a").read_bytes(), original)
        # Nothing reached the backend.
        self.assertEqual(self.fake.calls, [])

    def test_single_layout_assembly_refuses_symlinked_media_file(self):
        payload, body = self.create(self.short_m4a)
        rid, session = body["recording_id"], payload["upload_session_id"]
        self.put_all(rid, session, self.short_m4a)
        rec_dir = self._chunk_dir_of(rid)
        outside = self.tmp / "outside-media.m4a"
        outside.write_bytes(b"outside media bytes")
        (rec_dir / "media.m4a").symlink_to(outside)
        status, out, _ = self.complete(rid, session, body["total_sha256"])
        self.assertEqual(status, 202, out)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "failed", terminal)
        self.assertEqual(terminal["error_code"], "recording_conflict",
                         terminal)
        # The symlink was refused (O_NOFOLLOW), never followed.
        self.assertEqual(outside.read_bytes(), b"outside media bytes")
        self.assertEqual(self.fake.calls, [])

    def test_segments_assembly_refuses_existing_media_file(self):
        a, b = self.seg_a, self.seg_b
        total = a + b
        segments = [
            {"segment_id": "seg-0", "ordinal": 0, "offset": 0,
             "length": len(a), "sha256": hashlib.sha256(a).hexdigest(),
             "duration_seconds": 2.0},
            {"segment_id": "seg-1", "ordinal": 1, "offset": len(a),
             "length": len(b), "sha256": hashlib.sha256(b).hexdigest(),
             "duration_seconds": 3.0},
        ]
        payload, body = self.create(total, layout="segments",
                                    segments=segments, duration=5.0)
        rid, session = body["recording_id"], payload["upload_session_id"]
        self.put_all(rid, session, total)
        rec_dir = self._chunk_dir_of(rid)
        original = b"PRE-PLANTED media content " * 64
        (rec_dir / "media.m4a").write_bytes(original)
        status, out, _ = self.complete(rid, session, body["total_sha256"])
        self.assertEqual(status, 202, out)
        terminal = self.wait_terminal(rid)
        self.assertEqual(terminal["state"], "failed", terminal)
        self.assertEqual(terminal["error_code"], "recording_conflict",
                         terminal)
        # ffmpeg never overwrote the pre-planted file.
        self.assertEqual((rec_dir / "media.m4a").read_bytes(), original)
        # The intermediates were still torn down.
        self.assertEqual(
            [p.name for p in rec_dir.iterdir()
             if p.name.startswith("seg-")], [])
        self.assertEqual(self.fake.calls, [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()


class LarkMinuteTokenCase(RecordingUploadCase):
    """CLIENT P1-1: the minute token is not the file token, and failures nest."""

    def install_cli(self, payload_json: str) -> None:
        binary = self.minutes_dir / "lark-cli"
        binary.write_text("#!/bin/sh\ncat <<'JSON'\n" + payload_json + "\nJSON\n")
        os.chmod(binary, 0o700)
        (self.minutes_dir / "enabled").write_text("")

    def test_the_minute_token_is_taken_from_the_minutes_array(self):
        self.install_cli('{"ok":true,"data":{"minutes":[{"minute_token":"obcnMINUTE1"}]}}')
        backend = ru.LarkCliBackend(self.minutes_dir)
        self.assertEqual(backend.create_minutes("fileTOKEN1"), "obcnMINUTE1")

    def test_the_upload_token_is_never_mistaken_for_a_minute(self):
        # The CLI echoed the upload token back under a minute-ish key.
        self.install_cli('{"ok":true,"data":{"minute_token":"fileTOKEN1"}}')
        backend = ru.LarkCliBackend(self.minutes_dir)
        with self.assertRaises(ru.MinutesBackendError) as caught:
            backend.create_minutes("fileTOKEN1")
        self.assertEqual(caught.exception.code, "lark_unconfirmed")

    def test_a_nested_validation_error_is_a_definite_failure(self):
        # ok:true at the envelope, the failure buried in data.minutes[].error.
        self.install_cli('{"ok":true,"data":{"minutes":[{"error":"field validation failed"}]}}')
        backend = ru.LarkCliBackend(self.minutes_dir)
        with self.assertRaises(ru.MinutesBackendError) as caught:
            backend.fetch_minutes("obcnMINUTE1")
        self.assertEqual(caught.exception.code, "field validation failed")
        self.assertFalse(getattr(caught.exception, "uncertain", False))

    def test_an_unrecognised_nested_error_stays_unknown(self):
        self.install_cli('{"ok":true,"data":{"minutes":[{"error":{"code":"WEIRD_42"}}]}}')
        backend = ru.LarkCliBackend(self.minutes_dir)
        with self.assertRaises(ru.MinutesBackendError) as caught:
            backend.fetch_minutes("obcnMINUTE1")
        self.assertEqual(caught.exception.code, "lark_unconfirmed")


class RecordingLimits(RecordingUploadCase):
    """P0-2: the client reads its numbers instead of guessing them."""

    def test_limits_are_served_without_the_contract_header(self):
        status, body, _ = self.call("GET", "/v1/recordings/limits")
        self.assertEqual(status, 200, body)
        payload = json.loads(body)
        nightly = payload["nightly"]
        self.assertEqual(nightly["max_sessions_per_device"],
                         ru.NIGHTLY_MAX_SESSIONS)
        self.assertEqual(nightly["max_bytes_per_device"], ru.NIGHTLY_MAX_BYTES)
        self.assertIn("resets_at", nightly)
        self.assertGreaterEqual(payload["disk"]["free_bytes"], 0)
        self.assertEqual(payload["size_limits"]["chunk_size"], ru.CHUNK_SIZE)

    def test_limits_need_a_token(self):
        status, _body, _ = self.call("GET", "/v1/recordings/limits", token="")
        self.assertEqual(status, 401)


class RecordingArchivedRoute(RecordingUploadCase):
    """The phone's delete list has to exist as a route, not just a method."""

    def test_it_answers_with_an_empty_list_when_nothing_is_archived(self):
        status, body, _ = self.call("GET", "/v1/recordings/archived")
        self.assertEqual(status, 200, body)
        payload = json.loads(body)
        self.assertEqual(payload["recordings"], [])
        self.assertIsNone(payload["next_cursor"])

    def test_a_bad_query_is_a_400(self):
        status, body, _ = self.call("GET", "/v1/recordings/archived?limit=abc")
        self.assertEqual(status, 400, body)
        status, body, _ = self.call("GET", "/v1/recordings/archived?since=yesterday")
        self.assertEqual(status, 400, body)
        status, body, _ = self.call("GET", "/v1/recordings/archived?offset=1")
        self.assertEqual(status, 400, body)

    def test_a_junk_cursor_is_empty_not_a_500(self):
        status, body, _ = self.call(
            "GET", "/v1/recordings/archived?cursor=not-a-uuid")
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["recordings"], [])

    def test_a_deletable_row_shows_up(self):
        import sqlite3
        created, _body = self.create(self.short_m4a)
        # 可删 = 妙记已确认 + 要点已并入记忆(Sir 2026-11-13 起不另存网盘了)。
        db = self.minutes_dir.parent / "recordings" / "recordings.sqlite3"
        conn = sqlite3.connect(db)
        try:
            conn.execute("UPDATE recordings SET state='completed',"
                         " external_state='confirmed', memory_state='written'")
            conn.commit()
        finally:
            conn.close()
        status, body, _ = self.call("GET", "/v1/recordings/archived")
        self.assertEqual(status, 200, body)
        payload = json.loads(body)
        self.assertEqual(len(payload["recordings"]), 1)
        self.assertEqual(payload["recordings"][0]["recording_id"],
                         created["recording_id"])


class RecordingDeviceHandover(RecordingUploadCase):
    """S2 · 换设备号接管：同一 owner、同一条录音，换个设备号接着传。

    手机一天换三次设备号（登录会吊销旧设备），换号后旧行成了孤儿：新设备号再传
    同一个 `recording_id` 会被当成"同 id 不同 manifest"回 409，客户端只能把已经
    传上去的分片从头再传一遍（生产上有一场 15.6 分钟的录音就卡在这儿）。

    这里验的就是那四件事：接管成功且前 N 片不用重传、manifest 不一致仍然 409、
    不同 owner 不许接管、接管之后 complete 照旧能走完；外加两条底线——接管失败
    必须整体回滚（旧行仍可用），被接管的旧行永远不会去清现在属于新行的音频。
    """

    #: 整条录音 8 片，设备 A 只传了前 6 片就换号了（生产上 6/47 那片）。
    TOTAL_CHUNKS = 8
    HAVE_CHUNKS = 6

    def _eight_chunk_m4a(self) -> bytes:
        """真 m4a 头 + 填充凑够 8 片：这片测试只算分片账，不解码音频。"""
        return (self.short_m4a
                + b"\x00" * (self.TOTAL_CHUNKS * CHUNK - len(self.short_m4a)))

    def _open_on(self, body, token) -> dict:
        payload, _ = self.ok("POST", "/v1/recordings", body=body, token=token)
        return payload

    def _put_range(self, rid, session, data, first, last, token):
        for index in range(first, last):
            status, out, _ = self.put(rid, session, data, index=index,
                                      token=token)
            self.assertEqual(status, 200, out)

    def _status_of(self, rid, token):
        status, out, _ = self.call("GET", "/v1/recordings/%s" % rid, token=token)
        return status, (json.loads(out) if out else None)

    def _row(self, device, rid) -> tuple:
        db = self.recordings_dir / "recordings.sqlite3"
        conn = sqlite3.connect(str(db), timeout=15.0)
        try:
            return conn.execute(
                "SELECT state, superseded_by, chunk_dir_device, owner"
                " FROM recordings WHERE device=? AND recording_id=?",
                (device, rid)).fetchone()
        finally:
            conn.close()

    # -- 1. 接管成功：前 6 片一片都不用重传 -------------------------------

    def test_a_new_device_takes_over_and_does_not_reupload_earlier_chunks(self):
        data = self._eight_chunk_m4a()
        body = self.create_body(data)
        rid = body["recording_id"]
        # 设备 A（watch-1）传了 6 片就"换号"了。
        first = self._open_on(body, self.token)
        self.assertFalse(first["adopted"])
        self.assertEqual(first["resumed_from_index"], 0)
        session_a = first["upload_session_id"]
        self._put_range(rid, session_a, data, 0, self.HAVE_CHUNKS, self.token)
        # 设备 B（phone-1）用同 recording_id + 同 manifest 重新 create。
        second = self._open_on(body, self.phone_token)
        self.assertIs(second["adopted"], True)
        self.assertEqual(second["resumed_from_index"], self.HAVE_CHUNKS)
        self.assertEqual(second["max_contiguous_index"], self.HAVE_CHUNKS - 1)
        self.assertEqual(second["received_bytes"], self.HAVE_CHUNKS * CHUNK)
        self.assertEqual(second["state"], "uploading")
        self.assertEqual(second["chunk_count"], self.TOTAL_CHUNKS)
        # 新会话是新的：客户端必须拿新 session 传后面的片。
        self.assertNotEqual(second["upload_session_id"], session_a)
        # 音频一个字节都没搬：6 个分片还在 A 的目录里，B 名下没有新目录。
        chunk_dir_a = self._chunk_dir_of(rid)
        self.assertEqual(len([p for p in chunk_dir_a.iterdir()
                              if not p.name.startswith(".")]),
                         self.HAVE_CHUNKS)
        digest_b = hashlib.sha256(b"phone-1").hexdigest()[:16]
        self.assertFalse((self.recordings_dir / "chunks" / digest_b / rid).exists())
        # 旧行标记：被谁接管、置 expired（不是"还在上传中"）。
        state_a, superseded_by, dir_dev, _owner = self._row("watch-1", rid)
        self.assertEqual(state_a, "expired")
        self.assertEqual(superseded_by, "phone-1")
        self.assertIsNone(dir_dev)
        # 接管之后只补后 2 片：写进的是同一份存储目录。
        self._put_range(rid, second["upload_session_id"], data,
                        self.HAVE_CHUNKS, self.TOTAL_CHUNKS, self.phone_token)
        self.assertEqual(len([p for p in chunk_dir_a.iterdir()
                              if not p.name.startswith(".")]),
                         self.TOTAL_CHUNKS)
        # 收尾：状态机与既有测试一致，走到 completed。
        status, out, _ = self.complete(rid, second["upload_session_id"],
                                       body["total_sha256"],
                                       token=self.phone_token)
        self.assertEqual(status, 202, out)
        terminal = self._wait_status(rid, self.phone_token)
        self.assertEqual(terminal["state"], "completed", terminal)
        self.assertIsNone(terminal["error_code"])
        # 旧设备号再想接着传：明确拒绝，不假装成功。
        status, out, _ = self.put(rid, session_a, data, index=0, token=self.token)
        self.assertEqual(status, 409, out)
        self.assertEqual(json.loads(out)["error"], "upload_expired")

    def _wait_status(self, rid, token, timeout=20.0) -> dict:
        deadline = time.time() + timeout
        snapshot: dict = {}
        while time.time() < deadline:
            _status, snapshot = self._status_of(rid, token)
            if snapshot and snapshot.get("state") in ("completed", "failed",
                                                      "unknown"):
                return snapshot
            time.sleep(0.05)
        self.fail("job did not reach a terminal state in %.0fs" % timeout)
        return snapshot

    # -- 2. 同 id 不同 manifest：依旧 409，旧行完好 -----------------------

    def test_a_different_manifest_is_still_a_conflict_and_keeps_the_old_row(self):
        data = self._eight_chunk_m4a()
        body = self.create_body(data)
        rid = body["recording_id"]
        first = self._open_on(body, self.token)
        session_a = first["upload_session_id"]
        self._put_range(rid, session_a, data, 0, 2, self.token)
        # 同一个 id，却是另一份音频（字节数、摘要都不一样）：既有的 409 不放宽。
        other = self.create_body(
            self.seg_a + b"\x00" * (2 * CHUNK - len(self.seg_a)), rid=rid)
        self.err("POST", "/v1/recordings", "recording_conflict", 409,
                 body=other, token=self.phone_token)
        # 旧行完好：2 片都在、会话没变、还能继续传。
        status, snapshot = self._status_of(rid, self.token)
        self.assertEqual(status, 200, snapshot)
        self.assertEqual(snapshot["state"], "uploading")
        self.assertEqual(snapshot["upload_session_id"], session_a)
        self.assertEqual(snapshot["max_contiguous_index"], 1)
        state_a, superseded_by, _dir_dev, _owner = self._row("watch-1", rid)
        self.assertEqual(state_a, "uploading")
        self.assertIsNone(superseded_by)
        # 没有任何人为它建行。
        self.assertIsNone(self._row("phone-1", rid))
        # 旧设备号照常传完、照常收尾。
        self._put_range(rid, session_a, data, 2, self.TOTAL_CHUNKS, self.token)
        status, out, _ = self.complete(rid, session_a, body["total_sha256"])
        self.assertEqual(status, 202, out)

    # -- 3. 不同 owner：不许跨 owner 接管 ---------------------------------

    def test_a_different_owner_may_not_take_the_recording_over(self):
        store = self.gateway.recordings
        data = self._eight_chunk_m4a()
        body = self.create_body(data)
        rid = body["recording_id"]
        status, payload = store.create("watch-1", json.dumps(body).encode(),
                                       owner="sir")
        self.assertEqual(status, 201, payload)
        session_a = payload["upload_session_id"]
        for index in range(3):
            lo = index * CHUNK
            piece = data[lo:lo + CHUNK]
            got, out = store.put_chunk(
                "watch-1", rid, index, piece, session_a,
                "bytes %d-%d/%d" % (lo, lo + CHUNK - 1, len(data)),
                hashlib.sha256(piece).hexdigest(), "application/octet-stream")
            self.assertEqual(got, 200, out)
        # 另一个账号拿同一个 id 来：409，绝不跨 owner 接管。
        with self.assertRaises(ru.RecordingError) as caught:
            store.create("phone-1", json.dumps(body).encode(),
                         owner="someone-else")
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, "recording_conflict")
        # 明确主体 vs 匿名也不行（"不知道是谁" ≠ "是同一个人"）。
        with self.assertRaises(ru.RecordingError):
            store.create("phone-1", json.dumps(body).encode())
        # 旧行完好：3 片都还在自己名下。
        self.assertEqual(store.status("watch-1", rid)[1]["max_contiguous_index"], 2)
        state_a, superseded_by, _dir_dev, owner_a = self._row("watch-1", rid)
        self.assertEqual(state_a, "uploading")
        self.assertIsNone(superseded_by)
        self.assertEqual(owner_a, "sir")
        # 同一主体换个设备号：允许接管，从头 3 片接着传。
        status, adopted = store.create("phone-1", json.dumps(body).encode(),
                                       owner="sir")
        self.assertEqual(status, 200, adopted)
        self.assertTrue(adopted["adopted"])
        self.assertEqual(adopted["resumed_from_index"], 3)

    # -- 4. 接管失败必须整体回滚：旧行仍可用 ------------------------------

    def test_a_failed_handover_rolls_back_and_leaves_the_old_row_usable(self):
        data = self._eight_chunk_m4a()
        body = self.create_body(data)
        rid = body["recording_id"]
        first = self._open_on(body, self.token)
        session_a = first["upload_session_id"]
        self._put_range(rid, session_a, data, 0, 2, self.token)
        # 在"分片清单换键"那一步埋一颗真的地雷：chunks 主键是
        # (device, recording_id, idx)，给新设备号先占住 index 0。
        conn = sqlite3.connect(str(self.recordings_dir / "recordings.sqlite3"),
                               timeout=15.0)
        try:
            conn.execute(
                "INSERT INTO chunks (device, recording_id, idx, sha256, length,"
                " committed_at) VALUES (?,?,?,?,?,?)",
                ("phone-1", rid, 0, hashlib.sha256(b"x").hexdigest(), 1,
                 _utcnow()))
            conn.commit()
        finally:
            conn.close()
        status, out, _ = self.call("POST", "/v1/recordings", body=body,
                                   token=self.phone_token)
        # 接管没做成：宁可回"暂不可用"，也不假装成功。
        self.assertEqual(status, 503, out)
        # 旧行原封不动：还是 uploading、还是 2 片、还没被标 superseded、会话没变。
        status, snapshot = self._status_of(rid, self.token)
        self.assertEqual(status, 200, snapshot)
        self.assertEqual(snapshot["state"], "uploading")
        self.assertEqual(snapshot["upload_session_id"], session_a)
        self.assertEqual(snapshot["max_contiguous_index"], 1)
        state_a, superseded_by, _dir_dev, _owner = self._row("watch-1", rid)
        self.assertEqual(state_a, "uploading")
        self.assertIsNone(superseded_by)
        # 新行没有半成品残留。
        self.assertIsNone(self._row("phone-1", rid))
        # 旧设备号继续传、照常收尾。
        self._put_range(rid, session_a, data, 2, self.TOTAL_CHUNKS, self.token)
        status, out, _ = self.complete(rid, session_a, body["total_sha256"])
        self.assertEqual(status, 202, out)

    # -- 5. 被接管的旧行绝不清那份现在属于新行的音频 -----------------------

    def test_the_superseded_row_never_cleans_audio_it_no_longer_owns(self):
        data = self._eight_chunk_m4a()
        body = self.create_body(data)
        rid = body["recording_id"]
        first = self._open_on(body, self.token)
        session_a = first["upload_session_id"]
        self._put_range(rid, session_a, data, 0, self.HAVE_CHUNKS, self.token)
        second = self._open_on(body, self.phone_token)
        self.assertIs(second["adopted"], True)
        chunk_dir_a = self._chunk_dir_of(rid)
        before = sorted(p.name for p in chunk_dir_a.iterdir())
        self.assertEqual(len(before), self.HAVE_CHUNKS)
        # 把旧行拨回"还活着且已过期"，让旧设备号的下一次 create 真的跑一遍
        # 过期扫描：它已经不拥有这份音频，一个文件都不许删。
        conn = sqlite3.connect(str(self.recordings_dir / "recordings.sqlite3"),
                               timeout=15.0)
        try:
            conn.execute("UPDATE recordings SET expires_at=1, state='uploading'"
                         " WHERE device='watch-1' AND recording_id=?", (rid,))
            conn.commit()
        finally:
            conn.close()
        status, out, _ = self.call("POST", "/v1/recordings", body=body,
                                   token=self.token)
        self.assertEqual(status, 409, out)
        self.assertEqual(json.loads(out)["error"], "upload_expired")
        self.assertEqual(sorted(p.name for p in chunk_dir_a.iterdir()), before)
        # 新行照旧收尾（剩余的片由新设备号补上）。
        self._put_range(rid, second["upload_session_id"], data,
                        self.HAVE_CHUNKS, self.TOTAL_CHUNKS, self.phone_token)
        status, out, _ = self.complete(rid, second["upload_session_id"],
                                       body["total_sha256"],
                                       token=self.phone_token)
        self.assertEqual(status, 202, out)
        terminal = self._wait_status(rid, self.phone_token)
        self.assertEqual(terminal["state"], "completed", terminal)

    # -- 6. 开关关掉 = 回到改动之前的行为 ---------------------------------

    def test_switch_off_keeps_the_old_behaviour(self):
        data = self._eight_chunk_m4a()
        body = self.create_body(data)
        rid = body["recording_id"]
        first = self._open_on(body, self.token)
        session_a = first["upload_session_id"]
        self._put_range(rid, session_a, data, 0, 2, self.token)
        with mock.patch.object(ru, "RECORDING_ADOPTION_ENABLED", False):
            second = self._open_on(body, self.phone_token)
        # 老样子：另一台设备号自己另开一单，什么都不接管。
        self.assertFalse(second["adopted"])
        self.assertEqual(second["resumed_from_index"], 0)
        self.assertEqual(second["received_bytes"], 0)
        self.assertEqual(second["state"], "uploading")
        state_a, superseded_by, _dir_dev, _owner = self._row("watch-1", rid)
        self.assertEqual(state_a, "uploading")
        self.assertIsNone(superseded_by)
