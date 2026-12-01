"""Real list/detail projection through the watch gateway; no model calls."""
import json
from pathlib import Path
import tempfile
import threading

import pytest

import watch_gateway as wg
import web_server as web
from test_chat_launcher import config


@pytest.fixture
def task_gateway():
    with tempfile.TemporaryDirectory() as directory:
        root = web.launcher.prepare_root(Path(directory) / "data")
        upstream = web.DevServer(0, config(8000), "FAKE-test", root, 8000)
        # The gateway intentionally pins the private upstream Host/Origin to 8767.
        upstream.authority = "127.0.0.1:8767"
        upstream.origin = "http://127.0.0.1:8767"
        worker = threading.Thread(target=upstream.serve_forever, daemon=True)
        worker.start()
        gateway = wg.Gateway(devices=wg.DeviceStore(str(Path(directory) / "devices.json")),
                             pairs=wg.PairCodes(str(Path(directory) / "pairs")),
                             upstream=f"127.0.0.1:{upstream.server_port}")
        server = wg.make_server(gateway, "127.0.0.1:0")
        token = "test-review-pending-token"
        gateway.devices.add_device(device_id="watch-review", name="test", kind="watch", token=token)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield web.task_workers.open_ledger(root), server.server_address[1], token
        finally:
            server.shutdown()
            server.server_close()
            thread.join(3)
            upstream.stop(timeout=3)
            worker.join(3)


def get(port, token, path):
    import http.client
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", path, headers={"Authorization": "Bearer " + token})
        response = connection.getresponse()
        body = response.read()
        assert response.status == 200, body
        return json.loads(body)
    finally:
        connection.close()


def test_review_pending_list_and_detail_are_projected_from_current_checkpoint(task_gateway):
    ledger, port, token = task_gateway
    tid = web.task_workers.submit(ledger, "msg", "review fixture", "web")
    ledger.start_attempt(tid, "review-attempt")
    task = ledger.get(tid)
    with ledger.transaction() as db:
        db.execute("UPDATE task_attempts SET state='completed' WHERE attempt_id='review-attempt'")
    ledger.event(tid, task.revision, "review_pending", {
        "attempt_id": "review-attempt", "result": {
            "attempt_id": "review-attempt", "revision": task.revision, "text": "private unapproved result"}})
    rows = get(port, token, "/v1/tasks?status=active")["tasks"]
    assert len(rows) == 1
    view = rows[0]
    assert set(view) == {"task_id", "title", "state", "created_at", "updated_at",
                         "phase", "review_pending", "status_label"}
    assert view["state"] == "running"  # no schema/state migration
    assert view["phase"] == "reviewing"
    assert view["review_pending"] is True
    assert view["status_label"] == "已执行，审查中"
    assert "private" not in json.dumps(view)
    assert get(port, token, "/v1/tasks?status=done")["tasks"] == []
    detail = get(port, token, "/v1/tasks/" + tid)
    assert detail["phase"] == "reviewing"
    assert detail["review_pending"] is True
    assert detail["status_label"] == "已执行，审查中"
    assert detail["result"] is None

    # Invalidated checkpoint must not leave a misleading review badge.
    with ledger.transaction() as db:
        db.execute("UPDATE task_attempts SET state='unknown' WHERE attempt_id='review-attempt'")
    ordinary = get(port, token, "/v1/tasks?status=active")["tasks"][0]
    assert (ordinary["phase"], ordinary["review_pending"], ordinary["status_label"]) == ("running", False, "running")
    with ledger.transaction() as db:
        db.execute("UPDATE task_attempts SET state='completed' WHERE attempt_id='review-attempt'")
        db.execute("UPDATE tasks SET state='cancelled' WHERE task_id=?", (tid,))
    terminal = get(port, token, "/v1/tasks?status=done")["tasks"][0]
    assert (terminal["phase"], terminal["review_pending"], terminal["status_label"]) == ("cancelled", False, "cancelled")
