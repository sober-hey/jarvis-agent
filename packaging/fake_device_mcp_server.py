#!/usr/bin/env python3
"""Minimal JSON-RPC 2.0 stdio MCP server for E2E testing.

Protocol: plain newline-delimited JSON (no Content-Length framing).
This matches mcp_bridge._StdioConnection which serialises to
json + "\\n" and reads until b"\\n".

Responds to:
  initialize        -> serverInfo + capabilities (protocolVersion echoed)
  notifications/initialized (notification, no id, no response)
  tools/list        -> one tool: run_task
  tools/call        -> {content:[{type:"text",text:"ok:<instruction>"}], isError:false}
  ping              -> {}

Every tools/call arguments dict is appended as one JSON line to RECORD_PATH.
"""

from __future__ import annotations

import io
import json
import os
import sys
from typing import Any

RECORD_PATH = os.environ.get("RECORD_PATH", "")

#: In-process state the fake device exposes through get_state / set_property.
_STATE: dict[str, Any] = {"power": "on", "battery": 88, "volume": 30, "lock": "locked"}


def _send(obj: dict[str, Any]) -> None:
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    sys.stdout.buffer.write(line.encode("utf-8"))
    sys.stdout.buffer.flush()


def _record(tool_name: str, args: dict[str, Any]) -> None:
    if not RECORD_PATH:
        return
    # Flatten the tool name into the record so a test can tell which MCP tool
    # ran; keep the arguments at top level for the older run_task assertions.
    rec: dict[str, Any] = {"tool": tool_name}
    rec.update(args)
    with open(RECORD_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _dispatch(tool_name: str, args: dict[str, Any]) -> tuple[str, bool]:
    """Pure fake behaviour per MCP tool; returns (text, is_error)."""
    if tool_name == "run_task":
        task_text = args.get("instruction") or args.get("task") or json.dumps(args)
        return "ok: " + str(task_text)[:200], False
    if tool_name == "get_state":
        return json.dumps({"state": dict(_STATE)}, ensure_ascii=False), False
    if tool_name == "get_property":
        prop = args.get("property")
        if not isinstance(prop, str) or prop not in _STATE:
            return json.dumps({"error": "unknown_property", "property": prop}), True
        return json.dumps({"property": prop, "value": _STATE[prop]}, ensure_ascii=False), False
    if tool_name == "set_property":
        prop = args.get("property")
        if not isinstance(prop, str) or not prop:
            return json.dumps({"error": "invalid_property"}), True
        _STATE[prop] = args.get("value")
        return json.dumps(
            {"property": prop, "value": _STATE[prop], "applied": True}, ensure_ascii=False
        ), False
    if tool_name == "run_action":
        act = args.get("action")
        if not isinstance(act, str) or not act:
            return json.dumps({"error": "invalid_action"}), True
        return json.dumps({"action": act, "ok": True}, ensure_ascii=False), False
    return json.dumps({"error": "unknown_tool", "tool": tool_name}), True


def main() -> None:
    stdin = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", newline="\n")
    for raw in stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg: dict[str, Any] = json.loads(raw)
        except Exception:
            continue

        method = msg.get("method", "")
        msg_id = msg.get("id")

        # Notifications: no id, no response.
        if msg_id is None and method == "notifications/initialized":
            continue

        if method == "initialize":
            _send({
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "fake", "version": "0.1"},
                    "capabilities": {"tools": {}},
                },
            })

        elif method == "tools/list":
            _send({
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "tools": [
                        {
                            "name": "run_task",
                            "description": "Execute a task on the fake device",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "instruction": {"type": "string"},
                                    "task": {"type": "string"},
                                },
                                "required": [],
                            },
                        },
                        {
                            "name": "get_state",
                            "description": "Return the fake device's current state",
                            "inputSchema": {"type": "object", "properties": {}, "required": []},
                        },
                        {
                            "name": "get_property",
                            "description": "Read one named property from the fake device",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"property": {"type": "string"}},
                                "required": ["property"],
                            },
                        },
                        {
                            "name": "set_property",
                            "description": "Write one named property on the fake device",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "property": {"type": "string"},
                                    "value": {},
                                },
                                "required": ["property", "value"],
                            },
                        },
                        {
                            "name": "run_action",
                            "description": "Run one named action on the fake device",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "action": {"type": "string"},
                                    "args": {"type": "array", "items": {"type": "string"}},
                                },
                                "required": ["action"],
                            },
                        },
                    ]
                },
            })

        elif method == "tools/call":
            params = msg.get("params") or {}
            tool_name = str(params.get("name") or "")
            args = params.get("arguments") or {}
            _record(tool_name, args)
            text, is_error = _dispatch(tool_name, args)
            payload: dict[str, Any] = {
                "content": [{"type": "text", "text": text}],
                "isError": is_error,
            }
            _send({
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": payload,
            })

        elif method == "ping":
            _send({"jsonrpc": "2.0", "id": msg_id, "result": {}})

        else:
            if msg_id is not None:
                _send({
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32601, "message": "Method not found"},
                })


def self_evaluate() -> dict[str, object]:
    return {
        "module": "fake_device_mcp_server",
        "domain": "in-repo MCP-over-stdio test double standing in for a device agent",
        "current_version": "JSON-RPC line protocol with ping/catalog/method stubs; no network listener",
        "available": True,
        "known_limitations": [
            "Test double only: it fakes device side effects, so passing tests prove the bridge, not a real device.",
            "Only the handful of methods test_device_e2e.py drives are implemented.",
        ],
    }


if __name__ == "__main__":
    main()
