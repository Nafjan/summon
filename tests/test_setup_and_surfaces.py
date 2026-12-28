from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from summon_core.contract import compact
from summon_setup.accounts import add_account
from summon_setup.detect import discover_environment
from summon_setup.installer import build_install_plan
from summon_surfaces.guide import get_guide
from summon_surfaces.mcp_server import TOOLS, handle_rpc, serialize_rpc
from summon_surfaces.status_ro import build_server


def test_zero_cost_setup_and_install_preview() -> None:
    rep = discover_environment(probe_quota=False)
    assert rep["zero_cost"] is True
    assert "sqlite" in rep and "clis" in rep
    prev = build_install_plan("codex")
    assert prev["ok"] is True and "argv" in prev
    assert "curl" not in prev["command_display"].lower()


def test_multi_account_overlap_and_in_tree_rejected(tmp_path: Path) -> None:
    reg = tmp_path / "accounts.json"
    h1 = tmp_path / "acct1"
    h1.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    inside = proj / "bad-home"
    inside.mkdir()

    add_account("a1", "claude", str(h1), path=reg)
    with pytest.raises(ValueError, match="overlaps"):
        add_account("a2", "claude", str(h1), path=reg)
    with pytest.raises(ValueError, match="outside the project tree"):
        add_account("a3", "codex", str(inside), dispatch_cwd=proj, path=reg)


def test_compact_output_and_progressive_guides() -> None:
    env = compact("run", ok=True, summary="x" * 900)
    assert len(env["summary"]) == 300
    idx = get_guide()
    assert idx["ok"] is True and "fleet" in idx["topics"]
    card = get_guide("council")
    assert card["ok"] is True and "summon task add" in card["content"]


def test_mcp_tools_lean_and_rpc_roundtrip(tmp_path: Path) -> None:
    resp = handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    wire_bytes = len(serialize_rpc(resp).encode("utf-8"))
    assert wire_bytes < 2500, f"MCP tools/list wire response too heavy: {wire_bytes} bytes"
    assert len(resp["result"]["tools"]) == 7
    call = handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                       "params": {"name": "summon_status", "arguments": {"cwd": str(tmp_path)}}})
    assert call["result"]["isError"] is False


def test_status_ro_allows_get_and_rejects_post(tmp_path: Path) -> None:
    srv = build_server(tmp_path / ".summon", host="127.0.0.1", port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/status.json") as r:
            assert r.status == 200
            data = json.loads(r.read().decode("utf-8"))
            assert data["schema"] == "summon.v2"
        req = urllib.request.Request(f"http://127.0.0.1:{port}/status.json", data=b"{}", method="POST")
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req)
        assert exc.value.code == 405
    finally:
        srv.shutdown()
        srv.server_close()
