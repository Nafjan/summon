"""Ultra-lean concurrent stdio MCP server over the 6-verb Core contract (< 2.5 KB wire)."""

from __future__ import annotations

import json
import math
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
                "requeue": {"type": "boolean"}, "cancel": {"type": "boolean"},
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


_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {t["name"]: t["inputSchema"] for t in TOOLS}


def _validate_tool_args(name: str, raw_args: Any) -> tuple[dict[str, Any] | None, str | None]:
    schema = _TOOL_SCHEMAS.get(name)
    if schema is None:
        return None, f"unknown tool: {name}"
    if raw_args is None:
        args: dict[str, Any] = {}
    elif isinstance(raw_args, dict):
        args = raw_args
    else:
        return None, "arguments must be an object"
    props = schema.get("properties") or {}
    for rk in schema.get("required") or ():
        if rk not in args or args[rk] is None:
            return None, f"missing required argument: {rk}"
    for k, v in args.items():
        if k not in props:
            return None, f"unknown argument: {k}"
        t = props[k].get("type")
        if t == "boolean":
            if not isinstance(v, bool):
                return None, f"invalid type for {k}: expected boolean"
        elif t == "string":
            if not isinstance(v, str):
                return None, f"invalid type for {k}: expected string"
        elif t == "integer":
            if not isinstance(v, int) or isinstance(v, bool):
                return None, f"invalid type for {k}: expected integer"
        elif t == "number":
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v):
                return None, f"invalid type for {k}: expected number"
        elif t == "array":
            if not isinstance(v, list):
                return None, f"invalid type for {k}: expected array"
            item_t = (props[k].get("items") or {}).get("type")
            if item_t == "integer" and not all(isinstance(x, int) and not isinstance(x, bool) for x in v):
                return None, f"invalid array item type for {k}: expected integer"
    return args, None


def _sparse_envelope(out: dict[str, Any]) -> dict[str, Any]:
    """Omit top-level None fields on MCP wire replies to save caller tokens."""
    return {k: v for k, v in out.items() if v is not None}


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
        raw_name = params.get("name")
        if not isinstance(raw_name, str) or not raw_name:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "invalid tool name"}}
        name = raw_name
        args, v_err = _validate_tool_args(name, params.get("arguments"))
        if v_err is not None or args is None:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": v_err or "invalid arguments"}}
        try:
            if name == "summon_guide":
                out = get_guide(args.get("topic"))
            elif name.startswith("summon_"):
                out = dispatch_verb(name.removeprefix("summon_"), args)
            else:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool: {name}"}}
            return {
                "jsonrpc": "2.0", "id": mid,
                "result": {"content": [{"type": "text", "text": json.dumps(_sparse_envelope(out), separators=(",", ":"))}], "isError": not out.get("ok", True)},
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
