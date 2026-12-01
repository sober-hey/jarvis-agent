"""Sir answers a paused background task with one mail line, nothing else counts.

A task that stops at the execution gate queues one mail telling Sir the number;
only a reply from Sir's registered address carrying a single-use mail_bridge
credential, and only a complete single-line command, may 放行 / 重做 / 取消 that number.
Every key, state file and socket target below is a disposable fixture.
"""
from __future__ import annotations

import copy
import json
import os
import re
from email import message_from_bytes, policy
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

import pytest

import k1_approval_bridge as bridge
import mail_bridge as mail
import product_config
import task_api as task
import tool_policy
from evidence_support import private_scratch_base
from tool_router import ToolRouter

SIR = "sir@example.invalid"
CFG = {"MAIL_FROM": "jarvis@example.invalid", "MAIL_TO": SIR}


@pytest.fixture
def rig(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    source = root / "input.txt"
    source.write_text("task source material")
    source.chmod(0o600)
    config = tmp_path / "config.json"
    product_config.write_config(
        config,
        {
            "model": "mock-planner",
            "provider": "custom",
            "base_url": "https://example.invalid/v1",
            "api_mode": "chat_completions",
            "context_length": 256000,
            "reasoning_effort": "low",
        },
    )
    key = tmp_path / "api.key"
    key.write_text("FAKE-private-task-key")
    key.chmod(0o600)
    monkeypatch.setenv("JARVIS_SIR_EMAIL", SIR)
    monkeypatch.setenv("JARVIS_HOME", str(root))
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path / "loop-data"))
    monkeypatch.setenv("JARVIS_REDTEAM_RECEIPT_KEY", str(tmp_path / "receipt.key"))
    monkeypatch.delenv("JARVIS_SIR_CONFIRM_MAIL", raising=False)
    monkeypatch.setattr(mail, "STATE", tmp_path / "mail-state.json")
    monkeypatch.setattr(mail, "task_pending", lambda entry: False)
    policy = tool_policy.ToolPolicy.for_data_root(root)  # 默认 ask 策略：写文件先停下
    router = ToolRouter(
        allowed_roots=[workspace], data_root=root, repo_root=workspace, policy=policy
    )
    return SimpleNamespace(
        tmp=tmp_path, root=root, workspace=workspace, input=source,
        config=config, key=key, router=router, policy=policy,
    )


def submit(rig, steps=None, request_key="sir-confirm"):
    target = rig.workspace / "written.txt"
    steps = steps or [
        {"tool": "write_file", "args": {"path": str(target), "content": "executed once"}}
    ]
    result = task.submit(
        config_path=rig.config,
        data_dir=rig.root,
        input_path=rig.input,
        instruction=json.dumps({"steps": steps}),
        key_file=rig.key,
        router=rig.router,
        request_key=request_key,
    )
    assert result["status"] == "awaiting_execution_approval", result
    return result, target


def outbox(rig):
    folder = rig.tmp / "loop-data" / "outbox"
    return sorted(folder.glob("*.eml")) if folder.is_dir() else []


def signed_mail(monkeypatch, text, *, sender=SIR, message_id=None, uid=7):
    """Push one mail through the real ingress: From whitelist + single-use proof.

    One credential per delivery (from + Message-ID + uid), so each mail needs its
    own uid/message-id to be a *new* human reply rather than a replay.
    """
    msg = EmailMessage()
    msg["From"] = sender
    msg["Subject"] = "confirm"
    msg["Message-ID"] = message_id or f"<confirm-{uid}@example.invalid>"
    msg.set_content(text)
    monkeypatch.setattr(mail, "fetch_new", lambda *_: [{"uid": uid, "from": sender, "msg": msg}])
    payloads = []
    mail.inbound(
        CFG,
        {"uidvalidity": "1"},
        sender=lambda *_: None,
        call=lambda payload: payloads.append(payload) or {"reply": "received"},
    )
    return payloads[0]


def confirm(payload, *, uid=None, data_root=None):
    return bridge.sir_confirm_for_email(
        payload, peer_uid=os.geteuid() if uid is None else uid, data_root=data_root
    )


def test_pause_queues_one_mail_naming_the_number(rig):
    result, target = submit(rig)
    approval_id = result["pending_execution_approval"]["approval_id"]
    (draft,) = outbox(rig)
    body = message_from_bytes(draft.read_bytes(), policy=policy.default).get_content()
    assert draft.name == f"sir-confirm-{approval_id}.eml"
    assert re.search(rf"^编号: {approval_id}$", body, re.M)
    assert re.search(rf"^  放行 {approval_id}$", body, re.M)
    assert re.search(rf"^  重做 {approval_id}$", body, re.M)
    assert re.search(rf"^  取消 {approval_id}$", body, re.M)
    assert "FAKE-private-task-key" not in body  # a notice never carries a credential
    assert not target.exists()
    # Re-running the paused request is not a new ask: still one mail, same number.
    again, _ = submit(rig)
    assert again["pending_execution_approval"]["approval_id"] == approval_id
    assert [p.name for p in outbox(rig)] == [draft.name]


def test_command_verbs_are_the_same_in_both_layers():
    # task_api writes the body, the bridge parses the reply; one drift = an
    # unusable mail. Kept as two literals to avoid an import cycle, tied here.
    assert task.CONFIRM_VERBS == bridge.CONFIRM_PREFIXES
    assert bridge.CONFIRM_COMMANDS == {"放行": "release", "重做": "redo", "取消": "cancel"}
    assert "解除审查" not in bridge.CONFIRM_PREFIXES
    assert "解除审查" in bridge.MAIL_COMMANDS


def test_mail_switch_off_or_no_address_queues_nothing(rig, monkeypatch):
    monkeypatch.setenv("JARVIS_SIR_CONFIRM_MAIL", "off")
    submit(rig)
    assert outbox(rig) == []
    monkeypatch.delenv("JARVIS_SIR_CONFIRM_MAIL")
    monkeypatch.delenv("JARVIS_SIR_EMAIL")
    submit(rig, request_key="second-quiet-pause")
    assert outbox(rig) == []


def test_release_executes_once_and_the_task_adopts_the_result(rig, monkeypatch):
    result, target = submit(rig)
    approval_id = result["pending_execution_approval"]["approval_id"]
    payload = signed_mail(monkeypatch, f"放行 {approval_id}")
    reply = confirm(payload)
    assert "已放行 " + approval_id in reply["reply"], reply
    assert target.read_text() == "executed once"
    record = rig.policy.get(approval_id)
    assert record["state"] == "executed"
    assert record["decision"]["decided_by"] == "email"
    # The same mail replayed is refused: the credential was consumed at the first try.
    assert confirm(copy.deepcopy(payload))["error"] == "sir_confirm_forbidden"
    assert confirm(signed_mail(monkeypatch, f"放行 {approval_id}", uid=8))["error"] == (
        "approval_not_pending"
    )
    # Adopting a stored outcome never re-runs the effect.
    target.write_text("touched after approval")
    resumed = task.submit(
        config_path=rig.config,
        data_dir=rig.root,
        input_path=rig.input,
        instruction=json.dumps({"steps": [{"tool": "write_file", "args": {
            "path": str(target), "content": "executed once"}}]}),
        key_file=rig.key,
        router=rig.router,
        request_key="sir-confirm",
    )
    assert resumed["status"] in {"awaiting_approval", "completed"}, resumed
    assert target.read_text() == "touched after approval"


def test_redo_voids_the_number_and_the_next_run_asks_again(rig, monkeypatch):
    result, target = submit(rig)
    first = result["pending_execution_approval"]["approval_id"]
    payload = signed_mail(monkeypatch, f"重做 {first}")
    reply = confirm(payload)
    assert "已作废 " + first in reply["reply"], reply
    assert rig.policy.get(first)["state"] == "rejected"
    assert rig.policy.get(first)["decision"]["decided_by"] == "email"
    assert not target.exists()
    paused = task.query(rig.root, result["task_id"])
    assert paused["status"] == "awaiting_execution_approval"
    assert "pending_execution_approval" not in paused
    # Nothing ran, so the next pass asks again under a new number and mails again.
    again, _ = submit(rig)
    second = again["pending_execution_approval"]["approval_id"]
    assert second != first
    assert rig.policy.get(second)["state"] == "pending"
    assert not target.exists()
    assert len(outbox(rig)) == 2


def test_cancel_stops_the_task_and_never_executes(rig, monkeypatch):
    result, target = submit(rig)
    approval_id = result["pending_execution_approval"]["approval_id"]
    reply = confirm(signed_mail(monkeypatch, f"取消 {approval_id}"))
    assert "已作废 " + approval_id in reply["reply"], reply
    assert "已标记取消" in reply["reply"]
    assert rig.policy.get(approval_id)["state"] == "rejected"
    assert not target.exists()
    stopped = task.submit(
        config_path=rig.config,
        data_dir=rig.root,
        input_path=rig.input,
        instruction=json.dumps({"steps": [{"tool": "write_file", "args": {
            "path": str(target), "content": "executed once"}}]}),
        key_file=rig.key,
        router=rig.router,
        request_key="sir-confirm",
    )
    assert stopped["cancel_requested"] is True
    assert stopped["status"] == "awaiting_execution_approval"  # 取消只挡新动作，不伪造终态
    assert not target.exists()


def test_only_sir_registered_address_with_a_fresh_proof_on_email_can_answer(rig, monkeypatch):
    result, target = submit(rig)
    approval_id = result["pending_execution_approval"]["approval_id"]
    good = signed_mail(monkeypatch, f"放行 {approval_id}")

    forged = dict(good, review_mail_credential={"signature": "0" * 64, "nonce": "a" * 32})
    unsigned = {k: v for k, v in good.items() if k != "review_mail_credential"}
    attempts = [
        forged,
        unsigned,
        dict(good, channel="web"),
        dict(good, **{"from": "someone@example.invalid"}),
    ]
    for attempt in attempts:
        assert confirm(copy.deepcopy(attempt))["error"] == "sir_confirm_forbidden"
    assert confirm(copy.deepcopy(good), uid=os.geteuid() + 1)["error"] == "sir_confirm_forbidden"
    assert rig.policy.get(approval_id)["state"] == "pending"
    assert not target.exists()


def test_only_one_clean_line_is_a_command(rig, monkeypatch):
    result, target = submit(rig)
    approval_id = result["pending_execution_approval"]["approval_id"]
    other = "apr-" + "0" * 32
    for uid, text in enumerate((
        f"放行 {approval_id}\n放行 {other}",  # two numbers: never authorize
        f"放行 {approval_id}\n引用原文：放行 {approval_id}",
        f"放行 {approval_id} 谢谢",
        f"我觉得可以放行 {approval_id}",
    ), start=100):
        # Ingress only signs complete single-line commands. Multiline, quoted
        # and padded replies stay ordinary chat, not invalid bridge commands.
        payload = signed_mail(monkeypatch, text, uid=uid)
        assert "review_mail_credential" not in payload, (text, payload)
        assert confirm(payload) is None, text
        assert rig.policy.get(approval_id)["state"] == "pending"
        assert not target.exists()


def test_unknown_number_changes_nothing(rig, monkeypatch):
    submit(rig)
    missing = "apr-" + "f" * 32
    for verb in ("放行", "重做", "取消"):
        reply = confirm(signed_mail(monkeypatch, f"{verb} {missing}", uid=len(verb) + ord(verb[0])))
        assert reply["error"] == "unknown_approval", (verb, reply)
    assert len(outbox(rig)) == 1


def test_socket_ingress_handles_the_confirmation_without_a_model(rig, monkeypatch):
    from jarvis_socket import JarvisSocketServer

    result, target = submit(rig)
    approval_id = result["pending_execution_approval"]["approval_id"]
    payload = signed_mail(monkeypatch, f"放行 {approval_id}")
    server = JarvisSocketServer(
        db_path=rig.tmp / "mind.db",
        inbox_path=rig.tmp / "daemon.db",
        socket_path=rig.tmp / "jarvis.sock",
    )
    answer = server.handle_request(payload, peer_uid=os.geteuid())
    assert "已放行 " + approval_id in answer["reply"], answer
    assert target.read_text() == "executed once"
