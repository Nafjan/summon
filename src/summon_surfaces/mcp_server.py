"""Ultra-lean stdio MCP server over the 6-verb Core contract (response < 2.5 KB)."""

from __future__ import annotations

import json
import sys
from typing import Any

from summon_core import __version__
from summon_core.contract import dispatch_verb
from summon_surfaces.guide import get_guide

# Compact schemas to keep context-window footprint minimal (~480 tokens total).
TOOLS: list[dict[str, Any]] = [
    {
        "name": "summon_run",
        "description": "Run one task or wave (--all). Compact output.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string"}, "cwd": {"type": "string"},
                "write": {"type": "boolean"}, "check": {"type": "string"},
                "cli": {"type": "string"}, "account": {"type": "string"},
                "model": {"type": "string"}, "effort": {"type": "string"},
                "all": {"type": "boolean"}, "max": {"type": "integer"}, "full": {"type": "boolean"},
            },
            "required": ["cwd"],
        },
    },
    {
        "name": "summon_task",
        "description": "Add, import, list, ack, or requeue tasks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["add", "import", "list", "ack", "requeue"]},
                "cwd": {"type": "string"}, "title": {"type": "string"},
                "prompt": {"type": "string"}, "write": {"type": "boolean"},
                "check": {"type": "string"}, "after": {"type": "array", "items": {"type": "integer"}},
                "not_vendor": {"type": "string"}, "priority": {"type": "integer"},
            },
            "required": ["cwd"],
        },
    },
    {
        "name": "summon_send",
        "description": "Send <=500 char order to one task ID.",
        "inputSchema": {
            "type": "object",
            "properties": {"cwd": {"type": "string"}, "recipient": {"type": "integer"}, "body": {"type": "string"}},
            "required": ["cwd", "recipient", "body"],
        },
    },
    {
        "name": "summon_gate",
        "description": "Check SHA, merge, fault bisect, or claim status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {"type": "string"}, "task": {"type": "integer"},
                "check": {"type": "string"}, "merge": {"type": "boolean"},
                "target": {"type": "string"}, "require_review": {"type": "boolean"},
                "fault": {"type": "string"}, "claim_id": {"type": "integer"},
            },
            "required": ["cwd"],
        },
    },
    {
        "name": "summon_capacity",
        "description": "RAM, accounts, WIP, cost/verified, SQLite safety.",
        "inputSchema": {"type": "object", "properties": {"cwd": {"type": "string"}}},
    },
    {
        "name": "summon_status",
        "description": "5-line cockpit or task checkpoint.",
        "inputSchema": {
            "type": "object",
            "properties": {"cwd": {"type": "string"}, "show": {"type": "integer"}, "full": {"type": "boolean"}},
        },
    },
    {
        "name": "summon_guide",
        "description": "Load topic card on demand (fleet, accounts, council, adapters).",
        "inputSchema": {"type": "object", "properties": {"topic": {"type": "string"}}},
    },
]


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
                "result": {"content": [{"type": "text", "text": json.dumps(out)}], "isError": not out.get("ok", True)},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0", "id": mid,
                "result": {"content": [{"type": "text", "text": json.dumps({"ok": False, "summary": str(exc)[:300]})}], "isError": True},
            }
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method: {method}"}}


def serve_stdio() -> int:
    for line in sys.stdin:
        s = line.strip()
        if not s:
            continue
        try:
            req = json.loads(s)
        except ValueError:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}) + "\n")
            sys.stdout.flush()
            continue
        resp = handle_rpc(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
    return 0
