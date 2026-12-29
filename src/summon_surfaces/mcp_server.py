"""Ultra-lean concurrent stdio MCP server over the 6-verb Core contract (< 2.5 KB wire)."""

from __future__ import annotations

import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from summon_core import __version__
from summon_core.contract import dispatch_verb
from summon_surfaces.guide import get_guide

# Compact schemas keep serialized wire tools/list strictly < 2,500 bytes.
TOOLS: list[dict[str, Any]] = [
    {
        "name": "summon_run",
        "description": "Run",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string"}, "cwd": {"type": "string"},
                "write": {"type": "boolean"}, "check": {"type": "string"},
                "cli": {"type": "string"}, "account": {"type": "string"},
                "model": {"type": "string"}, "effort": {"type": "string"},
                "exact_model": {"type": "boolean"}, "resumable": {"type": "boolean"},
                "live_steer": {"type": "boolean"}, "resume_ref": {"type": "string"},
                "due_min": {"type": "number"}, "all": {"type": "boolean"},
                "max": {"type": "integer"}, "full": {"type": "boolean"},
            },
            "required": ["cwd"],
        },
    },
    {
        "name": "summon_task",
        "description": "add|import|list|ack|requeue|stop|cancel|assign|hold|release|reply|accept|reconcile|due",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string"}, "cwd": {"type": "string"},
                "title": {"type": "string"}, "prompt": {"type": "string"},
                "write": {"type": "boolean"}, "check": {"type": "string"},
                "cli": {"type": "string"}, "account": {"type": "string"},
                "model": {"type": "string"}, "effort": {"type": "string"},
                "after": {"type": "array", "items": {"type": "integer"}},
                "resume": {"type": "string"}, "fresh": {"type": "boolean"}, "reason": {"type": "string"},
                "due_min": {"type": "number"}, "quota_brake": {"type": "boolean"},
                "substitute": {"type": "string"}, "approve_once": {"type": "boolean"},
                "requeue": {"type": "boolean"}, "confirm_dead": {"type": "boolean"}, "cancel": {"type": "boolean"},
            },
            "required": ["cwd"],
        },
    },
    {
        "name": "summon_send",
        "description": "Order",
        "inputSchema": {
            "type": "object",
            "properties": {"cwd": {"type": "string"}, "recipient": {"type": "integer"}, "body": {"type": "string"}, "now": {"type": "boolean"}},
            "required": ["cwd", "recipient", "body"],
        },
    },
    {
        "name": "summon_gate",
        "description": "Gate",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {"type": "string"}, "task": {"type": "integer"}, "check": {"type": "string"},
                "merge": {"type": "boolean"}, "target": {"type": "string"},
                "require_review": {"type": "boolean"}, "fault": {"type": "string"},
                "claim_id": {"type": "integer"},
            },
            "required": ["cwd"],
        },
    },
    {
        "name": "summon_capacity",
        "description": "Capacity",
        "inputSchema": {"type": "object", "properties": {"cwd": {"type": "string"}}},
    },
    {
        "name": "summon_status",
        "description": "Status",
        "inputSchema": {
            "type": "object",
            "properties": {"cwd": {"type": "string"}, "show": {"type": "integer"}, "events": {"type": "integer"}, "since": {"type": "integer"}, "full": {"type": "boolean"}},
        },
    },
    {
        "name": "summon_guide",
        "description": "Guide",
        "inputSchema": {"type": "object", "properties": {"topic": {"type": "string"}}},
    },
]


def serialize_rpc(resp: dict[str, Any]) -> str:
    """Compact wire serializer used by BOTH serve_stdio() and ci_gates.py."""
    return json.dumps(resp, separators=(",", ":"))


def handle_rpc(msg: Any) -> dict[str, Any] | None:
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    is_notification = "id" not in msg
    mid = msg.get("id")
    method = msg.get("method", "")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    if is_notification or method.startswith("notifications/"):
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0", "id": mid,
            "result": {
                "protocolVersion": "2024-11-05",
                "serverInfo": {"name": "summon", "version": __version__},
                "capabilities": {"tools": {}},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            if name == "summon_guide":
                out = get_guide(args.get("topic"))
            elif name.startswith("summon_"):
                out = dispatch_verb(name.removeprefix("summon_"), args)
            else:
                out = {"ok": False, "summary": f"unknown tool: {name}"}
            return {
                "jsonrpc": "2.0", "id": mid,
                "result": {"content": [{"type": "text", "text": json.dumps(out, separators=(",", ":"))}], "isError": not out.get("ok", True)},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0", "id": mid,
                "result": {"content": [{"type": "text", "text": json.dumps({"ok": False, "summary": str(exc)[:300]}, separators=(",", ":"))}], "isError": True},
            }
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method: {method}"}}


def serve_stdio() -> int:
    """Process stdio JSON-RPC concurrently so long runs never block steer/status/stop."""
    write_lock = threading.Lock()

    def _emit_wire(resp: dict[str, Any] | None) -> None:
        if resp is None:
            return
        line = serialize_rpc(resp) + "\n"
        with write_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    def _dispatch(req: Any) -> None:
        _emit_wire(handle_rpc(req))

    with ThreadPoolExecutor(max_workers=8) as pool:
        for line in sys.stdin:
            s = line.strip()
            if not s:
                continue
            try:
                req = json.loads(s)
            except ValueError:
                _emit_wire({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                continue
            if isinstance(req, dict) and req.get("method") == "tools/call":
                pool.submit(_dispatch, req)
            else:
                _emit_wire(handle_rpc(req))
    return 0
